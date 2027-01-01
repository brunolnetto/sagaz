"""The waits between retries, in both engines (#970).

A wait doubles from a base after each failed attempt and never exceeds a maximum.
Compensations start from a longer base than steps and handlers, so that their retries
outlast a short outage. Read these through the module (``_backoff.COMPENSATION_BASE``)
at the time of the wait, so a test can lower them. The arithmetic is the kernel's
(:func:`sagaz.kernel.delay`, ADR-046).
"""

from __future__ import annotations

from sagaz.kernel import _backoff as _kernel

#: The longest wait between two attempts, unless configured (seconds).
MAX_DELAY = 30.0
#: The first wait between a compensation's attempts, unless configured (seconds).
COMPENSATION_BASE = 0.5


def delay(base: float, attempt: int, max_delay: float | None = None) -> float:
    """``base * 2**attempt`` seconds, never more than *max_delay* (default ``MAX_DELAY``)."""
    return _kernel.delay(base, attempt, MAX_DELAY if max_delay is None else max_delay)
