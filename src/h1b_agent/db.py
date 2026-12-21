"""SQLAlchemy 2.0 durable state schema and repository helpers."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Text,
    create_engine,
    desc,
    select,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from h1b_agent.models import (
    AgentState,
    AppointmentType,
    AvailabilityObservation,
    BookingStepStatus,
    EvidenceReason,
    RateLimitEvent,
    Slot,
    SlotDiff,
    utc_now,
)


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class SystemControlORM(Base):
    __tablename__ = "system_control"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    agent_state: Mapped[str] = mapped_column(String(48), default=AgentState.INITIALIZED.value)
    emergency_stopped: Mapped[bool] = mapped_column(Boolean, default=False)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    stop_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    stopped_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cooldown_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active_lock_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ObservationORM(Base):
    __tablename__ = "observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(String(128), index=True)
    location: Mapped[str] = mapped_column(String(64), index=True)
    appointment_type: Mapped[str] = mapped_column(String(32), index=True)
    source: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    slots_json: Mapped[str] = mapped_column(Text)


class SlotDiffORM(Base):
    __tablename__ = "slot_diffs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scan_id: Mapped[str] = mapped_column(String(128), index=True)
    location: Mapped[str] = mapped_column(String(64), index=True)
    appointment_type: Mapped[str] = mapped_column(String(32), index=True)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    is_meaningful: Mapped[bool] = mapped_column(Boolean, index=True)
    summary: Mapped[str] = mapped_column(Text)
    diff_json: Mapped[str] = mapped_column(Text)


class BookingTransactionORM(Base):
    __tablename__ = "booking_transactions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True, index=True)
    pair_key: Mapped[str] = mapped_column(String(256), index=True)
    step: Mapped[str] = mapped_column(String(32), index=True)  # OFC or CONSULAR
    location: Mapped[str] = mapped_column(String(64))
    slot_time: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), index=True)
    confirmation_number: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    authorization_id: Mapped[str] = mapped_column(String(128))
    message: Mapped[str] = mapped_column(Text, default="")
    attempts: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class BookingLockAuditORM(Base):
    __tablename__ = "booking_lock_audit"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lock_name: Mapped[str] = mapped_column(String(128), index=True)
    owner_id: Mapped[str] = mapped_column(String(128), index=True)
    action: Mapped[str] = mapped_column(String(32))  # ACQUIRE, RELEASE, HOLD_UNCERTAIN, EXPIRE
    idempotency_key: Mapped[str | None] = mapped_column(String(256), nullable=True)
    detail: Mapped[str] = mapped_column(Text, default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class EvidenceRecordORM(Base):
    __tablename__ = "evidence_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sha256: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    scan_id: Mapped[str] = mapped_column(String(128), index=True)
    location: Mapped[str] = mapped_column(String(64), index=True)
    appointment_type: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    reason: Mapped[str] = mapped_column(String(64), index=True)
    file_path: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(String(64), default="image/png")
    original_bytes: Mapped[int] = mapped_column(Integer)
    stored_bytes: Mapped[int] = mapped_column(Integer)
    sent_to_telegram: Mapped[bool] = mapped_column(Boolean, default=False)
    redacted_verified: Mapped[bool] = mapped_column(Boolean, default=True)
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class RequestBudgetORM(Base):
    """Single durable shared hourly budget row; locked during consumption."""
    __tablename__ = "request_budget"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    request_count: Mapped[int] = mapped_column(Integer, default=0)


class RateLimitEventORM(Base):
    __tablename__ = "rate_limit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cooldown_seconds: Mapped[int] = mapped_column(Integer)
    cooldown_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class NotificationDedupORM(Base):
    __tablename__ = "notification_dedup"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dedup_key: Mapped[str] = mapped_column(String(256), index=True)
    channel: Mapped[str] = mapped_column(String(32))
    summary: Mapped[str] = mapped_column(Text)
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class AuditEventORM(Base):
    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    actor: Mapped[str] = mapped_column(String(128), default="system")
    message: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Database:
    """Thin SQLAlchemy 2.0 wrapper supporting PostgreSQL and SQLite."""

    def __init__(self, database_url: str) -> None:
        if database_url.startswith("sqlite:///") and not database_url.endswith(":memory:"):
            raw_path = database_url.removeprefix("sqlite:///")
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
        connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
        self.engine: Engine = create_engine(database_url, future=True, connect_args=connect_args)
        self.session_factory = sessionmaker(bind=self.engine, expire_on_commit=False)

    def create_schema(self) -> None:
        Base.metadata.create_all(self.engine)
        with self.session() as session:
            row = session.get(SystemControlORM, 1)
            if row is None:
                session.add(SystemControlORM(id=1, updated_at=utc_now()))
            budget = session.get(RequestBudgetORM, 1)
            if budget is None:
                session.add(RequestBudgetORM(id=1, window_started_at=utc_now(), request_count=0))
            session.commit()

    def session(self) -> Session:
        return self.session_factory()


class Repository:
    """Durable data access layer for monitoring, transactions, and control state."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def get_control(self) -> SystemControlORM:
        with self.db.session() as session:
            row = session.get(SystemControlORM, 1)
            if row is None:
                row = SystemControlORM(id=1, updated_at=utc_now())
                session.add(row)
                session.commit()
                session.refresh(row)
            return row

    def update_control(self, **kwargs: Any) -> SystemControlORM:
        with self.db.session() as session:
            row = session.get(SystemControlORM, 1)
            if row is None:
                row = SystemControlORM(id=1)
                session.add(row)
            for key, value in kwargs.items():
                setattr(row, key, value)
            row.updated_at = utc_now()
            session.commit()
            session.refresh(row)
            return row

    def record_audit(
        self,
        category: str,
        event_type: str,
        message: str,
        actor: str = "system",
        payload: dict[str, Any] | None = None,
        occurred_at: datetime | None = None,
    ) -> None:
        with self.db.session() as session:
            session.add(
                AuditEventORM(
                    category=category,
                    event_type=event_type,
                    actor=actor,
                    message=message,
                    payload_json=json.dumps(payload or {}, default=str),
                    occurred_at=occurred_at or utc_now(),
                )
            )
            session.commit()

    def list_audit_events(self, limit: int = 50, category: str | None = None) -> list[AuditEventORM]:
        with self.db.session() as session:
            stmt = select(AuditEventORM)
            if category:
                stmt = stmt.where(AuditEventORM.category == category)
            stmt = stmt.order_by(desc(AuditEventORM.occurred_at)).limit(limit)
            return list(session.scalars(stmt))

    def list_observations_since(self, since: datetime, limit: int = 10000) -> list[ObservationORM]:
        with self.db.session() as session:
            stmt = (
                select(ObservationORM)
                .where(ObservationORM.observed_at >= since)
                .order_by(ObservationORM.observed_at, ObservationORM.id)
                .limit(limit)
            )
            return list(session.scalars(stmt))

    def list_slot_diffs_since(self, since: datetime, limit: int = 10000) -> list[SlotDiffORM]:
        with self.db.session() as session:
            stmt = (
                select(SlotDiffORM)
                .where(
                    SlotDiffORM.detected_at >= since,
                    SlotDiffORM.is_meaningful.is_(True),
                )
                .order_by(SlotDiffORM.detected_at, SlotDiffORM.id)
                .limit(limit)
            )
            return list(session.scalars(stmt))

    def get_latest_observation(
        self, location: str, appointment_type: AppointmentType
    ) -> AvailabilityObservation | None:
        with self.db.session() as session:
            stmt = (
                select(ObservationORM)
                .where(
                    ObservationORM.location == location,
                    ObservationORM.appointment_type == appointment_type.value,
                )
                .order_by(desc(ObservationORM.observed_at), desc(ObservationORM.id))
                .limit(1)
            )
            row = session.scalar(stmt)
            if row is None:
                return None
            slots = [Slot.model_validate(item) for item in json.loads(row.slots_json)]
            return AvailabilityObservation(
                scan_id=row.scan_id,
                location=row.location,
                appointment_type=AppointmentType(row.appointment_type),
                observed_at=_as_utc(row.observed_at) or utc_now(),
                slots=slots,
                source=row.source,
            )

    def save_observation(self, observation: AvailabilityObservation) -> None:
        payload = [slot.model_dump(mode="json") for slot in observation.slots]
        with self.db.session() as session:
            session.add(
                ObservationORM(
                    scan_id=observation.scan_id,
                    location=observation.location,
                    appointment_type=observation.appointment_type.value,
                    source=observation.source,
                    observed_at=observation.observed_at,
                    slots_json=json.dumps(payload),
                )
            )
            session.commit()

    def list_all_latest_slots(self, locations: list[str]) -> list[Slot]:
        collected: list[Slot] = []
        for location in locations:
            for appt_type in (AppointmentType.OFC, AppointmentType.CONSULAR):
                obs = self.get_latest_observation(location, appt_type)
                if obs:
                    collected.extend(obs.slots)
        return collected

    def save_slot_diff(self, diff: SlotDiff) -> None:
        with self.db.session() as session:
            session.add(
                SlotDiffORM(
                    scan_id=diff.scan_id,
                    location=diff.location,
                    appointment_type=diff.appointment_type.value,
                    detected_at=diff.detected_at,
                    is_meaningful=diff.is_meaningful,
                    summary=diff.summary(),
                    diff_json=diff.model_dump_json(),
                )
            )
            session.commit()

    def list_slot_diffs(self, limit: int = 50, meaningful_only: bool = True) -> list[SlotDiffORM]:
        with self.db.session() as session:
            stmt = select(SlotDiffORM)
            if meaningful_only:
                stmt = stmt.where(SlotDiffORM.is_meaningful.is_(True))
            stmt = stmt.order_by(desc(SlotDiffORM.detected_at), desc(SlotDiffORM.id)).limit(limit)
            return list(session.scalars(stmt))

    def get_checks_by_location_since(self, since: datetime) -> dict[str, int]:
        with self.db.session() as session:
            stmt = select(ObservationORM).where(ObservationORM.observed_at >= since)
            counts: dict[str, int] = {}
            for row in session.scalars(stmt):
                counts[row.location] = counts.get(row.location, 0) + 1
            return counts

    def count_meaningful_changes_since(self, since: datetime) -> int:
        with self.db.session() as session:
            stmt = select(SlotDiffORM).where(
                SlotDiffORM.detected_at >= since,
                SlotDiffORM.is_meaningful.is_(True),
            )
            return len(list(session.scalars(stmt)))

    def get_transaction(self, idempotency_key: str) -> BookingTransactionORM | None:
        with self.db.session() as session:
            stmt = select(BookingTransactionORM).where(
                BookingTransactionORM.idempotency_key == idempotency_key
            )
            return session.scalar(stmt)

    def create_or_get_transaction(
        self,
        idempotency_key: str,
        pair_key: str,
        step: AppointmentType,
        location: str,
        slot_time: datetime,
        authorization_id: str,
    ) -> tuple[BookingTransactionORM, bool]:
        """Returns (transaction, created_new)."""
        with self.db.session() as session:
            stmt = select(BookingTransactionORM).where(
                BookingTransactionORM.idempotency_key == idempotency_key
            )
            existing = session.scalar(stmt)
            if existing is not None:
                return existing, False
            tx = BookingTransactionORM(
                idempotency_key=idempotency_key,
                pair_key=pair_key,
                step=step.value,
                location=location,
                slot_time=slot_time,
                status=BookingStepStatus.PENDING.value,
                authorization_id=authorization_id,
                created_at=utc_now(),
                updated_at=utc_now(),
            )
            session.add(tx)
            session.commit()
            session.refresh(tx)
            return tx, True

    def update_transaction(
        self,
        idempotency_key: str,
        status: BookingStepStatus,
        confirmation_number: str | None = None,
        verified: bool = False,
        message: str = "",
        increment_attempts: bool = False,
    ) -> BookingTransactionORM:
        with self.db.session() as session:
            stmt = select(BookingTransactionORM).where(
                BookingTransactionORM.idempotency_key == idempotency_key
            )
            tx = session.scalar(stmt)
            if tx is None:
                raise KeyError(f"Unknown transaction idempotency_key={idempotency_key}")
            tx.status = status.value
            if confirmation_number is not None:
                tx.confirmation_number = confirmation_number
            tx.verified = verified
            tx.message = message
            if increment_attempts:
                tx.attempts += 1
            tx.updated_at = utc_now()
            session.commit()
            session.refresh(tx)
            return tx

    def list_transactions(
        self, status: BookingStepStatus | None = None, limit: int = 50
    ) -> list[BookingTransactionORM]:
        with self.db.session() as session:
            stmt = select(BookingTransactionORM)
            if status is not None:
                stmt = stmt.where(BookingTransactionORM.status == status.value)
            stmt = stmt.order_by(desc(BookingTransactionORM.updated_at)).limit(limit)
            return list(session.scalars(stmt))

    def has_uncertain_transactions(self) -> bool:
        with self.db.session() as session:
            stmt = select(BookingTransactionORM).where(
                BookingTransactionORM.status == BookingStepStatus.UNCERTAIN.value
            )
            return session.scalar(stmt) is not None

    def record_lock_audit(
        self,
        lock_name: str,
        owner_id: str,
        action: str,
        idempotency_key: str | None = None,
        detail: str = "",
    ) -> None:
        with self.db.session() as session:
            session.add(
                BookingLockAuditORM(
                    lock_name=lock_name,
                    owner_id=owner_id,
                    action=action,
                    idempotency_key=idempotency_key,
                    detail=detail,
                    occurred_at=utc_now(),
                )
            )
            session.commit()

    def consume_request_budget(self, limit: int, now: datetime | None = None) -> tuple[bool, int]:
        """Atomically consume one durable shared request token.

        PostgreSQL row locking serializes workers; SQLite serializes the write
        transaction. A rolling one-hour window starts with the first request.
        """
        ref = _as_utc(now or utc_now()) or utc_now()
        with self.db.session() as session:
            row = session.scalar(
                select(RequestBudgetORM).where(RequestBudgetORM.id == 1).with_for_update()
            )
            if row is None:
                row = RequestBudgetORM(id=1, window_started_at=ref, request_count=0)
                session.add(row)
                session.flush()
            started = _as_utc(row.window_started_at) or ref
            if ref - started >= timedelta(hours=1) or ref < started:
                row.window_started_at = ref
                row.request_count = 0
            if row.request_count >= limit:
                count = row.request_count
                session.commit()
                return False, count
            row.request_count += 1
            count = row.request_count
            session.commit()
            return True, count

    def record_rate_limit_event(self, event: RateLimitEvent) -> None:
        with self.db.session() as session:
            session.add(
                RateLimitEventORM(
                    source=event.source,
                    reason=event.reason,
                    http_status=event.http_status,
                    cooldown_seconds=event.cooldown_seconds,
                    cooldown_until=event.cooldown_until,
                    occurred_at=event.occurred_at,
                )
            )
            session.commit()

    def list_rate_limit_events(
        self, since: datetime | None = None, limit: int = 50
    ) -> list[RateLimitEventORM]:
        with self.db.session() as session:
            stmt = select(RateLimitEventORM)
            if since is not None:
                stmt = stmt.where(RateLimitEventORM.occurred_at >= since)
            stmt = stmt.order_by(desc(RateLimitEventORM.occurred_at)).limit(limit)
            return list(session.scalars(stmt))

    def was_notification_sent_recently(
        self, dedup_key: str, channel: str, window_seconds: int
    ) -> bool:
        if window_seconds <= 0:
            return False
        cutoff = utc_now() - timedelta(seconds=window_seconds)
        with self.db.session() as session:
            stmt = select(NotificationDedupORM).where(
                NotificationDedupORM.dedup_key == dedup_key,
                NotificationDedupORM.channel == channel,
                NotificationDedupORM.sent_at >= cutoff,
            )
            return session.scalar(stmt) is not None

    def mark_notification_sent(self, dedup_key: str, channel: str, summary: str) -> None:
        with self.db.session() as session:
            session.add(
                NotificationDedupORM(
                    dedup_key=dedup_key,
                    channel=channel,
                    summary=summary,
                    sent_at=utc_now(),
                )
            )
            session.commit()

    def get_evidence_by_sha(self, sha256: str) -> EvidenceRecordORM | None:
        with self.db.session() as session:
            stmt = select(EvidenceRecordORM).where(EvidenceRecordORM.sha256 == sha256)
            return session.scalar(stmt)

    def save_evidence_record(
        self,
        sha256: str,
        scan_id: str,
        location: str,
        appointment_type: AppointmentType | None,
        reason: EvidenceReason,
        file_path: str,
        content_type: str,
        original_bytes: int,
        stored_bytes: int,
        sent_to_telegram: bool,
        captured_at: datetime,
        redacted_verified: bool = False,
    ) -> EvidenceRecordORM:
        with self.db.session() as session:
            record = EvidenceRecordORM(
                sha256=sha256,
                scan_id=scan_id,
                location=location,
                appointment_type=appointment_type.value if appointment_type else None,
                reason=reason.value,
                file_path=file_path,
                content_type=content_type,
                original_bytes=original_bytes,
                stored_bytes=stored_bytes,
                sent_to_telegram=sent_to_telegram,
                redacted_verified=redacted_verified,
                captured_at=captured_at,
            )
            session.add(record)
            session.commit()
            session.refresh(record)
            return record

    def list_evidence(
        self,
        location: str | None = None,
        reason: EvidenceReason | None = None,
        limit: int = 50,
    ) -> list[EvidenceRecordORM]:
        with self.db.session() as session:
            stmt = select(EvidenceRecordORM)
            if location:
                stmt = stmt.where(EvidenceRecordORM.location == location)
            if reason:
                stmt = stmt.where(EvidenceRecordORM.reason == reason.value)
            stmt = stmt.order_by(desc(EvidenceRecordORM.captured_at)).limit(limit)
            return list(session.scalars(stmt))

    def delete_evidence_older_than(self, cutoff: datetime) -> list[str]:
        removed_paths: list[str] = []
        with self.db.session() as session:
            stmt = select(EvidenceRecordORM).where(EvidenceRecordORM.captured_at < cutoff)
            rows = list(session.scalars(stmt))
            for row in rows:
                removed_paths.append(row.file_path)
                session.delete(row)
            session.commit()
        return removed_paths
