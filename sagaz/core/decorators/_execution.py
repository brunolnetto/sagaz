"""Saga execution engine and compensation orchestration.

Handles running saga steps, managing lifecycle hooks, and executing
compensations on failure.
"""

import asyncio
import inspect
import time
import uuid
from typing import TYPE_CHECKING, Any

from sagaz.core import _checks
from sagaz.core.decorators._attempts import _StepAttemptsMixin
from sagaz.core.decorators._context import public_context, result_problem
from sagaz.core.decorators._deadline import within
from sagaz.core.decorators._durability import _DurabilityMixin
from sagaz.core.decorators._event_sourcing import _EventSourcingMixin
from sagaz.core.decorators._forward import StepSkippedError, _ForwardRecoveryMixin
from sagaz.core.decorators._idempotency import StepKeys
from sagaz.core.decorators._parallel import failure_strategy, grace_period, run_level
from sagaz.core.decorators._regions import _RegionRoutingMixin
from sagaz.core.decorators._snapshots import Snapshots, _EngineSnapshotMixin
from sagaz.core.decorators._step_chart import _EngineStepChartMixin
from sagaz.core.decorators._step_ledger import StepLedger
from sagaz.core.events import (
    CompensationStarted,
    SagaCompleted,
    SagaStarted,
    StepCompensated,
    StepCompensationFailed,
    StepExecuted,
    json_safe,
)
from sagaz.core.exceptions import SagaDefinitionError, SagaFailedError, SagaTimeoutError
from sagaz.core.listeners._notify import DEFAULT_LISTENER_TIMEOUT, Listeners, notify
from sagaz.core.logger import get_logger
from sagaz.core.tenant import capped_retries, capped_timeout
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition

logger = get_logger(__name__)


class ExecutionEngine(
    _EventSourcingMixin,
    _RegionRoutingMixin,
    _EngineStepChartMixin,
    _EngineSnapshotMixin,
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
        await self._chart_open()  # the phase 3 step chart, when the saga uses one
        await self._open_recorder(name)
        await self._record(SagaStarted, initial_context=json_safe(self.saga._context))
        # Refuses a saga_id that already exists, before any step runs (#535).
        await self._persist_new()

        try:
            await self._notify_listeners(
                "on_saga_start", name, self.saga._saga_id, self.saga._context
            )
            await within(self.deadline, name, self._execute_all_levels)
        except Exception as e:
            await self._record_after_failure(
                CompensationStarted,
                failed_step=self._failed_step or "",
                error_type=type(e).__name__,
                error_message=str(e),
            )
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
            await self._persist_outcome(self._failure_status(), e)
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
        await self._persist(SagaStatus.COMPLETED)
        return public_context(self.saga._context)

    def _initialize_run(self, initial_context: dict[str, Any], saga_id: str | None) -> None:
        if saga_id is not None:  # "" would get a new id: the caller expects this one (#729)
            _checks.text("saga_id", saga_id)
        """Initialize saga run state."""
        self.saga._saga_id = saga_id or initial_context.get("saga_id") or str(uuid.uuid4())
        self.saga._context = initial_context.copy()
        self.saga._context["saga_id"] = self.saga._saga_id
        self.saga._compensation_graph.reset_execution()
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
                )

    async def _execute_all_levels(self) -> None:
        """Execute steps level by level, saving the progress after each level (#534)."""
        levels = self.saga.get_execution_order()
        for index, level in enumerate(levels):
            await self._execute_level(level)
            if index < len(levels) - 1:  # the last level's state is saved as COMPLETED
                await self._persist(SagaStatus.EXECUTING, "progress")

    def _get_saga_name(self) -> str:
        """Get the saga name from class attribute or class name."""
        return self.saga.saga_name or self.saga.__class__.__name__

    async def _notify_listeners(self, event_name: str, *args: Any) -> None:
        """Notify all listeners of an event; a slow or failing one is skipped (#633)."""
        config = getattr(self.saga, "_config", None)
        timeout = getattr(config, "listener_timeout", DEFAULT_LISTENER_TIMEOUT)
        await notify(Listeners(self.saga._instance_listeners, timeout), event_name, *args)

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
        finally:
            await self._call_hook(step.on_exit, self.saga._context, step.step_id)

    async def _execute_step_body(self, step: "SagaStepDefinition") -> None:
        """Execute a single step with lifecycle hooks and listeners."""
        saga_name = self._get_saga_name()

        # Notify listeners: step entering
        await self._notify_listeners("on_step_enter", saga_name, step.step_id, self.saga._context)

        # Call on_enter hook
        await self._call_hook(step.on_enter, self.saga._context, step.step_id)

        self._ledger.started(step.step_id)
        await self._chart_step(step.step_id, "start")
        await self._snapshot("before", step.step_id)
        # Per attempt; the config's default when the step sets none (ADR-020 caps it).
        timeout = self._step_timeout(step)
        step_started = time.monotonic()
        try:
            try:
                result = await self._step_keys.run(  # once per idempotency key (#569)
                    step.step_id,
                    step.idempotency_key,
                    self.saga._context,
                    lambda: self._recover_forward(step),  # retries, timeouts, recovery (#570)
                )
            except BaseException as error:
                self._ledger.finished(step.step_id, error)
                await self._chart_step(step.step_id, "fail")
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
            if step.pivot:
                await self._chart_taint(self.saga._propagate_taint_from_pivot(step.step_id))
                logger.info(f"Pivot step '{step.step_id}' completed - ancestors are now tainted")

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

    async def _compensate(self) -> None:
        """Execute compensations in dependency order, respecting pivot boundaries.

        v1.3.0: Compensation stops at pivot boundaries. Tainted steps (ancestors
        of completed pivots) are skipped, as are pivot steps themselves.
        """
        comp_levels = self.saga._compensation_graph.get_compensation_order()

        # Track how many steps we skip due to taint
        skipped_count = 0

        for level in comp_levels:
            compensable_steps = [step_id for step_id in level if self._compensable(step_id)]
            skipped_count += len(level) - len(compensable_steps)

            if compensable_steps:
                tasks = [self._execute_compensation(step_id) for step_id in compensable_steps]
                # Execute compensations in parallel, don't fail on individual errors
                await asyncio.gather(*tasks, return_exceptions=True)

        if skipped_count > 0:
            logger.info(f"Pivot-aware compensation: skipped {skipped_count} tainted/pivot steps")

    async def _execute_compensation(self, step_id: str) -> None:
        """Execute a single compensation with lifecycle hook and listeners."""
        node = self.saga._compensation_graph.get_compensation_info(step_id)
        if not node:
            return

        if not self._compensable(step_id):  # taint may have changed since the level was built
            return

        saga_name = self._get_saga_name()

        # Get the on_compensate hook from the step definition
        step = self.saga._step_registry.get(step_id)
        on_compensate = step.on_compensate if step else None

        try:
            # Notify listeners: compensation starting
            await self._notify_listeners(
                "on_compensation_start", saga_name, step_id, self.saga._context
            )

            # Call on_compensate hook before compensation
            await self._call_hook(on_compensate, self.saga._context, step_id)

            await self._chart_compensating(step_id)
            await self._attempt_compensation(step_id, node)  # retries, backoff (#550)
            self.saga._context[f"__{step_id}_compensated"] = True
            await self._step_keys.compensated(step_id)
            self._ledger.compensated(step_id)
            await self._chart_step(step_id, "compensated")
            await self._checkpoint()
            await self._record_after_failure(StepCompensated, step_name=step_id)

            # Notify listeners: compensation complete
            await self._notify_listeners(
                "on_compensation_complete", saga_name, step_id, self.saga._context
            )
        except Exception as e:
            # Log but don't fail - we want all compensations to attempt
            self.saga._context[f"__{step_id}_compensation_error"] = str(e)
            self._compensation_failed = True
            self._compensation_errors[step_id] = e
            await self._chart_compensation_failed(step_id)
            await self._notify_listeners(
                "on_compensation_failed", saga_name, step_id, self.saga._context, e
            )
            await self._record_after_failure(
                StepCompensationFailed,
                step_name=step_id,
                error_type=type(e).__name__,
                error_message=str(e) or type(e).__name__,
            )
