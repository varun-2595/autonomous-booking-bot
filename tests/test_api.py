"""Integration tests for FastAPI admin and health endpoints."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from h1b_agent.api import create_app
from h1b_agent.config import Settings
from h1b_agent.models import AppointmentType
from tests.conftest import future_slot


def test_api_manual_mode_workflow_and_auth_controls(tmp_path: Path) -> None:
    settings = Settings(
        portal_adapter="manual",
        database_url=f"sqlite:///{tmp_path / 'api.db'}",
        evidence_dir=str(tmp_path / "evidence"),
        authorized_operator_ids=["admin-1"],
        admin_api_token="secret-admin-token",
        pairing_rules_verified=True,
    )
    app = create_app(settings=settings)
    client = TestClient(app)
    headers = {"X-Admin-Token": "secret-admin-token"}

    assert client.get("/health").status_code == 200
    # Sensitive GET endpoints require the same admin token as write operations.
    assert client.get("/status").status_code == 401
    status = client.get("/status", headers=headers).json()
    assert status["adapter"] == "manual-snapshot"
    assert status["compliance"]["polling_permitted"] is False
    assert status["compliance"]["booking_permitted"] is False

    # Unauthenticated write rejected
    assert client.post("/stop", json={"actor": "admin-1"}).status_code == 401

    ofc = future_slot("Hyderabad", AppointmentType.OFC, days_ahead=5, hour=9)
    cons = future_slot("Hyderabad", AppointmentType.CONSULAR, days_ahead=8, hour=10)
    assert (
        client.post(
            "/manual/snapshots",
            headers=headers,
            json={
                "location": "Hyderabad",
                "appointment_type": "OFC",
                "slots": [ofc.model_dump(mode="json")],
            },
        ).status_code
        == 200
    )
    resp2 = client.post(
        "/manual/snapshots",
        headers=headers,
        json={
            "location": "Hyderabad",
            "appointment_type": "CONSULAR",
            "slots": [cons.model_dump(mode="json")],
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["best_pair"]["same_centre"] is True

    # Scan in manual mode safely routes to HUMAN_CHECKPOINT (never touches live site)
    scan_res = client.post("/scan", headers=headers).json()
    assert scan_res["status"] == "HUMAN_CHECKPOINT"

    # Emergency stop and authorized resume
    assert client.post("/stop", headers=headers, json={"actor": "admin-1"}).status_code == 200
    assert (
        client.post("/resume", headers=headers, json={"actor": "admin-1"}).status_code == 403
    )
    assert (
        client.post(
            "/resume",
            headers=headers,
            json={"actor": "admin-1", "confirm_token": "CONFIRM_RESUME"},
        ).status_code
        == 200
    )
    assert client.get("/report").status_code == 401
    assert client.get("/report", headers=headers).status_code == 200


def test_telegram_webhook_and_cloud_lifespan(tmp_path: Path) -> None:
    from h1b_agent.main import create_cloud_app
    from h1b_agent.notifications import InMemoryTransport, NotificationService
    from h1b_agent.orchestrator import AppointmentOrchestrator
    from h1b_agent.models import utc_now
    from datetime import timedelta

    settings = Settings(
        portal_adapter="manual",
        database_url=f"sqlite:///{tmp_path / 'cloud.db'}",
        evidence_dir=str(tmp_path / "evidence"),
        authorized_operator_ids=["admin-1"],
        telegram_chat_id="99999",
        telegram_webhook_secret="hook-secret",
        authorized_telegram_user_ids=["12345"],
        watchdog_stall_threshold_seconds=30,
    )
    app = create_cloud_app(settings=settings)
    with TestClient(app) as client:
        # Missing secret rejected
        assert client.post("/telegram/webhook", json={}).status_code == 401
        # Unauthorized chat rejected
        assert (
            client.post(
                "/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"},
                json={"message": {"chat": {"id": 111}, "from": {"username": "x"}, "text": "/status"}},
            ).status_code
            == 403
        )
        # Valid command returns Telegram Bot API webhook reply payload
        res = client.post(
            "/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": "hook-secret"},
            json={
                "message": {
                    "chat": {"id": 99999},
                    "from": {"id": 12345, "username": "admin-1"},
                    "text": "/status",
                }
            },
        )
        assert res.status_code == 200
        body = res.json()
        assert body["method"] == "sendMessage"
        assert body["chat_id"] == "99999"
        assert "manual-snapshot" in body["text"]

        # Periodic watchdog check escalates via notifier on stall
        orch: AppointmentOrchestrator = app.state.orchestrator
        tg = InMemoryTransport("telegram")
        orch.notifier = NotificationService(orch.repo, [tg], dedup_window_seconds=3600)
        orch.watchdog.heartbeat("orchestrator", at=utc_now() - timedelta(seconds=120))
        wd_res = orch.run_watchdog_check()
        assert wd_res["healthy"] is False
        assert any("Watchdog Alert" in title for title, _ in tg.messages)

        # Safe no-op scheduled tick in manual mode
        tick_res = orch.run_scheduled_tick()
        assert tick_res["status"] == "skipped"
        assert tick_res["reason"] == "compliance_gate_blocked"

def test_best_pair_is_withheld_until_official_pairing_rules_are_verified(tmp_path: Path) -> None:
    settings = Settings(
        portal_adapter="manual",
        database_url=f"sqlite:///{tmp_path / 'unverified-pairing.db'}",
        evidence_dir=str(tmp_path / "evidence"),
        admin_api_token="secret-admin-token",
        pairing_rules_verified=False,
    )
    client = TestClient(create_app(settings=settings))
    headers = {"X-Admin-Token": "secret-admin-token"}
    ofc = future_slot("Chennai", AppointmentType.OFC, days_ahead=5, hour=9)
    consular = future_slot("Chennai", AppointmentType.CONSULAR, days_ahead=8, hour=10)

    for appointment_type, slot in (
        ("OFC", ofc),
        ("CONSULAR", consular),
    ):
        response = client.post(
            "/manual/snapshots",
            headers=headers,
            json={
                "location": "Chennai",
                "appointment_type": appointment_type,
                "slots": [slot.model_dump(mode="json")],
            },
        )
        assert response.status_code == 200
        assert response.json()["best_pair"] is None

    assert client.get("/best", headers=headers).json()["best_pair"] is None
