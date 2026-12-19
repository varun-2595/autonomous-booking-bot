"""Section 5: Encrypted, compressed, deduplicated screenshot/evidence storage."""

from __future__ import annotations

import hashlib
import zlib
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from cryptography.fernet import Fernet

from h1b_agent.db import EvidenceRecordORM, Repository
from h1b_agent.models import AppointmentType, EvidenceReason, utc_now

TELEGRAM_ELIGIBLE_REASONS: frozenset[EvidenceReason] = frozenset(
    {
        EvidenceReason.INITIAL_LOCATION_SNAPSHOT,
        EvidenceReason.MEANINGFUL_CHANGE,
        EvidenceReason.LOGIN_FAILURE,
        EvidenceReason.SECURITY_OR_NAV_FAILURE,
        EvidenceReason.AVAILABILITY_FAILURE,
        EvidenceReason.BOOKING_SUBMISSION_FAILURE,
        EvidenceReason.CONFIRMATION_FAILURE,
        EvidenceReason.RECOVERY_FAILURE,
        EvidenceReason.CONFIRMATION_PROOF,
    }
)


@dataclass(frozen=True)
class StoredEvidence:
    record: EvidenceRecordORM
    deduplicated: bool
    should_notify_telegram: bool


class EvidenceStore:
    """Stores encrypted, zlib-compressed, SHA-256-deduplicated evidence images."""

    def __init__(
        self,
        repo: Repository,
        base_dir: str,
        encryption_key: str | None = None,
        retention_days: int = 30,
        max_bytes: int = 5 * 1024 * 1024,
    ) -> None:
        self.repo = repo
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        self.max_bytes = max_bytes

        # Use configured Fernet key or generate an ephemeral one for local dev/test.
        key_bytes = (
            encryption_key.encode("utf-8")
            if encryption_key
            else Fernet.generate_key()
        )
        self._fernet = Fernet(key_bytes)

    def store(
        self,
        raw_bytes: bytes,
        scan_id: str,
        location: str,
        appointment_type: AppointmentType | None,
        reason: EvidenceReason,
        content_type: str = "image/png",
        redacted_verified: bool = False,
    ) -> StoredEvidence:
        if not redacted_verified:
            raise ValueError(
                "Screenshot evidence must be redacted and explicitly verified before storage or notification."
            )
        if len(raw_bytes) > self.max_bytes:
            raise ValueError(
                f"Evidence payload exceeds max size ({len(raw_bytes)} > {self.max_bytes} bytes)."
            )

        digest = hashlib.sha256(raw_bytes).hexdigest()
        existing = self.repo.get_evidence_by_sha(digest)
        if existing is not None:
            # Never re-spam Telegram with duplicate unchanged screenshots.
            return StoredEvidence(
                record=existing,
                deduplicated=True,
                should_notify_telegram=False,
            )

        compressed = zlib.compress(raw_bytes, level=6)
        encrypted = self._fernet.encrypt(compressed)

        safe_location = location.lower().replace(" ", "_")
        target = self.base_dir / f"{safe_location}_{digest[:16]}.enc"
        target.write_bytes(encrypted)
        try:
            target.chmod(0o600)
        except OSError:
            pass

        should_notify = reason in TELEGRAM_ELIGIBLE_REASONS
        record = self.repo.save_evidence_record(
            sha256=digest,
            scan_id=scan_id,
            location=location,
            appointment_type=appointment_type,
            reason=reason,
            file_path=str(target),
            content_type=content_type,
            original_bytes=len(raw_bytes),
            stored_bytes=len(encrypted),
            sent_to_telegram=should_notify,
            captured_at=utc_now(),
            redacted_verified=True,
        )
        return StoredEvidence(
            record=record,
            deduplicated=False,
            should_notify_telegram=should_notify,
        )

    def retrieve(self, record: EvidenceRecordORM) -> bytes:
        encrypted = Path(record.file_path).read_bytes()
        compressed = self._fernet.decrypt(encrypted)
        return zlib.decompress(compressed)

    def prune_expired(self) -> int:
        cutoff = utc_now() - timedelta(days=self.retention_days)
        paths = self.repo.delete_evidence_older_than(cutoff)
        removed = 0
        for raw_path in paths:
            path = Path(raw_path)
            if path.exists():
                path.unlink()
                removed += 1
        return removed
