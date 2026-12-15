"""A handler that completes after its participant compensated the transaction (#676).

When ``choreography.compensate`` arrives, a participant undoes the actions it recorded and
ends its part of the transaction. A handler still running then has recorded nothing:
its action is recorded when it emits its result, or returns. When it completes, its
transaction has ended, so its action is not recorded, and nothing would undo it.

So when a handler completes after its participant compensated its transaction, the
participant undoes the action at once: its compensation runs as in a compensation of
the transaction (its retries, its spans, the listeners' compensation hooks), and the
participant publishes a second ``choreography.compensated`` report, marked ``late``.

The participant state decides, in one atomic step with recording, whether an action
came too late (``ParticipantState.record_action`` returns True), and says so once per
action: never for an action the compensation already undid, nor twice when the handler
both emits and returns.

A pivot's action cannot be undone (#571): a pivot that completes after its participant
compensated is the documented race of pivots. It is logged, counted (``kept_late``) and
reported as kept.
"""

from __future__ import annotations

import logging
from typing import Protocol

import sagaz.choreography._stamp as _stamp
from sagaz.choreography._attempts import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_BASE,
    DEFAULT_TIMEOUT,
)
from sagaz.choreography._compensation import count, undo_action
from sagaz.choreography._identity import was_compensated
from sagaz.choreography._observe import with_trace_context
from sagaz.choreography._pivot import Participant, announce
from sagaz.choreography.events import COMPENSATED, Event

logger = logging.getLogger("sagaz.choreography")

#: ``outcome``s of ``sagaz_choreography_compensations_total`` for an action undone late.
UNDONE_LATE, FAILED_LATE, KEPT_LATE = "undone_late", "failed_late", "kept_late"
#: A participant's retry settings for a late undo until an engine gives it its own.
DEFAULT_UNDO: tuple[int, float | None, float] = (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    DEFAULT_RETRY_BACKOFF_BASE,
)


class Late(Participant, Protocol):
    """What a late undo reads of a ``ChoreographedSaga`` (no import: no cycle)."""

    #: The engine's ``(max_retries, timeout_seconds, retry_backoff_base)`` for compensations.
    _undo_defaults: tuple[int, float | None, float]


async def remember_or_undo(saga: Late, event: Event) -> None:
    """Record *event*'s action as completed, so it can be compensated later.

    Called when the handler emits its result (the local action is done) and when it
    returns; on an in-process bus the rest of the transaction runs inside ``emit``, so
    waiting for the return would be too late. An action whose transaction this
    participant already compensated is undone now (:func:`undo_late`).
    """
    if not event.saga_id or event.event_type not in saga._compensators:
        return
    if await saga._state.record_action(saga.name, event):
        await undo_late(saga, event)


async def announce_pivot(saga: Late, cause: Event | None) -> None:
    """Announce *saga*'s pivot on *cause* if it is one and is done now (#571).

    A pivot without a compensation records nothing: whether it completed after its
    participant compensated is told when it is announced, which is when it completed
    (its first emit, or its return). One with a compensation is told by its record.
    """
    if not await announce(saga, cause) or cause is None or not cause.saga_id:
        return
    if cause.event_type not in saga._compensators and await was_compensated(saga, cause.saga_id):
        await undo_late(saga, cause)


async def undo_late(saga: Late, event: Event) -> None:
    """Undo *saga*'s action on *event*, which completed after *saga* compensated, and report it.

    The state said so once for this action: this runs once.
    """
    kind = event.event_type
    report: dict[str, list[str]] = {"undone": [], "failed": [], "kept": []}
    if kind in saga._pivots:
        logger.error(
            "%s completed pivot %r of %s after compensating the transaction: a pivot "
            "cannot be undone, so its effect stays (#571)",
            saga.name,
            kind,
            event.saga_id,
        )
        count(saga.name, KEPT_LATE)
        report["kept"].append(kind)
    else:
        logger.warning(
            "%s completed %r of %s after compensating the transaction: undoing it now",
            saga.name,
            kind,
            event.saga_id,
        )
        max_retries, timeout_seconds, retry_backoff_base = saga._undo_defaults
        ok = await undo_action(
            saga,
            event,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            retry_backoff_base=retry_backoff_base,
        )
        count(saga.name, UNDONE_LATE if ok else FAILED_LATE)
        report["undone" if ok else "failed"].append(kind)
    if saga._publish is None:
        return
    data = {"participant": saga.name, **report, "late": True}
    notice = Event(COMPENSATED, data, source=saga.name).caused_by(event)
    notice = with_trace_context(_stamp.stamped(saga._stamp, notice))
    await saga._state.publish(saga.name, notice, saga._publish)
