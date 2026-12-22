"""Running one compensation of a choreography participant (#561, #563)."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sagaz.choreography._attempts import attempt
from sagaz.choreography._identity import finish
from sagaz.choreography._observe import Listeners, listener_context, notify, span
from sagaz.choreography._pivot import Participant, split
from sagaz.choreography.decorators import call_maybe_async
from sagaz.choreography.events import Event

if TYPE_CHECKING:
    import prometheus_client

logger = logging.getLogger("sagaz.choreography")

CHOREOGRAPHY_COMPENSATIONS: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    CHOREOGRAPHY_COMPENSATIONS = Counter(
        "sagaz_choreography_compensations_total",
        "Compensations run by choreography participants, by outcome",
        ["participant", "outcome"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    CHOREOGRAPHY_COMPENSATIONS = None


def count(participant: str, outcome: str, actions: int = 1) -> None:
    """Count *actions* compensations of *participant* with *outcome* (none if 0)."""
    if actions and CHOREOGRAPHY_COMPENSATIONS is not None:
        CHOREOGRAPHY_COMPENSATIONS.labels(participant, outcome).inc(actions)


async def compensate_all(
    saga: Participant,
    correlation_id: str,
    *,
    max_retries: int,
    timeout_seconds: float | None,
    retry_backoff_base: float | None,
) -> tuple[list[str], list[str], list[str]]:
    """Undo, newest first, what *saga* did in *correlation_id*.

    Returns the event types whose actions were undone, those whose compensation still
    raised, and those kept because a pivot committed them (#571).
    """
    undone: list[str] = []
    failed: list[str] = []
    done = await finish(saga, correlation_id, compensated=True)
    undo, kept = split(saga, done)
    for original in reversed(undo):
        ok = await undo_action(
            saga,
            original,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            retry_backoff_base=retry_backoff_base,
        )
        (undone if ok else failed).append(original.event_type)
    return undone, failed, kept


async def undo_action(
    saga: Participant,
    original: Event,
    *,
    max_retries: int,
    timeout_seconds: float | None,
    retry_backoff_base: float | None,
) -> bool:
    """Run *saga*'s compensation of *original*, with its own retry policy where it set one.

    Its waits start from its own ``retry_backoff_base`` and stop at its own
    ``retry_max_delay``, else the engine's (#1021).
    """
    own_retries, own_timeout = saga._undo_policies.get(original.event_type, (None, None))
    base, cap = saga._waits.compensation(original.event_type, retry_backoff_base)
    return await run_compensation(
        saga.name,
        saga._compensators[original.event_type],
        original,
        saga._listeners,
        max_retries=max_retries if own_retries is None else own_retries,
        timeout_seconds=timeout_seconds if own_timeout is None else own_timeout,
        retry_backoff_base=base,
        max_delay=cap,
    )


async def run_compensation(
    participant: str,
    compensation: Callable[..., Any],
    original: Event,
    listeners: Listeners,
    *,
    max_retries: int,
    timeout_seconds: float | None,
    retry_backoff_base: float | None,
    max_delay: float | None = None,
) -> bool:
    """Undo what *participant* did on *original*: True if the compensation ran.

    It is retried like a handler, runs in a span, and the listeners see it start and
    complete or fail. A compensation that still raises is logged, not propagated.
    """
    ctx = listener_context(original)
    step = original.event_type
    await notify(listeners, "on_compensation_start", participant, step, ctx)
    # A child of the current span (the transaction's compensation), not of *original*'s.
    with span(participant, replace(original, trace_context={}), "compensate") as outcome:
        try:
            await attempt(
                functools.partial(call_maybe_async, compensation, original),
                max_retries=max_retries,
                timeout_seconds=timeout_seconds,
                retry_backoff_base=retry_backoff_base,
                what=f"{participant} compensating {step!r}",
                max_delay=max_delay,
            )
        except Exception as error:
            logger.exception("%s failed to compensate %r", participant, step)
            outcome.failed(error)
            await notify(listeners, "on_compensation_failed", participant, step, ctx, error)
            return False
    await notify(listeners, "on_compensation_complete", participant, step, ctx)
    return True


class _TransactionEndMixin:
    """How a participant undoes or forgets its part of a transaction, by hand."""

    async def compensate_transaction(
        self: Participant,
        correlation_id: str,
        *,
        max_retries: int = 0,
        timeout_seconds: float | None = None,
        retry_backoff_base: float | None = None,
    ) -> tuple[list[str], list[str]]:
        """Undo, newest first, what this participant did in *correlation_id*.

        Each compensation runs ``max_retries + 1`` times at most (its own
        ``@compensate`` values take precedence, #561; a ``None`` base is 0.5 s, #970).
        Returns the event types undone and those whose compensation still raised
        (logged; the others still run). Actions a pivot committed are left done (#571).
        """
        undone, failed, _kept = await compensate_all(
            self,
            correlation_id,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            retry_backoff_base=retry_backoff_base,
        )
        return undone, failed

    async def forget(self: Participant, correlation_id: str) -> None:
        """Drop what is remembered for a transaction that completed."""
        await finish(self, correlation_id, compensated=False)
