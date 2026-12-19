"""Feature D: Watchdog monitoring app health, stalls, missed windows, and recovery."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from h1b_agent.db import Repository
from h1b_agent.models import utc_now


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class WatchdogStatus:
    healthy: bool
    stalled_components: list[str] = field(default_factory=list)
    missed_window: bool = False
    restart_attempts: dict[str, int] = field(default_factory=dict)
    escalations: list[str] = field(default_factory=list)
    checked_at: datetime = field(default_factory=utc_now)


class Watchdog:
    """Monitors heartbeats, browser/adapter connectivity, and monitoring window execution."""

    def __init__(
        self,
        repo: Repository,
        stall_threshold_seconds: int = 300,
        missed_window_seconds: int = 600,
        max_restart_attempts: int = 3,
    ) -> None:
        self.repo = repo
        self.stall_threshold_seconds = stall_threshold_seconds
        self.missed_window_seconds = missed_window_seconds
        self.max_restart_attempts = max_restart_attempts
        self._heartbeats: dict[str, datetime] = {}
        self._restart_handlers: dict[str, Callable[[], bool]] = {}
        self._restart_attempts: dict[str, int] = {}
        self._last_window_completed_at: datetime | None = None
        prior_window = next(
            (
                event for event in self.repo.list_audit_events(limit=500, category="watchdog")
                if event.event_type == "WINDOW_COMPLETED"
            ),
            None,
        )
        if prior_window is not None:
            self._last_window_completed_at = _to_utc(prior_window.occurred_at)
        self._alerts: list[str] = []

    def register_component(
        self, name: str, restart_handler: Callable[[], bool] | None = None
    ) -> None:
        # Restore the most recent heartbeat so a process restart does not erase
        # evidence of a stalled component.
        prior = next(
            (
                event for event in self.repo.list_audit_events(limit=500, category="watchdog")
                if event.event_type == "HEARTBEAT" and event.actor == name
            ),
            None,
        )
        self._heartbeats[name] = _to_utc(prior.occurred_at) if prior else utc_now()
        attempts = 0
        if prior is not None:
            for event in self.repo.list_audit_events(limit=500, category="watchdog"):
                if event.actor != name:
                    continue
                if event.event_type == "HEARTBEAT":
                    break
                if event.event_type == "RESTART_ATTEMPT":
                    attempts += 1
        self._restart_attempts[name] = attempts
        if restart_handler is not None:
            self._restart_handlers[name] = restart_handler

    def heartbeat(self, component: str, at: datetime | None = None) -> None:
        beat_at = _to_utc(at or utc_now())
        self._heartbeats[component] = beat_at
        self._restart_attempts[component] = 0
        self.repo.record_audit(
            category="watchdog",
            event_type="HEARTBEAT",
            actor=component,
            message=f"Heartbeat at {beat_at.isoformat()}",
            occurred_at=beat_at,
        )

    def mark_window_completed(self, at: datetime | None = None) -> None:
        completed_at = _to_utc(at or utc_now())
        self._last_window_completed_at = completed_at
        self.repo.record_audit(
            category="watchdog",
            event_type="WINDOW_COMPLETED",
            message=f"Monitoring window completed at {completed_at.isoformat()}",
            occurred_at=completed_at,
        )

    @property
    def alerts(self) -> list[str]:
        return list(self._alerts)

    def evaluate(
        self,
        now: datetime | None = None,
        expect_monitoring_windows: bool = False,
    ) -> WatchdogStatus:
        ref = _to_utc(now or utc_now())
        stalled: list[str] = []
        escalations: list[str] = []

        for name, last_beat in list(self._heartbeats.items()):
            age = (ref - _to_utc(last_beat)).total_seconds()
            if age <= self.stall_threshold_seconds:
                continue
            stalled.append(name)
            attempts = self._restart_attempts.get(name, 0)
            handler = self._restart_handlers.get(name)
            if handler is not None and attempts < self.max_restart_attempts:
                self._restart_attempts[name] = attempts + 1
                self.repo.record_audit(
                    category="watchdog",
                    event_type="RESTART_ATTEMPT",
                    actor=name,
                    message=f"Restart attempt {self._restart_attempts[name]}/{self.max_restart_attempts}",
                )
                recovered = False
                try:
                    recovered = handler()
                except Exception as exc:
                    msg = f"Watchdog restart error for '{name}': {exc}"
                    escalations.append(msg)
                    self._record_alert(msg)
                else:
                    if recovered:
                        self._heartbeats[name] = ref
                        stalled.remove(name)
                        self.repo.record_audit(
                            "watchdog",
                            "COMPONENT_RESTARTED",
                            f"Safely restarted stalled component '{name}'",
                        )
                    else:
                        msg = (
                            f"Watchdog restart attempt {self._restart_attempts[name]}/"
                            f"{self.max_restart_attempts} failed for '{name}'"
                        )
                        escalations.append(msg)
                        self._record_alert(msg)
            else:
                msg = (
                    f"Component '{name}' stalled for {int(age)}s "
                    f"(restarts={attempts}/{self.max_restart_attempts})"
                )
                escalations.append(msg)
                self._record_alert(msg)

        missed_window = False
        if expect_monitoring_windows and self._last_window_completed_at is not None:
            gap = (ref - _to_utc(self._last_window_completed_at)).total_seconds()
            if gap > self.missed_window_seconds:
                missed_window = True
                msg = f"Missed monitoring window: {int(gap)}s since last completed scan."
                escalations.append(msg)
                self._record_alert(msg)

        return WatchdogStatus(
            healthy=(not stalled and not missed_window),
            stalled_components=stalled,
            missed_window=missed_window,
            restart_attempts=dict(self._restart_attempts),
            escalations=escalations,
            checked_at=ref,
        )

    def _record_alert(self, message: str) -> None:
        self._alerts.append(message)
        self._alerts = self._alerts[-100:]
        self.repo.record_audit("watchdog", "WATCHDOG_ALERT", message)
