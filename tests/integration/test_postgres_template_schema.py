"""The storage backends work on a database prepared by the deployment templates (#939).

Applies every SQL file shipped under ``sagaz/deployment/resources`` to a fresh
database, then runs the backends' DDL and a first write on it: an outbox insert and
claim, a consumer's delivery claim on the saga log and a saga save. A template that created one of these
tables with its own schema would make them fail (the backends keep an existing table).

Runs against the PostgreSQL container, or the server in ``SAGAZ_TEST_POSTGRES_URL``,
in a database of its own.
"""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

RESOURCES = Path(__file__).resolve().parents[2] / "sagaz" / "deployment" / "resources"


def template_sql_files() -> list[Path]:
    return sorted(RESOURCES.rglob("*.sql"))


@pytest.fixture
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_template_{uuid4().hex[:8]}"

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


async def _apply_templates(url: str) -> None:
    conn = await asyncpg.connect(url)
    try:
        for path in template_sql_files():
            # psql meta-commands (\echo ...) are not SQL.
            sql = "\n".join(
                line
                for line in path.read_text(encoding="utf-8").splitlines()
                if not line.lstrip().startswith("\\")
            )
            await conn.execute(sql)
    finally:
        await conn.close()


def test_the_templates_ship_sql():
    assert template_sql_files(), "no template SQL: this test would check nothing"


async def test_the_backends_run_on_a_database_the_templates_prepared(database_url):
    from sagaz.core.outbox.types import OutboxEvent
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage
    from sagaz.core.types import SagaStatus

    await _apply_templates(database_url)

    outbox = PostgreSQLOutboxStorage(database_url, pool_min_size=1, pool_max_size=2)
    await outbox.initialize()
    try:
        event = OutboxEvent(saga_id="s-1", event_type="OrderCreated", payload={"id": 1})
        await outbox.insert(event)
        claimed = await outbox.claim_batch("worker-1", batch_size=10)
        assert [e.event_id for e in claimed] == [event.event_id]

    finally:
        await outbox.close()

    from sagaz.core.outbox.consumer_inbox import ConsumerInbox
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    log = PostgreSQLSagaLogStore(database_url, pool_min_size=1, pool_max_size=2)
    try:
        inbox = ConsumerInbox(log, "orders")

        async def handle(payload, conn):
            return "ok"

        args = (event.event_id, "orders", "OrderCreated", {"id": 1}, handle)
        assert await inbox.process_in_transaction(*args) == "ok"
        assert await inbox.process_in_transaction(*args) is None
    finally:
        await log.close()

    async with PostgreSQLSagaStorage(database_url, pool_min_size=1, pool_max_size=2) as sagas:
        steps = [{"name": "reserve", "status": "completed", "result": {"ok": True}}]
        await sagas.save_saga_state("s-1", "order", SagaStatus.COMPLETED, steps, {"id": 1})
        state = await sagas.load_saga_state("s-1")
        assert state is not None
        assert state["status"] == SagaStatus.COMPLETED.value
        pool = sagas._pool
    if pool is not None:
        await pool.close()
