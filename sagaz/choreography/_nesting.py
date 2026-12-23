"""A choreography participant whose work is an orchestrated saga: a node (#711, #677).

``ChoreographedSaga(name="payments").on("stock.reserved", saga=PaymentSaga,
emits={"payment.captured"})`` runs ``PaymentSaga`` for each delivery, as a node
(``sagaz.core.nesting``), and translates how it ended for the choreography:

| The saga | The participant |
|---|---|
| ``completed`` | emits its result: the declared event type, with the saga's context |
| ``rolled_back`` | asks for compensation, as a failed handler does |
| ``partially_committed`` | asks for compensation; its pivot was announced when it completed, so its ancestors stay, and the transaction ends ``partially_committed`` |
| ``forward_recovery`` | stops (``choreography.stopped``): the transaction waits for a person, nothing is compensated |
| ``failed`` | asks for compensation, and reports its own compensation failed: the transaction ends ``failed`` |

- **The pivot is per run:** ``choreography.pivoted`` is published when the saga's first
  pivot step completes, not when the handler returns. A saga that fails before it is
  undone whole, and compensation goes back through the mesh as usual.
- **Identity:** the saga's id is the participant's name and the event's id, so a
  redelivered event reads the stored run instead of running it again, and a run a
  process left ``executing`` continues.
- **Undoing it after it completed:** when the transaction is compensated later, the
  participant's compensation is ``Saga.compensate_completed``: the steps after its
  pivot are undone, never the pivot nor what led to it.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING, Any, Protocol, cast

from sagaz.choreography.events import COMPENSATED, Event
from sagaz.core.decorators._context import public_context
from sagaz.core.decorators._nodes import NodeSpec, node_factory
from sagaz.core.exceptions import SagaDefinitionError, SagaError
from sagaz.core.nesting import (
    NodeFailedError,
    NodeOutcome,
    NodeStoppedError,
    child_id,
    run_node,
    stored_outcome,
    undo_node,
)
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.choreography._late import Late
    from sagaz.choreography.state import ParticipantState
    from sagaz.core.decorators import Saga


class ChoreographedSaga(Protocol):
    """What a node's handler uses of its participant (no import of saga.py: no cycle)."""

    name: str
    _node_pivoted: set[str]
    _publish: Callable[[Event], Awaitable[None]] | None
    _stamp: str | None
    _state: ParticipantState

    async def emit(self, event_type: str, data: dict[str, Any] | None = None) -> Event: ...


__all__ = ["node_handlers", "node_or_handler"]

#: Runs remembered per participant until compensated or forgotten (oldest leave first).
REMEMBERED = 10_000

Context = Callable[[Event], dict[str, Any]]


Handler = Callable[..., Any]  # fn(event, participant), as on() takes it


def node_or_handler(
    event_type: str,
    spec: object,
    context: Context | None,
    handler: Handler | None,
    compensation: Handler | None,
    pivots_or_recovers: bool,
    emits: Iterable[str] | None,
    max_retries: int | None,
) -> tuple[Handler, Handler | None, int | None]:
    """What ``on()`` registers: *spec*'s saga as a node, or the *handler* given.

    A node's handler, compensation and pivot are computed, and it is not retried unless
    asked (its saga answers what it did when run again).
    """
    if spec is None:
        if handler is None:
            msg = f"on({event_type!r}) needs a handler, or saga="
            raise SagaDefinitionError(msg)
        return handler, compensation, max_retries
    if handler is not None or compensation is not None or pivots_or_recovers:
        msg = f"on({event_type!r}, saga=...) takes no handler, compensation, pivot or recover"
        raise SagaDefinitionError(msg)
    handle, undo = node_handlers(event_type, spec, context, emits)
    return handle, undo, 0 if max_retries is None else max_retries


def node_handlers(
    event_type: str, spec: object, context: Context | None, emits: Iterable[str] | None
) -> tuple[Callable[..., Any], Callable[..., Any]]:
    """The handler and the compensation of a participant that runs *spec*'s saga."""
    factory = node_factory(spec, event_type)
    results = sorted(emits or ())
    if len(results) > 1:
        msg = f"on({event_type!r}, saga=...): emits= names one result type at most, not {results}"
        raise SagaDefinitionError(msg)
    runs: OrderedDict[str, tuple[Saga, NodeOutcome]] = OrderedDict()

    async def handle(event: Event, participant: ChoreographedSaga) -> None:
        saga = _built(factory, event_type)
        saga_id = child_id(participant.name, event.event_id)

        async def pivoted() -> None:  # its pivot step completed: announce it now (#571)
            from sagaz.choreography._late import announce_pivot

            participant._node_pivoted.add(event.event_id)
            await announce_pivot(cast("Late", participant), event)

        given = dict(event.data) if context is None else dict(context(event))
        try:
            outcome = await run_node(saga, given, saga_id, on_pivot=pivoted)
        finally:
            participant._node_pivoted.discard(event.event_id)
        runs[event.event_id] = (saga, outcome)
        while len(runs) > REMEMBERED:
            runs.popitem(last=False)
        if outcome.completed:
            if results:
                await participant.emit(results[0], public_context(outcome.context))
            return
        if outcome.status is SagaStatus.FAILED:
            await _report_failed(participant, event, outcome)
        error = (
            NodeStoppedError if outcome.status is SagaStatus.FORWARD_RECOVERY else NodeFailedError
        )
        raise error(event_type, outcome) from outcome.error

    async def undo(event: Event, participant: ChoreographedSaga) -> None:
        saga_id = child_id(participant.name, event.event_id)
        found = runs.pop(event.event_id, None)
        if found is None:  # handled before a restart: read it back
            saga = _built(factory, event_type)
            found = (saga, await stored_outcome(saga, saga_id))
        status = await undo_node(
            found[0], found[1], f"{participant.name} compensates {event_type!r}"
        )
        if status is SagaStatus.FAILED:
            msg = f"{participant.name}: saga {saga_id} failed to compensate"
            raise SagaError(msg)

    return handle, undo


def _built(factory: NodeSpec, event_type: str) -> Saga:
    from sagaz.core.decorators import Saga

    saga = factory()
    if not isinstance(saga, Saga):
        msg = f"on({event_type!r}, saga=...) returned {type(saga).__name__}, not a Saga"
        raise SagaDefinitionError(msg)
    return saga


async def _report_failed(
    participant: ChoreographedSaga, event: Event, outcome: NodeOutcome
) -> None:
    """Tell the tracker that this participant's own compensation failed (cause 3, #677).

    A participant whose handler fails is not expected to report, so what its saga left
    behind would not be in the transaction's status.
    """
    if participant._publish is None:
        return
    from sagaz.choreography._observe import with_trace_context
    from sagaz.choreography._stamp import stamped

    data = {
        "participant": participant.name,
        "undone": [],
        "failed": [event.event_type],
        "kept": [],
        "node": {"saga_id": outcome.saga_id, "status": outcome.status.value},
    }
    report = Event(COMPENSATED, data, source=participant.name).caused_by(event)
    report = with_trace_context(stamped(participant._stamp, report))
    await participant._state.publish(participant.name, report, participant._publish)
