"""Feature B: Idempotency keys, duplicate-submission prevention, and reconciliation."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from h1b_agent.db import BookingTransactionORM, Repository
from h1b_agent.models import AppointmentPair, AppointmentType, BookingStepStatus


def compute_idempotency_key(
    authorization_id: str,
    pair_key: str,
    step: AppointmentType,
) -> str:
    """Deterministic SHA-256 key uniquely identifying one booking step."""
    material = f"{authorization_id}|{pair_key}|{step.value}"
    digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]
    return f"tx-{step.value.lower()}-{digest}"


@dataclass(frozen=True)
class IdempotencyDecision:
    key: str
    allowed_to_submit: bool
    existing_status: BookingStepStatus | None
    reason: str
    transaction: BookingTransactionORM | None = None


class IdempotencyManager:
    """Prevents duplicate booking submissions across retries, timeouts, and restarts."""

    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    def prepare_step(
        self,
        pair: AppointmentPair,
        step: AppointmentType,
        authorization_id: str,
    ) -> IdempotencyDecision:
        key = compute_idempotency_key(authorization_id, pair.pair_key, step)
        slot = pair.ofc_slot if step == AppointmentType.OFC else pair.consular_slot
        tx, created = self.repo.create_or_get_transaction(
            idempotency_key=key,
            pair_key=pair.pair_key,
            step=step,
            location=slot.location,
            slot_time=slot.start_time,
            authorization_id=authorization_id,
        )
        if created:
            return IdempotencyDecision(
                key=key,
                allowed_to_submit=True,
                existing_status=None,
                reason="New idempotency key registered.",
                transaction=tx,
            )

        status = BookingStepStatus(tx.status)
        if status == BookingStepStatus.CONFIRMED and tx.verified:
            return IdempotencyDecision(
                key=key,
                allowed_to_submit=False,
                existing_status=status,
                reason="Already confirmed and verified; skipping duplicate submission.",
                transaction=tx,
            )
        if status == BookingStepStatus.UNCERTAIN:
            return IdempotencyDecision(
                key=key,
                allowed_to_submit=False,
                existing_status=status,
                reason="Previous submission is UNCERTAIN; reconcile via portal before retrying.",
                transaction=tx,
            )
        if status == BookingStepStatus.SUBMITTED:
            return IdempotencyDecision(
                key=key,
                allowed_to_submit=False,
                existing_status=status,
                reason="Submission already in flight; verify outcome before retrying.",
                transaction=tx,
            )
        if status == BookingStepStatus.FAILED:
            return IdempotencyDecision(
                key=key,
                allowed_to_submit=True,
                existing_status=status,
                reason="Previous attempt cleanly failed; safe to retry.",
                transaction=tx,
            )
        return IdempotencyDecision(
            key=key,
            allowed_to_submit=True,
            existing_status=status,
            reason="Transaction pending; safe to submit once.",
            transaction=tx,
        )

    def mark_submitted(self, key: str, message: str = "Submitted to portal") -> BookingTransactionORM:
        return self.repo.update_transaction(
            key, BookingStepStatus.SUBMITTED, verified=False, message=message
        )

    def mark_confirmed(
        self, key: str, confirmation_number: str, message: str = "Independently verified"
    ) -> BookingTransactionORM:
        return self.repo.update_transaction(
            key,
            BookingStepStatus.CONFIRMED,
            confirmation_number=confirmation_number,
            verified=True,
            message=message,
        )

    def mark_uncertain(self, key: str, message: str) -> BookingTransactionORM:
        return self.repo.update_transaction(
            key, BookingStepStatus.UNCERTAIN, verified=False, message=message
        )

    def mark_failed(self, key: str, message: str) -> BookingTransactionORM:
        return self.repo.update_transaction(
            key, BookingStepStatus.FAILED, verified=False, message=message
        )
