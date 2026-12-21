"""Feature C: Session health monitor (no credentials, OTPs, or raw tokens stored/logged)."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone

from h1b_agent.db import Repository
from h1b_agent.logging_setup import redact_text
from h1b_agent.models import SessionHealthStatus, utc_now


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def hash_session_ref(session_token: str | None) -> str | None:
    """One-way truncated SHA-256 fingerprint so raw tokens never enter DB or logs."""
    if not session_token:
        return None
    return hashlib.sha256(session_token.encode("utf-8")).hexdigest()[:16]


class SessionHealthMonitor:
    """Tracks login health, session expiry, navigation state, and auth failures."""

    def __init__(
        self,
        repo: Repository,
        max_failures_before_human: int = 2,
        max_idle_seconds: int = 900,
    ) -> None:
        self.repo = repo
        self.max_failures_before_human = max_failures_before_human
        self.max_idle_seconds = max_idle_seconds
        self._status = SessionHealthStatus(authenticated=False)

    @property
    def status(self) -> SessionHealthStatus:
        return self._status

    def is_usable(self, now: datetime | None = None) -> bool:
        ref = _to_utc(now or utc_now())
        if not self._status.authenticated:
            return False
        if self._status.requires_human_action:
            return False
        if self._status.last_checked_at is None:
            return False
        idle_seconds = (ref - _to_utc(self._status.last_checked_at)).total_seconds()
        if idle_seconds > self.max_idle_seconds:
            return False
        if self._status.expires_at is not None and ref >= _to_utc(self._status.expires_at):
            return False
        return True

    def update(
        self,
        authenticated: bool,
        navigation_state: str,
        expires_at: datetime | None = None,
        session_token: str | None = None,
        error: str | None = None,
        requires_human_action: bool = False,
    ) -> SessionHealthStatus:
        now = utc_now()
        safe_error = redact_text(error) if error else None
        failures = 0 if authenticated else self._status.failure_count + 1
        needs_human = requires_human_action or (failures >= self.max_failures_before_human)

        self._status = SessionHealthStatus(
            authenticated=authenticated,
            session_id_hash=hash_session_ref(session_token) if authenticated else None,
            expires_at=expires_at if authenticated else None,
            last_checked_at=now,
            navigation_state=navigation_state,
            failure_count=failures,
            last_error=safe_error,
            requires_human_action=needs_human,
        )

        event_type = "SESSION_HEALTHY" if authenticated else "SESSION_INVALID"
        self.repo.record_audit(
            category="session",
            event_type=event_type,
            message=(
                f"nav={navigation_state}, failures={failures}, "
                f"requires_human={needs_human}"
                + (f", error={safe_error}" if safe_error else "")
            ),
            payload={
                "authenticated": authenticated,
                "session_id_hash": self._status.session_id_hash,
                "navigation_state": navigation_state,
                "failure_count": failures,
                "requires_human_action": needs_human,
            },
        )
        return self._status

    def mark_expired(self, reason: str = "Session expired") -> SessionHealthStatus:
        return self.update(
            authenticated=False,
            navigation_state="expired",
            error=reason,
            requires_human_action=False,
        )
