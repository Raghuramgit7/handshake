"""Replay tests: locator resolution, state classification, result contract.

These are unit tests over in-memory observations. The end-to-end replay against
a live browser is exercised separately (tests/test_end_to_end.py), because the
two answer different questions: this file asks "does the resolver do the right
thing given a screen", which does not need a browser to answer.
"""

from __future__ import annotations

from handshake.artifact.schema import (
    Expectation,
    ExpectKind,
    LocatorStrategy,
    StrategyKind,
    Target,
)
from handshake.evidence.recorder import (
    EVIDENCE_ROOT,
    SCRATCH_ROOT,
    evidence_dir,
    evidence_target,
)
from handshake.replay.engine import matches
from handshake.replay.resolver import resolve
from handshake.replay.result import ReplayResult, ResultKind
from handshake.replay.signatures import StateClass, mockbank_catalogue
from handshake.surface.types import AXNode, Observation, Role


def node(node_id: str, role: Role, name: str = "", value: str | None = None,
         frame: str = "mainf", path: str = "") -> AXNode:
    return AXNode(node_id=node_id, role=role, name=name, value=value, frame=frame, path=path)


def screen(*nodes: AXNode, url: str = "http://host/search", title: str = "Member Inquiry"):
    return Observation(url=url, title=title, nodes=list(nodes))


# --------------------------------------------------------------- resolution


def test_label_proximity_finds_a_control_with_no_accessible_name():
    """The case the whole ranked-strategy design exists for."""
    obs = screen(
        node("t1", Role.CELL, "Member Number"),
        node("i1", Role.TEXTBOX, ""),
        node("b1", Role.BUTTON, "Search"),
    )
    target = Target(
        strategies=[
            LocatorStrategy(kind=StrategyKind.LABEL_PROXIMITY, confidence=0.75,
                            role="textbox", label="Member Number")
        ]
    )
    resolution = resolve(target, obs)
    assert resolution.found and resolution.node.node_id == "i1"


def test_resolution_falls_back_when_the_primary_strategy_misses():
    """A renamed button still resolves - and the fallback is reported."""
    obs = screen(
        node("t1", Role.CELL, "Member Number"),
        node("i1", Role.TEXTBOX, ""),
    )
    target = Target(
        strategies=[
            LocatorStrategy(kind=StrategyKind.ROLE_NAME, confidence=0.95,
                            role="textbox", name="Member Number Field"),
            LocatorStrategy(kind=StrategyKind.LABEL_PROXIMITY, confidence=0.75,
                            role="textbox", label="Member Number"),
        ]
    )
    resolution = resolve(target, obs)
    assert resolution.found and resolution.node.node_id == "i1"
    assert resolution.strategy.kind is StrategyKind.LABEL_PROXIMITY
    assert "did not resolve" in resolution.drift  # reported, not silent


def test_ambiguity_is_not_a_resolution():
    """Two matching controls on a banking screen means picking one is a coin
    flip. Better to fail loudly than to act on the wrong record."""
    obs = screen(
        node("b1", Role.BUTTON, "Post"),
        node("b2", Role.BUTTON, "Post"),
    )
    target = Target(
        strategies=[
            LocatorStrategy(kind=StrategyKind.ROLE_NAME, confidence=0.95,
                            role="button", name="Post")
        ]
    )
    resolution = resolve(target, obs)
    assert not resolution.found
    assert "ambiguous" in resolution.verdicts[0]


def test_disagreeing_strategies_raise_a_drift_signal():
    """Free early warning that the screen changed shape."""
    obs = screen(
        node("b1", Role.BUTTON, "Search"),
        node("b2", Role.BUTTON, "Other"),
    )
    target = Target(
        strategies=[
            LocatorStrategy(kind=StrategyKind.ROLE_NAME, confidence=0.95,
                            role="button", name="Search"),
            LocatorStrategy(kind=StrategyKind.ORDINAL_IN_ROLE, confidence=0.4,
                            role="button", index=1),
        ]
    )
    resolution = resolve(target, obs)
    assert resolution.found and resolution.node.node_id == "b1"  # higher confidence wins
    assert "disagree" in resolution.drift


def test_label_proximity_does_not_reach_across_the_page():
    """An unbounded search silently adopts an unrelated control much further
    down - which resolves successfully and does the wrong thing."""
    obs = screen(
        node("t1", Role.CELL, "Member Number"),
        *[node(f"pad{i}", Role.CELL, f"filler {i}") for i in range(12)],
        node("i1", Role.TEXTBOX, ""),
    )
    target = Target(
        strategies=[
            LocatorStrategy(kind=StrategyKind.LABEL_PROXIMITY, confidence=0.75,
                            role="textbox", label="Member Number")
        ]
    )
    assert not resolve(target, obs).found


# ----------------------------------------------------------- classification


def test_record_not_found_is_a_business_outcome_not_a_failure():
    """'No such member' is an answer. A caller told FAILURE would page someone;
    told MEMBER_NOT_FOUND, it tells the member."""
    obs = screen(node("m", Role.TEXT, "No member found for 99999."))
    state = mockbank_catalogue().classify(obs)
    assert state.kind is StateClass.BUSINESS_OUTCOME
    assert state.code == "MEMBER_NOT_FOUND"


def test_permission_denial_is_a_business_outcome():
    obs = screen(node("m", Role.TEXT, "ACCESS RESTRICTED"))
    assert mockbank_catalogue().classify(obs).code == "PERMISSION_DENIED"


def test_session_expiry_is_recoverable_not_terminal():
    obs = screen(node("m", Role.TEXT, "Your session has timed out. Please sign on again."))
    assert mockbank_catalogue().classify(obs).kind is StateClass.RECOVERABLE


def test_the_ordinary_sign_on_page_is_not_an_exceptional_state():
    """Regression. An earlier signature matched the login page's own header,
    so every sign-in flow classified its legitimate first screen as a session
    expiry. A signature must distinguish the exceptional case from the
    identical-looking legitimate one."""
    obs = screen(node("h", Role.TEXT, "RIVERBEND CORE | OPERATOR SIGN ON"),
                 node("t", Role.CELL, "Operator ID"))
    assert mockbank_catalogue().classify(obs).kind is StateClass.NORMAL


def test_a_tenant_override_replaces_a_signature_without_re_recording():
    """section 3.7: a rebranded message is a one-line config change, not a
    re-recording of every capability for that tenant."""
    obs = screen(node("m", Role.TEXT, "Member not on file"))

    assert mockbank_catalogue().classify(obs).kind is StateClass.NORMAL
    tenant = mockbank_catalogue(tenant="northgate").classify(obs)
    assert tenant.kind is StateClass.BUSINESS_OUTCOME
    assert tenant.code == "MEMBER_NOT_FOUND"


def test_an_app_fault_is_a_hard_failure():
    obs = screen(node("m", Role.TEXT, "Unhandled exception at line 42"))
    assert mockbank_catalogue().classify(obs).kind is StateClass.HARD_FAILURE


# ------------------------------------------------------------- expectations


def test_url_contains_expectation():
    before = screen(url="http://host/login")
    after = screen(url="http://host/shell")
    assert matches(Expectation(kind=ExpectKind.URL_CONTAINS, contains="/shell"), after, before)
    assert not matches(Expectation(kind=ExpectKind.URL_CONTAINS, contains="/shell"), before)


def test_text_appears_expectation():
    obs = screen(node("h", Role.TEXT, "MEMBER DETAIL"))
    assert matches(Expectation(kind=ExpectKind.TEXT_APPEARS, text="member detail"), obs)
    assert not matches(Expectation(kind=ExpectKind.TEXT_APPEARS, text="ACCESS RESTRICTED"), obs)


# ---------------------------------------------------------- result contract


def test_a_business_outcome_is_not_ok():
    """The flow ran correctly; it did not produce what the caller asked for.
    Conflating the two is what makes a caller unable to tell 'the bank says no'
    from 'our automation is broken'."""
    result = ReplayResult(
        kind=ResultKind.BUSINESS_OUTCOME,
        capability_id="c",
        run_id="r",
        outcome_code="MEMBER_NOT_FOUND",
    )
    assert not result.ok
    assert result.to_json()["outcome"]["code"] == "MEMBER_NOT_FOUND"


def test_success_evidence_records_output_names_never_values():
    """Extracted values go to the caller. Evidence records that an output was
    produced, not what it was - it is regulated data."""
    result = ReplayResult(
        kind=ResultKind.SUCCESS,
        capability_id="c",
        run_id="r",
        outputs={"savings_balance": "$4,823.19"},
    )
    payload = result.to_json()
    assert payload["outputs"] == ["savings_balance"]
    assert "4,823.19" not in str(payload)


def test_a_failure_reports_step_expected_and_observed():
    """section 3.3: 'what step, what was expected, what was observed'."""
    result = ReplayResult(
        kind=ResultKind.FAILURE,
        capability_id="c",
        run_id="r",
        failed_step="s4",
        expected="text 'MEMBER DETAIL' on screen",
        observed="url=.../search screen='No member found'",
    )
    failure = result.to_json()["failure"]
    assert failure["step"] == "s4" and failure["expected"] and failure["observed"]


# --------------------------------------------------------- evidence hygiene


def test_the_recorder_scrubs_registered_secrets(tmp_path):
    """Defence in depth, and warranted: a credential written into committed
    evidence stays in the git history after the file is deleted.

    Capture-time redaction covers what is read off a screen. It does not cover
    a credential arriving by another route - and two did: the natural-language
    goal a human types to start discovery, and the model's own narration of
    what it is doing.
    """
    import json

    from handshake.evidence.recorder import RunRecorder

    recorder = RunRecorder(run_id="t", kind="replay", root=tmp_path)
    recorder.register_secrets("demo1234")
    recorder.event("step", why="Type password demo1234 into the field", n=1)
    recorder.artifact_json({"nested": {"list": ["password is demo1234"]}}, "s.json")
    recorder.close()

    log = (tmp_path / "t" / "run.jsonl").read_text()
    assert "demo1234" not in log
    assert json.loads((tmp_path / "t" / "s.json").read_text())["nested"]["list"][0].endswith(
        "[redacted]"
    )


def test_the_recorder_scrubs_regulated_patterns_without_being_told(tmp_path):
    """Account numbers and SSNs are caught by shape, not by registration - 
    nobody has to remember to declare them."""
    from handshake.evidence.recorder import RunRecorder

    recorder = RunRecorder(run_id="t2", kind="replay", root=tmp_path)
    recorder.event("screen", text="Account 0001-12345-S01 SSN 123-45-6789")
    recorder.close()

    log = (tmp_path / "t2" / "run.jsonl").read_text()
    assert "0001-12345-S01" not in log
    assert "123-45-6789" not in log


def test_ad_hoc_runs_stay_out_of_the_committed_evidence_set(monkeypatch):
    """``evidence/`` is a deliverable, so a demo run must not add to it.

    The failure this prevents is not a crash - it is a reviewer running the
    README and finding our curated evidence directory full of their own runs,
    with one un-renamed leftover already committed by the same mistake.
    """
    monkeypatch.delenv("HANDSHAKE_EVIDENCE_RUN", raising=False)
    run_id, root = evidence_target("replay")

    assert root == SCRATCH_ROOT
    assert run_id.startswith("replay-")
    assert evidence_dir(run_id) == SCRATCH_ROOT / run_id


def test_a_named_run_lands_beside_the_committed_set(monkeypatch, tmp_path):
    """``make_evidence.sh`` names each run, so the deliverable is produced
    under its final name rather than renamed by hand afterwards."""
    monkeypatch.setenv("HANDSHAKE_EVIDENCE_RUN", "replay-01-success")
    run_id, root = evidence_target("replay")

    assert (run_id, root) == ("replay-01-success", EVIDENCE_ROOT)
