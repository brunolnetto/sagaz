"""Stops, the stop claim and the deadline suspension on PostgreSQL (#665, ADR-045).

The contract of tests/unit/test_choreography_stops.py against the PostgreSQL participant
state and the unified state on the PostgreSQL saga log; the claim across replicas (two
pools); and the migrations: the participant state's stops table and suspension column,
and the saga log's ``recovery`` kind. Runs against the PostgreSQL container, or the server
in ``SAGAZ_TEST_POSTGRES_URL``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from uuid import uuid4

import pytest

from sagaz.choreography.state import ParticipantState
from sagaz.choreography.state._stop import RESOLVE, RESUME
from sagaz.choreography.state.postgresql import PostgreSQLParticipantState
from sagaz.choreography.state.unified import UnifiedParticipantState
from sagaz.core.storage.saga_log import (
    PIVOT_NOTICE,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    Transaction,
)
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from tests.unit.test_choreography_stops import (
    NOW,
    TestDeadlineSuspension,
    TestStops,
    stop,
)

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

__all__ = ["TestDeadlineSuspension", "TestStops"]  # the shared contract, on PostgreSQL

#: The CHECK a release before #665 (with #720's pivot) created.
PIVOT_CHECK = "CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated', 'pivot'))"


def _new_database(postgres_container) -> tuple[str, Callable[[], None]]:
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_stop_{uuid4().hex[:8]}"

    def admin(sql: str) -> None:
        conn = psycopg2.connect(base)
        conn.autocommit = True
        try:
            conn.cursor().execute(sql)
        finally:
            conn.close()

    admin(f"CREATE DATABASE {name}")
    return base.rsplit("/", 1)[0] + f"/{name}", lambda: admin(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture(scope="module")
def database_url(postgres_container):
    url, drop = _new_database(postgres_container)
    yield url
    drop()


@pytest.fixture
def fresh_url(postgres_container):
    """A database of its own: a shared one is already migrated."""
    url, drop = _new_database(postgres_container)
    yield url
    drop()


async def sql(url: str, *statements: str) -> list[list[asyncpg.Record]]:
    conn = await asyncpg.connect(url)
    try:
        return [await conn.fetch(statement) for statement in statements]
    finally:
        await conn.close()


def make_state(kind: str, url: str) -> tuple[ParticipantState, Callable[[], Awaitable[None]]]:
    if kind == "state":
        pg_state = PostgreSQLParticipantState(url)
        return pg_state, pg_state.close
    log = PostgreSQLSagaLogStore(url)
    return UnifiedParticipantState(log), log.close


STATE_TABLES = (
    "choreography_actions, choreography_transactions, choreography_deliveries,"
    " choreography_deadlines, choreography_settled, choreography_stops"
)
LOG_TABLES = (
    "saga_transaction, saga_activity, saga_log_event, saga_snapshot, saga_participant,"
    " saga_delivery, saga_deadline, saga_outbox"
)


@pytest.fixture(params=["state", "unified"])
async def state(request, database_url) -> AsyncIterator[ParticipantState]:
    made, close = make_state(request.param, database_url)
    try:
        yield made
    finally:
        await close()
        tables = STATE_TABLES if request.param == "state" else LOG_TABLES
        await sql(database_url, f"TRUNCATE {tables}")


class TestTheClaimAcrossReplicas:
    @pytest.mark.parametrize("kind", ["state", "unified"])
    async def test_two_replicas_answering_one_stop_let_one_win(self, database_url, kind):
        replicas = [make_state(kind, database_url) for _ in range(2)]
        try:
            first, second = replicas[0][0], replicas[1][0]
            await first.record_stop(stop())
            answers = [
                (first if i % 2 else second).answer_stop(
                    "shipping", "t-1", "s-1", f"r-{i}", RESUME if i % 3 else RESOLVE
                )
                for i in range(12)
            ]
            won = await asyncio.gather(*answers)
            assert won.count(True) == 1
            winner = f"r-{won.index(True)}"
            for replica in (first, second):
                (kept,) = await replica.stops("shipping", "t-1")
                assert kept.answered_by == winner
                assert await replica.answer_stop("shipping", "t-1", "s-1", winner, RESUME)
        finally:
            for _made, close in replicas:
                await close()
            tables = STATE_TABLES if kind == "state" else LOG_TABLES
            await sql(database_url, f"TRUNCATE {tables}")

    @pytest.mark.parametrize("kind", ["state", "unified"])
    async def test_two_replicas_recording_one_failure_keep_one_stop(self, database_url, kind):
        replicas = [make_state(kind, database_url) for _ in range(2)]
        try:
            kept = await asyncio.gather(
                *(replicas[i % 2][0].record_stop(stop(f"s-{i}")) for i in range(6))
            )
            assert len({s.stop_id for s in kept}) == 1
            assert len(await replicas[0][0].stops("shipping", "t-1")) == 1
        finally:
            for _made, close in replicas:
                await close()
            tables = STATE_TABLES if kind == "state" else LOG_TABLES
            await sql(database_url, f"TRUNCATE {tables}")


class TestParticipantStateMigration:
    async def test_a_state_from_before_gets_the_stops_and_the_suspension(self, fresh_url):
        pg_state = PostgreSQLParticipantState(fresh_url)
        await pg_state._get_pool()
        await pg_state.close()
        await sql(  # as a release before #665 left it
            fresh_url,
            "DROP TABLE choreography_stops",
            "ALTER TABLE choreography_deadlines DROP COLUMN suspended_at",
            "DELETE FROM sagaz_schema_version WHERE component = 'choreography_state'",
        )
        pg_state = PostgreSQLParticipantState(fresh_url)
        try:
            await pg_state.set_deadline("orders", "t-1", NOW)
            assert await pg_state.suspend_deadline("orders", "t-1", NOW)
            assert (await pg_state.record_stop(stop())).open
        finally:
            await pg_state.close()


async def kind_check(url: str) -> list[tuple[str, bool, bool, bool]]:
    (rows,) = await sql(
        url,
        "SELECT conname, pg_get_constraintdef(oid) AS def, convalidated FROM pg_constraint"
        " WHERE conrelid = 'saga_log_event'::regclass AND contype = 'c'",
    )
    return sorted(
        (r["conname"], "'pivot'" in r["def"], "'recovery'" in r["def"], r["convalidated"])
        for r in rows
    )


async def opened(url: str) -> PostgreSQLSagaLogStore:
    store = PostgreSQLSagaLogStore(url)
    await store._get_pool()  # applies the schema
    return store


class TestRecoveryKindMigration:
    async def make_old(self, url: str) -> None:
        """The log as the release before #665 left it, with rows it wrote."""
        store = await opened(url)
        await store.close()
        await sql(
            url,
            "ALTER TABLE saga_log_event DROP CONSTRAINT saga_log_event_kind_check",
            f"ALTER TABLE saga_log_event ADD CONSTRAINT saga_log_event_kind_check {PIVOT_CHECK}",
            "ALTER TABLE saga_deadline DROP COLUMN suspended_at",
            "DELETE FROM sagaz_schema_version WHERE component = 'saga_log'",
        )
        await sql(  # written as v2.7.0 writers do: kind business
            url,
            "INSERT INTO saga_log_event (transaction_id, sequence, event_id, event_type, kind,"
            " occurred_at) VALUES ('t-1', 1, 'e-1', 'choreography.stopped', 'business', now())",
        )

    async def test_an_old_log_accepts_recovery_rows_and_reads_old_ones(self, fresh_url):
        await self.make_old(fresh_url)
        assert await kind_check(fresh_url) == [("saga_log_event_kind_check", True, False, True)]
        store = await opened(fresh_url)  # migrates
        try:
            # Replaced NOT VALID: no scan, the rows there passed the narrower check.
            assert await kind_check(fresh_url) == [("saga_log_event_kind_check", True, True, False)]
            (old,) = await store.events("t-1")
            assert (old.kind, old.classified_kind) == (EventKind.BUSINESS, EventKind.RECOVERY)
            await store.write(
                LogWrite(
                    transaction=Transaction("t-1", "order.placed", Coordination.CHOREOGRAPHED),
                    events=[
                        LogEvent("t-1", "choreography.resumed", EventKind.RECOVERY, source="s"),
                        LogEvent("t-1", PIVOT_NOTICE, EventKind.PIVOT, source="p"),
                    ],
                )
            )
            kinds = [(e.kind, e.classified_kind) for e in await store.events("t-1")]
            assert kinds[1:] == [
                (EventKind.RECOVERY, EventKind.RECOVERY),
                (EventKind.PIVOT, EventKind.PIVOT),
            ]
            assert not await store.suspend_deadline("orders", "t-1", NOW)  # the column is back
        finally:
            await store.close()
        with pytest.raises(asyncpg.CheckViolationError):
            await sql(
                fresh_url,
                "INSERT INTO saga_log_event (transaction_id, sequence, event_id, event_type,"
                " kind, occurred_at) VALUES ('t-1', 99, 'x', 'x', 'bogus', now())",
            )

    async def test_the_migration_runs_once(self, fresh_url):
        await self.make_old(fresh_url)
        store = await opened(fresh_url)
        await store.close()
        (before,) = await sql(
            fresh_url,
            "SELECT version, applied_at FROM sagaz_schema_version WHERE component = 'saga_log'",
        )
        migrated = await kind_check(fresh_url)
        store = await opened(fresh_url)  # an up-to-date log: the DDL does not run again
        await store.close()
        (after,) = await sql(
            fresh_url,
            "SELECT version, applied_at FROM sagaz_schema_version WHERE component = 'saga_log'",
        )
        assert [tuple(r) for r in after] == [tuple(r) for r in before]
        await sql(fresh_url, "DELETE FROM sagaz_schema_version WHERE component = 'saga_log'")
        store = await opened(fresh_url)  # forced to run again: it changes nothing
        await store.close()
        assert await kind_check(fresh_url) == migrated

    async def test_a_new_log_gets_the_new_check(self, fresh_url):
        store = await opened(fresh_url)
        await store.close()
        assert await kind_check(fresh_url) == [("saga_log_event_kind_check", True, True, True)]
