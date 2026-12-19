"""Section 6: Deterministic slot optimizer (no LLM involved)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone

from h1b_agent.models import AppointmentPair, AppointmentType, PairingRules, Slot, utc_now


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_pair_key(ofc_slot: Slot, consular_slot: Slot) -> str:
    raw = f"{ofc_slot.canonical_key}::{consular_slot.canonical_key}"
    return f"pair-{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]}"


def is_valid_pair(
    ofc_slot: Slot,
    consular_slot: Slot,
    rules: PairingRules,
    now: datetime | None = None,
) -> bool:
    ref_now = _to_utc(now or utc_now())
    horizon_end = ref_now + timedelta(days=rules.horizon_days)

    ofc_time = _to_utc(ofc_slot.start_time)
    cons_time = _to_utc(consular_slot.start_time)

    if ofc_slot.appointment_type != AppointmentType.OFC:
        return False
    if consular_slot.appointment_type != AppointmentType.CONSULAR:
        return False

    # Horizon window check
    if not (ref_now <= ofc_time <= horizon_end):
        return False
    if not (ref_now <= cons_time <= horizon_end):
        return False

    # Location allow-lists (if specified)
    if rules.allowed_ofc_locations and ofc_slot.location not in rules.allowed_ofc_locations:
        return False
    if (
        rules.allowed_consular_locations
        and consular_slot.location not in rules.allowed_consular_locations
    ):
        return False

    same_centre = ofc_slot.location == consular_slot.location
    if not rules.allow_cross_city_pairing and not same_centre:
        return False

    # Configurable ordering and gap rules
    if rules.ofc_must_precede_consular:
        gap_hours = (cons_time - ofc_time).total_seconds() / 3600.0
        if gap_hours < rules.min_gap_hours:
            return False
        if gap_hours > rules.max_gap_days * 24.0:
            return False
    else:
        gap_hours = abs((cons_time - ofc_time).total_seconds()) / 3600.0
        if gap_hours > rules.max_gap_days * 24.0:
            return False

    return True


def find_valid_pairs(
    slots: list[Slot],
    rules: PairingRules,
    now: datetime | None = None,
) -> list[AppointmentPair]:
    ref_now = _to_utc(now or utc_now())
    ofc_slots = [s for s in slots if s.appointment_type == AppointmentType.OFC]
    consular_slots = [s for s in slots if s.appointment_type == AppointmentType.CONSULAR]

    pairs: list[AppointmentPair] = []
    seen_keys: set[str] = set()

    for cons in consular_slots:
        for ofc in ofc_slots:
            if not is_valid_pair(ofc, cons, rules, now=ref_now):
                continue
            pair_key = compute_pair_key(ofc, cons)
            if pair_key in seen_keys:
                continue
            seen_keys.add(pair_key)
            gap_hours = (_to_utc(cons.start_time) - _to_utc(ofc.start_time)).total_seconds() / 3600.0
            pairs.append(
                AppointmentPair(
                    ofc_slot=ofc,
                    consular_slot=cons,
                    same_centre=(ofc.location == cons.location),
                    gap_hours=round(gap_hours, 2),
                    pair_key=pair_key,
                )
            )

    def sort_key(pair: AppointmentPair) -> tuple:
        same_centre_rank = (0 if pair.same_centre else 1) if rules.prefer_same_centre else 0
        return (
            _to_utc(pair.consular_slot.start_time),  # 1. Earliest valid consular
            _to_utc(pair.ofc_slot.start_time),       # 2. Earliest compatible OFC
            same_centre_rank,                        # 3. Same-centre tie-breaker
            pair.consular_slot.location,
            pair.ofc_slot.location,
        )

    pairs.sort(key=sort_key)
    return pairs


def select_best_pair(
    slots: list[Slot],
    rules: PairingRules,
    now: datetime | None = None,
) -> AppointmentPair | None:
    pairs = find_valid_pairs(slots, rules, now=now)
    return pairs[0] if pairs else None
