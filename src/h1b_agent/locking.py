"""Feature F: Distributed booking lock with lease expiry, audit history, and uncertain hold."""

from __future__ import annotations

import threading
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta

from h1b_agent.db import Repository
from h1b_agent.models import utc_now

_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
else
    return 0
end
"""

_RENEW_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], ARGV[2])
else
    return 0
end
"""


class BookingLockHeldError(RuntimeError):
    """Raised when another worker holds the booking lock or an uncertain hold blocks release."""


class BookingLock(ABC):
    """Abstract distributed lock guarding booking execution."""

    def __init__(self, repo: Repository, lock_name: str, ttl_seconds: int) -> None:
        self.repo = repo
        self.lock_name = lock_name
        self.ttl_seconds = ttl_seconds

    @abstractmethod
    def acquire(self, owner_id: str, idempotency_key: str | None = None) -> bool:
        """Attempt to acquire the booking lock atomically."""

    @abstractmethod
    def release(
        self, owner_id: str, force: bool = False, idempotency_key: str | None = None
    ) -> bool:
        """Release the lock only if owned and no uncertain booking holds it."""

    @abstractmethod
    def current_owner(self) -> str | None:
        """Return active lock owner ID, or None if unlocked/expired."""

    def _has_uncertain_hold(self) -> bool:
        return self.repo.has_uncertain_transactions()


class InMemoryBookingLock(BookingLock):
    """Thread-safe local booking lock (for single-node dev and automated testing)."""

    def __init__(self, repo: Repository, lock_name: str = "booking:global", ttl_seconds: int = 300) -> None:
        super().__init__(repo, lock_name, ttl_seconds)
        self._guard = threading.Lock()
        self._owner: str | None = None
        self._expires_at: datetime | None = None
        self._held_for_uncertain: bool = False

    def _clear_if_expired(self) -> None:
        if self._held_for_uncertain and not self._has_uncertain_hold():
            self._held_for_uncertain = False
        if self._owner is not None and self._expires_at is not None:
            if utc_now() >= self._expires_at and not self._held_for_uncertain and not self._has_uncertain_hold():
                expired_owner = self._owner
                self._owner = None
                self._expires_at = None
                self.repo.record_lock_audit(
                    self.lock_name, expired_owner, "EXPIRE", detail="Lease TTL elapsed"
                )

    def acquire(self, owner_id: str, idempotency_key: str | None = None) -> bool:
        with self._guard:
            self._clear_if_expired()
            if self._owner is not None and self._owner != owner_id:
                return False
            self._owner = owner_id
            self._expires_at = utc_now() + timedelta(seconds=self.ttl_seconds)
            self.repo.record_lock_audit(
                self.lock_name,
                owner_id,
                "ACQUIRE",
                idempotency_key=idempotency_key,
                detail=f"ttl={self.ttl_seconds}s",
            )
            self.repo.update_control(active_lock_key=f"{self.lock_name}:{owner_id}")
            return True

    def hold_for_uncertain(self, owner_id: str, idempotency_key: str) -> None:
        with self._guard:
            self._held_for_uncertain = True
            self.repo.record_lock_audit(
                self.lock_name,
                owner_id,
                "HOLD_UNCERTAIN",
                idempotency_key=idempotency_key,
                detail="Lock pinned until uncertain booking is reconciled",
            )

    def release(
        self, owner_id: str, force: bool = False, idempotency_key: str | None = None
    ) -> bool:
        with self._guard:
            self._clear_if_expired()
            if self._owner is None:
                return False
            # Force is intentionally not an ownership bypass. Recovery must never
            # delete a lock acquired by a different worker.
            if self._owner != owner_id:
                return False
            if self._has_uncertain_hold():
                self.repo.record_lock_audit(
                    self.lock_name,
                    owner_id,
                    "HOLD_UNCERTAIN",
                    idempotency_key=idempotency_key,
                    detail="Refused to release lock while BOOKING_UNCERTAIN remains unresolved",
                )
                raise BookingLockHeldError(
                    "Cannot release booking lock while an uncertain booking remains unresolved."
                )
            self._held_for_uncertain = False
            self._owner = None
            self._expires_at = None
            self._held_for_uncertain = False
            self.repo.record_lock_audit(
                self.lock_name,
                owner_id,
                "RELEASE",
                idempotency_key=idempotency_key,
                detail="force=True" if force else "normal release",
            )
            self.repo.update_control(active_lock_key=None)
            return True

    def current_owner(self) -> str | None:
        with self._guard:
            self._clear_if_expired()
            return self._owner


class RedisBookingLock(BookingLock):
    """Redis-backed distributed lock using atomic SET NX EX and Lua release."""

    def __init__(
        self,
        redis_client: object,
        repo: Repository,
        lock_name: str = "booking:global",
        ttl_seconds: int = 300,
    ) -> None:
        super().__init__(repo, lock_name, ttl_seconds)
        self._redis = redis_client

    def acquire(self, owner_id: str, idempotency_key: str | None = None) -> bool:
        acquired = bool(
            self._redis.set(self.lock_name, owner_id, nx=True, ex=self.ttl_seconds)  # type: ignore[attr-defined]
        )
        if acquired:
            self.repo.record_lock_audit(
                self.lock_name,
                owner_id,
                "ACQUIRE",
                idempotency_key=idempotency_key,
                detail=f"redis ttl={self.ttl_seconds}s",
            )
            self.repo.update_control(active_lock_key=f"{self.lock_name}:{owner_id}")
        return acquired

    def renew(self, owner_id: str) -> bool:
        return bool(
            self._redis.eval(_RENEW_LUA, 1, self.lock_name, owner_id, self.ttl_seconds * 1000)  # type: ignore[attr-defined]
        )

    def hold_for_uncertain(self, owner_id: str, idempotency_key: str) -> None:
        """Persist lock without TTL expiry until uncertain submission is reconciled."""
        current = self.current_owner()
        if current == owner_id:
            self._redis.persist(self.lock_name)  # type: ignore[attr-defined]
        self.repo.record_lock_audit(
            self.lock_name,
            owner_id,
            "HOLD_UNCERTAIN",
            idempotency_key=idempotency_key,
            detail="Redis lock persisted until uncertain booking is reconciled",
        )

    def release(
        self, owner_id: str, force: bool = False, idempotency_key: str | None = None
    ) -> bool:
        # Even administrative/recovery calls cannot bypass ownership or an
        # unresolved booking. Reconcile transaction state before releasing.
        if self._has_uncertain_hold():
            self.repo.record_lock_audit(
                self.lock_name,
                owner_id,
                "HOLD_UNCERTAIN",
                idempotency_key=idempotency_key,
                detail="Refused to release Redis lock while BOOKING_UNCERTAIN remains unresolved",
            )
            raise BookingLockHeldError(
                "Cannot release booking lock while an uncertain booking remains unresolved."
            )
        deleted = bool(
            self._redis.eval(_RELEASE_LUA, 1, self.lock_name, owner_id)  # type: ignore[attr-defined]
        )
        if deleted:
            self.repo.record_lock_audit(
                self.lock_name,
                owner_id,
                "RELEASE",
                idempotency_key=idempotency_key,
                detail="force=True" if force else "redis lua release",
            )
            self.repo.update_control(active_lock_key=None)
        return deleted

    def current_owner(self) -> str | None:
        raw = self._redis.get(self.lock_name)  # type: ignore[attr-defined]
        if raw is None:
            return None
        return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def generate_worker_owner_id(prefix: str = "h1b-worker") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def build_booking_lock(
    repo: Repository,
    redis_url: str | None,
    ttl_seconds: int = 300,
    lock_name: str = "booking:global",
) -> BookingLock:
    if redis_url:
        import redis

        client = redis.from_url(redis_url, decode_responses=True)
        return RedisBookingLock(client, repo=repo, lock_name=lock_name, ttl_seconds=ttl_seconds)
    return InMemoryBookingLock(repo=repo, lock_name=lock_name, ttl_seconds=ttl_seconds)
