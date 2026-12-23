"""Carrying out a forward recovery handler's answer in the delivery (#665, ADR-045 §2).

When a handler with a recovery handler fails (its own retries ran out), and the failed
event descends from a completed pivot, its participant asks the recovery handler and
carries out the answer itself, in the same delivery, under its lease:

- ``RETRY``: runs the handler again on the same event, with a full retry budget, at most
  the recovery handler's ``max_retries`` times. A run that then succeeds is ``recovered``.
- ``(RETRY_WITH_ALTERNATE, data)``: the same, on a copy of the event whose ``data`` is
  the last run's with *data* merged over it. Same ``event_id``, lineage, deadline and
  trace; nothing is republished. The action recorded is the copy's, so its compensation
  undoes what was done.
- ``SKIP``: the delivery is done (``skipped``): no action is recorded, no pivot
  announced, and only what the recovery handler emitted follows.
- ``MANUAL_INTERVENTION``, and every unusable answer (the recovery handler raises or
  times out, answers something else, a bare ``RETRY_WITH_ALTERNATE`` or a malformed
  tuple, ``COMPENSATE_PIVOT``, or ``RETRY`` past ``max_retries``): the participant
  records a :class:`~sagaz.choreography.state.Stop`, publishes the stop notice
  (``choreography.stopped``, #906) and stops (``stopped``). Nothing is compensated.

Before a pivot, the failure is raised: it compensates, as it always did.

Recovery retries are not persisted: a crash during them leaves the delivery's reservation
to expire, and the redelivery starts again with a full budget. A redelivery of an event
whose stop is recorded and still open does not run the handler again: it stops again,
under the same ``stop_id``.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import uuid4

import sagaz.choreography._recovery as _recovery
import sagaz.choreography._stopping as _stopping
from sagaz.choreography.events import Event
from sagaz.choreography.saga import current_cause
from sagaz.choreography.state._stop import Stop
from sagaz.core.execution._pivot_types import RecoveryAction
from sagaz.core.nesting import NodeStoppedError

if TYPE_CHECKING:
    from sagaz.choreography.saga import ChoreographedSaga

logger = logging.getLogger("sagaz.choreography")

#: ``outcome``s of ``sagaz_choreography_events_total`` (#665).
HANDLED, RECOVERED, SKIPPED, STOPPED = "handled", "recovered", "skipped", "stopped"
#: ``reason``s of a stop (the stop notice's, ADR-045 §3).
MANUAL, EXHAUSTED = "manual_intervention", "retries_exhausted"
HANDLER_ERROR, INVALID, UNSUPPORTED = "handler_error", "invalid_answer", "unsupported_answer"

_AGAIN = "again"  # run the handler again
_RETRY = (RecoveryAction.RETRY, RecoveryAction.RETRY_WITH_ALTERNATE)
_REASONS = {
    RecoveryAction.MANUAL_INTERVENTION: MANUAL,
    RecoveryAction.COMPENSATE_PIVOT: UNSUPPORTED,
}

#: What a delivery ended in: its outcome, and the error recovered from (None if none).
Delivered = tuple[str, Exception | None]
#: An answer as carried out: an action and its alternate data, or a stop's reason.
Answer = tuple[RecoveryAction, Mapping[str, object] | None] | str


async def stopped(saga: ChoreographedSaga, stop: Stop) -> None:
    """*saga* stops on *stop*'s event: the stop is recorded and its notice published (#906).

    Called again, with the stop kept, when a redelivery of the event finds it open: the
    notice is published again under the same ``stop_id``, its ``event_id``.
    """
    pivots = await _stopping.pivots(saga, stop.event)
    if saga._publish is None:  # not registered with an engine: nobody to tell
        stop = await saga._state.record_stop(stop)
    else:
        notice = functools.partial(_stopping.notice, saga, pivots=pivots)
        stop = await saga._state.publish_stop(stop, notice, saga._publish)
    logger.error(
        "%s stopped on %r of %s for forward recovery (%s, stop %s): waiting for a person",
        saga.name,
        stop.event.event_type,
        stop.correlation_id,
        stop.reason,
        stop.stop_id,
    )


def lease(saga: ChoreographedSaga, event: Event, base: timedelta) -> timedelta:
    """The reservation of *event*'s delivery, covering the recovery handler's retries.

    *base* covers one run of the handler with its retries; a recovery handler adds a run
    per ``RETRY`` and its own timeout per answer.
    """
    recovery = _recovery.of(saga, event.event_type)
    if recovery is None:
        return base
    runs = recovery.max_retries + 1
    return base * runs + timedelta(seconds=recovery.timeout_seconds * runs)


def resume_lease(saga: ChoreographedSaga, base: Callable[[str], timedelta]) -> timedelta:
    """The reservation of a resume, which may run any of *saga*'s recoverable handlers.

    *base* gives the lease of one run of an event type's handler. The request does not say
    which one it runs again, so this is the longest.
    """
    leases = [lease(saga, Event(kind, {}), base(kind)) for kind in saga._recovers]
    return max(leases, default=base("*"))


async def after_pivot(saga: ChoreographedSaga, event: Event) -> bool:
    """True if *event* descends from a pivot whose notice *saga* recorded (ADR-045 §1).

    The notice's last lineage hop, ``(pivot_event_id, pivot participant)``, is in the
    lineage of every event that followed the pivot's handling.
    """
    return bool(await _stopping.pivots(saga, event))


async def deliver(
    saga: ChoreographedSaga,
    event: Event,
    run: Callable[[Event], Awaitable[None]],
    attempts: int,
    *,
    resumed: bool = False,
) -> Delivered:
    """Run *event*'s handler (*run*, *attempts* tries a run) and carry out its recovery.

    Raises the handler's error when there is no recovery handler, or before a pivot. A
    *resumed* event stopped before, so it is after one, even if a completion made the
    participant forget its notice (#907).
    """
    recovery = _recovery.of(saga, event.event_type)
    if recovery is None:
        try:
            await run(event)
        except NodeStoppedError as error:  # its saga waits for a person: so does it (#711)
            await _stop(saga, event, MANUAL, attempts, error)
            return STOPPED, error
        return HANDLED, None
    if (open_stop := await _open_stop(saga, event)) is not None:
        await stopped(saga, open_stop)  # a redelivery of a stopped event (ADR-045 §3)
        return STOPPED, None
    return await _recover(saga, event, run, attempts, recovery, resumed=resumed)


async def _recover(
    saga: ChoreographedSaga,
    event: Event,
    run: Callable[[Event], Awaitable[None]],
    attempts: int,
    recovery: _recovery.Recovery,
    *,
    resumed: bool,
) -> Delivered:
    """Run the handler; after a pivot, carry out the recovery handler's answers."""
    current, retries, runs = event, 0, 0
    while True:
        try:
            await _run(run, current)
        except Exception as error:
            runs += 1
            if runs == 1 and not resumed and not await after_pivot(saga, event):
                raise
            answer = await _answer(saga, recovery, current, error)
            verdict = _verdict(answer, may_retry=retries < recovery.max_retries)
            if verdict != _AGAIN:
                return await _end(saga, event, verdict, runs * attempts, error)
            retries += 1
            current = _alternate(current, None if isinstance(answer, str) else answer[1])
        else:
            return (RECOVERED if runs else HANDLED), None


async def _end(
    saga: ChoreographedSaga, event: Event, verdict: str, attempts: int, error: Exception
) -> Delivered:
    """Skip *event*, or stop on it for the reason *verdict*."""
    if verdict == SKIPPED:
        logger.warning("%s skipped %r of %s", saga.name, event.event_type, event.saga_id)
        return SKIPPED, error
    await _stop(saga, event, verdict, attempts, error)
    return STOPPED, error


def _verdict(answer: Answer, *, may_retry: bool) -> str:
    """What to do with *answer*: run again (:data:`_AGAIN`), skip, or a stop's reason."""
    if isinstance(answer, str):
        return answer
    action = answer[0]
    if action in _RETRY:
        return _AGAIN if may_retry else EXHAUSTED
    if action is RecoveryAction.SKIP:
        return SKIPPED
    return _REASONS[action]


async def _run(run: Callable[[Event], Awaitable[None]], event: Event) -> None:
    """Run the handler on *event*: an alternate copy is the cause of what it emits."""
    token = current_cause.set(event)
    try:
        await run(event)
    finally:
        current_cause.reset(token)


def _alternate(event: Event, data: Mapping[str, object] | None) -> Event:
    return event if data is None else replace(event, data={**event.data, **data})


async def _answer(
    saga: ChoreographedSaga, recovery: _recovery.Recovery, event: Event, error: Exception
) -> Answer:
    """The recovery handler's answer, checked, or why it is unusable."""
    try:
        answer = await _recovery.ask(recovery, event, error)
    except Exception:  # it raised, or timed out
        logger.exception("%s's recovery handler of %r failed", saga.name, event.event_type)
        return HANDLER_ERROR
    parsed = _parse(answer)
    if parsed is None:
        logger.error(
            "%s's recovery handler of %r answered %r: not a RecoveryAction, nor "
            "(RecoveryAction.RETRY_WITH_ALTERNATE, {...})",
            saga.name,
            event.event_type,
            answer,
        )
        return INVALID
    return parsed


def _parse(answer: object) -> tuple[RecoveryAction, Mapping[str, object] | None] | None:
    alternate = RecoveryAction.RETRY_WITH_ALTERNATE
    if isinstance(answer, RecoveryAction):
        return None if answer is alternate else (answer, None)
    if isinstance(answer, tuple) and len(answer) == 2:
        action, data = answer
        if action is alternate and isinstance(data, Mapping):
            return action, data
    return None


async def _open_stop(saga: ChoreographedSaga, event: Event) -> Stop | None:
    if not event.saga_id:
        return None
    for kept in await saga._state.stops(saga.name, event.saga_id):
        if kept.open and kept.failed_event_id == event.event_id:
            return kept
    return None


async def _stop(
    saga: ChoreographedSaga, event: Event, reason: str, attempts: int, error: Exception
) -> None:
    """Stop *saga* on *event*: record the stop and publish its notice."""
    stop = Stop(
        saga.name,
        str(uuid4()),
        event,
        reason,
        attempts,
        type(error).__name__,
        str(error),
    )
    await stopped(saga, stop)
