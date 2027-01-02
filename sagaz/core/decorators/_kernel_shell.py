"""The asyncio shell: ``Saga.run()`` driven by the orchestration kernel (ADR-046, #1118).

**Experimental, opt-in** (:mod:`sagaz.core.decorators._kernel_plan`). The shell feeds the
kernel ``step()`` one event at a time, at the wall clock clamped to the state's last
instant. Of each transition it first writes the ``WriteLog`` on the saga log
(:mod:`._kernel_record`), then runs the effect commands:

- ``RunStep``, ``RunCompensation`` and ``AskRecovery`` start tasks that await the user's
  functions (steps and compensations on a copy of the context, or in their region); each
  task's outcome is the next event, led by a ``HookReturned`` with what the function
  changed in its copy (#1120);
- ``ScheduleTimer`` starts a task that pauses until the timer is due; ``CancelTimer``
  cancels it;
- ``CancelStep`` and ``CancelCompensation`` cancel the task and wait until it stopped, as
  3.x does. Cancellation is advisory: an outcome that arrives anyway is stale, and the
  kernel ignores it;
- ``Notify`` calls the listeners, and ``CallHook`` the step's hook (:mod:`._kernel_ending`).

Cancelling the task that runs ``Saga.run()`` feeds the kernel ``RunCancelled``: the run
compensates where a cancellation cannot interrupt it, then raises ``CancelledError``
(#969). The run ends when the kernel's state ends (or stops for a person); the shell then
returns the context, or raises the ``SagaFailedError`` 3.x raises.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Coroutine, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, cast

from sagaz import kernel as k
from sagaz.core import _checks
from sagaz.core._cancellation import uninterrupted
from sagaz.core.decorators._idempotency import StepKeys
from sagaz.core.decorators._kernel_chart import mirror_chart
from sagaz.core.decorators._kernel_effects import (
    Events,
    Outcomes,
    ask_recovery,
    run_compensation,
    run_step,
)
from sagaz.core.decorators._kernel_ending import _ShellEndingMixin
from sagaz.core.decorators._kernel_plan import build_plan
from sagaz.core.decorators._kernel_record import ShellLog
from sagaz.core.decorators._loop import alarm, new_run_id, pause, spawn, wait, wall_now
from sagaz.core.decorators._run_lease import (
    DEFAULT_RUN_LEASE,
    RunLease,
    uninterrupted_give_back,
)
from sagaz.core.decorators._snapshots import Snapshots
from sagaz.core.events import json_safe
from sagaz.core.exceptions import SagaDefinitionError, SagaFailedError, SagaPersistenceError
from sagaz.core.retry import count_retry
from sagaz.kernel._canonical import thaw

if TYPE_CHECKING:
    from sagaz.core.decorators._execution import ExecutionEngine

#: Kernel statuses in which the run goes on.
_OPEN = frozenset({"executing", "compensating"})
#: The first commands of a failed run's end: the ``failed`` replay snapshot precedes them.
_ENDING = frozenset({"on_compensation_start", "on_saga_failed"})
#: The phase of a refused write that holds a step's ``StepExecuted`` (its first event).
_EXECUTED = "record StepExecuted"


class KernelShell(_ShellEndingMixin):
    """Runs one saga run of *engine*'s saga on the kernel."""

    def __init__(self, engine: ExecutionEngine) -> None:
        self.engine, self.saga = engine, engine.saga
        self.outcomes = Outcomes()
        self._tasks: dict[asyncio.Task[Events | None], str] = {}
        self._by_key: dict[str, asyncio.Task[Events | None]] = {}
        self._deadline_passed = False
        self._cancelled = False
        self._failure: SagaFailedError | None = None
        self._before: set[str] = set()  # steps whose ``before`` replay snapshot was taken

    async def run(self, initial_context: dict[str, Any], saga_id: str | None) -> dict[str, Any]:
        saga, engine = self.saga, self.engine
        if saga_id is not None:
            _checks.text("saga_id", saga_id)
        saga._saga_id = saga_id or initial_context.get("saga_id") or new_run_id()
        saga._context = {**initial_context, "saga_id": saga._saga_id}
        saga._node_pivots = set()
        saga._state_chart = None  # the step chart's, once the kernel writes one (#1121)
        if not saga._steps:
            msg = (
                f"{engine._get_saga_name()!r} has no steps: declare one with @action or add_step()"
            )
            raise SagaDefinitionError(msg)
        saga.get_execution_order()  # unknown dependencies and cycles, before anything runs
        engine._check_regions()  # a region no coordinator serves, before anything runs
        self.keys = StepKeys(engine._storage(), saga._saga_id)  # idempotency keys (#569)
        engine._snapshots = Snapshots(saga._config, engine._get_saga_name(), saga._saga_id)
        self.log = ShellLog(saga, engine._log_store())
        await engine._persist_new()  # a saga_id already taken is refused (#535)
        await self.log.open(engine.allow_rerun)
        self.plan = build_plan(engine, self.log.id_owner)
        self.state = replace(k.empty_state(), next_id=self.log.minted)  # a rerun's ids go on
        lease = self._lease()
        try:
            try:
                await self._apply(k.Start(saga._saga_id, json_safe(saga._context)))
                # Taken once the start is written, as 3.x does: the first transition
                # builds the step chart, which could outlast a short lease (#971).
                await lease.take()  # a RecoveryWorker leaves the run alone while it lives
                await self._drive()
            except asyncio.CancelledError:  # compensate, then raise it (#969)
                self._cancelled = True
                await uninterrupted(self._wind_down())
                raise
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

    async def _drive(self) -> None:
        while self.state.status in _OPEN:
            await self._next()

    async def _wind_down(self) -> None:
        await self._apply(k.RunCancelled())
        await self._drive()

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
        if not await self._write(event, write, state):
            return
        self.state = state
        self._mirror(before, event)
        if isinstance(event, k.StepSucceeded) and self._took(before, event):
            await self.engine._snapshot("after", event.step)
        await self._release_keys(before)
        await self._effects(before, effects)

    async def _write(self, event: k.KernelEvent, write: k.WriteLog, state: k.KernelState) -> bool:
        """Write the transition's rows; False when the log refused a step's record."""
        try:
            await self.log.write(write.log_write, cast("dict[str, object]", thaw(state.context)))
        except SagaPersistenceError as refused:
            if not (isinstance(event, k.StepSucceeded) and refused.phase.startswith(_EXECUTED)):
                raise
            await self._unrecorded_step(event, refused)
            return False
        if "configuration" in write.log_write:
            await mirror_chart(self.saga, cast("Sequence[str]", write.log_write["configuration"]))
        return True

    async def _effects(self, before: k.KernelState, effects: list[k.Command]) -> None:
        """Run the commands; a failed run's ``failed`` replay snapshot precedes its end."""
        status = self.state.status
        ending = before.status == "executing" and status not in ("executing", "completed")
        for command in effects:
            if ending and _ends(command):
                ending = False
                await self._snapshot_failed()
            await self._execute(command)
        if ending:
            await self._snapshot_failed()

    async def _unrecorded_step(self, event: k.StepSucceeded, refused: Exception) -> None:
        """The log refused a step's ``StepExecuted``: the step failed, and is undone (#688).

        As in 3.x, its result is in the context already, and it is compensated.
        """
        step, attempt = event.step, event.attempt
        result = self.outcomes.results.get((step, attempt))
        if isinstance(result, dict) and result:
            self.saga._context.update(result)
            await self._apply(k.HookReturned("action", step, json_safe(result)))
        self.outcomes.errors[(step, attempt)] = refused
        error, message = type(refused).__name__, str(refused)
        await self._apply(k.StepFailed(step, attempt, error, message, True, returned=True))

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

    def _took(self, before: k.KernelState, event: k.StepSucceeded) -> bool:
        """Whether the kernel took *event*: not stale."""
        current, previous = self.state.steps.get(event.step), before.steps.get(event.step)
        took = previous is not None and previous.status == "executing"
        return took and current is not None and current.status == "completed"

    def _mirror_success(self, before: k.KernelState, event: k.StepSucceeded) -> None:
        if not self._took(before, event):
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

    async def _release_keys(self, before: k.KernelState) -> None:
        """A step that failed for good did not take effect: free its key (#569)."""
        for name, current in self.state.steps.items():
            old = before.steps.get(name)
            failed = current.status in ("failed", "asking") and not current.returned
            if failed and (old is None or old.status != current.status):
                await self.keys.release(name)

    # -- replay snapshots (#544) -------------------------------------------------------------

    async def _snapshot_failed(self) -> None:
        failure = self.state.failure
        await self.engine._snapshot("failed", failure.step if failure else "")

    # -- commands --------------------------------------------------------------------------

    async def _execute(self, command: k.Command) -> None:
        if isinstance(command, k.RunStep | k.RunCompensation | k.AskRecovery):
            await self._run_work(command)
        elif isinstance(command, k.ScheduleTimer):
            self._schedule(command)
        elif isinstance(command, k.CancelTimer):
            self._cancel(f"timer:{command.key}")
        elif isinstance(command, k.CancelStep | k.CancelCompensation):
            await self._cancel_work(command)
        elif isinstance(command, k.Notify):
            if command.listener_event == "on_saga_complete":
                await self.engine._snapshot("completed")
            await self._notify(command)
        elif isinstance(command, k.CallHook):
            await self._call_hook(command)

    async def _run_work(self, command: k.RunStep | k.RunCompensation | k.AskRecovery) -> None:
        engine, outcomes, keys, step = self.engine, self.outcomes, self.keys, command.step
        if isinstance(command, k.RunCompensation):
            coroutine = run_compensation(engine, outcomes, keys, step, command.attempt)
            self._start(f"compensation:{step}", coroutine)
            return
        if isinstance(command, k.AskRecovery):
            self._start(f"step:{step}", ask_recovery(engine, outcomes, step, command.error))
            return
        if step not in self._before:
            self._before.add(step)
            await engine._snapshot("before", step)
        self._start(f"step:{step}", run_step(engine, outcomes, keys, step, command.attempt))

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


def _ends(command: k.Command) -> bool:
    """Whether *command* starts a failed run's end: compensation, or the failure's listeners."""
    if isinstance(command, k.Notify):
        return command.listener_event in _ENDING
    if isinstance(command, k.CallHook):
        return command.hook == "on_compensate"
    return isinstance(command, k.RunCompensation)


async def _timer(key: str, delay: float) -> Events:
    """A timer: a backoff wait sleeps, as 3.x's does; a timeout or a deadline does not."""
    if key.startswith(("retry:", "compensation-retry:")):
        await pause(delay)
    else:
        await alarm(delay)
    return (k.TimerFired(key),)
