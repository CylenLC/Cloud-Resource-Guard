from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

PLUGIN_DIRECTORY = Path(__file__).parents[1] / ".hermes" / "plugins" / "cloud-resource-guard"


def load_plugin() -> Any:
    name = "cloud_resource_guard_hermes_plugin"
    spec = importlib.util.spec_from_file_location(
        name,
        PLUGIN_DIRECTORY / "__init__.py",
        submodule_search_locations=[str(PLUGIN_DIRECTORY)],
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class FakeContext:
    def __init__(self) -> None:
        self.tools: list[str] = []
        self.skills: list[str] = []

    def register_tool(self, *, name: str, **_: Any) -> None:
        self.tools.append(name)

    def register_skill(self, name: str, _: Path) -> None:
        self.skills.append(name)


def test_plugin_registers_read_only_guard_tools() -> None:
    plugin = load_plugin()
    context = FakeContext()

    plugin.register(context)

    assert context.tools == [
        "cloud_guard_state",
        "cloud_guard_refresh",
        "cloud_guard_check",
        "cloud_guard_events",
        "cloud_guard_ack_event",
    ]
    assert context.skills == ["operations"]


def test_plugin_check_forwards_to_guard(monkeypatch) -> None:
    plugin = load_plugin()
    calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def fake_request(
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        calls.append((method, path, payload))
        return {"allowed": False, "verdict": "DENY"}

    monkeypatch.setattr(plugin.tools, "request_json", fake_request)
    result = json.loads(
        plugin.tools.check(
            {
                "operation": "write_oss",
                "bucket": "primary-data",
                "estimated_growth_bytes": 1024,
            }
        )
    )

    assert result["data"]["allowed"] is False
    assert calls == [
        (
            "POST",
            "/v1/check",
            {
                "operation": "write_oss",
                "bucket": "primary-data",
                "estimated_growth_bytes": 1024,
                "caller_id": "hermes",
            },
        )
    ]
