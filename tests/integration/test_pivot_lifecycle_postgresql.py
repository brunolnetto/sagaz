"""The pivot lifecycle on the PostgreSQL saga log (#720, docs/reference/saga-lifecycle.md).

The two new statuses as transaction rows, and the migration that lets
``saga_log_event.kind`` hold ``pivot``. Each test runs in a database of its own: a
shared one may already be migrated.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.events import SagaPartiallyCommitted, SagaStarted, SagaStoppedForRecovery
from sagaz.core.storage.saga_log import (
    PIVOT_NOTICE,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    Transaction,
)
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

OLD_CHECK = "CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated'))"


@pytest.fixture
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_pivot_{uuid4().hex[:8]}"

    def admin(sql: str) -> None:
        conn = psycopg2.connect(base)
        conn.autocommit = True
        try:
            conn.cursor().execute(sql)
        finally:
            conn.close()

    admin(f"CREATE DATABASE {name}")
    yield base.rsplit("/", 1)[0] + f"/{name}"
    admin(f"DROP DATABASE {name} WITH (FORCE)")


async def opened(url: str) -> PostgreSQLSagaLogStore:
    store = PostgreSQLSagaLogStore(url)
    await store._get_pool()  # applies the schema
    return store


async def sql(url: str, *statements: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        for statement in statements:
            await conn.execute(statement)
    finally:
        await conn.close()


async def kind_checks(url: str) -> list[tuple[str, str, bool]]:
    conn = await asyncpg.connect(url)
    try:
        rows = await conn.fetch(
            "SELECT conname, pg_get_constraintdef(oid) AS def, convalidated FROM pg_constraint"
            " WHERE conrelid = 'saga_log_event'::regclass AND contype = 'c'"
        )
    finally:
        await conn.close()
    return sorted((r["conname"], r["def"], r["convalidated"]) for r in rows)


async def make_old(url: str, name: str = "saga_log_event_kind_check") -> None:
    """Give the log the CHECK a release before #720 created, and a pivot notice it wrote."""
    store = await opened(url)
    await store.close()
    await sql(
        url,
        "ALTER TABLE saga_log_event DROP CONSTRAINT saga_log_event_kind_check",
        f"ALTER TABLE saga_log_event ADD CONSTRAINT {name} {OLD_CHECK}",
    )
    store = await opened(url)  # the DDL's version is current: it does not run
    try:
        await store.write(
            LogWrite(
                transaction=Transaction("t-1", "order.placed", Coordination.CHOREOGRAPHED),
                events=[
                    LogEvent("t-1", "order.placed", EventKind.BUSINESS, source="orders"),
                    LogEvent("t-1", PIVOT_NOTICE, EventKind.BUSINESS, source="payments"),
                ],
            )
        )
    finally:
        await store.close()
    # As if an older DDL had been applied: the next store to open runs this one.
    await sql(url, "DELETE FROM sagaz_schema_version WHERE component = 'saga_log'")


def allows_pivot(checks: list[tuple[str, str, bool]]) -> bool:
    return [(n, "'pivot'" in d, v) for n, d, v in checks] == [
        ("saga_log_event_kind_check", True, False)  # NOT VALID: no scan
    ]


class TestMigration:
    @pytest.mark.parametrize("old_name", ["saga_log_event_kind_check", "kind_values"])
    async def test_an_old_check_is_replaced_and_old_rows_still_read(self, database_url, old_name):
        await make_old(database_url, old_name)
        assert [n for n, _d, _v in await kind_checks(database_url)] == [old_name]
        store = await opened(database_url)  # migrates
        try:
            assert allows_pivot(await kind_checks(database_url))
            placed, notice = await store.events("t-1")
            assert (notice.kind, notice.is_pivot_notice) == (EventKind.BUSINESS, True)
            assert placed.classified_kind == EventKind.BUSINESS
            await store.write(
                LogWrite(events=[LogEvent("t-1", PIVOT_NOTICE, EventKind.PIVOT, source="p")])
            )
            assert (await store.events("t-1"))[-1].kind == EventKind.PIVOT
        finally:
            await store.close()
        with pytest.raises(asyncpg.CheckViolationError):
            await sql(
                database_url,
                "INSERT INTO saga_log_event (transaction_id, sequence, event_id, event_type,"
                " kind, occurred_at) VALUES ('t-1', 99, 'x', 'x', 'bogus', now())",
            )

    async def test_running_it_twice_changes_nothing(self, database_url):
        await make_old(database_url)
        store = await opened(database_url)
        await store.close()
        migrated = await kind_checks(database_url)
        await sql(database_url, "DELETE FROM sagaz_schema_version WHERE component = 'saga_log'")
        store = await opened(database_url)  # the DDL runs again
        await store.close()
        assert await kind_checks(database_url) == migrated
        assert allows_pivot(migrated)

    async def test_a_new_database_gets_the_new_check(self, database_url):
        store = await opened(database_url)
        await store.close()
        checks = await kind_checks(database_url)
        assert [(n, "'pivot'" in d) for n, d, _v in checks] == [("saga_log_event_kind_check", True)]


class TestTransitions:
    async def test_partially_committed_ends_and_forward_recovery_stays_open(self, database_url):
        log = await opened(database_url)
        store = SagaLogEventStore(log)
        failure = {"failed_step": "ship", "error_type": "E", "error_message": "m"}
        try:
            for tid, last in (
                ("s-1", SagaPartiallyCommitted("s-1", saga_name="o", pivot_steps=["charge"])),
                ("s-2", SagaStoppedForRecovery("s-2", saga_name="o", reason="retries_exhausted")),
            ):
                await store.append(SagaStarted(tid, saga_name="o", initial_context={"n": 1}))
                await store.append(type(last)(tid, saga_name="o", **{**last.payload, **failure}))
            ended = await log.get_transaction("s-1")
            stopped = await log.get_transaction("s-2")
        finally:
            await log.close()
        assert ended is not None
        assert stopped is not None
        assert (ended.status, ended.ended_at is not None, ended.context) == (
            "partially_committed",
            True,
            {"n": 1},
        )
        assert (stopped.status, stopped.ended_at, stopped.context) == (
            "forward_recovery",
            None,
            {"n": 1},
        )
        assert stopped.updated_at >= stopped.started_at
