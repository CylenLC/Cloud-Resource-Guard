from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class AccountPolicy(BaseModel):
    low_balance_cny: float = 10.0
    minimum_safe_balance_cny: float = 5.0
    ttl_seconds: int = 600
    poll_seconds: int = 1800


class OssPolicy(BaseModel):
    product_code: str = "ossbag"
    resource_package_instance_id: str | None = None
    expected_package_type_contains: str = "Storage"
    soft_limit_ratio: float = 0.80
    safety_buffer_ratio: float = 0.05
    ttl_seconds: int = 900
    poll_seconds: int = 3600
    binary_capacity_units: bool = True

    @model_validator(mode="after")
    def validate_ratios(self) -> OssPolicy:
        if not 0 < self.soft_limit_ratio < 1:
            raise ValueError("soft_limit_ratio must be between 0 and 1")
        if not 0 < self.safety_buffer_ratio < 1:
            raise ValueError("safety_buffer_ratio must be between 0 and 1")
        return self


class ManagedBucket(BaseModel):
    name: str
    expected_region: str
    expected_storage_class: str = "Standard"
    expected_redundancy: str = "LRS"


class ManagedInstance(BaseModel):
    instance_id: str
    region: str
    expected_gpu: bool = True


class EcsPolicy(BaseModel):
    managed_instances: dict[str, ManagedInstance] = Field(default_factory=dict)
    ttl_seconds: int = 60
    poll_seconds: int = 300
    expiry_warning_days: int = 14
    expiry_critical_days: int = 3


class ReservationPolicy(BaseModel):
    initial_ttl_seconds: int = 600
    heartbeat_seconds: int = 60
    maximum_lease_seconds: int = 86400


class SchedulerConfig(BaseModel):
    timezone: str = "Asia/Shanghai"
    daily_maintenance_hour: int = 21
    daily_maintenance_minute: int = 0
    collector_failure_threshold: int = 2


class AliyunConfig(BaseModel):
    credential_type: Literal["access_key", "sts", "ram_role_arn"] = "access_key"
    role_arn: str | None = None
    role_session_name: str = Field(
        default="cloud-guard",
        min_length=2,
        max_length=64,
        pattern=r"^[A-Za-z0-9.@_-]+$",
    )
    sts_region: str = "cn-hangzhou"
    sts_duration_seconds: int = Field(default=3600, ge=900, le=43200)
    refresh_before_expiry_seconds: int = Field(default=300, ge=60, le=1800)

    @model_validator(mode="after")
    def validate_role(self) -> AliyunConfig:
        if self.credential_type == "ram_role_arn" and not self.role_arn:
            raise ValueError("role_arn is required for ram_role_arn credentials")
        if self.refresh_before_expiry_seconds >= self.sts_duration_seconds:
            raise ValueError("refresh_before_expiry_seconds must be less than STS duration")
        return self


class StorageConfig(BaseModel):
    database_path: str = "/var/lib/cloud-guard/cloud-guard.db"
    backup_directory: str = "/var/lib/cloud-guard/backups"
    observation_retention_days: int = 90
    audit_retention_days: int = 365
    backup_retention_days: int = 7


class ServerConfig(BaseModel):
    transport: Literal["unix", "tcp"] = "unix"
    unix_socket: str = "/run/cloud-guard/guard.sock"
    host: str = "127.0.0.1"
    port: int = 8765


class GuardConfig(BaseModel):
    environment: Literal["development", "production", "test"] = "development"
    collector: Literal["mock", "aliyun"] = "mock"
    aliyun: AliyunConfig = Field(default_factory=AliyunConfig)
    account: AccountPolicy = Field(default_factory=AccountPolicy)
    oss: OssPolicy = Field(default_factory=OssPolicy)
    buckets: dict[str, ManagedBucket] = Field(default_factory=dict)
    ecs: EcsPolicy = Field(default_factory=EcsPolicy)
    reservations: ReservationPolicy = Field(default_factory=ReservationPolicy)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)

    def policy_hash(self) -> str:
        payload = self.model_dump_json(exclude={"server", "storage"})
        return hashlib.sha256(payload.encode()).hexdigest()[:16]


def load_config(path: str | Path | None = None) -> GuardConfig:
    config_path = Path(path or os.environ.get("CLOUD_GUARD_CONFIG", "config.yaml"))
    if not config_path.exists():
        raise FileNotFoundError(
            f"configuration file not found: {config_path}; set CLOUD_GUARD_CONFIG"
        )
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    return GuardConfig.model_validate(data)


def read_secret(name: str) -> str | None:
    """Read a secret from an environment variable or systemd credential file."""
    if value := os.environ.get(name):
        return value.strip()
    credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not credentials_dir:
        return None
    path = Path(credentials_dir) / name.lower()
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return None
