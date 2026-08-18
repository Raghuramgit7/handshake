"""Declared side-effect classes, per app archetype.

This replaces the previous approach, which inferred a control's blast radius
from its visible text ("transfer", "post", "delete" → irreversible). That was
the weakest link in the safety model and is worth spelling out, because it fails
in the direction that matters: a button labelled **"Continue"** that commits a
transfer classifies as *safe*, and the system happily presses it.

Text inference is wrong for a structural reason. Whether an action is
irreversible is a fact about the *application*, not about the wording of a
button - and the wording is chosen by whoever built the screen, often decades
ago, sometimes localised, frequently reused across screens that do very
different things. Inferring safety from an attacker-or-accident-controlled
string is the same mistake as trusting a filename.

So side-effect class is **declared** here, per archetype, keyed on the route
that performs the action plus the control that triggers it. Two consequences:

  - It is **authored and reviewed** like any other operational config, alongside
    the signature catalogue (``handshake.replay.signatures``) - the two describe
    the same product and change together.
  - It is applied at **compile time**, so a human sees the resulting `risk` on
    every step while approving the artifact. Replay then enforces the *reviewed*
    value rather than re-deriving it, which means what a reviewer approved is
    exactly what runs.

**Unknown controls default to `ELEVATED`, not `SAFE`.** A control nobody has
classified on a screen that submits a form is not something to press
optimistically. `ELEVATED` still runs, but it is excluded from automatic
recovery (a session re-establishment will not replay it), which is the
conservative reading and the one that protects against the failure this system
most needs to avoid.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlparse

from handshake.policy.engine import Risk
from handshake.surface.types import ActionType


@dataclass(frozen=True, slots=True)
class ControlRule:
    """One declared control and what pressing it does."""

    #: Path prefix of the screen the control lives on. Empty matches any screen.
    route_prefix: str
    #: Accessible name of the control, matched case-insensitively in full.
    control: str
    risk: Risk
    why: str = ""


@dataclass(slots=True)
class ArchetypeSafety:
    archetype: str
    rules: tuple[ControlRule, ...] = ()
    #: Applied when a state-committing action matches no rule. Deliberately not
    #: SAFE - see the module docstring.
    default_for_unknown: Risk = Risk.ELEVATED
    #: Per-tenant additions. A tenant that renames "Post Sub-Account" declares
    #: the new name here rather than re-recording every capability (section 3.7).
    tenant_rules: dict[str, tuple[ControlRule, ...]] = field(default_factory=dict)
    tenant: str | None = None

    def active(self) -> tuple[ControlRule, ...]:
        return self.rules + self.tenant_rules.get(self.tenant or "", ())

    def classify(
        self,
        action_type: ActionType,
        *,
        url: str = "",
        control_name: str = "",
        routes: list[str] | None = None,
    ) -> tuple[Risk, str]:
        """Return the declared risk for an action, and the reason.

        Reads and waits are structurally safe: no declaration can make an
        ``observe`` dangerous. Typing into a field commits nothing by itself - 
        it is the submit that commits, which is why only the *control* carries
        the class.
        """
        if action_type in (ActionType.READ, ActionType.WAIT_FOR, ActionType.FINISH):
            return Risk.SAFE, "read-only action"
        if action_type in (ActionType.TYPE, ActionType.SELECT):
            return Risk.SAFE, "entering a value commits nothing on its own"
        if action_type is ActionType.NAVIGATE:
            return Risk.SAFE, "navigation commits nothing"

        # Match against every document on screen, not just the top-level one.
        # In an iframe shell the top URL is the shell and the actual screen is a
        # child document, so a route-scoped rule keyed on the top URL never
        # fires - the rule looks correct and silently does nothing.
        paths = [urlparse(u).path or "/" for u in (routes or [url]) if u]
        name = control_name.strip().casefold()

        for rule in self.active():
            if rule.route_prefix and not any(
                p.startswith(rule.route_prefix) for p in paths
            ):
                continue
            if rule.control.strip().casefold() != name:
                continue
            return rule.risk, rule.why or f"declared {rule.risk.value} for {rule.control!r}"

        return (
            self.default_for_unknown,
            f"control {control_name!r} on {paths!r} is not declared; "
            f"defaulting to {self.default_for_unknown.value}",
        )


def mockbank_safety(tenant: str | None = None) -> ArchetypeSafety:
    """Declared control classes for the MockBank core.

    In production this is authored once per vendor product and reviewed, exactly
    like the signature catalogue. It is short because most controls do not
    commit anything - the interesting ones are few and known.
    """
    return ArchetypeSafety(
        archetype="mockbank-core",
        tenant=tenant,
        rules=(
            ControlRule(
                route_prefix="/login",
                control="Sign On",
                risk=Risk.SAFE,
                why="establishes a session; idempotent and safe to replay",
            ),
            ControlRule(
                route_prefix="",
                control="Search",
                risk=Risk.SAFE,
                why="read-only lookup",
            ),
            ControlRule(
                route_prefix="",
                control="Acknowledge and Continue",
                risk=Risk.SAFE,
                why="dismisses an informational interstitial",
            ),
            ControlRule(
                route_prefix="/member",
                control="Review",
                risk=Risk.SAFE,
                why="renders a confirmation screen; commits nothing",
            ),
            # Navigation. Declared rather than special-cased by role: a link
            # that performs a GET with side effects is a real pattern in legacy
            # apps ("/member/123/close" as an anchor), so "links are safe" would
            # be a hole. Enumerating them keeps the fail-closed default intact.
            ControlRule(route_prefix="", control="Member Inquiry", risk=Risk.SAFE,
                        why="menu navigation"),
            ControlRule(route_prefix="", control="Account Servicing", risk=Risk.SAFE,
                        why="menu navigation"),
            ControlRule(route_prefix="/member", control="Open Sub-Account", risk=Risk.SAFE,
                        why="navigates to the form; commits nothing"),
            ControlRule(route_prefix="", control="« Back to Inquiry", risk=Risk.SAFE,
                        why="navigation"),
            ControlRule(route_prefix="", control="« Cancel", risk=Risk.SAFE,
                        why="abandons the flow without committing"),
            ControlRule(
                route_prefix="/member",
                control="Post Sub-Account",
                risk=Risk.IRREVERSIBLE,
                why=(
                    "opens an account on the core. Not idempotent: pressing it "
                    "twice opens two accounts."
                ),
            ),
        ),
        tenant_rules={
            # Same product, renamed control. One line, no re-recording.
            "northgate": (
                ControlRule(
                    route_prefix="/member",
                    control="Submit Application",
                    risk=Risk.IRREVERSIBLE,
                    why="Northgate wording for the sub-account posting control",
                ),
            )
        },
    )
