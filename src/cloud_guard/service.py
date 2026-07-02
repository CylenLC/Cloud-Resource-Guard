from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime

from cloud_guard.collectors.base import Collector
from cloud_guard.config import GuardConfig
from cloud_guard.db import Store
from cloud_guard.models import (
    CheckRequest,
    Decision,
    Reservation,
    ReservationCreate,
    ResourceState,
    ResourceType,
    Verdict,
)
from cloud_guard.policy import PolicyEngine

logger = logging.getLogger(__name__)


class GuardService:
    def __init__(self, config: GuardConfig, store: Store, collector: Collector) -> None:
        self.config = config
        self.store = store
        self.collector = collector
        self.policy = PolicyEngine(config, store)
        self._refresh_lock = asyncio.Lock()
        self.last_refresh_error: str | None = None
        self.last_refresh_at: datetime | None = None

    async def refresh(self, resources: list[str] | None = None) -> list[ResourceState]:
        async with self._refresh_lock:
            try:
                states = await asyncio.wait_for(self.collector.collect(resources), timeout=30)
                normalized: list[ResourceState] = []
                for state in states:
                    previous = self.store.get_state(state.resource_type.value, state.resource_id)
                    if state.resource_type == ResourceType.OSS_ALLOWANCE:
                        state = self._stabilize_package_capacity(state)
                        self.store.reconcile_growth(state.source_observed_at)
                    self.store.put_state(state)
                    healthy = {"READY", "RUNNING", "HEALTHY", "NOT_APPLICABLE"}
                    changed = previous is not None and previous.status != state.status
                    initial_abnormal = previous is None and state.status not in healthy
                    if changed or initial_abnormal:
                        severity = "INFO" if state.status in healthy else "WARNING"
                        self.store.add_event(
                            "RESOURCE_STATE_CHANGED",
                            f"{state.resource_type.value}:{state.resource_id}:{state.status}",
                            severity,
                            {
                                "resource_type": state.resource_type.value,
                                "resource_id": state.resource_id,
                                "from": previous.status if previous else "UNOBSERVED",
                                "to": state.status,
                            },
                        )
                    normalized.append(state)
                self.last_refresh_at = datetime.now(UTC)
                self.last_refresh_error = None
                previous_failures = int(self.store.get_setting("consecutive_refresh_failures") or 0)
                self.store.set_setting("consecutive_refresh_failures", 0)
                if previous_failures >= self.config.scheduler.collector_failure_threshold:
                    self.store.add_event(
                        "COLLECTOR_RECOVERED",
                        "collector:recovered",
                        "INFO",
                        {"previous_failures": previous_failures},
                    )
                return normalized
            except Exception as exc:
                self.last_refresh_error = type(exc).__name__
                failures = int(self.store.get_setting("consecutive_refresh_failures") or 0) + 1
                self.store.set_setting("consecutive_refresh_failures", failures)
                if failures == self.config.scheduler.collector_failure_threshold:
                    self.store.add_event(
                        "COLLECTOR_FAILURE",
                        "collector:consecutive-failure",
                        "ERROR",
                        {"failures": failures},
                    )
                logger.error("cloud state refresh failed: %s", type(exc).__name__)
                raise

    async def ensure_fresh_for(self, request: CheckRequest) -> None:
        required: list[tuple[str, str]]
        if request.operation == "write_oss":
            required = [
                (ResourceType.OSS_BUCKET.value, request.bucket or ""),
                (ResourceType.OSS_ALLOWANCE.value, "main"),
                (ResourceType.ACCOUNT.value, "main"),
            ]
            refresh_resources = ["oss", "account"]
        else:
            required = [
                (ResourceType.ECS.value, request.instance or ""),
                (ResourceType.ACCOUNT.value, "main"),
            ]
            refresh_resources = ["ecs", "account"]
        if any(
            (state := self.store.get_state(resource_type, resource_id)) is None or state.stale
            for resource_type, resource_id in required
        ):
            await asyncio.wait_for(
                asyncio.shield(self.refresh(refresh_resources)),
                timeout=5,
            )

    async def check(self, request: CheckRequest) -> Decision:
        with suppress(Exception):
            await self.ensure_fresh_for(request)
        # The policy engine returns RETRY when refresh left state missing/stale.
        # SDK errors are deliberately not exposed because they may contain metadata.
        return self.policy.check(request)

    async def reconcile_billing_usage(self) -> None:
        allowance = self.store.get_state(ResourceType.OSS_ALLOWANCE.value, "main")
        if not allowance:
            return
        package_id = allowance.metrics.get("package_instance_id")
        collect = getattr(self.collector, "collect_billing_usage", None)
        if not package_id or not collect:
            return
        sample = await collect(str(package_id))
        if not sample:
            return
        resource_usage = int(allowance.metrics["base_usage_bytes"])
        self.store.set_setting(
            "latest_billing_usage",
            {
                "usage_bytes": sample.usage_bytes,
                "observed_at": sample.observed_at.isoformat(),
            },
        )
        if sample.usage_bytes > int(resource_usage * 1.05):
            metrics = dict(allowance.metrics)
            metrics["resource_api_base_usage_bytes"] = resource_usage
            metrics["billing_reconciled_usage_bytes"] = sample.usage_bytes
            metrics["base_usage_bytes"] = sample.usage_bytes
            status = self._allowance_status(
                sample.usage_bytes,
                int(metrics["soft_limit_bytes"]),
                int(metrics["allocatable_limit_bytes"]),
            )
            updated = allowance.model_copy(update={"metrics": metrics, "status": status})
            self.store.put_state(updated)
            if updated.status != allowance.status:
                self.store.add_event(
                    "RESOURCE_STATE_CHANGED",
                    f"oss_allowance:main:{updated.status}",
                    "WARNING",
                    {
                        "resource_type": ResourceType.OSS_ALLOWANCE.value,
                        "resource_id": "main",
                        "from": allowance.status,
                        "to": updated.status,
                    },
                )
            self.store.add_event(
                "USAGE_RECONCILIATION_MISMATCH",
                f"usage-reconciliation:{sample.observed_at.isoformat()}",
                "WARNING",
                {
                    "resource_usage_bytes": resource_usage,
                    "billing_usage_bytes": sample.usage_bytes,
                },
            )

    def list_states(self) -> list[ResourceState]:
        states = self.store.list_states()
        active, pending = self.store.usage_ledger()
        result: list[ResourceState] = []
        for state in states:
            if state.resource_type != ResourceType.OSS_ALLOWANCE:
                result.append(state)
                continue
            metrics = dict(state.metrics)
            effective = int(metrics["base_usage_bytes"]) + active + pending
            metrics.update(
                {
                    "active_reservation_bytes": active,
                    "pending_growth_bytes": pending,
                    "effective_usage_bytes": effective,
                }
            )
            status = self._allowance_status(
                effective,
                int(metrics["soft_limit_bytes"]),
                int(metrics["allocatable_limit_bytes"]),
            )
            result.append(state.model_copy(update={"metrics": metrics, "status": status}))
        return result

    async def reserve(self, request: ReservationCreate) -> Reservation:
        check = CheckRequest(
            operation="write_oss",
            bucket=request.bucket,
            estimated_growth_bytes=request.estimated_growth_bytes,
            caller_id=request.caller_id,
            idempotency_key=request.idempotency_key,
        )
        decision = await self.check(check)
        if not decision.allowed:
            raise AdmissionDenied(decision)
        allowance = self.store.get_state(ResourceType.OSS_ALLOWANCE.value, "main")
        if not allowance or allowance.stale:
            raise AdmissionDenied(
                decision.model_copy(
                    update={
                        "allowed": False,
                        "verdict": Verdict.RETRY,
                        "risk_level": "HIGH",
                        "reason_codes": ["STATE_UNAVAILABLE"],
                        "reasons": ["OSS allowance became stale before reservation"],
                    }
                )
            )
        reservation, error = self.store.create_reservation(
            bucket=request.bucket,
            caller_id=request.caller_id,
            idempotency_key=request.idempotency_key,
            reserved_bytes=request.estimated_growth_bytes,
            initial_ttl_seconds=self.config.reservations.initial_ttl_seconds,
            maximum_lease_seconds=self.config.reservations.maximum_lease_seconds,
            base_usage_bytes=int(allowance.metrics["base_usage_bytes"]),
            allocatable_limit_bytes=int(allowance.metrics["allocatable_limit_bytes"]),
        )
        if error or reservation is None:
            race_decision = decision.model_copy(
                update={
                    "allowed": False,
                    "verdict": Verdict.DENY,
                    "risk_level": "HIGH",
                    "reason_codes": [error or "RESERVATION_FAILED"],
                    "reasons": ["capacity changed while creating the reservation"],
                }
            )
            raise AdmissionDenied(race_decision)
        reservation.decision = decision
        if "OSS_NEAR_LIMIT" in decision.reason_codes:
            self.store.add_event(
                "OSS_ALLOWANCE_NEAR_LIMIT",
                "oss-allowance:near-limit",
                "WARNING",
                {"reservation_id": reservation.reservation_id},
            )
        return reservation

    def heartbeat(self, reservation_id: str) -> Reservation:
        reservation = self.store.heartbeat(
            reservation_id, self.config.reservations.initial_ttl_seconds
        )
        if not reservation:
            raise ReservationError("reservation is not active")
        return reservation

    def extend(self, reservation_id: str, additional_bytes: int) -> Reservation:
        allowance = self.store.get_state(ResourceType.OSS_ALLOWANCE.value, "main")
        if not allowance or allowance.stale:
            raise ReservationError("OSS allowance state is unavailable")
        reservation, error = self.store.extend_reservation(
            reservation_id,
            additional_bytes,
            int(allowance.metrics["base_usage_bytes"]),
            int(allowance.metrics["allocatable_limit_bytes"]),
        )
        if error or not reservation:
            raise ReservationError(error or "reservation extension failed")
        return reservation

    def commit(self, reservation_id: str, actual_growth_bytes: int) -> tuple[Reservation, bool]:
        reservation, overrun = self.store.commit_reservation(reservation_id, actual_growth_bytes)
        if not reservation:
            raise ReservationError("reservation is not active")
        if overrun:
            self.store.add_event(
                "RESERVATION_OVERRUN",
                f"reservation-overrun:{reservation_id}",
                "WARNING",
                {
                    "reservation_id": reservation_id,
                    "reserved_bytes": reservation.reserved_bytes,
                    "actual_bytes": actual_growth_bytes,
                },
            )
        return reservation, overrun

    def release(self, reservation_id: str) -> Reservation:
        reservation = self.store.release_reservation(reservation_id)
        if not reservation:
            raise ReservationError("reservation not found")
        return reservation

    def _stabilize_package_capacity(self, state: ResourceState) -> ResourceState:
        candidate = int(state.metrics["package_capacity_bytes"])
        key = "oss_package_capacity_confirmation"
        saved = self.store.get_setting(key)
        if not saved:
            self.store.set_setting(key, {"accepted": candidate, "candidate": candidate, "count": 1})
            return state
        accepted = int(saved["accepted"])
        if candidate < accepted:
            accepted = candidate
            saved = {"accepted": candidate, "candidate": candidate, "count": 1}
        elif candidate > accepted:
            count = int(saved.get("count", 0)) + 1 if saved.get("candidate") == candidate else 1
            if count >= 2:
                accepted = candidate
            saved = {"accepted": accepted, "candidate": candidate, "count": count}
        else:
            saved = {"accepted": accepted, "candidate": candidate, "count": 1}
        self.store.set_setting(key, saved)
        if accepted != candidate:
            metrics = dict(state.metrics)
            metrics["candidate_package_capacity_bytes"] = candidate
            metrics["package_capacity_bytes"] = accepted
            metrics["allocatable_limit_bytes"] = int(
                accepted * (1 - self.config.oss.safety_buffer_ratio)
            )
            metrics["soft_limit_bytes"] = int(
                metrics["allocatable_limit_bytes"] * self.config.oss.soft_limit_ratio
            )
            state = state.model_copy(update={"metrics": metrics})
        base_usage = int(state.metrics["base_usage_bytes"])
        hard = int(state.metrics["allocatable_limit_bytes"])
        soft = int(state.metrics["soft_limit_bytes"])
        status = self._allowance_status(base_usage, soft, hard)
        state = state.model_copy(update={"status": status})
        return state

    @staticmethod
    def _allowance_status(usage: int, soft: int, hard: int) -> str:
        if usage >= hard:
            return "BLOCKED"
        if usage >= soft:
            return "NEAR_LIMIT"
        return "READY"


class AdmissionDenied(RuntimeError):
    def __init__(self, decision: Decision) -> None:
        super().__init__("admission denied")
        self.decision = decision


class ReservationError(RuntimeError):
    pass
