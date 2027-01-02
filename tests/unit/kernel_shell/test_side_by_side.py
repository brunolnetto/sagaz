"""The kernel shell against the 3.x engine, run for run (ADR-046 section 9, #1118).

Each scenario runs once on the 3.x engine and once on the experimental asyncio shell,
each on its own in-memory saga log. The saga-log rows must be the same through
``canonical_value``, ids and times excepted, and so must the run's outcome and the
listener calls. The store's numbering and bookkeeping (``sequence``, ``recorded_at``,
``version``, ``updated_at``) and the measured durations are left out too: the kernel
gathers a transition's rows into one write, so the transaction's ``version`` counts
fewer status changes.

Listener calls are compared step by step: each step's calls, and the saga's own, in
order. On the step chart (#1121) every configuration the chart takes is noted: after each
event the 3.x engine sends it, and each one the kernel writes. The kernel moves the chart
once per transition, so it may pass over a configuration the 3.x engine shows between
two events (a step ``compensated`` in the transition that ends the saga, the steps of a
level one at a time): each step's states, and the lifecycle's, must be the 3.x engine's
in the same order, some left out; the last configuration must be the same. How the calls of a parallel level's steps interleave is not compared: the kernel
starts a level's compensations in declaration order before any of them runs, where 3.x
runs each one's start, compensation and end in turn when nothing in between yields.
"""

from __future__ import annotations

from typing import Any

import pytest

from sagaz import SagaConfig
from sagaz.core.decorators import _kernel_shell
from sagaz.core.decorators._kernel_plan import SWITCH
from sagaz.core.decorators._kernel_shell import KernelShell
from sagaz.core.decorators._step_chart import _EngineStepChartMixin
from sagaz.core.execution.step_statechart import configuration_values
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.kernel import RECORD, canonical_value, lifecycle_state, step_states
from tests.unit.kernel_shell._coverage import CHART_COVERAGE, COVERAGE, config_of, extras
from tests.unit.kernel_shell._coverage import run as run_scenario
from tests.unit.kernel_shell._scenarios import CHART_SCENARIOS, SCENARIOS

_ALL = {**SCENARIOS, **CHART_SCENARIOS, **COVERAGE, **CHART_COVERAGE}
_ON_THE_CHART = {**CHART_SCENARIOS, **CHART_COVERAGE}
#: The 3.x engine's methods that send the chart an event.
_SENDS = ("_chart_open", "_chart_step", "_chart_succeeded", "_chart_failed",
          "_chart_compensation_done")  # fmt: skip

_LISTENED = (
    "on_saga_start",
    "on_step_enter",
    "on_step_success",
    "on_step_failure",
    "on_compensation_start",
    "on_compensation_complete",
    "on_compensation_failed",
    "on_saga_complete",
    "on_saga_failed",
)


class Recorder:
    """A listener that writes down each call: the hook, the step, the error's type."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []

    def __getattr__(self, hook: str) -> Any:
        if hook not in _LISTENED:
            raise AttributeError(hook)

        async def record(*args: Any) -> None:
            step = args[1] if hook.startswith(("on_step", "on_compensation")) else ""
            error = type(args[-1]).__name__ if hook.endswith(("failure", "failed")) else ""
            self.calls.append((hook, str(step), error))

        return record


async def _rows(log: InMemorySagaLogStore, saga_id: str) -> object:
    tx = await log.get_transaction(saga_id)
    assert tx is not None
    events = [
        {
            "type": e.event_type,
            "kind": e.kind,
            "source": e.source,
            "version": e.event_version,
            "tenant": e.tenant_id,
            "payload": {k: v for k, v in e.payload.items() if k != "duration_ms"},
        }
        for e in await log.events(saga_id)
        if e.event_type != RECORD
    ]
    activities = [
        {
            "id": a.activity_id,
            "participant": a.participant,
            "name": a.name,
            "status": a.status,
            "attempt": a.attempt,
            "region": a.region,
            "result": a.result,
            "error": a.error,
        }
        for a in sorted(await log.activities(saga_id), key=lambda a: a.activity_id)
    ]
    transaction = {
        "flow": tx.flow,
        "coordination": tx.coordination,
        "status": tx.status,
        "initiator": tx.initiator,
        "tenant": tx.tenant_id,
        "context": tx.context,
        "ended": tx.ended_at is not None,
    }
    return canonical_value({"transaction": transaction, "events": events, "activities": activities})


def _outcome(result: object) -> object:
    if isinstance(result, BaseException):
        return {
            "error": type(result).__name__,
            "status": str(getattr(result, "status", "")),
            "failed_step": getattr(result, "failed_step", None),
            "cause": type(result.__cause__).__name__,
            "compensation_errors": sorted(getattr(result, "compensation_errors", {}) or {}),
            "notes": getattr(result, "__notes__", []),
        }
    return canonical_value(result)


async def _run(name: str, shell: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[object, ...]:
    build, settings = _ALL[name]
    monkeypatch.setenv(SWITCH, "1" if shell else "0")
    runs: list[str] = []
    original = KernelShell.run

    async def counted(self: KernelShell, *args: Any) -> Any:
        runs.append(name)
        return await original(self, *args)

    monkeypatch.setattr(KernelShell, "run", counted)
    charts = _watch_charts(shell, monkeypatch)
    recorder = Recorder()
    config, log = config_of(settings, extra_listeners=[recorder])
    prepare = settings.get("_prepare")
    if prepare is not None:
        await prepare(config)
    saga = build(config)
    result = await run_scenario(saga, settings)
    assert set(runs) == ({name} if shell else set()), "the run took the engine asked for"
    rows = await _rows(log, "tx-1")
    outcome = (_outcome(result), rows, recorder.calls, charts, saga.state_configuration)
    return (*outcome, await extras(config, log))


def _watch_charts(shell: bool, monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Each configuration the run's chart takes, in order."""
    seen: list[list[str]] = []
    if shell:
        mirror = _kernel_shell.mirror_chart

        async def mirrored(saga: Any, configuration: Any) -> None:
            await mirror(saga, configuration)
            seen.append(list(configuration))

        monkeypatch.setattr(_kernel_shell, "mirror_chart", mirrored)
        return seen
    for method in _SENDS:
        monkeypatch.setattr(_EngineStepChartMixin, method, _noting(method, seen))
    return seen


def _noting(method: str, seen: list[list[str]]) -> Any:
    original = getattr(_EngineStepChartMixin, method)

    async def send(self: Any, *args: Any) -> None:
        await original(self, *args)
        chart = self.saga._state_chart
        if chart is not None and (not seen or seen[-1] != configuration_values(chart)):
            seen.append(configuration_values(chart))

    return send


def _paths(charts: list[list[str]], names: list[str]) -> dict[str, list[str]]:
    """The lifecycle's states and each step's, as the configurations show them in turn."""
    paths: dict[str, list[str]] = {}
    for configuration in charts:
        shown = {"": lifecycle_state(configuration), **step_states(names, configuration)}
        for key, state in shown.items():
            path = paths.setdefault(key, [])
            if not path or path[-1] != state:
                path.append(state)
    return paths


def _within(short: list[str], long: list[str]) -> bool:
    remaining = iter(long)
    return all(state in remaining for state in short)


@pytest.mark.filterwarnings("ignore:hook .* changed the context in place:DeprecationWarning")
@pytest.mark.parametrize("name", sorted(_ALL))
async def test_the_shell_writes_the_rows_the_engine_writes(name, monkeypatch):
    old = await _run(name, False, monkeypatch)
    new = await _run(name, True, monkeypatch)
    assert new[0] == old[0], "the outcome"
    assert new[1] == old[1], "the saga-log rows"
    assert _by_step(new[2]) == _by_step(old[2]), "the listener calls"
    assert new[4] == old[4], "the last step chart configuration"
    assert bool(new[3]) == bool(old[3]) == (name in _ON_THE_CHART), "the chart moved"
    assert new[5] == old[5], "the outbox messages, the replay snapshots, the key record"
    names = [step.step_id for step in _ALL[name][0](SagaConfig())._steps]
    kernel, engine = _paths(new[3], names), _paths(old[3], names)
    assert set(kernel) == set(engine), "the chart's regions"
    for key, path in kernel.items():
        assert _within(path, engine[key]), f"{key or 'the lifecycle'}: {path} {engine[key]}"


def _by_step(calls: list[tuple[str, ...]]) -> dict[str, list[tuple[str, ...]]]:
    grouped: dict[str, list[tuple[str, ...]]] = {}
    for call in calls:
        grouped.setdefault(call[1], []).append(call)
    return grouped
