"""Empirical slot-change timing analysis; never invents release timestamps."""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo


def _local(value: datetime, tz: ZoneInfo) -> datetime:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(tz)


def analyze_release_patterns(
    observations: list[Any],
    diffs: list[Any],
    timezone_name: str = "Asia/Kolkata",
    days: int = 30,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compare first-detected additions with observation opportunities.

    Detection timestamps are not true release timestamps. Each release is interval-
    censored between the prior observation and the observation that first saw it.
    """
    tz = ZoneInfo(timezone_name)
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)

    first_seen: set[tuple[str, str]] = set()
    eligible_observations: list[Any] = []
    for row in observations:
        key = (row.location, row.appointment_type)
        if key not in first_seen:
            first_seen.add(key)
            continue
        eligible_observations.append(row)

    diff_by_key: dict[tuple[str, str, str], Any] = {}
    for diff in diffs:
        diff_by_key[(diff.scan_id, diff.location, diff.appointment_type)] = diff

    checks_by_bin: Counter[str] = Counter()
    release_scans_by_bin: Counter[str] = Counter()
    added_slots_by_bin: Counter[str] = Counter()
    checks_by_weekday_bin: Counter[str] = Counter()
    releases_by_weekday_bin: Counter[str] = Counter()

    for row in eligible_observations:
        local = _local(row.observed_at, tz)
        bucket_start = (local.minute // 5) * 5
        bucket = f"{bucket_start:02d}-{bucket_start + 4:02d}"
        checks_by_bin[bucket] += 1
        weekday_key = f"{local.weekday()}|{local.hour:02d}|{bucket}"
        checks_by_weekday_bin[weekday_key] += 1

        diff = diff_by_key.get((row.scan_id, row.location, row.appointment_type))
        if diff is None:
            continue
        try:
            payload = json.loads(diff.diff_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        added = len(payload.get("added") or [])
        if added:
            release_scans_by_bin[bucket] += 1
            added_slots_by_bin[bucket] += added
            releases_by_weekday_bin[weekday_key] += 1

    total_checks = len(eligible_observations)
    total_release_scans = sum(release_scans_by_bin.values())
    total_added_slots = sum(added_slots_by_bin.values())
    baseline_rate = total_release_scans / total_checks if total_checks else 0.0

    window_rows = []
    for bucket, checks in checks_by_bin.items():
        releases = release_scans_by_bin[bucket]
        rate = releases / checks if checks else 0.0
        window_rows.append({
            "minute_bucket": bucket,
            "checks": checks,
            "release_detection_scans": releases,
            "added_slots": added_slots_by_bin[bucket],
            "detection_rate": round(rate, 4),
            "relative_to_baseline": round(rate / baseline_rate, 2) if baseline_rate else None,
        })
    window_rows.sort(
        key=lambda item: (item["detection_rate"], item["release_detection_scans"], item["checks"]),
        reverse=True,
    )

    priority_checks = sum(
        count for bucket, count in checks_by_bin.items() if bucket in {"25-29", "55-59"}
    )
    priority_releases = sum(
        count for bucket, count in release_scans_by_bin.items() if bucket in {"25-29", "55-59"}
    )
    other_checks = total_checks - priority_checks
    other_releases = total_release_scans - priority_releases
    priority_rate = priority_releases / priority_checks if priority_checks else 0.0
    other_rate = other_releases / other_checks if other_checks else 0.0

    enough_data = total_checks >= 100 and total_release_scans >= 10
    forecast = []
    if enough_data:
        now_local = _local(ref, tz)
        candidates = []
        for offset in range(24 * 12):
            candidate = now_local.replace(second=0, microsecond=0) + timedelta(minutes=5 * offset)
            bucket_start = (candidate.minute // 5) * 5
            bucket = f"{bucket_start:02d}-{bucket_start + 4:02d}"
            key = f"{candidate.weekday()}|{candidate.hour:02d}|{bucket}"
            checks = checks_by_weekday_bin[key]
            if checks < 5:
                continue
            releases = releases_by_weekday_bin[key]
            score = (releases + 0.5) / (checks + 10)
            candidates.append((score, candidate, checks, releases))
        candidates.sort(key=lambda item: item[0], reverse=True)
        seen = set()
        for score, candidate, checks, releases in candidates:
            key = (candidate.weekday(), candidate.hour, candidate.minute // 5)
            if key in seen:
                continue
            seen.add(key)
            forecast.append({
                "window_start": candidate.isoformat(),
                "window_end": (candidate + timedelta(minutes=5)).isoformat(),
                "historical_checks": checks,
                "historical_release_detection_scans": releases,
                "estimated_detection_probability": round(score, 4),
                "confidence": "medium" if checks >= 20 and releases >= 3 else "low",
            })
            if len(forecast) >= 6:
                break

    if forecast:
        prediction_status = "ready"
        prediction_note = (
            "Forecasts rank first-detection windows from observed history; they are not "
            "guaranteed slot-release times."
        )
    elif enough_data:
        prediction_status = "insufficient_stratified_history"
        prediction_note = (
            "Overall history threshold is met, but no weekday/hour/five-minute window "
            "has at least five comparable historical checks. Continue collecting observations."
        )
    else:
        prediction_status = "insufficient_data"
        prediction_note = (
            "Insufficient history. Collect at least 100 post-baseline observations and "
            "10 first-detected slot-addition scans before producing forecasts."
        )

    return {
        "timezone": timezone_name,
        "lookback_days": days,
        "observations_total": len(observations),
        "eligible_check_observations": total_checks,
        "release_detection_scans": total_release_scans,
        "added_slots_detected": total_added_slots,
        "baseline_detection_rate": round(baseline_rate, 4),
        "priority_26_56": {
            "checks": priority_checks,
            "release_detection_scans": priority_releases,
            "detection_rate": round(priority_rate, 4),
            "other_checks": other_checks,
            "other_release_detection_scans": other_releases,
            "other_detection_rate": round(other_rate, 4),
            "relative_rate": round(priority_rate / other_rate, 2) if other_rate else None,
            "minute_buckets": ["25-29", "55-59"],
        },
        "observed_minute_windows": window_rows,
        "next_24h_candidate_windows": forecast,
        "prediction_status": prediction_status,
        "prediction_note": prediction_note,
        "methodology": (
            "Uses added slots between consecutive snapshots, excludes each location/type "
            "baseline snapshot, and divides release detections by checks in each time bucket. "
            "Actual release time is unknown and lies between the previous and detecting check."
        ),
    }
