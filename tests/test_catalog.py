"""Catalog tests.

The catalog is the point where an artifact stops being a document and becomes a
callable tool, so its guarantees are about *refusing* things as much as serving
them. Each test below covers a way a calling agent could be handed something it
should not have.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from handshake.artifact.store import save_artifact
from handshake.catalog.api import discover_capabilities, make_catalog
from handshake.artifact.schema import LifecycleState


@pytest.fixture
def catalog_root(tmp_path, monkeypatch):
    """A catalog over a temp directory, seeded from the real capabilities."""
    import shutil

    from handshake.catalog import api

    shutil.copytree("capabilities", tmp_path / "capabilities")
    monkeypatch.setattr(api, "CAPABILITY_ROOT", tmp_path / "capabilities")
    return tmp_path / "capabilities"


@pytest.fixture
def client(catalog_root):
    return TestClient(make_catalog())


def set_state(root, capability_id: str, state: LifecycleState) -> None:
    """Set lifecycle explicitly rather than depending on what is on disk."""
    artifact = next(
        a for a in discover_capabilities(root).values() if a.contract.id == capability_id
    )
    artifact.contract.lifecycle.state = state
    save_artifact(artifact, root)


def approve(root, capability_id: str) -> None:
    set_state(root, capability_id, LifecycleState.APPROVED)


# ------------------------------------------------------------------ discovery


def test_the_catalog_renders_contracts_as_tool_definitions(client):
    """No transformation layer: the contract half of an artifact *is* the tool
    definition. That is what the contract/body split bought."""
    entries = client.get("/capabilities").json()["capabilities"]
    assert entries

    tool = next(e["tool"] for e in entries if e["tool"]["name"] == "get_member_savings_balance")
    assert tool["parameters"]["type"] == "object"
    assert "member_number" in tool["parameters"]["properties"]
    assert tool["parameters"]["required"] == ["member_number"]


def test_credentials_are_never_offered_to_a_caller(client):
    """An agent asks for 'member 12345', not for an operator's password."""
    entries = client.get("/capabilities").json()["capabilities"]
    for entry in entries:
        properties = entry["tool"]["parameters"]["properties"]
        assert not any(k in properties for k in ("operator_id", "password"))


def test_declared_outcomes_are_published_so_a_caller_can_branch(client):
    """Otherwise an agent is reduced to string-matching an error message."""
    entry = next(
        e for e in client.get("/capabilities").json()["capabilities"]
        if e["tool"]["name"] == "get_member_savings_balance"
    )
    codes = {o["code"] for o in entry["business_outcomes"]}
    assert {"MEMBER_NOT_FOUND", "PERMISSION_DENIED"} <= codes


def test_blast_radius_is_visible_before_invocation(client):
    """A caller must be able to see that a capability commits, without running
    it to find out."""
    entries = {e["tool"]["name"]: e for e in client.get("/capabilities").json()["capabilities"]}
    write = entries["open_member_subaccount"]
    assert write["side_effects"] == "irreversible"
    assert write["requires_supervisor"]


def test_provenance_is_published(client):
    """A recorded capability describes a flow that demonstrably ran; an authored
    one describes a flow somebody believes runs."""
    entries = {e["tool"]["name"]: e for e in client.get("/capabilities").json()["capabilities"]}
    assert entries["get_member_savings_balance"]["provenance"] == "discovery"
    assert entries["open_member_subaccount"]["provenance"] == "hand_authored"


# ------------------------------------------------------------------- refusals


def test_an_unapproved_capability_is_listed_but_not_callable(client, catalog_root):
    """Listed, so an agent can see it exists and is pending review. Not
    callable, because a model choosing from a catalog cannot judge whether a
    recording was ever read by a human — the catalog can."""
    set_state(catalog_root, "member.savings_balance.read", LifecycleState.DRAFT)

    entries = {e["tool"]["name"]: e for e in client.get("/capabilities").json()["capabilities"]}
    assert entries["get_member_savings_balance"]["callable"] is False

    response = client.post(
        "/capabilities/member.savings_balance.read/invoke",
        json={"arguments": {"member_number": "12345"}},
    )
    assert response.status_code == 409
    assert "not approved" in response.json()["detail"]


def test_an_irreversible_capability_refuses_an_unsupervised_call(client, catalog_root):
    """An HTTP caller has no session to hand to a human, so the honest answer is
    to refuse and say what would unblock it — not to escalate into a void."""
    approve(catalog_root, "member.subaccount.open")

    response = client.post(
        "/capabilities/member.subaccount.open/invoke",
        json={"arguments": {"member_number": "12345", "product": "x", "initial_deposit": "1"}},
    )
    assert response.status_code == 423
    assert "supervisor" in response.json()["detail"]


def test_a_caller_supplying_a_credential_is_rejected(client, catalog_root):
    """Credentials come from the runtime. Accepting one from a caller would make
    the secret_ref design decorative."""
    approve(catalog_root, "member.savings_balance.read")

    response = client.post(
        "/capabilities/member.savings_balance.read/invoke",
        json={"arguments": {"member_number": "12345", "password": "hunter2"}},
    )
    assert response.status_code == 400
    assert "password" in json.dumps(response.json())


def test_an_unknown_capability_is_a_404(client):
    assert client.post("/capabilities/nope/invoke", json={"arguments": {}}).status_code == 404


def test_a_malformed_artifact_does_not_take_the_catalog_down(catalog_root, client):
    """One bad file should not make every capability undiscoverable."""
    (catalog_root / "mockbank-core" / "broken.json").write_text("{ not json")
    entries = client.get("/capabilities").json()["capabilities"]
    assert len(entries) >= 2
