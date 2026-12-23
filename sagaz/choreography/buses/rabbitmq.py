"""
RabbitMQ EventBus — distributed choreography transport via AMQP.

Uses ``aio-pika`` for async AMQP access with publisher confirms.  Events are
published to a topic exchange using the ``event_type`` as the routing key.
A single queue is bound to the exchange with the ``#`` wildcard so it receives
all event types; in-process handler dispatch is then performed locally.

Architecture
------------
- ``publish()`` serialises the ``Event`` to JSON and calls
  ``exchange.publish()`` with the ``event_type`` as the routing key.
- ``start()`` connects to RabbitMQ, declares the exchange and queue, binds
  the queue, and registers ``_on_message`` as the consumer callback.
- ``stop()`` cancels the consumer, closes the channel, and disconnects.
- ``subscribe()`` / ``unsubscribe()`` register/deregister in-process handlers.

Configuration
-------------
All options are exposed through ``RabbitMQEventBusConfig``.  Environment
variables follow the ``SAGAZ_BUS_RABBITMQ_*`` prefix:

    SAGAZ_BUS_RABBITMQ_URL          amqp://guest:guest@localhost/
    SAGAZ_BUS_RABBITMQ_EXCHANGE     sagaz.choreography
    SAGAZ_BUS_RABBITMQ_QUEUE        sagaz.choreography.queue
    SAGAZ_BUS_RABBITMQ_PREFETCH     100
    SAGAZ_BUS_RABBITMQ_HEARTBEAT    60
"""

from __future__ import annotations

import json
import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from sagaz.choreography.events import AbstractEventBus, Event, HandlerT
from sagaz.core.exceptions import MissingDependencyError

# mypy reads the imports alone: no ignore is needed with or without the dependency.
if TYPE_CHECKING:
    import aio_pika
    from aio_pika import DeliveryMode, ExchangeType, Message

    _RABBITMQ_AVAILABLE = True
else:
    try:
        import aio_pika
        from aio_pika import DeliveryMode, ExchangeType, Message

        _RABBITMQ_AVAILABLE = True
    except ImportError:
        _RABBITMQ_AVAILABLE = False
        aio_pika = None
        Message = None
        DeliveryMode = None
        ExchangeType = None

logger = logging.getLogger(__name__)

_JSON = "application/json"


class _Body(Protocol):
    """What :meth:`RabbitMQEventBus._decode` reads of an incoming aio-pika message."""

    body: bytes
    content_type: str | None


#: Content type of a body encoded by a serializer (schema registry wire format).
_SERIALIZED = "application/octet-stream"


@dataclass
class RabbitMQEventBusConfig:
    """
    Configuration for ``RabbitMQEventBus``.

    Parameters
    ----------
    url:
        AMQP connection URL.
    exchange_name:
        Name of the topic exchange used as the choreography bus.
    exchange_durable:
        Whether the exchange survives a broker restart.
    queue_name:
        Name of the queue to consume from.
    queue_durable:
        Whether the queue survives a broker restart.
    prefetch_count:
        QoS prefetch count (limits concurrent in-flight messages).
    heartbeat:
        AMQP heartbeat interval in seconds.
    serializer:
        How events become message bodies (#566): JSON when ``None``, else an
        ``EventSerializer`` such as ``SchemaRegistrySerializer(envelope="choreography")``,
        which encodes the whole event (``event.to_dict()``) under the exchange name as
        topic. JSON bodies are still read, so a bus can switch with messages in flight.
    observer:
        Consume from a queue of its own, deleted with the connection, instead of
        *queue_name* (#908): ``create_event_bus(observer=True)``.
    partitioned:
        Consume only a share of the transactions (#855): *queue_name* is bound, with
        *partition_weight*, to a consistent-hash exchange, ``<exchange_name>.by-saga``,
        that hashes each message's ``saga_id`` header. Every tracker of the group takes
        one queue of its own: each transaction goes to one of them, in order, while every
        participant still reads everything from the topic exchange. Needs the broker
        plugin ``rabbitmq_consistent_hash_exchange``.
    """

    url: str = "amqp://guest:guest@localhost/"
    exchange_name: str = "sagaz.choreography"
    exchange_durable: bool = True
    queue_name: str = "sagaz.choreography.queue"
    queue_durable: bool = True
    prefetch_count: int = 100
    heartbeat: int = 60
    serializer: Any = None
    observer: bool = False
    partitioned: bool = False
    partition_weight: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.partition_weight, int) or self.partition_weight < 1:
            msg = f"partition_weight must be an integer of 1 or more, not {self.partition_weight!r}"
            raise ValueError(msg)

    @classmethod
    def from_env(cls) -> RabbitMQEventBusConfig:
        """Build config from environment variables."""
        return cls(
            url=os.environ.get("SAGAZ_BUS_RABBITMQ_URL", "amqp://guest:guest@localhost/"),
            exchange_name=os.environ.get("SAGAZ_BUS_RABBITMQ_EXCHANGE", "sagaz.choreography"),
            queue_name=os.environ.get("SAGAZ_BUS_RABBITMQ_QUEUE", "sagaz.choreography.queue"),
            prefetch_count=int(os.environ.get("SAGAZ_BUS_RABBITMQ_PREFETCH", "100")),
            heartbeat=int(os.environ.get("SAGAZ_BUS_RABBITMQ_HEARTBEAT", "60")),
        )


class RabbitMQEventBus(AbstractEventBus):
    """
    Distributed ``EventBus`` backed by RabbitMQ (AMQP).

    Uses a **topic exchange** where the routing key is the ``event_type``
    string.  A single queue bound with the ``#`` wildcard receives all events;
    routing to specific in-process handlers happens after deserialization.

    Use ``start()`` before publishing or subscribing, and ``stop()`` on
    shutdown.

    Parameters
    ----------
    config:
        ``RabbitMQEventBusConfig`` instance.  Defaults to ``from_env()``.

    Raises
    ------
    MissingDependencyError
        If the ``aio-pika`` package is not installed.
    """

    def __init__(self, config: RabbitMQEventBusConfig | None = None) -> None:
        if not _RABBITMQ_AVAILABLE:
            pkg = "aio-pika"
            raise MissingDependencyError(pkg, feature="RabbitMQEventBus")
        self._config = config or RabbitMQEventBusConfig.from_env()
        self._handlers: dict[str, list[HandlerT]] = defaultdict(list)
        self._connection: Any = None
        self._channel: Any = None
        self._exchange: Any = None
        self._queue: Any = None
        self._consumer_tag: str | None = None
        self._published: list[Event] = []

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Connect to RabbitMQ, declare exchange/queue, and start consuming."""
        if self._connection is not None:
            return

        self._connection = await aio_pika.connect_robust(
            self._config.url,
            heartbeat=self._config.heartbeat,
        )
        self._channel = await self._connection.channel()
        await self._channel.set_qos(prefetch_count=self._config.prefetch_count)

        self._exchange = await self._channel.declare_exchange(
            self._config.exchange_name,
            ExchangeType.TOPIC,
            durable=self._config.exchange_durable,
        )
        if self._config.observer:
            self._queue = await self._channel.declare_queue(exclusive=True, auto_delete=True)
        else:
            self._queue = await self._channel.declare_queue(
                self._config.queue_name,
                durable=self._config.queue_durable,
            )
        if self._config.partitioned:  # a share of the transactions, by saga_id (#855)
            await self._queue.bind(
                await self._by_saga(), routing_key=str(self._config.partition_weight)
            )
        else:  # every routing key: handlers are routed locally
            await self._queue.bind(self._exchange, routing_key="#")
        self._consumer_tag = await self._queue.consume(self._on_message)

        logger.info(
            "RabbitMQEventBus started (exchange=%s, queue=%s)",
            self._config.exchange_name,
            self._config.queue_name,
        )

    async def _by_saga(self) -> object:
        """The consistent-hash exchange fed by the topic exchange: one share per queue."""
        name = f"{self._config.exchange_name}.by-saga"
        try:
            by_saga = await self._channel.declare_exchange(
                name,
                "x-consistent-hash",
                durable=self._config.exchange_durable,
                arguments={"hash-header": "saga_id"},
            )
        except Exception as error:
            msg = (
                f"RabbitMQ refused the consistent-hash exchange {name!r}: enable the broker "
                "plugin rabbitmq_consistent_hash_exchange to use partitioned=True"
            )
            raise RuntimeError(msg) from error
        await by_saga.bind(self._exchange, routing_key="#")
        return by_saga

    async def stop(self) -> None:
        """Cancel the consumer, close channel, and disconnect."""
        if self._queue is not None and self._consumer_tag is not None:
            await self._queue.cancel(self._consumer_tag)
            self._consumer_tag = None
        if self._channel is not None:
            await self._channel.close()
            self._channel = None
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
        self._exchange = self._queue = None
        logger.info("RabbitMQEventBus stopped")

    # ------------------------------------------------------------------
    # Subscription
    # ------------------------------------------------------------------

    def subscribe(self, event_type: str, handler: HandlerT) -> None:
        """Register *handler* for *event_type* (or ``"*"`` for all events)."""
        self._handlers[event_type].append(handler)
        logger.debug("Subscribed %s to %r", handler, event_type)

    def unsubscribe(self, event_type: str, handler: HandlerT) -> None:
        """Remove *handler* from *event_type* subscribers."""
        try:
            self._handlers[event_type].remove(handler)
        except ValueError:
            pass  # handler was not registered — silent no-op

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    async def publish(self, event: Event) -> None:
        """
        Publish *event* to the RabbitMQ exchange.

        The event is JSON-serialised to a persistent AMQP message and
        published with the ``event_type`` as the routing key.
        """
        if self._exchange is None:
            msg = "Call start() before publish()"
            raise RuntimeError(msg)
        serializer = self._config.serializer
        if serializer is None:
            payload, content_type = json.dumps(event.to_dict()).encode(), _JSON
        else:
            topic = self._config.exchange_name
            payload = await serializer.serialize(topic, event.to_dict(), event.event_type)
            content_type = _SERIALIZED
        message = Message(
            payload,
            delivery_mode=DeliveryMode.PERSISTENT,
            content_type=content_type,
            headers={"saga_id": event.saga_id or ""},  # what a partitioned tracker hashes
        )
        await self._exchange.publish(message, routing_key=event.event_type)
        self._published.append(event)
        logger.debug(
            "Published %r to exchange %s (key=%s)",
            event,
            self._config.exchange_name,
            event.event_type,
        )

    # ------------------------------------------------------------------
    # Consumer callback (internal)
    # ------------------------------------------------------------------

    async def _on_message(self, message: Any) -> None:
        """Deserialise an incoming AMQP message and dispatch to handlers."""
        async with message.process():
            try:
                event = await self._decode(message)
            except Exception:
                logger.exception("Failed to deserialise RabbitMQ message")
                return

            handlers = list(self._handlers.get(event.event_type, []))
            handlers += list(self._handlers.get("*", []))
            for handler in handlers:
                try:
                    await handler(event)
                except Exception:
                    logger.exception("Handler %s raised on event %r", handler, event.event_type)

    async def _decode(self, message: _Body) -> Event:
        """The event in *message*: JSON, or encoded by the configured serializer."""
        serializer = self._config.serializer
        if serializer is None or message.content_type == _JSON:
            return Event.from_dict(json.loads(message.body.decode()))
        payload = await serializer.deserialize(self._config.exchange_name, message.body)
        return Event.from_dict(payload)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def published(self) -> list[Event]:
        """Events published via this bus instance (for testing/debugging)."""
        return list(self._published)

    def clear_history(self) -> None:
        """Discard the recorded publish history."""
        self._published.clear()

    def handler_count(self, event_type: str) -> int:
        """Return the number of handlers registered for *event_type*."""
        return len(self._handlers.get(event_type, []))
