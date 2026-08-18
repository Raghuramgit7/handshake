"""Compiler tests.

Built on synthetic traces rather than live LLM runs: these assert *compilation*
properties, and tying them to a model call would make them slow, costly, and
non-deterministic for no gain.

Most of these guard against silent failures  -  artifacts that look fine, replay
successfully against the record they were recorded from, and fail for every
other input. That is the worst failure mode this system has, because it passes
testing.
"""

from __future__ import annotations

import pytest

from handshake.artifact.schema import ExpectKind, SideEffects, StrategyKind
from handshake.compiler.compile import Compiler
from handshake.discovery.trace import StepOutcome, Trace, TraceStatus, TraceStep
from handshake.policy.engine import Risk
from handshake.surface.types import Action, ActionType


def step(
    index: int,
    action: Action,
    *,
    label: str = "",
    name: str = "",
    role: str = "textbox",
    before_url: str = "http://host/login",
    after_url: str = "http://host/login",
    new_texts: list[str] | None = None,
    outcome: StepOutcome = StepOutcome.OK,
    value_before: str | None = None,
    risk: Risk = Risk.SAFE,
) -> TraceStep:
    return TraceStep(
        index=index,
        action=action,
        outcome=outcome,
        before_url=before_url,
        after_url=after_url,
        target_role=role,
        target_name=name,
        target_label=label,
        target_path=f"Root/{role}[{index}]",
        target_frame="mainf",
        target_ordinal=index,
        target_value_before=value_before,
        new_texts=new_texts or [],
        risk=risk,
    )


def make_trace(steps: list[TraceStep], outputs: dict[str, str] | None = None) -> Trace:
    return Trace(
        run_id="discovery-test",
        goal="test goal",
        target_url="http://host/login",
        steps=steps,
        status=TraceStatus.COMPLETED,
        outputs=outputs or {},
        model="test-model",
    )


def compile_one(trace: Trace):
    return Compiler().compile(
        trace, capability_id="t.cap", name="t_cap", description="test"
    )


# ------------------------------------------------------------------- basics


def test_refuses_to_compile_a_run_that_did_not_succeed():
    """An artifact asserts that a flow works. Compiling a failed run would
    produce a document making a claim nobody verified."""
    trace = make_trace([])
    trace.status = TraceStatus.DEAD_END
    with pytest.raises(ValueError, match="demonstrably worked"):
        compile_one(trace)


def test_failed_and_refused_steps_are_dropped():
    trace = make_trace(
        [
            step(0, Action(ActionType.TYPE, node_id="a", value="x"), label="Member Number"),
            step(1, Action(ActionType.CLICK, node_id="b"), name="Search",
                 outcome=StepOutcome.FAILED),
            step(2, Action(ActionType.CLICK, node_id="c"), name="Retry",
                 outcome=StepOutcome.REFUSED),
        ]
    )
    result = compile_one(trace)
    assert len(result.artifact.body.steps) == 1
    assert any("dropped step 1" in n for n in result.notes)


# ----------------------------------------------------------- parameterisation


def test_typed_values_become_parameters_and_are_not_stored():
    trace = make_trace(
        [step(0, Action(ActionType.TYPE, node_id="a", value="12345"), label="Member Number")]
    )
    artifact = compile_one(trace).artifact

    param = artifact.param("member_number")
    assert param is not None and param.pattern == r"^\d{5}$"

    # The recorded value must appear nowhere in the serialised document.
    assert "12345" not in artifact.model_dump_json()


def test_credentials_become_secret_refs_never_values():
    """A recorded password committed to a repository is the worst single
    failure this system could have."""
    trace = make_trace(
        [step(0, Action(ActionType.TYPE, node_id="a", value="hunter2"), label="Password")]
    )
    artifact = compile_one(trace).artifact

    param = artifact.param("password")
    assert param is not None
    assert param.secret_ref and param.sensitive
    assert "hunter2" not in artifact.model_dump_json()


def test_secrets_are_excluded_from_the_caller_facing_tool_schema():
    """A calling agent supplies business inputs; the runtime supplies identity."""
    trace = make_trace(
        [
            step(0, Action(ActionType.TYPE, node_id="a", value="jsmith"), label="Operator ID"),
            step(1, Action(ActionType.TYPE, node_id="b", value="pw"), label="Password"),
            step(2, Action(ActionType.TYPE, node_id="c", value="12345"), label="Member Number"),
        ]
    )
    schema = compile_one(trace).artifact.contract.tool_schema()
    assert set(schema["parameters"]["properties"]) == {"member_number"}


# -------------------------------------------------------------------- targets


def test_a_nameless_control_is_located_by_its_neighbouring_label():
    """The case the mock app is built to produce, and the reason a single
    selector strategy is not enough."""
    trace = make_trace(
        [step(0, Action(ActionType.TYPE, node_id="a", value="12345"), label="Member Number")]
    )
    target = compile_one(trace).artifact.body.steps[0].target
    assert target is not None
    assert target.strategies[0].kind is StrategyKind.LABEL_PROXIMITY
    assert target.strategies[0].label == "Member Number"


def test_a_named_control_prefers_role_and_name():
    trace = make_trace([step(0, Action(ActionType.CLICK, node_id="a"), name="Search",
                             role="button")])
    target = compile_one(trace).artifact.body.steps[0].target
    assert target is not None
    assert target.strategies[0].kind is StrategyKind.ROLE_NAME


def test_targets_carry_several_ranked_strategies_and_no_ids():
    trace = make_trace([step(0, Action(ActionType.CLICK, node_id="a"), name="Search",
                             role="button")])
    artifact = compile_one(trace).artifact
    target = artifact.body.steps[0].target
    assert target is not None and len(target.strategies) >= 2

    confidences = [s.confidence for s in target.strategies]
    assert confidences == sorted(confidences, reverse=True)

    # Control ids are regenerated every render; a locator carrying one is a bug.
    assert "node_id" not in artifact.model_dump_json()


# --------------------------------------------------------------- expectations


def test_expectations_prefer_a_url_transition():
    trace = make_trace(
        [
            step(
                0,
                Action(ActionType.CLICK, node_id="a"),
                name="Sign On",
                role="button",
                before_url="http://host/login",
                after_url="http://host/shell",
                new_texts=["MENU"],
            )
        ]
    )
    expect = compile_one(trace).artifact.body.steps[0].expect
    assert expect is not None
    assert expect.kind is ExpectKind.URL_CONTAINS
    assert expect.contains == "/shell"


def test_an_expectation_never_embeds_a_parameterised_value():
    """Otherwise the artifact silently pins itself to the record it was
    recorded against  -  it replays for member 12345 and nobody else."""
    trace = make_trace(
        [
            step(
                0,
                Action(ActionType.TYPE, node_id="a", value="12345"),
                label="Member Number",
                new_texts=["12345", "Searching for 12345"],
            )
        ]
    )
    artifact = compile_one(trace).artifact
    expect = artifact.body.steps[0].expect
    if expect is not None:
        assert expect.text != "12345"
    assert "12345" not in artifact.model_dump_json()


def test_nothing_is_ever_asserted_about_a_secret_field():
    """Typing a password renders bullets; asserting on them would commit the
    password's length to the repository."""
    trace = make_trace(
        [
            step(
                0,
                Action(ActionType.TYPE, node_id="a", value="hunter2"),
                label="Password",
                new_texts=["••••••••"],
            )
        ]
    )
    assert compile_one(trace).artifact.body.steps[0].expect is None


def test_no_vacuous_value_assertion_when_the_field_already_held_the_value():
    """A condition true before the action cannot witness that it happened."""
    trace = make_trace(
        [
            step(
                0,
                Action(ActionType.TYPE, node_id="a", value="12345"),
                label="Member Number",
                value_before="12345",
            )
        ]
    )
    assert compile_one(trace).artifact.body.steps[0].expect is None


# ---------------------------------------------------------------- extraction


def test_extraction_is_anchored_on_a_label_not_on_the_observed_value():
    """The discovery run finds a value node by its content. Recording that as
    the locator is circular  -  it would only ever find the recorded record."""
    read = step(
        3,
        Action(ActionType.READ, node_id="v"),
        label="Savings Balance",
        name="$4,823.19",
        role="cell",
    )
    trace = make_trace([read], outputs={"savings_balance": "$4,823.19"})
    artifact = compile_one(trace).artifact

    extraction = artifact.body.extract[0]
    assert extraction.target.strategies[0].kind is StrategyKind.LABEL_PROXIMITY
    assert extraction.target.strategies[0].label == "Savings Balance"
    assert extraction.type.value == "currency"
    assert "4,823.19" not in artifact.model_dump_json()


def test_checkpoint_avoids_record_specific_text():
    """A checkpoint must hold for every caller, not just the recorded one."""
    trace = make_trace(
        [
            step(
                0,
                Action(ActionType.CLICK, node_id="a"),
                name="Search",
                role="button",
                new_texts=["Member 12345 found", "MEMBER DETAIL"],
            )
        ]
    )
    checkpoint = compile_one(trace).artifact.body.checkpoint
    assert checkpoint.kind is ExpectKind.TEXT_APPEARS
    assert checkpoint.text == "MEMBER DETAIL"


# ------------------------------------------------------------------ contract


def test_side_effects_are_derived_from_observed_risk():
    trace = make_trace(
        [step(0, Action(ActionType.CLICK, node_id="a"), name="Transfer Funds",
              role="button", risk=Risk.IRREVERSIBLE)]
    )
    assert compile_one(trace).artifact.contract.side_effects is SideEffects.IRREVERSIBLE


def test_a_fresh_recording_is_a_draft():
    """section 3.2 requires artifacts be reviewable, which implies an unreviewed state.
    Unattended replay is gated on approval."""
    trace = make_trace([step(0, Action(ActionType.CLICK, node_id="a"), name="Search",
                             role="button")])
    assert compile_one(trace).artifact.contract.lifecycle.state.value == "draft"


# ------------------------------------------------------- leak regression tests
#
# These exist because the leaks below were all found by assertion, not by
# inspection. The step bodies were already clean each time, which is precisely
# why the remaining paths were easy to miss.


def test_no_recorded_literal_survives_anywhere_in_the_artifact():
    """A whole-document check, not a per-field one.

    Successive versions of this compiler leaked the same credential through
    three different fields: the step value, the step expectation, and the
    model's own narration. Asserting on the serialised document is the only
    form of this test that keeps working as fields are added.
    """
    trace = make_trace(
        [
            step(0, Action(ActionType.TYPE, node_id="a", value="jsmith"),
                 label="Operator ID"),
            step(1, Action(ActionType.TYPE, node_id="b", value="hunter2"),
                 label="Password", new_texts=["••••••••"]),
            step(2, Action(ActionType.TYPE, node_id="c", value="12345"),
                 label="Member Number", new_texts=["Member 12345"]),
        ]
    )
    trace.steps[0].model_reason = "Type username jsmith into the Operator ID field."
    trace.steps[1].model_reason = "Type password hunter2 into the Password field."
    trace.steps[2].model_reason = "Type member number 12345."

    artifact = Compiler().compile(
        trace,
        capability_id="t.cap",
        name="t_cap",
        description="Sign in as jsmith with password hunter2 and look up member 12345.",
    ).artifact

    blob = artifact.model_dump_json()
    for literal in ("jsmith", "hunter2", "12345"):
        assert literal not in blob, f"{literal!r} leaked into the artifact"


def test_the_goal_text_is_rewritten_rather_than_copied():
    """The description is a human-written goal, and goals name credentials."""
    trace = make_trace(
        [step(0, Action(ActionType.TYPE, node_id="a", value="hunter2"), label="Password")]
    )
    artifact = Compiler().compile(
        trace,
        capability_id="t.cap",
        name="t_cap",
        description="Sign in with password hunter2.",
    ).artifact
    assert artifact.contract.description == "Sign in with password {password}."


def test_model_narration_is_kept_but_sanitised():
    """The rationale is worth keeping for reviewers; the secret in it is not."""
    trace = make_trace(
        [step(0, Action(ActionType.TYPE, node_id="a", value="hunter2"), label="Password")]
    )
    trace.steps[0].model_reason = "Type password hunter2 into the Password field."
    artifact = compile_one(trace).artifact
    note = artifact.body.steps[0].note
    assert "hunter2" not in note
    assert "{password}" in note


def test_the_label_beside_a_value_is_preferred_over_one_further_away():
    """Nearest-label selection, which is what actually ships.

    Named carefully: an earlier version of this test claimed to prove that an
    *ambiguous* label is rejected, which it did not  -  the synthetic screen it
    used happened to put the distinctive label nearest, so it passed either way.
    A test whose name overstates what it checks is worse than no test, because
    it retires the question.
    """
    from handshake.discovery.loop import find_label_for
    from handshake.surface.types import AXNode, Observation, Role

    def n(node_id, role, name):
        return AXNode(node_id=node_id, role=role, name=name, frame="mainf")

    obs = Observation(
        url="http://host/member/12345",
        title="Member Detail",
        nodes=[
            n("c1", Role.CELL, "Savings"),          # grid column value
            n("c2", Role.CELL, "$4,823.19"),
            n("c3", Role.CELL, "Savings Balance"),  # the real, unique label
            n("c4", Role.CELL, "$4,823.19"),
        ],
    )
    assert find_label_for(obs, obs.nodes[3]) == "Savings Balance"
