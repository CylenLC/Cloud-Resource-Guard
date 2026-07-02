from __future__ import annotations

import threading
from types import TracebackType
from typing import Any, Literal, Self, cast

import httpx

from cloud_guard.models import CheckRequest, Decision, Reservation


class GuardClient:
    def __init__(
        self,
        *,
        unix_socket: str = "/run/cloud-guard/guard.sock",
        base_url: str = "http://cloud-guard",
        timeout: float = 10,
    ) -> None:
        transport = httpx.HTTPTransport(uds=unix_socket) if unix_socket else None
        self._http = httpx.Client(
            transport=transport,
            base_url=base_url,
            timeout=timeout,
        )

    def close(self) -> None:
        self._http.close()

    def check(self, operation: Literal["write_oss", "run_compute"], **parameters: Any) -> Decision:
        request = CheckRequest(operation=operation, **parameters)
        response = self._http.post("/v1/check", json=request.model_dump(mode="json"))
        response.raise_for_status()
        return Decision.model_validate(response.json())

    def reserve_write(
        self,
        *,
        bucket: str,
        estimated_growth_bytes: int,
        idempotency_key: str,
        caller_id: str = "local",
    ) -> WritePermit:
        return WritePermit(
            client=self,
            bucket=bucket,
            estimated_growth_bytes=estimated_growth_bytes,
            idempotency_key=idempotency_key,
            caller_id=caller_id,
        )

    def _post(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        response = self._http.post(path, json=payload)
        if response.status_code == 409:
            body = response.json()
            if isinstance(body, dict) and "verdict" in body:
                raise GuardAdmissionError(Decision.model_validate(body))
        response.raise_for_status()
        return cast(dict[str, Any], response.json())


class WritePermit:
    def __init__(
        self,
        *,
        client: GuardClient,
        bucket: str,
        estimated_growth_bytes: int,
        idempotency_key: str,
        caller_id: str,
    ) -> None:
        self.client = client
        self.bucket = bucket
        self.estimated_growth_bytes = estimated_growth_bytes
        self.idempotency_key = idempotency_key
        self.caller_id = caller_id
        self.reservation: Reservation | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._committed = False

    def __enter__(self) -> Self:
        payload = self.client._post(
            "/v1/reservations",
            {
                "bucket": self.bucket,
                "estimated_growth_bytes": self.estimated_growth_bytes,
                "idempotency_key": self.idempotency_key,
                "caller_id": self.caller_id,
            },
        )
        self.reservation = Reservation.model_validate(payload)
        self._thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        if self.reservation and not self._committed:
            self.client._post(f"/v1/reservations/{self.reservation.reservation_id}/release")

    def commit(self, *, actual_growth_bytes: int) -> dict[str, Any]:
        if not self.reservation:
            raise RuntimeError("write permit is not active")
        payload = self.client._post(
            f"/v1/reservations/{self.reservation.reservation_id}/commit",
            {"actual_growth_bytes": actual_growth_bytes},
        )
        self._committed = True
        self._stop.set()
        return payload

    def extend(self, *, additional_bytes: int) -> Reservation:
        if not self.reservation:
            raise RuntimeError("write permit is not active")
        payload = self.client._post(
            f"/v1/reservations/{self.reservation.reservation_id}/extend",
            {"additional_bytes": additional_bytes},
        )
        self.reservation = Reservation.model_validate(payload)
        return self.reservation

    def _heartbeat_loop(self) -> None:
        assert self.reservation
        while not self._stop.wait(60):
            try:
                self.client._post(f"/v1/reservations/{self.reservation.reservation_id}/heartbeat")
            except httpx.HTTPError:
                # The upload thread remains in control. A subsequent commit or extend
                # will surface lease loss synchronously.
                continue


class GuardAdmissionError(RuntimeError):
    def __init__(self, decision: Decision) -> None:
        super().__init__(", ".join(decision.reason_codes) or "admission denied")
        self.decision = decision
