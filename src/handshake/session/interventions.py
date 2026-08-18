"""Intervention requests - routing a stuck run to a human (brief section 3.6).

The brief asks that an intervention carry *"enough context to act on it: which
capability/goal, the current step, the current state or screenshot, and why it
stopped."* That list is the whole design here, and it is worth taking literally:
an operator paged to a bank screen with no context has to reconstruct what the
automation was attempting before they can safely touch anything, and a
half-understood manual intervention on a member account is worse than no
intervention at all.

What is deliberately **not** built (documented as mocked, per section 3.6's scope note):
paging, on-call rotation, queue priority, operator authentication, SLAs. Those
are an operations product. The *seam* is real: an intervention is a durable
record with a status, and something else can route it.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any


class InterventionStatus(StrEnum):
    OPEN = "open"                 # waiting for a human
    IN_PROGRESS = "in_progress"   # an operator holds the session
    RESOLVED = "resolved"         # handed back, run continued
    ABANDONED = "abandoned"       # nobody came, or the operator gave up


class InterventionReason(StrEnum):
    """Why automation stopped. Distinct reasons need distinct human responses."""

    STUCK = "stuck"                       # discovery could not make progress
    UNRECOVERABLE = "unrecoverable"       # replay hit a condition it cannot clear
    RISKY_ACTION = "risky_action"         # an irreversible step needs authorisation
    UNSAFE_RECOVERY = "unsafe_recovery"   # recovery would re-run a state-changing step


@dataclass(slots=True)
class Intervention:
    id: str
    session_id: str
    reason: InterventionReason
    summary: str
    #: Everything the operator needs to act without reading the code.
    capability_id: str = ""
    goal: str = ""
    step_id: str = ""
    expected: str = ""
    observed: str = ""
    screenshot_ref: str = ""
    #: A DOM-free description of the screen, so the context survives even if the
    #: image does not.
    screen: dict[str, Any] = field(default_factory=dict)
    status: InterventionStatus = InterventionStatus.OPEN
    created_at: float = field(default_factory=time.time)
    resolved_at: float | None = None
    operator: str = ""
    resolution_note: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "reason": self.reason.value,
            "summary": self.summary,
            "capability_id": self.capability_id,
            "goal": self.goal,
            "step_id": self.step_id,
            "expected": self.expected,
            "observed": self.observed,
            "screenshot_ref": self.screenshot_ref,
            "screen": self.screen,
            "status": self.status.value,
            "created_at": self.created_at,
            "resolved_at": self.resolved_at,
            "operator": self.operator,
            "resolution_note": self.resolution_note,
        }


class InterventionStore:
    """Durable-ish store for intervention requests.

    Files on disk, deliberately: an intervention must outlive the process that
    raised it, or a crash loses the fact that a member account was left
    half-serviced. A real deployment would use a queue; the interface is the
    same three verbs.
    """

    def __init__(self, root: Path | str = "evidence/interventions") -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._cache: dict[str, Intervention] = {}

    def raise_request(self, **kwargs: Any) -> Intervention:
        intervention = Intervention(id=f"int-{uuid.uuid4().hex[:8]}", **kwargs)
        self._cache[intervention.id] = intervention
        self._write(intervention)
        return intervention

    def get(self, intervention_id: str) -> Intervention | None:
        return self._cache.get(intervention_id)

    def open_requests(self) -> list[Intervention]:
        return [
            i
            for i in self._cache.values()
            if i.status in (InterventionStatus.OPEN, InterventionStatus.IN_PROGRESS)
        ]

    def all(self) -> list[Intervention]:
        return sorted(self._cache.values(), key=lambda i: i.created_at, reverse=True)

    def update(self, intervention: Intervention) -> None:
        self._cache[intervention.id] = intervention
        self._write(intervention)

    def _write(self, intervention: Intervention) -> None:
        import json

        (self.root / f"{intervention.id}.json").write_text(
            json.dumps(intervention.to_json(), indent=2), encoding="utf-8"
        )


#: Process-wide store, matching the single-process registry.
INTERVENTIONS = InterventionStore()
