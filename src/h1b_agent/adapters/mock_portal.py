"""Deterministic mock portal adapter for end-to-end testing and simulation."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from h1b_agent.adapters.base import (
    HumanCheckpointRequiredError,
    PortalAdapter,
    RateLimitError,
)
from h1b_agent.models import (
    AdapterCapabilities,
    AppointmentType,
    AvailabilityObservation,
    BookingResult,
    BookingStepStatus,
    SessionHealthStatus,
    Slot,
    utc_now,
)


class MockPortalAdapter(PortalAdapter):
    """Simulates a compliant portal API for all five Indian locations (zero live traffic)."""

    def __init__(
        self,
        seed_slots: list[Slot] | None = None,
        terms_verified: bool = True,
    ) -> None:
        self._terms_verified = terms_verified
        self._authenticated = True
        self._expires_at = utc_now() + timedelta(hours=2)
        self._slots: dict[tuple[str, AppointmentType], list[Slot]] = {}
        self._bookings: dict[str, BookingResult] = {}
        self._inject_rate_limit: RateLimitError | None = None
        self._inject_uncertain_next_submit: bool = False
        self._inject_human_checkpoint: bool = False
        self._submit_call_count: int = 0

        if seed_slots:
            for slot in seed_slots:
                self._slots.setdefault((slot.location, slot.appointment_type), []).append(slot)

    @property
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            source_name="mock-portal-simulator",
            is_mock=True,
            is_manual=False,
            terms_verified=self._terms_verified,
            supports_automated_polling=True,
            supports_automated_booking=True,
            requires_human_login=False,
            supports_screenshots=True,
        )

    @property
    def submit_call_count(self) -> int:
        return self._submit_call_count

    def set_slots(self, location: str, appointment_type: AppointmentType, slots: list[Slot]) -> None:
        self._slots[(location, appointment_type)] = list(slots)

    def add_slot(self, slot: Slot) -> None:
        """Add a synthetic slot to the simulator for local change-detection tests."""
        key = (slot.location, slot.appointment_type)
        current = self._slots.setdefault(key, [])
        if not any(existing.canonical_key == slot.canonical_key for existing in current):
            current.append(slot)

    def inject_rate_limit(self, retry_after_seconds: int = 120) -> None:
        self._inject_rate_limit = RateLimitError(
            "Simulated HTTP 429 rate limit",
            http_status=429,
            retry_after_seconds=retry_after_seconds,
        )

    def inject_uncertain_timeout(self, enabled: bool = True) -> None:
        self._inject_uncertain_next_submit = enabled

    def inject_human_checkpoint(self, enabled: bool = True) -> None:
        self._inject_human_checkpoint = enabled

    def expire_session(self) -> None:
        self._authenticated = False
        self._expires_at = utc_now() - timedelta(minutes=1)

    def check_session(self) -> SessionHealthStatus:
        if self._inject_human_checkpoint:
            return SessionHealthStatus(
                authenticated=False,
                navigation_state="security_checkpoint",
                requires_human_action=True,
                last_error="Simulated MFA/security verification required.",
            )
        return SessionHealthStatus(
            authenticated=self._authenticated and utc_now() < self._expires_at,
            expires_at=self._expires_at,
            navigation_state="appointment_home" if self._authenticated else "login_page",
            session_id_hash="mock-session-ref",
        )

    def recover_session(self) -> SessionHealthStatus:
        if self._inject_human_checkpoint:
            return self.check_session()
        self._authenticated = True
        self._expires_at = utc_now() + timedelta(hours=2)
        return self.check_session()

    def fetch_availability(
        self,
        scan_id: str,
        location: str,
        appointment_type: AppointmentType,
        horizon_days: int,
    ) -> AvailabilityObservation:
        if self._inject_rate_limit is not None:
            exc = self._inject_rate_limit
            self._inject_rate_limit = None
            raise exc
        if self._inject_human_checkpoint:
            raise HumanCheckpointRequiredError("Simulated human verification challenge.")
        now = utc_now()
        limit = now + timedelta(days=horizon_days)
        raw_slots = self._slots.get((location, appointment_type), [])
        filtered = [s for s in raw_slots if now <= s.start_time <= limit]
        summary = f"{location}|{appointment_type.value}|count={len(filtered)}|dates=" + ",".join(
            sorted(s.date_key for s in filtered)
        )
        fake_png = f"MOCK_PNG:{summary}".encode("utf-8")
        return AvailabilityObservation(
            scan_id=scan_id,
            location=location,
            appointment_type=appointment_type,
            observed_at=now,
            slots=filtered,
            source="mock-portal-simulator",
            raw_screenshot=fake_png,
            screenshot_content_type="image/png",
        )

    def revalidate_slot(self, slot: Slot) -> bool:
        if self._inject_rate_limit is not None:
            exc = self._inject_rate_limit
            self._inject_rate_limit = None
            raise exc
        current = self._slots.get((slot.location, slot.appointment_type), [])
        return any(item.canonical_key == slot.canonical_key for item in current)

    def submit_booking(
        self,
        slot: Slot,
        idempotency_key: str,
        authorization_id: str,
    ) -> BookingResult:
        self._submit_call_count += 1
        if idempotency_key in self._bookings:
            return self._bookings[idempotency_key]

        if self._inject_uncertain_next_submit:
            self._inject_uncertain_next_submit = False
            conf = f"MOCK-{slot.appointment_type.value}-{uuid.uuid4().hex[:8].upper()}"
            # Simulate network timeout after portal actually accepted booking.
            self._bookings[idempotency_key] = BookingResult(
                status=BookingStepStatus.CONFIRMED,
                confirmation_number=conf,
                verified=True,
                message="Confirmed on mock portal after simulated timeout.",
                raw_evidence=f"CONFIRMED:{conf}:{slot.canonical_key}".encode("utf-8"),
            )
            return BookingResult(
                status=BookingStepStatus.UNCERTAIN,
                verified=False,
                message="Simulated timeout after submission; portal confirmation unknown.",
            )

        if not self.revalidate_slot(slot):
            return BookingResult(
                status=BookingStepStatus.FAILED,
                verified=False,
                message="Slot no longer available at submission time.",
            )

        conf = f"MOCK-{slot.appointment_type.value}-{uuid.uuid4().hex[:8].upper()}"
        result = BookingResult(
            status=BookingStepStatus.CONFIRMED,
            confirmation_number=conf,
            verified=False,  # Must be independently verified via verify_confirmation()
            message=f"Submitted for auth={authorization_id}",
            raw_evidence=f"CONFIRMED:{conf}:{slot.canonical_key}".encode("utf-8"),
        )
        self._bookings[idempotency_key] = result.model_copy(update={"verified": True})
        return result

    def verify_confirmation(
        self,
        slot: Slot,
        idempotency_key: str,
        confirmation_number: str | None = None,
    ) -> BookingResult:
        recorded = self._bookings.get(idempotency_key)
        if recorded is None:
            return BookingResult(
                status=BookingStepStatus.FAILED,
                verified=False,
                message="No confirmed booking found for idempotency key.",
            )
        return recorded.model_copy(update={"verified": True})
