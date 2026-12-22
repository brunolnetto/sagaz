"""The control events a participant acts on: compensation, pivots, and the
stops of forward recovery with their answers (#446, #571, #665).

They keep their own path in :class:`~sagaz.choreography._dispatch.Dispatcher`: a control
event is never refused nor queued for a tenant, never late, and no handler runs for it,
not even a wildcard one.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Protocol

import sagaz.choreography._answering as _answering
import sagaz.choreography._stamp as _stamp
import sagaz.choreography._stopping as _stopping
from sagaz.choreography._compensation import compensate_all, count
from sagaz.choreography._observe import span, with_trace_context
from sagaz.choreography._pivot import commit
from sagaz.choreography.events import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    RECOVERY_REFUSED,
    RESOLVE,
    RESOLVED,
    RESUME,
    RESUMED,
    STOPPED,
    Event,
)

if TYPE_CHECKING:
    from sagaz.choreography.saga import ChoreographedSaga

#: What every participant is subscribed to.
SUBSCRIBED = (COMPENSATE, PIVOTED, STOPPED, RESUME, RESOLVE, RESUMED, RESOLVED)
#: What :func:`act` takes: a refusal too, which tells operators and asks nothing here.
ACTED = (*SUBSCRIBED, RECOVERY_REFUSED)
#: Never refused nor queued for a tenant: they undo, or record what is not undone, or are
#: an operator's.
CONTROL = (*ACTED, COMPENSATED)

Publish = Callable[[Event], Awaitable[None]]
Undo = tuple[int, float | None, float | None]


class Engine(Protocol):
    """What acting on a control event needs of the dispatcher (no import: no cycle)."""

    _publish: Publish

    @property
    def undo_defaults(self) -> Undo: ...

    async def rerun(self, saga: ChoreographedSaga, event: Event) -> object: ...


async def act(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    """*saga* acts on the control *event*."""
    action = _ACTIONS.get(event.event_type)
    if action is not None:
        await action(saga, event, engine)


async def _undo(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    with span(saga.name, event, "compensate transaction"):
        await _answering.compensated(saga, event)  # no stop is resumed from here on (#907)
        await _compensate(saga, event, engine.undo_defaults, engine._publish)


async def _commit(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    await commit(saga, event)  # what this participant did so far stays done (#571)


async def _suspend(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    await _stopping.suspend(saga, event)  # the deadline, if it owns one (#906)


async def _unsuspend(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    await _stopping.unsuspend(saga, event)


async def _resume(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    with span(saga.name, event, "resume"):
        await _answering.resume(saga, event, engine._publish, lambda e: engine.rerun(saga, e))


async def _resolve(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    await _answering.resolve(saga, event, engine._publish)


async def _end(saga: ChoreographedSaga, event: Event, engine: Engine) -> None:
    if event.saga_id:  # a person ended the transaction: as after a completion (#816)
        await saga.forget(event.saga_id)


_ACTIONS: dict[str, Callable[[ChoreographedSaga, Event, Engine], Awaitable[None]]] = {
    COMPENSATE: _undo,
    PIVOTED: _commit,
    STOPPED: _suspend,
    RESUME: _resume,
    RESOLVE: _resolve,
    RESUMED: _unsuspend,
    RESOLVED: _end,
}


async def _compensate(
    saga: ChoreographedSaga,
    event: Event,
    undo: Undo,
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
