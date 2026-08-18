"""Redaction - applied at capture, never as a later clean-up pass.

Brief section 3.2 says record the run; section 3.4 says never persist raw regulated data. Those
requirements point in opposite directions, and the naive recorder - screenshot
and DOM straight to disk - resolves them the wrong way. Every screen this system
observes is a bank back-office screen containing member names, SSNs, account
numbers and balances.

The resolution has three parts, and only the first one lives here:

1. **Redact in the pipeline.** An observation is scrubbed *before* it reaches the
   model's context, a log line, or the disk. There is no window in which a raw
   value has been stored and is waiting to be cleaned up, because "store then
   scrub" fails the moment a process dies between the two steps.

2. **Artifacts store how to obtain a value, never the value** - enforced by the
   schema in ``handshake.artifact``, not by this module.

3. **Parameterisation is a privacy mechanism.** The member id observed during
   discovery becomes an input parameter, so the specific member the recording
   happened to use does not survive into the artifact.

Classification is label-driven first and pattern-driven second. Patterns alone
would be guesswork; labels alone would miss anything the app renders without
one. Both are needed, and both are deliberately conservative - over-redacting a
balance costs a reviewer a second glance, under-redacting one is a breach.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: Written into artifacts and evidence, so plain ASCII: a marker that renders
#: as escape sequences in a document meant for human review defeats the point.
REDACTED = "[redacted]"

# Field labels that mark the *adjacent* value as regulated. Matched
# case-insensitively against a node's accessible name or its nearest label.
SENSITIVE_LABELS: frozenset[str] = frozenset(
    {
        "ssn",
        "social security",
        "tax id",
        "tin",
        "ein",
        "date of birth",
        "dob",
        "password",
        "pin",
        "security code",
        "cvv",
        "mother's maiden name",
        "account number",
        "routing number",
        "card number",
    }
)

# Defence in depth for values the app renders with no useful label at all.
PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    ("ssn_masked", re.compile(r"\*{3}-\*{2}-\d{4}")),
    # Card numbers: 13-19 contiguous digits, or the conventional 4-4-4-4
    # grouping. Deliberately NOT `(?:\d[ -]?){13,19}` - that also matches a
    # timestamp like "20260814-152857", and over-redaction has its own cost:
    # it silently destroyed an artifact's provenance link back to its evidence
    # run. A redactor that eats identifiers is not "safe", it is lossy.
    ("pan", re.compile(r"\b\d{13,19}\b|\b(?:\d{4}[ -]){3}\d{1,7}\b")),
    ("routing", re.compile(r"\b\d{9}\b")),
    ("account", re.compile(r"\b\d{4}-\d{5}-[A-Z]\d{2}\b")),
)


@dataclass(frozen=True, slots=True)
class Redaction:
    kind: str
    original_len: int


def looks_sensitive(label: str) -> bool:
    low = label.strip().lower().rstrip(":")
    return any(marker in low for marker in SENSITIVE_LABELS)


def scrub(text: str) -> tuple[str, list[Redaction]]:
    """Replace regulated values in ``text``.

    Returns the scrubbed text plus a record of what was removed, so evidence can
    show *that* a redaction happened without showing what was redacted.
    """
    if not text:
        return text, []

    found: list[Redaction] = []
    out = text
    for kind, pattern in PATTERNS:
        def _sub(match: re.Match[str]) -> str:
            found.append(Redaction(kind=kind, original_len=len(match.group(0))))
            return REDACTED

        out = pattern.sub(_sub, out)
    return out, found


def scrub_value(label: str, value: str) -> tuple[str, list[Redaction]]:
    """Scrub a labelled field.

    A sensitive *label* redacts the whole value regardless of its shape - that is
    the label-driven path, and it is the primary one. Pattern matching then runs
    over everything else.
    """
    if value and looks_sensitive(label):
        return REDACTED, [Redaction(kind=f"label:{label.strip().lower()}", original_len=len(value))]
    return scrub(value)
