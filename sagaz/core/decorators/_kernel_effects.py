"""What the asyncio shell runs for the kernel's commands (ADR-046 section 2, #1118).

A step, a compensation and a forward recovery handler run as tasks; each returns the
kernel events of its outcome, and keeps the live value the event stands for (the result,
the exception) for the listeners and the error ``Saga.run()`` raises. Errors are
classified here, on the live exception, as section 2 says: the kernel only reads
``permanent``, ``retry_after`` and the nested saga's outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

from sagaz import kernel as k
from sagaz.core.decorators._context import result_problem
from sagaz.core.decorators._forward import StepSkippedError
from sagaz.core.decorators._on_copy import ContextCopy
from sagaz.core.events import json_safe
from sagaz.core.exceptions import SagaDefinitionError, SagaTimeoutError
from sagaz.core.retry import DEFAULT_POLICY
from sagaz.core.types import SagaStatus
from sagaz.kernel import retry_after

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition
    from sagaz.core.decorators._execution import ExecutionEngine


#: What a task returns: its outcome, led by a ``HookReturned`` when it changed the context.
Events = tuple[k.KernelEvent, ...]


def _merged(saga: Saga, work: ContextCopy, hook: str, name: str, outcome: k.KernelEvent) -> Events:
    """Merge what *name*'s function changed in its copy; the events that report it (#1120)."""
    changes = work.changes()
    if not changes:
        return (outcome,)
    saga._context.update(changes)
    return k.HookReturned(hook, name, json_safe(changes)), outcome


@dataclass
class Outcomes:
    """The live values behind the kernel's events, by step and attempt."""

    results: dict[tuple[str, int], object] = field(default_factory=dict)
    errors: dict[tuple[str, int], BaseException] = field(default_factory=dict)
    compensation_errors: dict[str, BaseException] = field(default_factory=dict)


def _node_status(error: BaseException) -> str | None:
    """A nested saga's status, when *error* says its saga stopped or failed (#712)."""
    from sagaz.core.nesting import NodeFailedError, NodeStoppedError

    if isinstance(error, NodeStoppedError):
        return SagaStatus.FORWARD_RECOVERY.value
    if isinstance(error, NodeFailedError) and error.outcome.status is SagaStatus.FAILED:
        return SagaStatus.FAILED.value
    return None


def failed(saga: Saga, step: SagaStepDefinition, attempt: int, error: Exception) -> k.StepFailed:
    """The kernel event of *error*, classified by the step's retry policy (#973)."""
    policy = step.retry or DEFAULT_POLICY
    after = retry_after(error)
    return k.StepFailed(
        step.step_id,
        attempt,
        type(error).__name__,
        str(error),
        policy.is_permanent(error),
        None if after is None else timedelta(seconds=after),
        timeout=isinstance(error, TimeoutError),
        pivoted=step.step_id in saga._node_pivots,
        node_status=_node_status(error),
    )


async def run_step(saga: Saga, outcomes: Outcomes, name: str, attempt: int) -> Events:
    """Run attempt *attempt* of *name* on a copy of the context; its outcome as events."""
    step = saga._step_registry[name]
    work = ContextCopy(saga._context)
    try:
        result = await work.call(step.forward_fn)
        problem = result_problem(result, saga._context)
        if problem:  # 3.x compensates such a step; the kernel sees a failure (see the PR)
            msg = f"step {name!r} {problem}"
            raise SagaDefinitionError(msg)
    except Exception as error:
        outcomes.errors[(name, attempt)] = error
        return _merged(saga, work, "action", name, failed(saga, step, attempt, error))
    outcomes.results[(name, attempt)] = result
    pivoted = name in saga._node_pivots
    succeeded = k.StepSucceeded(name, attempt, json_safe(result), pivoted=pivoted)
    return _merged(saga, work, "action", name, succeeded)


async def run_compensation(saga: Saga, outcomes: Outcomes, name: str, attempt: int) -> Events:
    """Run attempt *attempt* of *name*'s compensation on a copy of the context."""
    step = saga._step_registry[name]
    assert step.compensation_fn is not None
    work = ContextCopy(saga._context)
    try:
        await work.call(step.compensation_fn)
    except Exception as error:
        outcomes.compensation_errors[name] = error
        outcome: k.KernelEvent = k.CompensationFailed(
            name, type(error).__name__, str(error), attempt
        )
        return _merged(saga, work, "compensation", name, outcome)
    return _merged(saga, work, "compensation", name, k.CompensationSucceeded(name, attempt))


async def ask_recovery(
    engine: ExecutionEngine, outcomes: Outcomes, name: str, failure: k.Failure
) -> Events:
    """Call *name*'s ``@forward_recovery`` handler with the live error; its answer as an event."""
    handler = engine.saga._forward_recovery_handlers[name]
    error = outcomes.errors.get((name, failure.attempt))
    live = error if isinstance(error, Exception) else TimeoutError()
    action = await engine._ask(handler, name, live)  # its timeout, its logging (#570)
    if action is None:
        return (k.RecoveryDecided(name, "", {"reason": engine._stop_reason}),)
    return (k.RecoveryDecided(name, str(action.value)),)


def step_error(outcomes: Outcomes, current: k.StepState, name: str, timeout: str) -> Exception:
    """The error listeners get for *name*'s failure, as 3.x hands it to them."""
    failure = current.failure
    assert failure is not None
    live = outcomes.errors.get((name, failure.attempt))
    if current.status == "skipped":
        return StepSkippedError(name, live or TimeoutError())
    if failure.timeout:
        timed_out = SagaTimeoutError(f"Step '{name}' timed out after {timeout}s")
        timed_out.__cause__ = live or TimeoutError()
        return timed_out
    return live if isinstance(live, Exception) else RuntimeError(failure.message)


def hook_args(
    outcomes: Outcomes, hook: str, name: str, current: k.StepState, timeout: str
) -> tuple[object, ...]:
    """What *hook* gets after the context and the step: the result, or the error (#1120)."""
    if hook == "on_success":
        return (outcomes.results.get((name, current.attempt)),)
    if hook == "on_failure":
        return (step_error(outcomes, current, name, timeout),)
    return ()
