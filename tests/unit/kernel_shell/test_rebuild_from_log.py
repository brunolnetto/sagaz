"""The asyncio shell's runs rebuilt from the saga log they wrote (ADR-046 section 10, #1119).

Each side-by-side saga (on the step chart too) runs on the shell, with the real clock and real task scheduling,
on a saga log; the transitions the shell went through are captured. The transaction's
rows must then rebuild the shell's last state field by field and replay into the same
commands byte for byte (assertion 3 of section 6), on the in-memory and the SQLite log.
The 3.x readers still read a log with journal rows, and a 3.x log does not rebuild.
"""

from __future__ import annotations

from typing import Any

import pytest

from sagaz import SagaConfig
from sagaz import kernel as k
from sagaz.core.decorators._kernel_log import journal_rows, load_state
from sagaz.core.decorators._kernel_plan import SWITCH
from sagaz.core.events import UnrecognizedEvent
from sagaz.core.storage.event_store._summary import build_projection
from sagaz.core.storage.saga_log import InMemorySagaLogStore, SagaLogStore
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore, _to_saga_event
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit.kernel_shell._coverage import COVERAGE, config_of
from tests.unit.kernel_shell._coverage import run as run_scenario
from tests.unit.kernel_shell._scenarios import CHART_SCENARIOS, SCENARIOS

_ALL = {**SCENARIOS, **CHART_SCENARIOS}
Captured = list[tuple[k.SagaPlan, k.KernelState, tuple[k.Command, ...]]]


async def _run(name: str, log: SagaLogStore, monkeypatch: pytest.MonkeyPatch) -> Captured:
    build, settings = _ALL[name]
    monkeypatch.setenv(SWITCH, "1")
    captured: Captured = []
    original = k.step

    def recording(plan: k.SagaPlan, state: k.KernelState, event: Any, now: Any) -> Any:
        new, commands = original(plan, state, event, now)
        captured.append((plan, new, commands))
        return new, commands

    monkeypatch.setattr(k, "step", recording)
    saga = build(SagaConfig(saga_log=log, **settings))
    try:
        await saga.run({"order": "o-1"}, saga_id="tx-1")
    except Exception:  # noqa: BLE001 - the outcome is compared elsewhere
        pass
    monkeypatch.setattr(k, "step", original)
    assert captured, "the run took the shell"
    return captured


async def _assert_rebuilds(captured: Captured, log: SagaLogStore) -> None:
    plan, last, _ = captured[-1]
    rebuilt = await load_state(log, "tx-1", plan)
    assert rebuilt == last
    assert k.to_canonical(rebuilt) == k.to_canonical(last)
    rows = await journal_rows(log, "tx-1")
    assert k.pending_timers(rows) == dict(last.timers)
    replayed = [k.commands_to_canonical(c) for _, c in k.replay_log(plan, rows)]
    assert replayed == [k.commands_to_canonical(c) for _, _, c in captured]


@pytest.mark.parametrize("name", sorted(_ALL))
async def test_the_log_rebuilds_the_shell_state(name, monkeypatch):
    log = InMemorySagaLogStore()
    await _assert_rebuilds(await _run(name, log, monkeypatch), log)


@pytest.mark.parametrize("name", ["timeout_then_retry", "parallel_grace_expires", "deadline"])
async def test_the_sqlite_log_rebuilds_the_shell_state(name, monkeypatch, tmp_path):
    async with SQLiteSagaLogStore(str(tmp_path / "log.db")) as log:
        await _assert_rebuilds(await _run(name, log, monkeypatch), log)


async def test_the_3x_readers_skip_the_journal_rows(monkeypatch):
    log = InMemorySagaLogStore()
    await _run("retry_then_success", log, monkeypatch)
    assert any(e.event_type == k.RECORD for e in await log.events("tx-1"))
    stream = await SagaLogEventStore(log).load_stream("tx-1")  # the event-store view
    assert not any(isinstance(e, UnrecognizedEvent) for e in stream)
    assert build_projection("tx-1", stream).status == "completed"
    # A reader that does get a journal row, an older one, skips it.
    (row,) = [e for e in await log.events("tx-1") if e.event_type == k.RECORD][:1]
    journal = _to_saga_event(row)
    assert isinstance(journal, UnrecognizedEvent)
    assert journal.original_type == k.RECORD


async def test_a_log_the_3x_engine_wrote_does_not_rebuild(monkeypatch):
    monkeypatch.setenv(SWITCH, "0")
    log = InMemorySagaLogStore()
    build, settings = SCENARIOS["sequential_success"]
    await build(SagaConfig(saga_log=log, **settings)).run({"order": "o-1"}, saga_id="tx-1")
    captured = await _run("sequential_success", InMemorySagaLogStore(), monkeypatch)
    assert await journal_rows(log, "tx-1")  # the 3.x rows are there
    assert await load_state(log, "tx-1", captured[0][0]) is None


#: What the shell took over from 3.x (#1118) rebuilds too, but for two runs whose log is
#: not all the kernel's: a write the log refused during compensation lost its journal row,
#: and a rerun's log holds the rows of the run before it.
_NOT_REBUILT = frozenset({"refused_compensation_write", "rerun"})


@pytest.mark.parametrize("name", sorted(set(COVERAGE) - _NOT_REBUILT))
async def test_the_log_rebuilds_what_the_shell_took_over(name, monkeypatch):
    build, settings = COVERAGE[name]
    monkeypatch.setenv(SWITCH, "1")
    captured: Captured = []
    original = k.step

    def recording(plan: k.SagaPlan, state: k.KernelState, event: Any, now: Any) -> Any:
        new, commands = original(plan, state, event, now)
        captured.append((plan, new, commands))
        return new, commands

    monkeypatch.setattr(k, "step", recording)
    config, log = config_of(settings)
    prepare = settings.get("_prepare")
    if prepare is not None:
        await prepare(config)
    await run_scenario(build(config), settings)
    monkeypatch.setattr(k, "step", original)
    if name == "refused_step_record":  # the refused transition is not in the log
        captured = [c for c in captured if not _refused(c[2])]
    await _assert_rebuilds(captured, log)


def _refused(commands: tuple[k.Command, ...]) -> bool:
    write = commands[0]
    assert isinstance(write, k.WriteLog)
    events = write.log_write.get("events", ())
    return any(
        e["event_type"] == "StepExecuted" and e["payload"]["step_name"] == "b"  # type: ignore[index]
        for e in events  # type: ignore[union-attr]
    )
