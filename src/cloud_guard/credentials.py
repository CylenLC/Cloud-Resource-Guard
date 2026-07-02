from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cloud_guard.config import AliyunConfig, read_secret


@dataclass(frozen=True)
class AlibabaCredentials:
    access_key_id: str
    access_key_secret: str
    security_token: str | None = None
    expires_at: datetime | None = None

    @property
    def temporary(self) -> bool:
        return self.security_token is not None


class CredentialProvider:
    """Load static credentials or maintain an automatically refreshed STS session."""

    def __init__(self, config: AliyunConfig) -> None:
        self.config = config
        self._cached: AlibabaCredentials | None = None
        self._lock = threading.Lock()

    def get(self) -> AlibabaCredentials:
        if self.config.credential_type == "access_key":
            return self._read_static(require_token=False)
        if self.config.credential_type == "sts":
            # Re-read every time so an external rotator can update mounted secrets.
            return self._read_static(require_token=True)
        return self._get_assumed_role()

    def _read_static(self, *, require_token: bool) -> AlibabaCredentials:
        access_key_id = read_secret("ALIBABA_CLOUD_ACCESS_KEY_ID")
        access_key_secret = read_secret("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        security_token = read_secret("ALIBABA_CLOUD_SECURITY_TOKEN")
        if not access_key_id or not access_key_secret:
            raise RuntimeError("Alibaba Cloud credentials are not configured")
        if require_token and not security_token:
            raise RuntimeError("ALIBABA_CLOUD_SECURITY_TOKEN is required for STS credentials")
        return AlibabaCredentials(
            access_key_id=access_key_id,
            access_key_secret=access_key_secret,
            security_token=security_token if require_token else None,
        )

    def _get_assumed_role(self) -> AlibabaCredentials:
        now = datetime.now(UTC)
        refresh_at = now + timedelta(seconds=self.config.refresh_before_expiry_seconds)
        if self._cached and self._cached.expires_at and self._cached.expires_at > refresh_at:
            return self._cached
        with self._lock:
            now = datetime.now(UTC)
            refresh_at = now + timedelta(seconds=self.config.refresh_before_expiry_seconds)
            if self._cached and self._cached.expires_at and self._cached.expires_at > refresh_at:
                return self._cached
            self._cached = self._assume_role()
            return self._cached

    def _assume_role(self) -> AlibabaCredentials:
        try:
            from aliyunsdkcore.client import AcsClient
            from aliyunsdksts.request.v20150401.AssumeRoleRequest import AssumeRoleRequest
        except ImportError as exc:
            raise RuntimeError(
                "install production dependencies with: uv sync --extra aliyun"
            ) from exc

        access_key_id = read_secret("ALIBABA_CLOUD_ACCESS_KEY_ID")
        access_key_secret = read_secret("ALIBABA_CLOUD_ACCESS_KEY_SECRET")
        if not access_key_id or not access_key_secret:
            raise RuntimeError("Alibaba Cloud bootstrap credentials are not configured")
        assert self.config.role_arn is not None

        client = AcsClient(access_key_id, access_key_secret, self.config.sts_region)
        request = AssumeRoleRequest()
        request.set_accept_format("json")
        request.set_RoleArn(self.config.role_arn)
        request.set_RoleSessionName(self.config.role_session_name)
        request.set_DurationSeconds(self.config.sts_duration_seconds)
        payload: dict[str, Any] = json.loads(client.do_action_with_exception(request))
        credentials = payload["Credentials"]
        expires_at = datetime.fromisoformat(
            str(credentials["Expiration"]).replace("Z", "+00:00")
        ).astimezone(UTC)
        return AlibabaCredentials(
            access_key_id=str(credentials["AccessKeyId"]),
            access_key_secret=str(credentials["AccessKeySecret"]),
            security_token=str(credentials["SecurityToken"]),
            expires_at=expires_at,
        )
