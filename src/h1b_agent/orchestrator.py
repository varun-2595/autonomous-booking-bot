"""Orchestrator coordinating monitoring, optimization, safety gates, and booking."""

from __future__ import annotations

import time
import uuid
from datetime import datetime
from typing import Any

import structlog

from h1b_agent.adapters.base import (
    HumanCheckpointRequiredError,
    PortalAdapter,
    RateLimitError,
)
from h1b_agent.adapters.manual_portal import ManualSnapshotAdapter
from h1b_agent.adapters.mock_portal import MockPortalAdapter
from h1b_agent.change_detector import SlotChangeDetector
from h1b_agent.compliance import ComplianceGate, ComplianceViolationError
from h1b_agent.config import Settings
from h1b_agent.db import Database, Repository
from h1b_agent.emergency_stop import EmergencyStopController
from h1b_agent.evidence import EvidenceStore
from h1b_agent.idempotency import IdempotencyManager
from h1b_agent.locking import (
    BookingLock,
    BookingLockHeldError,
    InMemoryBookingLock,
    RedisBookingLock,
    build_booking_lock,
    generate_worker_owner_id,
)
from h1b_agent.models import (
    AgentState,
    AppointmentPair,
    AppointmentType,
    AvailabilityObservation,
    BookingResult,
    BookingStepStatus,
    EvidenceReason,
    PairingRules,
    Slot,
    utc_now,
)
from h1b_agent.notifications import (
    NotificationService,
    build_daily_report,
    build_transports,
    format_daily_report,
)
from h1b_agent.optimizer import select_best_pair
from h1b_agent.scheduler import MonitoringScheduler
from h1b_agent.session_monitor import SessionHealthMonitor
from h1b_agent.state_machine import WorkflowStateMachine
from h1b_agent.watchdog import Watchdog

logger = structlog.get_logger(__name__)


def build_adapter(settings: Settings) -> PortalAdapter:
    if settings.portal_adapter == "mock":
        return MockPortalAdapter()
    return ManualSnapshotAdapter()


class AppointmentOrchestrator:
    """End-to-end compliance-gated appointment monitoring and booking coordinator."""

    def __init__(
        self,
        settings: Settings,
        adapter: PortalAdapter | None = None,
        db: Database | None = None,
        booking_lock: BookingLock | None = None,
        notifier: NotificationService | None = None,
    ) -> None:
        self.settings = settings
        self.started_at = time.monotonic()
        self.db = db or Database(settings.database_url)
        self.db.create_schema()
        self.repo = Repository(self.db)

        self.adapter = adapter or build_adapter(settings)
        self.compliance = ComplianceGate(settings)
        self.state_machine = WorkflowStateMachine(self.repo)
        self.change_detector = SlotChangeDetector(self.repo)
        self.idempotency = IdempotencyManager(self.repo)
        self.booking_lock = booking_lock or build_booking_lock(
            self.repo,
            redis_url=settings.redis_url,
            ttl_seconds=settings.booking_lock_ttl_seconds,
        )
        self.session_monitor = SessionHealthMonitor(
            self.repo, max_idle_seconds=settings.session_max_idle_seconds
        )
        self.emergency = EmergencyStopController(
            self.repo, authorized_operators=settings.authorized_operator_ids
        )
        self.watchdog = Watchdog(
            self.repo,
            stall_threshold_seconds=settings.watchdog_stall_threshold_seconds,
            missed_window_seconds=settings.watchdog_missed_window_seconds,
            max_restart_attempts=settings.watchdog_max_restart_attempts,
        )
        self.watchdog.register_component("orchestrator")
        self.watchdog.register_component("adapter")
        self.evidence = EvidenceStore(
            self.repo,
            base_dir=settings.evidence_dir,
            encryption_key=settings.evidence_encryption_key,
            retention_days=settings.evidence_retention_days,
            max_bytes=settings.evidence_max_bytes_per_file,
        )
        self.scheduler = MonitoringScheduler(settings, self.repo)
        self.notifier = notifier or NotificationService(
            self.repo,
            transports=build_transports(settings),
            dedup_window_seconds=settings.notification_dedup_window_seconds,
        )
        self.worker_id = generate_worker_owner_id(settings.booking_lock_owner_prefix)

    def uptime_seconds(self) -> float:
        return max(0.0, time.monotonic() - self.started_at)

    def pairing_rules(self) -> PairingRules:
        return PairingRules(
            ofc_must_precede_consular=self.settings.ofc_must_precede_consular,
            allow_cross_city_pairing=self.settings.allow_cross_city_pairing,
            min_gap_hours=self.settings.min_gap_hours,
            max_gap_days=self.settings.max_gap_days,
            prefer_same_centre=self.settings.prefer_same_centre,
            horizon_days=self.settings.search_horizon_days,
            allowed_consular_locations=self.settings.allowed_consular_locations,
            allowed_ofc_locations=self.settings.allowed_ofc_locations,
        )

    def get_latest_slots(self) -> list[Slot]:
        return self.repo.list_all_latest_slots(self.settings.search_locations)

    def get_best_pair(self, now: datetime | None = None) -> AppointmentPair | None:
        # Do not label a sequence "best/valid" while the official OFC/consular
        # ordering, gap, and cross-city rules remain unverified.
        if not self.settings.pairing_rules_verified:
            return None
        return select_best_pair(self.get_latest_slots(), self.pairing_rules(), now=now)

    def get_status(self) -> dict[str, Any]:
        ctrl = self.repo.get_control()
        report = self.compliance.evaluate(self.adapter.capabilities)
        return {
            "state": ctrl.agent_state,
            "adapter": self.adapter.capabilities.source_name,
            "emergency_stopped": bool(ctrl.emergency_stopped),
            "paused": bool(ctrl.paused),
            "stop_reason": ctrl.stop_reason,
            "cooldown_until": ctrl.cooldown_until.isoformat() if ctrl.cooldown_until else None,
            "session_usable": self.session_monitor.is_usable(),
            "lock_owner": self.booking_lock.current_owner(),
            "has_uncertain_transactions": self.repo.has_uncertain_transactions(),
            "compliance": report.model_dump(),
            "uptime_seconds": round(self.uptime_seconds(), 2),
        }

    def pause(self, actor: str = "operator", reason: str = "Manual pause") -> None:
        self.emergency.pause(actor=actor, reason=reason)
        self.notifier.notify(
            dedup_key=f"pause:{reason}",
            title="Agent Paused",
            body=f"Paused by {actor}: {reason}",
            force=True,
        )

    def emergency_stop(self, actor: str = "operator", reason: str = "Manual emergency stop") -> None:
        self.emergency.trigger_emergency_stop(actor=actor, reason=reason)
        self.notifier.notify(
            dedup_key="emergency_stop",
            title="EMERGENCY STOP ENGAGED",
            body=f"Stopped by {actor}: {reason}. Persisted across restarts until authorized resume.",
            force=True,
        )

    def resume(self, actor: str = "operator", confirm_token: str | None = None) -> None:
        self.emergency.resume(actor=actor, confirm_token=confirm_token)
        self.notifier.notify(
            dedup_key="resume",
            title="Agent Resumed",
            body=f"Resumed by authorized operator {actor}.",
            force=True,
        )

    def ingest_manual_observation(self, observation: AvailabilityObservation) -> dict[str, Any]:
        """Human-in-the-loop path: record operator-provided slot availability safely."""
        if self.emergency.is_stopped():
            return {"status": "blocked", "reason": "EMERGENCY_STOP active"}
        if isinstance(self.adapter, ManualSnapshotAdapter):
            self.adapter.ingest_observation(observation)
        diff, is_first = self.change_detector.process_observation(observation)
        if observation.raw_screenshot and (is_first or diff.is_meaningful):
            reason = (
                EvidenceReason.INITIAL_LOCATION_SNAPSHOT
                if is_first
                else EvidenceReason.MEANINGFUL_CHANGE
            )
            self._capture_evidence(
                observation.raw_screenshot,
                observation.scan_id,
                observation.location,
                observation.appointment_type,
                reason,
                observation.screenshot_content_type,
                redacted_verified=observation.screenshot_redacted,
            )
        if diff.is_meaningful:
            self.notifier.notify(
                dedup_key=f"diff:{diff.location}:{diff.appointment_type.value}:{diff.summary()}",
                title=f"Slot Change: {diff.location} ({diff.appointment_type.value})",
                body=f"{diff.summary()} (source={observation.source})",
            )
        best = self.get_best_pair()
        return {
            "status": "ingested",
            "meaningful_change": diff.is_meaningful,
            "summary": diff.summary(),
            "best_pair": best.model_dump(mode="json") if best else None,
        }

    def run_cycle(self, attempt_booking: bool = False) -> dict[str, Any]:
        """Execute one safe monitoring (and compliance-gated booking) cycle."""
        self.watchdog.heartbeat("orchestrator")

        if self.emergency.is_stopped():
            return {"status": "EMERGENCY_STOP", "message": "Halted by persisted emergency stop."}
        if self.emergency.is_paused():
            return {"status": "PAUSED", "message": "Workflow is paused."}

        # Ensure uncertain transactions are reconciled before scanning or booking again.
        if self.repo.has_uncertain_transactions():
            return self._reconcile_uncertain_transactions()

        compliance_report = self.compliance.evaluate(self.adapter.capabilities)
        if not compliance_report.polling_permitted:
            self._safe_transition(
                AgentState.HUMAN_CHECKPOINT,
                reason="Compliance gate blocked automated polling",
            )
            return {
                "status": "HUMAN_CHECKPOINT",
                "reason": compliance_report.blocking_reasons,
            }

        allowed, budget_reason = self.scheduler.can_issue_request()
        if not allowed:
            self._safe_transition(AgentState.RATE_LIMITED, reason=budget_reason)
            return {"status": "RATE_LIMITED", "reason": budget_reason}

        # Reset from transient ready/terminal states cleanly.
        if self.state_machine.current_state in (
            AgentState.HUMAN_CHECKPOINT,
            AgentState.RATE_LIMITED,
            AgentState.RECOVERY,
        ):
            self.state_machine.transition(AgentState.INITIALIZED, reason="Cycle restart")

        # 1. Verify session health (reuse valid session; recover only via permitted flow)
        session_status = self.adapter.check_session()
        self.watchdog.heartbeat("adapter")
        monitored = self.session_monitor.update(
            authenticated=session_status.authenticated,
            navigation_state=session_status.navigation_state,
            expires_at=session_status.expires_at,
            session_token=session_status.session_id_hash,
            error=session_status.last_error,
            requires_human_action=session_status.requires_human_action,
        )
        if not monitored.authenticated:
            if monitored.requires_human_action:
                self._safe_transition(
                    AgentState.HUMAN_CHECKPOINT,
                    reason=monitored.last_error or "Human verification required",
                )
                self.notifier.notify(
                    dedup_key="session:human_checkpoint",
                    title="Human Checkpoint Required",
                    body=monitored.last_error or "Portal requires manual login/verification.",
                )
                return {"status": "HUMAN_CHECKPOINT", "reason": monitored.last_error}

            self._safe_transition(AgentState.RECOVERY, reason="Attempting permitted session recovery")
            recovered = self.adapter.recover_session()
            monitored = self.session_monitor.update(
                authenticated=recovered.authenticated,
                navigation_state=recovered.navigation_state,
                expires_at=recovered.expires_at,
                session_token=recovered.session_id_hash,
                error=recovered.last_error,
                requires_human_action=recovered.requires_human_action,
            )
            if not monitored.authenticated:
                self._safe_transition(
                    AgentState.HUMAN_CHECKPOINT,
                    reason="Session recovery failed; manual intervention required",
                )
                self.notifier.notify(
                    dedup_key="session:recovery_failed",
                    title="Session Recovery Failed",
                    body="Unable to restore session via permitted flow.",
                )
                return {"status": "HUMAN_CHECKPOINT", "reason": "Session recovery failed"}
            self.state_machine.transition(AgentState.AUTHORIZED_SESSION, reason="Session restored")
        else:
            self._safe_transition(AgentState.AUTHORIZED_SESSION, reason="Valid session reused")

        # 2. Availability scan across configured locations and both appointment types
        scan_id = f"scan-{uuid.uuid4().hex[:12]}"
        self._safe_transition(AgentState.AVAILABILITY_SCAN, reason=scan_id)
        changes_detected = 0

        for location in self.settings.search_locations:
            for appt_type in (AppointmentType.OFC, AppointmentType.CONSULAR):
                if self.emergency.is_stopped():
                    return {"status": "EMERGENCY_STOP", "scan_id": scan_id}
                try:
                    # Enforce the request budget immediately before EVERY outbound
                    # availability call, not once per scan. This prevents a 5x2
                    # location/type loop from overshooting the configured budget.
                    allowed, budget_reason = self.scheduler.consume_request()
                    if not allowed:
                        self._safe_transition(AgentState.RATE_LIMITED, reason=budget_reason)
                        return {
                            "status": "RATE_LIMITED",
                            "reason": budget_reason,
                            "scan_id": scan_id,
                            "requests_completed": changes_detected,
                        }
                    obs = self.adapter.fetch_availability(
                        scan_id=scan_id,
                        location=location,
                        appointment_type=appt_type,
                        horizon_days=self.settings.search_horizon_days,
                    )
                except RateLimitError as exc:
                    return self._handle_rate_limit(exc, location=location)
                except HumanCheckpointRequiredError as exc:
                    self._safe_transition(AgentState.HUMAN_CHECKPOINT, reason=str(exc))
                    self.notifier.notify(
                        dedup_key=f"checkpoint:{location}",
                        title="Human Verification Required",
                        body=str(exc),
                    )
                    return {"status": "HUMAN_CHECKPOINT", "reason": str(exc)}

                diff, is_first = self.change_detector.process_observation(obs)
                if diff.is_meaningful:
                    changes_detected += 1
                    self.notifier.notify(
                        dedup_key=f"diff:{location}:{appt_type.value}:{diff.summary()}",
                        title=f"Slot Change: {location} ({appt_type.value})",
                        body=diff.summary(),
                    )
                if obs.raw_screenshot and (is_first or diff.is_meaningful):
                    reason = (
                        EvidenceReason.INITIAL_LOCATION_SNAPSHOT
                        if is_first
                        else EvidenceReason.MEANINGFUL_CHANGE
                    )
                    self._capture_evidence(
                        obs.raw_screenshot,
                        scan_id,
                        location,
                        appt_type,
                        reason,
                        obs.screenshot_content_type,
                        redacted_verified=obs.screenshot_redacted,
                    )

        self.watchdog.mark_window_completed()

        # 3. Deterministic pairing optimization
        best_pair = self.get_best_pair()
        if best_pair is None:
            self._safe_transition(AgentState.AUTHORIZED_SESSION, reason="No valid pair found")
            return {
                "status": "NO_MATCH",
                "scan_id": scan_id,
                "changes_detected": changes_detected,
            }

        self.state_machine.transition(AgentState.MATCH_FOUND, reason=best_pair.pair_key)
        self.notifier.notify(
            dedup_key=f"best_pair:{best_pair.pair_key}",
            title="Best Valid Appointment Pair Found",
            body=(
                f"OFC: {best_pair.ofc_slot.location} @ {best_pair.ofc_slot.start_time.isoformat()}\n"
                f"Consular: {best_pair.consular_slot.location} @ {best_pair.consular_slot.start_time.isoformat()}\n"
                f"Same centre: {best_pair.same_centre}, Gap: {best_pair.gap_hours}h"
            ),
        )

        if not attempt_booking:
            self._safe_transition(
                AgentState.HUMAN_CHECKPOINT,
                reason="Match found; auto-booking not requested for this cycle",
            )
            return {
                "status": "MATCH_FOUND",
                "scan_id": scan_id,
                "changes_detected": changes_detected,
                "best_pair": best_pair.model_dump(mode="json"),
            }

        return self._execute_booking(best_pair, scan_id)

    def _execute_booking(self, pair: AppointmentPair, scan_id: str) -> dict[str, Any]:
        try:
            self.compliance.require_booking_permitted(self.adapter.capabilities)
        except ComplianceViolationError as exc:
            self._safe_transition(AgentState.HUMAN_CHECKPOINT, reason=str(exc))
            return {
                "status": "HUMAN_CHECKPOINT",
                "reason": str(exc),
                "best_pair": pair.model_dump(mode="json"),
            }

        auth_id = self.settings.applicant_authorization_id
        assert auth_id is not None  # Guaranteed by ComplianceGate

        # Step 1: Revalidate both slots immediately before locking & submitting
        self.state_machine.transition(AgentState.REVALIDATE, reason=pair.pair_key)
        try:
            ofc_ok = self.adapter.revalidate_slot(pair.ofc_slot)
            cons_ok = self.adapter.revalidate_slot(pair.consular_slot)
        except RateLimitError as exc:
            return self._handle_rate_limit(exc, location=pair.ofc_slot.location)

        if not (ofc_ok and cons_ok):
            self.state_machine.transition(
                AgentState.AVAILABILITY_SCAN, reason="Revalidation failed; slot gone"
            )
            return {"status": "SLOT_LOST_ON_REVALIDATE", "pair_key": pair.pair_key}

        if self.emergency.is_stopped():
            return {"status": "EMERGENCY_STOP", "pair_key": pair.pair_key}

        # Step 2: Acquire distributed booking lock
        acquired = self.booking_lock.acquire(self.worker_id, idempotency_key=pair.pair_key)
        if not acquired:
            return {
                "status": "LOCK_BUSY",
                "owner": self.booking_lock.current_owner(),
                "pair_key": pair.pair_key,
            }

        uncertain_triggered = False
        try:
            # Step 3: OFC booking with idempotency and independent confirmation check
            ofc_result = self._book_single_step(
                pair=pair,
                step=AppointmentType.OFC,
                auth_id=auth_id,
                scan_id=scan_id,
                booking_state=AgentState.OFC_BOOKING,
                confirmed_state=AgentState.OFC_CONFIRMED,
            )
            if ofc_result["status"] == "UNCERTAIN":
                uncertain_triggered = True
                return ofc_result
            if ofc_result["status"] != "CONFIRMED":
                return ofc_result

            if self.emergency.is_stopped():
                return {"status": "EMERGENCY_STOP", "ofc": ofc_result}

            # Step 4: Consular booking with idempotency and independent confirmation check
            cons_result = self._book_single_step(
                pair=pair,
                step=AppointmentType.CONSULAR,
                auth_id=auth_id,
                scan_id=scan_id,
                booking_state=AgentState.CONSULAR_BOOKING,
                confirmed_state=AgentState.BOTH_CONFIRMED,
            )
            if cons_result["status"] == "UNCERTAIN":
                uncertain_triggered = True
                return cons_result
            if cons_result["status"] != "CONFIRMED":
                return cons_result

            self.notifier.notify(
                dedup_key=f"both_confirmed:{pair.pair_key}",
                title="Appointments Confirmed (OFC + Consular)",
                body=(
                    f"OFC Confirmation: {ofc_result['confirmation_number']} "
                    f"({pair.ofc_slot.location} @ {pair.ofc_slot.start_time.isoformat()})\n"
                    f"Consular Confirmation: {cons_result['confirmation_number']} "
                    f"({pair.consular_slot.location} @ {pair.consular_slot.start_time.isoformat()})"
                ),
                force=True,
            )
            return {
                "status": "BOTH_CONFIRMED",
                "pair_key": pair.pair_key,
                "ofc": ofc_result,
                "consular": cons_result,
            }
        finally:
            if not uncertain_triggered and not self.repo.has_uncertain_transactions():
                try:
                    self.booking_lock.release(self.worker_id, idempotency_key=pair.pair_key)
                except BookingLockHeldError:
                    logger.warning("lock_kept_due_to_uncertain_booking", pair_key=pair.pair_key)

    def _book_single_step(
        self,
        pair: AppointmentPair,
        step: AppointmentType,
        auth_id: str,
        scan_id: str,
        booking_state: AgentState,
        confirmed_state: AgentState,
    ) -> dict[str, Any]:
        slot = pair.ofc_slot if step == AppointmentType.OFC else pair.consular_slot
        decision = self.idempotency.prepare_step(pair, step, auth_id)
        if not decision.allowed_to_submit:
            if decision.existing_status == BookingStepStatus.CONFIRMED and decision.transaction:
                self._safe_transition(confirmed_state, reason=f"{step.value} already verified")
                return {
                    "status": "CONFIRMED",
                    "deduplicated": True,
                    "confirmation_number": decision.transaction.confirmation_number,
                    "idempotency_key": decision.key,
                }
            if decision.existing_status in (
                BookingStepStatus.UNCERTAIN,
                BookingStepStatus.SUBMITTED,
            ):
                self._pin_lock_for_uncertain(decision.key)
                self._safe_transition(AgentState.BOOKING_UNCERTAIN, reason=decision.reason)
                return {
                    "status": "UNCERTAIN",
                    "idempotency_key": decision.key,
                    "reason": decision.reason,
                }

        self.state_machine.transition(booking_state, reason=decision.key)
        self.idempotency.mark_submitted(decision.key)

        try:
            submit_result: BookingResult = self.adapter.submit_booking(
                slot=slot,
                idempotency_key=decision.key,
                authorization_id=auth_id,
            )
        except RateLimitError as exc:
            self.idempotency.mark_uncertain(
                decision.key, f"Rate limit during submission: {exc}"
            )
            self._pin_lock_for_uncertain(decision.key)
            self._handle_rate_limit(exc, location=slot.location)
            return {
                "status": "UNCERTAIN",
                "idempotency_key": decision.key,
                "reason": str(exc),
            }
        except Exception as exc:
            self.idempotency.mark_uncertain(decision.key, f"Ambiguous error: {exc}")
            self._pin_lock_for_uncertain(decision.key)
            self._safe_transition(AgentState.BOOKING_UNCERTAIN, reason=str(exc))
            return {
                "status": "UNCERTAIN",
                "idempotency_key": decision.key,
                "reason": str(exc),
            }

        if submit_result.status == BookingStepStatus.UNCERTAIN:
            self.idempotency.mark_uncertain(decision.key, submit_result.message)
            self._pin_lock_for_uncertain(decision.key)
            self._safe_transition(AgentState.BOOKING_UNCERTAIN, reason=submit_result.message)
            if submit_result.raw_evidence:
                self._capture_evidence(
                    submit_result.raw_evidence,
                    scan_id,
                    slot.location,
                    step,
                    EvidenceReason.BOOKING_SUBMISSION_FAILURE,
                )
            self.notifier.notify(
                dedup_key=f"uncertain:{decision.key}",
                title=f"Booking Uncertain ({step.value})",
                body=f"Lock retained pending reconciliation. key={decision.key}",
                force=True,
            )
            return {
                "status": "UNCERTAIN",
                "idempotency_key": decision.key,
                "reason": submit_result.message,
            }

        if submit_result.status == BookingStepStatus.FAILED:
            self.idempotency.mark_failed(decision.key, submit_result.message)
            self._safe_transition(AgentState.HUMAN_CHECKPOINT, reason=submit_result.message)
            if submit_result.raw_evidence:
                self._capture_evidence(
                    submit_result.raw_evidence,
                    scan_id,
                    slot.location,
                    step,
                    EvidenceReason.BOOKING_SUBMISSION_FAILURE,
                )
            return {
                "status": "FAILED",
                "idempotency_key": decision.key,
                "reason": submit_result.message,
            }

        # Independently verify confirmation — never infer success from submit click alone.
        verified = self.adapter.verify_confirmation(
            slot=slot,
            idempotency_key=decision.key,
            confirmation_number=submit_result.confirmation_number,
        )
        if not verified.verified or not verified.confirmation_number:
            self.idempotency.mark_uncertain(
                decision.key, "Confirmation could not be independently verified."
            )
            self._pin_lock_for_uncertain(decision.key)
            self._safe_transition(
                AgentState.BOOKING_UNCERTAIN, reason="Unverified confirmation"
            )
            if verified.raw_evidence:
                self._capture_evidence(
                    verified.raw_evidence,
                    scan_id,
                    slot.location,
                    step,
                    EvidenceReason.CONFIRMATION_FAILURE,
                )
            return {
                "status": "UNCERTAIN",
                "idempotency_key": decision.key,
                "reason": "Independent confirmation verification failed.",
            }

        self.idempotency.mark_confirmed(
            decision.key,
            confirmation_number=verified.confirmation_number,
            message=verified.message,
        )
        if verified.raw_evidence:
            self._capture_evidence(
                verified.raw_evidence,
                scan_id,
                slot.location,
                step,
                EvidenceReason.CONFIRMATION_PROOF,
            )
        self.state_machine.transition(confirmed_state, reason=verified.confirmation_number)
        return {
            "status": "CONFIRMED",
            "idempotency_key": decision.key,
            "confirmation_number": verified.confirmation_number,
            "verified": True,
        }

    def _reconcile_uncertain_transactions(self) -> dict[str, Any]:
        uncertain = self.repo.list_transactions(status=BookingStepStatus.UNCERTAIN, limit=10)
        resolved: list[dict[str, Any]] = []
        still_uncertain = False

        for tx in uncertain:
            step = AppointmentType(tx.step)
            dummy_slot = Slot(
                location=tx.location,
                appointment_type=step,
                start_time=tx.slot_time,
            )
            check = self.adapter.verify_confirmation(
                slot=dummy_slot,
                idempotency_key=tx.idempotency_key,
                confirmation_number=tx.confirmation_number,
            )
            if check.status == BookingStepStatus.CONFIRMED and check.verified and check.confirmation_number:
                self.idempotency.mark_confirmed(
                    tx.idempotency_key,
                    confirmation_number=check.confirmation_number,
                    message="Reconciled from BOOKING_UNCERTAIN",
                )
                target = (
                    AgentState.OFC_CONFIRMED
                    if step == AppointmentType.OFC
                    else AgentState.BOTH_CONFIRMED
                )
                self._safe_transition(target, reason=f"Reconciled {check.confirmation_number}")
                resolved.append(
                    {
                        "idempotency_key": tx.idempotency_key,
                        "status": "CONFIRMED",
                        "confirmation_number": check.confirmation_number,
                    }
                )
            elif check.status == BookingStepStatus.FAILED:
                self.idempotency.mark_failed(
                    tx.idempotency_key, "Reconciled: portal confirmed booking did not occur"
                )
                resolved.append(
                    {"idempotency_key": tx.idempotency_key, "status": "FAILED"}
                )
            else:
                still_uncertain = True

        if not still_uncertain:
            owner = self.booking_lock.current_owner()
            # Never force-delete a lock: release only if this worker still owns it.
            # Redis Lua release verifies ownership atomically.
            if owner == self.worker_id:
                self.booking_lock.release(
                    self.worker_id, idempotency_key="reconciled"
                )

        return {
            "status": "BOOKING_UNCERTAIN" if still_uncertain else "RECONCILED",
            "resolved": resolved,
        }

    def _pin_lock_for_uncertain(self, idempotency_key: str) -> None:
        if isinstance(self.booking_lock, (InMemoryBookingLock, RedisBookingLock)):
            self.booking_lock.hold_for_uncertain(self.worker_id, idempotency_key)

    def _handle_rate_limit(self, exc: RateLimitError, location: str) -> dict[str, Any]:
        event = self.scheduler.record_rate_limit(
            source=self.adapter.capabilities.source_name,
            reason=str(exc),
            http_status=exc.http_status,
            retry_after_seconds=exc.retry_after_seconds,
        )
        self._safe_transition(AgentState.RATE_LIMITED, reason=str(exc))
        self.notifier.notify(
            dedup_key=f"rate_limit:{event.source}:{event.http_status}",
            title="Rate Limit Triggered — Requests Halted",
            body=(
                f"Location: {location}\n"
                f"Status: {event.http_status}\n"
                f"Cooldown until: {event.cooldown_until.isoformat()}"
            ),
            force=True,
        )
        return {
            "status": "RATE_LIMITED",
            "cooldown_until": event.cooldown_until.isoformat(),
            "reason": str(exc),
        }

    def _capture_evidence(
        self,
        raw_bytes: bytes,
        scan_id: str,
        location: str,
        appointment_type: AppointmentType | None,
        reason: EvidenceReason,
        content_type: str = "image/png",
        redacted_verified: bool = False,
    ) -> None:
        if not redacted_verified:
            self.repo.record_audit(
                category="evidence",
                event_type="SCREENSHOT_SKIPPED_UNREDACTED",
                message=(
                    f"Skipped screenshot for {location} ({reason.value}); "
                    "redaction was not explicitly verified."
                ),
            )
            return
        stored = self.evidence.store(
            raw_bytes=raw_bytes,
            scan_id=scan_id,
            location=location,
            appointment_type=appointment_type,
            reason=reason,
            content_type=content_type,
            redacted_verified=redacted_verified,
        )
        if stored.should_notify_telegram and not stored.deduplicated:
            caption = f"{location} | {appointment_type.value if appointment_type else 'N/A'} | {reason.value}"
            self.notifier.notify_screenshot(
                dedup_key=f"evidence:{stored.record.sha256}",
                caption=caption,
                image_bytes=raw_bytes,
            )

    def send_daily_report(self) -> DailyReport:
        report = build_daily_report(self)
        body = format_daily_report(report)
        self.notifier.notify(
            dedup_key=f"daily_report:{report.report_date_ist}",
            title=f"Daily Report — {report.report_date_ist}",
            body=body,
            force=True,
        )
        return report

    def run_watchdog_check(self) -> dict[str, Any]:
        """Periodic 24x7 health evaluation with alert escalation."""
        report = self.compliance.evaluate(self.adapter.capabilities)
        status = self.watchdog.evaluate(
            expect_monitoring_windows=report.polling_permitted and self.emergency.can_run()
        )
        if not status.healthy and status.escalations:
            self.notifier.notify(
                dedup_key=f"watchdog:{','.join(sorted(status.stalled_components))}:{status.missed_window}",
                title="Watchdog Alert",
                body="\n".join(status.escalations),
            )
        return {
            "healthy": status.healthy,
            "stalled_components": status.stalled_components,
            "missed_window": status.missed_window,
            "escalations": status.escalations,
        }

    def run_scheduled_tick(self) -> dict[str, Any]:
        """Continuous scheduler tick; run only when a weighted check is due."""
        self.watchdog.heartbeat("scheduler")
        if not self.emergency.can_run():
            return {"status": "skipped", "reason": "paused_or_stopped"}
        report = self.compliance.evaluate(self.adapter.capabilities)
        if not report.polling_permitted:
            return {"status": "skipped", "reason": "compliance_gate_blocked"}
        action = self.scheduler.due_action(polling_permitted=True)
        if action is None:
            return {"status": "not_due"}
        try:
            result = self.run_cycle(attempt_booking=False)
        finally:
            # Persist the cadence even if a scan errors, preventing tight retry loops.
            self.scheduler.mark_check_executed(action)
        return {
            **result,
            "schedule_kind": action.kind,
            "schedule_note": action.note,
        }

    def _safe_transition(self, target: AgentState, reason: str) -> None:
        try:
            self.state_machine.transition(target, reason=reason)
        except Exception as exc:
            logger.warning(
                "state_transition_skipped",
                target=target.value,
                reason=reason,
                error=str(exc),
            )
