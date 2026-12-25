"""The 3.0.0 cutover drill on SQLite (#701): a 2.x database, ``unify``, then 3.0 code.

docs/releases/migrating-to-3.0.md is the runbook these tests follow. The database holds
what a 2.x deployment leaves when its writers stop: finished and running orchestrated
sagas, one stopped for forward recovery, choreographed transactions with the tracker's
records and participant state, and one transaction still waiting on its deadline. After
``sagaz migrate unify`` reports its check as passed, 3.0 code reads the history and
finishes what the 2.x processes left. The restore drill puts the backup back and
migrates again; the mixed-version tests show what happens to 2.x writes made after the
copy (project/planning/unified-layout-cutover.md, Decision 1: stop the writers first).
"""

from __future__ import annotations

import asyncio
import shutil
from datetime import UTC, datetime, timedelta

import pytest
from click.testing import CliRunner

from sagaz import Saga, SagaConfig, action, compensate
from sagaz.choreography import ChoreographyEngine, EventBus
from sagaz.choreography.tracker import status_from_log
from sagaz.cli.app import cli
from sagaz.core.recovery_worker import COMPENSATED, Recovered, RecoveryWorker
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.event_store._summary import load_projection
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.migrate import check, open_old_tables
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import system_scope
from sagaz.core.types import SagaStatus
from tests.unit.core.test_saga_log_migration import build_old_layout, migrate
from tests.unit.core.test_saga_log_migration_batches import shape_of
from tests.unit.test_choreography_compensation import Inventory, Orders

RAN: list[str] = []


class OrderSaga(Saga):
    """The 3.0 code of the ``order`` saga the 2.x processes ran (reserve -> charge)."""

    saga_name = "order"

    @action("reserve")
    async def reserve(self, ctx):
        RAN.append("reserve")
        return {"reserved": ctx["order_id"]}

    @compensate("reserve")
    async def release(self, ctx):
        RAN.append("release")

    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx):
        RAN.append("charge")
        return {"charged": 40}

    @compensate("charge")
    async def refund(self, ctx):
        RAN.append("refund")


RESERVED = {"name": "reserve", "status": "completed"}


async def left_by_2x(storage) -> None:
    """Runs a 2.x process left open: one died in ``charge``, two stopped there."""
    await storage.save_saga_state(
        "orch-run", "order", SagaStatus.EXECUTING,
        [RESERVED, {"name": "charge", "status": "pending"}], {"order_id": "o-3"},
    )  # fmt: skip
    for saga_id in ("orch-stop", "orch-stop-2"):
        await storage.save_saga_state(
            saga_id, "order", SagaStatus.FORWARD_RECOVERY,
            [RESERVED, {"name": "charge", "status": "failed", "error": "timeout"}],
            {"order_id": saga_id},
            metadata={"forward_recovery": {"failed_step": "charge", "reversible": False}},
        )  # fmt: skip


async def build_2x(path: str) -> None:
    await build_old_layout(path)
    async with SQLiteSagaStorage(path) as storage:
        await left_by_2x(storage)


@pytest.fixture
def old_db(tmp_path):
    RAN.clear()
    path = str(tmp_path / "sagaz.db")
    asyncio.run(build_2x(path))
    return path


def sagaz(*args: str):
    return CliRunner().invoke(cli, list(args))


def unified(path: str) -> None:
    result = migrate(path)
    assert result.exit_code == 0, result.output
    assert "Checked: every item is in the unified saga log." in result.output


async def recover(path: str) -> list[Recovered]:
    """A 3.0 ``RecoveryWorker``: the run leases in the saga storage, runs in the log."""
    async with SQLiteSagaStorage(path) as storage, SQLiteSagaLogStore(path) as log:
        config = SagaConfig(storage=storage, saga_log=log, use_step_statechart=True)
        return await RecoveryWorker([OrderSaga], config=config).run_once()


async def statuses(path: str) -> dict[str, str]:
    async with SQLiteSagaLogStore(path) as log:
        with system_scope():
            return {t.transaction_id: t.status for t in await log.list_transactions()}


class TestTheDrill:
    def test_3_0_reads_the_history(self, old_db):
        unified(old_db)
        url = f"sqlite://{old_db}"
        shown = sagaz("saga", "show", "orch-ok", "--saga-log-url", url)
        assert shown.exit_code == 0, shown.output
        assert "completed" in shown.output
        assert "reserve" in shown.output
        stopped = sagaz("saga", "list", "--status", "forward_recovery", "--saga-log-url", url)
        assert "orch-stop" in stopped.output
        assert "orch-stop-2" in stopped.output
        bad = sagaz("saga", "show", "orch-bad", "--saga-log-url", url, "--tenant", "acme")
        assert "rolled_back" in bad.output

        async def read():
            async with SQLiteSagaLogStore(old_db) as log:
                projection = await load_projection(SagaLogEventStore(log), "orch-ok")
                assert projection is not None
                assert (projection.status, sorted(projection.steps)) == (
                    "completed",
                    ["charge", "reserve"],
                )
                with system_scope():
                    tracked = await status_from_log(log, "c-bad")
                assert tracked is not None
                assert (tracked.status, tracked.participants) == (
                    "rolled_back",
                    ["orders", "inventory"],
                )

        asyncio.run(read())

    def test_a_recovery_worker_compensates_the_run_a_2x_process_left(self, old_db):
        unified(old_db)
        done = asyncio.run(recover(old_db))
        assert done == [Recovered("orch-run", "order", COMPENSATED, "rolled_back")]
        assert RAN == ["release"]  # the 2.x reservation, undone by 3.0 code
        assert asyncio.run(statuses(old_db))["orch-run"] == "rolled_back"

    def test_the_stopped_runs_are_resumed_and_resolved(self, old_db):
        unified(old_db)

        async def resume():
            async with SQLiteSagaStorage(old_db) as storage, SQLiteSagaLogStore(old_db) as log:
                saga = OrderSaga(config=SagaConfig(storage=storage, saga_log=log))
                assert await saga.pending_steps("orch-stop") == ["charge"]
                return await saga.resume_forward("orch-stop", resumed_by="ops")

        assert asyncio.run(resume())["charged"] == 40
        assert RAN == ["charge"]  # reserve completed under 2.x and does not run again
        resolved = sagaz(
            "saga", "resolve", "orch-stop-2", "--resolution", "partially_committed",
            "--by", "ops", "--saga-log-url", f"sqlite://{old_db}",
        )  # fmt: skip
        assert resolved.exit_code == 0, resolved.output
        found = asyncio.run(statuses(old_db))
        assert (found["orch-stop"], found["orch-stop-2"]) == ("completed", "partially_committed")

    def test_a_3_0_participant_compensates_what_a_2x_participant_did(self, old_db):
        """c-late waits on its deadline; 3.0 expires it and Inventory undoes its 2.x work."""
        unified(old_db)

        async def expire():
            async with SQLiteSagaLogStore(old_db) as log:
                engine = ChoreographyEngine(EventBus(), saga_log=log)
                inventory = Inventory()
                engine.register(Orders(name="orders"))
                engine.register(inventory)
                await engine.start()
                try:
                    later = datetime.now(UTC) + timedelta(days=1)
                    assert await engine.deadlines.expire(later) == 1
                    assert engine.relay is not None
                    await engine.relay.relay()
                finally:
                    await engine.stop()
                with system_scope():
                    tracked = await status_from_log(log, "c-late")
                assert tracked is not None
                return inventory.released, tracked.status

        assert asyncio.run(expire()) == (["c-late"], "rolled_back")

    def test_restore_the_backup_and_migrate_again(self, old_db):
        backup = old_db + ".backup"
        shutil.copy(old_db, backup)  # after the writers stopped, before unify
        unified(old_db)
        first = asyncio.run(shape_of(old_db))
        asyncio.run(recover(old_db))  # a 3.0 process writes after the copy

        shutil.copy(backup, old_db)  # the rollback: the backup, as it was
        assert asyncio.run(statuses(old_db)) == {}  # the 2.x database has no log yet
        unified(old_db)
        assert asyncio.run(shape_of(old_db)) == first
        # What 3.0 wrote after the backup is gone: the run is open again.
        assert asyncio.run(statuses(old_db))["orch-run"] == "executing"


class TestMixedVersions:
    """2.x writes made after ``unify``: why the cutover stops the writers first."""

    async def _missing(self, path: str):
        async with SQLiteSagaStorage(path) as storage, SQLiteSagaLogStore(path) as log:
            return await check(storage, log, open_old_tables(f"sqlite://{path}"))

    def test_a_saga_a_2x_process_starts_after_the_copy_is_missing_until_a_rerun(self, old_db):
        unified(old_db)

        async def start_one():
            async with SQLiteSagaStorage(old_db) as storage:
                await storage.save_saga_state(
                    "orch-late", "order", SagaStatus.EXECUTING, [], {"order_id": "o-9"}
                )

        asyncio.run(start_one())
        assert asyncio.run(self._missing(old_db)) == {"orchestrated transactions": 1}
        shown = sagaz("saga", "show", "orch-late", "--saga-log-url", f"sqlite://{old_db}")
        assert shown.exit_code == 1  # 3.0 reads the log only
        unified(old_db)
        assert asyncio.run(statuses(old_db))["orch-late"] == "executing"

    def test_a_2x_update_to_a_copied_saga_is_not_carried_over(self, old_db):
        unified(old_db)

        async def finish_it():
            async with SQLiteSagaStorage(old_db) as storage:
                done = [RESERVED, {"name": "charge", "status": "completed"}]
                await storage.save_saga_state(
                    "orch-run", "order", SagaStatus.COMPLETED, done, {"order_id": "o-3"}
                )

        asyncio.run(finish_it())
        assert asyncio.run(self._missing(old_db)) == {}  # the check sees the saga: passed
        unified(old_db)
        assert asyncio.run(statuses(old_db))["orch-run"] == "executing"  # not completed
