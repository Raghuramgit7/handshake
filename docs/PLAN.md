# Build Plan

> **Historical.** Written before implementation and kept unedited, so the plan can be
> read against what was actually built. Several things here changed on contact - 
> most visibly, side-effect class moved from inference to declared config, and the
> second `Surface` implementation was cut. [DECISIONS.md](DECISIONS.md) records why.

Every choice traced in [DECISIONS.md](DECISIONS.md); section numbers refer to the brief.

**Governing rule (Part 5):** a thin-but-real version of *every* core requirement beats a
polished subset. Build the whole thread first, then deepen the three load-bearing pieces.

**Governing anti-goal (Part 7):** no queues, no clusters, no DB, no multi-tenant plumbing,
no framework name-dropping. *"A small, correct, well-argued system is the goal."*

---

## 1. Architecture

```
                    ┌──────────────────────────────────────────────┐
   goal + target ──▶│  DISCOVERY   observe → decide → act (LLM)     │
                    └───────────────┬──────────────────────────────┘
                                    │ Trace (every step, incl. dead ends)
                                    ▼
                    ┌──────────────────────────────────────────────┐
                    │  COMPILER   trace ─▶ canonical flow           │
                    │  drop backtracks | promote literals to params │
                    │  synthesize ranked locators | infer checkpoint│
                    └───────────────┬──────────────────────────────┘
                                    ▼
                         ╔══════════════════════════╗
                         ║  CAPABILITY ARTIFACT     ║  ◀── the deliverable
                         ║  public contract + body  ║      (typed, versioned, reviewable)
                         ╚═══════════┬══════════════╝
                                     ▼
                    ┌──────────────────────────────────────────────┐
   params ─────────▶│  REPLAY   no LLM in the decision loop         │──▶ typed result
                    │  resolve | act | verify | classify            │
                    └───────────────┬──────────────────────────────┘
                                    │ cannot proceed safely
                                    ▼
                    ┌──────────────────────────────────────────────┐
                    │  ESCALATION   intervention + control transfer │
                    └──────────────────────────────────────────────┘

  Everything above acts through ──▶ EXECUTOR (policy chokepoint) ──▶ SURFACE ──▶ browser
  Everything above emits        ──▶ EVIDENCE RECORDER ──▶ /evidence/<run_id>/
```

### Components

| # | Component | Tier | Responsibility |
|---|---|---|---|
| 1 | `Surface` | 2 | Perception + action abstraction. `observe() -> Observation`, `act(Action)`. AX-node graph, **not** DOM or pixels (D-004). Impls: `PlaywrightWebSurface` (real), `FixtureSurface` (thin second impl proving the seam is real). |
| 2 | `LLMClient` | 2 | Provider seam. Gemini impl with retry/backoff + model fallback (D-006). |
| 3 | `Discovery` | 2 | The LLM observe→decide→act loop. Emits a `Trace`. Stops on: goal met, max steps, timeout, dead end, escalation. |
| 4 | `Compiler` | 1 | `Trace → CapabilityArtifact`. The step the brief demands: *"decoupled from the raw model transcript."* |
| 5 | **`CapabilityArtifact`** | **1** | **The centerpiece.** Typed, versioned, reviewable. |
| 6 | **`ReplayEngine`** | **1** | Deterministic execution. No LLM in the decision loop. |
| 7 | **`StateClassifier`** | **1** | Declarative per-app signature catalogue → error taxonomy. Runs after every step. The component that makes deterministic error detection possible (P3-E). |
| 8 | **`PolicyEngine`** | **1** | Allowlist (routes x action types), risk classification, redaction. Single chokepoint in the executor. |
| 9 | **`SessionManager`** | **1** | Long-lived sessions with a `control_owner` state machine; CDP screencast takeover. |
| 10 | `EvidenceRecorder` | 2 | Structured JSONL + screenshot/AX snapshot on failure. |
| 11 | `MockBankApp` | infra | Hostile surface + fault injection + tenant variants. **Strictly capped scope** (D-010). |

---

## 2. The artifact schema (sketch - to be refined, this is the graded core)

Split into a **public contract** (what a calling agent sees; also what a human reviews) and
a **private body** (how it's done). The split is what lets one document be both
"agent-invocable" and "human-reviewable" without compromising either.

```jsonc
{
  "schema_version": "1.0",

  "contract": {
    "id": "corebank-x.member.savings_balance.read",
    "name": "get_member_savings_balance",
    "description": "Look up a member and return their current savings balance.",
    "app": { "archetype": "corebank-x", "version_range": ">=4.2 <5.0" },
    "side_effects": "read_only",              // read_only | writes | irreversible
    "lifecycle": { "state": "draft",           // draft → approved (P1-B: "reviewable")
                   "approved_by": null, "approved_at": null },
    "inputs":  [ { "name": "member_id", "type": "string",
                   "pattern": "^[0-9]{5,10}$", "required": true, "sensitive": true } ],
    "outputs": [ { "name": "savings_balance", "type": "currency" } ],
    "preconditions": ["session.authenticated"],
    "business_outcomes": ["MEMBER_NOT_FOUND", "PERMISSION_DENIED"]
  },

  "body": {
    "steps": [
      {
        "id": "s2",
        "action": { "type": "type", "value": { "$param": "member_id" } },
        "target": {
          "strategies": [                       // ranked; resolver tries in order (D-004)
            { "kind": "role_name",        "role": "textbox", "name": "Member Number", "confidence": 0.90 },
            { "kind": "label_proximity",  "label": "Member #",                        "confidence": 0.70 },
            { "kind": "ordinal_in_table", "table": "search-form", "row": 1, "col": 2,  "confidence": 0.50 },
            { "kind": "structural_path",  "path": "frame[main]/table[2]/tr[3]/td[2]/input[1]", "confidence": 0.30 }
          ]
        },
        "expect":     { "kind": "value_equals", "of": "self", "value": { "$param": "member_id" } },
        "risk":       "safe",
        "timeout_ms": 5000
      }
    ],
    "checkpoint": { "kind": "all", "of": [
      { "kind": "node_present", "role": "heading", "name": "Member Detail" }
    ]},
    "extract": [
      { "output": "savings_balance", "type": "currency",
        "target": { "strategies": [ { "kind": "label_proximity", "label": "Savings Balance" } ] } }
    ]
  }
}
```

**Design commitments this encodes**
- **Every step carries its own `expect`.** Failure reporting becomes mechanical - "what
  step, what expected, what observed" (Section 3.3) falls out instead of being guessed at.
- **`target` is a ranked strategy list, never one selector.** Strategy disagreement at
  replay time is a free drift signal.
- **No observed value is ever stored** - only `$param` references and extraction locators.
  Parameterization doubles as the privacy mechanism (Req 3 vs Req 6 tension).
- **`side_effects` and per-step `risk` drive policy**, so safety is data, not code branches.
- **`app.archetype` + `version_range`**, not a tenant id - the artifact belongs to a
  vendor product, tenants attach as overrides (Section 3.7 / P1-E).

---

## 3. Result contract & error taxonomy (Section 3.3 - mandated three-way split)

```
SUCCESS         { outputs }
BUSINESS_OUTCOME{ code, detail }        # MEMBER_NOT_FOUND, PERMISSION_DENIED, VALIDATION_ERROR
                                        # the flow worked; the answer is "no"
FAILURE         { step_id, expected, observed, evidence_ref }
ESCALATED       { intervention_id, reason, session_id }
```

**Recoverable conditions** are handled inside replay and *reported* in the result envelope,
never surfaced as failures:

| Condition | Detection | Response |
|---|---|---|
| `SESSION_EXPIRED` | signature: login form present mid-flow | re-authenticate, resume from last checkpoint |
| `INTERSTITIAL` | signature: known modal/confirm dialog | dismiss if allowlisted, else escalate |
| `TRANSIENT_SLOW` | expectation unmet, no error signature | bounded wait + retry (capped) |
| `TRANSIENT_ERROR` | 5xx / app error signature | bounded retry with backoff |

Detection is **declarative and per-app-archetype**, not per-recording - a signature
catalogue the classifier evaluates after every step. Tenant/version overrides attach here,
which is why one component answers both Section 3.3 and Section 3.7.

---

## 4. Build order - vertical slice first

Phases 1-5 are the complete required thread. Nothing is polished until it exists.

| Phase | Deliverable | Gate |
|---|---|---|
| 0 | Repo skeleton, provider seam, `.env` + gitignore | [done] key verified, model chosen |
| 1 | Mock app: 2 screens (search → detail), hostile markup, no faults yet | loads in browser |
| 2 | `Surface` (AX via CDP) + executor + policy chokepoint (allowlist stub) | can observe + click programmatically |
| 3 | Discovery loop → `Trace` → **real LLM run** → `/evidence/` | **Section 4 hard requirement met** |
| 4 | Compiler → artifact v1 + schema validation tests | artifact round-trips |
| 5 | Replay engine → typed result → `/evidence/` | **full thread works end-to-end** |
| 6 | Error taxonomy + `StateClassifier` + fault injection ON | **error-path replay in `/evidence/`** |
| 7 | Escalation + control transfer + operator console | human takes over live session, hands back |
| 8 | Safety hardening: redaction, risk gating, allowlist enforcement | policy tests pass |
| 9 | Tenant variant + override resolution | one artifact runs on two variants |
| 10 | Capability catalog endpoint + one invocation | stretch #1 |
| 11 | `README.md`, `REPORT.md` (7 headings), evidence packaging | submission-ready |

**Checkpoint after Phase 5:** if time is short from there, phases 6-8 are the priority and
9-10 are dropped. Never reorder so that a Section 3 requirement is missing entirely.

---

## 5. Stretch goals - recommend exactly two

Part 8 allows one or two. Both chosen convert a *design story* into a *working demo*, and
both are cheap given the architecture above.

1. **Agent-facing capability interface** (Phase 10). The brief's own through-line is
   *"a capability an AI agent can call."* Pydantic already emits JSON Schema from the
   contract block, so a `GET /capabilities` catalog + `POST /capabilities/{id}/invoke`
   plus one demonstrated invocation is nearly free - and it directly reinforces evaluation
   criterion #1 ("the artifact schema and replay contract are central").
2. **Cross-tenant reuse** (Phase 9). Section 3.7 is design-only, and "generalization to the real
   environment" is evaluation criterion #5. Demonstrating one artifact recorded against
   tenant A replaying against tenant B - different branding, labels, field order - with
   per-variant overrides converts an argued claim into a passing test. Highest-leverage
   thing we can do for a criterion everyone else will only write prose about.

**Deliberately folded into core, not claimed as stretch:** the `draft → approved` lifecycle.
Section 3.2 requires artifacts be "reviewable," which implies a review state. It's a schema field
plus a replay gate, so it ships as core rather than as stretch goal #3.

**Explicitly not attempted:** code generation; assisted LLM fallback on replay (it muddies
the determinism story, which is the thing we most want to be crisp about); multi-run
stability scoring.

---

## 6. Cut list (drafts Section 7 of REPORT.md)

| Cut | Why | What we'd do with more time |
|---|---|---|
| Queues, clusters, DB, tenant-management plane | Part 7 explicit anti-goal | - (deliberately never) |
| Desktop surface | `FixtureSurface` proves the seam; a real AX/UIA driver is weeks | Windows UIA implementation of `Surface` |
| Operator console polish, auth, multi-operator routing | Section 3.6 permits a mocked console; spend goes to the control-transfer model | Real console w/ auth, queue, audit |
| UI-drift self-healing | Brief calls drift *secondary*; runtime errors are the stated hard problem | Strategy-disagreement → drift alert → re-record flow |
| Real bank integration | Prohibited by the brief | - |
| Assisted LLM recovery on replay | Weakens the determinism claim we want crisp | Bounded, policy-checked, single-step, recorded |

---

## 7. Repo layout

```
/README.md                  setup, config, demo path (exact commands)
/REPORT.md                  7 mandated headings
/evidence/                  discovery run | replay run | error replay | artifact
/capabilities/              saved artifacts (JSON, git-diffable)
/docs/                      DECISIONS.md | PLAN.md  (linked from README)
/src/
  surface/                  Surface protocol, playwright impl, fixture impl
  llm/                      LLMClient protocol, gemini impl
  discovery/                agent loop, trace
  compiler/                 trace → artifact
  artifact/                 pydantic schema, versioning, validation
  replay/                   engine, locator resolver, classifier, result types
  policy/                   allowlist, risk, redaction
  session/                  registry, control-transfer state machine, console
  evidence/                 recorder
/mockbank/                  the hostile target app + fault injection + tenant variants
/tests/
```

---

## 8. Time-box

Part 9: *"we're evaluating judgment, not endurance."* Target ~2-3 focused days of build.
Phases 0-5 are non-negotiable; 6-8 are the quality bar; 9-10 only if the core is solid.
If we stop early, the cut list above becomes REPORT.md Section 7 and that is a *documented,
intentional* stop - which the brief explicitly accepts.
