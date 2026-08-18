"""Gemini implementation of ``LLMClient``.

Talks REST directly rather than through a vendor SDK: the surface we need is one
endpoint, and a direct call keeps the dependency footprint and the failure modes
both visible.

The retry and fallback behaviour here is not defensive boilerplate. A four-call
bake-off during model selection hit **both** a 503 ("high demand") and a 429
(quota) - see docs/DECISIONS.md D-006. A discovery run makes dozens of sequential
calls, so transient provider failure is the normal case, not an edge case, and a
loop without this simply dies half way through.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from typing import Any

import httpx

from handshake.llm.base import (
    Completion,
    LLMError,
    LLMUnavailable,
    ToolCall,
    ToolSpec,
    Turn,
)

_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"

DEFAULT_MODEL = os.environ.get("HANDSHAKE_MODEL", "gemini-3.5-flash")
DEFAULT_FALLBACK = os.environ.get("HANDSHAKE_MODEL_FALLBACK", "gemini-2.5-flash")


def _to_contents(turns: list[Turn]) -> list[dict[str, Any]]:
    contents: list[dict[str, Any]] = []
    for turn in turns:
        if turn.role == "tool":
            contents.append(
                {
                    "role": "user",
                    "parts": [
                        {"functionResponse": {"name": name, "response": {"result": payload}}}
                        for name, payload in turn.tool_results
                    ],
                }
            )
            continue

        # Echo a model turn back exactly as it arrived. Rebuilding it from
        # name+args drops the thought_signature Gemini attaches to function
        # calls, and the API rejects the next request with a 400.
        if turn.raw_parts:
            contents.append({"role": turn.role, "parts": turn.raw_parts})
            continue

        parts: list[dict[str, Any]] = []
        if turn.text:
            parts.append({"text": turn.text})
        for call in turn.calls:
            parts.append({"functionCall": {"name": call.name, "args": call.args}})
        if parts:
            contents.append({"role": turn.role, "parts": parts})
    return contents


class GeminiClient:
    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = DEFAULT_MODEL,
        fallback_model: str | None = DEFAULT_FALLBACK,
        max_attempts: int = 5,
        timeout_s: float = 90.0,
    ) -> None:
        key = api_key or os.environ.get("GEMINI_API_KEY", "")
        if not key:
            raise LLMError(
                "GEMINI_API_KEY is not set. Discovery needs model access; "
                "replay does not. See README setup."
            )
        self._key = key
        self.model = model
        self.fallback_model = fallback_model
        self._max_attempts = max_attempts
        self._timeout_s = timeout_s
        # Once a conversation has fallen back, it stays on that model. See
        # `complete` for why this is correctness, not an optimisation.
        self._pinned: str | None = None
        #: Cumulative seconds spent sleeping on rate limits and overload. The
        #: agent loop subtracts this from its own deadline: a timeout exists to
        #: catch a model that is going in circles, not to punish a run for the
        #: provider's throttling. Without this, widening the 429 backoff (which
        #: the free tier requires) silently converts working runs into timeouts.
        self.waited_s: float = 0.0

    async def complete(
        self,
        *,
        system: str,
        turns: list[Turn],
        tools: list[ToolSpec],
    ) -> Completion:
        body: dict[str, Any] = {
            "contents": _to_contents(turns),
            "tools": [
                {
                    "functionDeclarations": [
                        {
                            "name": t.name,
                            "description": t.description,
                            "parameters": t.parameters,
                        }
                        for t in tools
                    ]
                }
            ],
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}

        # Sticky fallback. Once a turn has been served by the fallback model,
        # every later turn in this conversation must go to the same model.
        #
        # This is a correctness requirement, not a preference. Model families
        # differ in what they attach to a function call and what they demand
        # back: Gemini 3.x adds a `thought_signature` and rejects any follow-up
        # whose history omits one, while 2.5 does not produce them. So a
        # conversation that falls back to 2.5 for one turn and then returns to
        # 3.5 sends history the primary refuses - a hard 400 several steps into
        # a run that was going fine. Found exactly that way.
        if self._pinned:
            models = [self._pinned]
        else:
            models = [self.model] + ([self.fallback_model] if self.fallback_model else [])

        last_error: Exception | None = None
        for index, model in enumerate(models):
            try:
                payload = await self._call_with_retry(model, body)
            except LLMUnavailable as exc:
                # Persistent unavailability is exactly what the fallback exists
                # for; try the next model rather than losing a run that is
                # dozens of steps in.
                last_error = exc
                continue

            used_fallback = model != self.model
            if used_fallback:
                self._pinned = model
            return self._parse(payload, model=model, fallback=used_fallback)

        raise LLMUnavailable(f"all models exhausted: {last_error}")

    async def _call_with_retry(self, model: str, body: dict[str, Any]) -> dict[str, Any]:
        url = _ENDPOINT.format(model=model)
        delay = 1.5

        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            for attempt in range(1, self._max_attempts + 1):
                try:
                    resp = await client.post(
                        url, params={"key": self._key}, json=body
                    )
                except httpx.RequestError as exc:
                    last: Exception = LLMUnavailable(f"transport error: {exc}")
                else:
                    if resp.status_code == 200:
                        return resp.json()
                    if resp.status_code in (429, 500, 502, 503, 504):
                        last = LLMUnavailable(
                            f"{model} returned {resp.status_code}: {resp.text[:200]}"
                        )
                        # A 429 and a 503 need different patience. Overload
                        # clears in seconds; a per-minute quota clears when the
                        # minute does, so a backoff budget of ~20s guarantees
                        # failure. Honour Retry-After when the provider sends
                        # one, else wait out the window.
                        if resp.status_code == 429:
                            hinted = resp.headers.get("retry-after")
                            delay = max(
                                delay,
                                float(hinted) if (hinted or "").isdigit() else 20.0,
                            )
                    else:
                        # 400s are our fault - a malformed request will not fix
                        # itself, so retrying only wastes free-tier quota.
                        raise LLMError(
                            f"{model} returned {resp.status_code}: {resp.text[:400]}"
                        )

                if attempt == self._max_attempts:
                    raise last
                # Jittered backoff: free-tier limits are per-minute, so
                # synchronised retries from a tight loop make things worse.
                nap = delay + random.uniform(0, 0.75)
                self.waited_s += nap
                await asyncio.sleep(nap)
                delay *= 2

        raise LLMUnavailable(f"{model}: retries exhausted")  # pragma: no cover

    def _parse(self, payload: dict[str, Any], *, model: str, fallback: bool) -> Completion:
        candidates = payload.get("candidates") or []
        if not candidates:
            reason = payload.get("promptFeedback", {}).get("blockReason")
            raise LLMError(f"no candidates returned (blockReason={reason!r})")

        parts = (candidates[0].get("content") or {}).get("parts") or []
        calls = [
            ToolCall(name=p["functionCall"]["name"], args=p["functionCall"].get("args") or {})
            for p in parts
            if "functionCall" in p
        ]
        text = "".join(p.get("text", "") for p in parts if "text" in p)
        return Completion(
            calls=calls,
            text=text,
            model=model,
            served_by_fallback=fallback,
            raw_parts=parts,
        )


def tool_specs_to_json(tools: list[ToolSpec]) -> str:
    """Convenience for evidence: the exact tool surface offered to the model."""
    return json.dumps(
        [{"name": t.name, "description": t.description, "parameters": t.parameters} for t in tools],
        indent=2,
    )
