"""Surface tests — a real browser against a real server.

These assert the properties the rest of the system is built on. If any of them
break, artifacts stop being replayable and the failure would otherwise show up
much later, as mysterious flakiness.
"""

from __future__ import annotations

import pytest

from handshake.surface.playwright_surface import PlaywrightWebSurface
from handshake.surface.types import Action, ActionType, Role

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def surface():
    s = await PlaywrightWebSurface.launch(headless=True)
    try:
        yield s
    finally:
        await s.close()


async def sign_in(surface: PlaywrightWebSurface, base: str) -> None:
    await surface.act(Action(type=ActionType.NAVIGATE, url=f"{base}/login"))
    obs = await surface.observe(screenshot=False)
    boxes = [n for n in obs.nodes if n.role == Role.TEXTBOX]
    button = next(n for n in obs.nodes if n.role == Role.BUTTON)
    await surface.act(Action(type=ActionType.TYPE, node_id=boxes[0].node_id, value="jsmith"))
    await surface.act(Action(type=ActionType.TYPE, node_id=boxes[1].node_id, value="pw"))
    await surface.act(Action(type=ActionType.CLICK, node_id=button.node_id))

    # Wait on an observable fact, never a sleep. The shell's child frames load
    # after the parent document, so "signed in" means "the content frame is
    # observable", not "the click returned".
    landed = await surface.wait_until(
        lambda o: any(n.frame == "mainf" for n in o.nodes), timeout_s=10
    )
    assert landed is not None, "shell frames never became observable after sign-in"


async def test_observation_spans_every_frame(surface, live_app):
    """Content lives in a child document. An observation that only reads the
    root frame sees an empty screen — a quiet, expensive failure."""
    await sign_in(surface, live_app)
    obs = await surface.observe(screenshot=False)
    frames = {n.frame for n in obs.nodes}
    assert "navf" in frames and "mainf" in frames


async def test_the_search_input_has_no_accessible_name(surface, live_app):
    """The premise of the multi-strategy resolver: role+name cannot resolve this
    control, so a lower-confidence strategy must."""
    await sign_in(surface, live_app)
    obs = await surface.observe(screenshot=False)
    box = next(n for n in obs.nodes if n.role == Role.TEXTBOX and n.frame == "mainf")
    assert box.name == ""
    assert box.path  # ...but it does have a structural path to fall back on


async def test_the_submit_button_does_resolve_by_name(surface, live_app):
    """The other half of the asymmetry."""
    await sign_in(surface, live_app)
    obs = await surface.observe(screenshot=False)
    assert any(
        n.role == Role.BUTTON and n.name.strip() == "Search" for n in obs.nodes
    )


async def test_can_act_on_a_node_inside_a_child_frame(surface, live_app):
    """Geometry resolves in main-frame coordinates across the iframe boundary,
    so real input lands on the right control."""
    await sign_in(surface, live_app)
    obs = await surface.observe(screenshot=False)
    box = next(n for n in obs.nodes if n.role == Role.TEXTBOX and n.frame == "mainf")
    button = next(
        n for n in obs.nodes if n.role == Role.BUTTON and n.name.strip() == "Search"
    )

    assert (await surface.act(Action(ActionType.TYPE, node_id=box.node_id, value="12345"))).ok
    assert (await surface.act(Action(ActionType.CLICK, node_id=button.node_id))).ok

    after = await surface.wait_until(
        lambda o: any("MEMBER DETAIL" in n.name for n in o.text_nodes()), timeout_s=10
    )
    assert after is not None, "never reached the member detail screen"
    assert any("4,823.19" in n.name for n in after.text_nodes())


async def test_node_ids_do_not_survive_re_observation(surface, live_app):
    """Node ids are cursors into a live screen, not identities. This is why an
    artifact stores *descriptions* of controls and never a node id."""
    await sign_in(surface, live_app)
    first = await surface.observe(screenshot=False)
    stale = next(n for n in first.nodes if n.role == Role.TEXTBOX).node_id

    await surface.act(Action(type=ActionType.NAVIGATE, url=f"{live_app}/search"))
    await surface.observe(screenshot=False)

    result = await surface.act(Action(type=ActionType.TYPE, node_id=stale, value="x"))
    assert not result.ok
    assert "no node" in (result.error or "")


async def test_typing_replaces_rather_than_appends(surface, live_app):
    """Legacy forms round-trip the previous value back into the field; typing
    without clearing silently produces '1234512345'."""
    await sign_in(surface, live_app)
    obs = await surface.observe(screenshot=False)
    box = next(n for n in obs.nodes if n.role == Role.TEXTBOX and n.frame == "mainf")
    button = next(n for n in obs.nodes if n.role == Role.BUTTON and n.name.strip() == "Search")

    await surface.act(Action(ActionType.TYPE, node_id=box.node_id, value="99999"))
    await surface.act(Action(ActionType.CLICK, node_id=button.node_id))

    # Wait on something only the POST can produce. Waiting for "the field
    # contains 99999" would match the *pre-submit* page — we just typed that
    # value — so the wait would return instantly, hand back a doomed node, and
    # the in-flight navigation would then destroy it. A post-condition must be
    # discriminating: false before the action, true after. See DECISIONS D-011.
    obs = await surface.wait_until(
        lambda o: any("No member found for 99999." in n.name for n in o.text_nodes()),
        timeout_s=10,
    )
    assert obs is not None, "search for a missing member did not report not-found"
    box = next(n for n in obs.nodes if n.role == Role.TEXTBOX and n.frame == "mainf")
    assert box.value == "99999"  # the app echoed it back into the field

    await surface.act(Action(ActionType.TYPE, node_id=box.node_id, value="12345"))
    obs = await surface.observe(screenshot=False)
    box = next(n for n in obs.nodes if n.role == Role.TEXTBOX and n.frame == "mainf")
    assert box.value == "12345"


async def test_surface_offers_no_way_to_click_a_raw_coordinate():
    """A structural guarantee, not a convention: if a caller could click (x, y),
    unreplayable artifacts would be expressible."""
    from handshake.surface.types import Action as A

    assert not hasattr(A, "x") and not hasattr(A, "y")
    assert "x" not in A.__slots__ and "y" not in A.__slots__


async def test_a_value_is_never_its_own_label(surface, live_app):
    """The load-bearing half of label detection, against the real screen.

    A locator anchored on a value only ever finds the record it was recorded
    against — and it passes every test run against that record, which is what
    makes it dangerous. Each balance on this screen must be anchored on the
    text beside it, never on the number itself.
    """
    from handshake.discovery.loop import find_label_for

    await sign_in(surface, live_app)
    obs = await surface.observe(screenshot=False)
    box = next(n for n in obs.nodes if n.role == Role.TEXTBOX and n.frame == "mainf")
    button = next(n for n in obs.nodes if n.role == Role.BUTTON and n.name.strip() == "Search")
    await surface.act(Action(ActionType.TYPE, node_id=box.node_id, value="12345"))
    await surface.act(Action(ActionType.CLICK, node_id=button.node_id))

    detail = await surface.wait_until(
        lambda o: any("MEMBER DETAIL" in n.name for n in o.text_nodes()), timeout_s=10
    )
    assert detail is not None

    balances = [n for n in detail.text_nodes() if "4,823.19" in n.name]
    assert balances, "the balance is not on screen"

    labels = {find_label_for(detail, n) for n in balances}
    assert labels, "no label was found for any balance node"
    for label in labels:
        assert "4,823" not in label          # never the value itself
        assert any(c.isalpha() for c in label)
        assert "Savings" in label            # the summary row and the grid both say so

    # The summary row carries the more distinctive anchor, and is what the
    # compiler records when the model reads that node.
    assert find_label_for(detail, balances[-1]) == "Savings Balance"
