from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from cloud_guard.config import GuardConfig
from cloud_guard.feishu import FeishuClient, format_state
from cloud_guard.service import GuardService
from cloud_guard.systemd import SystemdNotifier

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(
        self,
        config: GuardConfig,
        service: GuardService,
        feishu: FeishuClient | None = None,
    ) -> None:
        self.config = config
        self.service = service
        self.feishu = feishu
        self.notifier = SystemdNotifier()
        self.tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self.tasks = [
            asyncio.create_task(self._poll_loop("ecs", self.config.ecs.poll_seconds)),
            asyncio.create_task(self._poll_loop("account", self.config.account.poll_seconds)),
            asyncio.create_task(self._poll_loop("oss", self.config.oss.poll_seconds)),
            asyncio.create_task(self._daily_report_loop()),
            asyncio.create_task(self._event_delivery_loop()),
            asyncio.create_task(self._persistent_alert_loop()),
            asyncio.create_task(self._watchdog_loop()),
        ]

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _poll_loop(self, resource: str, seconds: int) -> None:
        while True:
            try:
                await self.service.refresh([resource])
            except Exception as exc:
                logger.error(
                    "scheduled refresh failed: resource=%s error=%s",
                    resource,
                    type(exc).__name__,
                )
            await asyncio.sleep(seconds)

    async def _daily_report_loop(self) -> None:
        timezone = ZoneInfo(self.config.scheduler.timezone)
        while True:
            now = datetime.now(timezone)
            next_run = now.replace(
                hour=self.config.scheduler.daily_report_hour,
                minute=self.config.scheduler.daily_report_minute,
                second=0,
                microsecond=0,
            )
            if next_run <= now:
                next_run += timedelta(days=1)
            await asyncio.sleep((next_run - now).total_seconds())
            try:
                await self.service.refresh(["all"])
                await self.service.reconcile_billing_usage()
                self.service.store.prune(
                    self.config.storage.observation_retention_days,
                    self.config.storage.audit_retention_days,
                )
            except Exception as exc:
                logger.error("daily reconciliation failed: %s", type(exc).__name__)
            if self.feishu:
                states = self.service.list_states()
                report = "Cloud Guard 日报\n" + "\n".join(format_state(state) for state in states)
                for chat_id in self.config.feishu.allowed_chat_ids:
                    try:
                        await self.feishu.send_text(chat_id, report)
                    except Exception as exc:
                        logger.error("daily report delivery failed: %s", type(exc).__name__)

    async def _event_delivery_loop(self) -> None:
        while True:
            if self.feishu:
                for event in self.service.store.list_unnotified_events():
                    payload = event["payload"]
                    if event["event_type"] == "RESOURCE_STATE_CHANGED":
                        text = (
                            "Cloud Guard 状态变化\n"
                            f"{payload['resource_type']}:{payload['resource_id']} "
                            f"{payload['from']} -> {payload['to']}"
                        )
                    else:
                        text = f"Cloud Guard {event['event_type']}: {event['severity']}"
                    delivered = True
                    for chat_id in self.config.feishu.allowed_chat_ids:
                        try:
                            await self.feishu.send_text(chat_id, text)
                        except Exception as exc:
                            delivered = False
                            logger.error("event delivery failed: %s", type(exc).__name__)
                    if delivered:
                        self.service.store.mark_event_notified(event["event_id"])
            await asyncio.sleep(5)

    async def _persistent_alert_loop(self) -> None:
        while True:
            await asyncio.sleep(self.config.scheduler.persistent_alert_seconds)
            if not self.feishu:
                continue
            unhealthy = [
                state
                for state in self.service.list_states()
                if state.status not in {"READY", "RUNNING", "HEALTHY", "NOT_APPLICABLE"}
            ]
            if not unhealthy:
                continue
            text = "Cloud Guard 持续异常\n" + "\n".join(format_state(state) for state in unhealthy)
            for chat_id in self.config.feishu.allowed_chat_ids:
                try:
                    await self.feishu.send_text(chat_id, text)
                except Exception as exc:
                    logger.error("persistent alert delivery failed: %s", type(exc).__name__)

    async def _watchdog_loop(self) -> None:
        while True:
            if self.notifier.enabled:
                self.notifier.notify("WATCHDOG=1")
            await asyncio.sleep(20)
