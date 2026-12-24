"""ConsumerInbox deduplicates in the saga log's ``saga_delivery`` (#686, #700).

``process_idempotent`` runs on every saga log (memory, SQLite, Redis here). For
``process_in_transaction`` a fake stands in for the PostgreSQL saga log: a claim made
inside ``delivery_transaction()`` is kept only if the block ends without an error.
The PostgreSQL behavior itself is in tests/integration/test_consumer_inbox_postgresql.py.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from sagaz.core.outbox.consumer_inbox import ConsumerInbox
from sagaz.core.storage.backends.memory.outbox import InMemoryOutboxStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from tests.unit._redis_log import redis_log

SHORT = timedelta(milliseconds=30)


class FakeConnection:
    def __init__(self) -> None:
        self.claims: list[tuple[str, str]] = []
        self.writes: list[str] = []


class FakeTransactionalLog(InMemorySagaLogStore):
    """Commits a connection's claims and writes when its transaction ends cleanly."""

    def __init__(self) -> None:
        super().__init__()
        self.committed_writes: list[str] = []
        self.transactions = 0

    @asynccontextmanager
    async def delivery_transaction(self):
        self.transactions += 1
        conn = FakeConnection()
        yield conn  # an exception here propagates: nothing is committed
        for participant, event_id in conn.claims:
            await self.finish_delivery(participant, event_id)
        self.committed_writes.extend(conn.writes)

    async def take_delivery(self, connection, participant, event_id):
        key = (participant, event_id)
        if key in connection.claims or not await self.lease_delivery(
            participant, event_id, timedelta(0)
        ):
            return False
        connection.claims.append(key)
        return True


def process(inbox, handler, event_id="evt-1", **kwargs):
    return inbox.process_in_transaction(
        event_id=event_id,
        source_topic="orders",
        event_type="OrderCreated",
        payload={"order_id": "o-1"},
        handler=handler,
        **kwargs,
    )


def idempotent(inbox, handler, event_id="evt-1"):
    return inbox.process_idempotent(event_id, "orders", "OrderCreated", {"a": 1}, handler)


class TestConstructor:
    def test_a_2x_outbox_storage_is_refused_with_the_migration_guide(self):
        with pytest.raises(TypeError, match=r"SagaLogStore.*migrating-to-3\.0\.md"):
            ConsumerInbox(InMemoryOutboxStorage(), "orders-service")

    def test_anything_else_is_refused(self):
        with pytest.raises(TypeError, match="SagaLogStore"):
            ConsumerInbox(object(), "orders-service")  # type: ignore[arg-type]

    def test_a_saga_log_is_taken_with_its_lease(self):
        log = InMemorySagaLogStore()
        inbox = ConsumerInbox(log, "orders-service", lease=SHORT)
        assert inbox.log is log
        assert inbox.lease == SHORT


class TestProcessInTransaction:
    async def test_the_handler_writes_through_the_claims_connection(self):
        log = FakeTransactionalLog()
        inbox = ConsumerInbox(log, "orders-service")

        async def handle(payload, conn):
            conn.writes.append(payload["order_id"])
            return "done"

        assert await process(inbox, handle) == "done"
        assert log.committed_writes == ["o-1"]
        assert not await log.claim_delivery("orders-service", "evt-1")

    async def test_a_failed_handler_leaves_no_claim_and_runs_again(self):
        log = FakeTransactionalLog()
        inbox = ConsumerInbox(log, "orders-service")
        calls = []

        async def flaky(payload, conn):
            calls.append(1)
            conn.writes.append("row")
            if len(calls) == 1:
                msg = "database hiccup"
                raise RuntimeError(msg)
            return "ok"

        with pytest.raises(RuntimeError):
            await process(inbox, flaky)
        assert log.committed_writes == []
        # The redelivery is processed: the failure did not mark the event as done.
        assert await process(inbox, flaky) == "ok"
        assert log.committed_writes == ["row"]

    async def test_a_committed_event_is_a_duplicate(self):
        inbox = ConsumerInbox(FakeTransactionalLog(), "orders-service")
        handler = AsyncMock(return_value="ok")

        await process(inbox, handler)
        assert await process(inbox, handler) is None  # the broker ack was lost
        handler.assert_awaited_once()

    async def test_each_consumer_processes_the_event(self):
        log = FakeTransactionalLog()
        handler = AsyncMock(return_value="ok")
        await process(ConsumerInbox(log, "orders"), handler)
        await process(ConsumerInbox(log, "billing"), handler)
        assert handler.await_count == 2

    async def test_a_caller_connection_is_used_as_is(self):
        log = FakeTransactionalLog()
        inbox = ConsumerInbox(log, "orders-service")
        conn = FakeConnection()

        async def handle(payload, connection):
            assert connection is conn
            connection.writes.append("row")

        await process(inbox, handle, connection=conn)
        # The caller owns the transaction: the inbox opened none and committed nothing.
        assert log.transactions == 0
        assert conn.claims == [("orders-service", "evt-1")]
        assert log.committed_writes == []

    async def test_process_idempotent_with_a_connection_claims_on_it(self):
        log = FakeTransactionalLog()
        inbox = ConsumerInbox(log, "orders-service")
        conn = FakeConnection()
        handler = AsyncMock(return_value="ok")

        result = await inbox.process_idempotent(
            "evt-1", "orders", "T", {"a": 1}, handler, connection=conn
        )
        assert result == "ok"
        handler.assert_awaited_once_with({"a": 1})
        assert conn.claims == [("orders-service", "evt-1")]

    async def test_a_log_without_transactions_is_refused(self):
        inbox = ConsumerInbox(InMemorySagaLogStore(), "orders-service")
        handler = AsyncMock()
        with pytest.raises(TypeError, match="cannot claim a delivery in a transaction"):
            await process(inbox, handler)
        handler.assert_not_awaited()


@pytest.fixture(params=["memory", "sqlite", "redis"])
async def log(request):
    store = {"memory": InMemorySagaLogStore, "sqlite": SQLiteSagaLogStore}.get(
        request.param, redis_log
    )()
    yield store
    await store.close()


class TestProcessIdempotent:
    async def test_a_processed_event_is_a_duplicate(self, log):
        inbox = ConsumerInbox(log, "orders-service")
        handler = AsyncMock(return_value="ok")
        assert await idempotent(inbox, handler) == "ok"
        assert await idempotent(inbox, handler) is None
        handler.assert_awaited_once_with({"a": 1})

    async def test_a_failed_handler_is_retried_on_redelivery(self, log):
        inbox = ConsumerInbox(log, "orders-service")
        handler = AsyncMock(side_effect=[RuntimeError("down"), "ok"])

        with pytest.raises(RuntimeError):
            await idempotent(inbox, handler)
        # Released at once: the redelivery does not wait for the lease.
        assert await idempotent(inbox, handler) == "ok"
        assert await idempotent(inbox, handler) is None
        assert handler.await_count == 2

    async def test_a_live_reservation_skips_a_concurrent_copy(self, log):
        inbox = ConsumerInbox(log, "orders-service")
        await log.lease_delivery("orders-service", "evt-1", timedelta(minutes=5))
        handler = AsyncMock()
        assert await idempotent(inbox, handler) is None
        handler.assert_not_awaited()

    async def test_a_crashed_handler_is_handled_after_its_lease(self, log):
        inbox = ConsumerInbox(log, "orders-service", lease=SHORT)
        # A process that died in the handler: reserved, neither finished nor released.
        assert await log.lease_delivery("orders-service", "evt-1", SHORT)
        await asyncio.sleep(SHORT.total_seconds() * 2)
        assert await idempotent(inbox, AsyncMock(return_value="ok")) == "ok"

    async def test_each_consumer_and_tenant_processes_the_event(self, log):
        handler = AsyncMock(return_value="ok")
        await idempotent(ConsumerInbox(log, "orders"), handler)
        await idempotent(ConsumerInbox(log, "billing"), handler)
        with tenant_scope("acme"):
            await idempotent(ConsumerInbox(log, "orders"), handler)
        assert handler.await_count == 3

    async def test_release_keeps_a_finished_delivery(self, log):
        await log.finish_delivery("orders-service", "evt-1")
        await log.release_delivery("orders-service", "evt-1")
        assert not await log.claim_delivery("orders-service", "evt-1")


class TestCleanup:
    async def test_old_deliveries_of_the_consumer_are_deleted(self, log):
        inbox = ConsumerInbox(log, "orders-service")
        await idempotent(inbox, AsyncMock(), event_id="evt-1")
        await idempotent(ConsumerInbox(log, "billing"), AsyncMock(), event_id="evt-1")
        assert await inbox.cleanup_old_entries(older_than_days=1) == 0
        assert await log.delete_deliveries("orders-service", datetime.now(UTC) + SHORT) == 1
        # Deleted: a redelivery is processed again; the other consumer's stays.
        assert await idempotent(inbox, AsyncMock(return_value="ok"), event_id="evt-1") == "ok"
        assert await idempotent(ConsumerInbox(log, "billing"), AsyncMock()) is None

    async def test_a_reservation_is_not_deleted(self, log):
        await log.lease_delivery("orders-service", "evt-1", timedelta(minutes=5))
        assert await log.delete_deliveries("orders-service", datetime.now(UTC) + SHORT) == 0

    async def test_another_tenants_deliveries_stay(self, log):
        with tenant_scope("acme"):
            await log.finish_delivery("orders-service", "evt-1")
        assert await log.delete_deliveries("orders-service", datetime.now(UTC) + SHORT) == 0
        with tenant_scope("acme"):
            assert not await log.claim_delivery("orders-service", "evt-1")


async def test_the_base_store_has_no_release_or_cleanup():
    from sagaz.core.storage.saga_log import SagaLogStore

    class Bare(InMemorySagaLogStore):
        release_delivery = SagaLogStore.release_delivery
        delete_deliveries = SagaLogStore.delete_deliveries

    with pytest.raises(NotImplementedError):
        await Bare().release_delivery("p", "e")
    with pytest.raises(NotImplementedError):
        await Bare().delete_deliveries("p", datetime.now(UTC))
