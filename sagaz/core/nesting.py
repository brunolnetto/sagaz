"""A saga as a node of a larger whole: a step of another saga, or a participant (#677, #710).

Run inside a step of another saga, or inside a choreography participant, a saga used to
end the whole wrong: an exception meant "undo me" whether the saga had undone itself,
stopped after its point of no return, waited for a person or failed to compensate; a
completed saga could not be undone; and a redelivered event ran it again. A node keeps
one contract, the same in both places:

1. **A definite outcome**, :class:`NodeOutcome`: the saga's status, and whether its
   pivot completed in this run.
2. **A category derived from inside, per run.** A saga whose first pivot step completed
   is a point of no return for what surrounds it: its ancestors stay done, as a pivot
   step's do. One that failed before its pivot is undone whole.
3. **Undoing after it completed** (:func:`undo_node`): while the whole has not ended,
   a completed node is compensated as far as its category allows: the steps after its
   pivot, never the pivot nor what led to it (``Saga.compensate_completed``).
4. **A stable identity** (:func:`child_id`): a node run again with the same id is not
   refused but resumed: its stored outcome is read, and an interrupted run continues.

What surrounds it translates the outcome:

| The node's saga | Its parent |
|---|---|
| ``completed`` | goes on |
| ``rolled_back`` | compensates, as for a failed step |
| ``partially_committed`` | compensates, keeping the node's ancestors: it ends ``partially_committed`` |
| ``forward_recovery`` | stops for a person too (``forward_recovery``), without compensating |
| ``failed`` | compensates, and ends ``failed``: a compensation failed inside |

A completed node's state is kept (in ``SagaConfig.storage``) until the whole ends, so it
can be undone: its completion is provisional until its parent's.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sagaz.core.exceptions import SagaAlreadyExistsError, SagaError, SagaFailedError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga

__all__ = [
    "NODE_SEPARATOR",
    "NodeFailedError",
    "NodeOutcome",
    "NodeStoppedError",
    "child_id",
    "run_node",
    "undo_node",
]

#: Between the parent's id and the node's name in a child saga's id.
NODE_SEPARATOR = "/"

#: Statuses a stored run ends in.
_ENDED = {
    SagaStatus.COMPLETED.value,
    SagaStatus.ROLLED_BACK.value,
    SagaStatus.PARTIALLY_COMMITTED.value,
    SagaStatus.FAILED.value,
    SagaStatus.FORWARD_RECOVERY.value,
}


def child_id(parent: str, node: str) -> str:
    """The id of the saga *node* runs for *parent*: the same on every run of it."""
    return f"{parent}{NODE_SEPARATOR}{node}"


@dataclass(frozen=True)
class NodeOutcome:
    """How a node's saga ended, for what surrounds it.

    ``pivot_reached`` is true when one of its pivot steps completed in this run: what
    led to the node then stays done. ``resumed`` is true when the outcome was read from
    a run that already existed (a redelivery, a retry), not from a new run.
    """

    saga_id: str
    status: SagaStatus
    pivot_reached: bool
    context: dict[str, Any] = field(default_factory=dict)
    error: BaseException | None = None
    resumed: bool = False

    @property
    def completed(self) -> bool:
        return self.status is SagaStatus.COMPLETED


class NodeFailedError(SagaError):
    """A node's saga did not complete: :attr:`outcome` says how it ended."""

    def __init__(self, node: str, outcome: NodeOutcome) -> None:
        self.node, self.outcome = node, outcome
        super().__init__(f"node {node!r}: saga {outcome.saga_id} ended {outcome.status.value}")


class NodeStoppedError(NodeFailedError):
    """A node's saga stopped in ``forward_recovery``: what surrounds it stops too."""


class _PivotWatch:
    """A listener of the node's saga: calls *on_pivot* when its first pivot completes."""

    def __init__(self, saga: Saga, on_pivot: Callable[[], Awaitable[None]]) -> None:
        self._pivots = {s.step_id for s in saga._steps if s.pivot}
        self._on_pivot, self.reached = on_pivot, False

    async def on_step_success(
        self, saga_name: str, step_name: str, ctx: dict[str, Any], result: object = None
    ) -> None:
        if step_name in self._pivots and not self.reached:
            self.reached = True
            await self._on_pivot()


async def run_node(
    saga: Saga,
    context: dict[str, Any],
    saga_id: str,
    *,
    on_pivot: Callable[[], Awaitable[None]] | None = None,
) -> NodeOutcome:
    """Run *saga* as a node, as *saga_id*; never raises for how it ended.

    *on_pivot* is awaited when its first pivot step completes, before the run goes on: a
    choreography announces ``choreography.pivoted`` then. Run again with an id that
    exists, the stored run is read (:func:`stored_outcome`): ended, its outcome; left
    ``executing`` by a process that died, it continues.
    """
    if on_pivot is not None:
        saga._instance_listeners = [*saga._instance_listeners, _PivotWatch(saga, on_pivot)]
    try:
        result = await saga.run(context, saga_id=saga_id)
    except SagaAlreadyExistsError:
        return await stored_outcome(saga, saga_id)
    except SagaFailedError as failure:
        status = (
            failure.status if isinstance(failure.status, SagaStatus) else SagaStatus(failure.status)
        )
        reached = bool(saga._completed_pivots)
        return NodeOutcome(saga_id, status, reached, dict(saga._context), failure)
    return NodeOutcome(saga_id, SagaStatus.COMPLETED, bool(saga._completed_pivots), dict(result))


async def stored_outcome(saga: Saga, saga_id: str) -> NodeOutcome:
    """The outcome of the run *saga_id* already stored: ended, or continued now."""
    from sagaz.core.decorators._stored_run import load_record

    storage = saga._config.storage if saga._config else None
    run = None if storage is None else await load_record(storage, saga_id)
    if run is None:
        msg = f"node saga {saga_id} exists but its state cannot be read (SagaConfig.storage)"
        raise SagaError(msg)
    pivots = {s.step_id for s in saga._steps if s.pivot}
    if run.status not in _ENDED:  # a process died mid-run: go on where it stopped
        try:
            result = await saga._resume_engine().continue_interrupted(saga_id)
        except SagaFailedError as failure:
            status = SagaStatus(getattr(failure.status, "value", failure.status))
            reached = bool(saga._completed_pivots)
            return NodeOutcome(saga_id, status, reached, dict(saga._context), failure, True)
        return NodeOutcome(
            saga_id, SagaStatus.COMPLETED, bool(saga._completed_pivots), result, None, True
        )
    return NodeOutcome(
        saga_id, SagaStatus(run.status), bool(pivots & run.completed), dict(run.context), None, True
    )


async def undo_node(saga: Saga, outcome: NodeOutcome, reason: str) -> SagaStatus | None:
    """Undo a node that completed, as far as its category allows; ``None`` if it did not.

    A node that did not complete undid itself already (or stopped for a person): there
    is nothing more to undo from outside. Returns the status it ends in:
    ``ROLLED_BACK``, ``PARTIALLY_COMMITTED`` (its pivot stays) or ``FAILED``.
    """
    if not outcome.completed:
        return None
    return await saga.compensate_completed(outcome.saga_id, reason=reason)
