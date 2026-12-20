"""The control events a participant acts on: compensation, pivots and stops (#446, #571, #665).

They keep their own path in :class:`~sagaz.choreography._dispatch.Dispatcher`: a control
event is never refused nor queued for a tenant, never late, and no handler runs for it,
not even a wildcard one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import sagaz.choreography._stamp as _stamp
import sagaz.choreography._stopping as _stopping
from sagaz.choreography._compensation import compensate_all, count
from sagaz.choreography._observe import span, with_trace_context
from sagaz.choreography._pivot import commit
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, STOPPED, Event

if TYPE_CHECKING:
    from sagaz.choreography.saga import ChoreographedSaga

#: What every participant is subscribed to, and acts on as below.
ACTED = (COMPENSATE, PIVOTED, STOPPED)
#: Never refused nor queued for a tenant: they undo, or record what is not undone.
CONTROL = (*ACTED, COMPENSATED)

Publish = Callable[[Event], Awaitable[None]]


async def act(
    saga: ChoreographedSaga,
    event: Event,
    undo: tuple[int, float | None, float],
    publish: Publish,
) -> None:
    """*saga* acts on the control *event*; *undo* is the retry policy of compensations."""
    if event.event_type == COMPENSATE:
        with span(saga.name, event, "compensate transaction"):
            await _compensate(saga, event, undo, publish)
    elif event.event_type == PIVOTED:
        await commit(saga, event)  # what this participant did so far stays done (#571)
    else:
        await _stopping.suspend(saga, event)  # the deadline, if it owns one (#906)


async def _compensate(
    saga: ChoreographedSaga,
    event: Event,
    undo: tuple[int, float | None, float],
    publish: Publish,
) -> None:
    if not event.saga_id:
        return
    max_retries, timeout_seconds, retry_backoff_base = undo
    undone, failed, kept = await compensate_all(  # in dispatch()'s tenant scope
        saga,
        event.saga_id,
        max_retries=max_retries,
        timeout_seconds=timeout_seconds,
        retry_backoff_base=retry_backoff_base,
    )
    for outcome, actions in (("undone", undone), ("failed", failed), ("kept", kept)):
        count(saga.name, outcome, len(actions))
    data = {"participant": saga.name, "undone": undone, "failed": failed, "kept": kept}
    report = _stamp.stamped(saga._stamp, Event(COMPENSATED, data, source=saga.name))
    report = with_trace_context(report.caused_by(event))
    await saga._state.publish(saga.name, report, publish)
