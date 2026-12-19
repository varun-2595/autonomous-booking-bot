"""Section 7: Deterministic booking workflow state machine."""

from __future__ import annotations

from h1b_agent.db import Repository
from h1b_agent.models import AgentState


class InvalidStateTransitionError(RuntimeError):
    """Raised on an illegal workflow state transition."""


ALLOWED_TRANSITIONS: dict[AgentState, frozenset[AgentState]] = {
    AgentState.INITIALIZED: frozenset(
        {
            AgentState.AUTHORIZED_SESSION,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
            AgentState.RECOVERY,
        }
    ),
    AgentState.AUTHORIZED_SESSION: frozenset(
        {
            AgentState.AVAILABILITY_SCAN,
            AgentState.RECOVERY,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
        }
    ),
    AgentState.AVAILABILITY_SCAN: frozenset(
        {
            AgentState.MATCH_FOUND,
            AgentState.AUTHORIZED_SESSION,
            AgentState.RECOVERY,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
        }
    ),
    AgentState.MATCH_FOUND: frozenset(
        {
            AgentState.REVALIDATE,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
        }
    ),
    AgentState.REVALIDATE: frozenset(
        {
            AgentState.OFC_BOOKING,
            AgentState.AVAILABILITY_SCAN,
            AgentState.AUTHORIZED_SESSION,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
        }
    ),
    AgentState.OFC_BOOKING: frozenset(
        {
            AgentState.OFC_CONFIRMED,
            AgentState.BOOKING_UNCERTAIN,
            AgentState.RECOVERY,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.RATE_LIMITED,
            AgentState.EMERGENCY_STOP,
        }
    ),
    AgentState.OFC_CONFIRMED: frozenset(
        {
            AgentState.CONSULAR_BOOKING,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
        }
    ),
    AgentState.CONSULAR_BOOKING: frozenset(
        {
            AgentState.BOTH_CONFIRMED,
            AgentState.BOOKING_UNCERTAIN,
            AgentState.RECOVERY,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.RATE_LIMITED,
            AgentState.EMERGENCY_STOP,
        }
    ),
    AgentState.BOTH_CONFIRMED: frozenset(
        {
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.INITIALIZED,
        }
    ),
    AgentState.BOOKING_UNCERTAIN: frozenset(
        {
            AgentState.OFC_CONFIRMED,
            AgentState.BOTH_CONFIRMED,
            AgentState.AUTHORIZED_SESSION,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.EMERGENCY_STOP,
            AgentState.PAUSED,
        }
    ),
    AgentState.HUMAN_CHECKPOINT: frozenset(
        {
            AgentState.INITIALIZED,
            AgentState.AUTHORIZED_SESSION,
            AgentState.RECOVERY,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
        }
    ),
    AgentState.RECOVERY: frozenset(
        {
            AgentState.INITIALIZED,
            AgentState.AUTHORIZED_SESSION,
            AgentState.HUMAN_CHECKPOINT,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
            AgentState.RATE_LIMITED,
        }
    ),
    AgentState.RATE_LIMITED: frozenset(
        {
            AgentState.INITIALIZED,
            AgentState.AUTHORIZED_SESSION,
            AgentState.PAUSED,
            AgentState.EMERGENCY_STOP,
        }
    ),
    AgentState.PAUSED: frozenset(
        {
            AgentState.INITIALIZED,
            AgentState.EMERGENCY_STOP,
        }
    ),
    AgentState.EMERGENCY_STOP: frozenset(
        {
            AgentState.INITIALIZED,
        }
    ),
}


class WorkflowStateMachine:
    """Persisted deterministic state machine governing scan and booking progression."""

    def __init__(self, repo: Repository) -> None:
        self.repo = repo

    @property
    def current_state(self) -> AgentState:
        return AgentState(self.repo.get_control().agent_state)

    def transition(
        self,
        target: AgentState,
        reason: str = "",
        actor: str = "system",
    ) -> AgentState:
        current = self.current_state
        if target == current:
            return current
        allowed = ALLOWED_TRANSITIONS.get(current, frozenset())
        if target not in allowed:
            raise InvalidStateTransitionError(
                f"Illegal state transition: {current.value} -> {target.value} ({reason})"
            )
        self.repo.update_control(agent_state=target.value)
        self.repo.record_audit(
            category="state_machine",
            event_type="STATE_TRANSITION",
            actor=actor,
            message=f"{current.value} -> {target.value}: {reason}".strip(": "),
            payload={"from": current.value, "to": target.value, "reason": reason},
        )
        return target
