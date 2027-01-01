"""Saga execution engine and compensation orchestration.

Handles running saga steps, managing lifecycle hooks, and executing
compensations on failure.
"""

import asyncio
import inspect
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import sagaz.core._checks as _checks
from sagaz.core._cancellation import uninterrupted
from sagaz.core.decorators._attempts import _StepAttemptsMixin
from sagaz.core.decorators._compensate_stopped import _EngineCompensateStoppedMixin
from sagaz.core.decorators._compensating import _EngineCompensationMixin
from sagaz.core.decorators._context import public_context, result_problem
from sagaz.core.decorators._deadline import within
from sagaz.core.decorators._durability import _DurabilityMixin
from sagaz.core.decorators._event_sourcing import _EventSourcingMixin
from sagaz.core.decorators._forward import StepSkippedError, _ForwardRecoveryMixin
from sagaz.core.decorators._idempotency import StepKeys
from sagaz.core.decorators._loop import new_run_id
from sagaz.core.decorators._parallel import failure_strategy, grace_period, run_level
from sagaz.core.decorators._regions import _RegionRoutingMixin
from sagaz.core.decorators._resume import _EngineForwardResumeMixin
from sagaz.core.decorators._run_lease import (
    DEFAULT_RUN_LEASE,
    RunLease,
    uninterrupted_give_back,
)
from sagaz.core.decorators._snapshots import Snapshots, _EngineSnapshotMixin
from sagaz.core.decorators._step_chart import _EngineStepChartMixin
from sagaz.core.decorators._step_ledger import StepLedger
from sagaz.core.decorators._steps import STARTED
from sagaz.core.events import (
    SagaCompleted,
    SagaStarted,
    StepExecuted,
    json_safe,
)
from sagaz.core.exceptions import (
    SagaCancelledError,
    SagaDefinitionError,
    SagaFailedError,
    SagaTimeoutError,
)
from sagaz.core.listeners._notify import DEFAULT_LISTENER_TIMEOUT, Listeners, notify
from sagaz.core.listeners._queue import config_queue
from sagaz.core.logger import get_logger
from sagaz.core.tenant import capped_retries, capped_timeout

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition

logger = get_logger(__name__)


class ExecutionEngine(
    _EventSourcingMixin,
    _RegionRoutingMixin,
    _EngineStepChartMixin,
    _EngineSnapshotMixin,
    _EngineForwardResumeMixin,
    _EngineCompensateStoppedMixin,
    _EngineCompensationMixin,
    _ForwardRecoveryMixin,
    _StepAttemptsMixin,
    _DurabilityMixin,
):
    """Orchestrates saga execution and compensation."""

    def __init__(self, saga: "Saga") -> None:
        """Initialize execution engine with saga instance.

        Args:
            saga: The Saga instance to execute
        """
        self.saga = saga
        self._ledger = StepLedger([])
        self._step_keys = StepKeys(None, "")
        self._snapshots = Snapshots()
        self.adopted: frozenset[str] = frozenset()  # set by Saga.run_from_snapshot
        self.deadline: float | None = None  # seconds for all the steps (#568)
        self._compensation_errors: dict[str, BaseException] = {}
        self._handler_skipped: set[str] = set()  # by their forward recovery handler (#716)
        self._init_event_sourcing()

    async def run(
        self, initial_context: dict[str, Any], saga_id: str | None = None
    ) -> dict[str, Any]:
        """Execute this saga.

        Args:
            initial_context: Initial data for the saga
            saga_id: Optional saga identifier for tracing

        Returns:
            Final context with all step results merged

        Raises:
            Exception: If saga fails (compensations will be attempted first)
        """
        from sagaz.core.decorators._kernel_plan import shell_refusal, shell_wanted

        if shell_wanted(self.saga) and shell_refusal(self) is None:  # experimental (#1118)
            from sagaz.core.decorators._kernel_shell import KernelShell

            return await KernelShell(self).run(initial_context, saga_id)
        self._initialize_run(initial_context, saga_id)
        if not self.saga._steps:  # nothing would run, and it would be stored completed (#656)
            msg = f"{self._get_saga_name()!r} has no steps: declare one with @action or add_step()"
            raise SagaDefinitionError(msg)
        # Unknown dependencies and cycles raise SagaDefinitionError here, before the
        # saga is stored or any step runs (#536). Dry runs can still inspect it.
        self.saga.get_execution_order()
        name = self._get_saga_name()
        self._check_regions()
        self._register_compensations()
        # Refuses a saga_id that already exists, before anything is recorded (#535).
        await self._persist_new()
        await self._chart_open()  # the phase 3 step chart, when the saga uses one
        await self._open_recorder(name)
        await self._record(SagaStarted, initial_context=json_safe(self.saga._context))
        return await self._drive(name, self._start_and_execute)

    async def _start_and_execute(self) -> None:
        name = self._get_saga_name()
        await self._notify_listeners("on_saga_start", name, self.saga._saga_id, self.saga._context)
        await within(self.deadline, name, self._execute_all_levels)

    async def _drive(self, name: str, body: Callable[[], Awaitable[None]]) -> dict[str, Any]:
        """Run *body* (the steps), then end the run: completed, or failed and compensated.

        Shared by a run and a forward resume (#716), so both end the same way. A
        cancelled run compensates too, then raises ``CancelledError`` (#969); a
        cancellation does not interrupt the compensation. The run's lease is held
        meanwhile, so a RecoveryWorker leaves it alone while this process lives (#971).
        """
        config = self.saga._config
        seconds = config.run_lease if config else None
        lease = RunLease(
            self._storage(),
            self.saga._saga_id,
            seconds if isinstance(seconds, int | float) and seconds > 0 else DEFAULT_RUN_LEASE,
        )
        await lease.take()
        try:
            try:
                await body()
            except asyncio.CancelledError:
                cancelled = SagaCancelledError(f"saga '{name}' was cancelled")
                await uninterrupted(self._end_failed(name, cancelled))
                raise
            except Exception as e:
                failure = await uninterrupted(self._end_failed(name, e))
                raise failure from e

            # Every step succeeded: only a step's failure compensates. A failure to save
            # the outcome raises SagaPersistenceError for a saga that did complete; on the
            # unified log it is recorded first, so no listener hears of a success it lacks.
            await self._record(SagaCompleted, duration_ms=self._elapsed_ms())
            await self._chart_succeeded()
            await self._snapshot("completed")
            await self._notify_listeners(
                "on_saga_complete", name, self.saga._saga_id, self.saga._context
            )
            return public_context(self.saga._context)
        finally:
            await uninterrupted_give_back(lease)

    async def _end_failed(self, name: str, e: Exception) -> SagaFailedError:
        """Compensate a failed run, record and store its outcome: the error to raise."""
        await self._record_compensation_started(e)  # none before a stop (#720)
        await self._snapshot("failed", self._failed_step or "")  # before compensating
        await self._chart_failed()
        await self._roll_back()  # not when the saga waits to be recovered forward (#570)
        await self._chart_compensation_done()
        await self._record_outcome(e)
        failure = SagaFailedError(
            self.saga._saga_id,
            name,
            self._failure_status(),  # FAILED when a compensation failed
            self._failed_step,
            e,
            self._compensation_errors,
        )
        failure.__cause__ = e
        self._note_unrecorded(failure)
        # Listeners get the SagaFailedError: its status says rolled back or failed (#551).
        await self._notify_listeners(
            "on_saga_failed", name, self.saga._saga_id, self.saga._context, failure
        )
        return failure

    def _initialize_run(self, initial_context: dict[str, Any], saga_id: str | None) -> None:
        if saga_id is not None:  # "" would get a new id: the caller expects this one (#729)
            _checks.text("saga_id", saga_id)
        """Initialize saga run state."""
        self.saga._saga_id = saga_id or initial_context.get("saga_id") or new_run_id()
        self.saga._context = initial_context.copy()
        self.saga._context["saga_id"] = self.saga._saga_id
        self.saga._compensation_graph.reset_execution()
        self.saga._node_pivots = set()  # steps whose saga reached its pivot in this run (#712)
        self._ledger = StepLedger([step.step_id for step in self.saga._steps])
        self._step_keys = StepKeys(self._storage(), self.saga._saga_id)  # idempotency (#569)
        name, saga_id = self._get_saga_name(), self.saga._saga_id
        self._snapshots = Snapshots(self.saga._config, name, saga_id, self.adopted)  # replay

    def _register_compensations(self) -> None:
        """Register all compensations in the graph.

        Compensation dependencies are automatically derived from forward
        action dependencies. The compensation graph will auto-reverse them.
        """
        for step_def in self.saga._steps:
            if step_def.compensation_fn:
                self.saga._compensation_graph.register_compensation(
                    step_def.step_id,
                    step_def.compensation_fn,
                    depends_on=step_def.depends_on,  # Auto-reversed dependencies
                    compensation_type=step_def.compensation_type,
                    max_retries=capped_retries(step_def.compensation_max_retries),
                    timeout_seconds=capped_timeout(step_def.compensation_timeout_seconds),
                    retry_backoff_base=step_def.compensation_backoff_base,
                    retry_max_delay=step_def.compensation_max_delay,
                )

    async def _execute_all_levels(self) -> None:
        """Execute steps level by level, saving the progress after each level (#534).

        Under the step chart, each step's start and end are saved instead (#967).

        A resumed run (#716) leaves out the steps it passes over: completed or skipped.
        """
        passed = self._passed
        order = [
            [s for s in lv if s.step_id not in passed] for lv in self.saga.get_execution_order()
        ]
        levels = [level for level in order if level]
        for level in levels:
            await self._execute_level(level)

    def _get_saga_name(self) -> str:
        """Get the saga name from class attribute or class name."""
        return self.saga.saga_name or self.saga.__class__.__name__

    async def _notify_listeners(self, event_name: str, *args: Any) -> None:
        """Notify all listeners of an event; a slow or failing one is skipped (#633)."""
        config = getattr(self.saga, "_config", None)
        timeout = getattr(config, "listener_timeout", DEFAULT_LISTENER_TIMEOUT)
        queue = config_queue(config)  # listener_dispatch="queued": off the step's path (#851)
        await notify(Listeners(self.saga._instance_listeners, timeout, queue), event_name, *args)

    async def _execute_level(self, level: list["SagaStepDefinition"]) -> None:
        """Execute all steps in a level concurrently."""
        if not level:
            return

        # If one fails, SagaConfig.failure_strategy says what the others do (#567).
        config = getattr(self.saga, "_config", None)
        await run_level(
            [self._execute_step(step) for step in level],
            failure_strategy(getattr(config, "failure_strategy", None)),
            grace_period(getattr(config, "failure_grace_period", None)),
        )

    async def _execute_step(self, step: "SagaStepDefinition") -> None:
        """Execute a single step; ``on_exit`` runs after it, whatever the outcome (#555)."""
        if step.step_id in self._snapshots.adopted:  # a replay: the snapshot completed it
            await self._adopt(step)
            return
        try:
            await self._execute_step_body(step)
        except StepSkippedError:  # forward recovery chose SKIP: the step failed, the saga goes on
            self._failed_step = None
            self._handler_skipped.add(step.step_id)  # a resume does not run it again (#716)
        finally:
            await self._call_hook(step.on_exit, self.saga._context, step.step_id)

    def _cover_start(self, step: "SagaStepDefinition", error: BaseException) -> None:
        """A step that failed after an attempt ran is undone if its compensation says so (#968).

        Not one forward recovery skipped (``SKIP`` leaves the step without a compensation),
        nor one that never ran here, such as an idempotency key left in doubt.
        """
        covered = step.compensation_fn is not None and step.compensation_when == STARTED
        attempted = self._ledger.was_attempted(step.step_id)
        if covered and attempted and not isinstance(error, StepSkippedError):
            self.saga._compensation_graph.mark_step_executed(step.step_id)

    async def _execute_step_body(self, step: "SagaStepDefinition") -> None:
        """Execute a single step with lifecycle hooks and listeners."""
        saga_name = self._get_saga_name()

        # Notify listeners: step entering
        await self._notify_listeners("on_step_enter", saga_name, step.step_id, self.saga._context)

        # Call on_enter hook
        await self._call_hook(step.on_enter, self.saga._context, step.step_id)

        self._ledger.started(step.step_id)
        await self._chart_start(step.step_id)  # stored as executing, under the step chart
        await self._snapshot("before", step.step_id)
        # Per attempt; the config's default when the step sets none (ADR-020 caps it).
        timeout = self._step_timeout(step)
        step_started = time.monotonic()
        try:
            try:
                # Retries, timeouts and forward recovery (#570) around each keyed attempt.
                result = await self._recover_forward(step)
            except BaseException as error:
                self._ledger.finished(step.step_id, error)
                await self._chart_step(step.step_id, "fail")
                self._cover_start(step, error)
                await self._node_failed(step.step_id, error)  # its saga's outcome (#712)
                raise
            self._ledger.finished(step.step_id)
            await self._chart_step(step.step_id, "succeed")

            problem = result_problem(result, self.saga._context)
            if problem:  # the step ran: it is compensated with the others (#729)
                self.saga._compensation_graph.mark_step_executed(step.step_id)
                msg = f"step {step.step_id!r} {problem}"
                raise SagaDefinitionError(msg)

            # Merge result into context
            if isinstance(result, dict):
                self.saga._context.update(result)

            # Mark step as executed for compensation tracking
            self.saga._context[f"__{step.step_id}_completed"] = True
            self.saga._compensation_graph.mark_step_executed(step.step_id)
            await self._snapshot("after", step.step_id)

            # Handle pivot step completion - propagate taint to ancestors
            if step.pivot or step.step_id in self.saga._node_pivots:
                await self._chart_taint(self.saga._propagate_taint_from_pivot(step.step_id))
                logger.info(f"Pivot step '{step.step_id}' completed - ancestors are now tainted")

            await self._chart_saved(step.step_id)  # under the step chart (#967)

            await self._record(
                StepExecuted,
                step_name=step.step_id,
                step_result=json_safe(result),
                duration_ms=self._elapsed_ms(step_started),
            )

            # Call on_success hook
            await self._call_hook(step.on_success, self.saga._context, step.step_id, result)

            # Notify listeners: step success
            await self._notify_listeners(
                "on_step_success", saga_name, step.step_id, self.saga._context, result
            )

        except TimeoutError as e:
            # Hooks and listeners get the SagaTimeoutError, whose message says what
            # timed out (asyncio's TimeoutError has none, so logs read "Failed: x - ").
            timed_out = SagaTimeoutError(f"Step '{step.step_id}' timed out after {timeout}s")
            timed_out.__cause__ = e
            await self._record_step_failure(step.step_id, e, f"timed out after {timeout}s")
            await self._call_hook(step.on_failure, self.saga._context, step.step_id, timed_out)
            await self._notify_listeners(
                "on_step_failure", saga_name, step.step_id, self.saga._context, timed_out
            )
            raise timed_out from e
        except Exception as e:
            await self._record_step_failure(step.step_id, e)
            # Call on_failure hook
            await self._call_hook(step.on_failure, self.saga._context, step.step_id, e)
            # Notify listeners: step failure
            await self._notify_listeners(
                "on_step_failure", saga_name, step.step_id, self.saga._context, e
            )
            raise

    async def _call_hook(self, hook: Any | None, *args: Any) -> None:
        """Call a hook function, handling both sync and async hooks."""
        if hook is None:
            return

        try:
            result = hook(*args)
            # If it's a coroutine, await it
            if inspect.iscoroutine(result):
                await result
        except Exception as e:
            # Log but don't fail - hooks should not break saga execution
            logger.warning(f"Hook error (non-fatal): {e}")
