"""State classification - how replay recognises an exceptional screen without a
model.

Brief section 3.3 requires replay to detect validation errors, "record not found",
permission denials, unexpected dialogs, session timeouts, and slow or failed
loads - **with no LLM in the loop**. So the knowledge of what those screens look
like has to come from somewhere else, and it cannot be improvised at replay time.

The answer is a declarative catalogue of **signatures**, and the key decision is
where it lives: at the **app archetype**, not inside an individual recording.

Putting signatures in a recording would mean every capability independently
re-learns that this product renders validation failures in a red box at the top
of the frame - dozens of copies, drifting apart, each one only as good as the
run that produced it. At the archetype level, one catalogue serves every
capability for that product, and it is reviewable on its own terms.

It is also the natural attachment point for per-tenant and per-version overrides
(section 3.7). A tenant that rebrands "No member found" to "Member not on file" needs to
change one entry, not re-record every capability. So one component answers both
the error-taxonomy requirement and part of the multi-tenant one.

Signatures match on **screen text**, not HTTP status. That is not a shortcut: the
mock app - like its real-world ancestors - returns HTTP 200 for not-found,
permission-denied, and validation errors alike, and bounces to a normal-looking
login page when a session expires. Status codes simply do not carry this
information in legacy back-office software.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum

from handshake.surface.types import Observation


class StateClass(StrEnum):
    NORMAL = "normal"
    #: An expected answer the caller must be told about. Ends the run.
    BUSINESS_OUTCOME = "business_outcome"
    #: Replay handles it internally and reports it. Does not end the run.
    RECOVERABLE = "recoverable"
    #: Stop and surface a debuggable error.
    HARD_FAILURE = "hard_failure"


@dataclass(frozen=True, slots=True)
class Signature:
    code: str
    kind: StateClass
    #: Case-insensitive regex over the screen's visible text.
    pattern: re.Pattern[str]
    description: str = ""

    def search(self, text: str) -> re.Match[str] | None:
        return self.pattern.search(text)


def sig(code: str, kind: StateClass, pattern: str, description: str = "") -> Signature:
    return Signature(code, kind, re.compile(pattern, re.IGNORECASE), description)


@dataclass(slots=True)
class ClassifiedState:
    kind: StateClass
    code: str = ""
    detail: str = ""


@dataclass(slots=True)
class SignatureCatalogue:
    """The signatures for one app archetype, plus optional tenant overrides."""

    archetype: str
    signatures: list[Signature] = field(default_factory=list)
    #: Tenant-specific additions and replacements, keyed by tenant id. A tenant
    #: entry with an existing code *replaces* the base one, which is what makes
    #: a rebranded message a one-line change rather than a re-recording.
    tenant_overrides: dict[str, list[Signature]] = field(default_factory=dict)
    tenant: str | None = None

    def active(self) -> list[Signature]:
        if not self.tenant or self.tenant not in self.tenant_overrides:
            return self.signatures
        overrides = self.tenant_overrides[self.tenant]
        overridden = {s.code for s in overrides}
        return [s for s in self.signatures if s.code not in overridden] + overrides

    def classify(self, obs: Observation) -> ClassifiedState:
        """Classify a screen.

        Ordering is significant: business outcomes are checked before
        recoverable conditions, because a screen can look like both. A
        permission wall reached *after* a session refresh is still a permission
        denial, and treating it as "retry the session" would loop.
        """
        text = " \n".join(n.name for n in obs.nodes if n.name)

        for wanted in (
            StateClass.BUSINESS_OUTCOME,
            StateClass.RECOVERABLE,
            StateClass.HARD_FAILURE,
        ):
            for signature in self.active():
                if signature.kind is not wanted:
                    continue
                if (match := signature.search(text)) is not None:
                    return ClassifiedState(
                        kind=signature.kind,
                        code=signature.code,
                        detail=match.group(0).strip()[:200] or signature.description,
                    )
        return ClassifiedState(kind=StateClass.NORMAL)


def mockbank_catalogue(tenant: str | None = None) -> SignatureCatalogue:
    """Signatures for the MockBank core.

    In production this would be authored once per vendor product and reviewed
    like any other operational config - not inferred, and not per-capability.
    """
    return SignatureCatalogue(
        archetype="mockbank-core",
        tenant=tenant,
        signatures=[
            # ---- business outcomes: legitimate answers, not errors
            sig(
                "MEMBER_NOT_FOUND",
                StateClass.BUSINESS_OUTCOME,
                r"no member found for\s*\S*",
                "The member number does not exist in the core.",
            ),
            sig(
                "PERMISSION_DENIED",
                StateClass.BUSINESS_OUTCOME,
                r"(access restricted|not authorized to view member)",
                "The operator may not view this record.",
            ),
            sig(
                "VALIDATION_ERROR",
                StateClass.BUSINESS_OUTCOME,
                r"must be exactly \d+ digits",
                "The form rejected the supplied value.",
            ),
            # ---- recoverable: handled internally, reported
            # Matches the expiry *banner*, not the sign-on page.
            #
            # An earlier version matched "operator sign on" - the login page's
            # own header - and so classified the legitimate first screen of every
            # sign-in flow as a session expiry. A signature has to distinguish
            # the exceptional case from the identical-looking legitimate one:
            # "which screen am I on" is not the same question as "is this screen
            # a problem". Here the app renders the banner only on expiry, so the
            # banner is the signal and the page is not.
            sig(
                "session_expired",
                StateClass.RECOVERABLE,
                r"session has timed out",
                "The session expired mid-flow; the app bounced to sign-on.",
            ),
            sig(
                "interstitial",
                StateClass.RECOVERABLE,
                r"(terms of service have been updated|please acknowledge to continue)",
                "An unexpected confirmation page was interposed.",
            ),
            sig(
                "transient_error",
                StateClass.RECOVERABLE,
                r"(temporarily unavailable|please try again|service busy)",
                "A transient application error.",
            ),
            # ---- hard failures: stop and surface
            sig(
                "APP_ERROR",
                StateClass.HARD_FAILURE,
                r"(unhandled exception|system error|stack trace|server error)",
                "The application faulted.",
            ),
        ],
        tenant_overrides={
            # Illustrative: the same vendor product, rebranded by a tenant. One
            # entry changes, no capability is re-recorded. Exercised by a test.
            "northgate": [
                sig(
                    "MEMBER_NOT_FOUND",
                    StateClass.BUSINESS_OUTCOME,
                    r"member not on file",
                    "Northgate wording for a missing member.",
                )
            ]
        },
    )
