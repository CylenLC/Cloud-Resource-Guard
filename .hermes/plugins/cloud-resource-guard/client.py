from __future__ import annotations

import http.client
import json
import os
import socket
from typing import Any


class GuardAPIError(RuntimeError):
    pass


class UnixSocketHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.settimeout(self.timeout)
        connection.connect(self.socket_path)
        self.sock = connection


def request_json(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> Any:
    socket_path = os.environ.get(
        "CLOUD_GUARD_SOCKET",
        "/run/cloud-guard/guard.sock",
    )
    timeout = float(os.environ.get("CLOUD_GUARD_TIMEOUT_SECONDS", "15"))
    connection = UnixSocketHTTPConnection(socket_path, timeout)
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        raw = response.read()
    except OSError as exc:
        raise GuardAPIError(f"Cloud Guard is unavailable: {type(exc).__name__}") from exc
    finally:
        connection.close()

    try:
        parsed = json.loads(raw) if raw else None
    except json.JSONDecodeError as exc:
        raise GuardAPIError("Cloud Guard returned invalid JSON") from exc

    if response.status >= 400:
        detail = parsed.get("detail") if isinstance(parsed, dict) else None
        message = detail or "request failed"
        raise GuardAPIError(f"Cloud Guard returned HTTP {response.status}: {message}")
    return parsed
