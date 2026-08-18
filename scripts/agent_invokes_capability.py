"""An LLM agent discovers a capability and calls it (brief section 8: "show one being invoked").

This is the whole system read backwards. The agent knows nothing about browsers,
locators, or the bank's screens. It reads a catalog of tool definitions, picks
one, and calls it with typed arguments - and something deterministic drives a
legacy UI on its behalf and hands back a typed result.

Nothing here is bespoke: the tool definitions are the artifacts' own `contract`
blocks, rendered with no transformation. That is the payoff of splitting contract
from body in the schema.

Falls back to a scripted caller when no model is available, because the point
being demonstrated is the *catalog contract*, not the model - and the free tier's
quota should not decide whether this can be shown.

    python scripts/agent_invokes_capability.py
"""

from __future__ import annotations

import json
import os
import sys

import httpx

CATALOG = os.environ.get("HANDSHAKE_CATALOG", "http://127.0.0.1:8802")
QUESTION = "What is the current savings balance for member 12345?"


def fetch_catalog() -> list[dict]:
    entries = httpx.get(f"{CATALOG}/capabilities", timeout=30).json()["capabilities"]
    print(f"\nThe agent discovers {len(entries)} capability(ies):\n")
    for entry in entries:
        tool, mark = entry["tool"], "callable" if entry["callable"] else "not callable"
        print(f"  {tool['name']:<28} {entry['side_effects']:<13} {mark}")
        print(f"     args {list(tool['parameters']['properties'])}"
              f"  returns {[o['name'] for o in entry['returns']]}")
    return entries


def choose_with_model(entries: list[dict]) -> tuple[str, dict] | None:
    """Let a real model pick the tool and fill the arguments."""
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        return None

    declarations = [e["tool"] for e in entries if e["callable"]]
    body = {
        "contents": [{"role": "user", "parts": [{"text": QUESTION}]}],
        "tools": [{"functionDeclarations": declarations}],
        "systemInstruction": {
            "parts": [{"text": "Answer using the tools available. Call exactly one."}]
        },
    }
    for model in ("gemini-3.5-flash", "gemini-2.5-flash"):
        try:
            resp = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                params={"key": key}, json=body, timeout=90,
            )
            if resp.status_code != 200:
                continue
            parts = resp.json()["candidates"][0]["content"]["parts"]
            call = next(p["functionCall"] for p in parts if "functionCall" in p)
            print(f"\n  [{model} chose a tool]")
            return call["name"], {k: str(v) for k, v in (call.get("args") or {}).items()}
        except Exception:
            continue
    return None


def choose_without_model(entries: list[dict]) -> tuple[str, dict]:
    """Deterministic stand-in: pick the read-only tool that returns a balance."""
    entry = next(
        e for e in entries
        if e["callable"] and any("balance" in o["name"] for o in e["returns"])
    )
    print("\n  [no model available - using a scripted caller; the contract is the point]")
    return entry["tool"]["name"], {"member_number": "12345"}


def main() -> int:
    entries = fetch_catalog()
    by_name = {e["tool"]["name"]: e for e in entries}

    chosen = choose_with_model(entries) or choose_without_model(entries)
    name, arguments = chosen
    print(f"\n  → calls {name}({json.dumps(arguments)})")

    entry = by_name.get(name)
    if entry is None:
        print(f"  model asked for {name!r}, which is not in the catalog")
        return 1

    result = httpx.post(
        f"{CATALOG}/capabilities/{entry['id']}/invoke",
        json={"arguments": arguments}, timeout=180,
    ).json()

    print(f"\n  ← {result['kind']}")
    # A typed result, so the caller branches instead of parsing prose.
    match result["kind"]:
        case "success":
            for key, value in result.get("outputs", {}).items():
                print(f"      {key} = {value}")
            print(f"\n  The agent can now answer: "
                  f"member 12345's savings balance is "
                  f"{result.get('outputs', {}).get('savings_balance', '?')}.")
        case "business_outcome":
            outcome = result["outcome"]
            print(f"      {outcome['code']}: {outcome['detail']}")
            print("\n  Not an error - a declared outcome the agent can act on.")
        case "failure":
            print(f"      at {result['failure']['step']}: "
                  f"expected {result['failure']['expected']!r}")
        case "escalated":
            print(f"      {result['escalation']['reason']}")

    print(f"\n  evidence: evidence/{result['run_id']}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
