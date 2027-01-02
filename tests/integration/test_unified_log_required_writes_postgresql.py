"""A failed unified LogWrite commits nothing on PostgreSQL (#688).

The required-write policy relies on one guarantee from the store: a ``LogWrite``
that fails part way leaves no trace. Its transaction row, events and activity
updates commit together or not at all. Each scenario fails a write after some of
its rows were already inserted, inside the store's database transaction, and checks
that none of them were committed.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.exceptions import SagaFailedError, SagaPersistenceError
from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from tests.unit.core.test_unified_log_required_writes import unified

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_rw_{uuid4().hex[:8]}"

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
async def log(database_url):
    store = PostgreSQLSagaLogStore(database_url)
    yield store
    if store._pool is not None:
        async with store._pool.acquire() as conn:
            await conn.execute(
                "TRUNCATE saga_transaction, saga_activity, saga_log_event, saga_snapshot"
            )
    await store.close()


async def test_a_failed_start_commits_no_transaction(log, monkeypatch):
    original = PostgreSQLSagaLogStore._append

    async def append_then_fail(self, conn, tenant, events):
        await original(self, conn, tenant, events)  # the transaction row and events are in
        msg = "connection lost mid-write"
        raise ConnectionError(msg)

    monkeypatch.setattr(PostgreSQLSagaLogStore, "_append", append_then_fail)
    saga, ran = unified(log)
    with pytest.raises(SagaPersistenceError):
        await saga.run({}, saga_id="s-start")
    monkeypatch.undo()

    assert ran == []
    assert await log.get_transaction("s-start") is None
    assert await log.events("s-start") == []


async def test_a_failed_step_write_commits_neither_event_nor_activity(log, monkeypatch):
    original = codec.activity_values

    def fail_on_completion(activity, tenant):
        if activity.name == "reserve" and activity.status == "completed":
            msg = "connection lost mid-write"
            raise ConnectionError(msg)
        return original(activity, tenant)

    monkeypatch.setattr(codec, "activity_values", fail_on_completion)
    saga, ran = unified(log)
    with pytest.raises(SagaFailedError) as raised:
        await saga.run({}, saga_id="s-step")
    monkeypatch.undo()

    assert isinstance(raised.value.__cause__, SagaPersistenceError)
    assert ran == ["reserve", "release"]  # reserve ran, its record failed: it is undone
    events = [e.event_type for e in await log.events("s-step") if e.event_type != "KernelStep"]
    # The StepExecuted event was appended before the activity update failed: rolled back.
    assert "StepExecuted" not in events
    assert events[0] == "SagaStarted"
    activities = {a.name: a.status for a in await log.activities("s-step")}
    assert activities.get("reserve") != "completed"
    assert (await log.get_transaction("s-step")).status == "rolled_back"
