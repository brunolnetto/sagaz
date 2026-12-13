"""ConsumerInbox holds its claim in a transaction (#686, #706).

A fake transactional storage stands in for PostgreSQL: a claim made inside
``inbox_transaction()`` is kept only if the block ends without an error. The
PostgreSQL behavior itself is in tests/integration/test_consumer_inbox_postgresql.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from sagaz.core.outbox.consumer_inbox import ConsumerInbox


class FakeConnection:
    def __init__(self) -> None:
        self.claims: list[tuple[str, str]] = []
        self.writes: list[str] = []


class FakeTransactionalStorage:
    """Commits a connection's claims and writes when its transaction ends cleanly."""

    def __init__(self) -> None:
        self.claimed: set[tuple[str, str]] = set()
        self.committed_writes: list[str] = []
        self.durations: dict[tuple[str, str], int] = {}
        self.transactions = 0

    @asynccontextmanager
    async def inbox_transaction(self):
        self.transactions += 1
        conn = FakeConnection()
        yield conn  # an exception here propagates: nothing is committed
        self.claimed.update(conn.claims)
        self.committed_writes.extend(conn.writes)

    async def check_and_insert_inbox(
        self, event_id, consumer_name, source_topic, event_type, payload, connection=None
    ):
        key = (consumer_name, event_id)
        pending = connection.claims if connection is not None else []
        if key in self.claimed or key in pending:
            return True
        if connection is None:
            self.claimed.add(key)
        else:
            connection.claims.append(key)
        return False

    async def update_inbox_duration(
        self, event_id, duration_ms, consumer_name=None, connection=None
    ):
        self.durations[(consumer_name or "*", event_id)] = duration_ms

    async def cleanup_inbox(self, consumer_name, older_than_days):
        return 0


def process(inbox, handler, event_id="evt-1", **kwargs):
    return inbox.process_in_transaction(
        event_id=event_id,
        source_topic="orders",
        event_type="OrderCreated",
        payload={"order_id": "o-1"},
        handler=handler,
        **kwargs,
    )


class TestProcessInTransaction:
    async def test_the_handler_writes_through_the_inbox_connection(self):
        storage = FakeTransactionalStorage()
        inbox = ConsumerInbox(storage, "orders-service")

        async def handle(payload, conn):
            conn.writes.append(payload["order_id"])
            return "done"

        assert await process(inbox, handle) == "done"
        assert storage.committed_writes == ["o-1"]
        assert ("orders-service", "evt-1") in storage.claimed
        assert ("orders-service", "evt-1") in storage.durations

    async def test_a_failed_handler_leaves_no_claim_and_runs_again(self):
        storage = FakeTransactionalStorage()
        inbox = ConsumerInbox(storage, "orders-service")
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
        assert storage.claimed == set()
        assert storage.committed_writes == []
        # The redelivery is processed: the failure did not mark the event as done.
        assert await process(inbox, flaky) == "ok"
        assert storage.committed_writes == ["row"]

    async def test_a_committed_event_is_a_duplicate(self):
        storage = FakeTransactionalStorage()
        inbox = ConsumerInbox(storage, "orders-service")
        handler = AsyncMock(return_value="ok")

        await process(inbox, handler)
        assert await process(inbox, handler) is None  # the broker ack was lost
        handler.assert_awaited_once()

    async def test_each_consumer_processes_the_event(self):
        storage = FakeTransactionalStorage()
        handler = AsyncMock(return_value="ok")
        await process(ConsumerInbox(storage, "orders"), handler)
        await process(ConsumerInbox(storage, "billing"), handler)
        assert handler.await_count == 2

    async def test_a_caller_connection_is_used_as_is(self):
        storage = FakeTransactionalStorage()
        inbox = ConsumerInbox(storage, "orders-service")
        conn = FakeConnection()

        async def handle(payload, connection):
            assert connection is conn
            connection.writes.append("row")

        await process(inbox, handle, connection=conn)
        # The caller owns the transaction: the inbox opened none and committed nothing.
        assert storage.transactions == 0
        assert conn.claims == [("orders-service", "evt-1")]
        assert storage.committed_writes == []

    async def test_a_storage_without_transactions_is_refused(self):
        storage = AsyncMock()  # check_and_insert_inbox etc., but no inbox_transaction
        inbox = ConsumerInbox(storage, "orders-service")
        with pytest.raises(TypeError, match="inbox_transaction"):
            await process(inbox, AsyncMock())
        storage.check_and_insert_inbox.assert_not_awaited()


class TestProcessIdempotent:
    async def test_a_failed_handler_is_retried_on_redelivery(self):
        storage = FakeTransactionalStorage()
        inbox = ConsumerInbox(storage, "orders-service")
        handler = AsyncMock(side_effect=[RuntimeError("down"), "ok"])

        kwargs = {
            "event_id": "evt-1",
            "source_topic": "orders",
            "event_type": "OrderCreated",
            "payload": {},
            "handler": handler,
        }
        with pytest.raises(RuntimeError):
            await inbox.process_idempotent(**kwargs)
        assert storage.claimed == set()
        assert await inbox.process_idempotent(**kwargs) == "ok"
        assert await inbox.process_idempotent(**kwargs) is None
        assert handler.await_count == 2

    async def test_the_handler_gets_the_payload_only(self):
        storage = FakeTransactionalStorage()
        inbox = ConsumerInbox(storage, "orders-service")
        seen = []

        async def handle(payload):
            seen.append(payload)

        await inbox.process_idempotent("evt-1", "orders", "OrderCreated", {"a": 1}, handle)
        assert seen == [{"a": 1}]

    async def test_a_storage_without_transactions_only_deduplicates(self):
        storage = AsyncMock()
        storage.check_and_insert_inbox = AsyncMock(return_value=False)
        inbox = ConsumerInbox(storage, "orders-service")
        await inbox.process_idempotent("evt-1", "orders", "T", {}, AsyncMock(return_value=1))
        _, kwargs = storage.check_and_insert_inbox.call_args
        assert "connection" not in kwargs
        storage.update_inbox_duration.assert_awaited_once()
