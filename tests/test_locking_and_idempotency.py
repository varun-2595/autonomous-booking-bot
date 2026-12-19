"""Tests for distributed booking lock semantics and idempotency protection."""

from __future__ import annotations

import pytest

from h1b_agent.idempotency import IdempotencyManager
from h1b_agent.locking import BookingLockHeldError, InMemoryBookingLock
from h1b_agent.models import AppointmentPair, AppointmentType
from h1b_agent.optimizer import compute_pair_key
from tests.conftest import future_slot


def _sample_pair() -> AppointmentPair:
    ofc = future_slot("Hyderabad", AppointmentType.OFC, days_ahead=5, hour=9)
    cons = future_slot("Hyderabad", AppointmentType.CONSULAR, days_ahead=10, hour=10)
    return AppointmentPair(
        ofc_slot=ofc,
        consular_slot=cons,
        same_centre=True,
        gap_hours=121.0,
        pair_key=compute_pair_key(ofc, cons),
    )


def test_lock_prevents_concurrent_owners_and_blocks_release_while_uncertain(tmp_db) -> None:
    _, repo = tmp_db
    lock = InMemoryBookingLock(repo, ttl_seconds=60)

    assert lock.acquire("worker-1", idempotency_key="tx-1") is True
    assert lock.acquire("worker-2", idempotency_key="tx-2") is False
    assert lock.current_owner() == "worker-1"

    # Pin lock for unresolved uncertain booking
    idem = IdempotencyManager(repo)
    pair = _sample_pair()
    decision = idem.prepare_step(pair, AppointmentType.OFC, "AUTH-1")
    idem.mark_uncertain(decision.key, "timeout")
    lock.hold_for_uncertain("worker-1", decision.key)

    with pytest.raises(BookingLockHeldError):
        lock.release("worker-1")

    # Resolve uncertain booking -> release allowed
    idem.mark_confirmed(decision.key, "CONF-123")
    assert lock.release("worker-1", force=True) is True
    assert lock.current_owner() is None


def test_idempotency_prevents_duplicate_submissions_across_restarts(tmp_db) -> None:
    _, repo = tmp_db
    idem = IdempotencyManager(repo)
    pair = _sample_pair()

    d1 = idem.prepare_step(pair, AppointmentType.OFC, "AUTH-1")
    assert d1.allowed_to_submit is True
    idem.mark_submitted(d1.key)

    # Simulated restart while in-flight
    idem_after_restart = IdempotencyManager(repo)
    d2 = idem_after_restart.prepare_step(pair, AppointmentType.OFC, "AUTH-1")
    assert d2.key == d1.key
    assert d2.allowed_to_submit is False

    # Confirmed & verified -> never resubmit
    idem_after_restart.mark_confirmed(d1.key, "CONF-OFC-1")
    d3 = idem_after_restart.prepare_step(pair, AppointmentType.OFC, "AUTH-1")
    assert d3.allowed_to_submit is False
