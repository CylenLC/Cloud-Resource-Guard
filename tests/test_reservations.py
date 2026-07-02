from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest

from cloud_guard.collectors.mock import MockCollector
from cloud_guard.db import Store
from cloud_guard.models import ReservationCreate, ResourceType
from cloud_guard.service import AdmissionDenied, GuardService


async def test_reservation_is_idempotent_and_commit_creates_pending_growth(config) -> None:
    store = Store(config.storage.database_path)
    store.initialize()
    service = GuardService(config, store, MockCollector(config))
    await service.refresh()
    request = ReservationCreate(
        bucket="primary-data",
        estimated_growth_bytes=1024,
        caller_id="test",
        idempotency_key="run-1",
    )

    first = await service.reserve(request)
    second = await service.reserve(request)
    allowance = next(
        state
        for state in service.list_states()
        if state.resource_type == ResourceType.OSS_ALLOWANCE
    )
    committed, overrun = service.commit(first.reservation_id, 2048)
    active, pending = store.usage_ledger()

    assert first.reservation_id == second.reservation_id
    assert allowance.metrics["active_reservation_bytes"] == 1024
    assert committed.status == "COMMITTED"
    assert overrun is True
    assert active == 0
    assert pending == 2048


async def test_reservation_over_hard_limit_is_denied(config) -> None:
    store = Store(config.storage.database_path)
    store.initialize()
    service = GuardService(config, store, MockCollector(config))
    await service.refresh()

    with pytest.raises(AdmissionDenied):
        await service.reserve(
            ReservationCreate(
                bucket="primary-data",
                estimated_growth_bytes=2 * 1024**4,
                caller_id="test",
                idempotency_key="too-big",
            )
        )


def test_concurrent_reservations_cannot_overallocate(config) -> None:
    store = Store(config.storage.database_path)
    store.initialize()

    def reserve(index: int):
        return store.create_reservation(
            bucket="primary-data",
            caller_id=f"worker-{index}",
            idempotency_key=f"run-{index}",
            reserved_bytes=80,
            initial_ttl_seconds=600,
            maximum_lease_seconds=86400,
            base_usage_bytes=0,
            allocatable_limit_bytes=100,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, range(2)))

    successful = [reservation for reservation, error in results if reservation and not error]
    denied = [error for reservation, error in results if not reservation]
    assert len(successful) == 1
    assert denied == ["OSS_ALLOWANCE_EXCEEDED"]
