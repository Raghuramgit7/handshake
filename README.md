# Handshake

Record-once / replay-many computer use for legacy back-office banking software.

An LLM figures out how to do a task **once**, by driving a real UI. What it learned is
compiled into a typed, reviewable **capability artifact**. Every run after that is
deterministic - no model in the decision loop - and returns a typed result an AI agent can
branch on. When the automation cannot safely proceed, a human takes over **the same live
browser session** and hands it back.

```
goal ──▶ LLM discovery ──▶ artifact ──▶ human review ──▶ deterministic replay ──▶ typed result
                                                              │
                                                    cannot proceed safely
                                                              ▼
                                             escalation ──▶ operator takes the live session
```

Design decisions and their trade-offs are in **[REPORT.md](REPORT.md)**. The reasoning
behind each one, including the ones that were wrong first, is in
**[docs/DECISIONS.md](docs/DECISIONS.md)**.

---

## Setup

Requires **Python 3.12+**. About two minutes.

```bash
python3 -m venv .venv
./.venv/bin/pip install -e ".[dev]"
./.venv/bin/python -m playwright install chromium
```

### Configuration

| Variable | Needed for | Notes |
|---|---|---|
| `GEMINI_API_KEY` | `discover` only | Free key from [aistudio.google.com/apikey](https://aistudio.google.com/apikey). The free tier's per-day quota is easy to exhaust; everything else works without it. |
| `HANDSHAKE_MODEL` | optional | Default `gemini-3.5-flash` |
| `HANDSHAKE_MODEL_FALLBACK` | optional | Default `gemini-2.5-flash` |

```bash
cp .env.example .env    # then fill in GEMINI_API_KEY
```

**Everything except `discover` runs with no model access and no API key.** Replay is the
production path and never calls an LLM, so the interesting half of this system - the
artifact, deterministic replay, the error taxonomy, escalation, handoff - can be exercised
offline. That is a property of the design, not a convenience for reviewers.

Secrets are never committed. `.env` is gitignored, artifacts store secret *references*
rather than values, and the evidence recorder scrubs registered secrets and known
regulated patterns from everything it writes.

---

## Demo path

Start the mock core-banking app in one terminal and leave it running:

```bash
./.venv/bin/python -m uvicorn mockbank.app:app --port 8800
```

### 1. Discover - the LLM drives a real UI

```bash
./.venv/bin/python -m handshake.cli discover \
  --goal "Sign in as operator jsmith with password demo1234, then look up member 12345 and read the value shown beside the 'Savings Balance' label." \
  --url http://127.0.0.1:8800/login \
  --capability-id member.savings_balance.read \
  --capability-name get_member_savings_balance
```

Writes a trace to `evidence/discovery-*/` and compiles
`capabilities/mockbank-core/member.savings_balance.read.json`.

*Needs `GEMINI_API_KEY`. A capability is already committed, so you can skip straight to
replay.*

### 2. Approve - unattended replay is gated on review

```bash
./.venv/bin/python -m handshake.cli approve \
  capabilities/mockbank-core/member.savings_balance.read.json --by "your name"
```

### 3. Replay - deterministic, no model

```bash
./.venv/bin/python -m handshake.cli replay \
  capabilities/mockbank-core/member.savings_balance.read.json -p member_number=12345
```

```
SUCCESS - returned savings_balance
  ok  s1 type    textbox "Operator ID"      via label_proximity (3/3 strategies agreed)
  ok  s2 type    textbox "Password"         via label_proximity (3/3 strategies agreed)
  ok  s3 click   button  "Sign On"          via role_name       (3/3 strategies agreed)
  ok  s4 type    textbox "Member Number"    via label_proximity (3/3 strategies agreed)
  ok  s5 click   button  "Search"           via role_name       (3/3 strategies agreed)

  savings_balance = $4,823.19
```

### 4. The parts that matter - errors and exceptional states

A capability that only works on the happy path is not useful in production, so the
interesting runs are these:

```bash
CAP=capabilities/mockbank-core/member.savings_balance.read.json
FAULT=http://127.0.0.1:8800/_admin/fault

replay() { ./.venv/bin/python -m handshake.cli replay "$CAP" "$@"; }
fault()  { curl -s -X POST "$FAULT/clear" >/dev/null
           if [ -n "${1:-}" ]; then curl -s -X POST "$FAULT?$1" >/dev/null; fi; }

replay -p member_number=99999    # BUSINESS_OUTCOME MEMBER_NOT_FOUND
replay -p member_number=34567    # BUSINESS_OUTCOME PERMISSION_DENIED
replay -p member_number=abc      # REJECTED at the boundary

fault expire_session=true ; replay -p member_number=12345   # detects, recovers, completes
fault interstitial=true   ; replay -p member_number=12345   # dismisses, carries on
fault app_error=true      ; replay -p member_number=12345   # stops, does not retry
fault                                                       # clear
```

### 5. Escalation and live handoff

```bash
./.venv/bin/python -m handshake.cli handoff-demo
```

Drives a replay into an escalation, then serves an operator console at
<http://127.0.0.1:8801/operator>. The session stays alive and frozen. Click **take
control** and you are driving the *same browser* the automation was using - landed on the
exact screen that stopped it. Act, then hand back; automation re-observes and resumes.

### 6. A capability that commits - and the gate in front of it

`member.subaccount.open` opens a sub-account. Its final step posts to the core and
**cannot be undone**; pressing it twice opens two accounts.

```bash
CAP=capabilities/mockbank-core/member.subaccount.open.json
open_subaccount() {
  ./.venv/bin/python -m handshake.cli replay "$CAP" \
    -p member_number=12345 \
    -p "product=Vacation Club Savings" \
    -p initial_deposit=250.00 "$@"
}

./.venv/bin/python -m handshake.cli approve "$CAP" --by "your name"

# Unattended: runs all nine safe steps, then stops at the irreversible one.
open_subaccount
curl -s http://127.0.0.1:8800/_admin/postings     # → [] - nothing was committed

# Supervised: an irreversible step runs only with a named human accountable.
open_subaccount --supervised "your name"
curl -s http://127.0.0.1:8800/_admin/postings     # → one posting
```

The operator arrives at a filled-in confirmation screen with one decision left to
make - the gate stops *at* the irreversible control, not before it. An automation
that gives up early is not safe, it is useless.

*This capability is **hand-authored**, not discovery-recorded: the free-tier quota ran
out part-way through its discovery run (`evidence/discovery-02-write-partial/`). The
artifact says so in its `provenance` block. The read capability above is
discovery-recorded.*

### 7. The catalog - capabilities as tools an agent can call

```bash
./.venv/bin/python -m handshake.cli serve          # http://127.0.0.1:8802
./.venv/bin/python scripts/agent_invokes_capability.py
```

The script asks a real LLM *"What is the current savings balance for member 12345?"*,
gives it the catalog's tool definitions, and calls whichever tool it picks:

```
The agent discovers 2 capability(ies):
  get_member_savings_balance   read_only     callable
  open_member_subaccount       irreversible  not callable

  [gemini-3.5-flash chose a tool]
  → calls get_member_savings_balance({"member_number": "12345"})
  ← success
      savings_balance = $4,823.19
```

The agent knows nothing about browsers, locators, or the bank's screens. The tool
definitions are the artifacts' own `contract` blocks rendered unchanged - the payoff of
splitting contract from body. The catalog refuses a draft (`409`), refuses an irreversible
capability without a named supervisor (`423`), and refuses a caller that tries to supply a
credential (`400`).

*Falls back to a scripted caller if no `GEMINI_API_KEY` is set - the contract is the point,
not the model.*

### Regenerate all committed evidence

```bash
./scripts/make_evidence.sh              # includes a discovery run (needs a key)
./scripts/make_evidence.sh --replay-only  # deterministic runs only, no key needed
```

The script names each run it produces, so it rewrites `evidence/<name>/` in place.
Runs started any other way - including every command above - land in
`evidence/_scratch/`, which is gitignored. Following this demo therefore leaves the
committed evidence set untouched and `git status` clean.

---

## Tests

```bash
./.venv/bin/python -m pytest -q          # 99 tests
./.venv/bin/python -m pytest -q tests/test_end_to_end.py   # real browser + injected faults
```

Unit tests are fast and need nothing. `test_end_to_end.py` drives a real browser against a
real server and interrupts it deliberately; it starts its own MockBank instance.

---

## What's here

```
src/handshake/
  surface/     perception + action. Accessibility-tree based, not DOM or pixels.
  llm/         provider seam; Gemini implementation. Used only by discovery.
  discovery/   the LLM observe → decide → act loop, and the trace it produces.
  compiler/    trace → capability artifact. Deterministic; no model involved.
  artifact/    the schema. Typed, versioned, contract/body split.
  replay/      deterministic engine, locator resolver, state classifier, result contract.
  policy/      the allowlist / risk / redaction chokepoint every action passes through.
  session/     control-transfer state machine, interventions, operator console.
  catalog/     capabilities exposed as tools an AI agent can discover and invoke.
  evidence/    structured run recorder.

mockbank/      the target app: deliberately hostile, with injectable faults.
capabilities/  compiled artifacts (JSON, diffable).
evidence/      committed runs - see evidence/README.md.
docs/          DECISIONS.md (the reasoning, including what was wrong first) | PLAN.md
```

### The target application

There is no real bank system here and none was sought. `mockbank/` is a stand-in, built
**deliberately hostile** because the premise collapses otherwise: if the app under
automation is easy to automate, nothing about the design has been tested. It regenerates
every control id on each render, gives its form inputs no accessible name, puts content in
a nested frame, and returns HTTP 200 for not-found, permission-denied and validation
errors alike. Those properties are asserted by tests, so they cannot quietly regress.

All data is fabricated. No real credentials, no real PII.
