"""Events that arrive after a participant's part of a transaction ended (#446, #816).

A participant remembers how each transaction it took part in ended: compensated or
completed (a tombstone, bounded by ``max_tracked_transactions`` in memory, kept by the
durable states). A business event of an ended transaction is not acted on: its handler
does not run, since nothing would undo what it does. It is counted, logged with its two
times (time-axes.md), and its delivery is recorded, so a redelivery is a duplicate.

- After a compensation, every business event is refused (``after_compensation``).
- After a completion, every business event but the completion events themselves is
  refused (``after_completion``), unless the engine was given
  ``act_after_completion=True`` (the behaviour before #816).

Compensation requests are never refused here: they keep their own path (#446, #571).

The dispatcher checks, in this order: the delivery's claim (a duplicate), the compensation
tombstone, lateness (#817, ``_lateness``), then the completion tombstone. See
``Dispatcher._business``.
"""

from __future__ import annotations

import logging

from sagaz.choreography._identity import Named, ended
from sagaz.choreography._lateness import Arrival
from sagaz.choreography.events import COMPENSATED, Event
from sagaz.choreography.state._base import COMPENSATED as COMPENSATED_STATE
from sagaz.choreography.state._base import COMPLETED

logger = logging.getLogger("sagaz.choreography")

#: ``outcome`` of a business event that arrived after this participant compensated.
AFTER_COMPENSATION = "after_compensation"
#: ``outcome`` of a business event that arrived after its transaction completed (#816).
AFTER_COMPLETION = "after_completion"


async def ended_state(saga: Named, event: Event) -> str | None:
    """How *saga*'s part of *event*'s transaction ended, if it did and the event can be refused.

    One lookup, read by both checks below; ``None`` for a compensation report, which is
    never refused here.
    """
    if not event.saga_id or event.event_type == COMPENSATED:
        return None
    return await ended(saga, event.saga_id)


def after_compensation(saga: Named, event: Event, state: str | None, seen: Arrival) -> str | None:
    """``AFTER_COMPENSATION`` if *saga* compensated *event*'s transaction (*state*)."""
    if state != COMPENSATED_STATE:
        return None
    _log(saga, event, state, seen)
    return AFTER_COMPENSATION


def after_completion(
    saga: Named,
    event: Event,
    state: str | None,
    completion_events: frozenset[str],
    seen: Arrival,
    *,
    act_after_completion: bool = False,
) -> str | None:
    """``AFTER_COMPLETION`` if *saga* saw *event*'s transaction complete (*state*, #816).

    A second completion is not refused (it is not a business event acting late), and
    nothing is with *act_after_completion*.
    """
    if state != COMPLETED or act_after_completion or event.event_type in completion_events:
        return None
    _log(saga, event, state, seen)
    return AFTER_COMPLETION


def _log(saga: Named, event: Event, state: str, seen: Arrival) -> None:
    logger.warning(
        "%s ignores %r: transaction %s was already %s (event time %s, recorded at %s)",
        saga.name,
        event.event_type,
        event.saga_id,
        state,
        seen.event_time.isoformat(),
        seen.recorded_at.isoformat(),
    )
