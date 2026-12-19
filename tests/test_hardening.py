"""Regression tests for security and durable rate-limit controls."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from h1b_agent.api import create_app
from h1b_agent.config import Settings
from h1b_agent.db import Database, Repository
from h1b_agent.locking import InMemoryBookingLock


def test_unconfigured_admin_auth_fails_closed(tmp_path):
    cfg = Settings(database_url=f"sqlite:///{tmp_path / 'auth.db'}")
    client = TestClient(create_app(settings=cfg))
    assert client.get("/health").status_code == 200
    assert client.get("/status").status_code == 401
    assert client.get("/report").status_code == 401
    assert client.post("/scan").status_code == 401


def test_request_budget_is_shared_and_survives_scheduler_instances(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'budget.db'}")
    db.create_schema()
    repo_a = Repository(db)
    repo_b = Repository(db)
    now = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)

    assert repo_a.consume_request_budget(2, now)[0] is True
    assert repo_b.consume_request_budget(2, now)[0] is True
    allowed, count = repo_a.consume_request_budget(2, now)
    assert allowed is False
    assert count == 2

    # A fresh repository/process sees the same durable exhausted budget.
    fresh_repo = Repository(db)
    assert fresh_repo.consume_request_budget(2, now) == (False, 2)
    # The next one-hour window starts a new budget.
    assert fresh_repo.consume_request_budget(2, datetime(2026, 12, 20, 11, 1, tzinfo=timezone.utc))[0]


def test_force_release_cannot_release_another_workers_lock(tmp_path):
    db = Database(f"sqlite:///{tmp_path / 'lock.db'}")
    db.create_schema()
    lock = InMemoryBookingLock(Repository(db), ttl_seconds=300)
    assert lock.acquire("worker-a")
    assert lock.release("worker-b", force=True) is False
    assert lock.current_owner() == "worker-a"
    assert lock.release("worker-a", force=True) is True
