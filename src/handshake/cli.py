"""Command line entry points.

    handshake discover --goal "..." --url http://127.0.0.1:8800/login

Replay lands here in Phase 5.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import typer
from dotenv import load_dotenv

from handshake.discovery.loop import DiscoveryLimits, DiscoveryRun
from handshake.evidence.recorder import RunRecorder, new_run_id
from handshake.llm.gemini import GeminiClient
from handshake.policy.engine import PolicyEngine, default_policy
from handshake.surface.playwright_surface import PlaywrightWebSurface

load_dotenv()
app = typer.Typer(add_completion=False, help="Record-once / replay-many computer use.")


@app.command()
def discover(
    goal: str = typer.Option(..., "--goal", help="Natural-language goal."),
    url: str = typer.Option("http://127.0.0.1:8800/login", "--url", help="Entry point."),
    headless: bool = typer.Option(True, "--headless/--headed"),
    max_steps: int = typer.Option(24, "--max-steps"),
) -> None:
    """Run an LLM-driven discovery run and record the trace to /evidence/."""
    trace = asyncio.run(_discover(goal=goal, url=url, headless=headless, max_steps=max_steps))

    typer.echo("")
    typer.secho(f"status : {trace.status.value}", bold=True)
    typer.echo(f"model  : {trace.model}")
    typer.echo(f"steps  : {len(trace.steps)} ({len(trace.successful_steps())} succeeded)")
    if trace.outputs:
        typer.echo(f"outputs: {json.dumps(trace.outputs)}")
    if trace.summary:
        typer.echo(f"summary: {trace.summary}")
    typer.echo(f"evidence: evidence/{trace.run_id}/")
    raise typer.Exit(0 if trace.succeeded else 1)


async def _discover(*, goal: str, url: str, headless: bool, max_steps: int):
    run_id = new_run_id("discovery")
    recorder = RunRecorder(run_id=run_id, kind="discovery")
    surface = await PlaywrightWebSurface.launch(headless=headless)
    try:
        run = DiscoveryRun(
            surface=surface,
            llm=GeminiClient(),
            policy=PolicyEngine(default_policy(url)),
            recorder=recorder,
            limits=DiscoveryLimits(max_steps=max_steps),
        )
        trace = await run.run(goal=goal, target_url=url)
        recorder.artifact_json(trace.to_json(), "trace.json")
        return trace
    finally:
        recorder.close()
        await surface.close()


@app.command("show-evidence")
def show_evidence(run_id: str = typer.Argument(..., help="e.g. discovery-20260814-120000")) -> None:
    """Print a run's structured log."""
    path = Path("evidence") / run_id / "run.jsonl"
    if not path.exists():
        typer.secho(f"no evidence at {path}", fg=typer.colors.RED)
        raise typer.Exit(1)
    for line in path.read_text(encoding="utf-8").splitlines():
        record = json.loads(line)
        typer.echo(f"{record.pop('event'):<22} {json.dumps(record, default=str)[:180]}")


if __name__ == "__main__":
    app()
