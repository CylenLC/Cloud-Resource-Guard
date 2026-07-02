from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from cloud_guard.models import ResourceState


@dataclass(frozen=True)
class BillingUsageSample:
    usage_bytes: int
    observed_at: datetime


class Collector(Protocol):
    async def collect(self, resources: list[str] | None = None) -> list[ResourceState]:
        """Collect and normalize cloud states."""
        ...
