from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from h1b_agent.release_analytics import analyze_release_patterns


def test_release_analytics_uses_observation_denominators_and_skips_baseline():
    start = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)  # Monday
    observations = [
        SimpleNamespace(
            scan_id=f"scan-{i}",
            location="Chennai",
            appointment_type="OFC",
            observed_at=start + timedelta(minutes=5 * i),
        )
        for i in range(101)
    ]
    diffs = [
        SimpleNamespace(
            scan_id=f"scan-{i}",
            location="Chennai",
            appointment_type="OFC",
            diff_json=json.dumps({"added": [{"slot": i}]}),
        )
        for i in range(1, 11)
    ]

    report = analyze_release_patterns(
        observations,
        diffs,
        timezone_name="Asia/Kolkata",
        days=30,
        now=start + timedelta(days=1),
    )

    assert report["observations_total"] == 101
    assert report["eligible_check_observations"] == 100
    assert report["release_detection_scans"] == 10
    assert report["added_slots_detected"] == 10
    assert report["prediction_status"] == "insufficient_stratified_history"
    assert report["priority_26_56"]["checks"] >= 0
    assert "previous and detecting check" in report["methodology"]


def test_release_analytics_does_not_predict_from_empty_history():
    report = analyze_release_patterns([], [], now=datetime.now(timezone.utc))
    assert report["prediction_status"] == "insufficient_data"
    assert report["next_24h_candidate_windows"] == []


def test_release_analytics_forecasts_only_repeated_weekday_time_buckets():
    start = datetime(2027, 1, 4, 9, 0, tzinfo=timezone.utc)  # Monday
    observations = [
        SimpleNamespace(
            scan_id="baseline",
            location="Chennai",
            appointment_type="OFC",
            observed_at=start - timedelta(days=7),
        )
    ]
    for week in range(10):
        for step in range(10):
            index = week * 10 + step
            observations.append(SimpleNamespace(
                scan_id=f"weekly-{index}",
                location="Chennai",
                appointment_type="OFC",
                observed_at=start + timedelta(days=7 * week, minutes=5 * step),
            ))
    diffs = [
        SimpleNamespace(
            scan_id=f"weekly-{index}",
            location="Chennai",
            appointment_type="OFC",
            diff_json=json.dumps({"added": [{"slot": index}]}),
        )
        for index in range(0, 100, 10)
    ]

    report = analyze_release_patterns(
        observations,
        diffs,
        timezone_name="Asia/Kolkata",
        days=90,
        now=start + timedelta(days=70),
    )
    assert report["prediction_status"] == "ready"
    assert report["next_24h_candidate_windows"]
