"""
Consumer-side deduplication on the saga log's ``saga_delivery`` (#686, #700).

A broker delivers at least once; the inbox records, per ``(tenant, consumer, event
id)``, the events a consumer has processed, so that a redelivery is skipped. In 3.0
those records are deliveries of the saga log (``SagaLogStore``), with the consumer's
name as the participant and no saga transaction (ADR-041, decision 5). What a
consumer gets depends on where the handler's writes go:

- :meth:`ConsumerInbox.process_in_transaction` (PostgreSQL saga log only): the
  handler gets a connection whose transaction also holds the claim. The claim and
  the handler's database writes commit together, or neither does. A committed event
  is never processed again, and a failed one leaves no trace and runs again when it
  is redelivered. The handler's tables must be in the saga log's database.
- :meth:`ConsumerInbox.process_idempotent` (every saga log): the event is reserved
  for ``lease`` while the handler runs and finished after it succeeds. A handler
  that raises releases the reservation, so the redelivery is handled; a process
  that dies leaves it to expire after ``lease``. A delivery that arrives while
  another copy is reserved is skipped as a duplicate. The handler's own writes are
  not in a transaction with the claim, so a crash between them and the finish runs
  the handler again (at least once): make it idempotent.

Acknowledge the message to the broker only after either method returned. Effects
outside the database (HTTP calls, emails, another broker) cannot join the
transaction and need their own idempotency or outbox.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Protocol, TypeVar, cast

from sagaz.core.outbox._metrics import PROMETHEUS_AVAILABLE as PROMETHEUS_AVAILABLE
from sagaz.core.outbox._metrics import Counter, Histogram

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: How long a delivery stays reserved while its handler runs, by default.
DEFAULT_LEASE = timedelta(minutes=5)

_MIGRATION = "docs/releases/migrating-to-3.0.md"


class TransactionalDeliveries(Protocol):
    """A saga log that can claim a delivery in a transaction (``PostgreSQLSagaLogStore``)."""

    def delivery_transaction(self) -> AbstractAsyncContextManager[Any]:
        """A connection in a transaction: committed when the block ends, rolled back if it raises."""
        ...

    async def take_delivery(self, connection: object, participant: str, event_id: str) -> bool: ...


# Metrics (no-op if prometheus not installed)
INBOX_PROCESSED = Counter(
    "sagaz_inbox_processed_total",
    "Total events processed",
    ["consumer_name", "event_type"],
)
INBOX_DUPLICATES = Counter(
    "sagaz_inbox_duplicates_total",
    "Total duplicate events skipped",
    ["consumer_name", "event_type"],
)
INBOX_PROCESSING_DURATION = Histogram(
    "sagaz_inbox_processing_duration_seconds",
    "Time to process event",
    ["consumer_name", "event_type"],
)


def _transactional(log: object) -> bool:
    """Whether *log* can claim a delivery in a transaction (looked up on its class)."""
    return callable(getattr(type(log), "delivery_transaction", None))


def _checked(log: object) -> SagaLogStore:
    """*log*, or a ``TypeError`` for a 2.x outbox storage or anything else."""
    from sagaz.core.storage.interfaces import OutboxStorage
    from sagaz.core.storage.saga_log import SagaLogStore

    if isinstance(log, SagaLogStore):
        return log
    if isinstance(log, OutboxStorage) or hasattr(log, "check_and_insert_inbox"):
        msg = (
            f"ConsumerInbox takes a SagaLogStore since 3.0, not {type(log).__name__}: "
            "the inbox deduplicates in the saga log's saga_delivery table and the "
            f"consumer_inbox table is gone. See {_MIGRATION}."
        )
    else:
        msg = f"ConsumerInbox takes a SagaLogStore, not {type(log).__name__}"
    raise TypeError(msg)


class ConsumerInbox:
    """
    Idempotent message consumer that deduplicates in the saga log.

    Usage:
        log = PostgreSQLSagaLogStore(dsn)
        inbox = ConsumerInbox(log, "order-service")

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
        self, log: SagaLogStore, consumer_name: str, *, lease: timedelta = DEFAULT_LEASE
    ) -> None:
        self.log = _checked(log)
        self.consumer_name = consumer_name
        self.lease = lease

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
        """Process the event with the handler's writes in the claim's transaction.

        The handler is called as ``handler(payload, connection)`` and must write
        through that connection. The claim and those writes commit together.

        Args:
            connection: A connection to the saga log's database whose transaction
                the caller manages (and commits). Without one, the inbox opens a
                transaction on the log's pool and commits it when the handler returns.

        ``source_topic`` is not stored: a delivery is keyed by consumer and event id.

        Returns:
            The handler's result, or ``None`` for an event already processed.

        Raises:
            TypeError: the saga log cannot claim a delivery in a transaction.
        """
        if not _transactional(self.log):
            msg = (
                f"{type(self.log).__name__} cannot claim a delivery in a transaction "
                "(use PostgreSQLSagaLogStore, or process_idempotent)"
            )
            raise TypeError(msg)
        log = cast(TransactionalDeliveries, self.log)
        if connection is not None:
            return await self._in_transaction(
                log, connection, event_id, event_type, payload, handler
            )
        async with log.delivery_transaction() as conn:
            return await self._in_transaction(log, conn, event_id, event_type, payload, handler)

    async def _in_transaction(
        self,
        log: TransactionalDeliveries,
        conn: object,
        event_id: str,
        event_type: str,
        payload: dict,
        handler: Callable[[dict, Any], Awaitable[T]],
    ) -> T | None:
        start = datetime.now(UTC)
        if not await log.take_delivery(conn, self.consumer_name, event_id):
            self._duplicate(event_id, event_type)
            return None
        result = await self._run(event_id, handler(payload, conn))
        self._processed(event_id, event_type, start)
        return result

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
        Process the event while it is reserved, and finish the delivery after it.

        The handler gets the payload only: its writes are not in a transaction with
        the claim, so it runs at least once (see the module documentation). A handler
        that raises releases the reservation and the exception propagates.

        Args:
            connection: As in :meth:`process_in_transaction`: the claim is taken in
                that connection's transaction (PostgreSQL saga log only).

        Returns:
            Handler result if processed, None if duplicate
        """
        if connection is not None:

            async def call(data: dict, _conn: object) -> T:
                return await handler(data)

            return await self.process_in_transaction(
                event_id, source_topic, event_type, payload, call, connection=connection
            )
        start = datetime.now(UTC)
        if not await self.log.lease_delivery(self.consumer_name, event_id, self.lease):
            self._duplicate(event_id, event_type)
            return None
        try:
            result = await self._run(event_id, handler(payload))
        except BaseException:
            await self.log.release_delivery(self.consumer_name, event_id)
            raise
        await self.log.finish_delivery(self.consumer_name, event_id)
        self._processed(event_id, event_type, start)
        return result

    async def _run(self, event_id: str, call: Awaitable[T]) -> T:
        try:
            return await call
        except Exception as exc:
            logger.error(f"Failed to process: {event_id}: {exc}", exc_info=True)
            raise

    def _duplicate(self, event_id: str, event_type: str) -> None:
        INBOX_DUPLICATES.labels(consumer_name=self.consumer_name, event_type=event_type).inc()
        logger.info(f"Duplicate message: {event_id}, skipping")

    def _processed(self, event_id: str, event_type: str, start: datetime) -> None:
        seconds = (datetime.now(UTC) - start).total_seconds()
        INBOX_PROCESSED.labels(consumer_name=self.consumer_name, event_type=event_type).inc()
        INBOX_PROCESSING_DURATION.labels(
            consumer_name=self.consumer_name, event_type=event_type
        ).observe(seconds)
        logger.info(f"Processed event: {event_id} ({int(seconds * 1000)}ms)")

    async def cleanup_old_entries(self, older_than_days: int = 7) -> int:
        """Delete this consumer's deliveries finished more than *older_than_days* ago.

        In the current tenant scope only. A redelivery of a deleted event is
        processed again, so keep entries longer than the broker can redeliver.
        """
        before = datetime.now(UTC) - timedelta(days=older_than_days)
        deleted = await self.log.delete_deliveries(self.consumer_name, before)
        logger.info(f"Cleaned up {deleted} old inbox entries")
        return deleted
