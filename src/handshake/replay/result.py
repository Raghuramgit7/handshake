"""The replay result contract.

Brief section 3.3 mandates the shape: replay must distinguish

  - **expected business outcomes** the caller needs to know about
    ("no such member" is a legitimate result, not a crash),
  - **recoverable conditions** (dismiss a known interstitial, wait and retry),
  - **hard failures** that stop and surface a clear, debuggable error.

The distinction is the whole point of the contract, because callers act
completely differently on each. A calling agent told "MEMBER_NOT_FOUND" should
tell the member; told "FAILURE", it should stop and page someone. Collapsing the
two - the natural thing to do when everything is an exception - makes the caller
unable to tell "the bank says no" from "our automation is broken", which in a
back-office context is the difference between answering a question and silently
mis-servicing an account.

Recoverable conditions deliberately do **not** get their own result type. They
are handled inside replay and *reported* in the envelope: a caller does not care
that a session expired and was re-established, but an operator reviewing runs
very much does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class ResultKind(StrEnum):
    SUCCESS = "success"
    BUSINESS_OUTCOME = "business_outcome"
    FAILURE = "failure"
    ESCALATED = "escalated"


class RecoveryKind(StrEnum):
    """Conditions replay handles internally and reports rather than failing on."""

    SESSION_EXPIRED = "session_expired"
    INTERSTITIAL_DISMISSED = "interstitial_dismissed"
    TRANSIENT_SLOW = "transient_slow"
    TRANSIENT_ERROR = "transient_error"
    LOCATOR_FALLBACK = "locator_fallback"


@dataclass(slots=True)
class Recovery:
    kind: RecoveryKind
    step_id: str
    detail: str
    attempts: int = 1

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "step_id": self.step_id,
            "detail": self.detail,
            "attempts": self.attempts,
        }


@dataclass(slots=True)
class StepReport:
    """Per-step record. This is what makes a failure debuggable.

    section 3.3 asks for "what step, what was expected, what was observed". Because
    every step carries its own expectation in the artifact, all three are
    available without reconstruction - which is the practical payoff of putting
    expectations in the schema rather than inferring them at replay time.
    """

    step_id: str
    action: str
    target: str
    ok: bool
    expected: str = ""
    observed: str = ""
    #: Which locator strategy actually resolved the control, and how many of the
    #: alternatives agreed with it.
    resolved_by: str = ""
    strategy_agreement: str = ""
    duration_ms: int = 0
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "action": self.action,
            "target": self.target,
            "ok": self.ok,
            "expected": self.expected,
            "observed": self.observed,
            "resolved_by": self.resolved_by,
            "strategy_agreement": self.strategy_agreement,
            "duration_ms": self.duration_ms,
            "error": self.error,
        }


@dataclass(slots=True)
class ReplayResult:
    kind: ResultKind
    capability_id: str
    run_id: str

    #: SUCCESS only. Values are returned to the caller and are *not* persisted:
    #: evidence records that an output was produced, never what it was.
    outputs: dict[str, str] = field(default_factory=dict)

    #: BUSINESS_OUTCOME only - a code the contract declared, so a caller can
    #: branch on it without string-matching an error message.
    outcome_code: str = ""
    outcome_detail: str = ""

    #: FAILURE only.
    failed_step: str = ""
    expected: str = ""
    observed: str = ""
    evidence_ref: str = ""

    #: ESCALATED only.
    intervention_id: str = ""
    escalation_reason: str = ""

    steps: list[StepReport] = field(default_factory=list)
    recoveries: list[Recovery] = field(default_factory=list)
    #: Raised when locator strategies disagreed - the app may have changed under
    #: us. Not a failure: the run succeeded, but something is worth looking at.
    drift_signals: list[str] = field(default_factory=list)
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        """True only for SUCCESS.

        A business outcome is *not* ok in this sense: the flow ran correctly but
        did not produce what the caller asked for.
        """
        return self.kind is ResultKind.SUCCESS

    def to_json(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind.value,
            "capability_id": self.capability_id,
            "run_id": self.run_id,
            "duration_ms": self.duration_ms,
            "steps": [s.to_json() for s in self.steps],
            "recoveries": [r.to_json() for r in self.recoveries],
            "drift_signals": self.drift_signals,
        }
        match self.kind:
            case ResultKind.SUCCESS:
                # Names and types only - never the values.
                payload["outputs"] = sorted(self.outputs)
            case ResultKind.BUSINESS_OUTCOME:
                payload["outcome"] = {
                    "code": self.outcome_code,
                    "detail": self.outcome_detail,
                }
            case ResultKind.FAILURE:
                payload["failure"] = {
                    "step": self.failed_step,
                    "expected": self.expected,
                    "observed": self.observed,
                    "evidence": self.evidence_ref,
                }
            case ResultKind.ESCALATED:
                payload["escalation"] = {
                    "intervention_id": self.intervention_id,
                    "reason": self.escalation_reason,
                }
        return payload

    def summary(self) -> str:
        match self.kind:
            case ResultKind.SUCCESS:
                return f"SUCCESS - returned {', '.join(sorted(self.outputs)) or 'no outputs'}"
            case ResultKind.BUSINESS_OUTCOME:
                return f"BUSINESS_OUTCOME {self.outcome_code} - {self.outcome_detail}"
            case ResultKind.FAILURE:
                return (
                    f"FAILURE at {self.failed_step} - "
                    f"expected {self.expected!r}, observed {self.observed!r}"
                )
            case ResultKind.ESCALATED:
                return f"ESCALATED - {self.escalation_reason}"
        return self.kind.value  # pragma: no cover
