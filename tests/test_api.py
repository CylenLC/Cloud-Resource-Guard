from __future__ import annotations

from fastapi.testclient import TestClient

from cloud_guard.api import create_app


def test_api_check_and_reservation_lifecycle(config) -> None:
    with TestClient(create_app(config)) as client:
        check = client.post(
            "/v1/check",
            json={
                "operation": "write_oss",
                "bucket": "primary-data",
                "estimated_growth_bytes": 4096,
                "caller_id": "test",
            },
        )
        assert check.status_code == 200
        assert check.json()["allowed"] is True

        reserved = client.post(
            "/v1/reservations",
            json={
                "bucket": "primary-data",
                "estimated_growth_bytes": 4096,
                "caller_id": "test",
                "idempotency_key": "api-run-1",
            },
        )
        assert reserved.status_code == 201
        reservation_id = reserved.json()["reservation_id"]

        committed = client.post(
            f"/v1/reservations/{reservation_id}/commit",
            json={"actual_growth_bytes": 4096},
        )
        assert committed.status_code == 200
        assert committed.json()["status"] == "COMMITTED"


def test_health_is_ready(config) -> None:
    with TestClient(create_app(config)) as client:
        response = client.get("/health/ready")
        assert response.status_code == 200
        assert response.json() == {"status": "ready"}


def test_event_delivery_lifecycle(config) -> None:
    app = create_app(config)
    event_id = app.state.guard.store.add_event(
        "TEST_EVENT",
        "test:event",
        "WARNING",
        {"message": "test"},
    )

    with TestClient(app) as client:
        events = client.get("/v1/events")
        assert events.status_code == 200
        assert [event["event_id"] for event in events.json()] == [event_id]

        acknowledged = client.post(f"/v1/events/{event_id}/ack")
        assert acknowledged.status_code == 200
        assert acknowledged.json()["status"] == "acknowledged"

        assert client.get("/v1/events").json() == []
        assert client.post(f"/v1/events/{event_id}/ack").status_code == 404
