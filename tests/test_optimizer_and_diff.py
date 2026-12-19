"""Tests for deterministic slot optimization and slot change detection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from h1b_agent.change_detector import SlotChangeDetector, compute_slot_diff
from h1b_agent.models import AppointmentType, AvailabilityObservation, PairingRules, Slot
from h1b_agent.optimizer import find_valid_pairs, select_best_pair


def _dt(days: int, hour: int = 10) -> datetime:
    return datetime(2027, 1, 1, hour, 0, tzinfo=timezone.utc) + timedelta(days=days)


def test_optimizer_prioritizes_earliest_consular_then_ofc_then_same_centre() -> None:
    now = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    rules = PairingRules(
        ofc_must_precede_consular=True,
        allow_cross_city_pairing=True,
        min_gap_hours=24,
        max_gap_days=30,
        prefer_same_centre=True,
        horizon_days=60,
    )
    slots = [
        Slot(location="Mumbai", appointment_type=AppointmentType.OFC, start_time=_dt(5)),
        Slot(location="Hyderabad", appointment_type=AppointmentType.OFC, start_time=_dt(5)),
        Slot(location="Hyderabad", appointment_type=AppointmentType.CONSULAR, start_time=_dt(10)),
        Slot(location="Chennai", appointment_type=AppointmentType.CONSULAR, start_time=_dt(12)),
        # Beyond 60-day horizon: must be ignored
        Slot(location="Chennai", appointment_type=AppointmentType.CONSULAR, start_time=_dt(75)),
    ]

    best = select_best_pair(slots, rules, now=now)
    assert best is not None
    assert best.consular_slot.location == "Hyderabad"
    assert best.consular_slot.start_time == _dt(10)
    assert best.ofc_slot.location == "Hyderabad"  # Same-centre tie-breaker wins
    assert best.same_centre is True


def test_optimizer_respects_configurable_cross_city_and_ordering_rules() -> None:
    now = datetime(2027, 1, 1, 0, 0, tzinfo=timezone.utc)
    slots = [
        Slot(location="Mumbai", appointment_type=AppointmentType.OFC, start_time=_dt(10)),
        Slot(location="Chennai", appointment_type=AppointmentType.CONSULAR, start_time=_dt(5)),
    ]
    strict_rules = PairingRules(ofc_must_precede_consular=True, allow_cross_city_pairing=False)
    assert find_valid_pairs(slots, strict_rules, now=now) == []

    flexible_rules = PairingRules(ofc_must_precede_consular=False, allow_cross_city_pairing=True)
    pairs = find_valid_pairs(slots, flexible_rules, now=now)
    assert len(pairs) == 1


def test_slot_change_detector_identifies_added_removed_date_and_time_changes(tmp_db) -> None:
    _, repo = tmp_db
    detector = SlotChangeDetector(repo)

    obs1 = AvailabilityObservation(
        scan_id="s1",
        location="Chennai",
        appointment_type=AppointmentType.OFC,
        slots=[
            Slot(location="Chennai", appointment_type=AppointmentType.OFC, start_time=_dt(10, 9), slot_id="A"),
            Slot(location="Chennai", appointment_type=AppointmentType.OFC, start_time=_dt(12, 10), slot_id="B"),
            Slot(location="Chennai", appointment_type=AppointmentType.OFC, start_time=_dt(14, 11)),
        ],
    )
    diff1, is_first = detector.process_observation(obs1)
    assert is_first is True
    assert diff1.is_meaningful is True
    assert len(diff1.added) == 3

    # Identical poll -> not meaningful
    obs_same = obs1.model_copy(update={"scan_id": "s2"})
    diff_same, is_first_2 = detector.process_observation(obs_same)
    assert is_first_2 is False
    assert diff_same.is_meaningful is False

    # Date change (A), time change (B), removal (14th), addition (20th)
    obs_changed = AvailabilityObservation(
        scan_id="s3",
        location="Chennai",
        appointment_type=AppointmentType.OFC,
        slots=[
            Slot(location="Chennai", appointment_type=AppointmentType.OFC, start_time=_dt(11, 9), slot_id="A"),
            Slot(location="Chennai", appointment_type=AppointmentType.OFC, start_time=_dt(12, 15), slot_id="B"),
            Slot(location="Chennai", appointment_type=AppointmentType.OFC, start_time=_dt(20, 9)),
        ],
    )
    diff3 = compute_slot_diff(obs_same, obs_changed)
    assert len(diff3.date_changed) == 1
    assert len(diff3.time_changed) == 1
    assert len(diff3.removed) == 1
    assert len(diff3.added) == 1
