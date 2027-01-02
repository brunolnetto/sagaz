"""The listeners of a run on the asyncio shell, and how it ends (ADR-046, #1118).

``Notify`` commands call the listeners with the live context, results and errors, as the
3.x engine calls them. The run returns the public context, or raises the
``SagaFailedError`` 3.x raises: its cause is the deadline's ``SagaTimeoutError``, the
cancellation's ``SagaCancelledError`` (the listeners get it; ``run()`` raises
``CancelledError``, #969) or the error of the level's first failed step.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sagaz import kernel as k
from sagaz.core.decorators._context import public_context
from sagaz.core.decorators._kernel_effects import Outcomes, hook_args, step_error
from sagaz.core.decorators._on_copy import run_hook
from sagaz.core.events import json_safe
from sagaz.core.exceptions import SagaCancelledError, SagaFailedError, SagaTimeoutError
from sagaz.core.types import SagaStatus
from sagaz.kernel._graph import forward_levels

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.decorators._execution import ExecutionEngine
    from sagaz.core.decorators._kernel_record import ShellLog


class _ShellEndingMixin:
    """Listener calls, hooks and the run's end, for :class:`KernelShell`."""

    engine: ExecutionEngine
    saga: Saga
    plan: k.SagaPlan
    state: k.KernelState
    outcomes: Outcomes
    log: ShellLog
    _deadline_passed: bool
    _cancelled: bool
    _failure: SagaFailedError | None

    if TYPE_CHECKING:

        async def _apply(self, event: k.KernelEvent) -> None: ...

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
        """The run's error: the deadline's, the cancellation's, or the first failed step's."""
        failure = self.state.failure
        message = "" if failure is None else failure.message
        if self._deadline_passed:
            timed_out = SagaTimeoutError(message)
            timed_out.__cause__ = TimeoutError()
            return timed_out
        cancelled = failure is not None and failure.error_type == SagaCancelledError.__name__
        if self._cancelled and cancelled:
            return SagaCancelledError(message)
        levels = forward_levels(self.plan)
        for name in levels[min(self.state.level, len(levels) - 1)]:
            current = self.state.steps.get(name)  # failed for good; maybe compensated since
            if current is not None and current.failure and current.status != "skipped":
                return step_error(self.outcomes, current, name, self._timeout(name))
        return RuntimeError(message)

    def _failed(self) -> SagaFailedError:
        if self._failure is None:
            error, failure, errors = self._saga_error(), self.state.failure, self._errors()
            self._failure = SagaFailedError(
                self.saga._saga_id,
                self.engine._get_saga_name(),
                SagaStatus(self.state.status),
                (failure.step or None) if failure else None,
                error,
                errors,
            )
            self._failure.__cause__ = error
            for unrecorded in self.log.unrecorded:  # refused while failing (#688)
                self._failure.add_note(f"sagaz: {unrecorded}")
        return self._failure

    def _errors(self) -> dict[str, BaseException]:
        """``SagaFailedError.compensation_errors``: failed compensations, failed nested sagas."""
        errors = {
            n: e
            for n, e in self.outcomes.compensation_errors.items()
            if self.state.steps[n].status == "compensation_failed"
        }
        for name, current in self.state.steps.items():
            live = self.outcomes.errors.get((name, current.attempt))
            if current.status == "failed" and live is not None and _is_failed_node(live):
                errors[name] = live
        return errors

    def _end(self) -> dict[str, Any]:
        if self.state.status == "completed":
            return public_context(self.saga._context)
        failure = self._failed()
        raise failure from failure.__cause__


def _is_failed_node(error: BaseException | None) -> bool:
    from sagaz.core.nesting import NodeFailedError

    return isinstance(error, NodeFailedError) and error.outcome.status is SagaStatus.FAILED
