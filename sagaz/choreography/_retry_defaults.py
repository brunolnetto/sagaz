"""The engine's retry settings for handlers that set none, and delivery leases (#561, #1021)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

import sagaz.core._backoff as _backoff
import sagaz.core._checks as _checks
from sagaz.choreography._attempts import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_BASE,
    DEFAULT_TIMEOUT,
)

#: Added to the time all attempts of a handler may take, for its delivery's lease.
LEASE_MARGIN = 60.0
#: The lease of a delivery whose handler has no timeout.
UNBOUNDED_LEASE = 3600.0


@dataclass(frozen=True)
class RetryDefaults:
    """The engine's retry settings for handlers that do not set their own (#561).

    *delivery_lease*, when set, is the reservation of every delivery (seconds);
    otherwise :meth:`lease` derives it from the handler's retries and timeout.
    """

    max_retries: int = DEFAULT_MAX_RETRIES
    timeout_seconds: float | None = DEFAULT_TIMEOUT
    retry_backoff_base: float = DEFAULT_RETRY_BACKOFF_BASE
    delivery_lease: float | None = None
    compensation_backoff_base: float | None = None
    """None: 0.5 s (#970)."""
    retry_max_delay: float | None = None
    """The longest wait of a handler or a compensation; None: 30 s (#1021)."""

    def __post_init__(self) -> None:
        _checks.number("default_max_retries", self.max_retries, inclusive=True, integer=True)
        _checks.number("default_timeout", self.timeout_seconds, optional=True)
        _checks.number("retry_backoff_base", self.retry_backoff_base, inclusive=True)
        _checks.number("delivery_lease", self.delivery_lease, optional=True)
        _checks.number(
            "compensation_backoff_base",
            self.compensation_backoff_base,
            inclusive=True,
            optional=True,
        )
        _checks.number("retry_max_delay", self.retry_max_delay, inclusive=True, optional=True)

    @property
    def undo(self) -> tuple[int, float | None, float | None]:
        """``(max_retries, timeout_seconds, backoff base)`` of a compensation (#970)."""
        return self.max_retries, self.timeout_seconds, self.compensation_backoff_base

    def lease(
        self, max_retries: int, timeout_seconds: float | None, longest: float | None = None
    ) -> timedelta:
        """How long a delivery stays reserved: long enough for all its attempts.

        *longest* bounds each wait of a handler with a ``RetryPolicy``, whose slow phase
        and ``retry_after`` may wait that long (#1021).
        """
        if self.delivery_lease is not None:
            return timedelta(seconds=self.delivery_lease)
        if timeout_seconds is None:
            return timedelta(seconds=UNBOUNDED_LEASE)
        cap = self.retry_max_delay
        backoffs = (
            max_retries * longest
            if longest is not None
            else sum(_backoff.delay(self.retry_backoff_base, n, cap) for n in range(max_retries))
        )
        return timedelta(seconds=(max_retries + 1) * timeout_seconds + backoffs + LEASE_MARGIN)
