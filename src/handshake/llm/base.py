"""The provider seam.

The discovery model is a *dependency*, not a foundation. Replay - the production
path - never calls an LLM at all, so the model is confined to one component and
sits behind an interface narrow enough to swap.

That is not a hypothetical benefit here. This project ships against Gemini for
cost reasons (docs/DECISIONS.md D-006), while other frontier models are effective for
computer-use specifically; keeping the choice reversible is the honest way to
hold that position.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(slots=True)
class ToolCall:
    name: str
    args: dict[str, Any]


@dataclass(slots=True)
class Turn:
    """One exchange in the conversation, in provider-neutral form.

    ``raw_parts`` carries the provider's own representation of a model turn, to
    be echoed back verbatim on the next request. It exists because reconstructing
    a model turn from its semantic content is lossy: current Gemini models attach
    a ``thought_signature`` to each function call and reject a follow-up request
    that omits it. Other providers have their own equivalents (Anthropic's
    thinking-block signatures, for instance).

    The general rule this encodes: **replay a model turn, do not rebuild it.**
    The neutral fields stay because the agent loop reasons over them; the raw
    parts stay because the wire protocol demands fidelity we cannot infer.
    """

    role: str  # "user" | "model" | "tool"
    text: str = ""
    calls: list[ToolCall] = field(default_factory=list)
    tool_results: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    raw_parts: list[dict[str, Any]] | None = None


@dataclass(slots=True)
class Completion:
    calls: list[ToolCall]
    text: str = ""
    model: str = ""
    # Set when a fallback model served the request, so evidence records which
    # model actually produced a run rather than which one we asked for.
    served_by_fallback: bool = False
    # The provider's verbatim parts for this turn - see Turn.raw_parts.
    raw_parts: list[dict[str, Any]] = field(default_factory=list)


class LLMError(RuntimeError):
    pass


class LLMUnavailable(LLMError):
    """Provider is up but refusing right now (quota, overload). Retryable."""


class LLMClient(Protocol):
    async def complete(
        self,
        *,
        system: str,
        turns: list[Turn],
        tools: list[ToolSpec],
    ) -> Completion:
        ...
