"""The policy chokepoint.

Every action — LLM-driven during discovery, artifact-driven during replay —
passes through ``PolicyEngine.check`` before it reaches a surface. One
enforcement point, evaluated identically in both modes.

That symmetry is the design's main claim. Guardrails expressed in a prompt are
advisory: the model can be talked out of them, and they do not exist at all
during replay, when there is no model. Guardrails at the executor are neither
optional nor mode-specific.

Brief §3.4 asks for two things and leaves the treatment of the second to us:

  - an explicit, configurable allowlist over **routes and action types**
  - a distinction between safe/reversible and risky/irreversible actions, handled
    "conservatively — block, require confirmation, or flag — your call, justify it"

Our answer, justified in REPORT.md §6: **risky actions are blocked during
autonomous replay and escalated to a human**, rather than flagged-and-continued.
A flag that nobody reads before the money moves is not a control. Escalation is
the conservative reading of "conservative", and the escalation machinery exists
anyway for §3.6, so this costs one code path rather than a new subsystem.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlparse

from handshake.surface.types import Action, ActionType


class Risk(StrEnum):
    SAFE = "safe"          # reversible, read-only or idempotent
    ELEVATED = "elevated"  # writes state, but recoverable
    IRREVERSIBLE = "irreversible"  # moves money, closes accounts, sends notices


class Decision(StrEnum):
    ALLOW = "allow"
    ESCALATE = "escalate"  # needs a human before proceeding
    BLOCK = "block"        # outside the allowlist; never permitted


@dataclass(frozen=True, slots=True)
class PolicyVerdict:
    decision: Decision
    risk: Risk
    reason: str

    @property
    def allowed(self) -> bool:
        return self.decision is Decision.ALLOW


@dataclass(slots=True)
class Policy:
    """Configuration. Deliberately data, not code, so a tenant can carry its own.

    ``allowed_origins`` and ``allowed_path_prefixes`` are separate because the
    interesting failure is not "the agent wandered to another site" (rare and
    obvious) but "the agent wandered to /admin on the *right* site" (plausible
    and serious).
    """

    allowed_origins: frozenset[str] = frozenset()
    allowed_path_prefixes: tuple[str, ...] = ("/",)
    denied_path_prefixes: tuple[str, ...] = ()
    allowed_actions: frozenset[ActionType] = frozenset(ActionType)

    # Control names matching these markers are treated as irreversible whatever
    # the flow says. Matched case-insensitively as substrings of the accessible
    # name, because that is the text a human operator would have read before
    # clicking.
    irreversible_markers: tuple[str, ...] = (
        "transfer",
        "post ",
        "submit payment",
        "close account",
        "delete",
        "remove",
        "issue check",
        "wire",
        "disburse",
        "authorize",
        "confirm payment",
    )
    elevated_markers: tuple[str, ...] = (
        "save",
        "update",
        "create",
        "open account",
        "submit",
        "apply",
    )

    # When False, a risky action is escalated rather than executed. Discovery
    # runs set this True only under an explicit operator-present flag.
    allow_risky_without_human: bool = False

    extra_notes: dict[str, str] = field(default_factory=dict)


class PolicyEngine:
    def __init__(self, policy: Policy) -> None:
        self.policy = policy

    # ------------------------------------------------------------------ risk

    def classify(self, action: Action, *, control_name: str = "") -> Risk:
        """Classify an action's blast radius.

        Read-only actions are structurally safe: no marker list can make an
        ``observe`` dangerous. For anything that commits, the control's own
        visible text is the evidence — which is exactly what the human operator
        was going on.
        """
        if action.type in (ActionType.READ, ActionType.WAIT_FOR, ActionType.FINISH):
            return Risk.SAFE
        if action.type in (ActionType.TYPE, ActionType.SELECT):
            # Typing into a field commits nothing by itself.
            return Risk.SAFE
        if action.type is ActionType.NAVIGATE:
            return Risk.SAFE

        name = (control_name or "").strip().lower()
        if any(marker in name for marker in self.policy.irreversible_markers):
            return Risk.IRREVERSIBLE
        if any(marker in name for marker in self.policy.elevated_markers):
            return Risk.ELEVATED
        return Risk.SAFE

    # ----------------------------------------------------------------- check

    def check(
        self,
        action: Action,
        *,
        current_url: str = "",
        control_name: str = "",
    ) -> PolicyVerdict:
        risk = self.classify(action, control_name=control_name)

        if action.type not in self.policy.allowed_actions:
            return PolicyVerdict(
                Decision.BLOCK, risk, f"action type {action.type} is not in the allowlist"
            )

        # Navigation is checked against its destination; everything else against
        # where we already are, since an in-page action cannot change origin.
        target = action.url if action.type is ActionType.NAVIGATE else current_url
        if target:
            verdict = self._check_url(target, risk)
            if verdict is not None:
                return verdict

        if risk is Risk.IRREVERSIBLE and not self.policy.allow_risky_without_human:
            return PolicyVerdict(
                Decision.ESCALATE,
                risk,
                f"irreversible control {control_name!r} requires human authorisation",
            )

        return PolicyVerdict(Decision.ALLOW, risk, "within policy")

    def _check_url(self, url: str, risk: Risk) -> PolicyVerdict | None:
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}" if parsed.scheme else ""

        if self.policy.allowed_origins and origin not in self.policy.allowed_origins:
            return PolicyVerdict(
                Decision.BLOCK, risk, f"origin {origin!r} is not in the allowlist"
            )

        path = parsed.path or "/"
        if any(path.startswith(p) for p in self.policy.denied_path_prefixes):
            return PolicyVerdict(Decision.BLOCK, risk, f"path {path!r} is explicitly denied")
        if not any(path.startswith(p) for p in self.policy.allowed_path_prefixes):
            return PolicyVerdict(
                Decision.BLOCK, risk, f"path {path!r} is not in the allowlist"
            )
        return None


def default_policy(base_url: str) -> Policy:
    """A sane starting policy for the mock app.

    ``/logout`` is denied outright: an agent that signs itself out mid-flow
    produces a confusing cascade of session-expiry conditions downstream, and
    there is no legitimate reason for a capability to do it.
    """
    parsed = urlparse(base_url)
    return Policy(
        allowed_origins=frozenset({f"{parsed.scheme}://{parsed.netloc}"}),
        allowed_path_prefixes=("/login", "/shell", "/nav", "/search", "/member"),
        denied_path_prefixes=("/logout",),
    )
