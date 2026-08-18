"""The agent-facing capability catalog (brief section 8, stretch goal).

The brief's through-line is that an artifact is *"a capability an AI agent can
call"*. This is where that stops being a claim: saved artifacts are exposed as a
catalog of callable tools, discoverable by name, invocable with typed arguments.

It is small because the artifact schema already did the work. The contract half
of an artifact **is** a function-calling tool definition - `Contract.tool_schema()`
renders it with no transformation - which is the payoff of splitting contract
from body in the first place. If that split had not been made, this endpoint
would need to invent a projection and keep it in sync.

Three rules the catalog enforces, none of which are cosmetic:

**Only approved capabilities are callable.** A draft is *listed* - an agent
should be able to see that a capability exists and is pending review - but
invoking one returns `409`. A model choosing tools from a catalog has no way to
judge whether a recording was ever read by a human; the catalog does.

**Callers never supply credentials.** `tool_schema()` omits every input with a
`secret_ref`, and the invoke endpoint refuses to accept one even if offered. An
agent asks for "member 12345", not for an operator's password.

**Irreversible capabilities are not callable unattended.** They appear in the
catalog with their `side_effects` visible, and invoking one without a named
supervisor returns `423 Locked` rather than escalating silently - an HTTP caller
has no session to hand to a human, so the honest answer is to refuse and say
what would unblock it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Body, FastAPI, HTTPException
from pydantic import BaseModel, Field

from handshake.artifact.schema import CapabilityArtifact, LifecycleState, SideEffects
from handshake.artifact.store import CAPABILITY_ROOT, load_artifact

router = APIRouter()


def discover_capabilities(root: Path | str | None = None) -> dict[str, CapabilityArtifact]:
    """Load every artifact on disk.

    Re-read per request rather than cached: a capability approved a moment ago
    should be callable now, and the cost is a few file reads. Caching here would
    mean an approval needs a restart to take effect - exactly the kind of
    stale-safety-state problem worth avoiding.

    The root is resolved *at call time*, not bound as a default argument. A
    default of ``root=CAPABILITY_ROOT`` freezes the value at import, so
    reconfiguring where capabilities live would silently have no effect - the
    catalog would keep serving from wherever it was first imported.
    """
    root = root if root is not None else CAPABILITY_ROOT
    found: dict[str, CapabilityArtifact] = {}
    for path in sorted(Path(root).rglob("*.json")):
        try:
            artifact = load_artifact(path)
        except Exception:
            continue  # a malformed artifact must not take the catalog down
        found[artifact.contract.id] = artifact
    return found


class InvokeRequest(BaseModel):
    arguments: dict[str, str] = Field(default_factory=dict)
    #: Names the human accountable for an irreversible capability. Absent for
    #: read-only ones.
    supervisor: str | None = None
    entry_url: str = "http://127.0.0.1:8800/login"
    tenant: str | None = None


@router.get("/capabilities")
def list_capabilities() -> dict[str, Any]:
    """The catalog an agent reads to decide what it can do."""
    catalog = []
    for artifact in discover_capabilities().values():
        contract = artifact.contract
        catalog.append(
            {
                "id": contract.id,
                "tool": contract.tool_schema(),
                "side_effects": contract.side_effects.value,
                "callable": contract.lifecycle.state is LifecycleState.APPROVED,
                "lifecycle": contract.lifecycle.state.value,
                "requires_supervisor": contract.side_effects is SideEffects.IRREVERSIBLE,
                "returns": [
                    {"name": o.name, "type": o.type.value} for o in contract.outputs
                ],
                # Declared up front so a caller can branch on an outcome instead
                # of string-matching an error message.
                "business_outcomes": [
                    {"code": b.code, "description": b.description}
                    for b in contract.business_outcomes
                ],
                "provenance": artifact.provenance.method,
            }
        )
    return {"capabilities": catalog}


@router.get("/capabilities/{capability_id}")
def get_capability(capability_id: str) -> dict[str, Any]:
    artifact = discover_capabilities().get(capability_id)
    if artifact is None:
        raise HTTPException(404, f"no capability {capability_id!r}")
    return artifact.model_dump(mode="json", by_alias=True, exclude_none=True)


@router.post("/capabilities/{capability_id}/invoke")
async def invoke(capability_id: str, request: InvokeRequest = Body(...)) -> dict[str, Any]:
    """Run a capability and return its typed result.

    The response is the replay result contract unchanged, so a calling agent
    distinguishes SUCCESS from a BUSINESS_OUTCOME from a FAILURE without parsing
    prose - which is the whole reason that contract has four members rather than
    a boolean.
    """
    import asyncio

    from handshake.evidence.recorder import RunRecorder, evidence_target
    from handshake.policy.archetype import mockbank_safety
    from handshake.policy.engine import PolicyEngine, default_policy
    from handshake.replay.engine import MissingInput, ReplayEngine, ReplayOptions
    from handshake.replay.signatures import mockbank_catalogue
    from handshake.surface.playwright_surface import PlaywrightWebSurface

    artifact = discover_capabilities().get(capability_id)
    if artifact is None:
        raise HTTPException(404, f"no capability {capability_id!r}")

    contract = artifact.contract
    if contract.lifecycle.state is not LifecycleState.APPROVED:
        raise HTTPException(
            409,
            f"{capability_id} is {contract.lifecycle.state.value}, not approved. "
            "A recording no human has reviewed is not callable.",
        )

    offered_secrets = [
        name
        for name in request.arguments
        if (param := artifact.param(name)) is not None and param.secret_ref
    ]
    if offered_secrets:
        raise HTTPException(
            400,
            f"credentials are supplied by the runtime, not by callers: {offered_secrets}",
        )

    supervised = bool(request.supervisor)
    if contract.side_effects is SideEffects.IRREVERSIBLE and not supervised:
        raise HTTPException(
            423,
            f"{capability_id} is irreversible and needs a named supervisor. "
            "Re-invoke with `supervisor` set, or run it from the CLI where a "
            "human can take the session.",
        )

    invoke_id, invoke_root = evidence_target("invoke")
    recorder = RunRecorder(run_id=invoke_id, kind="replay", root=invoke_root)
    secrets = {"operator_id": "jsmith", "password": "demo1234"}
    recorder.register_secrets(*secrets.values())
    surface = await PlaywrightWebSurface.launch(headless=True)
    try:
        policy = default_policy(request.entry_url)
        policy.allow_risky_without_human = supervised
        engine = ReplayEngine(
            surface=surface,
            policy=PolicyEngine(policy, mockbank_safety(request.tenant)),
            recorder=recorder,
            signatures=mockbank_catalogue(request.tenant),
            options=ReplayOptions(require_approval=True),
            supervisor=request.supervisor,
        )
        result = await engine.run(
            artifact, dict(request.arguments), entry_url=request.entry_url, secrets=secrets
        )
    except MissingInput as exc:
        raise HTTPException(422, str(exc)) from None
    finally:
        recorder.close()
        await surface.close()
        await asyncio.sleep(0)

    payload = result.to_json()
    # Outputs go to the caller. Evidence records only that they were produced.
    if result.ok:
        payload["outputs"] = result.outputs
    return payload


def make_catalog() -> FastAPI:
    app = FastAPI(
        title="Handshake Capability Catalog",
        description="Saved capabilities, exposed as tools an AI agent can discover and call.",
    )
    app.include_router(router)
    return app
