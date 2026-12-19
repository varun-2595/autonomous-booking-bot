"""Feature E: Persistent manual emergency stop and pause/resume controls."""

from __future__ import annotations

from h1b_agent.db import Repository
from h1b_agent.models import AgentState, utc_now


class UnauthorizedControlError(PermissionError):
    """Raised when an unauthorized actor tries to resume after emergency stop."""


class EmergencyStopController:
    """Persists stopped/paused state in the durable database so restarts never auto-resume."""

    def __init__(self, repo: Repository, authorized_operators: list[str]) -> None:
        self.repo = repo
        self._authorized = {op.strip() for op in authorized_operators if op.strip()}

    def is_stopped(self) -> bool:
        return bool(self.repo.get_control().emergency_stopped)

    def is_paused(self) -> bool:
        return bool(self.repo.get_control().paused)

    def can_run(self) -> bool:
        ctrl = self.repo.get_control()
        return not ctrl.emergency_stopped and not ctrl.paused

    def trigger_emergency_stop(self, actor: str, reason: str = "Manual emergency stop") -> None:
        self.repo.update_control(
            emergency_stopped=True,
            paused=True,
            agent_state=AgentState.EMERGENCY_STOP.value,
            stop_reason=reason,
            stopped_by=actor,
            stopped_at=utc_now(),
        )
        self.repo.record_audit(
            category="control",
            event_type="EMERGENCY_STOP",
            actor=actor,
            message=f"Emergency stop engaged: {reason}",
        )

    def pause(self, actor: str, reason: str = "Operator pause") -> None:
        if self.is_stopped():
            return
        self.repo.update_control(
            paused=True,
            agent_state=AgentState.PAUSED.value,
            stop_reason=reason,
            stopped_by=actor,
            stopped_at=utc_now(),
        )
        self.repo.record_audit(
            category="control",
            event_type="PAUSED",
            actor=actor,
            message=f"Automation paused: {reason}",
        )

    def resume(self, actor: str, confirm_token: str | None = None) -> None:
        if actor not in self._authorized:
            raise UnauthorizedControlError(
                f"Actor '{actor}' is not authorized to resume automation."
            )
        ctrl = self.repo.get_control()
        if ctrl.emergency_stopped and confirm_token != "CONFIRM_RESUME":
            raise UnauthorizedControlError(
                "Explicit confirmation token 'CONFIRM_RESUME' is required after EMERGENCY_STOP."
            )
        self.repo.update_control(
            emergency_stopped=False,
            paused=False,
            agent_state=AgentState.INITIALIZED.value,
            stop_reason=None,
            stopped_by=None,
            stopped_at=None,
        )
        self.repo.record_audit(
            category="control",
            event_type="RESUMED",
            actor=actor,
            message="Automation explicitly resumed by authorized operator.",
        )
