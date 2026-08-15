"""End-to-end replay against the live app, including injected runtime faults.

Brief §1 names the hard problem: *"a capability that only works on the happy
path is not useful in production"*. These tests are the answer to that — they
drive a real browser against a real server and interrupt it deliberately.

Slower than the unit tests, and worth it: every property here was broken at some
point during development in a way no unit test would have caught, because each
failure came from the interaction between the app's timing, the accessibility
tree, and the recovery logic.
"""

from __future__ import annotations

import httpx
import pytest

from handshake.artifact.store import load_artifact
from handshake.evidence.recorder import RunRecorder, new_run_id
from handshake.policy.engine import PolicyEngine, default_policy
from handshake.replay.engine import ReplayEngine, ReplayOptions
from handshake.replay.result import ResultKind
from handshake.replay.signatures import mockbank_catalogue
from handshake.surface.playwright_surface import PlaywrightWebSurface

pytestmark = pytest.mark.asyncio

CAPABILITY = "capabilities/mockbank-core/member.savings_balance.read.json"


@pytest.fixture
def artifact():
    return load_artifact(CAPABILITY)


@pytest.fixture
def faults(live_app):
    def arm(query: str = "") -> None:
        httpx.post(f"{live_app}/_admin/fault/clear")
        if query:
            httpx.post(f"{live_app}/_admin/fault?{query}")

    arm()
    yield arm
    arm()


async def run_replay(artifact, live_app, inputs, *, tmp_path):
    recorder = RunRecorder(run_id=new_run_id("test"), kind="replay", root=tmp_path)
    surface = await PlaywrightWebSurface.launch(headless=True)
    try:
        engine = ReplayEngine(
            surface=surface,
            policy=PolicyEngine(default_policy(live_app)),
            recorder=recorder,
            signatures=mockbank_catalogue(),
            options=ReplayOptions(require_approval=False),
        )
        return await engine.run(
            artifact,
            inputs,
            entry_url=f"{live_app}/login",
            secrets={"operator_id": "jsmith", "password": "demo1234"},
        )
    finally:
        recorder.close()
        await surface.close()


# ------------------------------------------------------------- happy path


async def test_replay_succeeds_and_returns_the_declared_output(artifact, live_app, faults, tmp_path):
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)
    assert result.kind is ResultKind.SUCCESS
    assert result.outputs["savings_balance"] == "$4,823.19"


async def test_every_step_resolves_without_falling_back(artifact, live_app, faults, tmp_path):
    """On an unmodified screen the primary strategy should always win. A
    fallback here would mean the recorded locators are weaker than they look."""
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)
    assert result.kind is ResultKind.SUCCESS
    assert not result.drift_signals


# --------------------------------------------------------- business outcomes


async def test_missing_member_is_a_business_outcome(artifact, live_app, faults, tmp_path):
    result = await run_replay(artifact, live_app, {"member_number": "99999"}, tmp_path=tmp_path)
    assert result.kind is ResultKind.BUSINESS_OUTCOME
    assert result.outcome_code == "MEMBER_NOT_FOUND"
    assert not result.ok  # ran correctly, did not produce what was asked for


async def test_restricted_member_is_a_business_outcome(artifact, live_app, faults, tmp_path):
    result = await run_replay(artifact, live_app, {"member_number": "34567"}, tmp_path=tmp_path)
    assert result.kind is ResultKind.BUSINESS_OUTCOME
    assert result.outcome_code == "PERMISSION_DENIED"


# ------------------------------------------------------- runtime conditions


async def test_replay_recovers_from_a_session_expiring_mid_flow(
    artifact, live_app, faults, tmp_path
):
    """The most common real interruption in back-office automation."""
    faults("expire_session=true")
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)

    assert result.kind is ResultKind.SUCCESS
    assert any(r.kind.value == "session_expired" for r in result.recoveries)


async def test_replay_dismisses_an_unexpected_interstitial(artifact, live_app, faults, tmp_path):
    faults("interstitial=true")
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)

    assert result.kind is ResultKind.SUCCESS
    assert any(r.kind.value == "interstitial_dismissed" for r in result.recoveries)


async def test_replay_retries_a_transient_service_error(artifact, live_app, faults, tmp_path):
    faults("transient=true")
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)
    assert result.kind is ResultKind.SUCCESS


async def test_replay_tolerates_a_slow_screen_without_sleeping(
    artifact, live_app, faults, tmp_path
):
    """Waits are tied to observations, so a slow page is absorbed rather than
    producing a flaky failure."""
    faults("slow_ms=3000")
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)
    assert result.kind is ResultKind.SUCCESS


async def test_an_application_fault_is_a_hard_failure_not_a_retry(
    artifact, live_app, faults, tmp_path
):
    """Retrying an app fault produces the same fault more slowly."""
    faults("app_error=true")
    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)

    assert result.kind is ResultKind.FAILURE
    assert "APP_ERROR" in result.observed
    assert result.failed_step  # names the step, per §3.3


# ------------------------------------------------------------------ safety


async def test_recovery_refuses_to_replay_a_state_changing_step(
    artifact, live_app, faults, tmp_path
):
    """The worst outcome this system can produce is a flow that half-completes
    a money movement and then completes the second half again on recovery. So
    recovery may only re-run idempotent steps; anything else escalates."""
    artifact.body.steps[2].risk = "elevated"
    faults("expire_session=true")

    result = await run_replay(artifact, live_app, {"member_number": "12345"}, tmp_path=tmp_path)

    assert result.kind is ResultKind.ESCALATED
    assert "state-changing" in result.escalation_reason


async def test_a_bad_input_is_rejected_before_anything_is_touched(
    artifact, live_app, faults, tmp_path
):
    """Failing at the boundary means the screen is in a known state; failing at
    step four does not."""
    from handshake.replay.engine import MissingInput

    with pytest.raises(MissingInput, match="does not match"):
        await run_replay(artifact, live_app, {"member_number": "abc"}, tmp_path=tmp_path)


async def test_an_unapproved_capability_cannot_run_unattended(artifact, live_app, tmp_path):
    from handshake.artifact.schema import LifecycleState

    artifact.contract.lifecycle.state = LifecycleState.DRAFT
    recorder = RunRecorder(run_id=new_run_id("test"), kind="replay", root=tmp_path)
    surface = await PlaywrightWebSurface.launch(headless=True)
    try:
        engine = ReplayEngine(
            surface=surface,
            policy=PolicyEngine(default_policy(live_app)),
            recorder=recorder,
            signatures=mockbank_catalogue(),
            options=ReplayOptions(require_approval=True),
        )
        with pytest.raises(PermissionError, match="not approved"):
            await engine.run(
                artifact, {"member_number": "12345"}, entry_url=f"{live_app}/login"
            )
    finally:
        recorder.close()
        await surface.close()
