"""Control-transfer tests.

The state machine is pure, so these are fast and exhaustive. They matter more
than their size suggests: the failure they prevent is two owners acting on one
banking screen at the same time, which produces a state neither intended and is
an incident rather than a bug.
"""

from __future__ import annotations

import pytest

from handshake.session.interventions import (
    InterventionReason,
    InterventionStatus,
    InterventionStore,
)
from handshake.session.registry import (
    ControlError,
    ControlOwner,
    HumanAction,
    SessionRegistry,
)


class FakeSurface:
    """The registry only needs something to hold; it never drives it here."""


@pytest.fixture
def session():
    return SessionRegistry().create(
        FakeSurface(), capability_id="c.read", run_id="r1", goal="look up a member"
    )


# ------------------------------------------------------------- the happy arc


def test_the_full_handoff_arc(session):
    assert session.owner is ControlOwner.AGENT

    session.request_takeover("replay could not clear a session expiry")
    assert session.owner is ControlOwner.PENDING_HUMAN

    session.attach_human("alice")
    assert session.owner is ControlOwner.HUMAN
    assert session.held_by == "alice"

    session.begin_handback()
    assert session.owner is ControlOwner.RESUMING

    session.complete_handback()
    assert session.owner is ControlOwner.AGENT
    assert session.held_by == ""


def test_the_transition_history_is_an_audit_trail(session):
    session.request_takeover("stuck")
    session.attach_human("alice")
    session.begin_handback()
    session.complete_handback()

    transitions = [t for _, t, _ in session.history]
    assert transitions == [
        "agent->pending_human",
        "pending_human->human",
        "human->resuming",
        "resuming->agent",
    ]
    assert any("stuck" in why for _, _, why in session.history)


# ------------------------------------------------------------ mutual exclusion


def test_the_agent_cannot_act_while_a_human_holds_control(session):
    """The property the whole state machine exists for."""
    session.request_takeover("stuck")
    session.attach_human("alice")

    with pytest.raises(ControlError, match="control is held by human"):
        session.require(ControlOwner.AGENT)


def test_a_human_cannot_act_before_attaching(session):
    with pytest.raises(ControlError):
        session.require(ControlOwner.HUMAN)


def test_nobody_owns_a_session_awaiting_an_operator(session):
    """PENDING_HUMAN is a real state, not a transient: the gap between 'the
    automation gave up' and 'a person arrived' can be minutes."""
    session.request_takeover("stuck")
    with pytest.raises(ControlError):
        session.require(ControlOwner.AGENT)
    with pytest.raises(ControlError):
        session.require(ControlOwner.HUMAN)


# ---------------------------------------------------------- illegal moves


def test_a_human_cannot_seize_a_session_nobody_offered(session):
    """Stops a second operator grabbing a screen the first is working on."""
    with pytest.raises(ControlError, match="illegal control transfer"):
        session.attach_human("mallory")


def test_control_cannot_jump_straight_back_from_human_to_agent(session):
    """Handback goes through RESUMING so automation re-observes first: the
    human has almost certainly changed the screen."""
    session.request_takeover("stuck")
    session.attach_human("alice")
    with pytest.raises(ControlError):
        session.complete_handback()


def test_a_closed_session_accepts_nothing_further(session):
    session.close("run finished")
    with pytest.raises(ControlError):
        session.request_takeover("too late")


def test_a_takeover_can_be_cancelled_when_no_operator_comes(session):
    session.request_takeover("stuck")
    session.cancel_takeover("no operator available")
    assert session.owner is ControlOwner.AGENT


# ------------------------------------------------------------ human actions


def test_human_actions_are_recorded_against_nodes_not_coordinates(session):
    """Recording the node keeps a human's work in the same vocabulary the agent
    uses - which is what would let a human-assisted run be promoted into an
    artifact. A coordinate never could."""
    session.request_takeover("stuck")
    session.attach_human("alice")
    session.record_human_action(
        HumanAction(kind="click", target='[mainf:93] button "Acknowledge"')
    )

    payload = session.to_json()
    assert payload["human_actions"][0]["target"].startswith("[mainf:93] button")


# ----------------------------------------------------------- interventions


def test_an_intervention_carries_enough_context_to_act_on(tmp_path):
    """section 3.6 lists what an operator needs: which capability, the step, the state,
    and why it stopped. An operator paged to a bank screen without those has to
    reconstruct the automation's intent before touching anything."""
    store = InterventionStore(tmp_path)
    item = store.raise_request(
        session_id="sess-1",
        reason=InterventionReason.UNSAFE_RECOVERY,
        summary="recovery would re-run a state-changing step",
        capability_id="member.savings_balance.read",
        goal="look up member and read savings balance",
        step_id="s5",
        expected="text 'MEMBER DETAIL' on screen",
        observed="session has timed out",
        screen={"controls": ['[mainf:12] button "Sign On"']},
    )

    for field in ("capability_id", "goal", "step_id", "expected", "observed"):
        assert getattr(item, field), f"{field} is empty"
    assert item.status is InterventionStatus.OPEN
    assert (tmp_path / f"{item.id}.json").exists()  # outlives the process


def test_interventions_are_listed_until_resolved(tmp_path):
    store = InterventionStore(tmp_path)
    item = store.raise_request(
        session_id="s", reason=InterventionReason.STUCK, summary="stuck"
    )
    assert store.open_requests() == [item]

    item.status = InterventionStatus.RESOLVED
    store.update(item)
    assert store.open_requests() == []
