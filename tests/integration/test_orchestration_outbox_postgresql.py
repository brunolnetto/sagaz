"""An orchestrated saga's published events on PostgreSQL (#704, #705).

- relay (#704): the ``OutboxWorker`` publishes the rows a ``Publication`` queued, and a
  row the broker got but that was not marked sent goes out again with the same id;
- atomicity (#705): a failed ``LogWrite`` commits neither the transition nor its outbox
  row, and a row committed with its transition survives a crash before any relay ran.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.exceptions import SagaFailedError, SagaPersistenceError
from sagaz.core.outbox import OutboxConfig, OutboxStatus, OutboxWorker
from sagaz.core.outbox.publication import Publication
from sagaz.core.storage.saga_log import postgresql as pg_log
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from tests.unit.core.test_orchestration_publication import order_saga
from tests.unit.core.test_orchestration_relay import body, connected_broker, run_order

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

COMPLETED = Publication({"SagaCompleted": "order.placed"})


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_oo_{uuid4().hex[:8]}"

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
                "TRUNCATE saga_transaction, saga_activity, saga_log_event, saga_snapshot,"
                " saga_outbox"
            )
    await store.close()


@pytest.fixture
async def outbox(log):
    storage = log.outbox_storage()
    await storage.initialize()
    yield storage
    await storage.close()


class TestRelay:
    async def test_the_worker_publishes_the_selected_events(self, log, outbox):
        await run_order(log)
        broker = await connected_broker()
        assert await OutboxWorker(outbox, broker).process_batch() == 2
        (placed,) = broker.get_messages("order.placed")
        assert body(placed)["payload"] == {"order_id": 42}
        completed = [e for e in await log.events("s-1") if e.event_type == "SagaCompleted"]
        assert placed["headers"]["log_event_id"] == completed[0].event_id
        rows = await outbox.get_events_by_saga("s-1")
        assert {r.status for r in rows} == {OutboxStatus.SENT}

    async def test_published_but_not_marked_sent_goes_out_again_with_the_same_id(
        self, log, outbox, monkeypatch
    ):
        await run_order(log)
        broker = await connected_broker()
        update_status = type(outbox).update_status
        failed: list[str] = []

        async def sent_fails_once(self, event_id, status, *args, **kwargs):
            if status == OutboxStatus.SENT and not failed:
                failed.append(event_id)
                msg = "connection lost while marking sent"
                raise ConnectionError(msg)
            return await update_status(self, event_id, status, *args, **kwargs)

        monkeypatch.setattr(type(outbox), "update_status", sent_fails_once)
        worker = OutboxWorker(outbox, broker, OutboxConfig(batch_size=1))
        while await worker.process_batch():
            pass
        topic = (await outbox.get_by_id(failed[0])).event_type
        deliveries = broker.get_messages(topic)
        assert [d["headers"]["event_id"] for d in deliveries] == [failed[0], failed[0]]


class TestAtomicity:
    async def test_a_failed_write_commits_neither_the_transition_nor_its_message(
        self, log, outbox, monkeypatch
    ):
        """The outbox insert is the write's last statement: its failure rolls back all."""
        monkeypatch.setattr(
            pg_log, "_INSERT_OUTBOX", pg_log._INSERT_OUTBOX.replace("saga_outbox", "no_table")
        )
        # 3.x refuses SagaCompleted alone; the kernel shell writes it with the last step's
        # StepExecuted, so the step fails and is compensated (SagaFailedError).
        refused = (SagaPersistenceError, SagaFailedError)
        with pytest.raises(refused, match="record (StepExecuted, )?SagaCompleted"):
            await order_saga(log, COMPLETED).run({}, saga_id="s-1")
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert transaction.status != "completed"  # the completing transition rolled back
        assert "SagaCompleted" not in [e.event_type for e in await log.events("s-1")]
        assert await outbox.get_events_by_saga("s-1") == []

    async def test_a_message_committed_with_its_transition_survives_a_crash(
        self, database_url, log
    ):
        """No relay ran before the process died: a worker started later publishes it."""
        await order_saga(log, COMPLETED).run({}, saga_id="s-1")
        await log.close()  # the process dies: nothing was relayed

        restarted = PostgreSQLSagaLogStore(database_url)
        outbox = restarted.outbox_storage()
        await outbox.initialize()
        try:
            (pending,) = await outbox.get_events_by_saga("s-1")
            assert pending.status == OutboxStatus.PENDING
            broker = await connected_broker()
            assert await OutboxWorker(outbox, broker).process_batch() == 1
            (message,) = broker.get_messages("order.placed")
            assert message["headers"]["event_id"] == pending.event_id
        finally:
            await outbox.close()
            await restarted.close()
