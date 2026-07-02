from __future__ import annotations

from cloud_guard.collectors.mock import MockCollector
from cloud_guard.db import Store
from cloud_guard.feishu import FeishuCommandHandler
from cloud_guard.service import GuardService


async def test_feishu_chat_allowlist(config) -> None:
    config.feishu.allowed_chat_ids = ["trusted-chat"]
    store = Store(config.storage.database_path)
    store.initialize()
    service = GuardService(config, store, MockCollector(config))
    await service.refresh()
    handler = FeishuCommandHandler(config, service)

    denied = await handler.handle("other-chat", "/status", "user")
    status = await handler.handle("trusted-chat", "/status account", "user")

    assert denied == "无权限"
    assert "account:main = HEALTHY" in status
