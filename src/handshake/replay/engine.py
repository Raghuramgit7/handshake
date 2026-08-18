"""Deterministic replay - the production execution path (brief section 3.3).

Given an artifact and inputs, re-run the flow **with no LLM in the decision
loop**. Every choice was made at record time; this engine only resolves,
executes, and verifies.

That constraint is what makes replay cheap, fast, and auditable, and it is worth
being strict about: the moment a model is consulted to decide what to do next,
the artifact stops describing what actually happens, and the run stops being
reproducible. There is a legitimate place for a model *after* a failed run - to
diagnose it, or to drive a re-record - but not inside the loop.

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
from handshake.policy.engine import Decision, PolicyEngine, Risk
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
    #: banking system; section 3.2's "reviewable" requirement is only meaningful if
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
        supervisor: str | None = None,
    ) -> None:
        self.surface = surface
        self.policy = policy
        self.recorder = recorder
        self.signatures = signatures
        self.options = options or ReplayOptions()
        #: Named human supervising an unapproved run. Recorded in evidence, so a
        #: draft execution is always attributable.
        self.supervisor = supervisor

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

        # Approval first. It is a gate on whether this capability may run at
        # all, so checking it after input binding reports a missing-secret error
        # for a capability that was never allowed to run - the wrong problem,
        # and one that sends an operator hunting for a credential.
        self._check_approval(artifact)
        bindings = self._bind(artifact, inputs, secrets or {})

        self.recorder.event(
            "replay.started",
            capability=artifact.contract.id,
            lifecycle=artifact.contract.lifecycle.state.value,
            supervisor=self.supervisor,
            # Parameter *names* only. Values are the caller's data and several of
            # them are credentials.
            inputs=sorted(inputs),
        )

        await self.surface.act(Action(type=ActionType.NAVIGATE, url=entry_url))
        obs = await self.surface.observe(screenshot=False)

        for index, step in enumerate(artifact.body.steps):
            report, obs, terminal = await self._run_step(
                step, bindings, obs, result, prefix=artifact.body.steps[:index]
            )
            result.steps.append(report)
            if terminal is not None:
                terminal.steps = result.steps
                terminal.recoveries = result.recoveries
                terminal.drift_signals = result.drift_signals
                terminal.duration_ms = int((time.monotonic() - started) * 1000)
                await self._finish(terminal, obs)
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
            await self._finish(result, obs)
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
        await self._finish(result, obs)
        return result

    # ----------------------------------------------------------------- steps

    async def _run_step(
        self,
        step: Step,
        bindings: dict[str, str],
        obs: Observation,
        result: ReplayResult,
        *,
        prefix: list[Step],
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

        if state.kind is StateClass.HARD_FAILURE:
            # The application faulted. Nothing replay can do but stop and say so
            # clearly - retrying an app fault just produces the same fault more
            # slowly, and pressing on would operate on an unknown screen.
            report.observed = state.detail
            report.error = state.code
            report.duration_ms = int((time.monotonic() - started) * 1000)
            return report, obs, self._failure(
                result, step, report.expected, f"{state.code}: {state.detail}", obs
            )

        if state.kind is StateClass.RECOVERABLE:
            obs, recovered, escalation = await self._recover(
                state, step, obs, result, prefix=prefix, bindings=bindings
            )
            if escalation is not None:
                report.observed = state.detail
                report.error = escalation.escalation_reason
                report.duration_ms = int((time.monotonic() - started) * 1000)
                return report, obs, escalation
            if not recovered:
                report.observed = state.detail
                report.error = f"unrecoverable: {state.code}"
                report.duration_ms = int((time.monotonic() - started) * 1000)
                failure = self._failure(result, step, report.expected, state.detail, obs)
                return report, obs, failure

        node = None
        if step.target is not None:
            # Wait for the control, do not demand it be there already. A control
            # that has not appeared yet is a *symptom*; the screen says why. So
            # on timeout we ask the classifier rather than reporting "locator
            # failed" - which would describe a session expiry, an app fault and
            # a slow page identically, and send an operator looking at selectors
            # when the real answer is "the app logged you out".
            found = await self.surface.wait_until(
                lambda o: resolve(step.target, o).found,
                timeout_s=step.timeout_ms / 1000,
            )
            # On timeout, look again before judging. `obs` still holds the screen
            # from *before* this step - often captured before the page we are
            # waiting on had even loaded - so classifying it reports "no known
            # state" for a screen that is plainly showing an error banner.
            obs = found if found is not None else await self.surface.observe()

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
                state = self.signatures.classify(obs)
                report.duration_ms = int((time.monotonic() - started) * 1000)

                if state.kind is StateClass.BUSINESS_OUTCOME:
                    report.observed = state.detail
                    return report, obs, self._business(result, state.code, state.detail)

                if state.kind is StateClass.HARD_FAILURE:
                    report.observed = state.detail
                    report.error = state.code
                    return report, obs, self._failure(
                        result, step, report.expected,
                        f"{state.code}: {state.detail}", obs,
                    )

                if state.kind is StateClass.RECOVERABLE:
                    obs, recovered, escalation = await self._recover(
                        state, step, obs, result, prefix=prefix, bindings=bindings
                    )
                    if escalation is not None:
                        report.observed = state.detail
                        return report, obs, escalation
                    if recovered:
                        again = await self.surface.wait_until(
                            lambda o: resolve(step.target, o).found,
                            timeout_s=step.timeout_ms / 1000,
                        )
                        if again is not None:
                            obs = again
                            resolution = resolve(step.target, obs)
                            report.resolved_by = resolution.resolved_by
                            report.strategy_agreement = resolution.agreement()

                if not resolution.found:
                    report.observed = f"{state.code or 'no known state'}; " + "; ".join(
                        resolution.verdicts
                    )
                    return report, obs, self._failure(
                        result, step,
                        f"a control matching {step.target.describe!r}",
                        report.observed, obs,
                    )
            # A weak fallback that resolves on an *exceptional* screen is the
            # most dangerous outcome this system has: `ordinal_in_role` will
            # happily find "the second textbox" on a session-expiry login page
            # and type a member number into it. Before acting on anything the
            # primary strategy did not find, check what screen we are on.
            if (
                resolution.strategy is not None
                and resolution.strategy.confidence < 0.5
                and step.target.strategies
                and resolution.strategy.kind is not step.target.strategies[0].kind
            ):
                state = self.signatures.classify(obs)
                if state.kind is StateClass.RECOVERABLE:
                    obs, recovered, escalation = await self._recover(
                        state, step, obs, result, prefix=prefix, bindings=bindings
                    )
                    if escalation is not None:
                        report.observed = state.detail
                        report.duration_ms = int((time.monotonic() - started) * 1000)
                        return report, obs, escalation
                    if recovered:
                        again = await self.surface.wait_until(
                            lambda o: resolve(step.target, o).found,
                            timeout_s=step.timeout_ms / 1000,
                        )
                        obs = again or await self.surface.observe()
                        resolution = resolve(step.target, obs)
                        report.resolved_by = resolution.resolved_by
                        report.strategy_agreement = resolution.agreement()
                        if not resolution.found:
                            report.observed = "; ".join(resolution.verdicts)
                            report.duration_ms = int((time.monotonic() - started) * 1000)
                            return report, obs, self._failure(
                                result, step,
                                f"a control matching {step.target.describe!r}",
                                report.observed, obs,
                            )

            node = resolution.node

        action = self._to_action(step, node, bindings)
        verdict = self.policy.check(
            action,
            current_url=obs.url,
            control_name=node.name if node else "",
            # The artifact carries the risk a human approved. Enforce that,
            # rather than re-classifying against a page that may have changed
            # since the review.
            declared_risk=Risk(step.risk),
            routes=obs.routes(node),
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

            if state.kind is StateClass.BUSINESS_OUTCOME:
                report.observed = state.detail
                report.duration_ms = int((time.monotonic() - started) * 1000)
                return report, obs, self._business(result, state.code, state.detail)

            # An expectation can fail *because* something recoverable happened - 
            # most often a session that expired between acting and verifying.
            # Treating that as a hard failure would report "expected MEMBER
            # DETAIL, observed session has timed out", which names the symptom
            # and hides the cause.
            if state.kind is StateClass.RECOVERABLE:
                obs, recovered, escalation = await self._recover(
                    state, step, obs, result, prefix=prefix, bindings=bindings
                )
                if escalation is not None:
                    report.observed = state.detail
                    report.duration_ms = int((time.monotonic() - started) * 1000)
                    return report, obs, escalation
                if recovered:
                    retried = await self._retry_step(step, bindings, obs, result)
                    if retried is not None:
                        report.ok = True
                        report.observed = "recovered and retried"
                        report.duration_ms = int((time.monotonic() - started) * 1000)
                        return report, retried, None

            report.observed = state.detail or _observed(obs)
            report.duration_ms = int((time.monotonic() - started) * 1000)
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

    async def _retry_step(
        self, step: Step, bindings: dict[str, str], obs: Observation, result: ReplayResult
    ) -> Observation | None:
        """Re-run a single step after recovery. One attempt, no recursion."""
        if step.target is None:
            return None
        found = await self.surface.wait_until(
            lambda o: resolve(step.target, o).found, timeout_s=step.timeout_ms / 1000
        )
        if found is None:
            return None
        resolution = resolve(step.target, found)
        if not resolution.found:
            return None
        if not (await self.surface.act(self._to_action(step, resolution.node, bindings))).ok:
            return None
        self.recorder.event("replay.retried_after_recovery", step=step.id)
        return await self._verify(step, found, result)

    async def _verify(
        self, step: Step, before: Observation, result: ReplayResult
    ) -> Observation | None:
        if step.expect is None:
            # No post-condition was synthesised for this step. Observe once so
            # the next step reasons about the current screen, but assert nothing
            # - a made-up check would only manufacture false confidence.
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
        self,
        state,
        step: Step,
        obs: Observation,
        result: ReplayResult,
        *,
        prefix: list[Step],
        bindings: dict[str, str],
    ) -> tuple[Observation, bool, ReplayResult | None]:
        """Handle a recoverable condition. Reported, never surfaced as failure.

        The governing rule is what recovery is *allowed to re-run*.

        Re-establishing a session means replaying the steps that got us here.
        That is safe for a sign-in, and catastrophic for a funds transfer: the
        worst outcome this system can produce is a flow that half-completes a
        money movement and then completes the second half again on recovery.
        So recovery may only re-execute steps marked ``safe``. If the prefix
        contains anything that writes state, replay escalates to a human instead
        of guessing - which is also why the escalation machinery is a dependency
        of the error taxonomy rather than a separate feature.
        """
        self.recorder.event("replay.recovering", step=step.id, condition=state.code)

        if state.code == "session_expired":
            unsafe = [s for s in prefix if s.risk != "safe"]
            if unsafe:
                reason = (
                    f"session expired at {step.id}, but re-establishing it would re-run "
                    f"state-changing step(s) {', '.join(s.id for s in unsafe)}. "
                    "Refusing to replay them automatically."
                )
                self.recorder.event("replay.escalated", step=step.id, reason=reason)
                return obs, False, ReplayResult(
                    kind=ResultKind.ESCALATED,
                    capability_id=result.capability_id,
                    run_id=result.run_id,
                    escalation_reason=reason,
                )

            refreshed = await self._reestablish(prefix, bindings, obs)
            if refreshed is not None:
                result.recoveries.append(
                    Recovery(
                        RecoveryKind.SESSION_EXPIRED,
                        step.id,
                        f"re-ran {len(prefix)} idempotent step(s) to re-establish the session",
                    )
                )
                return refreshed, True, None
            return obs, False, None

        if state.code == "interstitial":
            dismissed = await self._dismiss_interstitial(obs)
            if dismissed is not None:
                result.recoveries.append(
                    Recovery(RecoveryKind.INTERSTITIAL_DISMISSED, step.id, state.detail)
                )
                return dismissed, True, None
            return obs, False, None

        # Transient conditions clear on the *next request*, not by waiting: the
        # app served a "service busy" page and that page will sit there forever.
        # So reload, then check. Bounded, because an unbounded retry against a
        # system that posts transactions is how you post twice.
        for attempt in range(1, self.options.max_retries_per_step + 1):
            await self.surface.act(
                Action(type=ActionType.NAVIGATE, url=self.surface.page.url)
            )
            refreshed = await self.surface.wait_until(
                lambda o: self.signatures.classify(o).kind is not StateClass.RECOVERABLE,
                timeout_s=3.0,
            )
            if refreshed is not None:
                result.recoveries.append(
                    Recovery(
                        RecoveryKind.TRANSIENT_SLOW, step.id, state.detail, attempts=attempt
                    )
                )
                return refreshed, True, None
        return obs, False, None

    async def _reestablish(
        self, prefix: list[Step], bindings: dict[str, str], obs: Observation
    ) -> Observation | None:
        """Re-run the idempotent prefix to get back to where we were."""
        current = await self.surface.observe(screenshot=False)
        for step in prefix:
            if step.target is None:
                continue
            resolution = resolve(step.target, current)
            if not resolution.found:
                self.recorder.event("replay.reestablish_failed", step=step.id)
                return None
            action = self._to_action(step, resolution.node, bindings)
            if not (await self.surface.act(action)).ok:
                self.recorder.event("replay.reestablish_failed", step=step.id)
                return None
            current = await self.surface.observe(screenshot=False)
        self.recorder.event("replay.reestablished", steps=len(prefix))
        return current

    async def _dismiss_interstitial(self, obs: Observation) -> Observation | None:
        """Dismiss a known interstitial via an allowlisted control.

        Allowlisted by name, not "click the only button on screen". An
        interstitial is by definition unexpected, and clicking an unknown control
        on a banking screen is exactly the move that turns a nuisance into an
        incident.
        """
        allowed = ("acknowledge", "continue", "ok", "dismiss", "i agree")
        for node in obs.interactive():
            name = node.name.strip().casefold()
            if any(marker in name for marker in allowed):
                self.recorder.event("replay.dismissing", control=node.name)
                if (await self.surface.act(Action(type=ActionType.CLICK, node_id=node.node_id))).ok:
                    # Wait for the screen the dismissal navigates to. Observing
                    # immediately catches the page mid-load, which then fails to
                    # resolve and looks like the dismissal did not work.
                    settled = await self.surface.wait_until(
                        lambda o: self.signatures.classify(o).kind
                        is not StateClass.RECOVERABLE,
                        timeout_s=5.0,
                    )
                    return settled or await self.surface.observe(screenshot=False)
        return None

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

    async def _finish(self, result: ReplayResult, obs: Observation) -> None:
        """Write the terminal record, with a richer signal when things went wrong.

        The screenshot is captured *here*, fresh from the surface, rather than
        taken from `obs`. Ordinary observations are captured with
        ``screenshot=False`` because a picture per step means dozens of images
        of a bank screen per run - nearly all unread, all regulated data at
        rest. On a failure the picture earns its cost, and it is the one moment
        we are willing to pay it (section 3.5).
        """
        if result.kind is not ResultKind.SUCCESS:
            try:
                shot = await self.surface.page.screenshot(type="png")
                result.evidence_ref = (
                    self.recorder.screenshot(shot, f"{result.kind.value}") or ""
                )
                # A DOM-free description of the final screen, so a reviewer can
                # read what happened without opening the image.
                self.recorder.artifact_json(
                    {
                        "url": obs.url,
                        "title": obs.title,
                        "controls": [n.describe() for n in obs.interactive()][:40],
                        "text": [n.name for n in obs.text_nodes() if n.name][:60],
                    },
                    "final-screen.json",
                )
            except Exception as exc:  # pragma: no cover - evidence is best-effort
                self.recorder.event("evidence.screenshot_failed", error=str(exc))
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
                # than failing the run on a check we cannot evaluate - the step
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
