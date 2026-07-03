#!/usr/bin/env python3
"""Hermes cron preflight: wake the agent only when Guard has pending events."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sys


class UnixSocketHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str) -> None:
        super().__init__("localhost", timeout=10)
        self.socket_path = socket_path

    def connect(self) -> None:
        connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        connection.connect(self.socket_path)
        self.sock = connection


def main() -> int:
    socket_path = os.environ.get("CLOUD_GUARD_SOCKET", "/run/cloud-guard/guard.sock")
    connection = UnixSocketHTTPConnection(socket_path)
    try:
        connection.request("GET", "/v1/events?limit=100")
        response = connection.getresponse()
        payload = json.loads(response.read())
    except (OSError, json.JSONDecodeError) as exc:
        print(
            json.dumps(
                {
                    "wakeAgent": True,
                    "context": f"Cloud Guard event preflight failed: {type(exc).__name__}",
                }
            )
        )
        return 0
    finally:
        connection.close()

    if response.status >= 400:
        print(
            json.dumps(
                {
                    "wakeAgent": True,
                    "context": f"Cloud Guard event endpoint returned HTTP {response.status}",
                }
            )
        )
        return 0

    if not payload:
        print(json.dumps({"wakeAgent": False}))
        return 0

    event_ids = [event["event_id"] for event in payload]
    print(
        json.dumps(
            {
                "wakeAgent": True,
                "context": f"Cloud Guard has pending events: {', '.join(event_ids)}",
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
