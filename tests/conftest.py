from __future__ import annotations

from pathlib import Path

import pytest

from cloud_guard.config import GuardConfig


@pytest.fixture
def config(tmp_path: Path) -> GuardConfig:
    return GuardConfig.model_validate(
        {
            "environment": "test",
            "collector": "mock",
            "buckets": {
                "primary-data": {
                    "name": "test-bucket",
                    "expected_region": "cn-beijing",
                }
            },
            "ecs": {
                "managed_instances": {
                    "gpu-main": {
                        "instance_id": "i-test",
                        "region": "cn-beijing",
                        "expected_gpu": True,
                    }
                }
            },
            "storage": {
                "database_path": str(tmp_path / "guard.db"),
                "backup_directory": str(tmp_path / "backups"),
            },
            "server": {"transport": "tcp"},
        }
    )
