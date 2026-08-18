"""Evidence - the record of what actually happened.

Brief section 3.5 asks for a structured log of what the agent did and why, plus at least
one richer signal on failure. section 6 fixes the location: ``/evidence/``.

Two rules shape this module:

  - **Everything written here has already been redacted.** The recorder is not
    where scrubbing happens; by the time a value arrives it must already be
    safe. Putting redaction at the write boundary would leave raw values sitting
    in memory and in any exception traceback along the way.

  - **Screenshots are captured on failure, not on every step.** A screenshot per
    step turns a 20-step run into 20 images of a bank screen, most of which
    nobody will ever look at, all of which are regulated data at rest. On
    failure the picture earns its cost.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from handshake.policy.redaction import REDACTED, scrub

EVIDENCE_ROOT = Path("evidence")


@dataclass(slots=True)
class RunRecorder:
    """Writes one run's evidence to ``evidence/<run_id>/``."""

    run_id: str
    kind: str  # "discovery" | "replay"
    root: Path = EVIDENCE_ROOT
    # Declared so `slots=True` reserves it; opened in __post_init__.
    _log: IO[str] | None = field(default=None, init=False, repr=False)
    #: Literal values that must never appear on disk - credentials the runtime
    #: supplied for this run. See `register_secrets`.
    _secrets: set[str] = field(default_factory=set, init=False, repr=False)

    def __post_init__(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        self._log = (self.dir / "run.jsonl").open("a", encoding="utf-8")
        self.event("run.started", kind=self.kind, run_id=self.run_id)

    @property
    def dir(self) -> Path:
        return self.root / self.run_id

    def register_secrets(self, *values: str) -> None:
        """Register literal values that must never reach disk.

        Capture-time redaction (``handshake.policy.redaction``) handles what is
        read off a *screen*, and pattern matching catches recognisable shapes
        like SSNs and account numbers. Neither covers an arbitrary credential
        arriving through some other path - and two did: the natural-language
        goal a human typed to start discovery ("sign in with password
        demo1234"), and the model's own narration of what it was doing.

        So the recorder scrubs unconditionally as well. Defence in depth is
        warranted here specifically because the failure is silent and permanent:
        a credential written into committed evidence stays in the git history
        after it is deleted.
        """
        self._secrets.update(v for v in values if v and len(v) >= 4)

    def _clean(self, value: Any) -> Any:
        """Scrub a value of any shape on its way to disk."""
        if isinstance(value, str):
            out = value
            for secret in self._secrets:
                if secret in out:
                    out = out.replace(secret, REDACTED)
            return scrub(out)[0]
        if isinstance(value, dict):
            return {k: self._clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._clean(v) for v in value]
        return value

    # ----------------------------------------------------------------- write

    def event(self, name: str, **fields: Any) -> None:
        """Append one structured line. The 'why' lives in these fields - a log
        that only records what happened is not debuggable."""
        record = {"t": round(time.time(), 3), "event": name, **self._clean(fields)}
        assert self._log is not None
        self._log.write(json.dumps(record, default=str) + "\n")
        self._log.flush()

    def screenshot(self, data: bytes | None, label: str) -> str | None:
        if not data:
            return None
        name = f"{label}.png"
        (self.dir / name).write_bytes(data)
        return name

    def artifact_json(self, payload: dict[str, Any], name: str) -> Path:
        path = self.dir / name
        path.write_text(
            json.dumps(self._clean(payload), indent=2, default=str), encoding="utf-8"
        )
        return path

    def close(self, **summary: Any) -> None:
        self.event("run.finished", **summary)
        if self._log is not None:
            self._log.close()


def new_run_id(kind: str) -> str:
    return f"{kind}-{time.strftime('%Y%m%d-%H%M%S')}"
