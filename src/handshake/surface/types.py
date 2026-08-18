"""The vocabulary every surface speaks.

This module is the seam described in brief section 3.7: *"what's the seam between how we
perceive/act on a surface and the recorded flow?"* Everything above it - the
agent loop, the compiler, the replay engine - is written against these types and
knows nothing about browsers, DOM, or Playwright.

The central choice (docs/DECISIONS.md D-004) is that a surface is perceived as a
graph of **accessibility nodes**, not as a DOM and not as pixels:

  - A DOM does not exist on a native desktop app, and on a legacy web app it is
    table soup with no stable hooks.
  - Pixel coordinates are not durable. A recorded ``click(412, 257)`` breaks on a
    different window size, zoom level, font stack, or tenant theme - and the
    brief guarantees tenants differ in exactly those ways. Since the entire
    premise is record-once / replay-many, a targeting primitive that cannot
    survive being written down is disqualified.
  - Role + name + value + hierarchy is what a human operator actually perceives,
    and it is what macOS AX and Windows UI Automation expose natively. So the
    same vocabulary carries to a desktop implementation.

Coordinates still exist, but only ever as a *transient* detail: resolved fresh
from a node at the moment of acting, never stored in an artifact.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class Role(StrEnum):
    """The subset of accessibility roles this system reasons about.

    Deliberately small. These are the roles that appear in back-office CRUD
    screens; anything else arrives as ``Role.OTHER`` with its raw role preserved
    on the node, so nothing is silently lost.
    """

    BUTTON = "button"
    LINK = "link"
    TEXTBOX = "textbox"
    CHECKBOX = "checkbox"
    RADIO = "radio"
    COMBOBOX = "combobox"
    LISTBOX = "listbox"
    OPTION = "option"
    HEADING = "heading"
    TEXT = "text"
    CELL = "cell"
    ROW = "row"
    TABLE = "table"
    IMAGE = "image"
    DIALOG = "dialog"
    ALERT = "alert"
    FORM = "form"
    GROUP = "group"
    DOCUMENT = "document"
    OTHER = "other"


# Roles a human can actually operate. Used to decide what to show the model and
# what may legally be the target of an interaction.
INTERACTIVE_ROLES: frozenset[Role] = frozenset(
    {
        Role.BUTTON,
        Role.LINK,
        Role.TEXTBOX,
        Role.CHECKBOX,
        Role.RADIO,
        Role.COMBOBOX,
        Role.LISTBOX,
        Role.OPTION,
    }
)


@dataclass(frozen=True, slots=True)
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def center(self) -> tuple[float, float]:
        return (self.x + self.width / 2, self.y + self.height / 2)


@dataclass(slots=True)
class AXNode:
    """One perceivable control or piece of content.

    ``node_id`` is a handle valid **only within the observation that produced
    it**. It is a cursor into a live screen, not an identity that survives across
    renders - which is why it never appears in a capability artifact. Artifacts
    store *descriptions* of how to find a node again (see
    ``handshake.artifact``), never a node id.
    """

    node_id: str
    role: Role
    name: str = ""
    value: str | None = None
    raw_role: str = ""
    frame: str = "main"
    # Structural position within its frame, e.g. "table[2]/tr[3]/td[2]/input[1]".
    # The last-resort locator strategy, and the only one that works when a
    # control has no accessible name at all.
    path: str = ""
    disabled: bool = False
    focused: bool = False
    # Populated lazily: resolving geometry for every node on every observation is
    # wasteful when only a handful are ever acted upon.
    rect: Rect | None = None
    attrs: dict[str, str] = field(default_factory=dict)

    @property
    def interactive(self) -> bool:
        return self.role in INTERACTIVE_ROLES and not self.disabled

    def describe(self) -> str:
        """One-line rendering for model context and logs."""
        bits = [f"[{self.node_id}]", self.role.value]
        if self.name:
            bits.append(f'"{self.name}"')
        if self.value:
            bits.append(f"= {self.value!r}")
        if self.disabled:
            bits.append("(disabled)")
        return " ".join(bits)


@dataclass(slots=True)
class Observation:
    """A single perception of the surface: everything a human could see now."""

    url: str
    title: str
    nodes: list[AXNode]
    #: URL of every document on screen, outermost first. With an iframe shell the
    #: top-level URL is the *shell* ("/shell") while the screen the operator is
    #: actually looking at lives in a child document ("/member/12345"). Any route
    #: check that reads only `url` therefore asks the wrong question - which is
    #: how a declared, route-scoped safety rule silently failed to match.
    frame_urls: list[str] = field(default_factory=list)
    #: frame label -> that document's URL. Lets a control be classified against
    #: the document it lives in rather than against whatever the shell happens
    #: to be showing, which races while a child frame is still navigating.
    frame_map: dict[str, str] = field(default_factory=dict)
    # PNG bytes. Carried for model context, tie-breaking between ambiguous
    # nodes, and failure evidence - never for targeting.
    screenshot: bytes | None = None
    captured_at: float = 0.0

    def routes(self, node: "AXNode | None" = None) -> list[str]:
        """URLs to match a policy or signature rule against.

        Given a node, its own document comes first: a control is governed by the
        screen it is on, not by whichever sibling frame finished loading last.
        Without a node, every document on screen is offered.
        """
        every = [self.url, *self.frame_urls] if self.frame_urls else [self.url]
        if node is not None and (own := self.frame_map.get(node.frame)):
            return [own, *[u for u in every if u != own]]
        return every

    def by_id(self, node_id: str) -> AXNode | None:
        return next((n for n in self.nodes if n.node_id == node_id), None)

    def interactive(self) -> list[AXNode]:
        return [n for n in self.nodes if n.interactive]

    def text_nodes(self) -> list[AXNode]:
        return [n for n in self.nodes if n.role in (Role.TEXT, Role.CELL, Role.HEADING)]


class ActionType(StrEnum):
    """The complete action space.

    Small on purpose. Every member is (a) something a human operator does and
    (b) expressible against an AX node rather than a coordinate, so every action
    the model takes during discovery is recordable by construction.
    """

    CLICK = "click"
    TYPE = "type"
    SELECT = "select"
    NAVIGATE = "navigate"
    READ = "read"
    WAIT_FOR = "wait_for"
    FINISH = "finish"


@dataclass(slots=True)
class Action:
    type: ActionType
    node_id: str | None = None
    value: str | None = None
    url: str | None = None
    # Free-text rationale from the model. Recorded as provenance in the trace and
    # carried into the artifact as step documentation for human reviewers.
    reason: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ActionResult:
    ok: bool
    action: Action
    # For READ actions: the text extracted.
    extracted: str | None = None
    error: str | None = None
    # Set when the executor's policy chokepoint refused the action.
    refused_by_policy: bool = False


class SurfaceError(RuntimeError):
    """Raised when the surface cannot carry out a structurally valid action."""


class NodeNotFound(SurfaceError):
    def __init__(self, node_id: str) -> None:
        super().__init__(f"no node {node_id!r} in the current observation")
        self.node_id = node_id
