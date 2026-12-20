"""The stop notice, and the deadline it suspends (#906, ADR-045 sections 3 and 5).

A participant that stops for forward recovery publishes ``choreography.stopped``, caused by
the event it failed on, with the stop's id as its ``event_id``. Every participant of the
transaction receives it. The one that owns the transaction's deadline suspends it, so that
the deadline does not compensate around the person who was asked to decide, and remembers
the notice, since it stays suspended while any stop of the transaction is open.
"""

from __future__ import annotations

import logging
from typing import Any

import sagaz.choreography._lateness as _lateness
import sagaz.choreography._stamp as _stamp
from sagaz.choreography._identity import names
from sagaz.choreography._observe import with_trace_context
from sagaz.choreography._pivot import Participant
from sagaz.choreography.events import PIVOTED, STOPPED, Event
from sagaz.choreography.state._stop import Stop

logger = logging.getLogger("sagaz.choreography")


async def pivots(saga: Participant, event: Event) -> list[Event]:
    """The pivot notices *saga* recorded that *event* descends from (ADR-045 section 1).

    A notice's last lineage hop, ``(pivot_event_id, pivot participant)``, is in the lineage
    of every event that followed the pivot's handling.
    """
    if not event.saga_id or not event.lineage:
        return []
    hops = set(event.lineage)
    return [
        notice
        for notice in await saga._state.actions(saga.name, event.saga_id)
        if notice.event_type == PIVOTED and notice.lineage and notice.lineage[-1] in hops
    ]


def notice(saga: Participant, stop: Stop, *, pivots: list[Event]) -> Event:
    """The ``choreography.stopped`` of *stop*, after the recorded *pivots*."""
    data: dict[str, Any] = {
        "participant": stop.participant,
        "stop_id": stop.stop_id,
        "failed_event_type": stop.event.event_type,
        "failed_event_id": stop.failed_event_id,
        "error_type": stop.error_type,
        "error_message": stop.error_message,
        "reason": stop.reason,
        "attempts": stop.attempts,
        "pivots": [dict(pivot.data) for pivot in pivots],
    }
    if stop.nested_saga_id is not None:  # a participant whose handler runs a saga (#677)
        data["nested_saga_id"] = stop.nested_saga_id
    event = Event(STOPPED, data, event_id=stop.stop_id, source=saga.name).caused_by(stop.event)
    return with_trace_context(_stamp.stamped(saga._stamp, event))


async def suspend(saga: Participant, event: Event) -> None:
    """*saga* learned of the stop *event*: suspend the transaction's deadline if it owns it."""
    if not event.saga_id:
        return
    for name in names(saga):
        if await saga._state.deadline(name, event.saga_id) is None:
            continue
        await saga._state.record_action(name, event)  # open until its answer arrives
        if await saga._state.suspend_deadline(name, event.saga_id, _lateness.utcnow()):
            logger.warning(
                "%s suspended the deadline of %s: %s stopped for forward recovery (stop %s)",
                name,
                event.saga_id,
                event.data.get("participant"),
                event.event_id,
            )
