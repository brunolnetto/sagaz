"""
Consumer-side deduplication with the inbox pattern (#686).

A broker delivers at least once; the inbox records, per ``(tenant, consumer, event
id)``, the events a consumer has processed, so that a redelivery is skipped. What a
consumer gets depends on where the handler's writes go:

- :meth:`ConsumerInbox.process_in_transaction`: the handler gets the connection of
  the inbox's transaction. The inbox claim and the handler's database writes commit
  together, or neither does. A committed event is never processed again, and a
  failed one leaves no trace and runs again when it is redelivered.
- :meth:`ConsumerInbox.process_idempotent`: the handler gets the payload only. The
  claim is held in a transaction while the handler runs and committed after it
  succeeds: a failed handler is retried on redelivery, and a processed event is
  skipped. The handler's own writes are not in that transaction, so a crash between
  them and the commit runs the handler again (at least once): make it idempotent.

Acknowledge the message to the broker only after either method returned. Effects
outside the database (HTTP calls, emails, another broker) cannot join the
transaction and need their own idempotency or outbox.

A storage without ``inbox_transaction()`` only deduplicates: its claim is
committed before the handler runs, so an event whose handler failed is skipped when
it is redelivered. ``process_in_transaction`` refuses such a storage.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from typing import Any, Protocol, TypeVar, cast

from sagaz.core.outbox._metrics import PROMETHEUS_AVAILABLE as PROMETHEUS_AVAILABLE
from sagaz.core.outbox._metrics import Counter, Histogram
from sagaz.observability._renamed import renamed

logger = logging.getLogger(__name__)

T = TypeVar("T")


class InboxStorage(Protocol):
    """The ``consumer_inbox`` operations of a storage, for deduplication only."""

    async def check_and_insert_inbox(
        self, event_id: str, consumer_name: str, source_topic: str, event_type: str, payload: dict
    ) -> bool: ...

    async def update_inbox_duration(self, event_id: str, duration_ms: int) -> None: ...

    async def cleanup_inbox(self, consumer_name: str, older_than_days: int) -> int: ...


class TransactionalInboxStorage(Protocol):
    """An inbox storage that can hold a claim in a transaction (``PostgreSQLOutboxStorage``)."""

    def inbox_transaction(self) -> AbstractAsyncContextManager[Any]:
        """A connection in a transaction: committed when the block ends, rolled back if it raises."""
        ...

    async def check_and_insert_inbox(
        self,
        event_id: str,
        consumer_name: str,
        source_topic: str,
        event_type: str,
        payload: dict,
        connection: object | None = None,
    ) -> bool: ...

    async def update_inbox_duration(
        self,
        event_id: str,
        duration_ms: int,
        consumer_name: str | None = None,
        connection: object | None = None,
    ) -> None: ...

    async def cleanup_inbox(self, consumer_name: str, older_than_days: int) -> int: ...


# Metrics (no-op if prometheus not installed)
INBOX_PROCESSED = renamed(
    Counter,
    "sagaz_inbox_processed_total",
    "consumer_inbox_processed_total",
    "Total events processed",
    ["consumer_name", "event_type"],
)
INBOX_DUPLICATES = renamed(
    Counter,
    "sagaz_inbox_duplicates_total",
    "consumer_inbox_duplicates_total",
    "Total duplicate events skipped",
    ["consumer_name", "event_type"],
)
INBOX_PROCESSING_DURATION = renamed(
    Histogram,
    "sagaz_inbox_processing_duration_seconds",
    "consumer_inbox_processing_duration_seconds",
    "Time to process event",
    ["consumer_name", "event_type"],
)


def _transactional(storage: object) -> bool:
    """Whether *storage* can hold an inbox claim in a transaction (looked up on its class)."""
    return callable(getattr(type(storage), "inbox_transaction", None))


class ConsumerInbox:
    """
    Idempotent message consumer with inbox deduplication.

    Usage:
        inbox = ConsumerInbox(storage, "order-service")

        async def handle(payload, conn):
            await conn.execute("INSERT INTO orders ...", payload["order_id"])

        await inbox.process_in_transaction(
            event_id="evt-123",
            source_topic="orders",
            event_type="OrderCreated",
            payload={"order_id": "ord-456"},
            handler=handle,
        )
        # only now: acknowledge the message to the broker
    """

    def __init__(
        self, storage: InboxStorage | TransactionalInboxStorage, consumer_name: str
    ) -> None:
        self.storage = storage
        self.consumer_name = consumer_name

    async def process_in_transaction(
        self,
        event_id: str,
        source_topic: str,
        event_type: str,
        payload: dict,
        handler: Callable[[dict, Any], Awaitable[T]],
        *,
        connection: object | None = None,
    ) -> T | None:
        """Process the event with the handler's writes in the inbox's transaction.

        The handler is called as ``handler(payload, connection)`` and must write
        through that connection. The claim and those writes commit together.

        Args:
            connection: A connection whose transaction the caller manages (and
                commits). Without one, the inbox opens a transaction and commits it
                when the handler returns.

        Returns:
            The handler's result, or ``None`` for an event already processed.

        Raises:
            TypeError: the storage cannot process in a transaction.
        """
        if connection is not None:
            return await self._process(
                connection, event_id, source_topic, event_type, payload, handler
            )
        if not _transactional(self.storage):
            msg = (
                f"{type(self.storage).__name__} has no inbox_transaction(): it cannot "
                "process an event in a transaction (use PostgreSQLOutboxStorage)"
            )
            raise TypeError(msg)
        async with cast(TransactionalInboxStorage, self.storage).inbox_transaction() as conn:
            return await self._process(conn, event_id, source_topic, event_type, payload, handler)

    async def process_idempotent(
        self,
        event_id: str,
        source_topic: str,
        event_type: str,
        payload: dict,
        handler: Callable[[dict], Awaitable[T]],
        *,
        connection: object | None = None,
    ) -> T | None:
        """
        Process the event once its claim is held, and commit the claim after it.

        The handler gets the payload only: its writes are not in the inbox's
        transaction, so it runs at least once (see the module documentation).
        Use :meth:`process_in_transaction` to commit them with the claim.

        Returns:
            Handler result if processed, None if duplicate
        """

        async def call(data: dict, _conn: object) -> T:
            return await handler(data)

        if connection is not None:
            return await self._process(
                connection, event_id, source_topic, event_type, payload, call
            )
        if _transactional(self.storage):
            async with cast(TransactionalInboxStorage, self.storage).inbox_transaction() as conn:
                return await self._process(conn, event_id, source_topic, event_type, payload, call)
        # Deduplication only: the claim is committed before the handler runs.
        return await self._process(None, event_id, source_topic, event_type, payload, call)

    async def _process(
        self,
        conn: object | None,
        event_id: str,
        source_topic: str,
        event_type: str,
        payload: dict,
        handler: Callable[[dict, Any], Awaitable[T]],
    ) -> T | None:
        start_time = datetime.now(UTC)
        if conn is None:
            is_duplicate = await self.storage.check_and_insert_inbox(
                event_id=event_id,
                consumer_name=self.consumer_name,
                source_topic=source_topic,
                event_type=event_type,
                payload=payload,
            )
        else:
            is_duplicate = await cast(
                TransactionalInboxStorage, self.storage
            ).check_and_insert_inbox(
                event_id=event_id,
                consumer_name=self.consumer_name,
                source_topic=source_topic,
                event_type=event_type,
                payload=payload,
                connection=conn,
            )
        if is_duplicate:
            INBOX_DUPLICATES.labels(consumer_name=self.consumer_name, event_type=event_type).inc()
            logger.info(f"Duplicate message: {event_id}, skipping")
            return None

        try:
            result = await handler(payload, conn)
        except Exception as exc:
            logger.error(f"Failed to process: {event_id}: {exc}", exc_info=True)
            raise

        duration_ms = int((datetime.now(UTC) - start_time).total_seconds() * 1000)
        if conn is None:
            await self.storage.update_inbox_duration(event_id, duration_ms)
        else:  # in the same transaction, for this consumer's row
            await cast(TransactionalInboxStorage, self.storage).update_inbox_duration(
                event_id, duration_ms, consumer_name=self.consumer_name, connection=conn
            )
        INBOX_PROCESSED.labels(consumer_name=self.consumer_name, event_type=event_type).inc()
        INBOX_PROCESSING_DURATION.labels(
            consumer_name=self.consumer_name, event_type=event_type
        ).observe(duration_ms / 1000)
        logger.info(f"Processed event: {event_id} ({duration_ms}ms)")
        return result

    async def cleanup_old_entries(self, older_than_days: int = 7) -> int:
        """Delete old inbox entries."""
        deleted = await self.storage.cleanup_inbox(
            consumer_name=self.consumer_name, older_than_days=older_than_days
        )

        logger.info(f"Cleaned up {deleted} old inbox entries")
        return deleted
