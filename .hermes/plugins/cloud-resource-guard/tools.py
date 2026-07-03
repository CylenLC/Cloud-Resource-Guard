from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

from .client import GuardAPIError, request_json


def _result(call: Any) -> str:
    try:
        return json.dumps({"ok": True, "data": call()}, ensure_ascii=False)
    except (GuardAPIError, TypeError, ValueError) as exc:
        return json.dumps(
            {"ok": False, "error": str(exc), "error_type": type(exc).__name__},
            ensure_ascii=False,
        )


def state(args: dict[str, Any], **_: Any) -> str:
    def call() -> list[dict[str, Any]]:
        states = request_json("GET", "/v1/state")
        resource_type = args.get("resource_type")
        resource_id = args.get("resource_id")
        return [
            item
            for item in states
            if (resource_type is None or item["resource_type"] == resource_type)
            and (resource_id is None or item["resource_id"] == resource_id)
        ]

    return _result(call)


def refresh(args: dict[str, Any], **_: Any) -> str:
    resources = args.get("resources") or ["all"]
    return _result(
        lambda: request_json(
            "POST",
            "/v1/refresh",
            {"resources": resources, "caller_id": "hermes"},
        )
    )


def check(args: dict[str, Any], **_: Any) -> str:
    payload = {**args, "caller_id": args.get("caller_id") or "hermes"}
    return _result(lambda: request_json("POST", "/v1/check", payload))


def events(args: dict[str, Any], **_: Any) -> str:
    limit = int(args.get("limit", 100))
    return _result(lambda: request_json("GET", f"/v1/events?limit={limit}"))


def acknowledge_event(args: dict[str, Any], **_: Any) -> str:
    event_id = quote(str(args["event_id"]), safe="")
    return _result(lambda: request_json("POST", f"/v1/events/{event_id}/ack", {}))
