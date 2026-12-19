"""Portal adapter interfaces and exception hierarchy."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from h1b_agent.models import (
    AdapterCapabilities,
    AppointmentType,
    AvailabilityObservation,
    BookingResult,
    SessionHealthStatus,
    Slot,
)


class RateLimitError(RuntimeError):
    """Raised when a permitted portal interface responds with a rate-limit signal."""

    def __init__(
        self,
        message: str,
        http_status: int | None = 429,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.retry_after_seconds = retry_after_seconds


class SessionExpiredError(RuntimeError):
    """Raised when the current session is invalid or expired."""


class HumanCheckpointRequiredError(RuntimeError):
    """Raised when MFA, CAPTCHA, security verification, or human action is needed."""


class AuthorizedBrowserProvider(ABC):
    """Extension point for an expressly authorized cloud browser provider.

    No concrete driver for usvisascheduling.com is included because its Terms of Use
    prohibit automated access, bots, scrapers, and unauthorized extensions.
    """

    @abstractmethod
    def is_connected(self) -> bool:
        """Return whether the authorized session container is healthy."""

    @abstractmethod
    def capture_redacted_screenshot(self, location: str) -> bytes | None:
        """Return redacted screenshot bytes without credentials, OTPs, or tokens."""


class PortalAdapter(ABC):
    """Abstract interface decoupling monitoring/booking logic from any specific portal."""

    @property
    @abstractmethod
    def capabilities(self) -> AdapterCapabilities:
        """Declare exact permitted capabilities and verification state."""

    @abstractmethod
    def check_session(self) -> SessionHealthStatus:
        """Inspect current session state using permitted mechanisms only."""

    @abstractmethod
    def recover_session(self) -> SessionHealthStatus:
        """Attempt recovery only via permitted login flows; escalate if human action needed."""

    @abstractmethod
    def fetch_availability(
        self,
        scan_id: str,
        location: str,
        appointment_type: AppointmentType,
        horizon_days: int,
    ) -> AvailabilityObservation:
        """Retrieve availability for a location and appointment type."""

    @abstractmethod
    def revalidate_slot(self, slot: Slot) -> bool:
        """Confirm a previously observed slot is still available right before booking."""

    @abstractmethod
    def submit_booking(
        self,
        slot: Slot,
        idempotency_key: str,
        authorization_id: str,
    ) -> BookingResult:
        """Submit a single permitted booking request."""

    @abstractmethod
    def verify_confirmation(
        self,
        slot: Slot,
        idempotency_key: str,
        confirmation_number: str | None = None,
    ) -> BookingResult:
        """Independently verify booking confirmation status through the portal."""

    def now(self) -> datetime:
        from h1b_agent.models import utc_now

        return utc_now()
