"""Section 4: Compliance-gated monitoring schedule and rate-limit safety circuit breaker."""

from __future__ import annotations

import random
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from h1b_agent.config import Settings
from h1b_agent.db import Repository
from h1b_agent.models import RateLimitEvent, utc_now


def _to_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ScheduledAction:
    kind: str  # "PREP" | "PRIORITY_CHECK" | "RANDOM_CHECK"
    run_at: datetime
    note: str


class MonitoringScheduler:
    """Computes conservative check plans while enforcing strict rate-limit cooldowns.

    The 26th-minute and 56th-minute windows (prep at 23 and 53) are treated strictly as
    community-reported heuristics and only execute when the compliance gate permits polling
    and no rate-limit cooldown or hourly budget cap is active.
    """

    def __init__(
        self,
        settings: Settings,
        repo: Repository,
        rng: random.Random | None = None,
    ) -> None:
        self.settings = settings
        self.repo = repo
        self._rng = rng or random.Random()
        # Durable repository budget is shared across processes and survives restarts.

    def is_in_cooldown(self, now: datetime | None = None) -> tuple[bool, datetime | None]:
        ref = _to_utc(now or utc_now())
        ctrl = self.repo.get_control()
        until = _to_utc(ctrl.cooldown_until) if ctrl.cooldown_until else None
        if until is not None and ref < until:
            return True, until
        return False, None

    def can_issue_request(self, now: datetime | None = None) -> tuple[bool, str]:
        ref = _to_utc(now or utc_now())
        in_cooldown, until = self.is_in_cooldown(now=ref)
        if in_cooldown and until is not None:
            return False, f"Rate-limit cooldown active until {until.isoformat()}"

        # Read-only preflight; the authoritative atomic check happens in
        # consume_request immediately before the outbound call.
        return True, "ok"

    def consume_request(self, at: datetime | None = None) -> tuple[bool, str]:
        ref = _to_utc(at or utc_now())
        allowed, count = self.repo.consume_request_budget(
            self.settings.max_requests_per_hour, now=ref
        )
        if not allowed:
            return False, f"Durable hourly request budget reached ({self.settings.max_requests_per_hour}/hr)"
        return True, f"request {count}/{self.settings.max_requests_per_hour}"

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

    def next_actions(
        self,
        now: datetime | None = None,
        polling_permitted: bool = False,
    ) -> list[ScheduledAction]:
        """Return upcoming actions only when polling is expressly permitted and safe."""
        if not polling_permitted:
            return []
        ref = _to_utc(now or utc_now())
        in_cooldown, _ = self.is_in_cooldown(now=ref)
        if in_cooldown:
            return []

        base_hour = ref.replace(minute=0, second=0, microsecond=0)
        actions: list[ScheduledAction] = []

        for hour_offset in (0, 1):
            anchor = base_hour + timedelta(hours=hour_offset)
            for prep_min in self.settings.priority_window_prep_minutes:
                ts = anchor.replace(minute=prep_min)
                if ts > ref:
                    actions.append(
                        ScheduledAction(
                            kind="PREP",
                            run_at=ts,
                            note="Target authenticated ready session before heuristic window",
                        )
                    )
            for check_min in self.settings.priority_window_check_minutes:
                ts = anchor.replace(minute=check_min)
                if ts > ref:
                    actions.append(
                        ScheduledAction(
                            kind="PRIORITY_CHECK",
                            run_at=ts,
                            note="Community-reported heuristic window (subject to portal rules)",
                        )
                    )

        jitter = self._rng.randint(
            self.settings.random_check_min_interval_seconds,
            self.settings.random_check_max_interval_seconds,
        )
        actions.append(
            ScheduledAction(
                kind="RANDOM_CHECK",
                run_at=ref + timedelta(seconds=jitter),
                note=f"Conservative randomized interval ({jitter}s)",
            )
        )
        actions.sort(key=lambda item: item.run_at)
        return actions
