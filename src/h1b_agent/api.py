"""FastAPI administration, monitoring, and health endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel, Field

from h1b_agent.config import Settings
from h1b_agent.emergency_stop import UnauthorizedControlError
from h1b_agent.models import AppointmentType, AvailabilityObservation, Slot, utc_now
from h1b_agent.notifications import TelegramCommandHandler, build_daily_report
from h1b_agent.orchestrator import AppointmentOrchestrator


class ControlRequest(BaseModel):
    actor: str = "operator"
    reason: str = "API request"
    confirm_token: str | None = None


class ManualSnapshotRequest(BaseModel):
    scan_id: str = "manual-api"
    location: str
    appointment_type: AppointmentType
    observed_at: datetime = Field(default_factory=utc_now)
    slots: list[Slot] = Field(default_factory=list)
    screenshot_redacted: bool = False


def create_app(
    settings: Settings | None = None,
    orchestrator: AppointmentOrchestrator | None = None,
    lifespan: Any | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    orch = orchestrator or AppointmentOrchestrator(cfg)
    cmd_handler = TelegramCommandHandler(orch)
    app = FastAPI(
        title="H-1B Appointment Agent (Compliance-Gated)",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.orchestrator = orch

    def require_admin(x_admin_token: str | None = Header(default=None)) -> None:
        # Fail closed: an unset token must never turn authentication off.
        if not cfg.admin_api_token or x_admin_token is None:
            raise HTTPException(status_code=401, detail="Admin authentication is not configured")
        import hmac
        if not hmac.compare_digest(x_admin_token, cfg.admin_api_token):
            raise HTTPException(status_code=401, detail="Invalid or missing X-Admin-Token")

    @app.get("/health")
    def health() -> dict[str, Any]:
        wd = orch.watchdog.evaluate()
        return {
            "healthy": wd.healthy,
            "stalled_components": wd.stalled_components,
            "missed_window": wd.missed_window,
            "uptime_seconds": round(orch.uptime_seconds(), 2),
        }

    @app.get("/status", dependencies=[Depends(require_admin)])
    def status() -> dict[str, Any]:
        return orch.get_status()

    @app.get("/slots", dependencies=[Depends(require_admin)])
    def slots() -> dict[str, Any]:
        latest = orch.get_latest_slots()
        return {"count": len(latest), "slots": [s.model_dump(mode="json") for s in latest]}

    @app.get("/best", dependencies=[Depends(require_admin)])
    def best() -> dict[str, Any]:
        pair = orch.get_best_pair()
        return {"best_pair": pair.model_dump(mode="json") if pair else None}

    @app.get("/screenshots", dependencies=[Depends(require_admin)])
    def screenshots(limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
        records = orch.repo.list_evidence(limit=limit)
        return {
            "count": len(records),
            "items": [
                {
                    "sha256": r.sha256,
                    "scan_id": r.scan_id,
                    "location": r.location,
                    "appointment_type": r.appointment_type,
                    "reason": r.reason,
                    "original_bytes": r.original_bytes,
                    "stored_bytes": r.stored_bytes,
                    "captured_at": r.captured_at.isoformat(),
                }
                for r in records
            ],
        }

    @app.get("/rate", dependencies=[Depends(require_admin)])
    def rate() -> dict[str, Any]:
        in_cd, until = orch.scheduler.is_in_cooldown()
        events = orch.repo.list_rate_limit_events(limit=20)
        return {
            "cooldown_active": in_cd,
            "cooldown_until": until.isoformat() if until else None,
            "events": [
                {
                    "source": e.source,
                    "reason": e.reason,
                    "http_status": e.http_status,
                    "cooldown_until": e.cooldown_until.isoformat(),
                    "occurred_at": e.occurred_at.isoformat(),
                }
                for e in events
            ],
        }

    @app.get("/history", dependencies=[Depends(require_admin)])
    def history(limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
        diffs = orch.repo.list_slot_diffs(limit=limit, meaningful_only=True)
        return {
            "count": len(diffs),
            "items": [
                {
                    "scan_id": d.scan_id,
                    "location": d.location,
                    "appointment_type": d.appointment_type,
                    "summary": d.summary,
                    "detected_at": d.detected_at.isoformat(),
                }
                for d in diffs
            ],
        }

    @app.get("/report", dependencies=[Depends(require_admin)])
    def report() -> dict[str, Any]:
        return build_daily_report(orch).model_dump(mode="json")

    @app.post("/manual/snapshots", dependencies=[Depends(require_admin)])
    def ingest_manual_snapshot(payload: ManualSnapshotRequest) -> dict[str, Any]:
        obs = AvailabilityObservation(
            scan_id=payload.scan_id,
            location=payload.location,
            appointment_type=payload.appointment_type,
            observed_at=payload.observed_at,
            slots=payload.slots,
            source="manual-api",
            screenshot_redacted=payload.screenshot_redacted,
        )
        return orch.ingest_manual_observation(obs)

    @app.post("/scan", dependencies=[Depends(require_admin)])
    def trigger_scan(attempt_booking: bool = False) -> dict[str, Any]:
        return orch.run_cycle(attempt_booking=attempt_booking)

    @app.post("/pause", dependencies=[Depends(require_admin)])
    def pause(payload: ControlRequest) -> dict[str, Any]:
        if payload.actor not in set(cfg.authorized_operator_ids):
            raise HTTPException(status_code=403, detail="Unauthorized operator")
        orch.pause(actor=payload.actor, reason=payload.reason)
        return {"status": "PAUSED"}

    @app.post("/stop", dependencies=[Depends(require_admin)])
    def stop(payload: ControlRequest) -> dict[str, Any]:
        if payload.actor not in set(cfg.authorized_operator_ids):
            raise HTTPException(status_code=403, detail="Unauthorized operator")
        orch.emergency_stop(actor=payload.actor, reason=payload.reason)
        return {"status": "EMERGENCY_STOP"}

    @app.post("/resume", dependencies=[Depends(require_admin)])
    def resume(payload: ControlRequest) -> dict[str, Any]:
        if payload.actor not in set(cfg.authorized_operator_ids):
            raise HTTPException(status_code=403, detail="Unauthorized operator")
        try:
            orch.resume(actor=payload.actor, confirm_token=payload.confirm_token)
        except UnauthorizedControlError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        return {"status": "RESUMED"}

    @app.post("/telegram/webhook")
    def telegram_webhook(
        update: dict[str, Any],
        x_telegram_bot_api_secret_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        # Webhook security is mandatory whenever this endpoint is enabled.
        if (
            not cfg.telegram_webhook_secret
            or not cfg.telegram_chat_id
            or not cfg.authorized_telegram_user_ids
        ):
            raise HTTPException(status_code=503, detail="Telegram webhook is not securely configured")
        if not x_telegram_bot_api_secret_token:
            raise HTTPException(status_code=401, detail="Missing Telegram webhook secret")
        import hmac
        if not hmac.compare_digest(
            x_telegram_bot_api_secret_token, cfg.telegram_webhook_secret
        ):
            raise HTTPException(status_code=401, detail="Invalid Telegram webhook secret")

        message = update.get("message") or update.get("edited_message") or {}
        text = str(message.get("text") or "").strip()
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id") or "")
        from_user = message.get("from") or {}
        telegram_user_id = str(from_user.get("id") or "")
        actor = str(from_user.get("username") or telegram_user_id or "telegram-user")

        if chat_id != str(cfg.telegram_chat_id):
            raise HTTPException(status_code=403, detail="Unauthorized Telegram chat")
        if telegram_user_id not in set(cfg.authorized_telegram_user_ids):
            raise HTTPException(status_code=403, detail="Unauthorized Telegram user")
        if not text:
            return {"ok": True, "ignored": True}

        # Restrict every command (including read-only commands) to configured operators.
        if actor not in set(cfg.authorized_operator_ids):
            raise HTTPException(status_code=403, detail="Unauthorized Telegram operator")
        reply = cmd_handler.handle(text, actor=actor)
        if chat_id:
            return {
                "method": "sendMessage",
                "chat_id": chat_id,
                "text": reply,
            }
        return {"ok": True, "reply": reply}

    return app
