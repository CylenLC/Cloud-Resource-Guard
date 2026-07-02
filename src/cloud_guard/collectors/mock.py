from __future__ import annotations

from datetime import timedelta

from cloud_guard.collectors.base import BillingUsageSample
from cloud_guard.config import GuardConfig
from cloud_guard.models import ResourceState, ResourceType, utc_now


class MockCollector:
    """Safe local collector used by development and tests."""

    def __init__(self, config: GuardConfig) -> None:
        self.config = config

    async def collect(self, resources: list[str] | None = None) -> list[ResourceState]:
        now = utc_now()
        package_capacity = 2 * 1024**4
        states = [
            ResourceState(
                resource_type=ResourceType.OSS_ALLOWANCE,
                resource_id="main",
                status="READY",
                metrics={
                    "package_capacity_bytes": package_capacity,
                    "base_usage_bytes": 512 * 1024**3,
                    "allocatable_limit_bytes": int(
                        package_capacity * (1 - self.config.oss.safety_buffer_ratio)
                    ),
                    "soft_limit_bytes": int(
                        package_capacity
                        * (1 - self.config.oss.safety_buffer_ratio)
                        * self.config.oss.soft_limit_ratio
                    ),
                    "package_status": "Available",
                },
                reasons=["mock collector"],
                source="mock:oss_allowance",
                source_observed_at=now,
                expires_at=now + timedelta(seconds=self.config.oss.ttl_seconds),
            ),
            ResourceState(
                resource_type=ResourceType.ACCOUNT,
                resource_id="main",
                status="HEALTHY",
                metrics={"available_amount": 100.0, "currency": "CNY"},
                reasons=["mock collector"],
                source="mock:account",
                source_observed_at=now,
                expires_at=now + timedelta(seconds=self.config.account.ttl_seconds),
            ),
        ]
        for alias, bucket in self.config.buckets.items():
            states.append(
                ResourceState(
                    resource_type=ResourceType.OSS_BUCKET,
                    resource_id=alias,
                    status="READY",
                    metrics={
                        "name": bucket.name,
                        "region": bucket.expected_region,
                        "storage_class": bucket.expected_storage_class,
                        "redundancy": bucket.expected_redundancy,
                    },
                    reasons=["mock collector"],
                    source="mock:oss_bucket",
                    source_observed_at=now,
                    expires_at=now + timedelta(seconds=self.config.oss.ttl_seconds),
                )
            )
        for alias, instance in self.config.ecs.managed_instances.items():
            states.append(
                ResourceState(
                    resource_type=ResourceType.ECS,
                    resource_id=alias,
                    status="RUNNING",
                    metrics={
                        "instance_id": instance.instance_id,
                        "region": instance.region,
                        "lifecycle_status": "RUNNING",
                        "billing_status": "NOT_APPLICABLE",
                        "instance_charge_type": "PrePaid",
                        "stopped_mode": "Not-applicable",
                        "gpu_amount": 1 if instance.expected_gpu else 0,
                    },
                    reasons=["mock collector"],
                    source="mock:ecs",
                    source_observed_at=now,
                    expires_at=now + timedelta(seconds=self.config.ecs.ttl_seconds),
                )
            )
        return states

    async def collect_billing_usage(self, package_instance_id: str) -> BillingUsageSample | None:
        return None
