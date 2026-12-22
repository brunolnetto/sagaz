"""How a step is retried (#973): which errors, how long to wait, and a count of retries.

A step runs ``max_retries + 1`` times at most. Between attempts it waits, in this order:

1. **The error's own delay.** An error with a numeric ``retry_after`` attribute (seconds),
   as a client sets from a 429's ``Retry-After`` header, sets the next wait. It applies
   to that wait only, never above ``max_delay``, and the attempt limit still holds.
2. **The slow phase.** After ``fast_retries`` retries, each further wait is
   ``slow_interval`` seconds.
3. **Exponential backoff.** ``base * 2**n`` seconds, never above ``max_delay`` (#970).

A **permanent error** is not retried: the step fails at once, and the saga compensates,
or asks the step's forward recovery handler. An error is permanent when it is a
:class:`PermanentError` (raise one, or derive your error from it), when its class is in
the policy's ``permanent`` types, or when it has ``retryable = False``.

Each retry counts in ``sagaz_step_retries_total{saga_name, step_name}``, so a step that
succeeds only on its last attempts is visible before it starts to fail.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import sagaz.core._backoff as _backoff
import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError

if TYPE_CHECKING:
    import prometheus_client

STEP_RETRIES: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    STEP_RETRIES = Counter(
        "sagaz_step_retries_total",
        "Retries of saga steps: attempts after a first one that failed (#973)",
        ["saga_name", "step_name"],
    )
except ImportError:  # pragma: no cover - prometheus-client is optional
    STEP_RETRIES = None


class PermanentError(Exception):
    """An error that retrying cannot fix, such as a declined card (#973).

    Raise it, or derive your own error from it: the step that raised it is not retried.
    """


@dataclass(frozen=True)
class RetryPolicy:
    """How a step is retried: ``@action(..., retry=RetryPolicy(...))`` (#973).

    Every field is optional; one left ``None`` takes the step's or the saga's setting:
    ``max_retries`` the step's, else ``SagaConfig.default_max_retries``; ``base``
    ``Saga.retry_backoff_base``; ``max_delay`` ``SagaConfig.retry_max_delay``.

    Attributes:
        max_retries: Retries after the first attempt fails.
        base: The first wait (seconds), doubled after each retry.
        max_delay: The longest wait (seconds), whatever asks for it.
        permanent: Error types that are not retried.
        fast_retries: Retries at the backoff's pace, before the slow phase.
        slow_interval: The wait between the slow phase's retries (seconds); needs
            ``fast_retries``.
    """

    max_retries: int | None = None
    base: float | None = None
    max_delay: float | None = None
    permanent: tuple[type[BaseException], ...] = ()
    fast_retries: int | None = None
    slow_interval: float | None = None

    def __post_init__(self) -> None:
        error = SagaDefinitionError
        for name in ("max_retries", "fast_retries"):
            value = getattr(self, name)
            _checks.number(
                f"RetryPolicy.{name}",
                value,
                inclusive=True,
                integer=True,
                optional=True,
                error=error,
            )
        for name in ("base", "max_delay", "slow_interval"):
            _checks.number(
                f"RetryPolicy.{name}",
                getattr(self, name),
                inclusive=True,
                optional=True,
                error=error,
            )
        permanent = tuple(self.permanent)
        if not all(isinstance(t, type) and issubclass(t, BaseException) for t in permanent):
            msg = f"RetryPolicy.permanent must be exception types, not {self.permanent!r}"
            raise error(msg)
        object.__setattr__(self, "permanent", permanent)
        if (self.fast_retries is None) != (self.slow_interval is None):
            msg = "RetryPolicy: fast_retries and slow_interval go together, or neither"
            raise error(msg)

    def is_permanent(self, error: BaseException) -> bool:
        """Whether *error* must not be retried."""
        permanent: tuple[type[BaseException], ...] = (PermanentError, *self.permanent)
        return isinstance(error, permanent) or getattr(error, "retryable", True) is False

    def wait(self, retry: int, error: BaseException, base: float, max_delay: float) -> float:
        """The seconds before retry number *retry* (0 for the first), after *error*.

        *base* and *max_delay* are the saga's; this policy's own take precedence.
        """
        base = base if self.base is None else self.base
        cap = max_delay if self.max_delay is None else self.max_delay
        after = getattr(error, "retry_after", None)
        if isinstance(after, int | float) and not isinstance(after, bool) and after >= 0:
            return min(float(after), cap)
        if self.fast_retries is not None and retry >= self.fast_retries:
            assert self.slow_interval is not None  # checked in __post_init__
            return min(self.slow_interval, cap)
        return _backoff.delay(base, retry, cap)


#: A step without a policy: permanent errors and ``retry_after`` still count.
DEFAULT_POLICY = RetryPolicy()


def count_retry(saga_name: str, step: str) -> None:
    """Count one retry of *step* in ``sagaz_step_retries_total``."""
    if STEP_RETRIES is not None:
        STEP_RETRIES.labels(saga_name=saga_name, step_name=step).inc()
