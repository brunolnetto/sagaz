"""Compensate a saga stopped for forward recovery before any pivot completed (#974).

docs/reference/saga-lifecycle.md, "Compensating a stopped saga". A handler declared with
``@forward_recovery(..., before_pivot=True)`` can stop a saga that can still be undone.
Besides resuming and resolving, a person may then have it compensated: the engine
rebuilds the run from its stored state, records ``CompensationStarted`` with
``ordered_by`` (on the unified log, accepted only from ``forward_recovery``, so one
operator wins), stores the saga ``compensating``, then compensates the completed steps
as a failed run does. A process that stops meanwhile leaves a ``compensating`` saga, which
``resume_compensation`` or a ``RecoveryWorker`` finishes.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sagaz.core.events import CompensationStarted
from sagaz.core.exceptions import SagaFailedError
from sagaz.core.storage.saga_log._model import NotAwaitingRecoveryError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    import sagaz.core.decorators._stored_run as _stored
    from sagaz.core.decorators import Saga
    from sagaz.core.events import SagaEvent


class CompensationOrderedError(Exception):
    """A person had a stopped saga compensated: why its run ends failed (#974)."""


def check_ordered_by(ordered_by: object) -> None:
    """Refuse a decision that names nobody, before anything is claimed."""
    if not isinstance(ordered_by, str) or not ordered_by.strip():
        msg = "ordered_by must name who decided to compensate"
        raise ValueError(msg)


class _EngineCompensateStoppedMixin:
    """``compensate_stopped`` for the execution engine."""

    saga: Saga
    _failed_step: str | None
    #: A person ordered this compensation: ``CompensationStarted`` is already recorded.
    _compensation_ordered: bool = False

    if TYPE_CHECKING:

        def _get_saga_name(self) -> str: ...
        async def _load_stored(self, saga_id: str) -> _stored.StoredRun: ...
        async def _restore(
            self, run: _stored.StoredRun, context: dict[str, Any], saga_id: str
        ) -> None: ...
        async def _record_decision(self, event: SagaEvent) -> None: ...
        async def _persist(self, status: SagaStatus, phase: str | None = None) -> None: ...
        async def _drive(
            self, name: str, body: Callable[[], Awaitable[None]]
        ) -> dict[str, Any]: ...

    async def compensate_stopped(
        self,
        saga_id: str,
        *,
        ordered_by: str,
        note: str = "",
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> SagaStatus:
        """Compensate *saga_id*, stopped in ``forward_recovery`` before any pivot.

        Raises ``NotAwaitingRecoveryError`` unless it is stopped, and ``ValueError`` when
        a pivot completed (it can only be resumed or resolved then), before anything is
        recorded. *fence* may refuse too (the classic storage's claim). Returns the final
        status, ``ROLLED_BACK`` or ``FAILED``.
        """
        run = await self._load_stored(saga_id)
        if run.status != SagaStatus.FORWARD_RECOVERY.value:
            msg = f"saga {saga_id} is {run.status}, not forward_recovery: nothing to compensate"
            raise NotAwaitingRecoveryError(msg)
        pivots = [s.step_id for s in self.saga._steps if s.pivot and s.step_id in run.completed]
        if pivots:
            msg = (
                f"cannot compensate saga {saga_id}: pivot {pivots} completed; resume or resolve it"
            )
            raise ValueError(msg)
        await self._restore(run, run.context, saga_id)
        name = self._get_saga_name()
        if fence is not None:
            await fence()
        error = CompensationOrderedError(f"compensation ordered by {ordered_by}")
        await self._record_decision(
            CompensationStarted(
                saga_id,
                failed_step=run.failed_step or "",
                error_type=type(error).__name__,
                error_message=str(error),
                ordered_by=ordered_by,
                note=note,
            )
        )
        self._failed_step, self._compensation_ordered = run.failed_step or None, True
        await self._persist(SagaStatus.COMPENSATING, "compensate")  # out of forward_recovery

        async def ordered() -> None:
            raise error

        try:
            await self._drive(name, ordered)
        except SagaFailedError as failed:
            return SagaStatus(failed.status)
        msg = "a compensation ordered by a person ended without failing"  # pragma: no cover - _drive always raises here
        raise AssertionError(msg)  # pragma: no cover - _drive always raises here


class _DecoratorCompensateStoppedMixin:
    """The internal entry point of the declarative Saga: the API wraps it."""

    if TYPE_CHECKING:

        def _resume_engine(self) -> _EngineCompensateStoppedMixin: ...

    async def _compensate_stopped(
        self,
        saga_id: str,
        *,
        ordered_by: str,
        note: str = "",
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> SagaStatus:
        return await self._resume_engine().compensate_stopped(
            saga_id, ordered_by=ordered_by, note=note, fence=fence
        )
