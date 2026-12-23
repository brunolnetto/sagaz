"""Forward resume: continue a saga stopped for forward recovery, in the same run (#716).

The model is docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve".
The engine rebuilds the run from its stored state (:mod:`._stored_run`) and the step
configuration, records ``SagaResumed`` and the classic record back to ``executing``
before any step runs, then runs the pending steps as a run does:

- a step that completed does not run again: its result is in the stored context, and it
  is compensated, as in the original run, if the resumed run compensates;
- the stopped step runs again, with its retries and its handler's full ``max_retries``;
- a skipped step does not run, has no result, no compensation and no key claim;
- a step whose idempotency key completed reuses its stored result; one whose key is
  claimed and not completed fails with ``StepInDoubtError`` (#569).

A process that stops after ``SagaResumed`` leaves an ``executing`` saga whose last
saga-level event is ``SagaResumed`` (on the classic storage, a record ``executing`` with
the resume in its ``metadata``): :meth:`continue_resumed` picks it up, without recording
a second decision. The public API (#717) wraps :meth:`resume_forward` and
:meth:`pending_steps`.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sagaz.core.decorators._stored_run as _stored
from sagaz.core.decorators._context import public_context
from sagaz.core.decorators._nodes import _DecoratorNodeMixin, _EngineNodeMixin
from sagaz.core.events import SagaEvent, SagaResumed, json_safe
from sagaz.core.exceptions import SagaPersistenceError
from sagaz.core.storage.saga_log._model import ConcurrencyError, NotAwaitingRecoveryError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition
    from sagaz.core.decorators._step_ledger import StepLedger
    from sagaz.core.storage.event_store import SagaEventRecorder

#: Context keys the run owns: a resume cannot change them (``_context._RUN_KEYS``).
_RUN_KEYS = ("saga_id", "tenant_id")


class _EngineForwardResumeMixin(_EngineNodeMixin):
    """``resume_forward``, ``continue_resumed`` and ``pending_steps`` for the engine."""

    saga: Saga
    _ledger: StepLedger
    _recorder: SagaEventRecorder | None
    _started: float
    #: Steps the resumed run does not run: completed, or skipped by a person or a handler.
    _passed: frozenset[str] = frozenset()
    #: The resume this run continues (persisted in the classic record's metadata).
    _resumed: dict[str, Any] | None = None
    #: Steps their forward recovery handler skipped (persisted, so a resume passes them).
    _handler_skipped: set[str]

    if TYPE_CHECKING:

        def _get_saga_name(self) -> str: ...
        def _initialize_run(self, initial_context: dict[str, Any], saga_id: str | None) -> None: ...
        def _register_compensations(self) -> None: ...
        def _check_regions(self) -> None: ...
        def _after_completed_pivot(self, step: object) -> bool: ...
        async def _chart_open(self) -> None: ...
        async def _chart_step(self, step_id: str, event: str) -> None: ...
        async def _chart_taint(self, step_ids: set[str]) -> None: ...
        async def _open_recorder(self, saga_name: str) -> None: ...
        async def _persist(self, status: SagaStatus, phase: str | None = None) -> None: ...
        async def _drive(
            self, name: str, body: Callable[[], Awaitable[None]]
        ) -> dict[str, Any]: ...
        async def _execute_all_levels(self) -> None: ...

    # -- the entry points #717 wraps ----------------------------------------------------

    async def resume_forward(
        self,
        saga_id: str,
        *,
        skip: Iterable[str] = (),
        context_update: dict[str, Any] | None = None,
        resumed_by: str = "",
        note: str = "",
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Resume *saga_id*, stopped in ``forward_recovery``: its pending steps run.

        Raises ``NotAwaitingRecoveryError`` unless the stored saga is in
        ``forward_recovery`` (a ``partially_committed`` saga is ended, and a resumed one
        is ``executing``), and ``ValueError`` for a step *skip* cannot name, before
        anything is recorded. *fence*, awaited right before the decision is recorded,
        may refuse too (the classic storage's claim, #915). Returns the final context,
        or raises ``SagaFailedError`` as ``run`` does (``forward_recovery`` again, if it
        stops again).
        """
        run = await self._load_stored(saga_id)
        if run.status != SagaStatus.FORWARD_RECOVERY.value:
            msg = f"saga {saga_id} is {run.status}, not forward_recovery: nothing to resume"
            raise NotAwaitingRecoveryError(msg)
        update = _checked_update(context_update, run.context)
        skipped = list(dict.fromkeys(skip))
        await self._restore(run, {**run.context, **update}, saga_id)
        self._check_skip(skipped)
        for step_id in skipped:
            self._ledger.skipped(step_id)
        self._passed |= frozenset(skipped)
        name = self._get_saga_name()
        if fence is not None:
            await fence()
        await self._record_resumed(
            failed_step=run.failed_step,
            resumed_by=resumed_by,
            skipped_steps=skipped,
            context_update=json_safe(update),
            note=note,
        )
        self._resumed = {
            "failed_step": run.failed_step,
            "resumed_by": resumed_by,
            "skipped_steps": skipped,
            "resumed_at": datetime.now(UTC).isoformat(),
        }
        await self._persist(SagaStatus.EXECUTING, "resume")  # out of forward_recovery first
        return await self._drive(name, self._execute_all_levels)

    async def continue_resumed(self, saga_id: str) -> dict[str, Any]:
        """Go on with a resumed run a process stopped after ``SagaResumed``.

        The saga is ``executing`` and its last saga-level event is ``SagaResumed`` (on
        the classic storage: its record holds the resume). The decision is not recorded
        again. A step that was running when the process stopped runs again: its
        idempotency key, if it has one, fails it with ``StepInDoubtError`` instead.
        """
        run = await self._load_stored(saga_id)
        if run.resumed is None:
            msg = f"saga {saga_id} is {run.status}: not a resumed run to continue"
            raise NotAwaitingRecoveryError(msg)
        await self._restore(run, run.context, saga_id)
        self._resumed = dict(run.resumed)
        name = self._get_saga_name()
        await self._open_recorder(name)
        keep = getattr(self._recorder.store if self._recorder else None, "keep_context", None)
        if keep is not None:  # the unified log writes this context when the run ends
            keep(saga_id, json_safe(public_context(self.saga._context)))
        return await self._drive(name, self._execute_all_levels)

    async def pending_steps(self, saga_id: str) -> list[str]:
        """The steps ``resume_forward(saga_id)`` would run, in execution order."""
        run = await self._load_stored(saga_id)
        passed = run.completed | run.skipped | run.handler_skipped
        levels = self.saga.get_execution_order()
        return [s.step_id for level in levels for s in level if s.step_id not in passed]

    # -- rebuilding the run --------------------------------------------------------------

    async def _load_stored(self, saga_id: str) -> _stored.StoredRun:
        """The run's stored state: from the unified log when the saga uses it (ADR-041)."""
        from sagaz.core.storage.event_store.recorder import event_sourcing_settings
        from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

        settings = event_sourcing_settings(self.saga)
        store = settings[0] if settings else None
        storage = self.saga._config.storage if self.saga._config else None
        if isinstance(store, SagaLogEventStore):
            run = await _stored.load_log(store.log, saga_id)
        elif storage is not None:
            run = await _stored.load_record(storage, saga_id)
        else:
            msg = "resume_forward needs SagaConfig.storage or storage_layout='unified'"
            raise ValueError(msg)
        if run is None:
            msg = f"no stored state for saga {saga_id}"
            raise ValueError(msg)
        return run

    async def _restore(self, run: _stored.StoredRun, context: dict[str, Any], saga_id: str) -> None:
        """This engine continues *run*: its context, step records, pivots and chart."""
        self.saga.get_execution_order()  # a definition that cannot run is refused here
        self._check_regions()
        saga = self.saga
        saga._completed_pivots.clear()
        saga._tainted_steps.clear()
        saga._pivot_reached = False
        self._initialize_run(context, saga_id)
        self._ledger.restore(run.records)
        self._register_compensations()
        self._handler_skipped = set(run.handler_skipped)
        self._passed = frozenset(run.completed | run.skipped | run.handler_skipped)
        if run.started_at is not None:  # durations count from the run's start (#715)
            waited = (datetime.now(UTC) - run.started_at).total_seconds()
            self._started = time.monotonic() - max(waited, 0.0)
        await self._chart_open()
        for level in saga.get_execution_order():
            for step in level:
                if step.step_id in run.completed:
                    await self._restore_completed(step)

    async def _restore_completed(self, step: SagaStepDefinition) -> None:
        """A step the stored run completed: done, and undone if the resumed run compensates."""
        self.saga._context[f"__{step.step_id}_completed"] = True
        self.saga._compensation_graph.mark_step_executed(step.step_id)
        await self._chart_step(step.step_id, "adopt")
        if step.pivot:
            await self._chart_taint(self.saga._propagate_taint_from_pivot(step.step_id))

    def _check_skip(self, skipped: list[str]) -> None:
        """Refuse a skip that is not forward recovery (docs: "What may be skipped")."""
        registry = self.saga._step_registry
        for step_id in skipped:
            if step_id not in registry:
                msg = f"cannot skip {step_id!r}: the saga has no such step"
                raise ValueError(msg)
            if step_id in self._passed:
                msg = f"cannot skip {step_id!r}: it is not pending"
                raise ValueError(msg)
            if not self._after_completed_pivot(registry[step_id]):
                msg = f"cannot skip {step_id!r}: no completed pivot precedes it"
                raise ValueError(msg)

    async def _record_resumed(self, **fields: Any) -> None:
        """Record ``SagaResumed``, required: the decision is recorded or nothing runs.

        On the unified log the adapter accepts it only from ``forward_recovery``, in a
        version-checked write: the operator who loses gets ``NotAwaitingRecoveryError``
        (or ``ConcurrencyError``), with nothing recorded or run.
        """
        await self._record_decision(SagaResumed(self.saga._saga_id, **fields))

    async def _record_decision(self, event: SagaEvent) -> None:
        """Record a person's decision on a stopped saga, required (#717, #974)."""
        await self._open_recorder(self._get_saga_name())
        recorder = self._recorder
        if recorder is None:
            return
        authoritative = getattr(recorder.store, "authoritative", False) is True
        required, recorder.required = recorder.required, recorder.required or authoritative
        try:
            await recorder.record(event)
        except SagaPersistenceError as error:
            if isinstance(error.__cause__, ConcurrencyError):
                raise error.__cause__ from None
            raise
        finally:
            recorder.required = required


def _checked_update(update: dict[str, Any] | None, context: dict[str, Any]) -> dict[str, Any]:
    """The person's context changes: a shallow merge that keeps the run's own keys."""
    if update is None:
        return {}
    if not isinstance(update, dict):
        msg = f"context_update must be a dict, got {type(update).__name__}"
        raise TypeError(msg)
    changed = [k for k in _RUN_KEYS if k in update and update[k] != context.get(k)]
    if changed:
        msg = f"context_update cannot change {changed}: they belong to the run"
        raise ValueError(msg)
    return dict(update)


class _DecoratorForwardResumeMixin(_DecoratorNodeMixin):
    """The internal forward resume entry points of the declarative Saga (#716).

    The public ``resume_forward(saga_id, skip=, context=, resumed_by=, note=)`` and
    ``pending_steps(saga_id)``, with the claim on the classic storage, are #717's: they
    wrap these.
    """

    if TYPE_CHECKING:

        def _resume_engine(self) -> _EngineForwardResumeMixin: ...

    async def _resume_forward(
        self,
        saga_id: str,
        *,
        skip: Iterable[str] = (),
        context_update: dict[str, Any] | None = None,
        resumed_by: str = "",
        note: str = "",
        fence: Callable[[], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        """Resume *saga_id* from ``forward_recovery``: ``ExecutionEngine.resume_forward``."""
        return await self._resume_engine().resume_forward(
            saga_id,
            skip=skip,
            context_update=context_update,
            resumed_by=resumed_by,
            note=note,
            fence=fence,
        )

    async def _continue_resumed(self, saga_id: str) -> dict[str, Any]:
        """Go on with a resumed run a restart interrupted: ``continue_resumed``."""
        return await self._resume_engine().continue_resumed(saga_id)

    async def _pending_steps(self, saga_id: str) -> list[str]:
        """What a resume of *saga_id* would run: ``ExecutionEngine.pending_steps``."""
        return await self._resume_engine().pending_steps(saga_id)
