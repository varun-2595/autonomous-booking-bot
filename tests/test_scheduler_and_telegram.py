"""Tests for heuristic scheduler gating, all 11 Telegram commands, and daily IST report."""

from __future__ import annotations

import random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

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


def test_scheduler_runs_all_day_and_prioritizes_26_56(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    scheduler = MonitoringScheduler(mock_settings, Repository(db), rng=random.Random(42))
    tz = ZoneInfo("Asia/Kolkata")

    assert scheduler.due_action(
        now=datetime(2027, 1, 1, 10, 26, tzinfo=tz),
        polling_permitted=False,
    ) is None

    first = scheduler.due_action(
        now=datetime(2027, 1, 1, 10, 0, tzinfo=tz),
        polling_permitted=True,
    )
    assert first is not None and first.kind == "BACKGROUND_CHECK"
    scheduler.mark_check_executed(first, now=datetime(2027, 1, 1, 10, 0, tzinfo=tz))

    priority = scheduler.due_action(
        now=datetime(2027, 1, 1, 10, 26, 5, tzinfo=tz),
        polling_permitted=True,
    )
    assert priority is not None and priority.kind == "PRIORITY_CHECK"
    assert priority.window_key == "2027-01-01T10:26"
    scheduler.mark_check_executed(priority, now=datetime(2027, 1, 1, 10, 26, 5, tzinfo=tz))

    # The same target minute is only executed once, despite repeated scheduler ticks.
    assert scheduler.due_action(
        now=datetime(2027, 1, 1, 10, 26, 20, tzinfo=tz),
        polling_permitted=True,
    ) is None

    # Background monitoring continues independently of the priority windows.
    background = scheduler.due_action(
        now=datetime(2027, 1, 1, 10, 55, tzinfo=tz),
        polling_permitted=True,
    )
    assert background is not None and background.kind == "BACKGROUND_CHECK"

    next_priority = scheduler.due_action(
        now=datetime(2027, 1, 1, 10, 56, 5, tzinfo=tz),
        polling_permitted=True,
    )
    assert next_priority is not None and next_priority.kind == "PRIORITY_CHECK"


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
