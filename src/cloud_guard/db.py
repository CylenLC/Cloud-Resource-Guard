from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from cloud_guard.models import Decision, Reservation, ResourceState, utc_now

SCHEMA = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = FULL;

CREATE TABLE IF NOT EXISTS resource_states (
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    source_observed_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    PRIMARY KEY (resource_type, resource_id)
);

CREATE TABLE IF NOT EXISTS observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    observed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    request_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    allowed INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    caller_id TEXT NOT NULL,
    input_json TEXT NOT NULL,
    output_json TEXT NOT NULL,
    policy_version TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reservations (
    reservation_id TEXT PRIMARY KEY,
    bucket TEXT NOT NULL,
    caller_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    reserved_bytes INTEGER NOT NULL,
    actual_bytes INTEGER,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    max_expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (caller_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS pending_growth (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reservation_id TEXT NOT NULL UNIQUE,
    bucket TEXT NOT NULL,
    growth_bytes INTEGER NOT NULL,
    committed_at TEXT NOT NULL,
    reconciled_at TEXT,
    FOREIGN KEY (reservation_id) REFERENCES reservations(reservation_id)
);

CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    severity TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    notified_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_events_fingerprint ON events(fingerprint, created_at);
CREATE INDEX IF NOT EXISTS idx_observations_time ON observations(observed_at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


class Store:
    def __init__(self, database_path: str) -> None:
        self.database_path = database_path

    def initialize(self) -> None:
        path = Path(self.database_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(SCHEMA)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.database_path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
        finally:
            connection.close()

    def integrity_ok(self) -> bool:
        with self.connect() as connection:
            result = connection.execute("PRAGMA quick_check").fetchone()
            return bool(result and result[0] == "ok")

    def put_state(self, state: ResourceState) -> None:
        payload = state.model_dump_json()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                connection.execute(
                    """
                    INSERT INTO resource_states (
                        resource_type, resource_id, status, payload_json,
                        source_observed_at, fetched_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(resource_type, resource_id) DO UPDATE SET
                        status=excluded.status,
                        payload_json=excluded.payload_json,
                        source_observed_at=excluded.source_observed_at,
                        fetched_at=excluded.fetched_at,
                        expires_at=excluded.expires_at
                    """,
                    (
                        state.resource_type.value,
                        state.resource_id,
                        state.status,
                        payload,
                        _iso(state.source_observed_at),
                        _iso(state.fetched_at),
                        _iso(state.expires_at),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO observations (
                        resource_type, resource_id, status, payload_json, observed_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        state.resource_type.value,
                        state.resource_id,
                        state.status,
                        payload,
                        _iso(state.fetched_at),
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

    def get_state(self, resource_type: str, resource_id: str) -> ResourceState | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT payload_json FROM resource_states
                WHERE resource_type = ? AND resource_id = ?
                """,
                (resource_type, resource_id),
            ).fetchone()
        return ResourceState.model_validate_json(row["payload_json"]) if row else None

    def list_states(self) -> list[ResourceState]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT payload_json FROM resource_states ORDER BY resource_type, resource_id"
            ).fetchall()
        return [ResourceState.model_validate_json(row["payload_json"]) for row in rows]

    def record_decision(self, decision: Decision, request: dict[str, Any], caller_id: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO decisions (
                    request_id, operation, allowed, verdict, caller_id,
                    input_json, output_json, policy_version, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    decision.request_id,
                    decision.operation,
                    int(decision.allowed),
                    decision.verdict.value,
                    caller_id,
                    json.dumps(request, ensure_ascii=False, default=str),
                    decision.model_dump_json(),
                    decision.policy_version,
                    _iso(decision.created_at),
                ),
            )

    def usage_ledger(self) -> tuple[int, int]:
        now = _iso(utc_now())
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE reservations SET status = 'EXPIRED', updated_at = ?
                WHERE status = 'ACTIVE' AND expires_at <= ?
                """,
                (now, now),
            )
            active = connection.execute(
                "SELECT COALESCE(SUM(reserved_bytes), 0) FROM reservations WHERE status='ACTIVE'"
            ).fetchone()[0]
            pending = connection.execute(
                """
                SELECT COALESCE(SUM(growth_bytes), 0)
                FROM pending_growth WHERE reconciled_at IS NULL
                """
            ).fetchone()[0]
        return int(active), int(pending)

    def create_reservation(
        self,
        *,
        bucket: str,
        caller_id: str,
        idempotency_key: str,
        reserved_bytes: int,
        initial_ttl_seconds: int,
        maximum_lease_seconds: int,
        base_usage_bytes: int,
        allocatable_limit_bytes: int,
    ) -> tuple[Reservation | None, str | None]:
        now = utc_now()
        expires = now + timedelta(seconds=initial_ttl_seconds)
        max_expires = now + timedelta(seconds=maximum_lease_seconds)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = connection.execute(
                    """
                    SELECT * FROM reservations
                    WHERE caller_id = ? AND idempotency_key = ?
                    """,
                    (caller_id, idempotency_key),
                ).fetchone()
                if existing:
                    connection.commit()
                    return self._row_to_reservation(existing), None

                now_iso = _iso(now)
                connection.execute(
                    """
                    UPDATE reservations SET status='EXPIRED', updated_at=?
                    WHERE status='ACTIVE' AND expires_at <= ?
                    """,
                    (now_iso, now_iso),
                )
                active = int(
                    connection.execute(
                        """
                        SELECT COALESCE(SUM(reserved_bytes), 0)
                        FROM reservations WHERE status='ACTIVE'
                        """
                    ).fetchone()[0]
                )
                pending = int(
                    connection.execute(
                        """
                        SELECT COALESCE(SUM(growth_bytes), 0)
                        FROM pending_growth WHERE reconciled_at IS NULL
                        """
                    ).fetchone()[0]
                )
                projected = base_usage_bytes + active + pending + reserved_bytes
                if projected > allocatable_limit_bytes:
                    connection.rollback()
                    return None, "OSS_ALLOWANCE_EXCEEDED"

                reservation_id = f"rsv_{uuid.uuid4().hex}"
                connection.execute(
                    """
                    INSERT INTO reservations (
                        reservation_id, bucket, caller_id, idempotency_key,
                        reserved_bytes, status, created_at, expires_at,
                        max_expires_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
                    """,
                    (
                        reservation_id,
                        bucket,
                        caller_id,
                        idempotency_key,
                        reserved_bytes,
                        now_iso,
                        _iso(expires),
                        _iso(max_expires),
                        now_iso,
                    ),
                )
                row = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id = ?",
                    (reservation_id,),
                ).fetchone()
                connection.commit()
                return self._row_to_reservation(row), None
            except Exception:
                connection.rollback()
                raise

    def heartbeat(self, reservation_id: str, ttl_seconds: int) -> Reservation | None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
                ).fetchone()
                if not row or row["status"] != "ACTIVE":
                    connection.rollback()
                    return None
                max_expires = datetime.fromisoformat(row["max_expires_at"])
                expires = min(now + timedelta(seconds=ttl_seconds), max_expires)
                if expires <= now:
                    connection.execute(
                        """
                        UPDATE reservations SET status='EXPIRED', updated_at=?
                        WHERE reservation_id=?
                        """,
                        (_iso(now), reservation_id),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE reservations SET expires_at=?, updated_at=?
                        WHERE reservation_id=?
                        """,
                        (_iso(expires), _iso(now), reservation_id),
                    )
                updated = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
                ).fetchone()
                connection.commit()
                return self._row_to_reservation(updated)
            except Exception:
                connection.rollback()
                raise

    def extend_reservation(
        self,
        reservation_id: str,
        additional_bytes: int,
        base_usage_bytes: int,
        allocatable_limit_bytes: int,
    ) -> tuple[Reservation | None, str | None]:
        now = utc_now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
                ).fetchone()
                if not row or row["status"] != "ACTIVE":
                    connection.rollback()
                    return None, "RESERVATION_NOT_ACTIVE"
                active = int(
                    connection.execute(
                        """
                        SELECT COALESCE(SUM(reserved_bytes), 0)
                        FROM reservations WHERE status='ACTIVE'
                        """
                    ).fetchone()[0]
                )
                pending = int(
                    connection.execute(
                        """
                        SELECT COALESCE(SUM(growth_bytes), 0)
                        FROM pending_growth WHERE reconciled_at IS NULL
                        """
                    ).fetchone()[0]
                )
                if base_usage_bytes + active + pending + additional_bytes > allocatable_limit_bytes:
                    connection.rollback()
                    return None, "OSS_ALLOWANCE_EXCEEDED"
                connection.execute(
                    """
                    UPDATE reservations
                    SET reserved_bytes=reserved_bytes + ?, updated_at=?
                    WHERE reservation_id=?
                    """,
                    (additional_bytes, _iso(now), reservation_id),
                )
                updated = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
                ).fetchone()
                connection.commit()
                return self._row_to_reservation(updated), None
            except Exception:
                connection.rollback()
                raise

    def commit_reservation(
        self, reservation_id: str, actual_growth_bytes: int
    ) -> tuple[Reservation | None, bool]:
        now = utc_now()
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
                ).fetchone()
                if not row or row["status"] != "ACTIVE":
                    connection.rollback()
                    return None, False
                overrun = actual_growth_bytes > int(row["reserved_bytes"])
                connection.execute(
                    """
                    UPDATE reservations
                    SET status='COMMITTED', actual_bytes=?, updated_at=?
                    WHERE reservation_id=?
                    """,
                    (actual_growth_bytes, _iso(now), reservation_id),
                )
                connection.execute(
                    """
                    INSERT INTO pending_growth (
                        reservation_id, bucket, growth_bytes, committed_at
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (reservation_id, row["bucket"], actual_growth_bytes, _iso(now)),
                )
                updated = connection.execute(
                    "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
                ).fetchone()
                connection.commit()
                return self._row_to_reservation(updated), overrun
            except Exception:
                connection.rollback()
                raise

    def release_reservation(self, reservation_id: str) -> Reservation | None:
        now = utc_now()
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE reservations SET status='RELEASED', updated_at=?
                WHERE reservation_id=? AND status='ACTIVE'
                """,
                (_iso(now), reservation_id),
            )
            row = connection.execute(
                "SELECT * FROM reservations WHERE reservation_id=?", (reservation_id,)
            ).fetchone()
        return self._row_to_reservation(row) if row else None

    def reconcile_growth(self, source_observed_at: datetime) -> int:
        """Clear growth only after the cloud observation watermark passes its commit."""
        now = utc_now()
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE pending_growth SET reconciled_at=?
                WHERE reconciled_at IS NULL AND committed_at <= ?
                """,
                (_iso(now), _iso(source_observed_at)),
            )
            return cursor.rowcount

    def get_setting(self, key: str) -> Any | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value_json FROM settings WHERE key=?", (key,)
            ).fetchone()
        return json.loads(row["value_json"]) if row else None

    def set_setting(self, key: str, value: Any) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json=excluded.value_json,
                    updated_at=excluded.updated_at
                """,
                (key, json.dumps(value, default=str), _iso(utc_now())),
            )

    def add_event(
        self,
        event_type: str,
        fingerprint: str,
        severity: str,
        payload: dict[str, Any],
        dedupe_seconds: int = 300,
    ) -> str:
        now = utc_now()
        cutoff = now - timedelta(seconds=dedupe_seconds)
        with self.connect() as connection:
            existing = connection.execute(
                """
                SELECT event_id FROM events
                WHERE fingerprint=?
                  AND (notified_at IS NULL OR created_at >= ?)
                ORDER BY created_at DESC LIMIT 1
                """,
                (fingerprint, _iso(cutoff)),
            ).fetchone()
            if existing:
                return str(existing["event_id"])
            event_id = f"evt_{uuid.uuid4().hex}"
            connection.execute(
                """
                INSERT INTO events (
                    event_id, event_type, fingerprint, severity,
                    payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    event_type,
                    fingerprint,
                    severity,
                    json.dumps(payload, ensure_ascii=False, default=str),
                    _iso(now),
                ),
            )
        return event_id

    def list_unnotified_events(self, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM events
                WHERE notified_at IS NULL
                ORDER BY created_at ASC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "fingerprint": row["fingerprint"],
                "severity": row["severity"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def mark_event_notified(self, event_id: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE events SET notified_at=? WHERE event_id=? AND notified_at IS NULL",
                (_iso(utc_now()), event_id),
            )
        return cursor.rowcount == 1

    def prune(self, observation_days: int, audit_days: int) -> None:
        observation_cutoff = utc_now() - timedelta(days=observation_days)
        audit_cutoff = utc_now() - timedelta(days=audit_days)
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM observations WHERE observed_at < ?", (_iso(observation_cutoff),)
            )
            connection.execute("DELETE FROM decisions WHERE created_at < ?", (_iso(audit_cutoff),))
            connection.execute("DELETE FROM events WHERE created_at < ?", (_iso(audit_cutoff),))

    @staticmethod
    def _row_to_reservation(row: sqlite3.Row) -> Reservation:
        return Reservation(
            reservation_id=row["reservation_id"],
            bucket=row["bucket"],
            caller_id=row["caller_id"],
            idempotency_key=row["idempotency_key"],
            reserved_bytes=row["reserved_bytes"],
            actual_bytes=row["actual_bytes"],
            status=row["status"],
            created_at=datetime.fromisoformat(row["created_at"]),
            expires_at=datetime.fromisoformat(row["expires_at"]),
            max_expires_at=datetime.fromisoformat(row["max_expires_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )
