from __future__ import annotations

from cloud_guard.collectors.mock import MockCollector
from cloud_guard.db import Store
from cloud_guard.models import CheckRequest, ResourceType, Verdict
from cloud_guard.service import GuardService


async def test_write_and_compute_are_allowed_with_fresh_mock_state(config) -> None:
    store = Store(config.storage.database_path)
    store.initialize()
    service = GuardService(config, store, MockCollector(config))
    await service.refresh()

    write = await service.check(
        CheckRequest(
            operation="write_oss",
            bucket="primary-data",
            estimated_growth_bytes=1024,
        )
    )
    compute = await service.check(
        CheckRequest(
            operation="run_compute",
            instance="gpu-main",
            estimated_duration_seconds=3600,
        )
    )

    assert write.verdict == Verdict.ALLOW
    assert compute.verdict == Verdict.ALLOW


async def test_unknown_instance_is_denied(config) -> None:
    store = Store(config.storage.database_path)
    store.initialize()
    service = GuardService(config, store, MockCollector(config))
    await service.refresh()

    decision = await service.check(CheckRequest(operation="run_compute", instance="unmanaged"))

    assert decision.verdict == Verdict.DENY
    assert "RESOURCE_NOT_MANAGED" in decision.reason_codes


async def test_stale_state_returns_retry(config) -> None:
    store = Store(config.storage.database_path)
    store.initialize()
    service = GuardService(config, store, MockCollector(config))
    await service.refresh()
    state = store.get_state(ResourceType.ACCOUNT.value, "main")
    assert state
    stale = state.model_copy(update={"expires_at": state.fetched_at})
    store.put_state(stale)

    class FailingCollector:
        async def collect(self, resources=None):
            raise RuntimeError("offline")

    service.collector = FailingCollector()
    decision = await service.check(
        CheckRequest(
            operation="write_oss",
            bucket="primary-data",
            estimated_growth_bytes=1024,
        )
    )

    assert decision.verdict == Verdict.RETRY
