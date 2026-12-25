"""``unify`` reads the old layout in batches, can be run again after a failure, and checks
its copy (#698)."""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from uuid import uuid4

import pytest

from sagaz.core.storage.backends.sqlite import saga as sqlite_saga
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log._old_tables import (
    ListedOldTables,
    OldTables,
    PostgreSQLOldTables,
    SQLiteOldTables,
    open_old_tables,
    streams,
)
from sagaz.core.storage.saga_log.migrate import check, unify
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import system_scope
from tests.unit.core.test_saga_log_migration import _read, build_old_layout, migrate

PG_URL = os.environ.get("SAGAZ_TEST_POSTGRES_URL")


@pytest.fixture
def old_db(tmp_path):
    path = str(tmp_path / "sagaz.db")
    asyncio.run(build_old_layout(path))
    return path


def copy_of(path: str, name: str) -> str:
    target = str(Path(path).parent / name)
    shutil.copy(path, target)
    return target


async def shape_of(path: str) -> tuple[dict, dict, dict]:
    """What a copy holds; the status events ``unify`` adds get a new id each copy."""
    transactions, events, activities, _ = await _read(path)
    return (
        {tid: (t.status, t.tenant_id) for tid, t in transactions.items()},
        {tid: [(e.event_type, e.kind, e.source) for e in evs] for tid, evs in events.items()},
        {tid: sorted(a.activity_id for a in acts) for tid, acts in activities.items()},
    )


def shape(path: str) -> tuple[dict, dict, dict]:
    return asyncio.run(shape_of(path))


def test_one_row_per_batch_copies_what_the_default_does(old_db):
    small = copy_of(old_db, "small.db")
    assert migrate(old_db).exit_code == 0
    result = migrate(small, "--batch-size", "1")
    assert result.exit_code == 0, result.output
    assert "Checked: every item is in the unified saga log." in result.output
    assert shape(small) == shape(old_db)


def test_the_batch_size_must_be_positive(old_db):
    result = migrate(old_db, "--batch-size", "0")
    assert result.exit_code == 2
    with pytest.raises(ValueError, match="at least 1"):
        OldTables(0)


async def test_a_stream_spanning_batches_is_copied_whole():
    rows = [
        {"tenant_id": "default", "saga_id": "b", "sequence": 1},
        {"tenant_id": "default", "saga_id": "a", "sequence": 2},
        {"tenant_id": "default", "saga_id": "a", "sequence": 1},
        {"tenant_id": "acme", "saga_id": "a", "sequence": 1},
    ]
    source = ListedOldTables({"saga_events": rows}, batch_size=1)
    got = [
        [(r["tenant_id"], r["saga_id"], r["sequence"]) for r in s] async for s in streams(source)
    ]
    assert got == [
        [("acme", "a", 1)],
        [("default", "a", 1), ("default", "a", 2)],
        [("default", "b", 1)],
    ]


async def test_sqlite_reads_each_table_in_pages(old_db):
    source = SQLiteOldTables(old_db, batch_size=2)
    batches = [b async for b in source.batches("choreography_deliveries")]
    every = [r async for b in SQLiteOldTables(old_db).batches("choreography_deliveries") for r in b]
    assert len(batches) > 1
    assert all(len(b) <= 2 for b in batches)
    assert [r for b in batches for r in b] == every
    assert "sagaz_rowid" not in every[0]
    assert [b async for b in source.batches("no_such_table")] == []
    events = [r async for b in source.batches("saga_events") for r in b]
    keys = [(r["tenant_id"], r["saga_id"], r["sequence"]) for r in events]
    assert keys == sorted(keys)


async def test_unsupported_urls_have_no_old_tables():
    source = open_old_tables("redis://localhost")
    assert [b async for b in source.batches("saga_events")] == []


class FailingLog(SQLiteSagaLogStore):
    """Stops after *writes* writes, like a process that dies part way."""

    def __init__(self, path: str, writes: int) -> None:
        super().__init__(path)
        self.left = writes

    async def write(self, batch):
        if self.left == 0:
            msg = "the process died"
            raise ConnectionError(msg)
        self.left -= 1
        return await super().write(batch)


async def test_a_run_that_stopped_part_way_is_finished_by_running_it_again(old_db):
    clean = copy_of(old_db, "clean.db")
    async with SQLiteSagaStorage(clean) as storage, SQLiteSagaLogStore(clean) as log:
        await unify(storage, log, SQLiteOldTables(clean))

    async with SQLiteSagaStorage(old_db) as storage:
        source = SQLiteOldTables(old_db, batch_size=2)
        async with FailingLog(old_db, writes=4) as log:
            with pytest.raises(ConnectionError):
                await unify(storage, log, source)
            assert await check(storage, log, source)  # something is missing
        async with SQLiteSagaLogStore(old_db) as log:
            await unify(storage, log, source)
            assert await check(storage, log, source) == {}
    assert await shape_of(old_db) == await shape_of(clean)


async def test_the_check_names_what_is_missing(old_db):
    async with SQLiteSagaStorage(old_db) as storage:
        missing = await check(storage, InMemorySagaLogStore(), SQLiteOldTables(old_db))
    assert missing["orchestrated transactions"] == 2
    assert missing["choreographed transactions"] == 3
    assert {"events", "actions", "markers", "deadlines", "snapshots"} <= set(missing)
    assert "deliveries" not in missing  # a delivery is only tested by claiming it


def test_the_cli_exits_1_when_the_copy_is_incomplete(old_db, monkeypatch):
    async def incomplete(*args, **kwargs):
        return {"events": 3}

    monkeypatch.setattr("sagaz.core.storage.saga_log.migrate.check", incomplete)
    result = migrate(old_db)
    assert result.exit_code == 1
    assert "Missing from the unified saga log after the copy:" in result.stderr
    assert "events: 3" in result.stderr
    assert migrate(old_db, "--no-verify").exit_code == 0


async def test_progress_is_reported_every_so_many_items():
    rows = [{"consumer_name": "billing", "event_id": f"e-{n}"} for n in range(5)]
    seen: list[tuple[str, int]] = []
    async with SQLiteSagaStorage(":memory:") as storage:
        report = await unify(
            storage,
            InMemorySagaLogStore(),
            ListedOldTables({"consumer_inbox": rows}, batch_size=2),
            progress=lambda kind, count: seen.append((kind, count)),
        )
    assert report.counts["deliveries"] == 5
    assert seen == []  # under progress_every
    report.progress_every = 2
    report.progress = lambda kind, count: seen.append((kind, count))
    report.add("deliveries", 2)
    assert seen == [("deliveries", 7)]


async def test_sqlite_export_reads_in_pages_and_lets_writes_through(tmp_path, monkeypatch):
    monkeypatch.setattr(sqlite_saga, "EXPORT_PAGE", 2)
    path = str(tmp_path / "sagas.db")
    async with SQLiteSagaStorage(path) as storage, SQLiteSagaLogStore(path) as log:
        for n in range(5):
            await storage.save_saga_state(f"s-{n}", "Order", "completed", [], {})
        exported = []
        with system_scope():
            async for record in storage.export_all():
                exported.append(record["saga_id"])
                await log.save_cursor("export", record["saga_id"])  # a write to the same file
        assert exported == [f"s-{n}" for n in range(5)]
        assert await log.load_cursor("export") == "s-4"


@pytest.mark.skipif(not PG_URL, reason="no PostgreSQL")
async def test_postgresql_streams_each_table_through_a_cursor():
    import asyncpg

    schema = f"old_{uuid4().hex[:8]}"
    conn = await asyncpg.connect(PG_URL)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await conn.execute(
            f"CREATE TABLE {schema}.saga_events (tenant_id TEXT, saga_id TEXT, sequence INT)"
        )
        await conn.executemany(
            f"INSERT INTO {schema}.saga_events VALUES ($1, $2, $3)",
            [("default", "b", 1), ("default", "a", 2), ("acme", "a", 1), ("default", "a", 1)],
        )
        url = f"{PG_URL}{'&' if '?' in PG_URL else '?'}search_path={schema}"
        source = PostgreSQLOldTables(url, batch_size=3)
        batches = [b async for b in source.batches("saga_events")]
        assert [len(b) for b in batches] == [3, 1]
        keys = [(r["tenant_id"], r["saga_id"], r["sequence"]) for b in batches for r in b]
        assert keys == sorted(keys)
        assert [b async for b in source.batches("consumer_inbox")] == []  # no such table
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()


@pytest.mark.skipif(not PG_URL, reason="no PostgreSQL")
@pytest.mark.parametrize("tenancy", [True, False])
async def test_postgresql_consumer_inbox_rows_become_deliveries(tenancy):
    """2.x inbox rows, written with plain SQL, are claimed in ``saga_delivery`` (#700)."""
    import asyncpg

    from sagaz.core.tenant import tenant_scope
    from tests.old_layout import consumer_inbox

    schema = f"old_{uuid4().hex[:8]}"
    first, second = str(uuid4()), str(uuid4())
    conn = await asyncpg.connect(PG_URL)
    try:
        await conn.execute(f"CREATE SCHEMA {schema}")
        await consumer_inbox.create(conn, schema, tenancy=tenancy)
        await consumer_inbox.insert(conn, schema, "billing", first)
        await consumer_inbox.insert(conn, schema, "billing", second, "acme" if tenancy else None)
        url = f"{PG_URL}{'&' if '?' in PG_URL else '?'}search_path={schema}"
        log = InMemorySagaLogStore()
        async with SQLiteSagaStorage(":memory:") as storage:
            report = await unify(storage, log, PostgreSQLOldTables(url))
        assert report.counts["deliveries"] == 2
        assert not await log.claim_delivery("billing", first)
        with tenant_scope("acme" if tenancy else "default"):
            assert not await log.claim_delivery("billing", second)
        if tenancy:  # the acme row is not the default tenant's
            assert await log.claim_delivery("billing", second)
    finally:
        await conn.execute(f"DROP SCHEMA {schema} CASCADE")
        await conn.close()
