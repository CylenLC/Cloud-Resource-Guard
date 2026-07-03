from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import cloud_guard.credentials as credential_module
from cloud_guard.collectors.aliyun import AliyunCollector
from cloud_guard.config import AliyunConfig
from cloud_guard.credentials import AlibabaCredentials, CredentialProvider


def test_static_sts_credentials_are_reloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        "ALIBABA_CLOUD_ACCESS_KEY_ID": "STS.first",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "first-secret",
        "ALIBABA_CLOUD_SECURITY_TOKEN": "first-token",
    }
    monkeypatch.setattr(credential_module, "read_secret", values.get)
    provider = CredentialProvider(AliyunConfig(credential_type="sts"))

    assert provider.get().security_token == "first-token"
    values["ALIBABA_CLOUD_SECURITY_TOKEN"] = "second-token"
    assert provider.get().security_token == "second-token"


def test_static_sts_requires_security_token(monkeypatch: pytest.MonkeyPatch) -> None:
    values = {
        "ALIBABA_CLOUD_ACCESS_KEY_ID": "STS.example",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "secret",
    }
    monkeypatch.setattr(credential_module, "read_secret", values.get)

    with pytest.raises(RuntimeError, match="SECURITY_TOKEN"):
        CredentialProvider(AliyunConfig(credential_type="sts")).get()


def test_assumed_role_credentials_are_cached_until_refresh_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = CredentialProvider(
        AliyunConfig(
            credential_type="ram_role_arn",
            role_arn="acs:ram::1234567890123456:role/cloud-guard-readonly",
        )
    )
    calls = 0

    def assume_role() -> AlibabaCredentials:
        nonlocal calls
        calls += 1
        return AlibabaCredentials(
            access_key_id="STS.assumed",
            access_key_secret="secret",
            security_token="token",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

    monkeypatch.setattr(provider, "_assume_role", assume_role)

    assert provider.get().temporary
    assert provider.get().temporary
    assert calls == 1


def test_role_arn_is_required_for_automatic_sts() -> None:
    with pytest.raises(ValueError, match="role_arn"):
        AliyunConfig(credential_type="ram_role_arn")


def test_assume_role_response_becomes_temporary_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from aliyunsdkcore.client import AcsClient

    values = {
        "ALIBABA_CLOUD_ACCESS_KEY_ID": "bootstrap-id",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET": "bootstrap-secret",
    }
    monkeypatch.setattr(credential_module, "read_secret", values.get)
    monkeypatch.setattr(
        AcsClient,
        "do_action_with_exception",
        lambda *_: json.dumps(
            {
                "Credentials": {
                    "AccessKeyId": "STS.assumed",
                    "AccessKeySecret": "temporary-secret",
                    "SecurityToken": "temporary-token",
                    "Expiration": "2099-01-01T00:00:00Z",
                }
            }
        ).encode(),
    )
    provider = CredentialProvider(
        AliyunConfig(
            credential_type="ram_role_arn",
            role_arn="acs:ram::1234567890123456:role/cloud-guard-readonly",
        )
    )

    credentials = provider.get()

    assert credentials.access_key_id == "STS.assumed"
    assert credentials.security_token == "temporary-token"
    assert credentials.expires_at == datetime(2099, 1, 1, tzinfo=UTC)


def test_collector_uses_sts_signers_for_openapi_and_oss(config, monkeypatch) -> None:
    import oss2

    collector = AliyunCollector(config)
    temporary = AlibabaCredentials(
        access_key_id="STS.example",
        access_key_secret="secret",
        security_token="token",
    )
    monkeypatch.setattr(collector.credentials, "get", lambda: temporary)

    client = collector._client("cn-beijing")
    assert type(client._signer).__name__ == "StsTokenSigner"
    assert collector._oss_auth(oss2, temporary).auth_version() == "v4"
