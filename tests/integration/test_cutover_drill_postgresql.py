"""The 3.0.0 cutover drill on PostgreSQL (#701), as docs/releases/migrating-to-3.0.md runs it.

A 2.x database (orchestrated sagas finished, running and stopped; choreographed
transactions with tracker records and participant state; ``consumer_inbox`` rows) is
backed up, migrated by a ``unify`` that dies part way and is run again, and read and
finished by 3.0 code. The backup is then restored and migrated again, with the same
result. The SQLite drill is ``tests/unit/core/test_cutover_drill.py``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from click.testing import CliRunner

from sagaz import SagaConfig
from sagaz.choreography import ChoreographyEngine, EventBus
from sagaz.choreography.state.saga_log import SagaLogParticipantState
from sagaz.choreography.tracker import status_from_log
from sagaz.cli.app import cli
from sagaz.core.recovery_worker import COMPENSATED, Recovered, RecoveryWorker
from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage
from sagaz.core.storage.event_store._summary import load_projection
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.migrate import check, open_old_tables, unify
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from sagaz.core.tenant import system_scope, tenant_scope
from tests.old_layout import consumer_inbox
from tests.old_layout.event_store_postgresql import PostgreSQLEventStore
from tests.old_layout.participant_state_postgresql import PostgreSQLParticipantState
from tests.unit.core.test_cutover_drill import RAN, OrderSaga, left_by_2x
from tests.unit.core.test_saga_log_migration import fill_old_layout
from tests.unit.core.test_unify_choreography import (
    assert_resumed,
    resumed_in_3_0,
    stopped_in_2x_with,
)
from tests.unit.test_choreography_compensation import Inventory, Orders

asyncpg = pytest.importorskip("asyncpg")
psycopg2 = pytest.importorskip("psycopg2")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

INBOX = (str(uuid4()), str(uuid4()))


class Server:
    """Databases on the test server: create, copy (the backup), drop."""

    def __init__(self, base: str) -> None:
        self.base = base

    def admin(self, sql: str) -> None:
        conn = psycopg2.connect(self.base)
        conn.autocommit = True
        try:
            conn.cursor().execute(sql)
        finally:
            conn.close()

    def url(self, name: str) -> str:
        return self.base.rsplit("/", 1)[0] + f"/{name}"


@pytest.fixture
def server(postgres_container):
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    return Server(base)


@pytest.fixture
def names(server):
    name = f"sagaz_drill_{uuid4().hex[:8]}"
    yield name, f"{name}_backup"
    for each in (name, f"{name}_backup"):
        server.admin(f"DROP DATABASE IF EXISTS {each} WITH (FORCE)")


async def build_2x(url: str) -> None:
    """What a 2.x deployment leaves once its writers stopped."""
    state = PostgreSQLParticipantState(url)
    async with PostgreSQLSagaStorage(url) as storage, PostgreSQLEventStore(url) as events:
        await fill_old_layout(storage, events, state)
        await left_by_2x(storage)
    await state.close()
    conn = await asyncpg.connect(url)
    try:
        await consumer_inbox.create(conn, "public")
        await consumer_inbox.insert(conn, "public", "billing", INBOX[0])
        await consumer_inbox.insert(conn, "public", "billing", INBOX[1], "acme")
    finally:
        await conn.close()


def unify_output(url: str) -> str:
    result = CliRunner().invoke(cli, ["migrate", "unify", "--source", url, "--batch-size", "2"])
    assert result.exit_code == 0, result.output
    return result.output


class DyingLog(PostgreSQLSagaLogStore):
    """Dies after *writes* writes, like a ``unify`` process killed part way."""

    def __init__(self, url: str, writes: int) -> None:
        super().__init__(url)
        self.left = writes

    async def write(self, batch):
        if self.left == 0:
            msg = "the process was killed"
            raise ConnectionError(msg)
        self.left -= 1
        return await super().write(batch)


def unified(url: str) -> None:
    assert "Checked: every item is in the unified saga log." in unify_output(url)


async def shape(url: str) -> tuple[dict, dict, dict]:
    """What the log holds: the status events ``unify`` adds get a new id each copy."""
    async with PostgreSQLSagaLogStore(url) as log:
        with system_scope():
            return await _shape(log)


async def _shape(log: PostgreSQLSagaLogStore) -> tuple[dict, dict, dict]:
    found = {t.transaction_id: t for t in await log.list_transactions()}
    return (
        {tid: (t.status, t.tenant_id) for tid, t in found.items()},
        {tid: [(e.event_type, e.kind, e.source) for e in await log.events(tid)] for tid in found},
        {tid: sorted(a.activity_id for a in await log.activities(tid)) for tid in found},
    )


async def interrupted_then_finished(url: str) -> None:
    async with PostgreSQLSagaStorage(url) as storage:
        source = open_old_tables(url, batch_size=2)
        async with DyingLog(url, writes=5) as log:
            with pytest.raises(ConnectionError):
                await unify(storage, log, source)
            assert await check(storage, log, source)  # the check names what is missing
    await asyncio.to_thread(unified, url)  # the operator runs it again


async def finish_with_3_0(url: str) -> None:
    """3.0 code reads the history and finishes what the 2.x processes left."""
    async with PostgreSQLSagaStorage(url) as storage, PostgreSQLSagaLogStore(url) as log:
        projection = await load_projection(SagaLogEventStore(log), "orch-ok")
        assert projection is not None
        assert projection.status == "completed"
        with system_scope():
            tracked = await status_from_log(log, "c-bad")
        assert tracked is not None
        assert tracked.status == "rolled_back"
        assert not await log.claim_delivery("billing", INBOX[0])  # the inbox moved over
        with tenant_scope("acme"):
            assert not await log.claim_delivery("billing", INBOX[1])

        config = SagaConfig(storage=storage, saga_log=log, use_step_statechart=True)
        done = await RecoveryWorker([OrderSaga], config=config).run_once()
        assert done == [Recovered("orch-run", "order", COMPENSATED, "rolled_back")]
        resumed = await OrderSaga(config=config).resume_forward("orch-stop", resumed_by="ops")
        assert resumed["charged"] == 40

        engine = ChoreographyEngine(EventBus(), saga_log=log)
        inventory = Inventory()
        engine.register(Orders(name="orders"))
        engine.register(inventory)
        await engine.start()
        try:
            assert await engine.deadlines.expire(datetime.now(UTC) + timedelta(days=1)) == 1
            assert engine.relay is not None
            await engine.relay.relay()
        finally:
            await engine.stop()
        assert inventory.released == ["c-late"]
    assert RAN == ["release", "charge"]


async def steps_and_deadline(url: str) -> tuple[dict, object]:
    """orch-run's step statuses and c-late's deadline: what 3.0 changed after the copy."""
    async with PostgreSQLSagaLogStore(url) as log:
        steps = {a.activity_id: a.status for a in await log.activities("orch-run")}
        return steps, await log.deadline("orders", "c-late")


async def test_backup_unify_interrupted_finish_with_3_0_restore_and_unify_again(server, names):
    RAN.clear()
    name, backup = names
    url = server.url(name)
    server.admin(f"CREATE DATABASE {name}")
    await build_2x(url)
    # The backup, taken after the writers stopped (a dump works the same way).
    server.admin(f"CREATE DATABASE {backup} TEMPLATE {name}")

    await interrupted_then_finished(url)
    first = await shape(url)
    assert first[0]["orch-run"] == ("executing", "default")
    await finish_with_3_0(url)

    # Run again after 3.0 wrote: what 3.0 wrote is kept, and the ended deadline stays gone.
    after = await steps_and_deadline(url)
    rerun = await asyncio.to_thread(unify_output, url)
    assert "Checked: every item is in the unified saga log." in rerun
    assert "left as they are" in rerun
    assert await steps_and_deadline(url) == after
    assert after[1] is None

    # The rollback: the backup back in place, then the copy made again.
    server.admin(f"DROP DATABASE {name} WITH (FORCE)")
    server.admin(f"CREATE DATABASE {name} TEMPLATE {backup}")
    await asyncio.to_thread(unified, url)
    assert await shape(url) == first  # what 3.0 wrote after the backup is lost


async def test_stops_are_copied_and_resumed_by_3_0_and_a_rerun_keeps_the_answer(server, names):
    """A 2.x open stop, an answered one and the deadline the open one suspended (#665)."""
    name, _ = names
    url = server.url(name)
    server.admin(f"CREATE DATABASE {name}")
    async with PostgreSQLSagaStorage(url) as storage:
        stop_id = await stopped_in_2x_with(PostgreSQLParticipantState(url), storage)
    await asyncio.to_thread(unified, url)
    async with PostgreSQLSagaLogStore(url) as log:
        assert_resumed(*await resumed_in_3_0(log, stop_id))
    rerun = await asyncio.to_thread(unify_output, url)
    assert "Checked: every item is in the unified saga log." in rerun
    async with PostgreSQLSagaLogStore(url) as log:
        state = SagaLogParticipantState(log)
        (shipping,) = await state.stops("shipping", "t-1")
        deadline = await state.deadline("orders", "t-1")
    assert (shipping.open, shipping.answer) == (False, "resume")
    assert deadline is not None
    assert deadline.suspended_at is None
