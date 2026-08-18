"""Command line entry points.

    handshake discover --goal "..." --url http://127.0.0.1:8800/login

Replay lands here in Phase 5.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import typer
from dotenv import load_dotenv

from handshake.artifact.schema import LifecycleState
from handshake.artifact.store import artifact_path, load_artifact, save_artifact
from handshake.compiler.compile import Compiler
from handshake.discovery.loop import DiscoveryLimits, DiscoveryRun
from handshake.discovery.trace import Trace
from handshake.evidence.recorder import RunRecorder, evidence_dir, evidence_target
from handshake.llm.gemini import GeminiClient
from handshake.policy.archetype import mockbank_safety
from handshake.policy.engine import PolicyEngine, default_policy
from handshake.replay.engine import MissingInput, ReplayEngine, ReplayOptions
from handshake.replay.signatures import mockbank_catalogue
from handshake.surface.playwright_surface import PlaywrightWebSurface

load_dotenv()
app = typer.Typer(add_completion=False, help="Record-once / replay-many computer use.")


@app.command()
def discover(
    goal: str = typer.Option(..., "--goal", help="Natural-language goal."),
    url: str = typer.Option("http://127.0.0.1:8800/login", "--url", help="Entry point."),
    headless: bool = typer.Option(True, "--headless/--headed"),
    max_steps: int = typer.Option(24, "--max-steps"),
    capability_id: str = typer.Option("", "--capability-id", help="e.g. member.savings_balance.read"),
    capability_name: str = typer.Option("", "--capability-name", help="tool name for callers"),
) -> None:
    """Run an LLM-driven discovery run, record it, and compile a capability."""
    trace = asyncio.run(_discover(goal=goal, url=url, headless=headless, max_steps=max_steps))

    typer.echo("")
    typer.secho(f"status : {trace.status.value}", bold=True)
    typer.echo(f"model  : {trace.model}")
    typer.echo(f"steps  : {len(trace.steps)} ({len(trace.successful_steps())} succeeded)")
    if trace.outputs:
        typer.echo(f"outputs: {json.dumps(trace.outputs)}")
    if trace.summary:
        typer.echo(f"summary: {trace.summary}")
    typer.echo(f"evidence: {evidence_dir(trace.run_id)}/")

    if not trace.succeeded:
        raise typer.Exit(1)

    result = Compiler().compile(
        trace,
        capability_id=capability_id or "capability.recorded",
        name=capability_name or "recorded_capability",
        description=goal,
    )
    path = save_artifact(result.artifact)
    typer.echo("")
    typer.secho(f"compiled: {path}", bold=True)
    for note in result.notes:
        typer.echo(f" - {note}")
    raise typer.Exit(0)


async def _discover(*, goal: str, url: str, headless: bool, max_steps: int):
    run_id, root = evidence_target("discovery")
    recorder = RunRecorder(run_id=run_id, kind="discovery", root=root)
    # The goal is free text a human typed and routinely names credentials.
    for token in goal.split():
        if len(token) >= 8 and any(c.isdigit() for c in token) and token.isalnum():
            recorder.register_secrets(token)
    surface = await PlaywrightWebSurface.launch(headless=headless)
    try:
        run = DiscoveryRun(
            surface=surface,
            llm=GeminiClient(),
            policy=PolicyEngine(default_policy(url), mockbank_safety()),
            recorder=recorder,
            limits=DiscoveryLimits(max_steps=max_steps),
        )
        trace = await run.run(goal=goal, target_url=url)
        recorder.artifact_json(trace.to_json(), "trace.json")
        return trace
    finally:
        recorder.close()
        await surface.close()


@app.command()
def recompile(
    run_id: str = typer.Argument(..., help="e.g. discovery-20260814-152857"),
    capability_id: str = typer.Option("capability.recorded", "--capability-id"),
    capability_name: str = typer.Option("recorded_capability", "--capability-name"),
) -> None:
    """Re-compile a capability from a saved trace, without calling any model.

    Compilation is deterministic, so a compiler fix should not cost a fresh
    discovery run. It also makes compiler changes reviewable: re-compile the
    same trace and diff the two artifacts.
    """
    path = evidence_dir(run_id) / "trace.json"
    if not path.exists():
        typer.secho(f"no trace at {path}", fg=typer.colors.RED)
        raise typer.Exit(1)

    trace = Trace.from_json(json.loads(path.read_text(encoding="utf-8")))
    result = Compiler().compile(
        trace,
        capability_id=capability_id,
        name=capability_name,
        description=trace.goal,
    )
    out = save_artifact(result.artifact)
    typer.secho(f"compiled: {out}", bold=True)
    for note in result.notes:
        typer.echo(f" - {note}")


@app.command()
def approve(
    capability: str = typer.Argument(..., help="path to a capability JSON file"),
    by: str = typer.Option(..., "--by", help="who reviewed it"),
    note: str = typer.Option("", "--note"),
) -> None:
    """Mark a reviewed capability as approved.

    Unattended replay is gated on this. A draft recorded minutes ago by a model
    nobody has read should not run on its own against a banking system - section 3.2's
    "reviewable" requirement only means something if something depends on the
    review having happened.
    """
    import time as _time

    artifact = load_artifact(capability)
    artifact.contract.lifecycle.state = LifecycleState.APPROVED
    artifact.contract.lifecycle.approved_by = by
    artifact.contract.lifecycle.approved_at = _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())
    artifact.contract.lifecycle.note = note
    save_artifact(artifact)
    typer.secho(f"approved {artifact.contract.id} by {by}", bold=True)


@app.command()
def replay(
    capability: str = typer.Argument(..., help="path to a capability JSON file"),
    param: list[str] = typer.Option([], "--param", "-p", help="name=value, repeatable"),
    url: str = typer.Option("http://127.0.0.1:8800/login", "--url"),
    tenant: str = typer.Option("", "--tenant", help="tenant id for signature overrides"),
    headless: bool = typer.Option(True, "--headless/--headed"),
    allow_draft: str = typer.Option(
        "", "--allow-draft",
        help="run an unapproved draft under supervision; requires your operator id",
    ),
    supervised: str = typer.Option(
        "", "--supervised",
        help=(
            "authorise irreversible steps for this run; requires your operator id. "
            "Without it, an irreversible step escalates instead of executing."
        ),
    ),
) -> None:
    """Replay a capability deterministically. No model is called."""
    inputs = dict(p.split("=", 1) for p in param)
    if supervised:
        # The "require confirmation" arm of section 3.4. An irreversible step runs only
        # with a named human accountable for it - an anonymous flag would be
        # indistinguishable from having no gate.
        typer.secho(
            f"irreversible steps authorised for this run by {supervised!r}",
            fg=typer.colors.MAGENTA,
        )
    if allow_draft:
        # Naming the supervisor is the whole point of the flag. An anonymous
        # override is indistinguishable from no gate at all, and this one would
        # otherwise be trivially reachable from a scheduler.
        typer.secho(
            f"running an unapproved draft under supervision by {allow_draft!r}",
            fg=typer.colors.YELLOW,
        )
    try:
        result = asyncio.run(
            _replay(
                capability=capability,
                inputs=inputs,
                url=url,
                tenant=tenant or None,
                headless=headless,
                allow_draft=allow_draft,
                supervised=supervised,
            )
        )
    except MissingInput as exc:
        # Rejected at the boundary, before anything was touched. This is a
        # correct outcome, not a crash: failing here means the screen is in a
        # known state, whereas failing at step four does not.
        typer.secho(f"REJECTED - {exc}", fg=typer.colors.YELLOW, bold=True)
        raise typer.Exit(3) from None
    except PermissionError as exc:
        typer.secho(f"BLOCKED - {exc}", fg=typer.colors.MAGENTA, bold=True)
        raise typer.Exit(4) from None

    typer.echo("")
    colour = {
        "success": typer.colors.GREEN,
        "business_outcome": typer.colors.YELLOW,
        "failure": typer.colors.RED,
        "escalated": typer.colors.MAGENTA,
    }[result.kind.value]
    typer.secho(result.summary(), fg=colour, bold=True)
    for step in result.steps:
        mark = "ok " if step.ok else "FAIL"
        extra = f" via {step.resolved_by} ({step.strategy_agreement} strategies agreed)" if step.resolved_by else ""
        typer.echo(f"  {mark} {step.step_id} {step.action:<7} {step.target[:34]:<34}{extra}")
        if not step.ok:
            typer.echo(f"       expected: {step.expected}")
            typer.echo(f"       observed: {step.observed}")
    for recovery in result.recoveries:
        typer.echo(f"  ~ recovered {recovery.kind.value} at {recovery.step_id}: {recovery.detail}")
    for drift in result.drift_signals:
        typer.secho(f"  ! drift {drift}", fg=typer.colors.YELLOW)
    if result.outputs:
        typer.echo("")
        for name, value in result.outputs.items():
            typer.echo(f"  {name} = {value}")
    typer.echo(f"\nevidence: {evidence_dir(result.run_id)}/")
    raise typer.Exit(0 if result.ok else 2)


async def _replay(*, capability, inputs, url, tenant, headless, allow_draft, supervised=""):
    artifact = load_artifact(capability)
    run_id, root = evidence_target("replay")
    recorder = RunRecorder(run_id=run_id, kind="replay", root=root)
    secrets = {"operator_id": "jsmith", "password": "demo1234"}
    recorder.register_secrets(*secrets.values())
    surface = await PlaywrightWebSurface.launch(headless=headless)
    try:
        policy = default_policy(url)
        policy.allow_risky_without_human = bool(supervised)
        engine = ReplayEngine(
            surface=surface,
            policy=PolicyEngine(policy, mockbank_safety(tenant)),
            recorder=recorder,
            signatures=mockbank_catalogue(tenant),
            options=ReplayOptions(require_approval=not allow_draft),
            supervisor=supervised or allow_draft or None,
        )
        return await engine.run(
            artifact,
            inputs,
            entry_url=url,
            # Demo credentials for the mock app. In production these come from a
            # secret manager keyed by `secret_ref`; they are never in the repo,
            # never in the artifact, and never in evidence.
            secrets=secrets,
        )
    finally:
        recorder.close()
        await surface.close()


@app.command("handoff-demo")
def handoff_demo(
    capability: str = typer.Argument("capabilities/mockbank-core/member.savings_balance.read.json"),
    url: str = typer.Option("http://127.0.0.1:8800/login", "--url"),
    port: int = typer.Option(8801, "--port"),
) -> None:
    """Drive a replay into an escalation, then serve the operator console.

    The session stays alive and frozen, waiting for a person. Open the printed
    URL, take control of that same browser, act, and hand back.
    """
    asyncio.run(_handoff_demo(capability=capability, url=url, port=port))


async def _handoff_demo(*, capability: str, url: str, port: int) -> None:
    import uvicorn

    from handshake.session.console import make_console
    from handshake.session.interventions import INTERVENTIONS, InterventionReason
    from handshake.session.registry import REGISTRY

    artifact = load_artifact(capability)
    # Mark the sign-on as state-changing, as a "post transaction" step would be.
    # Recovery is then forbidden from replaying it, so an expiry escalates.
    artifact.body.steps[2].risk = "elevated"

    handoff_id, handoff_root = evidence_target("handoff")
    recorder = RunRecorder(run_id=handoff_id, kind="replay", root=handoff_root)
    secrets = {"operator_id": "jsmith", "password": "demo1234"}
    recorder.register_secrets(*secrets.values())
    surface = await PlaywrightWebSurface.launch(headless=True)

    session = REGISTRY.create(
        surface,
        capability_id=artifact.contract.id,
        run_id=recorder.run_id,
        goal=artifact.contract.description,
    )

    async with httpx.AsyncClient() as client:
        await client.post(f"{url.rsplit('/', 1)[0]}/_admin/fault/clear")
        await client.post(f"{url.rsplit('/', 1)[0]}/_admin/fault?expire_session=true")

    engine = ReplayEngine(
        surface=surface,
        policy=PolicyEngine(default_policy(url)),
        recorder=recorder,
        signatures=mockbank_catalogue(),
        options=ReplayOptions(require_approval=False),
    )
    result = await engine.run(artifact, {"member_number": "12345"}, entry_url=url, secrets=secrets)

    if result.kind.value != "escalated":
        typer.secho(f"expected an escalation, got {result.kind.value}", fg=typer.colors.RED)
        await surface.close()
        raise typer.Exit(1)

    observation = await surface.observe(screenshot=False)
    session.request_takeover(result.escalation_reason)
    intervention = INTERVENTIONS.raise_request(
        session_id=session.id,
        reason=InterventionReason.UNSAFE_RECOVERY,
        summary=result.escalation_reason,
        capability_id=artifact.contract.id,
        goal=artifact.contract.description,
        step_id=result.steps[-1].step_id if result.steps else "",
        expected=result.steps[-1].expected if result.steps else "",
        observed=result.steps[-1].observed if result.steps else "",
        screen={
            "url": observation.url,
            "controls": [n.describe() for n in observation.interactive()][:20],
        },
    )

    typer.echo("")
    typer.secho("ESCALATED - a human is needed.", fg=typer.colors.MAGENTA, bold=True)
    typer.echo(f"  reason      : {result.escalation_reason}")
    typer.echo(f"  session     : {session.id} (owner={session.owner.value}, still live)")
    typer.echo(f"  intervention: {intervention.id}")
    typer.echo("")
    typer.secho(f"  Take control:  http://127.0.0.1:{port}/operator", bold=True)
    typer.echo("")
    typer.echo("  You will be driving the SAME browser the automation was using.")
    typer.echo("  Ctrl-C to stop.")

    config = uvicorn.Config(make_console(), host="127.0.0.1", port=port, log_level="warning")
    try:
        await uvicorn.Server(config).serve()
    finally:
        session.close("demo ended")
        recorder.close()
        await surface.close()


@app.command()
def serve(
    port: int = typer.Option(8802, "--port"),
) -> None:
    """Serve saved capabilities as a catalog an AI agent can discover and call."""
    import uvicorn

    from handshake.catalog.api import discover_capabilities, make_catalog

    found = discover_capabilities()
    typer.secho(f"{len(found)} capabilit{'y' if len(found) == 1 else 'ies'}:", bold=True)
    for artifact in found.values():
        c = artifact.contract
        state = "callable" if c.lifecycle.state.value == "approved" else "draft (not callable)"
        typer.echo(f"  {c.name:<28} {c.side_effects.value:<13} {state}")
    typer.echo("")
    typer.secho(f"  GET  http://127.0.0.1:{port}/capabilities", bold=True)
    typer.echo(f"  POST http://127.0.0.1:{port}/capabilities/{{id}}/invoke")
    uvicorn.run(make_catalog(), host="127.0.0.1", port=port, log_level="warning")


@app.command("show-evidence")
def show_evidence(run_id: str = typer.Argument(..., help="e.g. discovery-20260814-120000")) -> None:
    """Print a run's structured log."""
    path = evidence_dir(run_id) / "run.jsonl"
    if not path.exists():
        typer.secho(f"no evidence at {path}", fg=typer.colors.RED)
        raise typer.Exit(1)
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        typer.echo(f"{record.pop('event'):<22} {json.dumps(record, default=str)[:180]}")


if __name__ == "__main__":
    app()
