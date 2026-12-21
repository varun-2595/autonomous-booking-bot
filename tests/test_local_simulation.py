from __future__ import annotations

from fastapi.testclient import TestClient

from h1b_agent.adapters.mock_portal import MockPortalAdapter
from h1b_agent.api import create_app
from h1b_agent.compliance import ComplianceGate
from h1b_agent.config import Settings
from h1b_agent.models import AdapterCapabilities


def test_local_mock_allows_simulated_polling_but_not_booking(tmp_path):
    settings = Settings(
        app_env="development",
        portal_adapter="mock",
        automated_polling_enabled=True,
        auto_booking_enabled=False,
        database_url=f"sqlite:///{tmp_path / 'mock.db'}",
    )
    report = ComplianceGate(settings).evaluate(MockPortalAdapter().capabilities)
    assert report.polling_permitted is True
    assert report.booking_permitted is False
    assert any("Local mock simulation only" in warning for warning in report.warnings)


def test_mock_simulation_cannot_bypass_production_portal_gates(tmp_path):
    settings = Settings(
        app_env="production",
        portal_adapter="mock",
        automated_polling_enabled=True,
        auto_booking_enabled=False,
        admin_api_token="prod-mock-test-token",
        database_url=f"sqlite:///{tmp_path / 'prod-mock.db'}",
    )
    report = ComplianceGate(settings).evaluate(MockPortalAdapter().capabilities)
    assert report.polling_permitted is False


def test_local_demo_seed_release_and_scan_are_mock_only(tmp_path):
    settings = Settings(
        app_env="development",
        portal_adapter="mock",
        automated_polling_enabled=True,
        auto_booking_enabled=False,
        max_requests_per_hour=120,
        admin_api_token="local-test-token",
        database_url=f"sqlite:///{tmp_path / 'demo.db'}",
        evidence_dir=str(tmp_path / "evidence"),
    )
    client = TestClient(create_app(settings=settings))
    headers = {"X-Admin-Token": "local-test-token"}

    seed = client.post("/dev/demo/seed", headers=headers)
    assert seed.status_code == 200
    assert seed.json()["booking_enabled"] is False

    first_scan = client.post("/scan", headers=headers)
    assert first_scan.status_code == 200

    release = client.post("/dev/demo/release", headers=headers)
    assert release.status_code == 200
    second_scan = client.post("/scan", headers=headers)
    assert second_scan.status_code == 200

    analytics = client.get("/analytics/release-patterns?days=30", headers=headers)
    assert analytics.status_code == 200
    assert analytics.json()["release_detection_scans"] >= 1

    # Local-only tools are not available outside the development mock adapter.
    prod_settings = Settings(
        app_env="production",
        portal_adapter="manual",
        admin_api_token="prod-test-token",
        database_url=f"sqlite:///{tmp_path / 'prod.db'}",
    )
    prod_client = TestClient(create_app(settings=prod_settings))
    assert prod_client.post(
        "/dev/demo/seed",
        headers={"X-Admin-Token": "prod-test-token"},
    ).status_code == 404
