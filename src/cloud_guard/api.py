from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from cloud_guard.collectors.aliyun import AliyunCollector
from cloud_guard.collectors.mock import MockCollector
from cloud_guard.config import GuardConfig, load_config
from cloud_guard.db import Store
from cloud_guard.models import (
    CheckRequest,
    RefreshRequest,
    ReservationCommit,
    ReservationCreate,
    ReservationExtend,
)
from cloud_guard.scheduler import Scheduler
from cloud_guard.service import AdmissionDenied, GuardService, ReservationError
from cloud_guard.systemd import SystemdNotifier

logger = logging.getLogger(__name__)


def build_service(config: GuardConfig) -> GuardService:
    store = Store(config.storage.database_path)
    store.initialize()
    collector = AliyunCollector(config) if config.collector == "aliyun" else MockCollector(config)
    return GuardService(config, store, collector)


def create_app(config: GuardConfig | None = None) -> FastAPI:
    guard_config = config or load_config()
    service = build_service(guard_config)
    scheduler: Scheduler | None = None
    notifier = SystemdNotifier()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal scheduler
        if not service.store.integrity_ok():
            raise RuntimeError("SQLite integrity check failed")
        if guard_config.server.transport == "unix":
            socket_path = Path(guard_config.server.unix_socket)
            if socket_path.exists():
                socket_path.chmod(0o660)
        scheduler = Scheduler(guard_config, service)
        scheduler.start()
        try:
            try:
                await service.refresh(["all"])
            except Exception as exc:
                logger.error(
                    "initial refresh failed; service remains fail-closed: %s",
                    type(exc).__name__,
                )
            notifier.notify("READY=1")
            yield
        finally:
            notifier.notify("STOPPING=1")
            if scheduler:
                await scheduler.stop()

    app = FastAPI(
        title="Cloud Resource Guard",
        version="0.2.0",
        lifespan=lifespan,
    )
    app.state.guard = service

    @app.exception_handler(AdmissionDenied)
    async def admission_denied(_: Any, exc: AdmissionDenied) -> JSONResponse:
        return JSONResponse(status_code=409, content=exc.decision.model_dump(mode="json"))

    @app.exception_handler(ReservationError)
    async def reservation_error(_: Any, exc: ReservationError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.get("/health/live")
    async def health_live() -> dict[str, str]:
        return {"status": "alive"}

    @app.get("/health/ready")
    async def health_ready() -> dict[str, str]:
        if not service.store.integrity_ok():
            raise HTTPException(status_code=503, detail="database integrity check failed")
        return {"status": "ready"}

    @app.get("/health/status")
    async def health_status() -> dict[str, Any]:
        return {
            "status": "degraded" if service.last_refresh_error else "healthy",
            "last_refresh_at": service.last_refresh_at,
            "last_refresh_error": service.last_refresh_error,
            "states": len(service.list_states()),
        }

    @app.get("/v1/state")
    async def list_state() -> list[dict[str, Any]]:
        return [state.model_dump(mode="json") for state in service.list_states()]

    @app.post("/v1/refresh")
    async def refresh(request: RefreshRequest) -> list[dict[str, Any]]:
        try:
            states = await service.refresh(request.resources)
        except Exception as exc:
            raise HTTPException(status_code=503, detail="cloud refresh failed") from exc
        return [state.model_dump(mode="json") for state in states]

    @app.post("/v1/check")
    async def check(request: CheckRequest) -> dict[str, Any]:
        return (await service.check(request)).model_dump(mode="json")

    @app.get("/v1/events")
    async def list_events(limit: int = 100) -> list[dict[str, Any]]:
        if not 1 <= limit <= 500:
            raise HTTPException(status_code=422, detail="limit must be between 1 and 500")
        return service.store.list_unnotified_events(limit)

    @app.post("/v1/events/{event_id}/ack")
    async def acknowledge_event(event_id: str) -> dict[str, str]:
        if not service.store.mark_event_notified(event_id):
            raise HTTPException(status_code=404, detail="event not found or already acknowledged")
        return {"event_id": event_id, "status": "acknowledged"}

    @app.post("/v1/reservations", status_code=201)
    async def reserve(request: ReservationCreate) -> dict[str, Any]:
        return (await service.reserve(request)).model_dump(mode="json")

    @app.post("/v1/reservations/{reservation_id}/heartbeat")
    async def heartbeat(reservation_id: str) -> dict[str, Any]:
        return service.heartbeat(reservation_id).model_dump(mode="json")

    @app.post("/v1/reservations/{reservation_id}/extend")
    async def extend(reservation_id: str, request: ReservationExtend) -> dict[str, Any]:
        return service.extend(reservation_id, request.additional_bytes).model_dump(mode="json")

    @app.post("/v1/reservations/{reservation_id}/commit")
    async def commit(reservation_id: str, request: ReservationCommit) -> dict[str, Any]:
        reservation, overrun = service.commit(reservation_id, request.actual_growth_bytes)
        return {
            **reservation.model_dump(mode="json"),
            "overrun": overrun,
        }

    @app.post("/v1/reservations/{reservation_id}/release")
    async def release(reservation_id: str) -> dict[str, Any]:
        return service.release(reservation_id).model_dump(mode="json")

    return app


def app_factory() -> FastAPI:
    return create_app()
