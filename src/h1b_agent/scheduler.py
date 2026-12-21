"""Continuous all-day monitoring cadence with extra 26/56-minute attention.

The target minutes are community-reported heuristics, not verified release times.
All scheduled work remains behind the compliance gate and durable request budget.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from h1b_agent.config import Settings
from h1b_agent.db import Repository
from h1b_agent.models import RateLimitEvent, utc_now


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ScheduledAction:
    kind: str
    run_at: datetime
    note: str
    window_key: str | None = None


class MonitoringScheduler:
    """Schedules background checks throughout the day and prioritizes :26/:56."""

    def __init__(
        self,
        settings: Settings,
        repo: Repository,
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self._rng = rng or random.Random()

    def is_in_cooldown(self, now: datetime | None = None) -> tuple[bool, datetime | None]:
        ref = _to_utc(now or utc_now())
        ctrl = self.repo.get_control()
        until = _to_utc(ctrl.cooldown_until) if ctrl.cooldown_until else None
        if until is not None and ref < until:
            return True, until
        return False, None

    def can_issue_request(self, now: datetime | None = None) -> tuple[bool, str]:
        in_cooldown, until = self.is_in_cooldown(now=now)
        if in_cooldown and until is not None:
            return False, f"Rate-limit cooldown active until {until.isoformat()}"
        return True, "ok"

    def consume_request(self, at: datetime | None = None) -> tuple[bool, str]:
        ref = _to_utc(at or utc_now())
        allowed, count = self.repo.consume_request_budget(
            self.settings.max_requests_per_hour, now=ref
        )
        if not allowed:
            return False, (
                "Durable hourly request budget reached "
                f"({self.settings.max_requests_per_hour}/hr)"
            )
        return True, f"request {count}/{self.settings.max_requests_per_hour}"

    def _recent_schedule_events(self) -> list:
        return self.repo.list_audit_events(limit=1000, category="monitoring_schedule")

    def due_action(
        self,
        now: datetime | None = None,
        polling_permitted: bool = False,
    ) -> ScheduledAction | None:
        """Return one due check; priority windows override the random background cadence."""
        if not polling_permitted:
            return None
        ref = _to_utc(now or utc_now())
        in_cooldown, _ = self.is_in_cooldown(ref)
        if in_cooldown:
            return None

        local = ref.astimezone(self.settings.tz)
        minute = local.minute
        if minute in self.settings.priority_window_check_minutes:
            window_key = local.strftime("%Y-%m-%dT%H:%M")
            for event in self._recent_schedule_events():
                try:
                    payload = json.loads(event.payload_json or "{}")
                except (TypeError, ValueError):
                    continue
                if payload.get("window_key") == window_key:
                    break
            else:
                return ScheduledAction(
                    kind="PRIORITY_CHECK",
                    run_at=ref,
                    note="High-priority community heuristic window; not a guaranteed release time.",
                    window_key=window_key,
                )

        events = self._recent_schedule_events()
        latest = next((e for e in events if e.event_type == "CHECK_EXECUTED"), None)
        if latest is None:
            return ScheduledAction(
                kind="BACKGROUND_CHECK",
                run_at=ref,
                note="Initial all-day background check.",
            )
        try:
            payload = json.loads(latest.payload_json or "{}")
            next_at = datetime.fromisoformat(payload["next_background_at"])
            next_at = _to_utc(next_at)
        except (KeyError, TypeError, ValueError):
            next_at = _to_utc(latest.occurred_at) + timedelta(
                seconds=self.settings.random_check_min_interval_seconds
            )
        if ref >= next_at:
            return ScheduledAction(
                kind="BACKGROUND_CHECK",
                run_at=ref,
                note="Randomized all-day background check.",
            )
        return None

    def mark_check_executed(
        self, action: ScheduledAction, now: datetime | None = None
    ) -> None:
        ref = _to_utc(now or utc_now())
        jitter = self._rng.randint(
            self.settings.random_check_min_interval_seconds,
            self.settings.random_check_max_interval_seconds,
        )
        next_background_at = ref + timedelta(seconds=jitter)
        self.repo.record_audit(
            category="monitoring_schedule",
            event_type="CHECK_EXECUTED",
            actor="scheduler",
            message=f"{action.kind}: {action.note}",
            payload={
                "kind": action.kind,
                "window_key": action.window_key,
                "next_background_at": next_background_at.isoformat(),
                "background_interval_seconds": jitter,
            },
            occurred_at=ref,
        )

    def next_actions(
        self,
        now: datetime | None = None,
        polling_permitted: bool = False,
    ) -> list[ScheduledAction]:
        """Compatibility helper returning the next priority and background actions."""
        if not polling_permitted:
            return []
        ref = _to_utc(now or utc_now())
        in_cooldown, _ = self.is_in_cooldown(ref)
        if in_cooldown:
            return []
        local = ref.astimezone(self.settings.tz)
        actions: list[ScheduledAction] = []
        for offset in range(0, 25 * 60, 60):
            candidate = local + timedelta(minutes=offset)
            if candidate.minute in self.settings.priority_window_check_minutes:
                actions.append(ScheduledAction(
                    "PRIORITY_CHECK",
                    candidate.astimezone(timezone.utc),
                    "Community heuristic window; not a guaranteed release time.",
                    candidate.strftime("%Y-%m-%dT%H:%M"),
                ))
        jitter = self._rng.randint(
            self.settings.random_check_min_interval_seconds,
            self.settings.random_check_max_interval_seconds,
        )
        actions.append(ScheduledAction(
            "BACKGROUND_CHECK",
            ref + timedelta(seconds=jitter),
            f"Randomized all-day interval ({jitter}s).",
        ))
        return sorted(
            [a for a in actions if a.run_at > ref],
            key=lambda action: action.run_at,
        )

    def record_rate_limit(
        self,
        source: str,
        reason: str,
        http_status: int | None = None,
        retry_after_seconds: int | None = None,
        now: datetime | None = None,
    ) -> RateLimitEvent:
        ref = _to_utc(now or utc_now())
        cooldown = max(
            retry_after_seconds or self.settings.rate_limit_default_cooldown_seconds,
            self.settings.rate_limit_default_cooldown_seconds,
        )
        until = ref + timedelta(seconds=cooldown)
        event = RateLimitEvent(
            occurred_at=ref,
            source=source,
            reason=reason,
            http_status=http_status,
            cooldown_seconds=cooldown,
            cooldown_until=until,
        )
        self.repo.record_rate_limit_event(event)
        self.repo.update_control(cooldown_until=until)
        self.repo.record_audit(
            category="rate_limit",
            event_type="RATE_LIMITED",
            message=f"{source} rate-limited ({http_status}): {reason}; cooldown {cooldown}s",
            payload=event.model_dump(mode="json"),
        )
        return event
