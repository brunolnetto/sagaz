"""
Tests for high-priority features:
1. Optimistic Sending Pattern
2. Consumer Inbox Pattern
3. Kubernetes Manifests (validated via yaml parsing)
"""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from sagaz.core.outbox.consumer_inbox import ConsumerInbox
from sagaz.core.outbox.optimistic_publisher import OptimisticPublisher
from sagaz.core.outbox.types import OutboxEvent, OutboxStatus
from sagaz.core.storage.saga_log import InMemorySagaLogStore


class TestOptimisticPublisher:
    """Test optimistic sending pattern."""

    @pytest.fixture
    def mock_storage(self):
        """Mock outbox storage."""
        storage = Mock()
        storage.update_status = AsyncMock()
        return storage

    @pytest.fixture
    def mock_broker(self):
        """Mock message broker."""
        broker = Mock()
        broker.publish_event = AsyncMock()
        return broker

    @pytest.fixture
    def publisher(self, mock_storage, mock_broker):
        """Create optimistic publisher."""
        return OptimisticPublisher(
            storage=mock_storage, broker=mock_broker, enabled=True, timeout_seconds=0.5
        )

    @pytest.fixture
    def sample_event(self):
        """Create sample outbox event."""
        return OutboxEvent(
            saga_id="saga-123",
            event_type="OrderCreated",
            aggregate_type="order",
            aggregate_id="order-456",
            payload={"order_id": "order-456", "amount": 99.99},
            headers={"trace_id": "trace-789"},
        )

    async def test_optimistic_send_success(
        self, publisher, sample_event, mock_broker, mock_storage
    ):
        """Test successful optimistic send."""
        # Act
        result = await publisher.publish_after_commit(sample_event)

        # Assert
        assert result is True
        mock_broker.publish_event.assert_called_once()
        mock_storage.update_status.assert_called_once_with(sample_event.event_id, OutboxStatus.SENT)

    async def test_optimistic_send_disabled(self, mock_storage, mock_broker, sample_event):
        """Test optimistic send when disabled."""
        # Arrange
        publisher = OptimisticPublisher(storage=mock_storage, broker=mock_broker, enabled=False)

        # Act
        result = await publisher.publish_after_commit(sample_event)

        # Assert
        assert result is False
        mock_broker.publish_event.assert_not_called()
        mock_storage.update_status.assert_not_called()

    async def test_optimistic_send_timeout(
        self, publisher, sample_event, mock_broker, mock_storage
    ):
        """Test optimistic send timeout fallback."""

        # Arrange - make broker slow
        async def slow_publish(*args, **kwargs):
            await asyncio.sleep(1.0)  # Exceeds 0.5s timeout

        mock_broker.publish_event.side_effect = slow_publish

        # Act
        result = await publisher.publish_after_commit(sample_event)

        # Assert
        assert result is False  # Failed, will fallback to polling
        mock_storage.update_status.assert_not_called()

    async def test_optimistic_send_broker_error(
        self, publisher, sample_event, mock_broker, mock_storage
    ):
        """Test optimistic send broker error fallback."""
        # Arrange
        mock_broker.publish_event.side_effect = Exception("Broker connection refused")

        # Act
        result = await publisher.publish_after_commit(sample_event)

        # Assert
        assert result is False  # Failed, will fallback to polling
        mock_storage.update_status.assert_not_called()

    async def test_it_publishes_the_event_as_the_worker_does(
        self, publisher, sample_event, mock_broker
    ):
        """One call to publish_event(event): the broker picks the topic and format (#605)."""
        await publisher.publish_after_commit(sample_event)
        mock_broker.publish_event.assert_called_once_with(sample_event)


class TestConsumerInbox:
    """Consumer inbox on the saga log (the full behavior: test_consumer_inbox_transactions)."""

    @pytest.fixture
    def log(self):
        return InMemorySagaLogStore()

    @pytest.fixture
    def inbox(self, log):
        return ConsumerInbox(log, consumer_name="order-service")

    async def test_process_idempotent_new_event(self, inbox, log):
        handler = AsyncMock(return_value={"processed": True})
        payload = {"order_id": "order-123"}

        result = await inbox.process_idempotent(
            event_id="event-456",
            source_topic="orders",
            event_type="OrderCreated",
            payload=payload,
            handler=handler,
        )

        assert result == {"processed": True}
        handler.assert_called_once_with(payload)
        assert not await log.claim_delivery("order-service", "event-456")  # finished

    async def test_process_idempotent_duplicate_event(self, inbox, log):
        await log.finish_delivery("order-service", "event-456")
        handler = AsyncMock()

        result = await inbox.process_idempotent(
            event_id="event-456",
            source_topic="orders",
            event_type="OrderCreated",
            payload={"order_id": "order-123"},
            handler=handler,
        )

        assert result is None  # Duplicate, not processed
        handler.assert_not_called()

    async def test_process_idempotent_handler_error(self, inbox):
        handler = AsyncMock(side_effect=ValueError("Invalid order"))

        with pytest.raises(ValueError, match="Invalid order"):
            await inbox.process_idempotent(
                event_id="event-456",
                source_topic="orders",
                event_type="OrderCreated",
                payload={"order_id": "order-123"},
                handler=handler,
            )

    async def test_cleanup_old_entries(self, inbox, log):
        log.delete_deliveries = AsyncMock(return_value=42)

        deleted = await inbox.cleanup_old_entries(older_than_days=7)

        assert deleted == 42
        participant, before = log.delete_deliveries.call_args.args
        assert participant == "order-service"
        assert datetime.now(UTC) - before >= timedelta(days=7)


class TestIntegrationOptimisticAndInbox:
    """Integration tests for optimistic sending + consumer inbox."""

    async def test_end_to_end_flow(self):
        """Test complete flow: optimistic send → consume with inbox."""
        # This would be a full integration test with real PostgreSQL
        # For now, we verify the interfaces work together

        # Mock storage
        storage = Mock()
        storage.update_status = AsyncMock()

        # Mock broker
        broker = Mock()
        broker.publish_event = AsyncMock()

        # Create publisher and inbox
        publisher = OptimisticPublisher(storage, broker, enabled=True)
        inbox = ConsumerInbox(InMemorySagaLogStore(), "test-consumer")

        # Producer side: optimistic send
        event = OutboxEvent(
            saga_id="saga-123",
            event_type="TestEvent",
            aggregate_type="test",
            aggregate_id="test-123",
            payload={"data": "value"},
            headers={"trace_id": "trace-123"},
        )

        success = await publisher.publish_after_commit(event)
        assert success is True

        # Consumer side: process with inbox
        handler = AsyncMock(return_value={"processed": True})
        result = await inbox.process_idempotent(
            event_id=event.event_id,
            source_topic="test-topic",
            event_type="TestEvent",
            payload=event.payload,
            handler=handler,
        )

        assert result == {"processed": True}
        handler.assert_called_once()


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
