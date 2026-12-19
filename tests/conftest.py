"""Shared pytest fixtures."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from h1b_agent.config import Settings
from h1b_agent.db import Database, Repository
from h1b_agent.models import AppointmentType, Slot
from h1b_agent.notifications import InMemoryTransport, NotificationService


def future_slot(
    location: str,
    appt_type: AppointmentType,
    days_ahead: int,
    hour: int = 9,
    slot_id: str | None = None,
) -> Slot:
    base = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    return Slot(
        location=location,
        appointment_type=appt_type,
        start_time=base + timedelta(days=days_ahead, hours=hour - base.hour),
        slot_id=slot_id,
    )


@pytest.fixture()
def tmp_db(tmp_path: Path) -> tuple[Database, Repository]:
    db = Database(f"sqlite:///{tmp_path / 'test.db'}")
    db.create_schema()
    return db, Repository(db)


@pytest.fixture()
def mock_settings(tmp_path: Path) -> Settings:
    return Settings(
        portal_adapter="mock",
        database_url=f"sqlite:///{tmp_path / 'agent.db'}",
        evidence_dir=str(tmp_path / "evidence"),
        portal_terms_verified=True,
        permitted_source_verified=True,
        pairing_rules_verified=True,
        automated_polling_enabled=True,
        auto_booking_enabled=True,
        applicant_authorization_id="AUTH-TEST-001",
        authorized_operator_ids=["admin-1"],
        search_locations=["Chennai", "Hyderabad", "Mumbai", "Kolkata", "New Delhi"],
        notification_dedup_window_seconds=3600,
    )


@pytest.fixture()
def mem_notifier(tmp_db: tuple[Database, Repository]) -> tuple[NotificationService, InMemoryTransport, InMemoryTransport]:
    _, repo = tmp_db
    tg = InMemoryTransport("telegram")
    email = InMemoryTransport("email")
    return NotificationService(repo, [tg, email], dedup_window_seconds=3600), tg, email
