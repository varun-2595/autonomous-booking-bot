"""Safe human-in-the-loop manual snapshot adapter (default production-safe mode)."""

from __future__ import annotations

from h1b_agent.adapters.base import HumanCheckpointRequiredError, PortalAdapter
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


class ManualSnapshotAdapter(PortalAdapter):
    """Stores operator-supplied observations without touching usvisascheduling.com.

    This is the default adapter because usvisascheduling.com prohibits automated access,
    bots, scrapers, and unattended booking scripts.
    """

    def __init__(self) -> None:
        self._buffer: dict[tuple[str, AppointmentType], AvailabilityObservation] = {}

    @property
    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            source_name="manual-snapshot",
            is_mock=False,
            is_manual=True,
            terms_verified=False,
            supports_automated_polling=False,
            supports_automated_booking=False,
            requires_human_login=True,
            supports_screenshots=False,
        )

    def ingest_observation(self, observation: AvailabilityObservation) -> None:
        self._buffer[(observation.location, observation.appointment_type)] = observation

    def check_session(self) -> SessionHealthStatus:
        return SessionHealthStatus(
            authenticated=False,
            navigation_state="manual_mode",
            requires_human_action=True,
            last_error="Manual mode: applicant logs in and books directly on the official portal.",
        )

    def recover_session(self) -> SessionHealthStatus:
        return self.check_session()

    def fetch_availability(
        self,
        scan_id: str,
        location: str,
        appointment_type: AppointmentType,
        horizon_days: int,
    ) -> AvailabilityObservation:
        key = (location, appointment_type)
        obs = self._buffer.get(key)
        if obs is not None:
            return obs.model_copy(update={"scan_id": scan_id})
        return AvailabilityObservation(
            scan_id=scan_id,
            location=location,
            appointment_type=appointment_type,
            observed_at=utc_now(),
            slots=[],
            source="manual-snapshot",
        )

    def revalidate_slot(self, slot: Slot) -> bool:
        return False

    def submit_booking(
        self,
        slot: Slot,
        idempotency_key: str,
        authorization_id: str,
    ) -> BookingResult:
        raise HumanCheckpointRequiredError(
            "Manual mode prohibits automated booking; complete booking directly on the portal."
        )

    def verify_confirmation(
        self,
        slot: Slot,
        idempotency_key: str,
        confirmation_number: str | None = None,
    ) -> BookingResult:
        return BookingResult(
            status=BookingStepStatus.SKIPPED,
            verified=False,
            message="Manual verification required on the official portal.",
        )
