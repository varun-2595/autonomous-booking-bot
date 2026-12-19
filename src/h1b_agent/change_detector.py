"""Feature A: Timestamped slot change detection with history tracking."""

from __future__ import annotations

from h1b_agent.db import Repository
from h1b_agent.models import AvailabilityObservation, Slot, SlotDiff


def compute_slot_diff(
    previous: AvailabilityObservation | None,
    current: AvailabilityObservation,
) -> SlotDiff:
    prev_slots = previous.slots if previous is not None else []
    curr_slots = current.slots

    prev_keys = {slot.canonical_key: slot for slot in prev_slots}
    curr_keys = {slot.canonical_key: slot for slot in curr_slots}

    unchanged_keys = set(prev_keys) & set(curr_keys)
    only_prev = [prev_keys[k] for k in sorted(set(prev_keys) - unchanged_keys)]
    only_curr = [curr_keys[k] for k in sorted(set(curr_keys) - unchanged_keys)]

    date_changed: list[tuple[Slot, Slot]] = []
    time_changed: list[tuple[Slot, Slot]] = []
    matched_prev_ids: set[int] = set()
    matched_curr_ids: set[int] = set()

    # Match slots sharing explicit slot_id to distinguish date vs time changes.
    prev_by_id = {
        idx: slot for idx, slot in enumerate(only_prev) if slot.slot_id is not None
    }
    curr_by_slot_id: dict[str, tuple[int, Slot]] = {
        slot.slot_id: (idx, slot)
        for idx, slot in enumerate(only_curr)
        if slot.slot_id is not None
    }
    for p_idx, p_slot in prev_by_id.items():
        match = curr_by_slot_id.get(p_slot.slot_id or "")
        if match is None:
            continue
        c_idx, c_slot = match
        matched_prev_ids.add(p_idx)
        matched_curr_ids.add(c_idx)
        if p_slot.date_key != c_slot.date_key:
            date_changed.append((p_slot, c_slot))
        elif p_slot.time_key != c_slot.time_key:
            time_changed.append((p_slot, c_slot))

    # For slots without slot_id, treat same-date time shift (1-to-1) as TIME_CHANGED.
    rem_prev_by_date: dict[str, list[tuple[int, Slot]]] = {}
    for idx, slot in enumerate(only_prev):
        if idx not in matched_prev_ids:
            rem_prev_by_date.setdefault(slot.date_key, []).append((idx, slot))

    rem_curr_by_date: dict[str, list[tuple[int, Slot]]] = {}
    for idx, slot in enumerate(only_curr):
        if idx not in matched_curr_ids:
            rem_curr_by_date.setdefault(slot.date_key, []).append((idx, slot))

    for date_key in sorted(set(rem_prev_by_date) & set(rem_curr_by_date)):
        p_list = sorted(rem_prev_by_date[date_key], key=lambda item: item[1].start_time)
        c_list = sorted(rem_curr_by_date[date_key], key=lambda item: item[1].start_time)
        for (p_idx, p_slot), (c_idx, c_slot) in zip(p_list, c_list):
            matched_prev_ids.add(p_idx)
            matched_curr_ids.add(c_idx)
            time_changed.append((p_slot, c_slot))

    added = [slot for idx, slot in enumerate(only_curr) if idx not in matched_curr_ids]
    removed = [slot for idx, slot in enumerate(only_prev) if idx not in matched_prev_ids]

    return SlotDiff(
        scan_id=current.scan_id,
        location=current.location,
        appointment_type=current.appointment_type,
        detected_at=current.observed_at,
        added=added,
        removed=removed,
        date_changed=date_changed,
        time_changed=time_changed,
    )


class SlotChangeDetector:
    """Persists timestamped observations and detects meaningful slot changes."""

    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    def process_observation(self, observation: AvailabilityObservation) -> tuple[SlotDiff, bool]:
        """Returns (diff, is_first_observation_for_location_type)."""
        previous = self.repo.get_latest_observation(
            observation.location, observation.appointment_type
        )
        diff = compute_slot_diff(previous, observation)
        self.repo.save_observation(observation)
        self.repo.save_slot_diff(diff)
        return diff, previous is None
