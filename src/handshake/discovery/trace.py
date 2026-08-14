"""What a discovery run produces.

A ``Trace`` is the *messy* record: every step the model took, including the ones
that failed, the ones policy refused, and the dead ends it backed out of. It is
deliberately not the artifact.

Brief §3.2 requires the artifact be "decoupled from the raw model transcript",
which is what forces the separation. Keeping the mess is still worth doing —
it is the evidence for §3.5, it is what a human reviews when a recording looks
wrong, and the compiler needs to see the failures in order to know which path
actually worked.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from handshake.policy.engine import Decision, Risk
from handshake.surface.types import Action, Observation


class StepOutcome(StrEnum):
    OK = "ok"
    FAILED = "failed"            # the surface could not carry the action out
    REFUSED = "refused"          # the policy chokepoint said no
    ESCALATED = "escalated"      # needs a human


@dataclass(slots=True)
class TraceStep:
    index: int
    action: Action
    outcome: StepOutcome
    # The screen as it was *before* the action. Post-state is the next step's
    # `before`, which keeps the trace half the size and unambiguous.
    before_url: str = ""
    before_title: str = ""
    # Everything needed to rebuild a locator later without re-running anything.
    target_role: str = ""
    target_name: str = ""
    target_path: str = ""
    target_frame: str = ""
    risk: Risk = Risk.SAFE
    decision: Decision = Decision.ALLOW
    policy_reason: str = ""
    extracted: str | None = None
    error: str | None = None
    model_reason: str = ""
    screenshot_ref: str | None = None
    at: float = field(default_factory=time.time)

    def to_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "action": {
                "type": self.action.type.value,
                "node_id": self.action.node_id,
                "value": self.action.value,
                "url": self.action.url,
            },
            "outcome": self.outcome.value,
            "before": {"url": self.before_url, "title": self.before_title},
            "target": {
                "role": self.target_role,
                "name": self.target_name,
                "path": self.target_path,
                "frame": self.target_frame,
            },
            "policy": {
                "risk": self.risk.value,
                "decision": self.decision.value,
                "reason": self.policy_reason,
            },
            "extracted": self.extracted,
            "error": self.error,
            "model_reason": self.model_reason,
            "screenshot_ref": self.screenshot_ref,
            "at": self.at,
        }


class TraceStatus(StrEnum):
    COMPLETED = "completed"          # the model declared the goal met
    MAX_STEPS = "max_steps"
    TIMEOUT = "timeout"
    DEAD_END = "dead_end"            # model gave up, or repeated itself
    ESCALATED = "escalated"
    ERROR = "error"


@dataclass(slots=True)
class Trace:
    run_id: str
    goal: str
    target_url: str
    steps: list[TraceStep] = field(default_factory=list)
    status: TraceStatus = TraceStatus.ERROR
    # What the model says it accomplished, and any values it says it read.
    summary: str = ""
    outputs: dict[str, str] = field(default_factory=dict)
    model: str = ""
    started_at: float = field(default_factory=time.time)
    ended_at: float = 0.0
    # Retained only for the compiler and for review; never written to an
    # artifact, and redacted before it is written anywhere at all.
    final_observation: Observation | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is TraceStatus.COMPLETED

    def successful_steps(self) -> list[TraceStep]:
        """The steps that actually did something.

        Not the compiled path — the compiler still has to drop backtracks. This
        is just the trivial filter that everything downstream starts from.
        """
        return [s for s in self.steps if s.outcome is StepOutcome.OK]

    def to_json(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "goal": self.goal,
            "target_url": self.target_url,
            "status": self.status.value,
            "summary": self.summary,
            "outputs": self.outputs,
            "model": self.model,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "step_count": len(self.steps),
            "steps": [s.to_json() for s in self.steps],
        }
