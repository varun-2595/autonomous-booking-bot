"""Domain models shared across the H-1B appointment orchestration system."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class AppointmentType(str, Enum):
    OFC = "OFC"
    CONSULAR = "CONSULAR"


class AgentState(str, Enum):
    INITIALIZED = "INITIALIZED"
    AUTHORIZED_SESSION = "AUTHORIZED_SESSION"
    AVAILABILITY_SCAN = "AVAILABILITY_SCAN"
    MATCH_FOUND = "MATCH_FOUND"
    REVALIDATE = "REVALIDATE"
    OFC_BOOKING = "OFC_BOOKING"
    OFC_CONFIRMED = "OFC_CONFIRMED"
    CONSULAR_BOOKING = "CONSULAR_BOOKING"
    BOTH_CONFIRMED = "BOTH_CONFIRMED"
    HUMAN_CHECKPOINT = "HUMAN_CHECKPOINT"
    RECOVERY = "RECOVERY"
    PAUSED = "PAUSED"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    RATE_LIMITED = "RATE_LIMITED"
    BOOKING_UNCERTAIN = "BOOKING_UNCERTAIN"


class BookingStepStatus(str, Enum):
    PENDING = "PENDING"
    SUBMITTED = "SUBMITTED"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNCERTAIN = "UNCERTAIN"
    SKIPPED = "SKIPPED"


class EvidenceReason(str, Enum):
    INITIAL_LOCATION_SNAPSHOT = "INITIAL_LOCATION_SNAPSHOT"
    MEANINGFUL_CHANGE = "MEANINGFUL_CHANGE"
    LOGIN_FAILURE = "LOGIN_FAILURE"
    SECURITY_OR_NAV_FAILURE = "SECURITY_OR_NAV_FAILURE"
    AVAILABILITY_FAILURE = "AVAILABILITY_FAILURE"
    BOOKING_SUBMISSION_FAILURE = "BOOKING_SUBMISSION_FAILURE"
    CONFIRMATION_FAILURE = "CONFIRMATION_FAILURE"
    RECOVERY_FAILURE = "RECOVERY_FAILURE"
    CONFIRMATION_PROOF = "CONFIRMATION_PROOF"


class Slot(BaseModel):
    model_config = ConfigDict(frozen=True)

    location: str
    appointment_type: AppointmentType
    start_time: datetime
    slot_id: str | None = None
    capacity: int | None = None

    @property
    def date_key(self) -> str:
        return self.start_time.date().isoformat()

    @property
    def time_key(self) -> str:
        return self.start_time.strftime("%H:%M")

    @property
    def canonical_key(self) -> str:
        return f"{self.location}|{self.appointment_type.value}|{self.start_time.isoformat()}"


class AvailabilityObservation(BaseModel):
    scan_id: str
    location: str
    appointment_type: AppointmentType
    observed_at: datetime = Field(default_factory=utc_now)
    slots: list[Slot] = Field(default_factory=list)
    source: str = "manual"
    raw_screenshot: bytes | None = None
    screenshot_content_type: str = "image/png"
    # Set true only after applicant identifiers, account details, barcodes and tokens are redacted.
    screenshot_redacted: bool = False


class SlotChangeType(str, Enum):
    ADDED = "ADDED"
    REMOVED = "REMOVED"
    DATE_CHANGED = "DATE_CHANGED"
    TIME_CHANGED = "TIME_CHANGED"


class SlotDiff(BaseModel):
    scan_id: str
    location: str
    appointment_type: AppointmentType
    detected_at: datetime = Field(default_factory=utc_now)
    added: list[Slot] = Field(default_factory=list)
    removed: list[Slot] = Field(default_factory=list)
    date_changed: list[tuple[Slot, Slot]] = Field(default_factory=list)
    time_changed: list[tuple[Slot, Slot]] = Field(default_factory=list)

    @property
    def is_meaningful(self) -> bool:
        return bool(self.added or self.removed or self.date_changed or self.time_changed)

    def summary(self) -> str:
        parts: list[str] = []
        if self.added:
            parts.append(f"+{len(self.added)} added")
        if self.removed:
            parts.append(f"-{len(self.removed)} removed")
        if self.date_changed:
            parts.append(f"{len(self.date_changed)} date changed")
        if self.time_changed:
            parts.append(f"{len(self.time_changed)} time changed")
        return ", ".join(parts) if parts else "no change"


class PairingRules(BaseModel):
    ofc_must_precede_consular: bool = True
    allow_cross_city_pairing: bool = True
    min_gap_hours: int = 24
    max_gap_days: int = 30
    prefer_same_centre: bool = True
    horizon_days: int = 60
    allowed_consular_locations: list[str] = Field(default_factory=list)
    allowed_ofc_locations: list[str] = Field(default_factory=list)


class AppointmentPair(BaseModel):
    ofc_slot: Slot
    consular_slot: Slot
    same_centre: bool
    gap_hours: float
    pair_key: str


class BookingResult(BaseModel):
    status: BookingStepStatus
    confirmation_number: str | None = None
    verified: bool = False
    message: str = ""
    raw_evidence: bytes | None = None
    evidence_content_type: str = "image/png"


class SessionHealthStatus(BaseModel):
    authenticated: bool
    session_id_hash: str | None = None
    expires_at: datetime | None = None
    last_checked_at: datetime = Field(default_factory=utc_now)
    navigation_state: str = "unknown"
    failure_count: int = 0
    last_error: str | None = None
    requires_human_action: bool = False


class RateLimitEvent(BaseModel):
    occurred_at: datetime = Field(default_factory=utc_now)
    source: str
    reason: str
    http_status: int | None = None
    cooldown_seconds: int
    cooldown_until: datetime


class AdapterCapabilities(BaseModel):
    source_name: str
    is_mock: bool = False
    is_manual: bool = False
    terms_verified: bool = False
    supports_automated_polling: bool = False
    supports_automated_booking: bool = False
    requires_human_login: bool = True
    supports_screenshots: bool = False


class ComplianceReport(BaseModel):
    adapter_name: str
    polling_permitted: bool
    booking_permitted: bool
    blocking_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class DailyReport(BaseModel):
    report_date_ist: str
    generated_at: datetime
    uptime_seconds: float
    current_state: AgentState
    checks_by_location: dict[str, int]
    meaningful_changes: int
    best_pair: AppointmentPair | None = None
    booking_status: str
    confirmation_numbers: dict[str, str] = Field(default_factory=dict)
    rate_limit_events: int
    failures_and_recoveries: list[str] = Field(default_factory=list)
    watchdog_alerts: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
