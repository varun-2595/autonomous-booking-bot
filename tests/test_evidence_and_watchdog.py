"""Tests for encrypted deduplicated evidence storage and watchdog stall detection."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from h1b_agent.evidence import EvidenceStore
import pytest
from h1b_agent.models import AppointmentType, EvidenceReason, utc_now
from h1b_agent.watchdog import Watchdog


def test_evidence_encryption_deduplication_and_retention(tmp_db, tmp_path: Path) -> None:
    _, repo = tmp_db
    store = EvidenceStore(repo, base_dir=str(tmp_path / "ev"), retention_days=7)

    raw = b"FAKE_PNG_CONTENT_WITHOUT_SECRETS" * 10
    with pytest.raises(ValueError, match="redacted"):
        store.store(
            raw_bytes=raw,
            scan_id="unsafe",
            location="New Delhi",
            appointment_type=AppointmentType.OFC,
            reason=EvidenceReason.INITIAL_LOCATION_SNAPSHOT,
        )
    first = store.store(
        raw_bytes=raw,
        scan_id="s1",
        location="New Delhi",
        appointment_type=AppointmentType.OFC,
        reason=EvidenceReason.INITIAL_LOCATION_SNAPSHOT,
        redacted_verified=True,
    )
    assert first.deduplicated is False
    assert first.should_notify_telegram is True

    # On-disk bytes must be encrypted (not equal to raw plaintext)
    on_disk = Path(first.record.file_path).read_bytes()
    assert raw not in on_disk
    assert store.retrieve(first.record) == raw

    # Identical screenshot is deduplicated and not re-sent to Telegram
    dup = store.store(
        raw_bytes=raw,
        scan_id="s2",
        location="New Delhi",
        appointment_type=AppointmentType.OFC,
        reason=EvidenceReason.MEANINGFUL_CHANGE,
        redacted_verified=True,
    )
    assert dup.deduplicated is True
    assert dup.should_notify_telegram is False

    # Backdate record and verify retention pruning removes both DB row and file
    with repo.db.session() as session:
        from h1b_agent.db import EvidenceRecordORM

        row = session.get(EvidenceRecordORM, first.record.id)
        assert row is not None
        row.captured_at = utc_now() - timedelta(days=10)
        session.commit()

    assert store.prune_expired() == 1
    assert not Path(first.record.file_path).exists()


def test_watchdog_detects_stalls_restarts_safely_and_escalates(tmp_db) -> None:
    _, repo = tmp_db
    wd = Watchdog(repo, stall_threshold_seconds=60, missed_window_seconds=120, max_restart_attempts=2)

    restart_calls = {"recoverable": 0, "broken": 0}

    def recover_ok() -> bool:
        restart_calls["recoverable"] += 1
        return True

    def recover_fail() -> bool:
        restart_calls["broken"] += 1
        return False

    wd.register_component("recoverable", restart_handler=recover_ok)
    wd.register_component("broken", restart_handler=recover_fail)
    base = utc_now()
    wd.heartbeat("recoverable", at=base)
    wd.heartbeat("broken", at=base)
    wd.mark_window_completed(at=base)

    status = wd.evaluate(now=base + timedelta(seconds=200), expect_monitoring_windows=True)
    assert restart_calls["recoverable"] == 1
    assert restart_calls["broken"] == 1
    assert "recoverable" not in status.stalled_components
    assert "broken" in status.stalled_components
    assert status.missed_window is True
    assert len(status.escalations) >= 2
