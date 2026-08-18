# Design Decisions & Open Questions

Running log. Each entry: what was decided, why, and what would change it - including
the decisions that were wrong first and had to be reversed.

Section numbers (Section 3.2, Section 3.6, ...) refer to the brief unless stated otherwise.

---

## Read-outs from Part 1 (implications, not yet decisions)

These are constraints the brief hands us. Recording them so later design choices can be
traced back to a line in the spec.

| # | Constraint | Design implication |
|---|---|---|
| P1-A | Record once with an LLM, replay many without it | The artifact produced by recording is the central data structure of the whole system. Its schema is the most important design decision in the project. |
| P1-B | "Reusable, **reviewable**, parameterized capability" | The artifact must be human-readable and diffable, and there must be a review/approval step before a recording becomes a callable capability. Implies a lifecycle: draft -> reviewed -> published. |
| P1-C | Replay must survive runtime exceptional states | Replay cannot be a blind action list. Each step needs an expected post-condition and a policy for what to do when it isn't met. Error taxonomy is first-class, not an afterthought. |
| P1-D | Surfaces may be legacy DOM or **native desktop** | The action/observation abstraction must not be DOM-shaped. Selectors should be one *strategy* among several, not the interface. Pixel/vision must be a viable fallback. |
| P1-E | Same vendor product, different tenant config/branding/version | Capabilities should be defined against an *app archetype* with tenant-specific overrides, rather than one recording per tenant instance. Or at minimum, degrade gracefully with a clear signal. |
| P1-F | Agents invoke capabilities "on demand" | There is a caller-facing contract: typed inputs, typed outputs, and a result that distinguishes success / business-rule failure / system failure. |
| P1-G | Bank back-office; transactions on real accounts | Safety gating, audit trail, and idempotency are load-bearing, not nice-to-have. A replay that half-completes a funds movement is the worst outcome in the system. |

---

## Read-outs from Part 2 (the six requirements)

| # | Constraint | Design implication |
|---|---|---|
| P2-A | Req 5: human "takes control of the **live session**", then hands back | **The single most architecturally forcing line in the brief.** The browser/app session cannot be a local variable inside a script. It must be a long-lived, out-of-process, externally attachable resource with an explicit ownership state (`agent` / `human` / `replay`). Any design that opens and closes the surface inside one function call cannot satisfy this without a rewrite. This decides the process topology of the whole system. |
| P2-B | Req 3: artifact "**decoupled from the raw model transcript**" | Recording is not transcript logging. There is a distinct **compile step**: messy exploration trace (including dead ends, backtracks, retries) -> clean canonical flow. The compiler must drop failed attempts and keep only the path that worked. |
| P2-C | Req 3: "**typed, versioned**" | Formal schema, schema version field, and a migration/compat story for when the schema evolves. Also implies validation on load, not duck-typing. |
| P2-D | Req 4: "**stable** element/control targeting" + Part 1's no-test-IDs reality | Targeting must be a *resolver with ranked strategies*, not a single selector string. Record multiple independent descriptors per element (role+name, label proximity, text, structural path, ordinal-in-table, visual anchor) and resolve at replay by trying them in confidence order, with agreement between strategies as a health signal. |
| P2-E | Req 4: "report success/failure" | Replay returns a typed result. Must distinguish *business outcome* (record not found - the flow worked, the answer is "no") from *system failure* (couldn't find the control). Callers act very differently on each. |
| P2-F | Req 6: allowlist of permitted actions | Enforcement belongs in the executor - the one chokepoint every action passes through - not in the prompt. Prompt-level guardrails are advisory; executor-level are real. Applies identically to LLM-driven and replay-driven actions. |
| P2-G | Req 2: "browser is one case of a more general computer-use problem" | Explicit permission to build the abstraction, and an implicit request that we do. A `Surface` interface with a browser implementation, designed so a desktop/OS implementation is obviously droppable in. Worth at least a stub second implementation to prove the seam is real. |
| P2-H | Req 1 mentions a "**public proxy target**" as an allowed option | Reopens D-001 as a possible hybrid - see D-002. |

### The sharpest tension in the brief: Req 3 vs Req 6

Requirement 3 says *record the run*. Requirement 6 says *do not leak or persist sensitive
data*, and the run in question is a walk through a bank's back-office system containing
member names, SSNs, account numbers, and balances. A naive recorder that dumps screenshots
and DOM snapshots to disk is a **PII spill** - and it is the default thing everyone builds.

This is the place where the brief is testing whether the candidate noticed. Design response:

1. **Redact at capture, not at write.** Sensitive values are masked in the pipeline before
   any artifact, log, or screenshot reaches disk or the model context - never "store then
   scrub later."
2. **The artifact stores *how to obtain* a value, never the value.** An extraction step
   records a locator and a type, not `balance: 4823.19`. A recorded literal is a bug.
3. **Parameterization is a privacy mechanism, not just an ergonomic one.** Member `12345`
   observed during recording becomes input parameter `member_id`. The specific member the
   recording happened to use does not survive into the artifact.
4. **Classify fields, don't regex-and-hope.** The mock app labels which fields are
   sensitive; the recorder honours that. Regex fallback (SSN/PAN/account patterns) as
   defence in depth, with the label-based classification as the primary path.
5. **Extracted values at replay time are returned to the caller and not persisted** - 
   run logs keep a hash/shape, not the payload.

---

## Read-outs from Part 3 (the rubric)

| # | Constraint | Design implication |
|---|---|---|
| P3-A | 3.1: *"Bias toward an approach that would still work when the surface has no clean DOM"* | An explicit steer **away** from CSS-selector automation as the primary mechanism. The perception layer should be **accessibility-tree-first** (works for legacy web *and* native desktop via AX/UIA, and is the closest machine analogue to "what a human operator sees"), with screenshot+coordinates as fallback and DOM as an *optional enrichment* where it happens to exist. Choosing Playwright-with-CSS-selectors as the core would be answering the wrong question, however well executed. |
| P3-B | 3.2: *"Design the schema deliberately; it's a focal point of the evaluation"* | The artifact schema is **the** deliverable. It deserves its own document, its own tests, and a worked example that a reviewer can read top-to-bottom without reading any code. |
| P3-C | 3.2: *"a capability an AI agent can call - a clear contract, not just a step list"* | The artifact has a **public face** (name, description, typed inputs, typed outputs, preconditions, side-effect class) and a **private body** (steps, locators, checkpoints). The public face is what gets exposed to a calling agent as a tool definition; the body is implementation. This split also makes review tractable. |
| P3-D | 3.3: three-way result taxonomy is **mandated** | Confirms P1-C. `SUCCESS(outputs)` / `BUSINESS_OUTCOME(code, detail)` / `FAILURE(step, expected, observed)` - plus recoverable conditions handled internally and *reported* rather than surfaced as failures. |
| P3-E | 3.3: replay must detect error states **without the LLM** | **The subtle one.** Deterministic detection of "record not found" or "permission denied" cannot be improvised at replay time. It requires **declarative state signatures** that live at the *app/archetype* level, not inside a single recording - otherwise every capability re-learns what an error looks like. This is a distinct component: a **state classifier** driven by a per-app signature catalogue, run after every step. It is also the natural place tenant/version overrides attach (P1-E). |
| P3-F | 3.3: "what step, what was expected, what was observed" | Every step carries its *expectation* in the artifact. Failure reporting is then mechanical rather than guesswork. This is another argument against a flat action list. |
| P3-G | 3.4: allowlist covers **domains/routes AND action types** | Two-dimensional policy: *where* and *what*. Enforced at the executor chokepoint (P2-F), evaluated identically for discovery and replay. |
| P3-H | 3.4: safe/reversible vs risky/irreversible, *"your call, justify it"* | An invitation to take a position. See D-003. |
| P3-I | 3.6: scope note explicitly permits a **mocked operator UI** | Budget protection: spend on the **control-transfer model** (ownership state machine, lease/token, pause-resume semantics, human action capture) and keep the operator console deliberately bare. Building a pretty console is spending in the one place they told us not to. |
| P3-J | 3.7: heterogeneity & multi-tenant are **design-only** | The write-up carries real evaluation weight. But "abstractions must not paint you into a corner" means the seams must be *visible in the code*, not just asserted in prose. Cheapest credible proof: a second `Surface` implementation (even a thin one) and a tenant-override resolution path that is actually exercised by a test. |

### Boundary worth stating explicitly

3.3 excludes the LLM from the **decision loop** during replay. It does not exclude an LLM
from **post-hoc diagnosis** of a failed replay, or from a **repair/re-record** path. Keeping
that boundary crisp - deterministic execution, optional intelligent diagnosis *after* the
run has already stopped - is both defensible and a good README talking point. It must never
leak into the hot path.

---

## D-002 - Mock app as primary target; keep the surface abstraction honest

**Status:** proposed, pending remaining spec.

Part 2 permits a "public proxy target." The trade-off:

- **Public target proves** the system works on a surface we did not author - the strongest
  possible answer to "did you build an app that's easy for your own code to automate?"
- **Mock target proves** error handling, tenancy, and safety, none of which can be
  demonstrated on a public site: we cannot force a session expiry or a permission denial on
  someone else's server, and Part 1 names those as *the* hard problem.

**Leaning:** mock stays primary (it is the only way to demonstrate the thing the brief says
it cares about most), and we mitigate the "easy mode" objection by making the mock
adversarial (D-001) and, if budget allows, shipping one recorded capability against an
independent public surface purely to prove the targeting layer is not overfit to our own
markup. Marked as a stretch, cut first if time is short.

---

## D-003 - Language & runtime: Python 3.12 (FastAPI + Pydantic v2 + Playwright)

**Why.** The artifact schema is the graded centrepiece (P3-B), and Pydantic gives us a
typed, versioned, self-validating, JSON-Schema-emitting model for free - the schema
*is* the code, and the JSON Schema it emits doubles as the tool definition handed to a
calling agent. FastAPI gives the control plane and the mock app in one runtime. Playwright's
Python binding exposes CDP, which we need for both AX-tree perception and the human-takeover
channel. Python is also the lingua franca of the domain we're being hired into.

**Trade-off vs TypeScript.** TS has better Playwright ergonomics and `zod` is a fine
Pydantic substitute. Python wins on the balance of Pydantic's schema story, FastAPI, and
domain fit. Not a close-run decision either way; noted so the write-up can say we considered it.

---

## D-004 - Perception: accessibility-tree-first, DOM as enrichment, pixels as fallback

**Decision.** The `Surface` abstraction exposes an **observation graph of AX nodes**
(`role`, `name`, `value`, `state`, `bounds`, `path`), obtained via CDP
`Accessibility.getFullAXTree`. DOM attributes are attached as *optional enrichment* where
they exist. A screenshot is captured alongside for the model and for evidence, but is
**not** the primary targeting channel.

**Why this ordering.**
- Section 3.1 explicitly says to bias toward what works with no clean DOM. A CSS-selector-first
  design answers a question the brief pre-emptively rejected.
- The AX tree is the only abstraction that survives all three surfaces in Part 1: modern
  web, legacy frameset web, and native desktop (macOS AX / Windows UIA expose the same
  role+name+value shape). That makes Section 3.7's "what's the seam" question answerable with
  code rather than prose.
- It is also the closest machine analogue to *what a human operator perceives*, which is
  Part 1's own framing of the problem.

**The load-bearing argument against pure vision (screenshot + coordinates):**
**pixel coordinates are not a durable artifact.** The entire premise is record-once /
replay-many; a recorded `click(x=412, y=257)` breaks on a different window size, zoom
level, font stack, or tenant branding - and Part 1 guarantees tenants differ in exactly
those ways. Vision therefore earns a place as (a) model context during discovery,
(b) a disambiguator when two AX nodes tie, and (c) evidence on failure - never as the
recorded targeting primitive. This is the single sharpest trade-off in the project and
belongs in the README.

---

## D-005 - Driver: Playwright as transport only, never as the targeting model

**Decision.** Playwright drives the browser process, injects input, and gives us a CDP
session. It does **not** define our locator vocabulary - no `page.click("css=...")` in
the artifact, ever.

**Why the distinction matters.** Playwright-with-CSS-selectors is the obvious build and
the wrong one (D-004). But rejecting CSS selectors is not a reason to reject Playwright:
it is a reliable input-injection and process-management layer, and re-implementing that
over raw CDP would burn budget on something the brief doesn't grade. Use it as a driver;
keep the abstraction above it.

**Seam proof for Section 3.7 - planned.** `Surface` is the interface;
`PlaywrightWebSurface` is the real implementation. The plan was a thin second
implementation - a mock desktop surface backed by a static AX tree fixture - existing
solely to prove the seam is real and that replay is not web-coupled. Cheap, and it would
convert a README claim into a passing test.

**Revised: not built.** It stayed a plan and was cut with the rest of the desktop work
(REPORT.md Section 7). So the seam is argued from the schema - no URLs in targets, no CSS,
no coordinates, and `structural_path` is an *accessibility* path rather than an XPath -
and not demonstrated by a second driver. That leaves it the weakest claim in Section 4 of
the write-up. The fixture surface is still the cheapest thing that would fix it, which is
why it sits second on the next-steps list rather than being quietly dropped.

---

## D-006 - Model & agent loop: Gemini (free tier) behind a provider seam, custom tools

**Revised 2026-08-14.** Originally specified `claude-opus-5`; changed to Google Gemini
after the Anthropic org returned `400 - credit balance too low` and the user opted not to
purchase credits. Part 4 makes provider choice explicitly ours, so this is within the
brief.

- **Model:** Google Gemini, free tier via Google AI Studio. Exact model id resolved at
  runtime by listing available models rather than hardcoding a guess - free-tier model
  availability moves, and a stale id is a silent failure at demo time.
- **This is a cost decision, not a capability judgement.** The write-up will say so
  plainly: Claude is the stronger model for computer-use specifically, and the design is
  provider-agnostic precisely so the choice can be revisited. Pretending otherwise in the
  README would be the wrong call in front of reviewers who build on this stack.
- **Provider seam (`LLMClient` protocol).** `complete(messages, tools) -> ToolCall | Text`.
  ~40 lines, one implementation per provider. Justified independent of this incident: the
  discovery model should not be welded into the agent loop, and Section 3.7 asks us to prove the
  core abstractions don't paint us into a corner. This is a second, cheap demonstration of
  that discipline.
- **Free-tier risk to design around:** per-minute request caps are the wrong shape for an
  agent loop (many sequential calls). Mitigations: retry-with-backoff on 429 inside the
  client, a step budget that fails cleanly rather than hammering, and caching the discovery
  trace so a partially-completed run can be resumed rather than restarted.

### Model selection - measured, not assumed (2026-08-14)

Ran a 4-model bake-off driving the *real* loop shape (custom AX-node function
declarations, multi-turn, model must chain `observe()` -> `click(n2)`):

| Model | Result |
|---|---|
| `gemini-3.5-flash` | **PASS** - correct chain, correct target |
| `gemini-2.5-flash` | **PASS** - correct chain, correct target |
| `gemini-3.7-flash` | HTTP 503 (transient "high demand") |
| `gemini-pro-latest` | HTTP 429 (quota exceeded - Pro tier unusable on this free key) |

**Decision:** primary `gemini-3.5-flash`, fallback `gemini-2.5-flash`. Pro tier is
excluded - not a capability judgement, it simply 429s on this key.

**The failures are the useful finding.** Hitting both a 503 and a 429 inside a four-call
test confirms that transient provider failure is the normal case, not an edge case, for a
discovery run making dozens of sequential calls. `LLMClient` therefore ships with
retry-with-backoff *and* cross-model fallback (3.5-flash -> 2.5-flash on persistent 503),
and the discovery trace is checkpointed per step. This turns a speculative resilience
argument in the write-up into an evidence-backed one.

**Note for the write-up:** the key also exposes `gemini-2.5-computer-use-preview-10-2025`
(Google's screenshot+coordinate computer-use model). We are deliberately *not* using it - 
see D-004: coordinate-based targeting does not produce a durable replayable artifact,
which is the whole premise of the system. Worth one sentence in the README, since
"we had the computer-use model available and chose not to use it, for this reason" is a
stronger statement of the trade-off than arguing it in the abstract.
- **Custom tool definitions, NOT Anthropic's built-in `computer` tool.** The built-in
  computer-use tool is screenshot + coordinates, and per D-004 coordinates don't replay.
  Our action space is defined against AX node handles, so the tools must be ours:
  `observe`, `click(node)`, `type(node, text)`, `select(node, option)`, `navigate(url)`,
  `read(node)`, `wait_for(condition)`, `finish(outcome)`. Every one of them produces a
  *recordable* action.
- **Loop:** manual `while stop_reason == "tool_use"` loop rather than the SDK tool runner.
  We need to intercept every tool call at the executor chokepoint for (a) allowlist
  enforcement (P2-F/P3-G), (b) risk classification and confirmation gating (P3-H),
  (c) trace capture for the recorder, and (d) step/timeout budgets (Section 3.1). The tool runner
  can technically do this via hooks; owning the loop is simpler to read and to defend, and
  the loop *is* part of what's being graded.
- **Redaction sits between observation and model context** - the AX tree is scrubbed
  before it is ever serialized into a prompt (P2 Req3-vs-Req6 tension).

---

## D-007 - Architecture: one process, but the session is a first-class long-lived object

**Decision.** A single FastAPI process hosting: the control plane API, the session
registry, the mock bank app, and the operator console. The **browser runs out-of-process**
(Playwright-managed) and is owned by a `Session` object in the registry, keyed by id, with
an explicit `control_owner` state machine:

```
        ┌──────────── request_takeover ───────────┐
        v                                         │
   AGENT ──> PENDING_HUMAN ──> HUMAN ──> RESUMING ──> AGENT
     │            ^                                     │
     └── replay ──┘                                     └── done ──> CLOSED
```

**Why one process.** Section 4 says "simpler is fine if justified." Services buy us nothing at
this scale and cost reviewer comprehension. What actually matters is that the *session*
outlives any single request - and that is true here.

**Why not `async with async_playwright()` inside a request handler.** It cannot satisfy
Section 3.6 (P2-A). This is the decision that would be most expensive to reverse, so it's made
first and made explicitly.

---

## D-008 - Human takeover: CDP screencast + input forwarding (a real, ugly console)

**Decision.** The operator console is a deliberately bare HTML page that receives
`Page.screencastFrame` events over a websocket and forwards mouse/key events back via
`Input.dispatchMouseEvent` / `dispatchKeyEvent` - against **the same live browser session**
the agent was using.

**Why this over the alternatives.**
- *Headed browser on the same machine + a pause/resume prompt* is simpler but isn't a real
  handoff - it only works if the operator is sitting at the automation host, which no bank
  ops team is.
- *noVNC in Docker* is the production-grade answer and far too heavy for this budget.
- CDP screencast is ~150 lines, genuinely remote, and demonstrates the control-transfer
  model rather than describing it. Section 3.6 says to keep the console minimal but make the
  mechanism real - this lands exactly on that line.

**What we still mock, deliberately** (and will document as mocked): operator
authentication, an intervention queue/routing system with multiple operators, and any
notification transport. The intervention request is written to a store and rendered in a
list; who gets paged is out of scope.

**Human actions are captured** by recording the forwarded input events against the AX
node under the cursor at the time - so the handoff produces the same action vocabulary the
agent uses, and a human-assisted run can in principle be promoted into the artifact.
Whether we auto-promote is a later decision; capture is unconditional (Section 3.6 requires it).

---

## D-009 - Storage: files on disk, git-friendly

Artifacts as JSON under `capabilities/<app>/<capability>/v<N>.json`; runs under
`evidence/<run_id>/`. No database. Rationale: "reviewable" (P1-B) means diffable, and a
reviewer can read the deliverable without running anything. `/evidence/` is where Section 4
mandates the discovery-run proof lives, so that path is fixed by the brief.

---

## D-010 - Scope strategy: skeleton first across all seven, then deepen three

Part 5's governing rule is **"cut depth, not whole capabilities"** - which inverts the
normal triage instinct. The cut dimension is *within* each requirement, never *across*
them. No requirement in Section 3 is ever allowed to reach zero.

**Build order follows from this.** Build the *thinnest possible working thread through all
seven* first - even if every piece is embarrassing - then spend the remaining budget
deepening only the three the brief names as load-bearing. This guarantees the worst case
is "everything present, some parts shallow" rather than "three parts excellent, four
missing," and the brief is explicit that the second is the failing shape.

### Depth tiers

| Tier | Requirements | Standard |
|---|---|---|
| **1 - DEEP** (brief names these) | **3.2** artifact schema | **3.3** replay + error taxonomy | **3.4/3.6** safety + control-transfer | Best work. Own docs, own tests, defensible line by line. |
| **2 - REAL, MINIMAL** | **3.1** agent loop | **3.5** evidence | Genuinely works end to end. No polish, no extras. |
| **3 - DOCUMENTED SEAM** | **3.7** heterogeneity/multi-tenant | operator UI chrome | desktop surface | Interface exists, one thin proof it's real, design argued in the write-up. Explicitly labelled as mocked. |

### The trap to avoid: over-building the mock app

The mock bank app (D-001) is **infrastructure, not a graded deliverable.** It is fun to
build and will happily absorb unlimited time. Rule: the mock gets *exactly* the screens,
faults, and tenant variants needed to demonstrate the error taxonomy and tenant-override
resolution - and not one screen more. Every hour past that is an hour stolen from Tier 1.

### "Ready to defend every decision"

Part 5 says this explicitly, which implies a follow-up conversation. `DECISIONS.md` is
therefore a deliverable, not a scratchpad - it ships in the repo, and the README links to
it. Every non-obvious choice gets a *why* and a *what would change this*.

### Required closing section of the README

Part 5 asks for it directly, so it is a checklist item, not an afterthought:
**what we cut, why, and what we'd build next with more time.**

---

## D-011 - Post-conditions must be *discriminating*

**Found empirically during Phase 2, not designed up front.** Worth recording because
it constrains the artifact schema and the replay engine, and because the failure it
causes is silent.

**The bug.** A wait whose predicate was "the member-number field contains `99999`"
returned instantly - because the value had just been *typed* and the form had not yet
been submitted. The wait handed back a pre-navigation observation, the caller acted on a
node that the in-flight navigation then destroyed, and the run continued against a screen
that no longer existed. Nothing raised. The visible symptom was "the parameter was
ignored".

**The rule.** A step's `expect`, and a flow's `checkpoint`, must be **false before the
action and true after it**. A condition already satisfied by the pre-action screen cannot
witness that the action happened.

**Consequences carried into the design:**
- The compiler must not synthesise an `expect` that merely restates the input it just
  typed (the tempting, useless `value_equals` on the field itself).
- Preferred post-conditions, in order: a *transition* signal (URL change, page-title
  change, a node that did not exist before), then a *new* text signature, and only then a
  value assertion - and a value assertion only on a node the action did not itself set.
- `Surface.wait_until` is the single waiting primitive; there are no sleeps in replay.
  Every wait is tied to an observable fact so that "deterministic" is not quietly
  "usually fast enough".

**Related Phase 2 defect, same family.** `_settle()` originally waited for
`domcontentloaded`, which fires on the parent document *before* the app shell's child
frames exist. Observing in that window returns a page with no controls - presenting as
"the element vanished" rather than "you looked too early". Now waits for `load`.

---

## Open questions (to be answered by later parts, or decided by us)

- [ ] What concrete surface are we implementing against? (Part 1 says "one concrete surface"
      but does not name it - likely specified later, or left to us.)
- [ ] Is the deliverable expected to include the target app itself (i.e. do we build a mock
      legacy banking app to automate)?
- [ ] Time budget / expected scope.
- [ ] Language & stack constraints.
- [ ] Is a live LLM call required in the deliverable, or is a recorded/fixture-driven
      demonstration acceptable?
- [ ] Is a UI expected (for the review step), or is CLI + artifacts sufficient?

---

## Decisions

### D-001 - We build the target application ourselves (mock legacy bank app)

**Status:** confirmed with user (no target app supplied by the brief).

**Decision.** Ship a mock back-office banking application as part of the deliverable, and
automate *that*. It is the "one concrete surface" Part 1 refers to.

**Why this matters more than it looks.** When the candidate also writes the app under
automation, there is an obvious failure mode: unconsciously building an app that is easy to
automate - clean semantic HTML, stable IDs, no async, no error states - and then
demonstrating a replay engine that has never been tested against anything hard. A reviewer
will spot that immediately, and it invalidates the entire error-handling story, which Part 1
names as *the* hard problem.

So the mock is designed adversarially, on purpose:

- **Legacy rendering.** Server-rendered HTML. Layout tables, nested `<table>`s for
  structure, non-semantic `<div>`/`<font>`-era markup, no `data-testid`, `id`s that are
  server-generated and unstable across renders (e.g. `ctl00_ContentPlaceHolder1_grd_r3_c2`).
  At least one screen inside a `<frameset>`/`<iframe>` to break naive page-level querying.
- **Real session semantics.** Cookie session with a short idle timeout that bounces to a
  login screen mid-flow.
- **Fault injection harness.** A control channel (env/config/admin endpoint) that can force,
  per-request or probabilistically, each item in the Part 1 error list: validation error,
  record not found, permission denied, surprise confirmation dialog / interstitial, session
  expiry, latency spike, 500. This is what turns "handles errors" from a claim into a
  demonstrable, testable property.
- **Tenant variants.** The *same* app served under N tenant configs differing in branding,
  labels, field ordering, and one behavioural/version difference - directly exercising the
  Part 1 multi-tenant requirement (P1-E) instead of just discussing it in the README.
- **Non-idempotent write.** At least one state-mutating action (posting a transaction) so
  idempotency and "what happens if replay dies mid-write" are real questions, not
  hypothetical ones (P1-G).

**What would change this.** If a later part of the brief supplies or names a target app, we
drop the mock and retarget. If a later part specifies which business flows must be
automated, the mock's screens are built to match those flows.

**Open sub-question.** Which business flows the mock must support is still unknown - that
depends on later parts of the brief. The *hostile-surface* and *fault-injection* properties
above are independent of the flows, so they are safe to build early; the specific screens
are not.

---

## D-012 - Sticky model fallback is a correctness requirement

**Found in Phase 4.** A run failed with a 400 several steps in, after succeeding.

Turn 1 was served by the fallback model (the primary was returning 503). Turn 2 then
tried the *primary* again - and sent it conversation history produced by a different
model family. Gemini 3.x attaches a `thought_signature` to every function call and
rejects any follow-up whose history omits one; 2.5 does not produce them. The primary
refused history the fallback had generated.

**Rule.** Once a conversation falls back, it stays on that model for the rest of the
conversation. Fallback is per-conversation, not per-request.

This is not Gemini-specific. Anthropic models carry thinking-block signatures with the
same property. The general form: **conversation history is model-family-specific; a
fallback that switches mid-conversation is switching an implicit contract.**

---

## D-013 - Every literal must be scrubbed from *every* free-text field

**Found by a leak assertion, three times, in three different places.** Each time the
step bodies were already clean - which is exactly why the remaining path was easy to
miss by inspection.

| Leak | Field | Why it was missed |
|---|---|---|
| 1 | step `expect.text` | Parameterisation covered step *values*, not step *assertions*. An expectation asserting the recorded member id silently re-pins the artifact to that member. |
| 2 | step `expect.text` on a password field | The rendered value is bullets, so it did not look like a secret. Asserting on it commits the password's **length**. |
| 3 | `contract.description` and step `note` | Both are free text written by a human (the goal) or a model (its narration), and both routinely quote credentials verbatim: *"Type password demo1234 into the Password field."* |

**Rules adopted:**
- Test the **serialised document**, not individual fields. A per-field assertion stops
  being complete the moment a field is added; a whole-document check does not.
- Sanitise free text **after** the step loop, when the full set of promoted literals is
  known.
- Treat anything written by a human or a model as untrusted with respect to secrets.

The model's narration is still *kept* - a step whose stated rationale reads oddly is the
cheapest available signal of a bad recording - but it is rewritten, so
`"Type password demo1234"` becomes `"Type password {password}"`.

---

## D-014 - Recompilation must not require a new discovery run

Compilation is deterministic and involves no model, so `handshake recompile <run_id>`
rebuilds an artifact from a saved trace. Two reasons this earns its place:

- **Cost and iteration speed.** Every compiler fix during Phase 4 would otherwise have
  cost a live LLM run. On a free tier that is also a quota question: this phase hit a
  429 and would have stalled without it.
- **Reviewability.** A compiler change can be evaluated by re-compiling the same trace
  and diffing the two artifacts, which is a far stronger review than reading the diff of
  the compiler itself.

---

## D-015 - Control transfer is a state machine, not a flag

Brief Section 3.6 requires the human to operate *"the same live session the automation was
using - not a fresh one"*. That single sentence decides the process topology: a surface
held in a local variable dies when the function returns, leaving nothing to take over.
So a session is a long-lived object with an explicit owner.

**Why a state machine rather than an `is_human_driving` boolean:**

| State | Why it exists |
|---|---|
| `AGENT` | Normal operation. |
| `PENDING_HUMAN` | **A real state, not a transient.** The gap between "automation gave up" and "a person arrived" is minutes. During it *nobody* owns the session, and both actors are refused. Collapsing this into `HUMAN` would let an agent resume the moment it despaired. |
| `HUMAN` | Operator holds it. The agent is refused. |
| `RESUMING` | Handback is **not instantaneous**: automation re-observes before taking control back, because the human has almost certainly changed the screen. |
| `CLOSED` | Terminal; accepts nothing. |

Every actor calls `session.require(owner)` before acting, and illegal transitions raise
rather than being tolerated. The property this buys: **two owners never act at once.** An
agent still clicking while an operator types produces a screen neither intended - on a
bank system that is an incident, not a bug.

**Deliberate behaviour on operator disconnect:** control stays with the human rather than
reverting to the agent. An automation that resumes on a screen a half-finished manual
edit left behind is worse than one that waits for someone to come back.

**Human actions are recorded against accessibility nodes, not coordinates.** This keeps a
human's work in the same vocabulary the agent uses, which is what makes a human-assisted
run reviewable beside an automated one - and what would allow one to be promoted into an
artifact later. A coordinate never could (D-004).

**What is mocked, and stated as such in the console's own docstring:** operator
authentication, paging, on-call rotation, queue priority, multi-operator arbitration.
Those are an operations product. The *mechanism* - same session, real input, real
ownership, recorded actions - is not mocked.

**Rejected alternatives:** a headed browser on the automation host is simpler but is not a
handoff, since it only works if the operator is sitting at that machine; noVNC in a
container is the production answer and far too heavy for this budget. CDP screencast plus
input forwarding is a few hundred lines and genuinely remote.

---

## D-016 - Three bugs found by trying to re-record a longer flow

An attempt to re-record the write capability (10 steps, vs the read capability's 6)
failed three times, each for a different reason. None of the reasons was the flow. All
three had been latent since earlier phases and were invisible because nothing had yet
driven a flow long enough to expose them.

**1. The stall detector could not see progress.** Its signature was
`f"{obs.url}|{len(obs.nodes)}"`. In an iframe shell the top-level URL is permanently
`/shell`, so a run navigating perfectly well inside the content frame reported "same
screen" and killed itself three turns after arriving where it was asked to go. This is the
*same* mistake as the Phase 8 route-matching bug in the policy engine - the top-level URL
is not the screen - and it survived in a second place because the fix was applied where
the symptom appeared rather than everywhere the assumption lived.

**2. Provider throttling counted as the agent failing.** The 429 backoff was widened for
the free tier, so a run legitimately spends minutes asleep. That time was charged against
the agent's own deadline, converting working runs into `TIMEOUT`. A timeout exists to catch
a model going in circles; it should not punish a run for the provider's rate limiting. The
client now tracks `waited_s` and the loop subtracts it.

**3. Risk was classified against the wrong document.** A control was classified using
whatever URL the shell happened to be showing, which races while a child frame is still
navigating - so a plain navigation link intermittently classified as `elevated`. Safe
(fail-closed), but wrong, and it would have made recovery needlessly refuse to replay a
harmless step. Observations now carry `frame_map`, and a node is classified against **its
own document**. Confirmed fixed: the link now classifies `safe` consistently.

### And the reason to stop

After those fixes the run still timed out - at 602 seconds for 8 steps, roughly 75s per
step, nearly all of it asleep on rate limits. That is not a defect to fix: the free tier
cannot sustain a ten-step agentic run. The six-step read capability completes; this one
does not.

So the write capability stays **hand-authored**, and says so in its `provenance` block.
The distinction between an observed flow and an asserted one is exactly why that field
exists (REPORT.md Section 7), and using it is better than three more attempts.
Re-recording remains a one-command job on a paid key.

**The transferable point:** the value of that exercise was not the artifact it failed to
produce. It was that a longer flow is a different test - three bugs had been sitting behind
a six-step happy path, and only a ten-step one flushed them out.
