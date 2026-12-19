"""Tests for heuristic scheduler gating, all 11 Telegram commands, and daily IST report."""

from __future__ import annotations

import random
from datetime import datetime, timezone

from h1b_agent.adapters.mock_portal import MockPortalAdapter
from h1b_agent.db import Database, Repository
from h1b_agent.models import AppointmentType
from h1b_agent.notifications import (
    SUPPORTED_COMMANDS,
    InMemoryTransport,
    NotificationService,
    TelegramCommandHandler,
    build_daily_report,
)
from h1b_agent.orchestrator import AppointmentOrchestrator
from h1b_agent.scheduler import MonitoringScheduler
from tests.conftest import future_slot


def test_scheduler_gates_windows_and_computes_23_26_53_56(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    scheduler = MonitoringScheduler(mock_settings, Repository(db), rng=random.Random(42))

    anchor = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
    assert scheduler.next_actions(now=anchor, polling_permitted=False) == []

    actions = scheduler.next_actions(now=anchor, polling_permitted=True)
    minutes = [(a.kind, a.run_at.minute) for a in actions if a.kind in ("PREP", "PRIORITY_CHECK")]
    assert ("PREP", 23) in minutes
    assert ("PRIORITY_CHECK", 26) in minutes
    assert ("PREP", 53) in minutes
    assert ("PRIORITY_CHECK", 56) in minutes
    assert any(a.kind == "RANDOM_CHECK" for a in actions)


def test_all_eleven_telegram_commands_and_daily_report(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    tg = InMemoryTransport("telegram")
    notifier = NotificationService(Repository(db), [tg], dedup_window_seconds=3600)
    adapter = MockPortalAdapter(
        seed_slots=[
            future_slot("Chennai", AppointmentType.OFC, days_ahead=4, hour=9),
            future_slot("Chennai", AppointmentType.CONSULAR, days_ahead=8, hour=10),
        ]
    )
    orch = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db, notifier=notifier)
    orch.run_cycle(attempt_booking=False)

    handler = TelegramCommandHandler(orch)
    for cmd in SUPPORTED_COMMANDS:
        if cmd == "/resume":
            reply = handler.handle("/resume CONFIRM_RESUME", actor="admin-1")
        else:
            reply = handler.handle(cmd, actor="admin-1")
        assert reply and "Unknown command" not in reply

    report = build_daily_report(orch)
    assert report.checks_by_location["Chennai"] == 2
    assert report.best_pair is not None
    assert report.best_pair.same_centre is True
    assert orch.send_daily_report().report_date_ist == report.report_date_ist
