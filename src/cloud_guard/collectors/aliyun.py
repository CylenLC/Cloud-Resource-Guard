from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from zoneinfo import ZoneInfo

from cloud_guard.collectors.base import BillingUsageSample
from cloud_guard.config import GuardConfig
from cloud_guard.credentials import AlibabaCredentials, CredentialProvider
from cloud_guard.models import ResourceState, ResourceType, utc_now


class AliyunDependencyError(RuntimeError):
    pass


def _amount_to_bytes(value: str | float, unit: str, binary: bool) -> int:
    base = 1024 if binary else 1000
    factors = {"B": 1, "KB": base, "MB": base**2, "GB": base**3, "TB": base**4}
    return int(Decimal(str(value)) * factors[unit.upper()])


class AliyunCollector:
    """Read-only Alibaba Cloud collector with category-scoped API calls."""

    def __init__(self, config: GuardConfig) -> None:
        self.config = config
        self.credentials = CredentialProvider(config.aliyun)

    async def collect(self, resources: list[str] | None = None) -> list[ResourceState]:
        return await asyncio.to_thread(self._collect_sync, resources or ["all"])

    async def collect_billing_usage(self, package_instance_id: str) -> BillingUsageSample | None:
        return await asyncio.to_thread(self._collect_billing_usage_sync, package_instance_id)

    def _collect_sync(self, resources: list[str]) -> list[ResourceState]:
        requested = set(resources)
        collect_all = "all" in requested
        states: list[ResourceState] = []
        if collect_all or "account" in requested:
            states.append(self._collect_account())
        if collect_all or "oss" in requested:
            states.extend(self._collect_oss())
        if collect_all or "ecs" in requested:
            states.extend(self._collect_ecs())
        return states

    def _collect_account(self) -> ResourceState:
        try:
            from aliyunsdkbssopenapi.request.v20171214.QueryAccountBalanceRequest import (
                QueryAccountBalanceRequest,
            )
        except ImportError as exc:
            raise self._dependency_error() from exc
        now = utc_now()
        request = QueryAccountBalanceRequest()
        data = self._call_json(self._client("cn-hangzhou"), request).get("Data", {})
        available = float(data.get("AvailableAmount", 0))
        currency = data.get("Currency")
        if currency != "CNY":
            status = "UNKNOWN"
        elif available < 0:
            status = "BLOCKED"
        elif available < self.config.account.low_balance_cny:
            status = "LOW_BALANCE"
        else:
            status = "HEALTHY"
        return ResourceState(
            resource_type=ResourceType.ACCOUNT,
            resource_id="main",
            status=status,
            metrics={
                "available_amount": available,
                "available_cash_amount": float(data.get("AvailableCashAmount", 0)),
                "credit_amount": float(data.get("CreditAmount", 0)),
                "currency": currency,
            },
            reasons=[] if currency == "CNY" else ["unsupported account currency"],
            source="aliyun:QueryAccountBalance",
            source_observed_at=now,
            expires_at=now + timedelta(seconds=self.config.account.ttl_seconds),
        )

    def _collect_oss(self) -> list[ResourceState]:
        try:
            import oss2
            from aliyunsdkbssopenapi.request.v20171214.QueryResourcePackageInstancesRequest import (
                QueryResourcePackageInstancesRequest,
            )
            from aliyunsdkecs.request.v20140526.DescribeSnapshotLinksRequest import (
                DescribeSnapshotLinksRequest,
            )
        except ImportError as exc:
            raise self._dependency_error() from exc

        credentials = self.credentials.get()
        now = utc_now()
        package_request = QueryResourcePackageInstancesRequest()
        package_request.set_ProductCode(self.config.oss.product_code)
        package_request.set_PageSize(300)
        package_payload = self._call_json(self._client("cn-hangzhou"), package_request)
        packages = package_payload.get("Data", {}).get("Instances", {}).get("Instance", [])
        package = self._select_package(packages)
        package_capacity = _amount_to_bytes(
            package["TotalAmount"],
            package["TotalAmountUnit"],
            self.config.oss.binary_capacity_units,
        )

        auth = self._oss_auth(oss2, credentials)
        service = oss2.Service(
            auth,
            "https://oss-cn-hangzhou.aliyuncs.com",
            region="cn-hangzhou",
        )
        bucket_names: list[str] = []
        marker = ""
        while True:
            result = service.list_buckets(marker=marker, max_keys=100)
            bucket_names.extend(item.name for item in result.buckets)
            if not result.is_truncated:
                break
            marker = result.next_marker

        states: list[ResourceState] = []
        eligible_oss_bytes = 0
        source_times: list[datetime] = []
        bucket_by_name = {item.name: alias for alias, item in self.config.buckets.items()}
        for name in bucket_names:
            initial = oss2.Bucket(
                auth,
                "https://oss-cn-hangzhou.aliyuncs.com",
                name,
                region="cn-hangzhou",
            )
            info = self._bucket_info(initial.get_bucket_info())
            region = str(info.location).removeprefix("oss-")
            bucket = oss2.Bucket(
                auth,
                f"https://oss-{region}.aliyuncs.com",
                name,
                region=region,
            )
            redundancy = getattr(info, "data_redundancy_type", "LRS")
            stat = bucket.get_bucket_stat()
            source_time = datetime.fromtimestamp(
                int(getattr(stat, "last_modified_time", now.timestamp())), UTC
            )
            source_times.append(source_time)
            standard_bytes = int(
                getattr(
                    stat,
                    "standard_storage",
                    getattr(stat, "storage_size_in_bytes", 0),
                )
            )
            eligible = region.startswith("cn-") and region != "cn-hongkong" and redundancy == "LRS"
            if eligible:
                eligible_oss_bytes += standard_bytes
            if alias := bucket_by_name.get(name):
                configured = self.config.buckets[alias]
                storage_class = getattr(info, "storage_class", "Standard")
                matches = (
                    region == configured.expected_region
                    and redundancy == configured.expected_redundancy
                    and storage_class == configured.expected_storage_class
                )
                states.append(
                    ResourceState(
                        resource_type=ResourceType.OSS_BUCKET,
                        resource_id=alias,
                        status="READY" if matches else "BLOCKED",
                        metrics={
                            "name": name,
                            "region": region,
                            "storage_class": storage_class,
                            "redundancy": redundancy,
                            "standard_storage_bytes": standard_bytes,
                        },
                        reasons=(
                            [] if matches else ["bucket attributes differ from configuration"]
                        ),
                        source="aliyun:GetBucketInfo+GetBucketStat",
                        source_observed_at=source_time,
                        expires_at=now + timedelta(seconds=self.config.oss.ttl_seconds),
                    )
                )

        snapshot_bytes = 0
        for region_id in self._mainland_regions():
            page = 1
            while True:
                request = DescribeSnapshotLinksRequest()
                request.set_PageNumber(page)
                request.set_PageSize(100)
                payload = self._call_json(self._client(region_id), request)
                links = payload.get("SnapshotLinks", {}).get("SnapshotLink", [])
                for link in links:
                    if str(link.get("Category", "standard")).lower() == "standard":
                        snapshot_bytes += int(link.get("TotalSize", 0))
                if page * 100 >= int(payload.get("TotalCount", 0)):
                    break
                page += 1

        base_usage = eligible_oss_bytes + snapshot_bytes
        allocatable = int(package_capacity * (1 - self.config.oss.safety_buffer_ratio))
        soft_limit = int(allocatable * self.config.oss.soft_limit_ratio)
        status = (
            "BLOCKED"
            if base_usage >= allocatable
            else "NEAR_LIMIT"
            if base_usage >= soft_limit
            else "READY"
        )
        states.append(
            ResourceState(
                resource_type=ResourceType.OSS_ALLOWANCE,
                resource_id="main",
                status=status,
                metrics={
                    "package_capacity_bytes": package_capacity,
                    "base_usage_bytes": base_usage,
                    "eligible_oss_bytes": eligible_oss_bytes,
                    "eligible_snapshot_bytes": snapshot_bytes,
                    "allocatable_limit_bytes": allocatable,
                    "soft_limit_bytes": soft_limit,
                    "package_status": package.get("Status"),
                    "package_expiry_time": package.get("ExpiryTime"),
                    "package_instance_id": package.get("InstanceId"),
                },
                source="aliyun:resource-inventory",
                # The oldest OSS watermark is conservative for pending-growth reconciliation.
                source_observed_at=min(source_times, default=now),
                expires_at=now + timedelta(seconds=self.config.oss.ttl_seconds),
            )
        )
        return states

    def _collect_ecs(self) -> list[ResourceState]:
        try:
            from aliyunsdkecs.request.v20140526.DescribeInstancesRequest import (
                DescribeInstancesRequest,
            )
        except ImportError as exc:
            raise self._dependency_error() from exc
        now = utc_now()
        states: list[ResourceState] = []
        for alias, managed in self.config.ecs.managed_instances.items():
            request = DescribeInstancesRequest()
            request.set_InstanceIds(json.dumps([managed.instance_id]))
            instances = (
                self._call_json(self._client(managed.region), request)
                .get("Instances", {})
                .get("Instance", [])
            )
            if not instances:
                states.append(self._unknown_ecs(alias, managed.instance_id, now))
                continue
            instance = instances[0]
            lifecycle = str(instance.get("Status", "Unknown")).upper()
            charge_type = instance.get("InstanceChargeType")
            stopped_mode = instance.get("StoppedMode")
            locks_payload = instance.get("OperationLocks", {})
            operation_locks = (
                locks_payload.get("LockReason", [])
                if isinstance(locks_payload, dict)
                else locks_payload
            )
            contradiction = charge_type == "PrePaid" and stopped_mode == "StopCharging"
            if contradiction:
                billing_status = "UNKNOWN"
            elif charge_type == "PrePaid":
                billing_status = "NOT_APPLICABLE"
            elif stopped_mode == "StopCharging":
                billing_status = "SAVING"
            elif stopped_mode == "KeepCharging":
                billing_status = "CHARGING"
            else:
                billing_status = "UNKNOWN"
            states.append(
                ResourceState(
                    resource_type=ResourceType.ECS,
                    resource_id=alias,
                    status=lifecycle,
                    metrics={
                        "instance_id": managed.instance_id,
                        "region": managed.region,
                        "lifecycle_status": lifecycle,
                        "billing_status": billing_status,
                        "instance_charge_type": charge_type,
                        "stopped_mode": stopped_mode,
                        "gpu_amount": int(instance.get("GPUAmount", 0)),
                        "expired_time": instance.get("ExpiredTime"),
                        "operation_locks": operation_locks,
                    },
                    reasons=(["PrePaid + StopCharging contradiction"] if contradiction else []),
                    source="aliyun:DescribeInstances",
                    source_observed_at=now,
                    expires_at=now + timedelta(seconds=self.config.ecs.ttl_seconds),
                    raw={
                        "InstanceChargeType": charge_type,
                        "Status": instance.get("Status"),
                        "StoppedMode": stopped_mode,
                    },
                )
            )
        return states

    def _collect_billing_usage_sync(self, package_instance_id: str) -> BillingUsageSample | None:
        try:
            from aliyunsdkbssopenapi.request.v20171214.QueryDPUtilizationDetailRequest import (
                QueryDPUtilizationDetailRequest,
            )
        except ImportError as exc:
            raise self._dependency_error() from exc
        end = utc_now()
        start = end - timedelta(hours=6)
        token: str | None = None
        details: list[dict[str, Any]] = []
        while True:
            request = QueryDPUtilizationDetailRequest()
            request.set_InstanceId(package_instance_id)
            request.set_ProdCode("oss")
            request.set_IncludeShare(False)
            request.set_StartTime(start.strftime("%Y-%m-%d %H:%M:%S"))
            request.set_EndTime(end.strftime("%Y-%m-%d %H:%M:%S"))
            request.set_Limit(300)
            if token:
                request.set_LastToken(token)
            data = self._call_json(self._client("cn-hangzhou"), request).get("Data", {})
            details.extend(data.get("DetailList", {}).get("DetailList", []))
            token = data.get("NextToken")
            if not token:
                break
        if not details:
            return None
        timezone = ZoneInfo(self.config.scheduler.timezone)
        dated = [
            (
                datetime.strptime(str(item["DeductDate"]), "%Y/%m/%d %H:%M").replace(
                    tzinfo=timezone
                ),
                item,
            )
            for item in details
        ]
        latest_time = max(item[0] for item in dated)
        latest_text = next(
            str(item["DeductDate"]) for timestamp, item in dated if timestamp == latest_time
        )
        latest = [item for item in details if str(item["DeductDate"]) == latest_text]
        usage_gib = sum(Decimal(str(item.get("DeductMeasure", 0))) for item in latest)
        return BillingUsageSample(
            usage_bytes=int(usage_gib * 1024**3),
            observed_at=latest_time.astimezone(UTC),
        )

    def _mainland_regions(self) -> list[str]:
        try:
            from aliyunsdkecs.request.v20140526.DescribeRegionsRequest import (
                DescribeRegionsRequest,
            )
        except ImportError as exc:
            raise self._dependency_error() from exc
        payload = self._call_json(self._client("cn-hangzhou"), DescribeRegionsRequest())
        regions = payload.get("Regions", {}).get("Region", [])
        return [
            region["RegionId"]
            for region in regions
            if region["RegionId"].startswith("cn-") and region["RegionId"] != "cn-hongkong"
        ]

    def _client(self, region: str) -> Any:
        try:
            from aliyunsdkcore.auth.credentials import StsTokenCredential
            from aliyunsdkcore.client import AcsClient
        except ImportError as exc:
            raise self._dependency_error() from exc
        credentials = self.credentials.get()
        if credentials.security_token:
            credential = StsTokenCredential(
                sts_access_key_id=credentials.access_key_id,
                sts_access_key_secret=credentials.access_key_secret,
                sts_token=credentials.security_token,
            )
            return AcsClient(region_id=region, credential=credential)
        return AcsClient(credentials.access_key_id, credentials.access_key_secret, region)

    @staticmethod
    def _oss_auth(oss2: Any, credentials: AlibabaCredentials) -> Any:
        if credentials.security_token:
            return oss2.StsAuth(
                credentials.access_key_id,
                credentials.access_key_secret,
                credentials.security_token,
                auth_version="v4",
            )
        return oss2.AuthV4(credentials.access_key_id, credentials.access_key_secret)

    def _select_package(self, packages: list[dict[str, Any]]) -> dict[str, Any]:
        wanted_id = self.config.oss.resource_package_instance_id
        candidates = [
            item
            for item in packages
            if item.get("Status") == "Available"
            and (not wanted_id or item.get("InstanceId") == wanted_id)
            and self.config.oss.expected_package_type_contains in str(item.get("PackageType", ""))
        ]
        if len(candidates) != 1:
            raise RuntimeError(
                f"expected one matching OSS resource package, found {len(candidates)}"
            )
        return candidates[0]

    @staticmethod
    def _call_json(client: Any, request: Any) -> dict[str, Any]:
        request.set_accept_format("json")
        return cast(
            dict[str, Any],
            json.loads(client.do_action_with_exception(request)),
        )

    @staticmethod
    def _bucket_info(result: Any) -> Any:
        """Normalize OSS SDK bucket-info results across supported versions."""
        return getattr(result, "bucket", result)

    @staticmethod
    def _dependency_error() -> AliyunDependencyError:
        return AliyunDependencyError("install production dependencies with: uv sync --extra aliyun")

    def _unknown_ecs(self, alias: str, instance_id: str, now: datetime) -> ResourceState:
        return ResourceState(
            resource_type=ResourceType.ECS,
            resource_id=alias,
            status="UNKNOWN",
            metrics={"instance_id": instance_id},
            reasons=["managed instance was not returned by DescribeInstances"],
            source="aliyun:DescribeInstances",
            source_observed_at=now,
            expires_at=now + timedelta(seconds=self.config.ecs.ttl_seconds),
            confidence="LOW",
        )
