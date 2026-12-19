"""Section 8: Event-driven Telegram/Email notifications, daily IST report, and bot commands."""

from __future__ import annotations

import smtplib
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from email.message import EmailMessage
from typing import TYPE_CHECKING, Any

import httpx

from h1b_agent.config import IST, Settings
from h1b_agent.db import Repository
from h1b_agent.emergency_stop import UnauthorizedControlError
from h1b_agent.logging_setup import redact_text
from h1b_agent.models import DailyReport, utc_now

if TYPE_CHECKING:
    from h1b_agent.orchestrator import AppointmentOrchestrator

SUPPORTED_COMMANDS: tuple[str, ...] = (
    "/status",
    "/slots",
    "/best",
    "/screenshots",
    "/rate",
    "/history",
    "/report",
    "/health",
    "/pause",
    "/resume",
    "/stop",
)


class NotificationTransport(ABC):
    @property
    @abstractmethod
    def channel(self) -> str: ...

    @abstractmethod
    def send_text(self, title: str, body: str) -> bool: ...

    def send_photo(self, caption: str, image_bytes: bytes, filename: str = "evidence.png") -> bool:
        return self.send_text("Evidence", caption)


class InMemoryTransport(NotificationTransport):
    """Captures outgoing alerts for testing and local inspection."""

    def __init__(self, channel_name: str = "telegram") -> None:
        self._channel = channel_name
        self.messages: list[tuple[str, str]] = []
        self.photos: list[tuple[str, bytes, str]] = []

    @property
    def channel(self) -> str:
        return self._channel

    def send_text(self, title: str, body: str) -> bool:
        self.messages.append((redact_text(title), redact_text(body)))
        return True

    def send_photo(self, caption: str, image_bytes: bytes, filename: str = "evidence.png") -> bool:
        self.photos.append((redact_text(caption), image_bytes, filename))
        return True


class TelegramTransport(NotificationTransport):
    """Sends messages and screenshots via the official Telegram Bot API."""

    def __init__(self, bot_token: str, chat_id: str, timeout: float = 10.0) -> None:
        self._bot_token = bot_token
        self._chat_id = chat_id
        self._timeout = timeout

    @property
    def channel(self) -> str:
        return "telegram"

    def send_text(self, title: str, body: str) -> bool:
        text = redact_text(f"*{title}*\n{body}")
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        resp = httpx.post(
            url,
            json={"chat_id": self._chat_id, "text": text, "parse_mode": "Markdown"},
            timeout=self._timeout,
        )
        return resp.status_code == 200

    def send_photo(self, caption: str, image_bytes: bytes, filename: str = "evidence.png") -> bool:
        safe_caption = redact_text(caption)[:1024]
        url = f"https://api.telegram.org/bot{self._bot_token}/sendPhoto"
        resp = httpx.post(
            url,
            data={"chat_id": self._chat_id, "caption": safe_caption},
            files={"photo": (filename, image_bytes, "image/png")},
            timeout=self._timeout,
        )
        return resp.status_code == 200


class EmailTransport(NotificationTransport):
    """Sends alert emails via standard SMTP with STARTTLS."""

    def __init__(
        self,
        host: str,
        port: int,
        sender: str,
        recipients: list[str],
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._sender = sender
        self._recipients = recipients
        self._username = username
        self._password = password

    @property
    def channel(self) -> str:
        return "email"

    def send_text(self, title: str, body: str) -> bool:
        if not self._recipients:
            return False
        msg = EmailMessage()
        msg["Subject"] = redact_text(f"[H1B Agent] {title}")
        msg["From"] = self._sender
        msg["To"] = ", ".join(self._recipients)
        msg.set_content(redact_text(body))
        with smtplib.SMTP(self._host, self._port, timeout=10) as client:
            client.starttls()
            if self._username and self._password:
                client.login(self._username, self._password)
            client.send_message(msg)
        return True


class NotificationService:
    """Deduplicated, redacted multi-channel dispatcher."""

    def __init__(
        self,
        repo: Repository,
        transports: list[NotificationTransport],
        dedup_window_seconds: int = 1800,
    ) -> None:
        self.repo = repo
        self.transports = transports
        self.dedup_window_seconds = dedup_window_seconds

    def notify(
        self,
        dedup_key: str,
        title: str,
        body: str,
        force: bool = False,
    ) -> int:
        safe_title = redact_text(title)
        safe_body = redact_text(body)
        delivered = 0
        for transport in self.transports:
            if not force and self.repo.was_notification_sent_recently(
                dedup_key, transport.channel, self.dedup_window_seconds
            ):
                continue
            if transport.send_text(safe_title, safe_body):
                self.repo.mark_notification_sent(dedup_key, transport.channel, safe_title)
                delivered += 1
        return delivered

    def notify_screenshot(
        self,
        dedup_key: str,
        caption: str,
        image_bytes: bytes,
        filename: str = "evidence.png",
    ) -> int:
        safe_caption = redact_text(caption)
        delivered = 0
        for transport in self.transports:
            if transport.channel != "telegram":
                continue
            if self.repo.was_notification_sent_recently(
                dedup_key, transport.channel, self.dedup_window_seconds
            ):
                continue
            if transport.send_photo(safe_caption, image_bytes, filename=filename):
                self.repo.mark_notification_sent(dedup_key, transport.channel, safe_caption)
                delivered += 1
        return delivered


def build_transports(settings: Settings) -> list[NotificationTransport]:
    transports: list[NotificationTransport] = []
    if settings.telegram_bot_token and settings.telegram_chat_id:
        transports.append(
            TelegramTransport(settings.telegram_bot_token, settings.telegram_chat_id)
        )
    if settings.smtp_host and settings.smtp_sender and settings.email_recipients:
        transports.append(
            EmailTransport(
                host=settings.smtp_host,
                port=settings.smtp_port,
                sender=settings.smtp_sender,
                recipients=settings.email_recipients,
                username=settings.smtp_username,
                password=settings.smtp_password,
            )
        )
    return transports


def format_daily_report(report: DailyReport) -> str:
    lines = [
        f"Daily Report ({report.report_date_ist} Asia/Kolkata)",
        f"State: {report.current_state.value}",
        f"Uptime: {int(report.uptime_seconds)}s",
        f"Checks by location: {report.checks_by_location or 'none'}",
        f"Meaningful changes: {report.meaningful_changes}",
        f"Booking status: {report.booking_status}",
    ]
    if report.confirmation_numbers:
        lines.append(f"Confirmations: {report.confirmation_numbers}")
    if report.best_pair:
        lines.append(
            "Best pair: "
            f"OFC {report.best_pair.ofc_slot.location} {report.best_pair.ofc_slot.start_time.isoformat()} -> "
            f"Consular {report.best_pair.consular_slot.location} {report.best_pair.consular_slot.start_time.isoformat()}"
        )
    else:
        lines.append("Best pair: none")
    lines.append(f"Rate-limit events: {report.rate_limit_events}")
    if report.failures_and_recoveries:
        lines.append("Failures/recoveries: " + "; ".join(report.failures_and_recoveries[-5:]))
    if report.watchdog_alerts:
        lines.append("Watchdog alerts: " + "; ".join(report.watchdog_alerts[-5:]))
    return "\n".join(lines)


def build_daily_report(
    orchestrator: AppointmentOrchestrator,
    now: datetime | None = None,
) -> DailyReport:
    ref = now or utc_now()
    ist_now = ref.astimezone(IST)
    since = ref - timedelta(hours=24)

    checks = orchestrator.repo.get_checks_by_location_since(since)
    changes = orchestrator.repo.count_meaningful_changes_since(since)
    best = orchestrator.get_best_pair(now=ref)
    rate_events = orchestrator.repo.list_rate_limit_events(since=since)
    txs = orchestrator.repo.list_transactions(limit=20)
    confirmations = {
        tx.step: tx.confirmation_number
        for tx in txs
        if tx.confirmation_number and tx.verified
    }
    if {"OFC", "CONSULAR"} <= set(confirmations):
        booking_status = "BOTH_CONFIRMED"
    elif "OFC" in confirmations:
        booking_status = "OFC_CONFIRMED"
    elif any(tx.status == "UNCERTAIN" for tx in txs):
        booking_status = "BOOKING_UNCERTAIN"
    else:
        booking_status = "NO_BOOKING"

    audit_events = orchestrator.repo.list_audit_events(limit=50)
    failures = [
        f"{ev.event_type}: {ev.message}"
        for ev in audit_events
        if ev.category in ("session", "recovery", "rate_limit", "booking")
        and any(word in ev.event_type for word in ("FAIL", "INVALID", "UNCERTAIN", "RATE", "RECOVERY"))
    ]

    return DailyReport(
        report_date_ist=ist_now.date().isoformat(),
        generated_at=ref,
        uptime_seconds=orchestrator.uptime_seconds(),
        current_state=orchestrator.state_machine.current_state,
        checks_by_location=checks,
        meaningful_changes=changes,
        best_pair=best,
        booking_status=booking_status,
        confirmation_numbers=confirmations,
        rate_limit_events=len(rate_events),
        failures_and_recoveries=failures[:10],
        watchdog_alerts=orchestrator.watchdog.alerts[-10:],
        metadata={"adapter": orchestrator.adapter.capabilities.source_name},
    )


class TelegramCommandHandler:
    """Implements all 11 operator commands with authorization and secret redaction."""

    def __init__(self, orchestrator: AppointmentOrchestrator) -> None:
        self.orchestrator = orchestrator

    def handle(self, command_text: str, actor: str = "operator") -> str:
        parts = command_text.strip().split()
        if not parts:
            return f"Supported commands: {', '.join(SUPPORTED_COMMANDS)}"
        cmd = parts[0].lower().split("@")[0]
        args = parts[1:]

        if cmd == "/status":
            status = self.orchestrator.get_status()
            return redact_text(
                f"State: {status['state']}\n"
                f"Adapter: {status['adapter']}\n"
                f"Emergency stop: {status['emergency_stopped']} | Paused: {status['paused']}\n"
                f"Polling permitted: {status['compliance']['polling_permitted']} | "
                f"Booking permitted: {status['compliance']['booking_permitted']}\n"
                f"Session usable: {status['session_usable']}\n"
                f"Lock owner: {status['lock_owner'] or 'none'}"
            )

        if cmd == "/slots":
            slots = self.orchestrator.get_latest_slots()
            if not slots:
                return "No slot observations recorded yet."
            lines = [
                f"- {s.location} | {s.appointment_type.value} | {s.start_time.isoformat()}"
                for s in sorted(slots, key=lambda item: (item.appointment_type.value, item.start_time))[:20]
            ]
            return "Latest observed slots:\n" + "\n".join(lines)

        if cmd == "/best":
            best = self.orchestrator.get_best_pair()
            if best is None:
                return "No valid OFC + Consular pair found within configured rules."
            return (
                f"Best valid pair (same_centre={best.same_centre}, gap={best.gap_hours}h):\n"
                f"OFC: {best.ofc_slot.location} @ {best.ofc_slot.start_time.isoformat()}\n"
                f"Consular: {best.consular_slot.location} @ {best.consular_slot.start_time.isoformat()}"
            )

        if cmd == "/screenshots":
            records = self.orchestrator.repo.list_evidence(limit=10)
            if not records:
                return "No evidence screenshots stored."
            lines = [
                f"- {r.captured_at.isoformat()} | {r.location} | {r.reason} | "
                f"{r.stored_bytes}B encrypted"
                for r in records
            ]
            return "Recent evidence timeline:\n" + "\n".join(lines)

        if cmd == "/rate":
            in_cd, until = self.orchestrator.scheduler.is_in_cooldown()
            events = self.orchestrator.repo.list_rate_limit_events(limit=5)
            lines = [
                f"Cooldown active: {in_cd}" + (f" (until {until.isoformat()})" if until else ""),
                f"Recent rate-limit events: {len(events)}",
            ]
            for ev in events:
                lines.append(f"- {ev.occurred_at.isoformat()} | {ev.source} | {ev.http_status} | {ev.reason}")
            return "\n".join(lines)

        if cmd == "/history":
            diffs = self.orchestrator.repo.list_slot_diffs(limit=10, meaningful_only=True)
            if not diffs:
                return "No meaningful slot changes recorded."
            lines = [
                f"- {d.detected_at.isoformat()} | {d.location} | {d.appointment_type} | {d.summary}"
                for d in diffs
            ]
            return "Recent meaningful changes:\n" + "\n".join(lines)

        if cmd == "/report":
            report = build_daily_report(self.orchestrator)
            return format_daily_report(report)

        if cmd == "/health":
            wd = self.orchestrator.watchdog.evaluate()
            return (
                f"Healthy: {wd.healthy}\n"
                f"Stalled: {wd.stalled_components or 'none'}\n"
                f"Missed window: {wd.missed_window}\n"
                f"Uptime: {int(self.orchestrator.uptime_seconds())}s"
            )

        if cmd == "/pause":
            self.orchestrator.pause(actor=actor, reason="Telegram /pause")
            return "Automation paused."

        if cmd == "/stop":
            self.orchestrator.emergency_stop(actor=actor, reason="Telegram /stop")
            return "EMERGENCY_STOP engaged and persisted. Explicit authorized /resume CONFIRM_RESUME required."

        if cmd == "/resume":
            token = args[0] if args else None
            try:
                self.orchestrator.resume(actor=actor, confirm_token=token)
            except UnauthorizedControlError as exc:
                return f"Resume denied: {exc}"
            return "Automation resumed by authorized operator."

        return f"Unknown command '{cmd}'. Supported: {', '.join(SUPPORTED_COMMANDS)}"
