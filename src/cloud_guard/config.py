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
    daily_report_hour: int = 21
    daily_report_minute: int = 0
    persistent_alert_seconds: int = 21600
    collector_failure_threshold: int = 2


class FeishuConfig(BaseModel):
    enabled: bool = False
    allowed_chat_ids: list[str] = Field(default_factory=list)
    command_prefix: str = "/"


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
    account: AccountPolicy = Field(default_factory=AccountPolicy)
    oss: OssPolicy = Field(default_factory=OssPolicy)
    buckets: dict[str, ManagedBucket] = Field(default_factory=dict)
    ecs: EcsPolicy = Field(default_factory=EcsPolicy)
    reservations: ReservationPolicy = Field(default_factory=ReservationPolicy)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)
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
        return value
    credentials_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if not credentials_dir:
        return None
    path = Path(credentials_dir) / name.lower()
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    return None
