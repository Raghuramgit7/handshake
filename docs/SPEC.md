# Take-home Spec (assembled part by part)

> Source: PDF provided in sections. This file is the running transcription/summary.
> Assessment criterion stated up front: **"How you design and implement a computer-use
> system under realistic constraints. We care more about clear thinking, sound trade-offs,
> and a working core than about breadth of features."**

---

## Part 1 — Context

**Domain.** AI agents for banks and credit unions. This project is the *backend integration
layer* — the thing that gives those agents hands to operate an institution's back-office
applications.

**Scope boundary.** If a system has an API, integrate via the API. That path is explicitly
**out of scope**. This system exists for the long tail of legacy apps with no API: core
banking screens, servicing tools, admin consoles — where the only way in is to drive the UI
as a human operator would.

**Core mechanic (record-once / replay-many).**
1. An LLM ("computer use") figures out how to accomplish a task **the first time**.
2. What it learned is turned into **deterministic, replayable automation** that no longer
   needs the model in the loop.
3. Each recording becomes a **reusable, reviewable, parameterized capability** that agents
   invoke on demand — reliably and cheaply — without re-reasoning about the UI each time.

**Separation of concerns.** The agent-facing product decides *what* to do; this system is
*how* it reliably and safely does it inside legacy bank software with no other way in.

### The real environment — three shaping properties

1. **Stable UIs, but real runtime errors.**
   Enterprise business apps change slowly — that stability is what makes record/replay
   viable. The hard part is **not** constant drift. It is that replay must accommodate
   errors and exceptional states that legitimately occur at runtime:
   - validation errors
   - "record not found"
   - permission denials
   - unexpected confirmation dialogs
   - session / timeout expiry
   - transient slowness
   - outright app errors

   > "A capability that only works on the happy path is not useful in production."

2. **Heterogeneous, often legacy surfaces.**
   May be a modern web app, a legacy web app (server-rendered, framesets, deeply nested
   tables, non-semantic markup, no test IDs), or a **native desktop application**.
   Cannot assume clean DOM, stable selectors, or an API. Often the only reliable surface
   is what a human operator sees and does.

3. **Multi-tenant at scale.**
   Hundreds of tenants (institutions) x ~20 apps each = thousands of app instances.
   Many tenants run **the same underlying vendor product** configured, branded, and
   versioned differently. Automation for one tenant should **generalize — or degrade
   gracefully** — across others rather than being rebuilt from scratch.

### Meta

- Build a **small but real version end to end**, designed with those realities in mind,
  **implemented against one concrete surface**.
- **Intentionally under-specified.** Judgment on open-ended problems is being assessed.
  Where the brief doesn't dictate an answer: **make a decision, and say why.**

---

## Part 2 — The problem

Build a system that can:

1. **Take a goal in natural language** for a target application. Examples given:
   - "look up member 12345 and read their current savings balance"
   - "open a new sub-account for this member and reach the confirmation screen"
   - (if using a public proxy target) "add a specific item to the cart and reach the
     checkout review page"

2. **Use an LLM to accomplish that goal by driving a real application surface** —
   observing current state, deciding what to do, acting. The surface *may* be a browser,
   but treat that as **one case of a more general "computer use" problem**: accessibility
   tree, screenshot + coordinates, OS-level automation are all fair game.

3. **Record the successful run as a structured, reusable artifact** — a **typed, versioned**
   description of the flow:
   - the steps taken
   - how each target element/control is identified
   - any data to extract

   and it must be **decoupled from the raw model transcript**.

4. **Replay that artifact deterministically** — re-run the recorded flow **without the LLM
   in the decision loop**, using **stable element/control targeting**, and **report
   success/failure**.

5. **Escalate to a human when stuck** — when the system can't safely proceed, route an
   **intervention request** to a human operator and **let them take control of the live
   session**, then **hand control back**.

6. **Stay within safety guardrails throughout** — respect an **allowlist** of what the
   agent is permitted to do, and **avoid leaking or persisting sensitive data** (regulated
   financial data).

**The through-line:**
> The model discovers. The artifact becomes a reusable capability. Deterministic replay is
> how the AI agent invokes it in production.

---

## Part 3 — Core requirements (MUST-HAVE)

> "These are the requirements we will evaluate against. How you satisfy them is up to you."
> **This section is the rubric.**

### 3.1 Goal-driven agent loop
- Accept a **goal + a target** (app / URL / entry point) as input.
- Run an **LLM-driven observe -> decide -> act loop** against a **live surface** until the
  goal is met or a stopping condition hits (**max steps, timeout, dead-end**).
- Must **actually interact with a real UI** (click, type, navigate, read state).
- Mechanism is our choice (DOM automation, a11y tree, screenshot + coordinates, OS-level).
- **"Bias toward an approach that would still work when the surface has no clean DOM —
  that's the common case in our environment."**

### 3.2 Structured artifact (an agent-invocable capability)
After a successful run, emit a **typed, serializable** artifact capturing the reusable flow.
**"Think of it as a capability an AI agent can call — so it needs a clear contract, not just
a step list."** At minimum:
- the **ordered steps / actions**
- **how each target element/control is identified** (*with your reasoning about robustness*)
- **typed input parameters** (supplied per invocation, e.g. a member ID)
- **typed outputs / data to extract and their shape** (what the agent gets back)
- a **checkpoint or success condition**

Must be **versioned and reviewable** — both a human reviewer and a calling agent should
understand what it does, what it needs, what it returns.

> **"Design the schema deliberately; it's a focal point of the evaluation."**

### 3.3 Deterministic replay (the production execution path)
- Given a saved artifact + input parameters, replay **without invoking the LLM for
  decisions**. This is the production path an AI agent triggers.
- Must use **stable element/control targeting**, **verify the checkpoint**, and **return
  declared outputs** to the caller.
- **Handle errors and exceptional states explicitly.** The interesting failures are not
  layout drift — they are runtime conditions: validation error, "record not found",
  permission denial, unexpected dialog, session timeout, slow/failed load. Replay must
  **detect these and respond deliberately rather than blindly proceeding.**

  **Required three-way distinction in the result contract:**
  1. **Expected business outcomes** the caller needs to know about
     (e.g. "no such member" is a *legitimate result, not a crash*)
  2. **Recoverable conditions** (dismiss a known interstitial, wait/retry a transient load)
  3. **Hard failures** that stop and surface a clear, debuggable error

- Report a **clear, structured result**: success (with outputs), a known business outcome,
  or a failure with enough detail to debug — **what step, what was expected, what was
  observed.**

### 3.4 Safety & policy guardrails
- Enforce an **explicit, configurable allowlist** (permitted domains/routes, and **which
  action types** are allowed). The agent **must not act outside it**.
- **Distinguish safe/reversible from risky/irreversible actions**, handle the risky class
  conservatively — **block, require confirmation, or flag — your call, justify it**.
- **Never persist secrets or raw sensitive data** (credentials, tokens, full PII) into
  artifacts or logs. **Redact appropriately.**

### 3.5 Evidence / observability
- **Structured log of what the agent did and why.**
- **At least one richer signal on failure** (screenshot, DOM snapshot, trace — our choice).

### 3.6 Human-in-the-loop escalation & handoff
Triggers: agent stuck during discovery; replay hits an unrecoverable condition; a
risky/irreversible step needs a person to decide.

- **Detect and route.** Identify a stuck/blocked state, raise an **intervention request**
  to a human operator carrying enough context to act on: *which capability/goal, the
  current step, the current state or screenshot, and why it stopped.*
- **Take control of the live session.** The human operates **the same live session the
  automation was using — not a fresh one** — performs manual steps, then **hands control
  back** so the run can resume or complete. **Preserve context and evidence across the
  handoff, and record what the human did.**
- **The seam this implies:** automation must be able to **pause, cede control, and resume
  on the same session**, and there must be **a way to know who is (or should be) in
  control**.

**Scope note (explicit):** A full real-time co-browsing operator console is **out of scope**.
Wanted: *pause automation, expose the live session for manual control (even a bare/mock
operator surface), signal resume, capture the human's actions* — **plus a clear design for
the rest**. **"Mock the operator UI if needed, but make the handoff mechanism and the
control-transfer model real and well-reasoned."**

### 3.7 Design for heterogeneity & scale (DESIGN, not necessarily BUILD)
Implement against one concrete surface, but the **write-up** must credibly address:

- **Surface abstraction:** how the artifact schema and replay engine extend from the chosen
  surface (e.g. web app) to a **legacy web app** and/or a **desktop app**. *"What's the seam
  between 'how we perceive/act on a surface' and 'the recorded flow'?"*
- **Multi-tenant reuse:** hundreds of tenants x ~20 apps, many sharing the same vendor
  product. How to represent an artifact so it can be **reused (or safely
  specialized/overridden) across tenants running the same app**, rather than re-recorded
  per tenant. **How to detect and manage per-tenant/version drift.**

> "We don't expect you to implement multi-tenant or desktop support. We do expect the core
> abstractions not to paint you into a corner."

---

## Part 4 — Explicitly our call

> "We are not prescribing any of the following. Choose what you think is best and
> **defend it in your write-up**."

- Language, runtime, frameworks
- LLM provider / model, and **how you prompt and structure the agent loop**
- Computer-use technology (Playwright, Puppeteer, Selenium, a CUA/agent SDK,
  screenshot-based control, **accessibility APIs**, OS automation frameworks, etc.)
- **Target application** — no real bank system, and **"you should not try to obtain one."**
  Pick a proxy target exercising the interesting problems: **a non-trivial multi-step flow
  (search -> detail -> action, or a multi-field form with a confirmation step)**. Good
  options: public demo/sandbox site, a local sample app we build or mock, or — *"if you
  want to lean into the 'legacy/no-clean-DOM' reality"* — **an intentionally hostile
  surface (iframes/framesets, table-based layouts, no test IDs)** or a simple desktop app.
  Public sites: respect terms and rate limits, **never real credentials or real PII**.
- The artifact schema and how it's stored/serialized
- How determinism is achieved on replay (locator strategy, fallbacks, waiting, etc.)
- Architecture and boundaries (single process vs services, sync vs queued).
  **"Simpler is fine if justified."**

### The one thing that is NOT our call

> **"The discovery run has to be real. At least one genuine LLM-driven run against a
> live surface, with the evidence in `/evidence/` to show it happened. That's the heart
> of the project and we can't assess a description of it. You'll need your own model API
> access; a single successful run is not an expensive thing to produce."**

Hard requirements this creates:
- At least one **real** LLM-driven discovery run against a live surface.
- Evidence committed at the path **`/evidence/`**.

### Everywhere else

> "A clean seam is fine. The operator console, a desktop surface, anything Section 3
> already lets you stub — **mock it deliberately and document what you mocked and why.**
> We'd rather see a well-designed seam than a stalled project."

---

## Part 5 — Scope & expectations

**AI-assisted development is assumed and encouraged** (Cursor, Claude, Copilot).
**"That assumption sets the bar"**: with modern tooling the scaffolding-heavy parts
(agent loop, schemas, replay executor, guardrails, logging) come together fast — so what
is wanted is **a complete end-to-end vertical slice touching every core requirement in
Section 3**, not one or two of them.

### The required working thread

> goal -> an LLM-driven run that completes it -> a saved capability artifact ->
> a deterministic replay with input params, outputs, and error/outcome handling ->
> a human-escalation path that can take over the live session -> **evidence for both runs**

### What is actually graded

> "Because implementation throughput is no longer the bottleneck, **the real test is
> judgment and integration**: the quality of your **artifact schema**, your
> **locator/control-robustness strategy**, your **error taxonomy**, your
> **control-transfer model**, and **how coherently the pieces fit together.** That's where
> we'll focus, and **you should be ready to defend every decision.**"

### Depth vs breadth — the governing rule

- **Go deep where it matters** — the **artifact schema**, **deterministic replay plus
  error handling**, and the **safety/escalation model** are *the load-bearing pieces*.
- **"Cut depth, not whole capabilities."** Prefer **a thin-but-real version of every core
  requirement over a polished subset.**
- Keeping something minimal, stubbed at a clean seam, or mocked (operator UI, desktop
  surface) is fine — **"as long as it's intentional, documented, and the seam and design
  are real."**
- **"Say what you cut and why, and what you'd build next with more time."**

---

## Part 6 — Deliverables

> **"Please use these exact paths and headings — we read a lot of submissions side by
> side."** Treat as a literal checklist.

### 1. Source code in a **public git repository**, with `/README.md` covering:
- how to set up and run it (**including any keys/config needed, and how to run without
  live services if applicable**)
- **a demo path**: the exact command(s) to run the agent on a goal, then replay the
  resulting artifact

### 2. A design write-up at `/REPORT.md` (~1–3 pages), using **these seven headings**:
1. **Architecture** — architecture, key decisions, trade-offs
2. **Artifact schema** — the schema and why shaped that way
3. **Determinism & error handling** — how replay is made deterministic; how runtime errors
   and exceptional states are detected/handled (and, *secondarily*, any UI drift)
4. **Heterogeneity & multi-tenant** — extension to legacy web and desktop surfaces, and
   reuse across institutions running the same app (see 3.7)
5. **Escalation & handoff** — how "stuck" is detected, how a human takes control of the
   live session, how control is handed back
6. **Safety** — the guardrail model **and its limits**
7. **Cuts** — what was deliberately left out, and what would be built next

### 3. `/evidence/` — demonstration of the end-to-end flow
- a saved example artifact
- logs from **both a discovery run and a replay run**
- **ideally one replay that hits an error or exceptional state** (bad input, not-found
  result, or injected/simulated failure) showing detection and reporting
- short screen recording welcome but **optional**

---

## Part 7 — Evaluation criteria (weighted roughly in this order)

1. **System design.** Clear boundaries, sensible data models, good trade-offs, appropriate
   simplicity. **"The artifact schema and replay contract are central."**
2. **Correctness of the core loop.** Agent actually completes a real goal; artifact replays
   deterministically and verifies success.
3. **Robustness & error handling.** How replay detects/responds to runtime errors and
   exceptional states; **how cleanly it separates expected business outcomes from
   recoverable conditions and hard failures**; sound locator, wait, and checkpoint strategy.
4. **Human-in-the-loop escalation.** A real, well-reasoned mechanism — **"not just a TODO."**
5. **Generalization to the real environment.** Credible design story for heterogeneous
   surfaces and cross-tenant reuse **"without brittle assumptions or per-tenant rebuilds."**
6. **Safety & data handling.** Allowlist enforcement, risky/irreversible action treatment,
   redaction of regulated financial data.
7. **Code quality.** Readable, **reasonably typed and tested where it counts**, easy to run.
8. **Communication.** Write-up makes reasoning, trade-offs, and cut lines clear.

### Explicit anti-goals

> **"We do not reward feature breadth, framework name-dropping, or building scaling
> infrastructure (queues, clusters, multi-tenant plumbing). Designing your core
> abstractions so they could scale to the real environment is valuable; prematurely
> building that infrastructure is not. A small, correct, well-argued system is the goal."**

---

## Part 8 — Optional stretch goals

> "Only if you have time and a solid core. **Pick at most one or two — depth over breadth.**"

- **Agent-facing capability interface** — expose saved artifacts as a catalog of callable
  capabilities (tool/function-calling surface or API endpoint) an AI agent could discover
  and invoke by name with typed args — **and show one being invoked**
- **Code generation** — emit a runnable test/automation snippet (page object, test file)
  from an artifact
- **Confidence & approval** — score artifacts by replay reliability; gate unattended replay
  on approval state (**draft → approved**)
- **Assisted fallback** — on replay failure, a **bounded, policy-checked** LLM recovery for
  a **single step** (never open-ended), recorded as evidence
- **Canonicalization / cross-tenant reuse** — normalize routes/values into parameterized
  patterns (`/item/12345` → `/item/:id`), and/or apply one artifact recorded on a "base"
  app to a second slightly different variant (stand-in for two tenants on the same vendor
  product) with per-variant overrides
- **Multi-run stability** — replay N times, report a stability/flakiness signal

---

## Part 9 — Ground rules

- **AI-assisted development assumed and encouraged.** "We care about the result, the
  design, and your reasoning — not whether you hand-wrote every line. **The flip side: you
  own everything you submit and must be able to explain and defend any part of it in
  detail.**"
- **Don't automate against sites** where it would violate terms, harm the service, or
  require real credentials. **Prefer sandboxes, demo sites, or a local app.**
- **Keep secrets out of the repo.**
- **Time-box it yourself.** No deadline, but *"this is not meant to consume your month —
  we're evaluating judgment, not endurance. If you stop early, document the rest as next
  steps."*
