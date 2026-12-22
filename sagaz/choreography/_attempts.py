"""Retries and timeouts of choreography handlers (#561, #1021).

A handler runs ``max_retries + 1`` times at most, each attempt under its timeout, with
exponential backoff between attempts (``retry_backoff_base * 2**n`` seconds), as an
orchestrated step does. A compensation's waits start from the engine's
``compensation_backoff_base`` (0.5 s unless set, #970). No wait exceeds the engine's
``retry_max_delay`` (30 s unless set). A handler that sets neither takes the engine's
defaults (``ChoreographyEngine(default_max_retries=3, default_timeout=60.0)``).

A handler's :class:`~sagaz.RetryPolicy` (``@on_event(retry=)``, #1021) works as a step's
(#973): a permanent error is not retried, an error's ``retry_after`` sets the next wait,
and the slow phase applies. A handler without one still honours permanent errors and
``retry_after``. Its retries count in ``sagaz_choreography_handler_retries_total``.
Cancellation is never retried.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import sagaz.core._backoff as _backoff
from sagaz.core.retry import RetryPolicy

if TYPE_CHECKING:
    import prometheus_client

logger = logging.getLogger("sagaz.choreography")

DEFAULT_MAX_RETRIES = 3
DEFAULT_TIMEOUT = 60.0
DEFAULT_RETRY_BACKOFF_BASE = 0.01

HANDLER_RETRIES: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    HANDLER_RETRIES = Counter(
        "sagaz_choreography_handler_retries_total",
        "Retries of choreography handlers: attempts after a first one that failed (#1021)",
        ["participant", "event_type"],
    )
except ImportError:  # pragma: no cover - prometheus-client is optional
    HANDLER_RETRIES = None


def count_retry(participant: str, event_type: str) -> None:
    """Count one retry of a handler in ``sagaz_choreography_handler_retries_total``."""
    if HANDLER_RETRIES is not None:
        HANDLER_RETRIES.labels(participant=participant, event_type=event_type).inc()


async def attempt(
    run: Callable[[], Awaitable[object]],
    *,
    max_retries: int,
    timeout_seconds: float | None,
    retry_backoff_base: float | None,
    what: str,
    max_delay: float | None = None,
    policy: RetryPolicy | None = None,
    counted: tuple[str, str] | None = None,
) -> None:
    """Run *run* until an attempt succeeds; re-raise the last attempt's error.

    The current tenant's ``max_retries`` and ``max_step_duration_seconds`` cap
    *max_retries* and *timeout_seconds* (#564), as for orchestrated steps. A
    *retry_backoff_base* of ``None`` is a compensation's default base (#970), and a
    *max_delay* of ``None`` the 30 s cap. *policy* is a handler's (#1021): its
    ``max_retries`` takes precedence, and its permanent errors are not retried.
    *counted* is the ``(participant, event type)`` whose retries are counted.
    """
    base, cap, max_retries = _settings(retry_backoff_base, max_delay, policy, max_retries)
    from sagaz.core.tenant import capped_retries, capped_timeout

    attempts = capped_retries(max_retries) + 1
    capped = capped_timeout(math.inf if timeout_seconds is None else timeout_seconds)
    timeout_seconds = None if capped == math.inf else capped
    for number in range(attempts):
        try:
            await asyncio.wait_for(run(), timeout=timeout_seconds)
            return
        except Exception as error:  # asyncio.CancelledError is not an Exception
            if number == attempts - 1 or (policy is not None and policy.is_permanent(error)):
                raise
            delay = _wait(policy, number, error, base, cap)
            if counted is not None:
                count_retry(*counted)
            logger.warning(
                "%s failed (attempt %d/%d): %s: %s; retrying in %gs",
                what,
                number + 1,
                attempts,
                type(error).__name__,
                error,
                delay,
            )
            await asyncio.sleep(delay)


def _settings(
    base: float | None, cap: float | None, policy: RetryPolicy | None, max_retries: int
) -> tuple[float, float, int]:
    """The base, the cap and the retries, the library's defaults where ``None``."""
    if policy is not None and policy.max_retries is not None:
        max_retries = policy.max_retries
    return (
        _backoff.COMPENSATION_BASE if base is None else base,
        _backoff.MAX_DELAY if cap is None else cap,
        max_retries,
    )


def _wait(
    policy: RetryPolicy | None, number: int, error: Exception, base: float, cap: float
) -> float:
    """The seconds before retry *number*: the policy's, else the capped backoff."""
    if policy is None:
        return _backoff.delay(base, number, cap)
    return policy.wait(number, error, base, cap)
