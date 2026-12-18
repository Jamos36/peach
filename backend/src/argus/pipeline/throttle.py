"""Per-source throttle (04B): a minimum interval between source calls plus exponential backoff on the source's
own backoff signals. Sources run one at a time, so concurrency per source is 1.

Policy values are site configuration (P-007): there are no defaults. Without a policy calls are not spaced and
a backoff signal only fails the call (the window becomes a gap that a resume retries).
"""

import time
from collections.abc import Callable
from dataclasses import dataclass

# Source statuses and adapter codes that mean "slow down" (HTTP 429/503 and REST's capped Retry-After).
BACKOFF_STATUSES = frozenset({429, 503})
BACKOFF_CODES = frozenset({"http_429", "http_503", "retry_after_exceeds_cap", "rate_limited"})


@dataclass(frozen=True)
class ThrottlePolicy:
    min_interval_seconds: float  # between the start of two calls to the source
    backoff_initial_seconds: float  # extra wait after the first backoff signal, doubled per further signal
    backoff_max_seconds: float
    max_retries: int  # retries of one aggregate or snapshot call after a backoff signal

    def __post_init__(self) -> None:
        if min(self.min_interval_seconds, self.backoff_initial_seconds, self.backoff_max_seconds,
               self.max_retries) < 0:
            raise ValueError("throttle values must be non-negative")


def is_backoff(error: BaseException) -> bool:
    """True when an adapter error is the source asking to slow down."""
    return getattr(error, "status", None) in BACKOFF_STATUSES or getattr(error, "code", None) in BACKOFF_CODES


class Throttle:
    """Spaces calls to one source. `clock` is monotonic seconds; `sleep` may raise to abort (cancellation)."""

    def __init__(self, policy: ThrottlePolicy | None, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.policy, self.clock, self.sleep = policy, clock, sleep
        self._next = float("-inf")
        self._backoff = 0.0
        self.waited = 0.0  # total seconds slept (measured by the clock)

    def wait(self) -> None:
        """Block until the next call is allowed, then reserve the following slot."""
        if self.policy is None:
            return
        now = self.clock()
        if now < self._next:
            self.sleep(self._next - now)
            self.waited += self._next - now
            now = max(self.clock(), self._next)
        self._next = now + self.policy.min_interval_seconds

    def succeeded(self) -> None:
        self._backoff = 0.0

    def signal(self) -> bool:
        """Record a backoff signal: the next call waits an extra, doubling delay. False without a policy."""
        if self.policy is None:
            return False
        p = self.policy
        self._backoff = min(p.backoff_max_seconds, max(p.backoff_initial_seconds, self._backoff * 2))
        self._next = max(self._next, self.clock() + self._backoff)
        return True
