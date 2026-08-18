#!/usr/bin/env bash
# Regenerate the committed evidence set (brief section 6.3).
#
# Produces one discovery run, one clean replay, one business outcome, and one
# replay that hits an injected runtime fault and recovers -- the brief asks
# specifically for an error/exceptional-state replay, because a capability that
# only works on the happy path is not useful in production (section 1).
#
# Requires MockBank on :8800. Discovery additionally requires GEMINI_API_KEY;
# pass --replay-only to regenerate just the deterministic runs, which need no
# model access at all.
#
# Each run is named here, via HANDSHAKE_EVIDENCE_RUN, so the committed set is
# produced under its final name. Runs started any other way land in
# evidence/_scratch/ and stay out of the deliverable.
set -euo pipefail

CAP=capabilities/mockbank-core/member.savings_balance.read.json
BASE=${MOCKBANK_URL:-http://127.0.0.1:8800}
PY=${PY:-./.venv/bin/python}

fault() { curl -sf -X POST "$BASE/_admin/fault/clear" >/dev/null; \
          [ -n "${1:-}" ] && curl -sf -X POST "$BASE/_admin/fault?$1" >/dev/null || true; }

banner() { printf '\n\033[1m══ %s\033[0m\n' "$1"; }

if [ "${1:-}" != "--replay-only" ]; then
  banner "discovery - a real LLM-driven run"
  HANDSHAKE_EVIDENCE_RUN=discovery-01-llm-run \
  $PY -m handshake.cli discover \
    --goal "Sign in as operator jsmith with password demo1234, then look up member 12345 and read the value shown beside the 'Savings Balance' label." \
    --url "$BASE/login" \
    --capability-id member.savings_balance.read \
    --capability-name get_member_savings_balance
  $PY -m handshake.cli approve "$CAP" --by "reviewer" --note "Reviewed after discovery."
fi

banner "replay - success"
fault ""
HANDSHAKE_EVIDENCE_RUN=replay-01-success \
  $PY -m handshake.cli replay "$CAP" -p member_number=12345 || true

banner "replay - business outcome (no such member)"
fault ""
HANDSHAKE_EVIDENCE_RUN=replay-02-member-not-found \
  $PY -m handshake.cli replay "$CAP" -p member_number=99999 || true

banner "replay - business outcome (permission denied)"
fault ""
HANDSHAKE_EVIDENCE_RUN=replay-03-permission-denied \
  $PY -m handshake.cli replay "$CAP" -p member_number=34567 || true

banner "replay - session expires mid-flow, replay recovers"
fault "expire_session=true"
HANDSHAKE_EVIDENCE_RUN=replay-04-session-expired-recovered \
  $PY -m handshake.cli replay "$CAP" -p member_number=12345 || true

banner "replay - unexpected interstitial, dismissed"
fault "interstitial=true"
HANDSHAKE_EVIDENCE_RUN=replay-05-interstitial-dismissed \
  $PY -m handshake.cli replay "$CAP" -p member_number=12345 || true

banner "replay - application fault (hard failure, not retried)"
fault "app_error=true"
HANDSHAKE_EVIDENCE_RUN=replay-06-app-fault-hard-failure \
  $PY -m handshake.cli replay "$CAP" -p member_number=12345 || true

fault ""
printf '\n\033[1mevidence written to evidence/\033[0m\n'
