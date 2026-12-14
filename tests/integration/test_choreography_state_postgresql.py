"""The PostgreSQL participant state (#448).

Runs against the PostgreSQL container, or the server in ``SAGAZ_TEST_POSTGRES_URL``,
in a database of its own.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from sagaz.choreography import COMPENSATE, Event
from sagaz.choreography.state.postgresql import PostgreSQLParticipantState
from tests.unit.test_choreography_after_completion import counted, run, shipped
from tests.unit.test_choreography_after_completion import created as after_created
from tests.unit.test_choreography_state import TestContract, created, run_inventory

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

__all__ = ["TestContract"]  # re-run the shared contract against PostgreSQL


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_chor_{uuid4().hex[:8]}"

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


@pytest.fixture
async def state(database_url):
    pg_state = PostgreSQLParticipantState(database_url)
    yield pg_state
    async with pg_state._lock:
        pool = pg_state._pool
    if pool is not None:
        async with pool.acquire() as conn:
            await conn.execute(
                "TRUNCATE choreography_actions, choreography_transactions,"
                " choreography_deliveries, choreography_deadlines, choreography_settled"
            )
    await pg_state.close()


async def test_a_restarted_participant_compensates_earlier_actions(database_url, state):
    await run_inventory(database_url, created("t-restart"))
    after = await run_inventory(database_url, Event(COMPENSATE, saga_id="t-restart"))
    assert after.released == ["o-1"]


async def test_an_action_never_lands_after_the_transaction_ended(state):
    """record_action and finish of one transaction are serialized."""
    events = [created("t-race", str(i)) for i in range(30)]
    await asyncio.gather(
        *(state.record_action("inventory", e) for e in events[:15]),
        state.finish("inventory", "t-race", compensated=True),
        *(state.record_action("inventory", e) for e in events[15:]),
    )
    # Whatever the first finish() did not return was never recorded: nothing is
    # left behind for a later compensation to miss.
    assert await state.finish("inventory", "t-race", compensated=True) == []


async def test_row_level_security_isolates_tenants(database_url, state):
    from sagaz.core.tenant import tenant_scope

    for tenant in ("acme", "globex"):
        with tenant_scope(tenant):
            await state.finish("inventory", "t-rls", compensated=True)

    role = f"sagaz_app_{uuid4().hex[:6]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f"CREATE ROLE {role} LOGIN PASSWORD 'app'")
        await admin.execute(f"GRANT SELECT ON choreography_transactions TO {role}")
        rest = database_url.split("://", 1)[1].split("@", 1)[1]
        app = await asyncpg.connect(f"postgresql://{role}:app@{rest}")
        try:
            await app.execute("SELECT set_config('app.tenant_id', 'acme', false)")
            rows = await app.fetch(
                "SELECT tenant_id FROM choreography_transactions WHERE correlation_id = 't-rls'"
            )
        finally:
            await app.close()
        await admin.execute(f"REVOKE ALL ON choreography_transactions FROM {role}")
        await admin.execute(f"DROP ROLE {role}")
    finally:
        await admin.close()
    assert [row["tenant_id"] for row in rows] == ["acme"]


async def test_replicas_claim_each_due_deadline_once(database_url, state):
    """Two pools race for 20 due deadlines in two tenants; each is claimed once (#449)."""
    from datetime import UTC, datetime, timedelta

    from sagaz.core.tenant import system_scope, tenant_scope

    now = datetime.now(UTC)
    for i in range(20):
        with tenant_scope("acme" if i % 2 else "globex"):
            await state.set_deadline("orders", f"t-dl-{i}", now)
    other = PostgreSQLParticipantState(database_url)
    try:
        with system_scope():
            batches = await asyncio.gather(
                *(
                    replica.claim_due_deadlines({"orders"}, now, timedelta(seconds=60), limit=3)
                    for _ in range(5)
                    for replica in (state, other)
                )
            )
    finally:
        await other.close()
    claimed = [d.correlation_id for batch in batches for d in batch]
    assert len(claimed) == len(set(claimed)) == 20
    assert {d.tenant_id for batch in batches for d in batch} == {"acme", "globex"}


async def test_a_deadline_stored_before_749_reads_as_processing_time(database_url, state):
    """Opening a table without ``event_due_at`` adds it; old rows read as processing time."""
    from datetime import UTC, datetime

    await state.deadline("orders", "t-init")  # creates the schema
    due = datetime(2026, 1, 1, tzinfo=UTC)
    admin = await asyncpg.connect(database_url)
    try:  # the table as releases before #749 made it
        await admin.execute("ALTER TABLE choreography_deadlines DROP COLUMN event_due_at")
        await admin.execute(
            "INSERT INTO choreography_deadlines (participant, correlation_id, due_at)"
            " VALUES ('orders', 't-old', $1)",
            due,
        )
        await admin.execute(
            "DELETE FROM sagaz_schema_version WHERE component = 'choreography_state'"
        )
    finally:
        await admin.close()
    reopened = PostgreSQLParticipantState(database_url)
    try:
        deadline = await reopened.deadline("orders", "t-old")
        assert (deadline.due_at, deadline.event_due_at) == (due, None)
        await reopened.set_deadline("orders", "t-new", due, due.replace(hour=1))
        assert (await reopened.deadline("orders", "t-new")).event_due_at == due.replace(hour=1)
    finally:
        await reopened.close()


async def test_one_replica_claims_a_late_events_deadline(database_url, state):
    """A late event's claim (#749) and the watcher's race: one of them wins."""
    from datetime import UTC, datetime, timedelta

    from sagaz.core.tenant import system_scope

    now = datetime.now(UTC)
    await state.set_deadline("orders", "t-late", now, now - timedelta(seconds=10))
    other = PostgreSQLParticipantState(database_url)
    lease = timedelta(seconds=60)
    try:
        with system_scope():
            watcher = other.claim_due_deadlines({"orders"}, now, lease)
            results = await asyncio.gather(
                watcher, *(state.claim_deadline("orders", "t-late", now, lease) for _ in range(4))
            )
    finally:
        await other.close()
    claims = [bool(r) for r in results]
    assert claims.count(True) == 1


async def test_a_late_event_after_completion_is_refused_across_restarts(database_url, state):
    """#816: the completion tombstone is shared by replicas and survives a restart."""
    where = {"state": database_url}
    await run(where, after_created("t-done"), shipped("t-done"))
    late = after_created("t-done", "late")
    refused, duplicates = counted("after_completion"), counted("duplicate")
    restarted = await run(where, late)
    again = await run(where, late)
    assert restarted.store.reserved == again.store.reserved == []
    assert counted("after_completion") == refused + 1
    assert counted("duplicate") == duplicates + 1


async def test_a_deadline_policy_override_survives_a_restart(database_url, state, monkeypatch):
    """#818: begin(deadline_policy=) is kept with the deadline: a restart judges by it."""
    from datetime import UTC, datetime

    from sagaz.choreography import LATE_EVENT, DeadlinePolicy, _lateness
    from tests.unit.test_choreography_compensation import Orders
    from tests.unit.test_choreography_lateness import SHIPPED, Shop, compensations

    class Clock:
        at: datetime | None = None

    clock = Clock()
    monkeypatch.setattr(_lateness, "utcnow", lambda: clock.at or datetime.now(UTC))
    policy = DeadlinePolicy.event_time(allowed_lateness=10)
    async with Shop(clock, state, owner=Orders(name="orders")) as shop:
        first = await shop.orders.begin(
            "order.created",
            {"order_id": "o-1"},
            deadline=30,
            deadline_policy=policy,
            correlation_id="t-policy",
        )
    reopened = PostgreSQLParticipantState(database_url)
    try:
        async with Shop(clock, reopened, owner=Orders(name="orders")) as restarted:
            restarted.first = first
            stored = await reopened.deadline("orders", "t-policy")
            assert stored.event_due_at == restarted.at(30)
            await restarted.deliver(SHIPPED, created=31, arrives=32)
            (request,) = compensations(restarted.bus)
            assert request.data["reason"] == LATE_EVENT
    finally:
        await reopened.close()


async def test_stop_closes_a_state_built_from_a_url(database_url, state):
    """#767: the engine closes the pool of the state it built; a caller's state stays open."""
    from sagaz.choreography import ChoreographyEngine, EventBus
    from tests.unit.test_choreography_engine_close import run_to_completed

    bus = EventBus()
    engine = ChoreographyEngine(bus, state=database_url, completion_events=["order.shipped"])
    await run_to_completed(engine, bus)
    built = engine._state
    assert isinstance(built, PostgreSQLParticipantState)
    pool = built._pool
    assert pool is not None
    await engine.stop()
    await engine.stop()
    assert built._pool is None
    assert pool._closed

    other_bus = EventBus()
    owned = ChoreographyEngine(other_bus, state=state, completion_events=["order.shipped"])
    await run_to_completed(owned, other_bus)
    await owned.stop()
    assert state._pool is not None
    assert await state.ended("inventory", "t-1") == "completed"
