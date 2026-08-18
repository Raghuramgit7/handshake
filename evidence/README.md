# Evidence

Runs of the end-to-end flow (brief section 6.3). Regenerate with `scripts/make_evidence.sh`.

Each directory holds a structured `run.jsonl` - what happened and *why*, one JSON
object per line. Failures additionally carry a screenshot and a `final-screen.json`
describing the screen in accessibility terms, so a reviewer can read what went wrong
without opening the image.

| Run | What it demonstrates |
|---|---|
| `discovery-01-llm-run` | A real LLM-driven run against the live app. Gemini signed in, searched member 12345, and read the savings balance in 6 steps - navigating an input with no accessible name inside a nested frame. `trace.json` is the raw record the compiler consumes. |
| `replay-01-success` | Deterministic replay. No model is called. Every step resolved by its primary locator strategy, with all strategies agreeing. |
| `replay-02-member-not-found` | `BUSINESS_OUTCOME / MEMBER_NOT_FOUND`. The flow worked; the answer is "no such member". Not a failure. |
| `replay-03-permission-denied` | `BUSINESS_OUTCOME / PERMISSION_DENIED`. Renders HTTP 200 as a normal-looking page, so it is detected by screen signature rather than status code. |
| `replay-04-session-expired-recovered` | The session expires mid-flow. Replay detects it, re-establishes by re-running only the idempotent prefix, and completes. Reported as a recovery, not a failure. |
| `replay-05-interstitial-dismissed` | An unexpected confirmation page is interposed. Replay dismisses it via an allowlisted control and carries on. |
| `replay-06-app-fault-hard-failure` | The application faults. Replay stops rather than retrying, and reports step, expectation, and observation. Screenshot attached. |

## Reading a run

```bash
handshake show-evidence replay-04-session-expired-recovered
```

## Data handling

Nothing here contains credentials or regulated values. Redaction happens on the way
*into* the pipeline (screen text is scrubbed before it reaches a model or a log) and
again unconditionally at the recorder, which scrubs registered secrets and known
patterns - account numbers, SSNs, card and routing numbers - from every value it
writes. Extracted outputs are returned to the caller; evidence records only that an
output was produced.

**One exception, stated plainly:** `discovery-01-llm-run` was recorded before the
recorder-level scrubbing existed, and its files were scrubbed retroactively with the
same function rather than at write time. The run itself is genuine and unmodified in
substance. Every replay run in this directory was scrubbed at write time.
