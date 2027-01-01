"""The kernel shell against the 3.x engine, run for run (ADR-046 section 9, #1118).

Each scenario runs once on the 3.x engine and once on the experimental asyncio shell,
each on its own in-memory saga log. The saga-log rows must be the same through
``canonical_value``, ids and times excepted, and so must the run's outcome and the
listener calls. The store's numbering and bookkeeping (``sequence``, ``recorded_at``,
``version``, ``updated_at``) and the measured durations are left out too: the kernel
gathers a transition's rows into one write, so the transaction's ``version`` counts
fewer status changes.

Listener calls are compared step by step: each step's calls, and the saga's own, in
order. How the calls of a parallel level's steps interleave is not compared: the kernel
starts a level's compensations in declaration order before any of them runs, where 3.x
runs each one's start, compensation and end in turn when nothing in between yields.
"""

from __future__ import annotations

from typing import Any

import pytest

from sagaz import SagaConfig
from sagaz.core.decorators._kernel_plan import SWITCH
from sagaz.core.decorators._kernel_shell import KernelShell
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.kernel import canonical_value
from tests.unit.kernel_shell._scenarios import SCENARIOS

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
        }
    return canonical_value(result)


async def _run(name: str, shell: bool, monkeypatch: pytest.MonkeyPatch) -> tuple[object, ...]:
    build, settings = SCENARIOS[name]
    monkeypatch.setenv(SWITCH, "1" if shell else "0")
    runs: list[str] = []
    original = KernelShell.run

    async def counted(self: KernelShell, *args: Any) -> Any:
        runs.append(name)
        return await original(self, *args)

    monkeypatch.setattr(KernelShell, "run", counted)
    log, recorder = InMemorySagaLogStore(), Recorder()
    config = SagaConfig(saga_log=log, extra_listeners=[recorder], **settings)
    saga = build(config)
    try:
        result: object = await saga.run({"order": "o-1"}, saga_id="tx-1")
    except Exception as error:
        result = error
    assert runs == ([name] if shell else []), "the run took the engine asked for"
    return _outcome(result), await _rows(log, "tx-1"), recorder.calls


@pytest.mark.filterwarnings("ignore:hook .* changed the context in place:DeprecationWarning")
@pytest.mark.parametrize("name", sorted(SCENARIOS))
async def test_the_shell_writes_the_rows_the_engine_writes(name, monkeypatch):
    old = await _run(name, False, monkeypatch)
    new = await _run(name, True, monkeypatch)
    assert new[0] == old[0], "the outcome"
    assert new[1] == old[1], "the saga-log rows"
    assert _by_step(new[2]) == _by_step(old[2]), "the listener calls"


def _by_step(calls: list[tuple[str, ...]]) -> dict[str, list[tuple[str, ...]]]:
    grouped: dict[str, list[tuple[str, ...]]] = {}
    for call in calls:
        grouped.setdefault(call[1], []).append(call)
    return grouped
