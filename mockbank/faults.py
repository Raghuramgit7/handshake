"""Fault injection.

Brief section 1 names the hard problem: *"a replay must accommodate the errors and
exceptional states that legitimately occur at runtime"*. That claim is only
testable if those states can be produced on demand - otherwise "handles session
expiry" is a sentence in a README rather than a property of the system.

So the mock app can be told to fail. Each fault fires **once** by default and
then clears itself, which matters: a fault that persists cannot distinguish
"replay recovered" from "replay retried until the fault happened to stop".

Controlled over an admin endpoint rather than configuration, so a test can arm a
fault between two steps of a running flow - which is exactly when a real session
expires.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class Faults:
    #: Invalidate the session on the next request, so the app bounces to a
    #: sign-on page carrying the expiry banner. The single most common real
    #: interruption in back-office automation.
    expire_session: bool = False
    #: Show a confirmation interstitial before the next screen.
    interstitial: bool = False
    #: Return HTTP 500 with an application error page.
    app_error: bool = False
    #: Return a "temporarily unavailable" page - recoverable, unlike app_error.
    transient: bool = False
    #: Delay the next response, to exercise waiting rather than sleeping.
    slow_ms: int = 0
    #: When False a fault persists until cleared. Default True: see module docs.
    once: bool = True

    fired: list[str] = field(default_factory=list)

    def take(self, name: str) -> bool:
        """Consume a fault if armed."""
        if not getattr(self, name, False):
            return False
        self.fired.append(name)
        if self.once:
            setattr(self, name, False)
        return True

    def take_slow(self) -> int:
        if self.slow_ms <= 0:
            return 0
        delay = self.slow_ms
        self.fired.append(f"slow_ms={delay}")
        if self.once:
            self.slow_ms = 0
        return delay

    def clear(self) -> None:
        self.expire_session = False
        self.interstitial = False
        self.app_error = False
        self.transient = False
        self.slow_ms = 0
        self.fired.clear()


FAULTS = Faults()
