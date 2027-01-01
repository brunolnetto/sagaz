"""The exponential backoff between retries, as arithmetic (#970, ADR-046 #1116).

The defaults (``MAX_DELAY``, ``COMPENSATION_BASE``) stay in :mod:`sagaz.core._backoff`,
read at the time of the wait so a test can lower them; the cap here is always given.
"""

from __future__ import annotations


def delay(base: float, attempt: int, max_delay: float) -> float:
    """``base * 2**attempt`` seconds, never more than *max_delay*.

    The exponent stops at 64, so a large *attempt* cannot overflow.
    """
    return float(min(base * 2 ** min(attempt, 64), max_delay))
