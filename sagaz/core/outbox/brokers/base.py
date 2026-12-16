"""
Message Broker Protocol - Abstract interface for message brokers.

This module defines the protocol that all message broker implementations
must follow, enabling support for Kafka, RabbitMQ, NATS, and others.
"""

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol, TypeVar, runtime_checkable

import sagaz.core._checks as _checks
from sagaz.core.outbox.serialization import EventSerializer, JsonEventSerializer
from sagaz.core.outbox.types import OutboxEvent

_T = TypeVar("_T")


@runtime_checkable
class MessageBroker(Protocol):
    """
    Protocol for message broker implementations.

    All broker implementations (Kafka, RabbitMQ, NATS, etc.) must
    implement this protocol to be usable with the outbox pattern.
    """

    async def connect(self) -> None:
        """
        Connect to the message broker.

        Establishes the connection and prepares for publishing.

        Raises:
            BrokerConnectionError: If connection fails
        """
        ...

    async def publish(
        self,
        topic: str,
        message: bytes,
        headers: dict[str, str] | None = None,
        key: str | None = None,
    ) -> None:
        """
        Publish a message to the broker.

        Args:
            topic: Topic/queue/exchange to publish to
            message: Message payload as bytes
            headers: Optional message headers
            key: Optional message key for partitioning

        Raises:
            BrokerError: If publishing fails
        """
        ...

    async def close(self) -> None:
        """Close the broker connection."""
        ...

    async def health_check(self) -> bool:
        """
        Check if the broker connection is healthy.

        Returns:
            True if healthy, False otherwise
        """
        ...


class BrokerError(Exception):
    """Base exception for broker errors."""


class BrokerConnectionError(BrokerError):
    """Error connecting to the broker."""


class BrokerPublishError(BrokerError):
    """Error publishing a message."""


@dataclass
class BrokerConfig:
    """
    Base configuration for message brokers.

    Subclass for broker-specific config.

    Attributes:
        connection_timeout_seconds: Timeout of one connection attempt
        publish_timeout_seconds: Longest one publish may take; a slower one raises
            ``BrokerPublishError``, and the outbox worker retries the event
        retry_count: Further connection attempts after a failed ``connect()``
        retry_backoff_seconds: Wait before the first retry, doubled before each next one
    """

    # Common settings
    connection_timeout_seconds: float = 30.0
    publish_timeout_seconds: float = 10.0
    retry_count: int = 3
    retry_backoff_seconds: float = 1.0

    def __post_init__(self) -> None:
        """Refuse a value no broker can run with, naming the field (#730)."""
        where = type(self).__name__
        _checks.number(f"{where}.connection_timeout_seconds", self.connection_timeout_seconds)
        _checks.number(f"{where}.publish_timeout_seconds", self.publish_timeout_seconds)
        _checks.number(f"{where}.retry_count", self.retry_count, inclusive=True, integer=True)
        _checks.number(f"{where}.retry_backoff_seconds", self.retry_backoff_seconds, inclusive=True)


class BaseBroker(ABC):
    """
    Abstract base class for message broker implementations.

    Provides common functionality and enforces the MessageBroker protocol.
    """

    def __init__(self, config: BrokerConfig | None = None) -> None:
        self.config = config or BrokerConfig()
        self._connected = False
        # How publish_event encodes the envelope (ADR-014): JSON unless replaced,
        # e.g. by sagaz.integrations.schema_registry.SchemaRegistrySerializer.
        self.serializer: EventSerializer = JsonEventSerializer()

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection to the broker."""
        ...

    @abstractmethod
    async def publish(
        self,
        topic: str,
        message: bytes,
        headers: dict[str, str] | None = None,
        key: str | None = None,
    ) -> None:
        """Publish a message to the broker."""
        ...

    @abstractmethod
    async def close(self) -> None:
        """Close the broker connection."""
        ...

    @abstractmethod
    async def health_check(self) -> bool:
        """Check broker health."""
        ...

    async def _connect_with_retries(self, attempt: Callable[[], Awaitable[None]]) -> None:
        """Run *attempt* until it connects: ``retry_count`` more times, backing off (#962).

        Only a ``BrokerConnectionError`` is retried. The waits are ``retry_backoff_seconds``,
        then twice that, and so on.
        """
        delay = self.config.retry_backoff_seconds
        for retries_left in range(self.config.retry_count, -1, -1):
            try:
                await attempt()
                return
            except BrokerConnectionError:
                if not retries_left:
                    raise
            await asyncio.sleep(delay)
            delay *= 2

    async def _bounded_publish(self, publishing: Awaitable[_T]) -> _T:
        """Await *publishing* for at most ``publish_timeout_seconds`` (#962)."""
        timeout = self.config.publish_timeout_seconds
        try:
            return await asyncio.wait_for(publishing, timeout)
        except TimeoutError as e:
            msg = f"Publish did not complete within publish_timeout_seconds={timeout}"
            raise BrokerPublishError(msg) from e

    @property
    def is_connected(self) -> bool:
        """Check if broker is connected."""
        return self._connected

    async def publish_event(
        self,
        event: OutboxEvent,
        topic: str | None = None,
    ) -> None:
        """
        Publish an outbox event to the broker.

        This is a convenience method that serializes the event
        and publishes it with appropriate headers. The owning tenant
        (ADR-020) is sent both as the ``tenant_id`` header and in the body;
        it overrides any ``tenant_id`` in ``event.headers``.

        Args:
            event: The outbox event to publish
            topic: Optional topic override (defaults to event_type)
        """
        topic = topic or event.event_type

        # Build message payload
        payload = {
            "event_id": event.event_id,
            "saga_id": event.saga_id,
            "aggregate_type": event.aggregate_type,
            "aggregate_id": event.aggregate_id,
            "event_type": event.event_type,
            "tenant_id": event.tenant_id,
            "payload": event.payload,
            "timestamp": event.created_at.isoformat() if event.created_at else None,
        }

        message = await self.serializer.serialize(topic, payload, event.event_type)

        # Merge headers
        headers = {
            "event_id": event.event_id,
            "saga_id": event.saga_id,
            "event_type": event.event_type,
            "content_type": "application/json",
            **event.headers,
            "tenant_id": event.tenant_id,
        }

        await self.publish(
            topic=topic,
            message=message,
            headers=headers,
            key=event.aggregate_id,
        )
