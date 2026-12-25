"""A tracker that records what it observes, on a saga log of its own (#630).

As microservices, each participant keeps its saga log in its own database and the
tracker is a service of its own on the shared bus. Its saga log is then one that no
participant writes to: ``ChoreographyTracker(bus, saga_log=log, records_events=True)``
writes there every event it observes, so that the statuses survive a restart and any
process reads them (``status_from_log``, ``sagaz choreography status``).

What it writes, per observed event, in one write:

- the transaction row, the first time (insert if absent). ``flow`` is the type of the
  first event the tracker saw of it, ``initiator`` that event's source, and its
  ``context`` says ``{"recorded_by": "choreography_tracker"}``: the tracker records
  only the transactions whose row says so;
- the event, as a participant logs it (the same entry: ``to_log_event``), unless the
  log holds it already (a redelivery, or a second tracker);
- a status change to the status the row holds, at the version it was read at: the row's
  version is the lock between two trackers on one log. The one that loses gets
  ``ConcurrencyError``, nothing of its write is applied, and it reads the row again.

The status is then folded from the log and recorded as on a log the participants
write (``ChoreographyTracker._observe_log``). A transaction whose row the participants
wrote, or whose events they logged, is theirs: the tracker writes nothing of it, so a
tracker given ``records_events=True`` on a shared log never writes an event twice.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

from sagaz.choreography.events import Event
from sagaz.core.storage.saga_log._model import (
    ConcurrencyError,
    Coordination,
    LogWrite,
    StatusChange,
    Transaction,
)

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore

logger = logging.getLogger("sagaz.choreography")

#: The context key, and its value, of a transaction row the tracker wrote.
RECORDED_BY, TRACKER = "recorded_by", "choreography_tracker"
#: Writes tried per event: each lost one means another tracker recorded something.
ATTEMPTS = 20


class Status(Protocol):
    """What :func:`record` reads of a folded ``TransactionStatus``: its events."""

    events: list[dict[str, Any]]


#: The status folded so far of a transaction row, if it has entries.
Folded = Callable[[Transaction], Awaitable[Status | None]]


def recorded(row: Transaction) -> bool:
    """Whether the tracker wrote *row* (the participants did not)."""
    return bool(row.context.get(RECORDED_BY) == TRACKER)


def _new_row(event: Event) -> Transaction:
    return Transaction(
        event.saga_id or "",
        event.event_type,
        Coordination.CHOREOGRAPHED,
        initiator=event.source,
        started_at=event.created_at,
        context={RECORDED_BY: TRACKER},
    )


def _write(row: Transaction | None, event: Event) -> LogWrite:
    """The write that logs *event*, creating its row if *row* is ``None``."""
    from sagaz.choreography.state.saga_log import to_log_event

    created = _new_row(event) if row is None else None
    current = row or created
    assert current is not None
    keep = StatusChange(current.transaction_id, current.status, current.version)
    return LogWrite(transaction=created, status=keep, events=[to_log_event(event)])


async def _theirs_or_logged(
    log: SagaLogStore, row: Transaction | None, event: Event, folded: Folded
) -> bool:
    """Whether the tracker leaves *event* alone: the participants', or logged already."""
    if row is None:  # events without a row were logged by a participant
        return bool(await log.events(event.saga_id or ""))
    if not recorded(row):
        return True
    status = await folded(row)
    events = status.events if status is not None else []
    return any(seen.get("event_id") == event.event_id for seen in events)


async def record(log: SagaLogStore, event: Event, folded: Folded) -> None:
    """Write *event* on the tracker's own *log*, unless the log holds it or it is not
    the tracker's to record (see the module docstring). *folded* gives the status
    folded so far of a row."""
    for _ in range(ATTEMPTS):
        row = await log.get_transaction(event.saga_id or "")
        if await _theirs_or_logged(log, row, event, folded):
            return
        try:
            await log.write(_write(row, event))
        except ConcurrencyError:  # another tracker wrote first: read the row again
            continue
        return
    logger.warning(
        "Tracker could not record event %s of transaction %s: the row kept changing",
        event.event_id,
        event.saga_id,
    )
