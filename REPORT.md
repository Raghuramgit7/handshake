# Design write-up

> Setup and a runnable demo: **[README.md](README.md)**. Full decision log, including the
> choices that were wrong first: **[docs/DECISIONS.md](docs/DECISIONS.md)**.

## 1. Architecture

This is a **compiler**, not an agent. An LLM does one expensive exploration pass to
discover how a task is done; the output is a compiled artifact, and every run after that is
deterministic. So the engineering is in the artifact format and the replay engine, not in
prompting.

```
goal ─▶ DISCOVERY (LLM) ─▶ Trace ─▶ COMPILER ─▶ ARTIFACT ─▶ REPLAY (no LLM) ─▶ typed result
                                                                  │ can't proceed safely
                                                                  ▼
                                                ESCALATION ─▶ human takes the live session

every action ─▶ POLICY CHOKEPOINT ─▶ SURFACE ─▶ browser        every run ─▶ EVIDENCE
```

Four decisions shaped the rest:

**Perception is the accessibility tree - not the DOM, not pixels.** Section 3.1 steers away from
clean-DOM assumptions, but the deeper reason is that **pixel coordinates are not a durable
artifact**. A recorded `click(412, 257)` breaks on a different zoom, font stack or tenant
theme, and the brief guarantees tenants differ in exactly those ways. In a record-once /
replay-many system, a targeting primitive that cannot survive being written down is
disqualified. The AX tree also spans all three surfaces the brief names - modern web,
frameset legacy web, desktop (AX/UIA) - and is the closest analogue to what an operator
sees. *(The API key used here has access to a dedicated screenshot-and-coordinate
computer-use model. We deliberately did not use it, for this reason.)*

**Coordinates exist only for an instant.** `Surface.act` resolves geometry at action time
and discards it. `Action` structurally cannot express a raw `(x, y)`, so unreplayable
artifacts are not expressible.

**One policy chokepoint, identical for discovery and replay.** Prompt-level guardrails are
advisory, and during replay there is no model to instruct.

**Sessions are long-lived objects with an explicit owner.** Section 3.6 requires a human to
operate *the same live session*; a surface in a local variable dies when the function
returns. This decided the process topology, so it was settled first.

**Boundaries:** one process, no queue/DB/cluster (Section 7 anti-goals). Artifacts and evidence
are files - "reviewable" means diffable. Playwright is *transport only*; nothing above
`Surface` imports it or mentions the DOM.

## 2. Artifact schema

Split into a **public contract** (what a calling agent needs, and what a human approves)
and a **private body** (how it's done). Agent-invocable and human-reviewable pull in
opposite directions; merged, the document serves neither. Split, the contract renders
directly as a tool definition.

```jsonc
"contract": {
  "id": "member.savings_balance.read", "side_effects": "read_only",
  "app": { "archetype": "mockbank-core", "version_range": "*" },
  "lifecycle": { "state": "draft" },
  "inputs":  [ { "name": "password", "secret_ref": "mockbank-core.password" },
               { "name": "member_number", "type": "integer", "pattern": "^\\d{5}$" } ],
  "outputs": [ { "name": "savings_balance", "type": "currency" } ],
  "business_outcomes": ["MEMBER_NOT_FOUND", "PERMISSION_DENIED", "VALIDATION_ERROR"]
},
"body": { "steps": [ {
    "id": "s4", "action": "type", "value": { "$param": "member_number" },
    "target": { "strategies": [
      { "kind": "label_proximity", "label": "Member Number", "confidence": 0.75 },
      { "kind": "ordinal_in_role", "role": "textbox", "index": 0, "confidence": 0.40 },
      { "kind": "structural_path", "path": ".../LayoutTableCell[2]/textbox[1]", "confidence": 0.25 } ] },
    "expect": { "kind": "value_equals", "value": { "$param": "member_number" } } } ],
  "checkpoint": { "kind": "text_appears", "text": "MEMBER DETAIL" },
  "extract": [ { "output": "savings_balance", "type": "currency",
                 "target": { "strategies": [ { "kind": "label_proximity", "label": "Savings" } ] } } ] }
```

- **A target is a ranked strategy list, never one selector.** The app regenerates control
  ids every render and leaves inputs unnamed - representative, not adversarial. No single
  description covers both a named button and an anonymous textbox. `label_proximity` is the
  workhorse for table-layout forms where the label is a neighbouring cell.
- **Every step carries its own expectation**, so Section 3.3's *"what step, what expected, what
  observed"* is mechanical. The compiler emits **no** expectation rather than a vacuous
  one: a check that always passes manufactures false confidence.
- **No observed value is ever stored** - `$param` references and extraction locators only.
  Parameterisation is a *privacy mechanism*, not just an ergonomic one. Asserted against
  the whole serialised document, not per field; that caught three separate leaks (Section 6).
- **Credentials become `secret_ref`**, and are excluded from the caller-facing tool schema:
  the agent supplies the business input, the runtime supplies identity.
- **Keyed to app archetype + version range, not tenant** (Section 4).
- **`draft → approved`** gates unattended replay. Both committed capabilities ship as
  *drafts*: an approval is an assertion by a named person at a point in time, and does not
  travel meaningfully in a repository.

## 3. Determinism & error handling

Determinism rests on four things: replay never calls a model; **ambiguity is never a
resolution** (two controls named "Post" makes picking one a coin flip, so it fails); there
are **no sleeps** - every wait is against an observable fact, the usual reason
"deterministic" replay is quietly flaky; and inputs are validated at the boundary, where
failing means nothing was touched.

| Result | Meaning |
|---|---|
| `SUCCESS` | Checkpoint verified, declared outputs returned |
| `BUSINESS_OUTCOME` | Flow worked; the answer is "no such member" / "not authorised" |
| `FAILURE` | Step, expectation, observation, screenshot |
| `ESCALATED` | Cannot proceed safely |

A business outcome is deliberately **not** `ok`. Conflating it with failure leaves a
calling agent unable to distinguish *"the bank says no"* from *"our automation is broken"* - 
in a back-office context, the difference between answering a question and mis-servicing an
account.

**Recoverable conditions** are handled internally and *reported*: session expiry
(re-establish, retry), unexpected interstitial (dismiss via an **allowlisted** control),
transient error (reload, bounded retry), slow load (absorbed by waiting).

**Detection is declarative and lives at the app archetype, not in a recording.** Replay has
no LLM, so a signature catalogue is evaluated after every step. Per-recording signatures
would mean every capability re-learns what this product's error screens look like.
Signatures match *screen text*, not status codes - this app, like its real ancestors,
returns HTTP 200 for not-found, permission-denied and validation errors alike.

**The rule governing recovery:** re-establishing a session means replaying the steps that
got you there - harmless for a sign-in, catastrophic for a transfer. The worst outcome this
system can produce is a flow that half-completes a money movement and completes the second
half again on recovery. So **recovery may only re-run `safe` steps**; anything that writes
state escalates. All five fault types are exercised end to end (`evidence/replay-0*`).

**Drift is a signal, not self-healing.** Remaining strategies are evaluated anyway - free,
the observation is in memory - and disagreement is reported while the run proceeds.
Auto-repair would mean the artifact stops describing what replay does.

## 4. Heterogeneity & multi-tenant

`Surface` is the seam: `observe()` returns AX nodes, `act()` takes seven verbs. Because the
vocabulary is role/name/value/hierarchy, the mapping is near one-to-one to macOS
`AXUIElement` and Windows `IUIAutomation`. **The schema needs no change for desktop**: no
URLs in targets, no CSS, no coordinates - `structural_path` is an *accessibility* path, not
an XPath, precisely because a DOM path can't exist on a desktop app. The one web-specific
concept, `frame`, is a preference rather than an identity, so a frameless surface ignores it.

A capability belongs to a **vendor product**, keyed on `archetype` + `version_range`;
tenant appears only as provenance. Keying on tenant means re-recording the same flow
hundreds of times, which Section 3.7 names as the thing to avoid. Divergence is absorbed at three
layers:

1. **Locator ranking** - rebranding changes CSS, not accessible names. Most cosmetic
   divergence costs nothing.
2. **Signature overrides** - a tenant rendering "Member not on file" replaces one catalogue
   entry. *Built and tested.*
3. **Per-tenant step overrides** - not built; a patch document keyed by step id.

**Drift detection at scale** falls out of strategy agreement: across hundreds of tenants, a
rising fallback rate on one is an early warning its instance diverged, before anything
fails. That telemetry is what makes this viable at thousands of instances.

**Limits:** reuse is demonstrated at layer 2 only - no second tenant variant was built, so
"one artifact, two tenants" is argued, not shown. Desktop is argued, not shown.

## 5. Escalation & handoff

**Stuck** has four distinct triggers, because each needs a different human response:
discovery makes no progress; replay hits an unclearable condition; policy refuses a risky
step; or recovery would require re-running a state-changing step.

An intervention carries capability, goal, step, expectation, observation and on-screen
controls. An operator paged without that must reconstruct the automation's intent before
touching anything - and a half-understood manual intervention is worse than none.

The operator drives **the same browser**: frames over CDP `Page.startScreencast`, input
back through `Input.dispatch*` - the agent's own channel. No second browser, no
re-navigation; they land on the exact screen that stopped the automation.

```
AGENT ─takeover─▶ PENDING_HUMAN ─attach─▶ HUMAN ─handback─▶ RESUMING ─▶ AGENT
```

Each state earns its place. `PENDING_HUMAN` is real, not transient - the gap between "gave
up" and "a person arrived" is minutes, and during it *nobody* owns the session; collapsing
it would let the agent resume the moment it despaired. `RESUMING` exists because automation
must re-observe first - the human has changed the screen. Every actor calls `require()`
before acting, so *two owners never act at once* is a property, not an intention. On
operator disconnect control **stays with the human**: resuming onto a half-finished manual
edit is worse than waiting.

**Human actions are recorded against AX nodes, not coordinates** - the same vocabulary the
agent uses, which is what would let a human-assisted run be promoted into an artifact.

**Mocked and labelled as such:** operator auth, paging, on-call rotation, queue priority,
multi-operator arbitration. The mechanism is not mocked (`handshake handoff-demo`).

## 6. Safety

**Allowlist:** origins *and* path prefixes, plus action types. Separate, because the
interesting failure isn't "wandered to another site" but "wandered to `/admin` on the right
site".

**Risk is declared, never inferred.** An earlier version read the control's visible text
("post", "transfer" → irreversible). That fails in the direction that matters: a button
labelled **"Continue"** that commits a transfer classifies as *safe*. Whether an action is
irreversible is a fact about the *application*, not about wording chosen by whoever built
the screen. So side-effect class is declared per archetype
(`handshake.policy.archetype`), keyed on route + control, authored and reviewed alongside
the signature catalogue. It is applied at **compile time**, so a reviewer sees the `risk`
on every step while approving - and replay enforces the *reviewed* value rather than
re-deriving one against a page that may have changed. **Undeclared controls default to
`elevated`, not `safe`.**

Section 3.4 leaves the treatment to us: **irreversible actions are blocked and escalated, not
flagged.** A flag nobody reads before the money moves is not a control. Demonstrated
against a real write capability (`member.subaccount.open`, whose last step posts to the
core and is not idempotent):

| Run | Outcome | The core's journal |
|---|---|---|
| Unattended | all nine safe steps run, then `ESCALATED` at `Post Sub-Account` | **0 postings** |
| `--supervised <operator>` | `SUCCESS` | 1 posting |

The gate stops **at** the irreversible control, not before it: the operator arrives at a
filled-in confirmation screen with one decision left. An automation that gives up early is
not safe, it is useless. Both arms are asserted against the *application's* journal rather
than our own logs - "replay stopped" and "nothing was committed" are different claims.

**Data:** redaction at capture (never store-then-scrub); artifacts store how to obtain a
value, never the value; and the recorder scrubs unconditionally as defence in depth.

That third layer exists because a leak assertion over *committed evidence* found a password
and an account number on disk. Capture-time redaction covers what's read off a screen - not
a credential arriving another way: the goal text a human typed, and the model's narration
(*"Type password demo1234 into the Password field"*). The same class of bug hit the compiler
three times, including an expectation over a masked field where the bullet count leaks the
password's *length*. Each time the step bodies were already clean, which is why the next
path was easy to miss. The durable fix was asserting on the whole document. Worth being
blunt: **a credential in committed evidence survives in git history after you delete it.**

### Where this model would not hold

- **Declared risk is only as good as the declaration.** The inference problem is gone, but
  an archetype config that misses a control now falls to the `elevated` default - which
  runs. Only `irreversible` blocks. Coverage of the config is the new dependency.
- **The allowlist is route-level, not intent-level** - it can't tell reading an account from
  closing it if both live under `/member`.
- **No idempotency keys.** Recovery won't re-run state-changing steps, but nothing detects
  that a *previous* run already posted. Real money movement needs a key round-tripped
  through the app, which legacy cores rarely offer; the practical mitigation is a
  pre-check read, which `member.subaccount.open` *declares* as a precondition but does not
  yet enforce.
- **Redaction is best-effort on unlabelled data** - no recognised label and no recognisable
  shape means it passes through.
- **Prompt injection is unaddressed.** Screen text becomes model context during discovery.
  The chokepoint bounds the blast radius; the loop has no injection defence.
- **`--allow-draft`** is an obvious hole if it ever reaches a scheduler.

## 7. Cuts

| Cut | Why |
|---|---|
| Queues, clusters, DB, tenant-management plane | Section 7 anti-goals; files and one process are the right size |
| Desktop `Surface` | Seam is real and the schema needs no change; a working AX/UIA driver is weeks |
| Console polish, auth, multi-operator routing | Section 3.6 permits a mocked console; spend went to the control-transfer model |
| UI-drift self-healing | Brief calls drift *secondary*; auto-repair makes the artifact stop describing replay |
| Assisted LLM recovery on replay | Declined - muddies the determinism claim, the thing I most want crisp |
| Second tenant variant | Time. Signature overrides tested; end-to-end demo not built |
| Enforcing declared preconditions | Declared in the schema and on the write capability; not yet checked at replay |


**Honest note on provenance.** Two capabilities ship. The read capability was recorded by
a real discovery run. The write capability is **hand-authored** - the free-tier quota ran
out part-way through its discovery run (`evidence/discovery-02-write-partial/`), and its
purpose is to exercise irreversible-action gating, which does not depend on how the
artifact was produced. Rather than leave that in a footnote, the schema carries a
`provenance` block and a test asserts the distinction: a recorded artifact describes a flow
that demonstrably ran, an authored one describes a flow somebody *believes* runs, and a
reviewer must be able to tell them apart.

**Built as the one stretch goal (Section 8).** An agent-facing catalog exposes saved capabilities
as callable tools: `GET /capabilities` renders each artifact's `contract` block as a
function-calling definition with **no transformation** - the payoff of splitting contract
from body - and `POST /capabilities/{id}/invoke` runs it and returns the typed result. A
real model was given the catalog and the question *"what is the savings balance for member
12345?"*, chose `get_member_savings_balance`, and got `$4,823.19` back, knowing nothing
about browsers or the bank's screens (`scripts/agent_invokes_capability.py`).

The catalog's guarantees are refusals as much as service: a draft is listed but not
callable (`409` - a model cannot judge whether a recording was ever reviewed, the catalog
can); an irreversible capability without a named supervisor is refused (`423`, rather than
escalating into a void an HTTP caller cannot answer); and a caller offering a credential is
rejected (`400`), because accepting one would make `secret_ref` decorative. The second
stretch goal - cross-tenant reuse - was deliberately **not** taken: Section 8 allows one or two,
and Section 3.7 says multi-tenant need not be built.

**Next, in order:** (1) a second tenant variant, turning Section 4 above from prose into a
passing test; (2) a fixture `Surface` over a static AX tree, which is what would turn the
desktop seam from an argument into a passing test; (3) enforce declared preconditions at
replay - the practical answer to missing idempotency keys; (4) multi-run stability scoring
to gate `draft → approved`; (5) re-record the write capability once quota allows, so both
capabilities are observed rather than one asserted.

**Time-box:** roughly two focused days, per Section 9. 99 tests - unit tests need no network and
no model; the end-to-end suite drives a real browser with injected faults.
