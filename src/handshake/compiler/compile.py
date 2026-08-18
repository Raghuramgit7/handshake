"""Trace → CapabilityArtifact.

Brief section 3.2 requires the artifact be "decoupled from the raw model transcript".
This module is that decoupling, and it does five jobs the transcript cannot do
for itself:

1. **Drop the mess.** Failed steps, policy refusals, and no-op waits are removed.
   What survives is the path that actually worked.

2. **Promote literals to typed parameters.** Every value the model typed becomes
   an input, named from the label beside the field. This is what makes a
   recording reusable - and it is also a privacy control, because the member id
   used during recording stops existing in the artifact.

3. **Recognise credentials.** A field labelled "password" does not become a
   caller-supplied parameter; it becomes a ``secret_ref`` the runtime resolves.
   A recorded password committed to a git repository is the worst single failure
   this system could have, so it is prevented structurally rather than by
   discipline.

4. **Synthesise ranked locators.** Each target is described several independent
   ways, ordered by durability. The mock app regenerates control ids on every
   render and leaves inputs unnamed, so no single description would survive.

5. **Infer discriminating expectations.** Per docs/DECISIONS.md D-011, an
   expectation that was already true before the action cannot witness that the
   action happened. The compiler prefers observed *transitions* - a URL change,
   text that did not exist a moment ago - and refuses to emit a value assertion
   against a field the step itself just filled.

Everything here is deterministic. No model is involved in compilation: the
discovery run has already done the hard part, and a second layer of inference
would make the artifact unreviewable.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass

from handshake.artifact.schema import (
    AppRef,
    Body,
    BusinessOutcome,
    CapabilityArtifact,
    Contract,
    Expectation,
    ExpectKind,
    Extraction,
    InputParam,
    Lifecycle,
    LocatorStrategy,
    OutputField,
    ParamRef,
    Provenance,
    SideEffects,
    Step,
    StepAction,
    StrategyKind,
    Target,
    ValueType,
)
from handshake.discovery.trace import StepOutcome, Trace, TraceStep
from handshake.policy.redaction import REDACTED, scrub
from handshake.surface.types import ActionType

# Labels whose value is a credential: never a caller-supplied parameter.
_SECRET_LABELS = ("password", "pin", "passcode", "secret", "token")
# Labels that identify the operator rather than the business entity. Also
# runtime-supplied - the calling agent should not be choosing which operator
# account to act as.
_OPERATOR_LABELS = ("operator", "user id", "username", "login")

_CURRENCY = re.compile(r"^\s*[$€£]\s?[\d,]+\.?\d*\s*$")
_INTEGER = re.compile(r"^\d+$")
# Masked credential rendering. Never assert on it: the bullet count is the
# password length.
_BULLETS = re.compile(r"[\u2022\u25cf\*]{3,}")


def _slug(text: str) -> str:
    out = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return out or "value"


def _infer_type(sample: str) -> ValueType:
    if _CURRENCY.match(sample):
        return ValueType.CURRENCY
    if _INTEGER.match(sample):
        return ValueType.INTEGER
    return ValueType.STRING


def _pattern_for(sample: str) -> str | None:
    """A conservative validator derived from what was observed.

    Only emitted for digit strings, where the shape is unambiguous. Guessing a
    regex from one string sample of free text would reject valid inputs later,
    which is worse than not validating at all.
    """
    if _INTEGER.match(sample):
        return rf"^\d{{{len(sample)}}}$"
    return None


def _describe(step: TraceStep) -> str:
    label = step.target_label or step.target_name or step.target_role
    return f'{step.target_role} "{label}"' if label else step.target_role


def build_target(step: TraceStep) -> Target:
    """Describe a control several independent ways, ranked by durability.

    The ordering is the argument. Role+name is best when a name exists, because
    it is what a human reads and what survives a re-theme. Label proximity is the
    workhorse for form fields in table layouts, where the label is a neighbouring
    cell and the field itself is anonymous. Ordinal and structural path are last
    resorts that survive a rename but not a re-layout.

    Note what is *absent*: no control id, and no coordinate. Ids here are
    regenerated on every render, and coordinates cannot survive a theme change.
    """
    strategies: list[LocatorStrategy] = []

    if step.target_name.strip():
        strategies.append(
            LocatorStrategy(
                kind=StrategyKind.ROLE_NAME,
                confidence=0.95,
                role=step.target_role,
                name=step.target_name.strip(),
                frame=step.target_frame,
            )
        )

    if step.target_label.strip() and step.target_label.strip() != step.target_name.strip():
        strategies.append(
            LocatorStrategy(
                kind=StrategyKind.LABEL_PROXIMITY,
                confidence=0.75,
                role=step.target_role,
                label=step.target_label.strip(),
                frame=step.target_frame,
            )
        )

    if step.target_ordinal is not None:
        strategies.append(
            LocatorStrategy(
                kind=StrategyKind.ORDINAL_IN_ROLE,
                confidence=0.40,
                role=step.target_role,
                index=step.target_ordinal,
                frame=step.target_frame,
            )
        )

    if step.target_path:
        strategies.append(
            LocatorStrategy(
                kind=StrategyKind.STRUCTURAL_PATH,
                confidence=0.25,
                role=step.target_role,
                path=step.target_path,
                frame=step.target_frame,
            )
        )

    if not strategies:  # pragma: no cover - a step with no target at all
        strategies.append(
            LocatorStrategy(kind=StrategyKind.ROLE_NAME, confidence=0.1, role=step.target_role)
        )

    return Target(strategies=strategies, describe=_describe(step))


def build_expectation(
    step: TraceStep,
    typed_value: str | ParamRef | None,
    *,
    param_literals: frozenset[str] = frozenset(),
    is_secret: bool = False,
) -> Expectation | None:
    """Infer what must become true for this step to have worked.

    Preference order follows how *discriminating* each signal is (D-011):

      1. a URL transition - inherently false before, true after
      2. text that appeared as a result of the action
      3. a value assertion, and only when the field did not already hold it

    Two rules constrain what may be asserted, both learned the hard way:

    **An expectation must never embed a value that was parameterised.** The
    compiler's whole purpose is to turn the recorded literal into an input, and
    an expectation asserting the *old* literal quietly undoes that: the artifact
    then replays only for the member and operator it was recorded against.
    ``param_literals`` carries the values already promoted, and any candidate
    text containing one is rejected.

    **Never assert anything about a secret.** Typing a password renders bullets,
    and asserting on them would commit the password's *length* to a file in a
    git repository, as well as breaking for any password of a different length.

    Returning ``None`` is a legitimate outcome. A step whose effect we cannot
    witness is better left unasserted than given a check that always passes: a
    vacuous expectation is worse than none, because it manufactures false
    confidence in a replay report.
    """
    if step.after_url and step.after_url != step.before_url:
        path = step.after_url.split("?", 1)[0]
        # Keep the path, drop the origin: a tenant runs the same product on its
        # own hostname, so matching the full URL would break cross-tenant reuse.
        tail = "/" + path.split("/", 3)[-1] if path.count("/") >= 3 else path
        return Expectation(kind=ExpectKind.URL_CONTAINS, contains=tail)

    if is_secret:
        return None

    for text in step.new_texts:
        candidate = text.strip()
        if len(candidate) < 3:
            continue
        if any(literal and literal in candidate for literal in param_literals):
            continue  # would pin the artifact to the recorded value
        if _BULLETS.search(candidate):
            continue  # a masked credential field
        return Expectation(kind=ExpectKind.TEXT_APPEARS, text=candidate)

    if (
        step.action.type is ActionType.TYPE
        and typed_value is not None
        and (step.target_value_before or "") != (step.action.value or "")
    ):
        # Discriminating (the field held something else a moment ago) and
        # parameter-safe: it asserts against the supplied value, not the
        # recorded one.
        return Expectation(kind=ExpectKind.VALUE_EQUALS, value=typed_value)

    return None


@dataclass(slots=True)
class CompileResult:
    artifact: CapabilityArtifact
    notes: list[str]


class Compiler:
    def __init__(self, *, archetype: str = "mockbank-core", tenant: str | None = None) -> None:
        self.archetype = archetype
        self.tenant = tenant

    def compile(
        self,
        trace: Trace,
        *,
        capability_id: str,
        name: str,
        description: str,
    ) -> CompileResult:
        if not trace.succeeded:
            raise ValueError(
                f"refusing to compile a {trace.status.value} run: an artifact must "
                "describe a flow that demonstrably worked"
            )

        notes: list[str] = []
        kept = self._keep(trace, notes)

        inputs: list[InputParam] = []
        steps: list[Step] = []
        seen_params: set[str] = set()

        # Every literal the compiler has promoted to a parameter. Expectations
        # must not embed any of them, or the artifact silently pins itself to
        # the record it was recorded against.
        param_literals: set[str] = set()
        #: literal -> parameter name, used to rewrite the description.
        literal_params: dict[str, str] = {}

        for position, step in enumerate(kept):
            value: str | ParamRef | None = None
            is_secret = False

            if step.action.type in (ActionType.TYPE, ActionType.SELECT):
                literal = step.action.value or ""
                param = self._parameterise(step, literal, seen_params, inputs, notes)
                value = ParamRef(param=param)
                if literal:
                    param_literals.add(literal)
                    literal_params[literal] = param
                is_secret = bool(
                    next((p for p in inputs if p.name == param and p.secret_ref), None)
                )

            steps.append(
                Step(
                    id=f"s{position + 1}",
                    action=StepAction(step.action.type.value),
                    target=build_target(step),
                    value=value,
                    expect=build_expectation(
                        step,
                        value,
                        param_literals=frozenset(param_literals),
                        is_secret=is_secret,
                    ),
                    risk=step.risk.value,
                    note=step.model_reason[:200],
                )
            )

        # Free text carries literals too. The model narrates what it is doing
        # ("Type password demo1234 into the Password field"), and those notes are
        # kept deliberately - a step whose rationale reads oddly is the cheapest
        # signal of a bad recording. But they must be sanitised, and only here,
        # once every parameter is known. Anything a human or a model wrote is
        # untrusted with respect to secrets.
        for compiled in steps:
            if compiled.note:
                compiled.note = self._sanitise_text(
                    compiled.note, literal_params, notes, what=f"note {compiled.id}"
                )

        extractions, outputs = self._extractions(trace, kept, notes)
        checkpoint = self._checkpoint(kept, notes)

        contract = Contract(
            id=capability_id,
            name=name,
            description=self._sanitise_text(description, literal_params, notes),
            app=AppRef(
                archetype=self.archetype,
                version_range="*",
                recorded_on_tenant=self.tenant,
            ),
            side_effects=self._side_effects(kept),
            lifecycle=Lifecycle(
                state="draft",
                note="Recorded by an LLM discovery run; not yet reviewed by a human.",
            ),
            inputs=inputs,
            outputs=outputs,
            preconditions=["operator session can be established"],
            business_outcomes=[
                BusinessOutcome(
                    code="MEMBER_NOT_FOUND",
                    description="The member number does not exist in the core.",
                ),
                BusinessOutcome(
                    code="PERMISSION_DENIED",
                    description="The operator is not authorised to view this member.",
                ),
                BusinessOutcome(
                    code="VALIDATION_ERROR",
                    description="The supplied member number was rejected by the form.",
                ),
            ],
        )

        artifact = CapabilityArtifact(
            contract=contract,
            body=Body(steps=steps, checkpoint=checkpoint, extract=extractions),
            provenance=Provenance(
                method="discovery",
                run_id=trace.run_id,
                model=trace.model,
                at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            ),
        )
        return CompileResult(artifact=artifact, notes=notes)

    @staticmethod
    def _sanitise_text(
        description: str, literal_params: dict[str, str], notes: list[str], *, what: str = "description"
    ) -> str:
        """Rewrite the goal text into a reusable description.

        The description is the natural-language goal a human typed to start
        discovery, and goals routinely name the very things we just
        parameterised - *"sign in as jsmith with password demo1234, then look up
        member 12345"*. Copying it verbatim would put a working credential into
        a file destined for a public git repository, and would also describe the
        capability as though it only applied to one member.

        Found by a leak assertion, not by inspection: the step bodies were
        already clean, which is exactly why this was easy to miss. Every literal
        promoted to a parameter is replaced by that parameter's name, and the
        generic redactor then runs over whatever is left.
        """
        out = description
        # Longest first, so a short literal cannot corrupt a longer one that
        # contains it.
        for literal in sorted(literal_params, key=len, reverse=True):
            # A redaction placeholder is not a value. When several fields were
            # scrubbed they all collapse to the same placeholder string, so
            # mapping it to a parameter name attributes every occurrence to
            # whichever field happened to be processed last - the description
            # then reads "sign in as operator {password}". Leave the placeholder
            # visible instead: "the goal named a credential and it was removed"
            # is the accurate statement.
            if literal == REDACTED:
                continue
            if literal and literal in out:
                out = out.replace(literal, f"{{{literal_params[literal]}}}")
                notes.append(
                    f"{what}: replaced a literal with {{{literal_params[literal]}}}"
                )
        scrubbed, redactions = scrub(out)
        if redactions:
            notes.append(f"{what}: redacted {len(redactions)} pattern match(es)")
        return scrubbed

    # ------------------------------------------------------------------ parts

    def _keep(self, trace: Trace, notes: list[str]) -> list[TraceStep]:
        """Keep the steps that did something; drop the rest.

        A discovery transcript contains failures, refusals, and waits the model
        inserted while thinking. None of them belong in a deterministic replay:
        re-running a failure would just fail again, slower.
        """
        kept: list[TraceStep] = []
        for step in trace.steps:
            if step.outcome is not StepOutcome.OK:
                notes.append(f"dropped step {step.index} ({step.outcome.value})")
                continue
            if step.action.type in (ActionType.WAIT_FOR, ActionType.FINISH):
                notes.append(f"dropped step {step.index} (no-op {step.action.type.value})")
                continue
            if step.action.type is ActionType.READ:
                continue  # becomes an extraction, not a step
            kept.append(step)
        return kept

    def _parameterise(
        self,
        step: TraceStep,
        literal: str,
        seen: set[str],
        inputs: list[InputParam],
        notes: list[str],
    ) -> str:
        label = (step.target_label or step.target_name or "value").strip()
        low = label.lower()
        base = _slug(label)

        name = base
        suffix = 2
        while name in seen:
            name, suffix = f"{base}_{suffix}", suffix + 1
        seen.add(name)

        if any(marker in low for marker in _SECRET_LABELS):
            inputs.append(
                InputParam(
                    name=name,
                    type=ValueType.STRING,
                    description=f'Credential for "{label}", resolved at run time.',
                    sensitive=True,
                    secret_ref=f"{self.archetype}.{name}",
                )
            )
            notes.append(f"{name}: credential - stored as a secret reference, not a value")
            return name

        if any(marker in low for marker in _OPERATOR_LABELS):
            inputs.append(
                InputParam(
                    name=name,
                    description=f'Operator identity for "{label}", resolved at run time.',
                    sensitive=True,
                    secret_ref=f"{self.archetype}.{name}",
                )
            )
            notes.append(f"{name}: operator identity - runtime-supplied, not caller-supplied")
            return name

        inputs.append(
            InputParam(
                name=name,
                type=_infer_type(literal),
                description=f'Value for "{label}".',
                pattern=_pattern_for(literal),
            )
        )
        notes.append(f"{name}: parameterised from the observed value (value itself not stored)")
        return name

    def _extractions(
        self, trace: Trace, kept: list[TraceStep], notes: list[str]
    ) -> tuple[list[Extraction], list[OutputField]]:
        """Build extraction locators, anchored on labels rather than values.

        This is a correction the compiler exists to make. During discovery the
        model read a table cell it found by its *content* - it saw "$4,823.19"
        and read that node. Recording that as the locator would be circular: the
        value changes per member, so the locator would fail for every member
        except the one used during recording.

        The fix is to re-anchor on the nearest label and record *that*.
        """
        extractions: list[Extraction] = []
        outputs: list[OutputField] = []

        read_steps = [
            s
            for s in trace.steps
            if s.action.type is ActionType.READ and s.outcome is StepOutcome.OK
        ]
        for step, (output_name, sample) in zip(read_steps, trace.outputs.items(), strict=False):
            label = step.target_label.strip()
            if label and not _CURRENCY.match(label) and not label.isdigit():
                target = Target(
                    strategies=[
                        LocatorStrategy(
                            kind=StrategyKind.LABEL_PROXIMITY,
                            confidence=0.85,
                            label=label,
                            frame=step.target_frame,
                        ),
                        LocatorStrategy(
                            kind=StrategyKind.STRUCTURAL_PATH,
                            confidence=0.25,
                            role=step.target_role,
                            path=step.target_path,
                            frame=step.target_frame,
                        ),
                    ],
                    describe=f'value beside "{label}"',
                )
                notes.append(
                    f'{output_name}: re-anchored on label "{label}" - the discovery run '
                    "located this node by its value, which would not generalise"
                )
            else:
                target = Target(
                    strategies=[
                        LocatorStrategy(
                            kind=StrategyKind.STRUCTURAL_PATH,
                            confidence=0.30,
                            role=step.target_role,
                            path=step.target_path,
                            frame=step.target_frame,
                        )
                    ],
                    describe=f"{step.target_role} at recorded position",
                )
                notes.append(
                    f"{output_name}: no usable label beside the value - falling back to a "
                    "structural path, which is the weakest locator we emit"
                )

            extractions.append(
                Extraction(output=output_name, target=target, type=_infer_type(sample))
            )
            outputs.append(
                OutputField(
                    name=output_name,
                    type=_infer_type(sample),
                    description=f'Read from the screen beside "{label or "recorded position"}".',
                )
            )
        return extractions, outputs

    def _checkpoint(self, kept: list[TraceStep], notes: list[str]) -> Expectation:
        """The success condition for the whole flow.

        Built from the final screen's distinguishing text rather than its URL:
        a tenant may route the same screen differently, but the screen still says
        what it is. Falls back to the URL tail when the screen offered nothing.
        """
        for step in reversed(kept):
            for text in step.new_texts:
                candidate = text.strip()
                # No digits: excludes balances, ids, and anything else that
                # varies per record. A checkpoint has to hold for every caller,
                # not just the one we recorded.
                if 3 <= len(candidate) <= 60 and not any(c.isdigit() for c in candidate):
                    return Expectation(kind=ExpectKind.TEXT_APPEARS, text=candidate)

        if kept and kept[-1].after_url:
            tail = kept[-1].after_url.split("?", 1)[0]
            notes.append("checkpoint: no stable screen text found, using the URL tail")
            return Expectation(
                kind=ExpectKind.URL_CONTAINS,
                contains="/" + tail.split("/", 3)[-1] if tail.count("/") >= 3 else tail,
            )

        notes.append("checkpoint: nothing observable to assert - artifact needs review")
        return Expectation(kind=ExpectKind.ANY)

    @staticmethod
    def _side_effects(kept: list[TraceStep]) -> SideEffects:
        risks = {s.risk.value for s in kept}
        if "irreversible" in risks:
            return SideEffects.IRREVERSIBLE
        if "elevated" in risks:
            return SideEffects.WRITES
        return SideEffects.READ_ONLY
