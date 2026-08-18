"""What a discovery run produces.

A ``Trace`` is the *messy* record: every step the model took, including the ones
that failed, the ones policy refused, and the dead ends it backed out of. It is
deliberately not the artifact.

Brief section 3.2 requires the artifact be "decoupled from the raw model transcript",
which is what forces the separation. Keeping the mess is still worth doing - 
it is the evidence for section 3.5, it is what a human reviews when a recording looks
wrong, and the compiler needs to see the failures in order to know which path
actually worked.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from handshake.policy.engine import Decision, Risk
from handshake.surface.types import Action, ActionType, Observation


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
    #: Visible text sitting beside the control. The only way to describe an
    #: input whose accessible name is empty, which is the common case in
    #: table-layout forms. Without it the compiler cannot build a
    #: label-proximity locator and falls back to a brittle structural path.
    target_label: str = ""
    #: The control's value *before* the action. Lets the compiler tell whether a
    #: value assertion would be discriminating (D-011) or vacuously true.
    target_value_before: str | None = None
    #: The ordinal of this control among same-role controls in its frame.
    target_ordinal: int | None = None
    #: What the action actually changed. The compiler synthesises expectations
    #: from this rather than guessing, which is what keeps them discriminating.
    after_url: str = ""
    after_title: str = ""
    new_texts: list[str] = field(default_factory=list)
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
                "label": self.target_label,
                "path": self.target_path,
                "frame": self.target_frame,
                "ordinal": self.target_ordinal,
                "value_before": self.target_value_before,
            },
            "after": {
                "url": self.after_url,
                "title": self.after_title,
                "new_texts": self.new_texts[:12],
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


    @classmethod
    def from_json(cls, data: dict[str, Any]) -> TraceStep:
        act, tgt, aft, pol = (
            data.get("action", {}),
            data.get("target", {}),
            data.get("after", {}),
            data.get("policy", {}),
        )
        return cls(
            index=data["index"],
            action=Action(
                type=ActionType(act["type"]),
                node_id=act.get("node_id"),
                value=act.get("value"),
                url=act.get("url"),
            ),
            outcome=StepOutcome(data["outcome"]),
            before_url=data.get("before", {}).get("url", ""),
            before_title=data.get("before", {}).get("title", ""),
            target_role=tgt.get("role", ""),
            target_name=tgt.get("name", ""),
            target_label=tgt.get("label", ""),
            target_path=tgt.get("path", ""),
            target_frame=tgt.get("frame", ""),
            target_ordinal=tgt.get("ordinal"),
            target_value_before=tgt.get("value_before"),
            after_url=aft.get("url", ""),
            after_title=aft.get("title", ""),
            new_texts=list(aft.get("new_texts", [])),
            risk=Risk(pol.get("risk", "safe")),
            decision=Decision(pol.get("decision", "allow")),
            policy_reason=pol.get("reason", ""),
            extracted=data.get("extracted"),
            error=data.get("error"),
            model_reason=data.get("model_reason", ""),
            at=data.get("at", 0.0),
        )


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

        Not the compiled path - the compiler still has to drop backtracks. This
        is just the trivial filter that everything downstream starts from.
        """
        return [s for s in self.steps if s.outcome is StepOutcome.OK]

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> Trace:
        """Rebuild a trace from its recorded form.

        Compilation is deterministic and involves no model, so improving the
        compiler should never require paying for a fresh discovery run. This is
        also what makes compiler behaviour reviewable: the same recorded trace
        can be re-compiled and the two artifacts diffed.
        """
        return cls(
            run_id=data["run_id"],
            goal=data["goal"],
            target_url=data["target_url"],
            steps=[TraceStep.from_json(s) for s in data.get("steps", [])],
            status=TraceStatus(data["status"]),
            summary=data.get("summary", ""),
            outputs=dict(data.get("outputs", {})),
            model=data.get("model", ""),
            started_at=data.get("started_at", 0.0),
            ended_at=data.get("ended_at", 0.0),
        )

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
