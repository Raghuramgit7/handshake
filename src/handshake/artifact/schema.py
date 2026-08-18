"""The capability artifact - the centre of this system.

Brief section 3.2: *"Think of it as a capability an AI agent can call - so it needs a
clear contract, not just a step list... Design the schema deliberately; it's a
focal point of the evaluation."*

The document has two halves, and the split is the main structural decision:

  **contract** - what a *caller* needs: name, typed inputs and outputs,
  preconditions, the side-effect class, and the business outcomes it can legally
  return. This is also what a human reviewer reads to approve it. It is small
  enough to read in one sitting and contains no locators.

  **body** - how it is actually done: ordered steps, ranked locator strategies,
  per-step expectations, the checkpoint, extraction rules.

Why split them at all? Because "agent-invocable" and "human-reviewable" pull in
opposite directions. An agent wants a tight typed signature; a reviewer approving
a capability that touches member money wants to see every step. Merging the two
produces a document that serves neither. Split, the contract can be published
directly as a tool definition (its JSON Schema is generated from these models),
while the body stays available for review and diffing.

Four commitments encoded here, each defended in REPORT.md section 2:

1. **Every step carries its own expectation.** So "what step, what was expected,
   what was observed" (section 3.3) falls out mechanically rather than being
   reconstructed after a failure.

2. **A target is a ranked list of strategies, never one selector.** The mock app
   regenerates every control id on every render and leaves inputs with no
   accessible name, which is representative rather than adversarial. Recording
   several independent descriptions and resolving in confidence order is the
   only thing that survives that - and when strategies disagree at replay time,
   the disagreement is a free drift signal.

3. **No observed value is ever stored.** Steps reference ``$param``; extraction
   stores a locator and a type. A literal balance or member id in an artifact is
   a bug, not a convenience. Parameterisation is therefore a privacy mechanism as
   much as an ergonomic one - it is what stops the member who happened to be used
   during recording from living forever in the repository.

4. **Artifacts key on an app archetype and version range, not a tenant.** A
   capability belongs to a vendor product; tenants attach as overrides. Keying on
   a tenant would mean re-recording the same flow hundreds of times, which section 3.7
   explicitly calls out as the thing to avoid.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SCHEMA_VERSION = "1.0"


class Strict(BaseModel):
    """Reject unknown fields everywhere.

    A versioned document that silently accepts unrecognised keys cannot be
    migrated safely: you can never tell a typo from a field written by a newer
    producer. Loud failure is the cheaper error here.
    """

    model_config = ConfigDict(extra="forbid")


# --------------------------------------------------------------------- targets


class StrategyKind(StrEnum):
    """How to find a control again, in descending order of durability."""

    ROLE_NAME = "role_name"
    LABEL_PROXIMITY = "label_proximity"
    TEXT_EQUALS = "text_equals"
    ORDINAL_IN_ROLE = "ordinal_in_role"
    STRUCTURAL_PATH = "structural_path"


class LocatorStrategy(Strict):
    kind: StrategyKind
    confidence: float = Field(ge=0.0, le=1.0)

    role: str | None = None
    name: str | None = None
    #: For LABEL_PROXIMITY: the visible text sitting beside the control. This is
    #: the strategy that rescues an input with no accessible name - the common
    #: case in table-layout forms, where the label is a neighbouring cell rather
    #: than a <label for=>.
    label: str | None = None
    text: str | None = None
    #: For ORDINAL_IN_ROLE: nth control of this role within the frame.
    index: int | None = None
    #: For STRUCTURAL_PATH: an accessibility-tree path, deliberately not an
    #: XPath - a DOM path cannot be produced on a desktop surface.
    path: str | None = None
    frame: str | None = None


class Target(Strict):
    """Where to act. Never a coordinate, never a single selector."""

    strategies: list[LocatorStrategy] = Field(min_length=1)
    #: Human-readable, for reviewers and failure messages.
    describe: str = ""

    @field_validator("strategies")
    @classmethod
    def _ranked(cls, value: list[LocatorStrategy]) -> list[LocatorStrategy]:
        return sorted(value, key=lambda s: s.confidence, reverse=True)


# ---------------------------------------------------------------- expectations


class ExpectKind(StrEnum):
    """What must become true for a step to count as done.

    Ordered by how *discriminating* they are, which is the property that matters
    (docs/DECISIONS.md D-011): an expectation already satisfied before the action
    cannot witness that the action happened. URL and node-appearance transitions
    are inherently discriminating; a value assertion usually is not, which is why
    the compiler will not emit one against a field the step itself just filled.
    """

    URL_CHANGED = "url_changed"
    URL_CONTAINS = "url_contains"
    NODE_APPEARS = "node_appears"
    TEXT_APPEARS = "text_appears"
    VALUE_EQUALS = "value_equals"
    ANY = "any"
    ALL = "all"


class Expectation(Strict):
    kind: ExpectKind
    role: str | None = None
    name: str | None = None
    text: str | None = None
    contains: str | None = None
    value: str | ParamRef | None = None
    of: list[Expectation] = Field(default_factory=list)
    #: How long the condition is allowed to take before the step is judged failed.
    timeout_ms: int = 8000


class ParamRef(Strict):
    """A reference to an input parameter: ``{"$param": "member_id"}``."""

    param: str = Field(alias="$param")
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


Expectation.model_rebuild()


# --------------------------------------------------------------------- contract


class ValueType(StrEnum):
    STRING = "string"
    INTEGER = "integer"
    CURRENCY = "currency"
    DATE = "date"
    BOOLEAN = "boolean"


class InputParam(Strict):
    name: str
    type: ValueType = ValueType.STRING
    required: bool = True
    description: str = ""
    #: Regex the caller's value must satisfy. Derived from what was observed
    #: during discovery, so a capability recorded against a 5-digit member number
    #: rejects a 9-digit one at the boundary rather than halfway through a flow.
    pattern: str | None = None
    #: Regulated data. Never logged, never written to evidence.
    sensitive: bool = False
    #: True for credentials. The artifact stores the *name* of a secret to fetch,
    #: never the secret. A recorded password would be a credential leak committed
    #: to a git repository - the single worst failure this system could have.
    secret_ref: str | None = None


class OutputField(Strict):
    name: str
    type: ValueType = ValueType.STRING
    description: str = ""
    sensitive: bool = False


class SideEffects(StrEnum):
    READ_ONLY = "read_only"
    WRITES = "writes"
    IRREVERSIBLE = "irreversible"


class LifecycleState(StrEnum):
    """section 3.2 requires artifacts be *reviewable*, which implies a review outcome.

    Unattended replay is gated on ``APPROVED``. A draft recorded five minutes ago
    by a model that has never been checked by a human should not be able to move
    money on its own, and the gate is one field plus one check.
    """

    DRAFT = "draft"
    APPROVED = "approved"
    DEPRECATED = "deprecated"


class Lifecycle(Strict):
    state: LifecycleState = LifecycleState.DRAFT
    approved_by: str | None = None
    approved_at: str | None = None
    note: str = ""


class AppRef(Strict):
    archetype: str
    version_range: str = "*"
    #: Tenant is recorded for provenance only - which institution this was
    #: observed on. It is not part of the identity, so the artifact stays
    #: reusable across tenants running the same vendor product (section 3.7).
    recorded_on_tenant: str | None = None


class BusinessOutcome(Strict):
    """An expected, non-exceptional result the caller must be told about.

    "No such member" is an answer, not a crash (section 3.3). Declaring these in the
    contract means a calling agent can branch on them without string-matching an
    error message.
    """

    code: str
    description: str = ""


class Contract(Strict):
    """The public face - what a calling agent sees and a reviewer approves."""

    id: str
    name: str
    description: str
    app: AppRef
    side_effects: SideEffects = SideEffects.READ_ONLY
    lifecycle: Lifecycle = Field(default_factory=Lifecycle)
    inputs: list[InputParam] = Field(default_factory=list)
    outputs: list[OutputField] = Field(default_factory=list)
    preconditions: list[str] = Field(default_factory=list)
    business_outcomes: list[BusinessOutcome] = Field(default_factory=list)

    def tool_schema(self) -> dict[str, Any]:
        """Render as a function-calling tool definition.

        This is the payoff of splitting contract from body: the thing an agent
        needs in order to invoke a capability is exactly the contract, and it
        needs no transformation beyond this.
        """
        properties: dict[str, Any] = {}
        required: list[str] = []
        for param in self.inputs:
            if param.secret_ref:
                continue  # supplied by the runtime, not by the caller
            properties[param.name] = {
                "type": "string" if param.type is ValueType.CURRENCY else param.type.value,
                "description": param.description,
                **({"pattern": param.pattern} if param.pattern else {}),
            }
            if param.required:
                required.append(param.name)
        return {
            "name": self.name,
            "description": self.description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": required,
            },
        }


# ------------------------------------------------------------------------ body


class StepAction(StrEnum):
    CLICK = "click"
    TYPE = "type"
    SELECT = "select"
    NAVIGATE = "navigate"


class Step(Strict):
    id: str
    action: StepAction
    target: Target | None = None
    value: str | ParamRef | None = None
    url: str | None = None
    expect: Expectation | None = None
    risk: Literal["safe", "elevated", "irreversible"] = "safe"
    timeout_ms: int = 8000
    #: The model's stated reason from discovery. Kept for reviewers: a step whose
    #: rationale reads oddly is the cheapest possible signal of a bad recording.
    note: str = ""


class Extraction(Strict):
    output: str
    target: Target
    type: ValueType = ValueType.STRING


class Body(Strict):
    steps: list[Step]
    #: The success condition for the whole flow. Verified before outputs are
    #: returned, so a replay cannot report success from the wrong screen.
    checkpoint: Expectation
    extract: list[Extraction] = Field(default_factory=list)


# -------------------------------------------------------------------- artifact


class Provenance(Strict):
    """How this artifact came to exist.

    A reviewer approving a capability needs to know whether it was observed or
    asserted. A recorded artifact describes a flow that demonstrably ran; a
    hand-authored one describes a flow somebody *believes* runs, and deserves
    more scrutiny at approval. Making that structural rather than a comment
    means the difference cannot be lost.
    """

    method: Literal["discovery", "hand_authored"] = "discovery"
    run_id: str | None = None
    model: str | None = None
    at: str | None = None
    note: str = ""


class CapabilityArtifact(Strict):
    schema_version: str = SCHEMA_VERSION
    contract: Contract
    body: Body
    provenance: Provenance = Field(default_factory=Provenance)

    @field_validator("schema_version")
    @classmethod
    def _known_version(cls, value: str) -> str:
        if value != SCHEMA_VERSION:
            raise ValueError(
                f"artifact schema {value!r} is not {SCHEMA_VERSION!r}; "
                "migrate it before loading"
            )
        return value

    @property
    def observed(self) -> bool:
        """True when a real run demonstrated this flow works."""
        return self.provenance.method == "discovery"

    def param(self, name: str) -> InputParam | None:
        return next((p for p in self.contract.inputs if p.name == name), None)
