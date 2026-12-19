"""Tests for state machine booking flow, uncertain reconciliation, emergency stop, and rate limits."""

from __future__ import annotations

import pytest

from h1b_agent.adapters.mock_portal import MockPortalAdapter
from h1b_agent.db import Database, Repository
from h1b_agent.emergency_stop import UnauthorizedControlError
from h1b_agent.models import AgentState, AppointmentType
from h1b_agent.notifications import InMemoryTransport, NotificationService
from h1b_agent.orchestrator import AppointmentOrchestrator
from h1b_agent.state_machine import InvalidStateTransitionError
from tests.conftest import future_slot


def _seeded_adapter() -> MockPortalAdapter:
    return MockPortalAdapter(
        seed_slots=[
            future_slot("Hyderabad", AppointmentType.OFC, days_ahead=5, hour=9),
            future_slot("Hyderabad", AppointmentType.CONSULAR, days_ahead=9, hour=10),
        ]
    )


def test_full_end_to_end_booking_flow_with_independent_verification(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    tg = InMemoryTransport("telegram")
    notifier = NotificationService(Repository(db), [tg], dedup_window_seconds=3600)
    adapter = _seeded_adapter()

    orch = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db, notifier=notifier)
    result = orch.run_cycle(attempt_booking=True)

    assert result["status"] == "BOTH_CONFIRMED"
    assert result["ofc"]["verified"] is True
    assert result["consular"]["verified"] is True
    assert orch.state_machine.current_state == AgentState.BOTH_CONFIRMED
    assert orch.booking_lock.current_owner() is None
    assert adapter.submit_call_count == 2
    assert any("Confirmed" in title for title, _ in tg.messages)


def test_uncertain_booking_retains_lock_and_reconciles_without_duplicate_submit(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    adapter = _seeded_adapter()
    adapter.inject_uncertain_timeout(True)

    orch = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db)
    first = orch.run_cycle(attempt_booking=True)
    assert first["status"] == "UNCERTAIN"
    assert orch.state_machine.current_state == AgentState.BOOKING_UNCERTAIN
    assert orch.booking_lock.current_owner() is not None
    assert adapter.submit_call_count == 1

    # Restarted orchestrator reconciles uncertain booking without resubmitting
    orch2 = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db)
    reconciled = orch2.run_cycle(attempt_booking=True)
    assert reconciled["status"] == "RECONCILED"
    assert reconciled["resolved"][0]["status"] == "CONFIRMED"
    assert adapter.submit_call_count == 1  # No duplicate submission!
    assert orch2.booking_lock.current_owner() is None


def test_emergency_stop_persists_across_restarts_and_requires_authorized_resume(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    adapter = _seeded_adapter()

    orch1 = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db)
    orch1.emergency_stop(actor="admin-1", reason="Manual drill")

    # Simulate process restart
    orch2 = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db)
    res = orch2.run_cycle(attempt_booking=True)
    assert res["status"] == "EMERGENCY_STOP"
    assert adapter.submit_call_count == 0

    with pytest.raises(UnauthorizedControlError):
        orch2.resume(actor="intruder", confirm_token="CONFIRM_RESUME")
    with pytest.raises(UnauthorizedControlError):
        orch2.resume(actor="admin-1", confirm_token=None)

    orch2.resume(actor="admin-1", confirm_token="CONFIRM_RESUME")
    assert orch2.emergency.is_stopped() is False


def test_rate_limit_halts_polling_and_enforces_cooldown(mock_settings) -> None:
    db = Database(mock_settings.database_url)
    db.create_schema()
    adapter = _seeded_adapter()
    adapter.inject_rate_limit(retry_after_seconds=600)

    orch = AppointmentOrchestrator(mock_settings, adapter=adapter, db=db)
    res = orch.run_cycle(attempt_booking=False)
    assert res["status"] == "RATE_LIMITED"
    assert orch.state_machine.current_state == AgentState.RATE_LIMITED

    second = orch.run_cycle(attempt_booking=False)
    assert second["status"] == "RATE_LIMITED"
    assert orch.repo.list_rate_limit_events()


def test_illegal_state_transition_rejected(tmp_db) -> None:
    _, repo = tmp_db
    from h1b_agent.state_machine import WorkflowStateMachine

    sm = WorkflowStateMachine(repo)
    with pytest.raises(InvalidStateTransitionError):
        sm.transition(AgentState.BOTH_CONFIRMED, reason="Skip checks")
