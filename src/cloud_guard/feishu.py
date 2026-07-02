from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from cloud_guard.config import GuardConfig, read_secret
from cloud_guard.models import RefreshRequest, ResourceState, ResourceType
from cloud_guard.service import GuardService

logger = logging.getLogger(__name__)


class FeishuCommandHandler:
    def __init__(self, config: GuardConfig, service: GuardService) -> None:
        self.config = config
        self.service = service
        self._last_refresh: dict[str, float] = {}

    async def handle(self, chat_id: str, text: str, sender_id: str) -> str:
        if chat_id not in self.config.feishu.allowed_chat_ids:
            return "无权限"
        command = text.strip().split()
        if not command:
            return self.help_text()
        name = command[0].lstrip(self.config.feishu.command_prefix).lower()
        if name == "help":
            return self.help_text()
        if name == "status":
            states = self.service.list_states()
            if len(command) > 1:
                selected = command[1].lower()
                states = [
                    state for state in states if state.resource_type.value.startswith(selected)
                ]
            if not states:
                return "暂无状态"
            return "\n".join(format_state(state, include_time=True) for state in states)
        if name == "refresh":
            now = asyncio.get_running_loop().time()
            if now - self._last_refresh.get(chat_id, 0) < 60:
                return "刷新过于频繁, 请 60 秒后重试"
            self._last_refresh[chat_id] = now
            try:
                states = await self.service.refresh(RefreshRequest().resources)
                return f"刷新完成, 共更新 {len(states)} 个状态"
            except Exception:
                return "刷新失败, 错误已写入服务日志"
        return self.help_text()

    @staticmethod
    def help_text() -> str:
        return "可用命令: /status, /status oss, /status ecs, /status account, /refresh, /help"


class FeishuClient:
    """Minimal Feishu sender plus optional long-connection receiver."""

    def __init__(self, config: GuardConfig, command_handler: FeishuCommandHandler) -> None:
        self.config = config
        self.command_handler = command_handler
        self.app_id = read_secret("FEISHU_APP_ID")
        self.app_secret = read_secret("FEISHU_APP_SECRET")
        self._http = httpx.AsyncClient(timeout=10)

    async def close(self) -> None:
        await self._http.aclose()

    async def send_text(self, chat_id: str, text: str) -> None:
        token = await self._tenant_token()
        response = await self._http.post(
            "https://open.feishu.cn/open-apis/im/v1/messages",
            params={"receive_id_type": "chat_id"},
            headers={"Authorization": f"Bearer {token}"},
            json={
                "receive_id": chat_id,
                "msg_type": "text",
                "content": _json_content(text),
            },
        )
        response.raise_for_status()

    async def _tenant_token(self) -> str:
        if not self.app_id or not self.app_secret:
            raise RuntimeError("Feishu credentials are not configured")
        response = await self._http.post(
            "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal",
            json={"app_id": self.app_id, "app_secret": self.app_secret},
        )
        response.raise_for_status()
        payload = response.json()
        if payload.get("code") != 0:
            raise RuntimeError("Feishu token request failed")
        return str(payload["tenant_access_token"])

    async def start_long_connection(self) -> None:
        try:
            import lark_oapi as lark
        except ImportError as exc:
            raise RuntimeError("install Feishu support with: uv sync --extra feishu") from exc
        if not self.app_id or not self.app_secret:
            raise RuntimeError("Feishu credentials are not configured")
        loop = asyncio.get_running_loop()

        def on_message(data: Any) -> None:
            event = data.event
            message = event.message
            sender_id = event.sender.sender_id.open_id
            chat_id = message.chat_id
            text = _extract_text(message.content)
            future = asyncio.run_coroutine_threadsafe(
                self.command_handler.handle(chat_id, text, sender_id), loop
            )
            try:
                reply = future.result(timeout=30)
                asyncio.run_coroutine_threadsafe(self.send_text(chat_id, reply), loop)
            except Exception as exc:
                logger.error("Feishu command handling failed: %s", type(exc).__name__)

        handler = (
            lark.EventDispatcherHandler.builder("", "")
            .register_p2_im_message_receive_v1(on_message)
            .build()
        )
        client = lark.ws.Client(
            self.app_id,
            self.app_secret,
            event_handler=handler,
            log_level=lark.LogLevel.WARNING,
        )
        await asyncio.to_thread(client.start)


def _json_content(text: str) -> str:
    import json

    return json.dumps({"text": text}, ensure_ascii=False)


def _extract_text(content: str) -> str:
    import json

    try:
        return str(json.loads(content).get("text", ""))
    except json.JSONDecodeError:
        return ""


def format_state(state: ResourceState, *, include_time: bool = False) -> str:
    prefix = f"{state.resource_type.value}:{state.resource_id} = {state.status}"
    metrics = state.metrics
    detail = ""
    if state.resource_type == ResourceType.ACCOUNT:
        detail = (
            f" | 可用余额 {float(metrics.get('available_amount', 0)):.2f} "
            f"{metrics.get('currency', '')}"
        )
    elif state.resource_type == ResourceType.OSS_ALLOWANCE:
        gib = 1024**3
        used = int(metrics.get("effective_usage_bytes", metrics.get("base_usage_bytes", 0))) / gib
        limit = int(metrics.get("allocatable_limit_bytes", 0)) / gib
        capacity = int(metrics.get("package_capacity_bytes", 0)) / gib
        detail = (
            f" | 有效用量 {used:.1f} GiB / 内部上限 {limit:.1f} GiB / 资源包 {capacity:.1f} GiB"
        )
    elif state.resource_type == ResourceType.OSS_BUCKET:
        gib = 1024**3
        used = int(metrics.get("standard_storage_bytes", 0)) / gib
        detail = f" | 标准存储 {used:.1f} GiB | {metrics.get('region', '')}"
    elif state.resource_type == ResourceType.ECS:
        detail = (
            f" | 生命周期 {metrics.get('lifecycle_status', 'UNKNOWN')}"
            f" | 计费状态 {metrics.get('billing_status', 'UNKNOWN')}"
        )
        if expiry := metrics.get("expired_time"):
            detail += f" | 到期 {expiry}"
    timestamp = ""
    if include_time:
        timestamp = f" (采集 {state.fetched_at.astimezone().strftime('%Y-%m-%d %H:%M:%S')})"
    return f"{prefix}{detail}{timestamp}"
