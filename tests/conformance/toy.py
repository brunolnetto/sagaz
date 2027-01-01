"""Toy kernels that drive the conformance harness before the real kernel exists (#1117).

:func:`sequential` runs a plan's steps one after the other: each gets a timeout timer and
a ``WriteLog`` with a derived event id; a success merges its result into the context, a
failure or a timeout fails the saga, and a completion for a step that no longer runs is
stale. It is not the orchestration of ADR-046 section 3 (#1118); it only exercises every
kind of field the harness must carry.

:func:`set_ordered` and :func:`hidden_counter` are broken on purpose: the first orders
its commands by iterating a ``set`` (hash-seed order), the second keeps a counter outside
the state. The harness must catch both.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime

from sagaz import kernel as k

Handler = Callable[[k.SagaPlan, k.KernelState, k.KernelEvent, datetime], k.Transition]


def _write(state: k.KernelState, fields: dict[str, k.JSON]) -> tuple[k.KernelState, k.WriteLog]:
    event_id, state = k.mint_id(state, "")
    return state, k.WriteLog({"event_id": event_id, "status": state.status, **fields})


def _run(plan: k.SagaPlan, state: k.KernelState, index: int, now: datetime) -> k.Transition:
    if index == len(plan.steps):
        state = replace(state, status="completed")
        state, log = _write(state, {})
        return state, (log,)
    spec = plan.steps[index]
    steps = {**state.steps, spec.id: k.StepState("executing", 0, now, pivot=spec.pivot)}
    state = replace(state, steps=steps, level=index)
    state, log = _write(state, {"step": spec.id})
    commands: list[k.Command] = [log, k.RunStep(spec.id, 0)]
    if spec.timeout is not None:
        key = f"timeout:{spec.id}:0"
        state = replace(state, timers={**state.timers, key: now + spec.timeout})
        commands.append(k.ScheduleTimer(key, now + spec.timeout))
    return state, tuple(commands)


def _cancel_timer(state: k.KernelState, step: str) -> tuple[k.KernelState, tuple[k.Command, ...]]:
    key = f"timeout:{step}:0"
    if key not in state.timers:
        return state, ()
    timers = {name: due for name, due in state.timers.items() if name != key}
    return replace(state, timers=timers), (k.CancelTimer(key),)


def _start(
    plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
) -> k.Transition:
    assert isinstance(event, k.Start)
    state = replace(
        state, transaction_id=event.transaction_id, context=event.context, status="executing"
    )
    return _run(plan, state, 0, now)


def _running(state: k.KernelState, step: str) -> bool:
    current = state.steps.get(step)
    return state.status == "executing" and current is not None and current.status == "executing"


def _succeeded(
    plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
) -> k.Transition:
    assert isinstance(event, k.StepSucceeded)
    if not _running(state, event.step):
        return state, ()  # stale: recorded in the trace, not carried on
    result = event.result if isinstance(event.result, Mapping) else {}
    done = replace(state.steps[event.step], status="completed")
    state = replace(
        state, context={**state.context, **result}, steps={**state.steps, event.step: done}
    )
    state, cancel = _cancel_timer(state, event.step)
    state, commands = _run(plan, state, state.level + 1, now)
    return state, cancel + commands


def _fail(state: k.KernelState, failure: k.Failure) -> k.Transition:
    if not _running(state, failure.step):
        return state, ()
    failed = replace(state.steps[failure.step], status="failed")
    state = replace(
        state, status="failed", failure=failure, steps={**state.steps, failure.step: failed}
    )
    state, cancel = _cancel_timer(state, failure.step)
    state, log = _write(state, {"step": failure.step, "error": failure.error_type})
    return state, (*cancel, log)


def _failed(
    plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
) -> k.Transition:
    assert isinstance(event, k.StepFailed)
    return _fail(state, k.Failure(event.step, event.attempt, event.error_type, event.message))


def _timer(
    plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
) -> k.Transition:
    assert isinstance(event, k.TimerFired)
    _, step, attempt = event.key.split(":")
    timers = {key: due for key, due in state.timers.items() if key != event.key}
    state = replace(state, timers=timers)  # fired: nothing to cancel
    state, commands = _fail(state, k.Failure(step, int(attempt), "TimeoutError", event.key))
    return state, ((k.CancelStep(step, int(attempt)),) + commands if commands else ())


HANDLERS: dict[type[k.KernelEvent], Handler] = {
    k.Start: _start,
    k.StepSucceeded: _succeeded,
    k.StepFailed: _failed,
    k.TimerFired: _timer,
}


def step(
    plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
) -> k.Transition:
    """The toy kernel: every input is counted in ``version`` and ``last_now``."""
    now = k.check_now(state, now)
    state = replace(state, version=state.version + 1, last_now=now)
    handler = HANDLERS.get(type(event))
    return handler(plan, state, event, now) if handler else (state, ())


def sequential() -> k.Step:
    return step


def set_ordered() -> k.Step:
    """Broken: on ``Start`` it runs every step at once, in the order of a ``set``."""

    def broken(
        plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
    ) -> k.Transition:
        state = replace(state, last_now=k.check_now(state, now))
        names = {spec.id for spec in plan.steps}
        return state, tuple(k.RunStep(name, 0) for name in names)

    return broken


def hidden_counter() -> k.Step:
    """Broken: it numbers its writes with a counter the state does not carry."""
    count = 0

    def broken(
        plan: k.SagaPlan, state: k.KernelState, event: k.KernelEvent, now: datetime
    ) -> k.Transition:
        nonlocal count
        count += 1
        state = replace(state, last_now=k.check_now(state, now))
        return state, (k.WriteLog({"write": count}),)

    return broken
