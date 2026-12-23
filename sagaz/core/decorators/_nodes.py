"""What a saga needs to be a node of a larger whole (#710, #712, #713).

- :meth:`compensate_completed`: undo a saga that completed, when the whole it belongs to
  compensates later. It runs from the stored run (``SagaConfig.storage``): ``completed`` →
  ``compensating`` → ``rolled_back``, ``partially_committed`` (a completed pivot and what
  led to it stay done) or ``failed``.
- :meth:`continue_interrupted`: go on with a run a process left ``executing``, when its
  node runs again with the same id (a redelivery): the steps that completed do not run
  again. The run's lease is taken first, so a run still alive elsewhere is not doubled.
- A step that runs a saga (``@action(..., saga=PaymentSaga)``): :func:`node_step` builds
  its action and its compensation, and the engine honours the node's outcome
  (``sagaz.core.nesting``).
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, cast

import sagaz.core.decorators._stored_run as _stored
from sagaz.core.decorators._context import public_context
from sagaz.core.decorators._run_lease import RunLease
from sagaz.core.exceptions import SagaAlreadyExistsError, SagaDefinitionError, SagaError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.exceptions import SagaFailedError
    from sagaz.core.storage.base import SagaStorage

__all__ = ["NodeSpec", "node_step"]

#: What ``saga=`` takes: a ``Saga`` subclass, or a function that returns a new instance.
NodeSpec = Callable[[], "Saga"]


class LateCompensationError(SagaError):
    """Why a completed saga is compensated: the whole it belongs to compensates."""


class _EngineNodeMixin:
    """``compensate_completed`` and ``continue_interrupted`` for the engine."""

    saga: Saga
    _compensation_failed: bool
    _compensation_errors: dict[str, BaseException]

    if TYPE_CHECKING:

        async def _chart_taint(self, step_ids: set[str]) -> None: ...
        def _get_saga_name(self) -> str: ...
        def _storage(self) -> SagaStorage | None: ...
        async def _load_stored(self, saga_id: str) -> _stored.StoredRun: ...
        async def _restore(
            self, run: _stored.StoredRun, context: dict[str, Any], saga_id: str
        ) -> None: ...
        async def _open_recorder(self, saga_name: str) -> None: ...
        async def _end_failed(self, name: str, e: Exception) -> SagaFailedError: ...
        async def _drive(
            self, name: str, body: Callable[[], Awaitable[None]]
        ) -> dict[str, Any]: ...
        async def _execute_all_levels(self) -> None: ...

    async def _node_failed(self, step_id: str, error: BaseException) -> None:
        """A step that runs a saga failed: what its saga's outcome means for the parent.

        Its pivot completed (``partially_committed``, ``forward_recovery``): its ancestors
        stay done, as a pivot's. It failed to compensate (``failed``): so does the parent.
        """
        from sagaz.core.nesting import NodeFailedError

        if step_id in self.saga._node_pivots:
            await self._chart_taint(self.saga._propagate_taint_from_pivot(step_id))
        if isinstance(error, NodeFailedError) and error.outcome.status is SagaStatus.FAILED:
            self._compensation_failed = True
            self._compensation_errors[step_id] = error

    async def compensate_completed(self, saga_id: str, reason: str) -> SagaStatus:
        run = await self._load_stored(saga_id)
        if run.status != SagaStatus.COMPLETED.value:
            msg = f"saga {saga_id} is {run.status}, not completed: compensate_completed undoes a completed saga"
            raise ValueError(msg)
        await self._restore(run, run.context, saga_id)
        name = self._get_saga_name()
        await self._open_recorder(name)
        failure = await self._end_failed(name, LateCompensationError(reason))
        status: SagaStatus = failure.status
        return status

    async def continue_interrupted(self, saga_id: str) -> dict[str, Any]:
        run = await self._load_stored(saga_id)
        if run.status != SagaStatus.EXECUTING.value:
            msg = f"saga {saga_id} is {run.status}, not executing: nothing to continue"
            raise ValueError(msg)
        probe = RunLease(self._storage(), saga_id)
        if not await probe.take() and _has_leases(self._storage()):
            raise SagaAlreadyExistsError(saga_id)  # alive in another process: not doubled
        await probe.give_back()
        await self._restore(run, run.context, saga_id)
        name = self._get_saga_name()
        await self._open_recorder(name)
        return await self._drive(name, self._execute_all_levels)


def _has_leases(storage: object) -> bool:
    return storage is not None and callable(getattr(storage, "acquire_slot", None))


class _DecoratorNodeMixin:
    """The public ``compensate_completed`` of the declarative Saga (#713)."""

    if TYPE_CHECKING:

        def _resume_engine(self) -> _EngineNodeMixin: ...

    async def compensate_completed(
        self, saga_id: str, *, reason: str = "the whole it belongs to compensates"
    ) -> SagaStatus:
        """Undo *saga_id*, which completed, from its stored state (``SagaConfig.storage``).

        For a saga that is part of a larger whole that compensates after it completed
        (a node, ``sagaz.core.nesting``). Its steps are compensated as a failed run's
        are: a completed pivot and its ancestors stay done. Returns ``ROLLED_BACK``,
        ``PARTIALLY_COMMITTED`` (a pivot stays) or ``FAILED`` (a compensation failed).
        Listeners get ``on_saga_failed`` with the reason. Raises ``ValueError`` unless the
        stored saga is ``completed``.
        """
        return await self._resume_engine().compensate_completed(saga_id, reason)


# ----------------------------------------------------------------------
# A step that runs a saga
# ----------------------------------------------------------------------


def node_factory(spec: object, step: str) -> NodeSpec:
    """*spec* as a function that builds the node's saga, checked."""
    from sagaz.core.decorators import Saga

    if isinstance(spec, type) and issubclass(spec, Saga):
        return spec
    if callable(spec) and not isinstance(spec, Saga):
        return cast("NodeSpec", spec)  # what it returns is checked when it runs
    msg = f"step {step!r}: saga= takes a Saga subclass or a function returning a Saga"
    raise SagaDefinitionError(msg)


def node_step(
    parent: Saga, step: str, method: Callable[[dict[str, Any]], Any], factory: NodeSpec
) -> tuple[Callable[[dict[str, Any]], Awaitable[Any]], Callable[[dict[str, Any]], Awaitable[None]]]:
    """The action and the compensation of *step*, which runs *factory*'s saga (#712).

    *method* builds the child's context from the parent's (``None``: the parent's own);
    the child's final context is the step's result, under the step's name.
    """
    from sagaz.core.nesting import NodeFailedError, NodeStoppedError, child_id, run_node, undo_node

    outcomes: dict[str, Any] = {}

    async def action(ctx: dict[str, Any]) -> dict[str, Any]:
        given = method(ctx)
        given = await given if inspect.isawaitable(given) else given
        child = _built(factory, step)
        context = public_context(ctx) if given is None else dict(given)
        outcome = await run_node(child, context, child_id(parent._saga_id or "", step))
        outcomes[outcome.saga_id] = (child, outcome)
        if outcome.pivot_reached:  # a point of no return in this run: its ancestors stay
            parent._node_pivots.add(step)
        if outcome.completed:
            return {step: public_context(outcome.context)}
        error = (
            NodeStoppedError if outcome.status is SagaStatus.FORWARD_RECOVERY else NodeFailedError
        )
        raise error(step, outcome) from outcome.error

    async def compensation(ctx: dict[str, Any]) -> None:
        saga_id = child_id(parent._saga_id or "", step)
        child, outcome = outcomes.get(saga_id) or await _stored_node(factory, step, saga_id)
        whole = parent.saga_name or type(parent).__name__
        status = await undo_node(child, outcome, f"{whole} compensates {step!r}")
        if status is SagaStatus.FAILED:
            msg = f"node {step!r}: saga {saga_id} failed to compensate"
            raise SagaError(msg)

    return action, compensation


def _built(factory: NodeSpec, step: str) -> Saga:
    from sagaz.core.decorators import Saga

    child = factory()
    if not isinstance(child, Saga):
        msg = f"step {step!r}: saga= returned {type(child).__name__}, not a Saga"
        raise SagaDefinitionError(msg)
    return child


async def _stored_node(factory: NodeSpec, step: str, saga_id: str) -> tuple[Saga, Any]:
    """The node's saga and outcome from storage: the parent resumed in another process."""
    from sagaz.core.nesting import stored_outcome

    child = _built(factory, step)
    return child, await stored_outcome(child, saga_id)
