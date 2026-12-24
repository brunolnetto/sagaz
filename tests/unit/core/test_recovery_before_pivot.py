"""A person decides on a saga stopped before any pivot completed (#974).

docs/reference/saga-lifecycle.md, "Compensating a stopped saga". Each call builds a new
saga instance, as a new process would, on the classic storage and the unified saga log.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from click.testing import CliRunner

from sagaz import (
    RecoveryAction,
    RecoveryWorker,
    Saga,
    SagaFailedError,
    SagaStatus,
    action,
    compensate,
    forward_recovery,
)
from sagaz.cli.app import cli
from sagaz.core.config import SagaConfig
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.recovery_worker import COMPENSATED
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.saga_log import (
    ConcurrencyError,
    InMemorySagaLogStore,
    NotAwaitingRecoveryError,
)
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._redis_log import redis_log

STOPPED = SagaStatus.FORWARD_RECOVERY


@dataclass
class World:
    calls: list[str] = field(default_factory=list)
    answer: Any = RecoveryAction.MANUAL_INTERVENTION
    asked: int = 0


@dataclass
class Layout:
    storage: Any = None
    log: Any = None

    async def status(self, saga_id: str = "o-1") -> str:
        if self.log is not None:
            return (await self.log.get_transaction(saga_id)).status
        return str((await self.storage.load_saga_state(saga_id))["status"])

    async def events(self, saga_id: str = "o-1") -> list[Any]:
        return list(await self.log.events(saga_id))


@pytest.fixture(
    params=["classic-memory", "classic-sqlite", "unified-memory", "unified-sqlite", "unified-redis"]
)
async def layout(request, tmp_path):
    kind, backend = request.param.split("-")
    if kind == "classic":
        if backend == "memory":
            yield Layout(storage=InMemorySagaStorage())
            return
        storage = SQLiteSagaStorage(str(tmp_path / "sagas.db"))
        yield Layout(storage=storage)
        await storage.close()
        return
    if backend == "memory":
        yield Layout(log=InMemorySagaLogStore())
        return
    log = redis_log() if backend == "redis" else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield Layout(log=log)
    await log.close()


def order(
    world: World,
    layout: Layout,
    *,
    before_pivot: bool = True,
    pivot_first: bool = False,
    max_wait: float | None = None,
) -> Saga:
    """reserve -> [charge (pivot)] -> validate; validate fails unless ``ctx["postal"]``."""

    class Order(Saga):
        saga_name = "order"

        if layout.log is not None:

            class Meta:
                storage_layout = "unified"
                saga_log = layout.log

        @action("reserve")
        async def reserve(self, ctx):
            world.calls.append("reserve")
            return {"reserved": True}

        @compensate("reserve")
        async def release(self, ctx):
            world.calls.append("undo reserve")

        if pivot_first:

            @action("charge", depends_on=["reserve"], pivot=True)
            async def charge(self, ctx):
                world.calls.append("charge")

        @action("validate", depends_on=["charge" if pivot_first else "reserve"])
        async def validate(self, ctx):
            world.calls.append("validate")
            if ctx.get("postal") != "ok":
                msg = "unknown postal code"
                raise ValueError(msg)
            return {"validated": True}

        @forward_recovery("validate", before_pivot=before_pivot, max_wait=max_wait)
        async def ask(self, ctx, error):
            world.asked += 1
            return world.answer

    config = SagaConfig(
        metrics=False, logging=False, tracing=False, storage=layout.storage, default_max_retries=0
    )
    return Order(config=config)


async def stop(world: World, layout: Layout, **kwargs: Any) -> SagaFailedError:
    with pytest.raises(SagaFailedError) as raised:
        await order(world, layout, **kwargs).run({}, saga_id="o-1")
    return raised.value


class TestStopping:
    async def test_without_the_opt_in_nothing_changes(self, layout):
        world = World()
        assert (await stop(world, layout, before_pivot=False)).status == SagaStatus.ROLLED_BACK
        assert world.asked == 0
        assert world.calls == ["reserve", "validate", "undo reserve"]

    async def test_with_it_the_handler_stops_the_saga_without_compensating(self, layout):
        world = World()
        assert (await stop(world, layout)).status == STOPPED
        assert world.asked == 1
        assert world.calls == ["reserve", "validate"]
        assert await layout.status() == "forward_recovery"
        if layout.log is not None:
            stopped = (await layout.events())[-1]
            assert (stopped.event_type, stopped.payload["reversible"]) == (
                "SagaStoppedForRecovery",
                True,
            )
        else:
            record = await layout.storage.load_saga_state("o-1")
            assert record["metadata"]["forward_recovery"]["reversible"] is True

    async def test_a_stop_after_a_pivot_is_not_reversible(self, layout):
        await stop(World(), layout, pivot_first=True)
        if layout.log is not None:
            assert (await layout.events())[-1].payload["reversible"] is False
        else:
            record = await layout.storage.load_saga_state("o-1")
            assert record["metadata"]["forward_recovery"]["reversible"] is False

    @pytest.mark.parametrize("answer", [RecoveryAction.SKIP, RecoveryAction.COMPENSATE_PIVOT])
    async def test_skip_and_compensate_pivot_are_no_answer_before_a_pivot(self, answer):
        world, layout = World(answer=answer), Layout(storage=InMemorySagaStorage())
        assert (await stop(world, layout)).status == STOPPED
        assert world.calls == ["reserve", "validate"]  # stopped: nothing skipped or undone
        record = await layout.storage.load_saga_state("o-1")
        assert record["metadata"]["forward_recovery"]["reversible"] is True

    async def test_a_retry_answer_reruns_the_step(self):
        world, layout = World(answer=RecoveryAction.RETRY), Layout(storage=InMemorySagaStorage())
        await stop(world, layout)
        assert world.calls == ["reserve", "validate", "validate", "validate", "validate"]


class TestResume:
    async def test_the_corrected_values_finish_the_same_run(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()
        result = await order(world, layout).resume_forward(
            "o-1", context={"postal": "ok"}, resumed_by="ops"
        )
        assert result["validated"] is True
        assert world.calls == ["validate"]  # reserve stays done
        assert await layout.status() == "completed"

    async def test_skip_is_refused_before_a_pivot(self, layout):
        await stop(World(), layout)
        with pytest.raises(ValueError, match="no completed pivot"):
            await order(World(), layout).resume_forward("o-1", skip=["validate"])
        assert await layout.status() == "forward_recovery"


class TestCompensate:
    async def test_compensates_the_completed_steps(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()
        status = await order(world, layout).compensate_stopped(
            "o-1", ordered_by="ops", note="customer left"
        )
        assert status == SagaStatus.ROLLED_BACK
        assert world.calls == ["undo reserve"]
        assert await layout.status() == "rolled_back"
        if layout.log is not None:
            types = [e.event_type for e in await layout.events()]
            assert types[-3:] == ["CompensationStarted", "StepCompensated", "SagaRolledBack"]
            started = [e for e in await layout.events() if e.event_type == "CompensationStarted"]
            assert len(started) == 1  # the person's decision, recorded once
            assert (started[0].payload["ordered_by"], started[0].payload["note"]) == (
                "ops",
                "customer left",
            )

    async def test_a_saga_that_does_not_wait_is_refused(self, layout):
        world = World()
        await stop(world, layout)
        await order(world, layout).compensate_stopped("o-1", ordered_by="ops")
        world.calls.clear()
        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).compensate_stopped("o-1", ordered_by="ops")
        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resume_forward("o-1", context={"postal": "ok"})
        assert world.calls == []

    async def test_after_a_pivot_it_is_refused(self, layout):
        world = World()
        await stop(world, layout, pivot_first=True)
        world.calls.clear()
        with pytest.raises(ValueError, match="pivot"):
            await order(world, layout, pivot_first=True).compensate_stopped("o-1", ordered_by="x")
        assert world.calls == []
        assert await layout.status() == "forward_recovery"

    async def test_it_names_who_decided(self, layout):
        await stop(World(), layout)
        with pytest.raises(ValueError, match="ordered_by"):
            await order(World(), layout).compensate_stopped("o-1", ordered_by=" ")

    async def test_resuming_and_compensating_at_once_one_wins(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()
        results = await asyncio.gather(
            order(world, layout).resume_forward("o-1", context={"postal": "ok"}),
            order(world, layout).compensate_stopped("o-1", ordered_by="ops"),
            return_exceptions=True,
        )
        lost = [r for r in results if isinstance(r, ConcurrencyError)]
        assert len(lost) == 1, results
        assert await layout.status() in ("completed", "rolled_back")
        assert sorted(world.calls) in (["validate"], ["undo reserve"])


class TestWaitLimit:
    def test_max_wait_needs_before_pivot_and_a_positive_number(self):
        def handler(ctx, error): ...

        with pytest.raises(SagaDefinitionError, match="before_pivot"):
            forward_recovery("x", max_wait=10)(handler)
        with pytest.raises(SagaDefinitionError, match="max_wait"):
            forward_recovery("x", before_pivot=True, max_wait=-1)(handler)

    async def _stopped_since(self, layout: Layout, world: World, seconds: float) -> None:
        await stop(world, layout, max_wait=60)
        record = await layout.storage.load_saga_state("o-1")
        record["updated_at"] = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
        layout.storage._sagas["o-1"].update(updated_at=record["updated_at"])

    async def test_a_worker_compensates_a_saga_past_its_wait(self):
        world, layout = World(), Layout(storage=InMemorySagaStorage())
        saga = order(world, layout, max_wait=60)
        await self._stopped_since(layout, world, 30)
        worker = RecoveryWorker([type(saga)], config=saga._config)
        assert await worker.run_once() == []  # still within its wait
        layout.storage._sagas["o-1"]["updated_at"] = (
            datetime.now(UTC) - timedelta(seconds=90)
        ).isoformat()
        (done,) = await worker.run_once()
        assert (done.saga_id, done.outcome) == ("o-1", COMPENSATED)
        assert "max_wait" in done.detail
        assert world.calls[-1] == "undo reserve"
        assert await layout.status() == "rolled_back"
        assert await worker.run_once() == []

    async def test_a_worker_compensates_a_unified_saga_past_its_wait(self):
        """The stop and the time it was stored are read from the log (3.0)."""
        world, layout = World(), Layout(log=InMemorySagaLogStore())
        saga = order(world, layout, max_wait=60)
        await stop(world, layout, max_wait=60)
        worker = RecoveryWorker([type(saga)], config=saga._config)
        assert await worker.run_once() == []  # still within its wait
        ((key, stored),) = layout.log._transactions.items()
        past = datetime.now(UTC) - timedelta(seconds=90)
        layout.log._transactions[key] = replace(stored, updated_at=past)
        (done,) = await worker.run_once()
        assert (done.saga_id, done.outcome) == ("o-1", COMPENSATED)
        assert world.calls[-1] == "undo reserve"
        assert await layout.status() == "rolled_back"

    async def test_a_unified_saga_without_a_limit_waits(self):
        world, layout = World(), Layout(log=InMemorySagaLogStore())
        saga = order(world, layout)
        await stop(world, layout)
        ((key, stored),) = layout.log._transactions.items()
        layout.log._transactions[key] = replace(stored, updated_at=datetime(2000, 1, 1, tzinfo=UTC))
        assert await RecoveryWorker([type(saga)], config=saga._config).run_once() == []

    async def test_without_a_limit_or_after_a_pivot_it_waits(self):
        world, layout = World(), Layout(storage=InMemorySagaStorage())
        await stop(world, layout, pivot_first=True)
        layout.storage._sagas["o-1"]["updated_at"] = "2000-01-01T00:00:00+00:00"
        saga = order(world, layout, pivot_first=True)
        assert await RecoveryWorker([type(saga)], config=saga._config).run_once() == []


class TestCli:
    @pytest.fixture
    def stopped(self, tmp_path, monkeypatch):
        path = str(tmp_path / "sagas.db")
        world = World()
        monkeypatch.setitem(_CLI, "path", path)
        monkeypatch.setitem(_CLI, "world", world)

        async def run() -> None:
            layout = Layout(storage=SQLiteSagaStorage(path))
            try:
                await stop(world, layout)
            finally:
                await layout.storage.close()

        asyncio.run(run())
        world.calls.clear()
        return path

    def test_show_says_it_can_be_compensated(self, stopped):
        result = CliRunner().invoke(cli, ["saga", "show", "o-1", "--storage-url", _url(stopped)])
        assert result.exit_code == 0, result.output
        assert "validate: resume, resolve or compensate it" in result.output

    def test_list_marks_it_undoable(self, stopped):
        args = ["saga", "list", "--status", "forward_recovery", "--storage-url", _url(stopped)]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert "UNDOABLE" in result.output
        assert "yes" in result.output.splitlines()[1].split()

    def test_compensate(self, stopped):
        args = ["saga", "compensate", "o-1", "--saga", f"{__name__}:cli_saga", "--by", "ops"]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert "compensated: rolled_back" in result.output
        assert _CLI["world"].calls == ["undo reserve"]
        again = CliRunner().invoke(cli, args)
        assert again.exit_code != 0
        assert "not forward_recovery" in again.output


_CLI: dict[str, Any] = {}


def _url(path: str) -> str:
    return f"sqlite:///{path}"


def cli_saga() -> Saga:
    """The order saga over the stopped saga's SQLite store, for ``--saga``."""
    return order(_CLI["world"], Layout(storage=SQLiteSagaStorage(_CLI["path"])))


class TestWaitLimitEdges:
    async def test_no_storage_no_pass(self):
        config = SagaConfig()
        config.storage = None  # the field is optional; the default fills it in
        assert await RecoveryWorker([], config=config).run_once() == []

    async def test_a_saga_of_a_class_it_does_not_run_is_left(self):
        world, layout = World(), Layout(storage=InMemorySagaStorage())
        await stop(world, layout, max_wait=60)
        layout.storage._sagas["o-1"]["updated_at"] = "2000-01-01T00:00:00+00:00"
        saga = order(world, layout, max_wait=60)
        assert await RecoveryWorker([], config=saga._config).run_once() == []
        assert await layout.status() == "forward_recovery"

    async def test_a_saga_decided_meanwhile_is_left(self, monkeypatch):
        from sagaz.core.storage.saga_log import NotAwaitingRecoveryError

        world, layout = World(), Layout(storage=InMemorySagaStorage())
        await stop(world, layout, max_wait=60)
        layout.storage._sagas["o-1"]["updated_at"] = "2000-01-01T00:00:00"  # naive: UTC
        saga = order(world, layout, max_wait=60)

        async def decided(self, *args, **kwargs):
            msg = "a person decided first"
            raise NotAwaitingRecoveryError(msg)

        monkeypatch.setattr(type(saga), "compensate_stopped", decided)
        assert await RecoveryWorker([type(saga)], config=saga._config).run_once() == []

    def test_a_record_without_a_time_has_waited_nothing(self):
        from sagaz.core.recovery_worker import _waited

        assert _waited({}) == 0.0

    async def test_a_failed_pass_is_logged_and_the_worker_goes_on(self, monkeypatch, caplog):
        worker = RecoveryWorker([], interval=0.01)
        passes = 0

        async def failing() -> list:
            nonlocal passes
            passes += 1
            if passes >= 2:
                worker.stop()
            msg = "storage down"
            raise ConnectionError(msg)

        monkeypatch.setattr(worker, "run_once", failing)
        await worker.run()
        assert passes == 2
        assert "Recovery pass failed" in caplog.text
