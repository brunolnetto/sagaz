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
"""

from __future__ import annotations

import logging

from sagaz.choreography._identity import Named, ended
from sagaz.choreography._lateness import Arrival, arrival
from sagaz.choreography.events import COMPENSATED, Event
from sagaz.choreography.state._base import COMPENSATED as COMPENSATED_STATE
from sagaz.choreography.state._base import COMPLETED

logger = logging.getLogger("sagaz.choreography")

#: ``outcome`` of a business event that arrived after this participant compensated.
AFTER_COMPENSATION = "after_compensation"
#: ``outcome`` of a business event that arrived after its transaction completed (#816).
AFTER_COMPLETION = "after_completion"


async def refusal(
    saga: Named,
    event: Event,
    completion_events: frozenset[str],
    seen: Arrival | None = None,
    *,
    act_after_completion: bool = False,
) -> str | None:
    """The outcome under which *saga* does not act on *event*; ``None`` to act on it.

    A refused event is logged here with its event time and its recording time
    (*seen*, or now).
    """
    if not event.saga_id or event.event_type == COMPENSATED:
        return None
    state = await ended(saga, event.saga_id)
    if state == COMPENSATED_STATE:
        outcome = AFTER_COMPENSATION
    elif (
        state == COMPLETED
        and not act_after_completion
        and event.event_type not in completion_events  # a second completion is not late
    ):
        outcome = AFTER_COMPLETION
    else:
        return None
    seen = seen or arrival(event)
    logger.warning(
        "%s ignores %r: transaction %s was already %s (event time %s, recorded at %s)",
        saga.name,
        event.event_type,
        event.saga_id,
        state,
        seen.event_time.isoformat(),
        seen.recorded_at.isoformat(),
    )
    return outcome
