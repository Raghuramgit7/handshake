"""Sessions and the control-transfer model (brief section 3.6).

This module exists because of one sentence in the brief: *"Let the human operate
the same live session the automation was using - not a fresh one."* That single
requirement decides the process topology of the whole system, and it is the
reason a browser is never opened inside a request handler here. A surface that
lives in a local variable dies when the function returns, and there is nothing
left for a human to take over.

So a session is a **first-class, long-lived object** with an explicit owner, and
control moves between owners through a state machine rather than through
convention:

        ┌──────────────── request_takeover ─────────────────┐
        │                                                   │
        ▼                                                   │
    PENDING_HUMAN ──── operator attaches ────▶ HUMAN        │
        │                                        │          │
        │ nobody came                            │ hand back│
        ▼                                        ▼          │
     CLOSED ◀───────────────────── RESUMING ──▶ AGENT ──────┘

Why a state machine and not a boolean:

  - **Two owners must never act at once.** An agent that keeps clicking while an
    operator is typing produces a screen neither of them intended, and on a bank
    system that is an incident rather than a bug. Every actor asks the session
    for permission before acting, and the session refuses if it is not their
    turn.
  - **`PENDING_HUMAN` is a real state, not a transient.** The gap between "the
    automation gave up" and "a person arrived" can be minutes. The session is
    frozen and nobody owns it, which is exactly the situation to represent
    explicitly rather than to paper over.
  - **`RESUMING` exists so handback is not instantaneous.** Control returns only
    after the automation has re-observed the screen, because the human has
    almost certainly changed it.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass, field
from enum import StrEnum

from handshake.surface.playwright_surface import PlaywrightWebSurface


class ControlOwner(StrEnum):
    AGENT = "agent"
    PENDING_HUMAN = "pending_human"
    HUMAN = "human"
    RESUMING = "resuming"
    CLOSED = "closed"


class ControlError(RuntimeError):
    """Raised when an actor tries to act out of turn."""


#: Legal transitions. Anything not listed is a bug, and is refused loudly rather
#: than tolerated - a control-transfer model that quietly allows an illegal move
#: is not a control-transfer model.
_ALLOWED: dict[ControlOwner, set[ControlOwner]] = {
    ControlOwner.AGENT: {ControlOwner.PENDING_HUMAN, ControlOwner.CLOSED},
    ControlOwner.PENDING_HUMAN: {ControlOwner.HUMAN, ControlOwner.AGENT, ControlOwner.CLOSED},
    ControlOwner.HUMAN: {ControlOwner.RESUMING, ControlOwner.CLOSED},
    ControlOwner.RESUMING: {ControlOwner.AGENT, ControlOwner.CLOSED},
    ControlOwner.CLOSED: set(),
}


@dataclass(slots=True)
class HumanAction:
    """One thing the operator did while holding control.

    Captured against the accessibility node under the pointer, not as raw
    coordinates - so a human's work is recorded in the *same vocabulary* the
    agent uses. That is what makes a human-assisted run reviewable next to an
    automated one, and what would let one be promoted into an artifact later.
    """

    kind: str  # "click" | "type" | "key" | "navigate"
    target: str = ""
    detail: str = ""
    at: float = field(default_factory=time.time)

    def to_json(self) -> dict[str, object]:
        return {"kind": self.kind, "target": self.target, "detail": self.detail, "at": self.at}


@dataclass(slots=True)
class Session:
    id: str
    surface: PlaywrightWebSurface
    owner: ControlOwner = ControlOwner.AGENT
    capability_id: str = ""
    run_id: str = ""
    goal: str = ""
    created_at: float = field(default_factory=time.time)
    #: Set while a human holds control. Identifies who, for the audit trail.
    held_by: str = ""
    human_actions: list[HumanAction] = field(default_factory=list)
    history: list[tuple[float, str, str]] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    # ------------------------------------------------------------ transitions

    def _transition(self, to: ControlOwner, why: str) -> None:
        if to not in _ALLOWED[self.owner]:
            raise ControlError(
                f"illegal control transfer {self.owner.value} -> {to.value} "
                f"on session {self.id}"
            )
        self.history.append((time.time(), f"{self.owner.value}->{to.value}", why))
        self.owner = to

    def request_takeover(self, why: str) -> None:
        """Automation gives up control. Nobody holds it until an operator attaches."""
        self._transition(ControlOwner.PENDING_HUMAN, why)

    def attach_human(self, operator: str) -> None:
        self.held_by = operator
        self._transition(ControlOwner.HUMAN, f"{operator} attached")

    def begin_handback(self) -> None:
        self._transition(ControlOwner.RESUMING, f"{self.held_by} handed back")

    def complete_handback(self) -> None:
        """Automation takes control again - only after it has re-observed.

        The screen the agent left is almost certainly not the screen it is
        getting back.
        """
        self._transition(ControlOwner.AGENT, "automation re-observed and resumed")
        self.held_by = ""

    def cancel_takeover(self, why: str = "no operator available") -> None:
        self._transition(ControlOwner.AGENT, why)

    def close(self, why: str = "run finished") -> None:
        if self.owner is not ControlOwner.CLOSED:
            self._transition(ControlOwner.CLOSED, why)

    # ------------------------------------------------------------- acting

    def require(self, actor: ControlOwner) -> None:
        """Gate every action on ownership.

        Called by the agent loop, the replay engine, and the operator console
        alike. This is the mechanism that makes "two owners never act at once" a
        property rather than an intention.
        """
        if self.owner is not actor:
            raise ControlError(
                f"{actor.value} tried to act on session {self.id} while control "
                f"is held by {self.owner.value}"
            )

    def record_human_action(self, action: HumanAction) -> None:
        self.human_actions.append(action)

    def to_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "owner": self.owner.value,
            "capability_id": self.capability_id,
            "run_id": self.run_id,
            "goal": self.goal,
            "held_by": self.held_by,
            "human_actions": [a.to_json() for a in self.human_actions],
            "history": [
                {"at": at, "transition": t, "why": why} for at, t, why in self.history
            ],
        }


class SessionRegistry:
    """Live sessions, addressable by id.

    In-memory and single-process, which is the right size for this system: the
    brief explicitly warns against building scaling infrastructure. The seam is
    what matters - everything addresses a session by id, so replacing this with
    a shared store changes one class.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, Session] = {}

    def create(
        self,
        surface: PlaywrightWebSurface,
        *,
        capability_id: str = "",
        run_id: str = "",
        goal: str = "",
    ) -> Session:
        session = Session(
            id=f"sess-{uuid.uuid4().hex[:10]}",
            surface=surface,
            capability_id=capability_id,
            run_id=run_id,
            goal=goal,
        )
        self._sessions[session.id] = session
        return session

    def get(self, session_id: str) -> Session | None:
        return self._sessions.get(session_id)

    def live(self) -> list[Session]:
        return [s for s in self._sessions.values() if s.owner is not ControlOwner.CLOSED]

    def drop(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)


#: Process-wide registry. Single-process by design (see SessionRegistry).
REGISTRY = SessionRegistry()
