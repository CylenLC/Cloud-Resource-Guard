from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, cast

import typer

from cloud_guard.api import create_app
from cloud_guard.client import GuardClient
from cloud_guard.config import load_config
from cloud_guard.db import Store

app = typer.Typer(no_args_is_help=True)


def _client(socket: str) -> GuardClient:
    return GuardClient(unix_socket=socket)


@app.command("validate-config")
def validate_config(
    config: Annotated[Path | None, typer.Option("--config")] = None,
) -> None:
    loaded = load_config(config)
    typer.echo(f"valid policy_version={loaded.policy_hash()}")


@app.command()
def state(
    socket: str = typer.Option("/run/cloud-guard/guard.sock"),
) -> None:
    client = _client(socket)
    try:
        response = client._http.get("/v1/state")
        response.raise_for_status()
        typer.echo(json.dumps(response.json(), ensure_ascii=False, indent=2))
    finally:
        client.close()


@app.command()
def refresh(
    socket: str = typer.Option("/run/cloud-guard/guard.sock"),
) -> None:
    client = _client(socket)
    try:
        payload = client._post("/v1/refresh", {"resources": ["all"], "caller_id": "cli"})
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    finally:
        client.close()


@app.command()
def check(
    operation: str,
    bucket: str | None = None,
    estimated_growth_bytes: int | None = None,
    instance: str | None = None,
    estimated_duration_seconds: int | None = None,
    socket: str = typer.Option("/run/cloud-guard/guard.sock"),
) -> None:
    client = _client(socket)
    try:
        decision = client.check(
            cast(Literal["write_oss", "run_compute"], operation),
            bucket=bucket,
            estimated_growth_bytes=estimated_growth_bytes,
            instance=instance,
            estimated_duration_seconds=estimated_duration_seconds,
            caller_id="cli",
        )
        typer.echo(decision.model_dump_json(indent=2))
        if not decision.allowed:
            raise typer.Exit(code=2)
    finally:
        client.close()


@app.command("init-db")
def init_db() -> None:
    config = load_config()
    Store(config.storage.database_path).initialize()
    typer.echo("database initialized")


@app.command()
def backup() -> None:
    config = load_config()
    source_path = Path(config.storage.database_path)
    backup_directory = Path(config.storage.backup_directory)
    backup_directory.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target_path = backup_directory / f"cloud-guard-{timestamp}.db"
    with sqlite3.connect(source_path) as source, sqlite3.connect(target_path) as target:
        source.backup(target)
    cutoff = datetime.now(UTC) - timedelta(days=config.storage.backup_retention_days)
    for candidate in backup_directory.glob("cloud-guard-*.db"):
        modified = datetime.fromtimestamp(candidate.stat().st_mtime, UTC)
        if modified < cutoff:
            candidate.unlink()
    typer.echo(str(target_path))


@app.command("serve")
def serve() -> None:
    import uvicorn

    config = load_config()
    create_app(config)  # Validate before starting uvicorn.
    if config.server.transport == "unix":
        uvicorn.run(
            "cloud_guard.api:app_factory",
            factory=True,
            workers=1,
            log_level="info",
            uds=config.server.unix_socket,
        )
    else:
        uvicorn.run(
            "cloud_guard.api:app_factory",
            factory=True,
            workers=1,
            log_level="info",
            host=config.server.host,
            port=config.server.port,
        )
