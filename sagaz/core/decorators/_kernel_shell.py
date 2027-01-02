"""The asyncio shell: ``Saga.run()`` driven by the orchestration kernel (ADR-046, #1118).

**Experimental, opt-in** (:mod:`sagaz.core.decorators._kernel_plan`). The shell feeds the
kernel ``step()`` one event at a time, at the wall clock clamped to the state's last
instant. Of each transition it first writes the ``WriteLog`` on the saga log, then runs the
effect commands:

- ``RunStep``, ``RunCompensation`` and ``AskRecovery`` start tasks that await the user's
  functions (steps and compensations on a copy of the context); each task's outcome is the
  next event, led by a ``HookReturned`` with what the function changed in its copy (#1120);
- ``ScheduleTimer`` starts a task that pauses until the timer is due; ``CancelTimer``
  cancels it;
- ``CancelStep`` and ``CancelCompensation`` cancel the task and wait until it stopped, as
  3.x does. Cancellation is advisory: an outcome that arrives anyway is stale, and the
  kernel ignores it;
- ``Notify`` calls the listeners, with the live context and errors;
- ``CallHook`` calls the step's hook on a copy of the context, and applies what it changed
  or returned as ``HookReturned`` before the next command runs.

The run ends when the kernel's state ends (or stops for a person); the shell then returns
the context, or raises the ``SagaFailedError`` 3.x raises.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine, Sequence
from typing import TYPE_CHECKING, Any, cast

from sagaz import kernel as k
from sagaz.core import _checks
from sagaz.core.decorators._context import public_context
from sagaz.core.decorators._kernel_chart import mirror_chart
from sagaz.core.decorators._kernel_effects import (
    Events,
    Outcomes,
    ask_recovery,
    hook_args,
    run_compensation,
    run_step,
    step_error,
)
from sagaz.core.decorators._kernel_log import to_log_write
from sagaz.core.decorators._kernel_plan import build_plan
from sagaz.core.decorators._loop import alarm, new_run_id, pause, spawn, wait, wall_now
from sagaz.core.decorators._on_copy import run_hook
from sagaz.core.decorators._run_lease import (
    DEFAULT_RUN_LEASE,
    RunLease,
    uninterrupted_give_back,
)
from sagaz.core.events import json_safe
from sagaz.core.exceptions import (
    SagaDefinitionError,
    SagaFailedError,
    SagaPersistenceError,
    SagaTimeoutError,
)
from sagaz.core.logger import get_logger
from sagaz.core.retry import count_retry
from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.event_store import SagaSnapshot
from sagaz.core.storage.event_store._summary import build_projection
from sagaz.core.storage.event_store.recorder import event_sourcing_settings, recording_required
from sagaz.core.types import SagaStatus
from sagaz.kernel._graph import forward_levels

if TYPE_CHECKING:
    from sagaz.core.decorators._execution import ExecutionEngine
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

logger = get_logger("sagaz.core.decorators")

#: Kernel statuses in which the run goes on.
_OPEN = frozenset({"executing", "compensating"})


class KernelShell:
    """Runs one saga run of *engine*'s saga on the kernel."""

    def __init__(self, engine: ExecutionEngine) -> None:
        self.engine, self.saga = engine, engine.saga
        self.outcomes = Outcomes()
        self._tasks: dict[asyncio.Task[Events | None], str] = {}
        self._by_key: dict[str, asyncio.Task[Events | None]] = {}
        self._deadline_passed = False
        self._failure: SagaFailedError | None = None
        self._store: SagaLogEventStore | None = None
        self._recorded = 0

    async def run(self, initial_context: dict[str, Any], saga_id: str | None) -> dict[str, Any]:
        saga = self.saga
        if saga_id is not None:
            _checks.text("saga_id", saga_id)
        saga._saga_id = saga_id or initial_context.get("saga_id") or new_run_id()
        saga._context = {**initial_context, "saga_id": saga._saga_id}
        saga._node_pivots = set()
        saga._state_chart = None  # the step chart's, once the kernel writes one (#1121)
        if not saga._steps:
            msg = f"{self.engine._get_saga_name()!r} has no steps: declare one with @action or add_step()"
            raise SagaDefinitionError(msg)
        saga.get_execution_order()  # unknown dependencies and cycles, before anything runs
        self._store = self.engine._log_store()
        await self.engine._persist_new()  # a saga_id already taken is refused (#535)
        participant = self._store.participant if self._store else "orchestrator"
        self.plan = build_plan(self.engine, participant)
        self.state = k.empty_state()
        lease = self._lease()
        await lease.take()  # a RecoveryWorker leaves the run alone while it lives (#971)
        try:
            await self._apply(k.Start(saga._saga_id, json_safe(saga._context)))
            while self.state.status in _OPEN:
                await self._next()
        finally:
            await self._stop_all()
            await uninterrupted_give_back(lease)
        return self._end()

    def _lease(self) -> RunLease:
        config = self.saga._config
        seconds = config.run_lease if config else None
        if not isinstance(seconds, int | float) or seconds <= 0:
            seconds = DEFAULT_RUN_LEASE
        return RunLease(self.engine._storage(), self.saga._saga_id, float(seconds))

    # -- the loop --------------------------------------------------------------------------

    async def _next(self) -> None:
        if not self._tasks:
            msg = f"the kernel waits for nothing in {self.state.status}"
            raise RuntimeError(msg)
        done, _ = await wait(self._tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in [t for t in self._tasks if t in done]:  # the order the tasks started in
            self._forget(task)
            for event in () if task.cancelled() else task.result() or ():
                await self._apply(event)

    async def _apply(self, event: k.KernelEvent) -> None:
        now = max(wall_now(), self.state.last_now)
        if isinstance(event, k.TimerFired) and event.key == "deadline":
            self._deadline_passed = event.key in self.state.timers
        before = self.state
        state, commands = k.step(self.plan, before, event, now)
        write, *effects = commands
        assert isinstance(write, k.WriteLog)
        await self._write(write)
        if "configuration" in write.log_write:
            await mirror_chart(self.saga, cast("Sequence[str]", write.log_write["configuration"]))
        self.state = state
        self._mirror(before, event)
        for command in effects:
            await self._execute(command)

    def _mirror(self, before: k.KernelState, event: k.KernelEvent) -> None:
        """Keep the live saga as 3.x keeps it: results, markers, reached pivots and taint."""
        saga = self.saga
        for name, current in self.state.steps.items():
            if current.pivot:
                saga._completed_pivots.add(name)
                saga._pivot_reached = True
            if current.tainted:
                saga._tainted_steps.add(name)
        if isinstance(event, k.StepSucceeded):
            self._mirror_success(before, event)
        elif isinstance(event, k.CompensationSucceeded | k.CompensationFailed | k.TimerFired):
            self._mirror_compensations(before)

    def _mirror_success(self, before: k.KernelState, event: k.StepSucceeded) -> None:
        current, previous = self.state.steps.get(event.step), before.steps.get(event.step)
        took = previous is not None and previous.status == "executing"
        if not (took and current is not None and current.status == "completed"):
            return  # stale: the kernel ignored it
        result = self.outcomes.results.get((event.step, event.attempt))
        if isinstance(result, dict):
            self.saga._context.update(result)
        self.saga._context[f"__{event.step}_completed"] = True

    def _mirror_compensations(self, before: k.KernelState) -> None:
        context = self.saga._context
        for name, current in self.state.steps.items():
            old = before.steps.get(name)
            if old is None or old.status == current.status:
                continue
            if current.status == "compensated":
                context[f"__{name}_compensated"] = True
            elif current.status == "compensation_failed":
                error = self.outcomes.compensation_errors.get(name, TimeoutError())
                context[f"__{name}_compensation_error"] = str(error)

    async def _write(self, write: k.WriteLog) -> None:
        if not write.log_write or self._store is None:
            return
        batch = to_log_write(
            write.log_write, self.saga._saga_id, self._store.participant, write_tenant()
        )
        try:
            await self._store.log.write(batch)
        except Exception as error:
            if not recording_required(self._store, self.saga._config):
                logger.warning(f"Could not record saga {self.saga._saga_id}: {error}")
                return
            written = [e.event_type for e in batch.events if e.event_type != k.RECORD]
            kinds = ", ".join(written) or "a transition"
            raise SagaPersistenceError(self.saga._saga_id, f"record {kinds}", error) from error
        await self._snapshot_past(sum(e.event_type != k.RECORD for e in batch.events))

    async def _snapshot_past(self, written: int) -> None:
        """Snapshot the run's summary at each ``snapshot_threshold``-th event, as 3.x's recorder."""
        settings, before = event_sourcing_settings(self.saga), self._recorded
        self._recorded += written
        if self._store is None or settings is None:
            return
        threshold = settings[1]
        if self._recorded // threshold == before // threshold:
            return
        at = self._recorded // threshold * threshold  # the last multiple this write crossed
        try:
            stream = await self._store.load_stream(self.saga._saga_id)
            events = [e for e in stream if e.event_type != k.RECORD]  # 3.x's events only
            projection = build_projection(self.saga._saga_id, events[:at])
            state = projection.to_dict()
            snapshot = SagaSnapshot(
                self.saga._saga_id, projection.last_sequence, state, write_tenant()
            )
            await self._store.save_snapshot(snapshot)
        except Exception as error:
            logger.warning(f"Could not snapshot saga {self.saga._saga_id}: {error}")

    # -- commands --------------------------------------------------------------------------

    async def _execute(self, command: k.Command) -> None:
        saga, outcomes = self.saga, self.outcomes
        if isinstance(command, k.RunStep):
            self._start(
                f"step:{command.step}", run_step(saga, outcomes, command.step, command.attempt)
            )
        elif isinstance(command, k.RunCompensation):
            coroutine = run_compensation(saga, outcomes, command.step, command.attempt)
            self._start(f"compensation:{command.step}", coroutine)
        elif isinstance(command, k.AskRecovery):
            coroutine = ask_recovery(self.engine, outcomes, command.step, command.error)
            self._start(f"step:{command.step}", coroutine)
        elif isinstance(command, k.ScheduleTimer):
            self._schedule(command)
        elif isinstance(command, k.CancelTimer):
            self._cancel(f"timer:{command.key}")
        elif isinstance(command, k.CancelStep | k.CancelCompensation):
            await self._cancel_work(command)
        elif isinstance(command, k.Notify):
            await self._notify(command)
        elif isinstance(command, k.CallHook):
            await self._call_hook(command)

    def _schedule(self, command: k.ScheduleTimer) -> None:
        delay = max((command.due_at - self.state.last_now).total_seconds(), 0.0)
        kind, _, rest = command.key.partition(":")
        if kind == "retry":
            count_retry(self.engine._get_saga_name(), rest.rpartition(":")[0])
        self._start(f"timer:{command.key}", _timer(command.key, delay))

    def _start(self, key: str, coroutine: Coroutine[Any, Any, Events | None]) -> None:
        task = spawn(coroutine)
        self._tasks[task] = key
        self._by_key[key] = task

    def _forget(self, task: asyncio.Task[Events | None]) -> None:
        key = self._tasks.pop(task, None)
        if key is not None and self._by_key.get(key) is task:
            del self._by_key[key]

    def _cancel(self, key: str) -> asyncio.Task[Events | None] | None:
        task = self._by_key.get(key)
        if task is not None:
            self._forget(task)
            task.cancel()
        return task

    async def _cancel_work(self, command: k.CancelStep | k.CancelCompensation) -> None:
        """Cancel a step or a compensation and wait until it stopped, as 3.x does."""
        compensation = isinstance(command, k.CancelCompensation)
        if compensation:
            self.outcomes.compensation_errors[command.step] = TimeoutError()
        task = self._cancel(f"{'compensation' if compensation else 'step'}:{command.step}")
        if task is None:
            return
        with contextlib.suppress(asyncio.CancelledError):
            for late in await task or ():  # finished anyway: stale, the kernel ignores it
                await self._apply(late)

    async def _stop_all(self) -> None:
        for task in list(self._tasks):
            self._forget(task)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    # -- listeners and the end -----------------------------------------------------------

    async def _notify(self, command: k.Notify) -> None:
        name, saga_id, context = (
            self.engine._get_saga_name(),
            self.saga._saga_id,
            self.saga._context,
        )
        event, step = command.listener_event, command.step
        if step is None:
            extra = [self._failed()] if event == "on_saga_failed" else []
            await self.engine._notify_listeners(event, name, saga_id, context, *extra)
            return
        args: list[object] = [name, step, context]
        if event == "on_step_success":
            current = self.state.steps[step]
            args.append(self.outcomes.results.get((step, current.attempt)))
        elif event == "on_step_failure":
            args.append(
                step_error(self.outcomes, self.state.steps[step], step, self._timeout(step))
            )
        elif event == "on_compensation_failed":
            args.append(self.outcomes.compensation_errors.get(step, TimeoutError()))
        await self.engine._notify_listeners(event, *args)

    async def _call_hook(self, command: k.CallHook) -> None:
        """Run the hook on a copy; what it changed or returned goes to the kernel (#1120)."""
        step, hook = command.step, command.hook
        assert step is not None
        current = self.state.steps[step]
        args = hook_args(self.outcomes, hook, step, current, self._timeout(step))
        fn = getattr(self.saga._step_registry[step], hook)
        update = await run_hook(fn, self.saga._context, step, *args)
        if update:
            self.saga._context.update(update)
            await self._apply(k.HookReturned(hook, step, json_safe(update)))

    def _timeout(self, step: str) -> str:
        spec = next(s for s in self.plan.steps if s.id == step)
        return str(spec.timeout.total_seconds()) if spec.timeout is not None else ""

    def _saga_error(self) -> Exception:
        """The error the run fails with: the deadline's, or the level's first failed step's."""
        failure = self.state.failure
        message = "" if failure is None else failure.message
        if self._deadline_passed:
            timed_out = SagaTimeoutError(message)
            timed_out.__cause__ = TimeoutError()
            return timed_out
        levels = forward_levels(self.plan)
        for name in levels[min(self.state.level, len(levels) - 1)]:
            current = self.state.steps.get(name)  # failed for good; maybe compensated since
            if current is not None and current.failure and current.status != "skipped":
                return step_error(self.outcomes, current, name, self._timeout(name))
        return RuntimeError(message)

    def _failed(self) -> SagaFailedError:
        if self._failure is None:
            error, failure = self._saga_error(), self.state.failure
            errors = dict(self.outcomes.compensation_errors)
            errors = {
                n: e
                for n, e in errors.items()
                if self.state.steps[n].status == "compensation_failed"
            }
            for name, current in self.state.steps.items():
                live = self.outcomes.errors.get((name, current.attempt))
                if current.status == "failed" and live is not None and _is_failed_node(live):
                    errors[name] = live
            self._failure = SagaFailedError(
                self.saga._saga_id,
                self.engine._get_saga_name(),
                SagaStatus(self.state.status),
                (failure.step or None) if failure else None,
                error,
                errors,
            )
            self._failure.__cause__ = error
        return self._failure

    def _end(self) -> dict[str, Any]:
        if self.state.status == "completed":
            return public_context(self.saga._context)
        failure = self._failed()
        raise failure from failure.__cause__


def _is_failed_node(error: BaseException | None) -> bool:
    from sagaz.core.nesting import NodeFailedError

    return isinstance(error, NodeFailedError) and error.outcome.status is SagaStatus.FAILED


async def _timer(key: str, delay: float) -> Events:
    """A timer: a backoff wait sleeps, as 3.x's does; a timeout or a deadline does not."""
    if key.startswith(("retry:", "compensation-retry:")):
        await pause(delay)
    else:
        await alarm(delay)
    return (k.TimerFired(key),)
