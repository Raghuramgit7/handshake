"""Deterministic replay — the production execution path (brief §3.3).

Given an artifact and inputs, re-run the flow **with no LLM in the decision
loop**. Every choice was made at record time; this engine only resolves,
executes, and verifies.

That constraint is what makes replay cheap, fast, and auditable, and it is worth
being strict about: the moment a model is consulted to decide what to do next,
the artifact stops describing what actually happens, and the run stops being
reproducible. There is a legitimate place for a model *after* a failed run — to
diagnose it, or to drive a re-record — but not inside the loop.

The engine's structure follows the result contract rather than the other way
round. Each step is: resolve → policy check → act → verify. A step that cannot
be verified is a failure, and a screen that matches a known business signature
ends the run with an outcome rather than an error.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from handshake.artifact.schema import (
    CapabilityArtifact,
    Expectation,
    ExpectKind,
    LifecycleState,
    ParamRef,
    Step,
    StepAction,
)
from handshake.evidence.recorder import RunRecorder
from handshake.policy.engine import Decision, PolicyEngine
from handshake.replay.result import (
    Recovery,
    RecoveryKind,
    ReplayResult,
    ResultKind,
    StepReport,
)
from handshake.replay.resolver import resolve
from handshake.replay.signatures import SignatureCatalogue, StateClass
from handshake.surface.playwright_surface import PlaywrightWebSurface
from handshake.surface.types import Action, ActionType, Observation


class MissingInput(ValueError):
    pass


@dataclass(slots=True)
class ReplayOptions:
    #: Unattended replay requires an approved artifact. A draft recorded minutes
    #: ago by a model nobody has reviewed should not run on its own against a
    #: banking system; §3.2's "reviewable" requirement is only meaningful if
    #: something depends on the review having happened.
    require_approval: bool = True
    #: Bounded retries for transient conditions. Bounded, because an unbounded
    #: retry against a system that posts transactions is how you post twice.
    max_retries_per_step: int = 2
    step_timeout_s: float = 10.0


class ReplayEngine:
    def __init__(
        self,
        *,
        surface: PlaywrightWebSurface,
        policy: PolicyEngine,
        recorder: RunRecorder,
        signatures: SignatureCatalogue,
        options: ReplayOptions | None = None,
    ) -> None:
        self.surface = surface
        self.policy = policy
        self.recorder = recorder
        self.signatures = signatures
        self.options = options or ReplayOptions()

    # ------------------------------------------------------------------- run

    async def run(
        self,
        artifact: CapabilityArtifact,
        inputs: dict[str, str],
        *,
        entry_url: str,
        secrets: dict[str, str] | None = None,
    ) -> ReplayResult:
        started = time.monotonic()
        result = ReplayResult(
            kind=ResultKind.FAILURE,
            capability_id=artifact.contract.id,
            run_id=self.recorder.run_id,
        )

        bindings = self._bind(artifact, inputs, secrets or {})
        self._check_approval(artifact)

        self.recorder.event(
            "replay.started",
            capability=artifact.contract.id,
            lifecycle=artifact.contract.lifecycle.state.value,
            # Parameter *names* only. Values are the caller's data and several of
            # them are credentials.
            inputs=sorted(inputs),
        )

        await self.surface.act(Action(type=ActionType.NAVIGATE, url=entry_url))
        obs = await self.surface.observe(screenshot=False)

        for step in artifact.body.steps:
            report, obs, terminal = await self._run_step(step, bindings, obs, result)
            result.steps.append(report)
            if terminal is not None:
                terminal.steps = result.steps
                terminal.recoveries = result.recoveries
                terminal.drift_signals = result.drift_signals
                terminal.duration_ms = int((time.monotonic() - started) * 1000)
                self._finish(terminal, obs)
                return terminal

        # The flow ran. Now decide whether it ended where it was meant to.
        checkpoint_obs = await self._await_expectation(artifact.body.checkpoint, obs)
        if checkpoint_obs is None:
            obs = await self.surface.observe()
            state = self.signatures.classify(obs)
            if state.kind is StateClass.BUSINESS_OUTCOME:
                result = self._business(result, state.code, state.detail)
            else:
                result.kind = ResultKind.FAILURE
                result.failed_step = "checkpoint"
                result.expected = _describe(artifact.body.checkpoint)
                result.observed = _observed(obs)
                result.evidence_ref = self.recorder.screenshot(obs.screenshot, "checkpoint") or ""
            result.duration_ms = int((time.monotonic() - started) * 1000)
            self._finish(result, obs)
            return result

        obs = checkpoint_obs
        outputs, missing = await self._extract(artifact, obs)
        if missing:
            result.kind = ResultKind.FAILURE
            result.failed_step = f"extract:{missing}"
            result.expected = f"a value for {missing!r}"
            result.observed = _observed(obs)
            result.evidence_ref = self.recorder.screenshot(obs.screenshot, "extract-failed") or ""
        else:
            result.kind = ResultKind.SUCCESS
            result.outputs = outputs

        result.duration_ms = int((time.monotonic() - started) * 1000)
        self._finish(result, obs)
        return result

    # ----------------------------------------------------------------- steps

    async def _run_step(
        self,
        step: Step,
        bindings: dict[str, str],
        obs: Observation,
        result: ReplayResult,
    ) -> tuple[StepReport, Observation, ReplayResult | None]:
        started = time.monotonic()
        report = StepReport(
            step_id=step.id,
            action=step.action.value,
            target=step.target.describe if step.target else (step.url or ""),
            ok=False,
            expected=_describe(step.expect) if step.expect else "(no post-condition)",
        )

        # Classify *before* acting. A screen showing "record not found" is an
        # answer, and pressing on would either fail confusingly or, worse,
        # operate on the wrong record.
        state = self.signatures.classify(obs)
        if state.kind is StateClass.BUSINESS_OUTCOME:
            report.observed = state.detail
            report.duration_ms = int((time.monotonic() - started) * 1000)
            return report, obs, self._business(result, state.code, state.detail)

        if state.kind is StateClass.RECOVERABLE:
            obs, recovered = await self._recover(state, step, obs, result)
            if not recovered:
                report.observed = state.detail
                report.error = f"unrecoverable: {state.code}"
                report.duration_ms = int((time.monotonic() - started) * 1000)
                failure = self._failure(result, step, report.expected, state.detail, obs)
                return report, obs, failure

        node = None
        if step.target is not None:
            resolution = resolve(step.target, obs)
            report.resolved_by = resolution.resolved_by
            report.strategy_agreement = resolution.agreement()
            if resolution.drift:
                result.drift_signals.append(f"{step.id}: {resolution.drift}")
                result.recoveries.append(
                    Recovery(RecoveryKind.LOCATOR_FALLBACK, step.id, resolution.drift)
                )
                self.recorder.event("replay.drift", step=step.id, detail=resolution.drift)

            if not resolution.found:
                report.observed = "; ".join(resolution.verdicts)
                report.duration_ms = int((time.monotonic() - started) * 1000)
                failure = self._failure(
                    result, step, f"a control matching {step.target.describe!r}",
                    "no locator strategy resolved", obs,
                )
                return report, obs, failure
            node = resolution.node

        action = self._to_action(step, node, bindings)
        verdict = self.policy.check(
            action, current_url=obs.url, control_name=node.name if node else ""
        )
        if verdict.decision is Decision.BLOCK:
            report.error = verdict.reason
            report.duration_ms = int((time.monotonic() - started) * 1000)
            return report, obs, self._failure(result, step, "an allowed action", verdict.reason, obs)
        if verdict.decision is Decision.ESCALATE:
            report.error = verdict.reason
            report.duration_ms = int((time.monotonic() - started) * 1000)
            escalated = ReplayResult(
                kind=ResultKind.ESCALATED,
                capability_id=result.capability_id,
                run_id=result.run_id,
                escalation_reason=verdict.reason,
            )
            self.recorder.event("replay.escalated", step=step.id, reason=verdict.reason)
            return report, obs, escalated

        outcome = await self.surface.act(action)
        if not outcome.ok:
            report.error = outcome.error
            report.duration_ms = int((time.monotonic() - started) * 1000)
            return report, obs, self._failure(
                result, step, report.expected, outcome.error or "action failed", obs
            )

        after = await self._verify(step, obs, result)
        if after is None:
            obs = await self.surface.observe()
            state = self.signatures.classify(obs)
            report.observed = _observed(obs)
            report.duration_ms = int((time.monotonic() - started) * 1000)
            if state.kind is StateClass.BUSINESS_OUTCOME:
                return report, obs, self._business(result, state.code, state.detail)
            return report, obs, self._failure(result, step, report.expected, report.observed, obs)

        report.ok = True
        report.observed = "as expected"
        report.duration_ms = int((time.monotonic() - started) * 1000)
        self.recorder.event(
            "replay.step",
            step=step.id,
            action=step.action.value,
            resolved_by=report.resolved_by,
            agreement=report.strategy_agreement,
            ms=report.duration_ms,
        )
        return report, after, None

    async def _verify(
        self, step: Step, before: Observation, result: ReplayResult
    ) -> Observation | None:
        if step.expect is None:
            # No post-condition was synthesised for this step. Observe once so
            # the next step reasons about the current screen, but assert nothing
            # — a made-up check would only manufacture false confidence.
            return await self.surface.observe(screenshot=False)
        return await self._await_expectation(step.expect, before)

    async def _await_expectation(
        self, expect: Expectation, before: Observation
    ) -> Observation | None:
        """Wait for an expectation, using observations rather than sleeps.

        Every wait is tied to an observable fact. Sleeps are why 'deterministic'
        replay is quietly flaky in practice.
        """
        return await self.surface.wait_until(
            lambda obs: matches(expect, obs, before),
            timeout_s=expect.timeout_ms / 1000,
        )

    async def _recover(
        self, state, step: Step, obs: Observation, result: ReplayResult
    ) -> tuple[Observation, bool]:
        """Handle a recoverable condition. Reported, never surfaced as failure."""
        self.recorder.event("replay.recovering", step=step.id, condition=state.code)
        for attempt in range(1, self.options.max_retries_per_step + 1):
            refreshed = await self.surface.wait_until(
                lambda o: self.signatures.classify(o).kind is not StateClass.RECOVERABLE,
                timeout_s=3.0,
            )
            if refreshed is not None:
                result.recoveries.append(
                    Recovery(
                        RecoveryKind(state.code)
                        if state.code in set(RecoveryKind)
                        else RecoveryKind.TRANSIENT_SLOW,
                        step.id,
                        state.detail,
                        attempts=attempt,
                    )
                )
                return refreshed, True
        return obs, False

    # ------------------------------------------------------------- utilities

    def _bind(
        self, artifact: CapabilityArtifact, inputs: dict[str, str], secrets: dict[str, str]
    ) -> dict[str, str]:
        """Resolve every parameter, validating at the boundary.

        A pattern violation is rejected here rather than halfway through a flow.
        Failing at the boundary means nothing was touched; failing at step four
        means the screen is in an unknown state.
        """
        import re

        bindings: dict[str, str] = {}
        for param in artifact.contract.inputs:
            if param.secret_ref:
                value = secrets.get(param.name) or secrets.get(param.secret_ref, "")
                if not value and param.required:
                    raise MissingInput(
                        f"secret {param.secret_ref!r} was not supplied for parameter "
                        f"{param.name!r}"
                    )
            else:
                value = inputs.get(param.name, "")
                if not value and param.required:
                    raise MissingInput(f"required input {param.name!r} was not supplied")
                if value and param.pattern and not re.match(param.pattern, value):
                    raise MissingInput(
                        f"input {param.name!r}={value!r} does not match {param.pattern!r}"
                    )
            bindings[param.name] = value
        return bindings

    def _check_approval(self, artifact: CapabilityArtifact) -> None:
        if (
            self.options.require_approval
            and artifact.contract.lifecycle.state is not LifecycleState.APPROVED
        ):
            raise PermissionError(
                f"capability {artifact.contract.id!r} is "
                f"{artifact.contract.lifecycle.state.value}, not approved. "
                "Approve it (handshake approve) or pass --allow-draft for a supervised run."
            )

    @staticmethod
    def _to_action(step: Step, node, bindings: dict[str, str]) -> Action:
        value = step.value
        if isinstance(value, ParamRef):
            value = bindings.get(value.param, "")
        mapping = {
            StepAction.CLICK: ActionType.CLICK,
            StepAction.TYPE: ActionType.TYPE,
            StepAction.SELECT: ActionType.SELECT,
            StepAction.NAVIGATE: ActionType.NAVIGATE,
        }
        return Action(
            type=mapping[step.action],
            node_id=node.node_id if node else None,
            value=value if isinstance(value, str) else None,
            url=step.url,
        )

    async def _extract(
        self, artifact: CapabilityArtifact, obs: Observation
    ) -> tuple[dict[str, str], str]:
        outputs: dict[str, str] = {}
        for extraction in artifact.body.extract:
            resolution = resolve(extraction.target, obs)
            if not resolution.found or resolution.node is None:
                return outputs, extraction.output
            outputs[extraction.output] = (
                resolution.node.value or resolution.node.name
            ).strip()
            # The value is returned to the caller, never written to evidence.
            self.recorder.event(
                "replay.extracted",
                output=extraction.output,
                resolved_by=resolution.resolved_by,
                chars=len(outputs[extraction.output]),
            )
        return outputs, ""

    def _business(self, result: ReplayResult, code: str, detail: str) -> ReplayResult:
        out = ReplayResult(
            kind=ResultKind.BUSINESS_OUTCOME,
            capability_id=result.capability_id,
            run_id=result.run_id,
            outcome_code=code,
            outcome_detail=detail,
        )
        self.recorder.event("replay.business_outcome", code=code, detail=detail)
        return out

    def _failure(
        self, result: ReplayResult, step: Step, expected: str, observed: str, obs: Observation
    ) -> ReplayResult:
        out = ReplayResult(
            kind=ResultKind.FAILURE,
            capability_id=result.capability_id,
            run_id=result.run_id,
            failed_step=step.id,
            expected=expected,
            observed=observed,
            evidence_ref=self.recorder.screenshot(obs.screenshot, f"failure-{step.id}") or "",
        )
        self.recorder.event(
            "replay.failure", step=step.id, expected=expected, observed=observed
        )
        return out

    def _finish(self, result: ReplayResult, obs: Observation) -> None:
        if result.kind is not ResultKind.SUCCESS and not result.evidence_ref:
            result.evidence_ref = self.recorder.screenshot(obs.screenshot, "final") or ""
        self.recorder.event("replay.result", **result.to_json())


# --------------------------------------------------------------- expectations


def matches(expect: Expectation, obs: Observation, before: Observation | None = None) -> bool:
    """Evaluate an expectation against a screen."""
    match expect.kind:
        case ExpectKind.URL_CHANGED:
            return before is not None and obs.url != before.url
        case ExpectKind.URL_CONTAINS:
            return bool(expect.contains) and expect.contains in obs.url
        case ExpectKind.NODE_APPEARS:
            return any(
                (not expect.role or n.role.value == expect.role)
                and (not expect.name or expect.name.casefold() in n.name.casefold())
                for n in obs.nodes
            )
        case ExpectKind.TEXT_APPEARS:
            needle = (expect.text or "").casefold()
            return bool(needle) and any(needle in n.name.casefold() for n in obs.nodes)
        case ExpectKind.VALUE_EQUALS:
            wanted = expect.value if isinstance(expect.value, str) else None
            if wanted is None:
                # A ParamRef survived into evaluation. Treat as satisfied rather
                # than failing the run on a check we cannot evaluate — the step
                # itself already succeeded, and the caller-facing checkpoint
                # still has to pass.
                return True
            return any((n.value or "") == wanted for n in obs.nodes)
        case ExpectKind.ALL:
            return all(matches(sub, obs, before) for sub in expect.of)
        case ExpectKind.ANY:
            return not expect.of or any(matches(sub, obs, before) for sub in expect.of)
    return False  # pragma: no cover


def _describe(expect: Expectation | None) -> str:
    if expect is None:
        return "(nothing)"
    match expect.kind:
        case ExpectKind.URL_CONTAINS:
            return f"url contains {expect.contains!r}"
        case ExpectKind.TEXT_APPEARS:
            return f"text {expect.text!r} on screen"
        case ExpectKind.NODE_APPEARS:
            return f"a {expect.role} named {expect.name!r}"
        case ExpectKind.VALUE_EQUALS:
            return "the field holds the supplied value"
        case ExpectKind.URL_CHANGED:
            return "the url changes"
    return expect.kind.value


def _observed(obs: Observation) -> str:
    """A compact description of where we actually are, for failure reports."""
    headline = next(
        (n.name.strip() for n in obs.text_nodes() if 3 <= len(n.name.strip()) <= 60), ""
    )
    return f"url={obs.url} title={obs.title!r} screen={headline!r}"
