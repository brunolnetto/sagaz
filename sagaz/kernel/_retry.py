"""Retry classification and the wait before a retry, as data (#973, ADR-046 #1116).

The shell looks at the live error once: :func:`is_permanent` says whether it may be
retried and :func:`retry_after` reads the delay it asks for. The wait itself is
arithmetic on numbers (:func:`wait`), which a kernel can compute from a ``StepFailed``.
"""

from __future__ import annotations

from sagaz.kernel._backoff import delay


def is_permanent(error: BaseException, permanent: tuple[type[BaseException], ...]) -> bool:
    """Whether *error* must not be retried.

    It is an instance of one of the *permanent* types, or it has ``retryable = False``.
    """
    return isinstance(error, permanent) or getattr(error, "retryable", True) is False


def retry_after(error: BaseException) -> float | None:
    """The seconds *error* asks to wait (its numeric, non-negative ``retry_after``), or None."""
    after = getattr(error, "retry_after", None)
    if isinstance(after, int | float) and not isinstance(after, bool) and after >= 0:
        return float(after)
    return None


def wait(
    retry: int,
    base: float,
    max_delay: float,
    *,
    after: float | None = None,
    fast_retries: int | None = None,
    slow_interval: float | None = None,
) -> float:
    """The seconds before retry number *retry* (0 for the first), never above *max_delay*.

    In order: the error's own delay *after*; after *fast_retries* retries, the slow
    phase's *slow_interval*; otherwise ``base * 2**retry``.
    """
    if after is not None:
        return min(after, max_delay)
    if fast_retries is not None and slow_interval is not None and retry >= fast_retries:
        return min(slow_interval, max_delay)
    return delay(base, retry, max_delay)
