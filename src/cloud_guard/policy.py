from __future__ import annotations

import uuid
from datetime import datetime

from cloud_guard.config import GuardConfig
from cloud_guard.db import Store
from cloud_guard.models import CheckRequest, Decision, ResourceState, ResourceType, Verdict, utc_now


class PolicyEngine:
    def __init__(self, config: GuardConfig, store: Store) -> None:
        self.config = config
        self.store = store

    def check(self, request: CheckRequest) -> Decision:
        if request.operation == "write_oss":
            decision = self._check_write_oss(request)
        else:
            decision = self._check_run_compute(request)
        self.store.record_decision(decision, request.model_dump(mode="json"), request.caller_id)
        return decision

    def _check_write_oss(self, request: CheckRequest) -> Decision:
        assert request.bucket is not None
        assert request.estimated_growth_bytes is not None
        bucket = self.store.get_state(ResourceType.OSS_BUCKET.value, request.bucket)
        allowance = self.store.get_state(ResourceType.OSS_ALLOWANCE.value, "main")
        account = self.store.get_state(ResourceType.ACCOUNT.value, "main")
        required = {"bucket": bucket, "allowance": allowance, "account": account}
        stale = self._missing_or_stale(required)
        if stale:
            return self._decision(
                request,
                Verdict.RETRY,
                "HIGH",
                ["STATE_UNAVAILABLE"],
                [f"missing or stale state: {', '.join(stale)}"],
                required,
            )
        assert bucket and allowance and account
        if account.status == "UNKNOWN" or allowance.status == "UNKNOWN":
            return self._decision(
                request,
                Verdict.RETRY,
                "HIGH",
                ["STATE_UNKNOWN"],
                ["account or OSS allowance state is unknown"],
                required,
            )
        if bucket.status != "READY":
            return self._decision(
                request,
                Verdict.DENY,
                "HIGH",
                ["RESOURCE_CONFIGURATION_MISMATCH"],
                ["target bucket does not match managed configuration"],
                required,
            )
        if account.status == "BLOCKED":
            return self._decision(
                request,
                Verdict.DENY,
                "CRITICAL",
                ["ACCOUNT_BLOCKED"],
                ["account is blocked or in arrears"],
                required,
            )
        active, pending = self.store.usage_ledger()
        base = int(allowance.metrics["base_usage_bytes"])
        projected = base + active + pending + request.estimated_growth_bytes
        hard = int(allowance.metrics["allocatable_limit_bytes"])
        soft = int(allowance.metrics["soft_limit_bytes"])
        if projected > hard:
            return self._decision(
                request,
                Verdict.DENY,
                "HIGH",
                ["OSS_ALLOWANCE_EXCEEDED"],
                ["projected eligible storage exceeds the internal hard limit"],
                required,
            )
        if projected >= soft or account.status == "LOW_BALANCE":
            codes = ["OSS_NEAR_LIMIT"] if projected >= soft else []
            if account.status == "LOW_BALANCE":
                codes.append("ACCOUNT_LOW_BALANCE")
            return self._decision(
                request,
                Verdict.ALLOW_WITH_WARNING,
                "MEDIUM",
                codes,
                ["operation is allowed but one or more warning thresholds are active"],
                required,
            )
        return self._decision(request, Verdict.ALLOW, "LOW", [], [], required)

    def _check_run_compute(self, request: CheckRequest) -> Decision:
        assert request.instance is not None
        if request.instance not in self.config.ecs.managed_instances:
            return self._decision(
                request,
                Verdict.DENY,
                "HIGH",
                ["RESOURCE_NOT_MANAGED"],
                ["compute instance is not in the managed allowlist"],
                {},
            )
        ecs = self.store.get_state(ResourceType.ECS.value, request.instance)
        account = self.store.get_state(ResourceType.ACCOUNT.value, "main")
        required = {"ecs": ecs, "account": account}
        stale = self._missing_or_stale(required)
        if stale:
            return self._decision(
                request,
                Verdict.RETRY,
                "HIGH",
                ["STATE_UNAVAILABLE"],
                [f"missing or stale state: {', '.join(stale)}"],
                required,
            )
        assert ecs and account
        if account.status == "UNKNOWN":
            return self._decision(
                request,
                Verdict.RETRY,
                "HIGH",
                ["ACCOUNT_STATE_UNKNOWN"],
                ["account state is unknown"],
                required,
            )
        if account.status == "BLOCKED":
            return self._decision(
                request,
                Verdict.DENY,
                "CRITICAL",
                ["ACCOUNT_BLOCKED"],
                ["account is blocked or in arrears"],
                required,
            )
        if ecs.metrics.get("billing_status") == "UNKNOWN":
            return self._decision(
                request,
                Verdict.DENY,
                "HIGH",
                ["ECS_BILLING_STATE_UNKNOWN"],
                ["ECS billing fields are contradictory or unknown"],
                required,
            )
        lifecycle = ecs.metrics.get("lifecycle_status")
        if lifecycle == "UNKNOWN":
            return self._decision(
                request,
                Verdict.RETRY,
                "HIGH",
                ["ECS_STATE_UNKNOWN"],
                ["ECS lifecycle state is unknown"],
                required,
            )
        if lifecycle != "RUNNING":
            code = "ECS_TRANSITIONING" if lifecycle in {"STARTING", "STOPPING"} else "ECS_STOPPED"
            verdict = Verdict.RETRY if code == "ECS_TRANSITIONING" else Verdict.DENY
            return self._decision(
                request,
                verdict,
                "HIGH",
                [code],
                [f"ECS lifecycle state is {lifecycle}"],
                required,
                ["START_ECS_MANUALLY"] if code == "ECS_STOPPED" else [],
            )
        if (
            self.config.ecs.managed_instances[request.instance].expected_gpu
            and int(ecs.metrics.get("gpu_amount", 0)) <= 0
        ):
            return self._decision(
                request,
                Verdict.DENY,
                "HIGH",
                ["GPU_CONFIGURATION_MISMATCH"],
                ["managed compute is expected to provide a GPU"],
                required,
            )
        if ecs.metrics.get("operation_locks"):
            return self._decision(
                request,
                Verdict.DENY,
                "CRITICAL",
                ["ECS_OPERATION_LOCKED"],
                ["ECS reports an operation lock"],
                required,
            )
        expiry = ecs.metrics.get("expired_time")
        if expiry:
            expiry_at = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
            remaining = (expiry_at - utc_now()).total_seconds()
            duration = request.estimated_duration_seconds or 0
            critical = self.config.ecs.expiry_critical_days * 86400
            warning = self.config.ecs.expiry_warning_days * 86400
            if remaining <= duration or remaining <= critical:
                return self._decision(
                    request,
                    Verdict.DENY,
                    "HIGH",
                    ["ECS_EXPIRY_TOO_CLOSE"],
                    ["ECS may expire before the requested compute task completes"],
                    required,
                    ["RENEW_ECS_MANUALLY"],
                )
            if remaining <= warning:
                return self._decision(
                    request,
                    Verdict.ALLOW_WITH_WARNING,
                    "MEDIUM",
                    ["ECS_EXPIRY_WARNING"],
                    ["ECS subscription is approaching expiry"],
                    required,
                )
        if account.status == "LOW_BALANCE":
            return self._decision(
                request,
                Verdict.ALLOW_WITH_WARNING,
                "MEDIUM",
                ["ACCOUNT_LOW_BALANCE"],
                ["account balance is below the warning threshold"],
                required,
            )
        return self._decision(request, Verdict.ALLOW, "LOW", [], [], required)

    @staticmethod
    def _missing_or_stale(states: dict[str, ResourceState | None]) -> list[str]:
        return [name for name, state in states.items() if state is None or state.stale]

    def _decision(
        self,
        request: CheckRequest,
        verdict: Verdict,
        risk: str,
        codes: list[str],
        reasons: list[str],
        states: dict[str, ResourceState | None],
        actions: list[str] | None = None,
    ) -> Decision:
        now = utc_now()
        return Decision(
            request_id=f"guard_{uuid.uuid4().hex}",
            operation=request.operation,
            allowed=verdict in {Verdict.ALLOW, Verdict.ALLOW_WITH_WARNING},
            verdict=verdict,
            risk_level=risk,  # type: ignore[arg-type]
            reason_codes=codes,
            reasons=reasons,
            required_actions=actions or [],
            resources={name: state.status for name, state in states.items() if state},
            state_ages_seconds={
                name: max(0, int((now - state.fetched_at).total_seconds()))
                for name, state in states.items()
                if state
            },
            policy_version=self.config.policy_hash(),
        )
