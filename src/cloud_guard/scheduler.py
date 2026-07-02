from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from cloud_guard.config import GuardConfig
from cloud_guard.service import GuardService
from cloud_guard.systemd import SystemdNotifier

logger = logging.getLogger(__name__)


class Scheduler:
    def __init__(
        self,
        config: GuardConfig,
        service: GuardService,
    ) -> None:
        self.config = config
        self.service = service
        self.notifier = SystemdNotifier()
        self.tasks: list[asyncio.Task[None]] = []

    def start(self) -> None:
        self.tasks = [
            asyncio.create_task(self._poll_loop("ecs", self.config.ecs.poll_seconds)),
            asyncio.create_task(self._poll_loop("account", self.config.account.poll_seconds)),
            asyncio.create_task(self._poll_loop("oss", self.config.oss.poll_seconds)),
            asyncio.create_task(self._daily_maintenance_loop()),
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

    async def _daily_maintenance_loop(self) -> None:
        timezone = ZoneInfo(self.config.scheduler.timezone)
        while True:
            now = datetime.now(timezone)
            next_run = now.replace(
                hour=self.config.scheduler.daily_maintenance_hour,
                minute=self.config.scheduler.daily_maintenance_minute,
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

    async def _watchdog_loop(self) -> None:
        while True:
            if self.notifier.enabled:
                self.notifier.notify("WATCHDOG=1")
            await asyncio.sleep(20)
