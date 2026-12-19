"""Cloud-ready 24x7 entrypoint using FastAPI lifespan + APScheduler."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from fastapi import FastAPI

from h1b_agent.api import create_app
from h1b_agent.config import Settings
from h1b_agent.logging_setup import configure_logging
from h1b_agent.orchestrator import AppointmentOrchestrator


def build_scheduler(orchestrator: AppointmentOrchestrator) -> BackgroundScheduler:
    settings = orchestrator.settings
    orchestrator.watchdog.register_component("scheduler")

    scheduler = BackgroundScheduler(timezone=settings.tz)
    scheduler.add_job(
        orchestrator.send_daily_report,
        CronTrigger(
            hour=settings.daily_report_hour,
            minute=settings.daily_report_minute,
            timezone=settings.tz,
        ),
        id="daily_report_ist",
        replace_existing=True,
        coalesce=True,
    )
    scheduler.add_job(
        orchestrator.evidence.prune_expired,
        CronTrigger(hour=3, minute=15, timezone=settings.tz),
        id="evidence_retention_prune",
        replace_existing=True,
        coalesce=True,
    )
    scheduler.add_job(
        orchestrator.run_watchdog_check,
        IntervalTrigger(seconds=settings.watchdog_interval_seconds),
        id="watchdog_check",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    # Run only in the configured community-reported priority minutes. This is
    # not a claim that the portal releases slots on this cadence; the compliance
    # gate and shared request budget still control every outbound request.
    scheduler.add_job(
        orchestrator.run_scheduled_tick,
        CronTrigger(
            minute=",".join(str(m) for m in settings.priority_window_check_minutes),
            second=0,
            timezone=settings.tz,
        ),
        id="scheduled_scan_tick",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    return scheduler


def build_runtime(settings: Settings | None = None) -> tuple[AppointmentOrchestrator, BackgroundScheduler]:
    cfg = settings or Settings()
    configure_logging()
    orchestrator = AppointmentOrchestrator(cfg)
    scheduler = build_scheduler(orchestrator)
    return orchestrator, scheduler


def create_cloud_app(settings: Settings | None = None) -> FastAPI:
    orchestrator, scheduler = build_runtime(settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        scheduler.start()
        orchestrator.watchdog.heartbeat("scheduler")
        try:
            yield
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)

    return create_app(
        settings=orchestrator.settings,
        orchestrator=orchestrator,
        lifespan=lifespan,
    )


def main() -> None:
    app = create_cloud_app()
    cfg = app.state.orchestrator.settings
    port = int(os.environ.get("PORT", cfg.port))
    uvicorn.run(
        app,
        host=cfg.host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
