"""What the asyncio shell runs for the kernel's commands (ADR-046 section 2, #1118).

A step, a compensation and a forward recovery handler run as tasks; each returns the
kernel events of its outcome, and keeps the live value the event stands for (the result,
the exception) for the listeners and the error ``Saga.run()`` raises. Errors are
classified here, on the live exception, as section 2 says: the kernel only reads
``permanent``, ``retry_after`` and the nested saga's outcome.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

from sagaz import kernel as k
from sagaz.core.decorators._context import result_problem
from sagaz.core.decorators._forward import StepSkippedError
from sagaz.core.decorators._on_copy import ContextCopy
from sagaz.core.events import json_safe
from sagaz.core.exceptions import SagaDefinitionError, SagaTimeoutError
from sagaz.core.regions._protocol import ACTION, COMPENSATION
from sagaz.core.retry import DEFAULT_POLICY
from sagaz.core.types import SagaStatus
from sagaz.kernel import retry_after

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition
    from sagaz.core.decorators._execution import ExecutionEngine
    from sagaz.core.decorators._idempotency import StepKeys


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


async def _call(
    engine: ExecutionEngine, step: SagaStepDefinition, kind: str, work: ContextCopy
) -> object:
    """Call *step*'s function here on *work*, or in its region's workers (ADR-034)."""
    fn = step.forward_fn if kind == ACTION else step.compensation_fn
    assert fn is not None
    coordinator = engine._coordinator() if step.region is not None else None
    if coordinator is not None and step.region is not None:
        target = coordinator.target(step.region)
        if target != coordinator.home:
            return await coordinator.run(
                target,
                saga_name=engine._get_saga_name(),
                saga_id=engine.saga._saga_id,
                step=step.step_id,
                kind=kind,
                context=engine.saga._context,
                declared=step.region,
            )
    return await work.call(fn)


async def run_step(
    engine: ExecutionEngine, outcomes: Outcomes, keys: StepKeys, name: str, attempt: int
) -> Events:
    """Run attempt *attempt* of *name* on a copy of the context; its outcome as events.

    A step with an idempotency key claims it before its first attempt (#569): a key that
    already completed gives its stored result without running the step.
    """
    saga = engine.saga
    step = saga._step_registry[name]
    work = ContextCopy(saga._context)
    try:
        reused, result = await _reused(keys, step, saga._context)
    except Exception as error:  # in doubt, or no key: it did not run, and is not retried
        outcomes.errors[(name, attempt)] = error
        return (replace(failed(saga, step, attempt, error), permanent=True, unstarted=True),)
    try:
        if not reused:
            result = await _call(engine, step, ACTION, work)
            await keys.completed(name, result)
    except Exception as error:
        outcomes.errors[(name, attempt)] = error
        return _merged(saga, work, "action", name, failed(saga, step, attempt, error))
    problem = result_problem(result, saga._context)
    if problem:  # the step ran: 3.x compensates it with the others (#729)
        refusal = SagaDefinitionError(f"step {name!r} {problem}")
        outcomes.errors[(name, attempt)] = refusal
        refused = replace(failed(saga, step, attempt, refusal), permanent=True, returned=True)
        return _merged(saga, work, "action", name, refused)
    outcomes.results[(name, attempt)] = result
    pivoted = name in saga._node_pivots
    succeeded = k.StepSucceeded(name, attempt, json_safe(result), pivoted=pivoted)
    return _merged(saga, work, "action", name, succeeded)


async def _reused(
    keys: StepKeys, step: SagaStepDefinition, context: dict[str, Any]
) -> tuple[bool, object]:
    """``(True, result)`` when the step's key already completed: it is not run (#569).

    The key is claimed before the first attempt of each run of the step; its retries
    hold it.
    """
    key = step.idempotency_key
    if key is None or keys.holds(step.step_id):
        return False, None
    claimed, stored = await keys.claim(step.step_id, key, context)
    return not claimed, stored


async def run_compensation(
    engine: ExecutionEngine, outcomes: Outcomes, keys: StepKeys, name: str, attempt: int
) -> Events:
    """Run attempt *attempt* of *name*'s compensation on a copy of the context."""
    saga = engine.saga
    step = saga._step_registry[name]
    work = ContextCopy(saga._context)
    try:
        await _call(engine, step, COMPENSATION, work)
    except Exception as error:
        outcomes.compensation_errors[name] = error
        outcome: k.KernelEvent = k.CompensationFailed(
            name, type(error).__name__, str(error), attempt
        )
        return _merged(saga, work, "compensation", name, outcome)
    await keys.compensated(name)  # undone: a later run executes it again (#569)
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
