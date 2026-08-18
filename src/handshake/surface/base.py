"""The Surface protocol - the boundary between "how we perceive and act" and
"the recorded flow".

Anything that can be observed as accessibility nodes and driven by the small
action space in ``types.ActionType`` can implement this. That is the claim brief
section 3.7 asks us to make credible, so it is worth being precise about what it costs
to add a surface:

    web (Playwright + CDP)   implemented  - PlaywrightWebSurface
    desktop (macOS AX)       not built    - AXUIElement exposes role/title/value
                                             and supports AXPress / AXValue set;
                                             the mapping is near one-to-one
    desktop (Windows UIA)    not built    - same shape via IUIAutomation
    fixture (tests)          implemented  - FixtureSurface, replays canned trees

Nothing above this interface - agent loop, compiler, artifact schema, replay
engine - imports Playwright or mentions the DOM. That is checked by a test.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from handshake.surface.types import Action, ActionResult, Observation


@runtime_checkable
class Surface(Protocol):
    """A live thing an operator can perceive and manipulate."""

    async def observe(self, *, screenshot: bool = True) -> Observation:
        """Perceive the current state.

        Implementations must return a *complete* observation: every frame,
        window, or pane a human could currently see. Partial observation is the
        single easiest way to make replay mysteriously non-deterministic.
        """
        ...

    async def act(self, action: Action) -> ActionResult:
        """Carry out one action.

        Implementations resolve the target node's geometry **at this moment** and
        deliver real user-level input. They must not accept or store
        coordinates: a surface that lets a caller click a raw (x, y) makes
        unreplayable artifacts possible, so the interface simply does not
        offer it.
        """
        ...

    async def close(self) -> None:
        ...
