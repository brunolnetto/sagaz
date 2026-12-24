"""A RecoveryWorker finishes sagas whose process died, and only those (#971)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from sagaz import Saga, SagaConfig, action, compensate
from sagaz.core.recovery_worker import COMPENSATED, SKIPPED, Recovered, RecoveryWorker
from sagaz.core.storage.backends.memory import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots
from sagaz.core.storage.saga_log import Coordination, InMemorySagaLogStore, LogWrite, Transaction
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.types import SagaStatus
from tests.unit.core import _crashing_saga
from tests.unit.core._crashing_saga import LEASE, Order

SCRIPT = Path(_crashing_saga.__file__)


def crash(path: str, mode: str, saga_id: str = "o-1") -> list[str]:
    """Run the saga in a process that dies while *mode*; return what it ran."""
    log = path + ".log"
    env = {**os.environ, "CRASH": mode, "CRASH_LOG": log}
    result = subprocess.run(
        [sys.executable, str(SCRIPT), path, saga_id], env=env, capture_output=True, timeout=60
    )
    assert result.returncode == 1, result.stderr.decode()[-2000:]
    return Path(log).read_text().split()


@pytest.fixture
def db(tmp_path, monkeypatch) -> str:
    """The SQLite saga storage (run leases) path; the saga log is beside it."""
    path = str(tmp_path / "sagas.db")
    monkeypatch.setenv("CRASH_LOG", path + ".log")
    monkeypatch.setenv("SAGA_LOG", f"sqlite://{path}.saga-log")
    return path


@asynccontextmanager
async def stores(db: str) -> AsyncIterator[tuple[SQLiteSagaStorage, SQLiteSagaLogStore]]:
    """The leases and the saga log a process of the crashed saga's deployment opens."""
    async with SQLiteSagaStorage(db) as storage, SQLiteSagaLogStore(db + ".saga-log") as log:
        yield storage, log


async def status_of(log, saga_id: str) -> str:
    return (await log.get_transaction(saga_id)).status


@pytest.mark.parametrize("mode", ["compensating", "executing"])
async def test_a_saga_whose_process_died_is_finished(db, mode):
    assert crash(db, mode)[-1] == ("release" if mode == "compensating" else "charge")
    async with stores(db) as (storage, log):
        worker = RecoveryWorker([Order], config=_crashing_saga.config(storage, log))
        assert await worker.run_once() == []  # its lease has not expired yet
        await asyncio.sleep(LEASE + 0.2)
        done = await worker.run_once()
        assert done == [Recovered("o-1", "crashing-order", COMPENSATED, "rolled_back")]
        assert await status_of(log, "o-1") == "rolled_back"
        assert await worker.run_once() == []  # nothing left
    ran = Path(db + ".log").read_text().split()
    assert ran[-1] == "release"  # compensated again, or for the first time


async def test_two_workers_resume_it_once(db):
    crash(db, "compensating")
    await asyncio.sleep(LEASE + 0.2)
    async with stores(db) as one, stores(db) as two:
        workers = [
            RecoveryWorker([Order], config=_crashing_saga.config(*pair)) for pair in (one, two)
        ]
        results = await asyncio.gather(*(w.run_once() for w in workers))
    assert sorted(len(r) for r in results) == [0, 1]


async def test_a_saga_another_worker_finished_after_the_listing_is_left(db):
    crash(db, "compensating")
    await asyncio.sleep(LEASE + 0.2)
    async with stores(db) as one, stores(db) as two:
        first, second = (
            RecoveryWorker([Order], config=_crashing_saga.config(*pair)) for pair in (one, two)
        )
        ((runs, names),) = second._sources()
        (listed,) = await second._candidates(runs, names)  # read before the first ends it
        assert len(await first.run_once()) == 1
        assert await second._take(two[0], runs, listed) is None
    assert Path(db + ".log").read_text().split().count("release") == 2  # not a third time


async def test_a_slow_saga_that_is_alive_is_never_taken():
    log = InMemorySagaLogStore()
    config = SagaConfig(
        storage=InMemorySagaStorage(), saga_log=log, use_step_statechart=True, run_lease=0.3
    )
    inside, go = asyncio.Event(), asyncio.Event()

    class Slow(Saga):
        saga_name = "slow"

        @action("long")
        async def long(self, ctx):
            inside.set()
            await go.wait()

    running = asyncio.create_task(Slow(config=config).run({}, saga_id="s-1"))
    await inside.wait()
    worker = RecoveryWorker([Slow], config=config)
    for _ in range(4):  # over three lease lengths: renewed all along
        await asyncio.sleep(0.3)
        assert await worker.run_once() == []
    go.set()
    await running
    assert await status_of(log, "s-1") == "completed"


async def test_sagas_waiting_for_a_person_or_of_other_classes_are_left_alone(db):
    crash(db, "compensating")
    await asyncio.sleep(LEASE + 0.2)
    async with stores(db) as (storage, log):

        class Other(Saga):
            saga_name = "other"

            @action("x")
            async def x(self, ctx): ...

        config = _crashing_saga.config(storage, log)
        assert await RecoveryWorker([Other], config=config).run_once() == []
        waiting = Transaction("waiting", "crashing-order", Coordination.ORCHESTRATED,
                              initiator="orchestrator", status="forward_recovery")  # fmt: skip
        await log.write(LogWrite(transaction=waiting))
        done = await RecoveryWorker([Order], config=config).run_once()
        assert [r.saga_id for r in done] == ["o-1"]  # not the saga waiting for a person


async def test_without_the_step_chart_it_is_reported_not_resumed(db):
    crash(db, "compensating")
    await asyncio.sleep(LEASE + 0.2)
    async with stores(db) as (storage, log):
        config = SagaConfig(
            storage=storage, saga_log=log, use_step_statechart=False, run_lease=LEASE
        )

        class Plain(Order):
            use_step_statechart = False

        done = await RecoveryWorker([Plain], config=config).run_once()
        assert [(r.outcome, "use_step_statechart" in r.detail) for r in done] == [(SKIPPED, True)]


class _NoLeases(InMemorySagaStorage):
    acquire_slot = TriggerSlots.acquire_slot
    renew_slot = TriggerSlots.renew_slot
    release_slot = TriggerSlots.release_slot


async def test_a_storage_without_leases_is_left_alone():
    log = InMemorySagaLogStore()
    running = Transaction("o-9", "crashing-order", Coordination.ORCHESTRATED,
                          initiator="orchestrator")  # fmt: skip
    await log.write(LogWrite(transaction=running))
    config = SagaConfig(storage=_NoLeases(), saga_log=log, use_step_statechart=True)
    assert await RecoveryWorker([Order], config=config).run_once() == []


async def test_run_repeats_until_stopped():
    passes: list[int] = []
    worker = RecoveryWorker(
        [Order], config=SagaConfig(storage=InMemorySagaStorage()), interval=0.01
    )

    async def counted():
        passes.append(1)
        if len(passes) == 3:
            worker.stop()
        return []

    worker.run_once = counted  # type: ignore[method-assign]
    await asyncio.wait_for(worker.run(), timeout=2)
    assert len(passes) == 3


def test_run_lease_must_be_positive():
    with pytest.raises(ValueError, match="SagaConfig.run_lease"):
        SagaConfig(run_lease=0)


async def test_compensations_stay_idempotent(db):
    """The worker compensates again what a dead compensation may have done: say so."""
    assert crash(db, "compensating").count("release") == 1
    await asyncio.sleep(LEASE + 0.2)
    async with stores(db) as (storage, log):
        await RecoveryWorker([Order], config=_crashing_saga.config(storage, log)).run_once()
    assert Path(db + ".log").read_text().split().count("release") == 2


class _Resumable:
    """Stands in for a saga class, to see which recovery the worker asks for."""

    saga_name = "resumable"
    outcome: object = None

    def __init__(self, config=None):
        self.calls: list[str] = []

    async def continue_resumed(self, saga_id):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return {}

    async def resume_compensation(self, saga_id):
        return SagaStatus.FAILED


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (None, ("continued", "")),
        ("failed", ("continued", "ended rolled_back")),
        ("not-resumed", ("failed", "failed")),
    ],
)
async def test_an_interrupted_forward_resume_goes_on(outcome, expected, monkeypatch):
    from sagaz.core.exceptions import SagaFailedError
    from sagaz.core.storage.saga_log import NotAwaitingRecoveryError

    errors = {
        "failed": SagaFailedError("r-1", "resumable", SagaStatus.ROLLED_BACK, "x", ValueError()),
        "not-resumed": NotAwaitingRecoveryError("r-1 is not a resumed run"),
    }
    monkeypatch.setattr(_Resumable, "outcome", errors.get(outcome))
    worker = RecoveryWorker([_Resumable], config=SagaConfig(storage=InMemorySagaStorage()))
    done = await worker._resume("r-1", "resumable")
    assert (done.outcome, done.detail) == expected
