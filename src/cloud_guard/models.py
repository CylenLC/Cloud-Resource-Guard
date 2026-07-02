from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


def utc_now() -> datetime:
    return datetime.now(UTC)


class ResourceType(StrEnum):
    OSS_ALLOWANCE = "oss_allowance"
    OSS_BUCKET = "oss_bucket"
    ECS = "ecs"
    ACCOUNT = "account"
    GUARD = "guard"


class Verdict(StrEnum):
    ALLOW = "ALLOW"
    ALLOW_WITH_WARNING = "ALLOW_WITH_WARNING"
    DENY = "DENY"
    RETRY = "RETRY"


class ResourceState(BaseModel):
    resource_type: ResourceType
    resource_id: str
    status: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    reasons: list[str] = Field(default_factory=list)
    source: str
    source_observed_at: datetime
    fetched_at: datetime = Field(default_factory=utc_now)
    expires_at: datetime
    confidence: Literal["HIGH", "MEDIUM", "LOW"] = "HIGH"
    raw: dict[str, Any] = Field(default_factory=dict)

    @property
    def stale(self) -> bool:
        return utc_now() >= self.expires_at


class CheckRequest(BaseModel):
    operation: Literal["write_oss", "run_compute"]
    bucket: str | None = None
    estimated_growth_bytes: int | None = Field(default=None, ge=0)
    instance: str | None = None
    estimated_duration_seconds: int | None = Field(default=None, ge=0)
    caller_id: str = "local"
    idempotency_key: str | None = None

    @model_validator(mode="after")
    def validate_operation_fields(self) -> CheckRequest:
        if self.operation == "write_oss":
            if not self.bucket:
                raise ValueError("bucket is required for write_oss")
            if self.estimated_growth_bytes is None:
                raise ValueError("estimated_growth_bytes is required for write_oss")
        if self.operation == "run_compute" and not self.instance:
            raise ValueError("instance is required for run_compute")
        return self


class Decision(BaseModel):
    request_id: str
    operation: str
    allowed: bool
    verdict: Verdict
    risk_level: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
    reason_codes: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    required_actions: list[str] = Field(default_factory=list)
    resources: dict[str, str] = Field(default_factory=dict)
    state_ages_seconds: dict[str, int] = Field(default_factory=dict)
    policy_version: str
    created_at: datetime = Field(default_factory=utc_now)


class ReservationCreate(BaseModel):
    bucket: str
    estimated_growth_bytes: int = Field(gt=0)
    caller_id: str = "local"
    idempotency_key: str = Field(min_length=1, max_length=200)


class Reservation(BaseModel):
    reservation_id: str
    bucket: str
    caller_id: str
    idempotency_key: str
    reserved_bytes: int
    actual_bytes: int | None = None
    status: Literal["ACTIVE", "COMMITTED", "RELEASED", "EXPIRED"]
    created_at: datetime
    expires_at: datetime
    max_expires_at: datetime
    updated_at: datetime
    decision: Decision | None = None


class ReservationExtend(BaseModel):
    additional_bytes: int = Field(gt=0)


class ReservationCommit(BaseModel):
    actual_growth_bytes: int = Field(ge=0)


class RefreshRequest(BaseModel):
    resources: list[str] = Field(default_factory=lambda: ["all"])
    caller_id: str = "local"
