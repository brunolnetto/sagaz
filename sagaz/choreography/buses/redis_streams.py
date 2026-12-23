"""
Redis Streams EventBus — distributed choreography transport.

Uses Redis Streams (XADD / XREADGROUP) so that choreographed sagas can span
multiple processes or services without requiring Kafka or RabbitMQ.

Architecture
------------
- ``publish()`` serialises the ``Event`` to JSON and issues an ``XADD`` to
  the configured stream.
- ``start()`` launches a background asyncio task that loops on ``XREADGROUP``
  and dispatches received events to locally-registered handlers.
- ``stop()`` cancels the reader task and closes the Redis connection.
- ``subscribe()`` / ``unsubscribe()`` register/deregister in-process handlers
  (same API as ``EventBus``).

Thread-safety
-------------
The bus is designed for single-event-loop use.  Do not share an instance
across threads.

Configuration
-------------
All options are exposed through ``RedisStreamsBusConfig``.  Environment
variables follow the same naming as ``RedisBrokerConfig``.

    SAGAZ_BUS_REDIS_URL               redis://localhost:6379/0
    SAGAZ_BUS_REDIS_STREAM_NAME       sagaz.choreography
    SAGAZ_BUS_REDIS_CONSUMER_GROUP    sagaz
    SAGAZ_BUS_REDIS_CONSUMER_NAME     worker-1
    SAGAZ_BUS_REDIS_BLOCK_TIMEOUT_MS  1000
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import sagaz.core._checks as _checks
from sagaz.choreography._partition import partition_of
from sagaz.choreography.buses._redis_fields import event_to_fields as _event_to_fields
from sagaz.choreography.buses._redis_fields import fields_to_event as _fields_to_event
from sagaz.choreography.events import AbstractEventBus, Event, HandlerT
from sagaz.core.exceptions import MissingDependencyError

# mypy reads the imports alone: no ignore is needed with or without the dependency.
if TYPE_CHECKING:
    import redis.asyncio as aioredis

    _REDIS_AVAILABLE = True
else:
    try:
        import redis.asyncio as aioredis

        _REDIS_AVAILABLE = True
    except ImportError:
        _REDIS_AVAILABLE = False
        aioredis = None

logger = logging.getLogger(__name__)

_FIELD_ENVELOPE = b"envelope"

_LAST_DELIVERED = ">"  # consume only new messages per consumer group


@dataclass
class RedisStreamsBusConfig:
    """
    Configuration for ``RedisStreamsEventBus``.

    Parameters
    ----------
    url:
        Redis connection URL.
    stream_name:
        Name of the Redis stream used as the choreography bus.
    consumer_group:
        Consumer group name.  All instances in the same group share the
        message load; use the *same* group name per service type.
    consumer_name:
        Unique consumer name within the group (e.g. hostname + pid).
    block_timeout_ms:
        How long (ms) ``XREADGROUP`` blocks waiting for new messages.
        Lower values increase poll frequency but also CPU usage.
    max_stream_length:
        Maximum stream length; older entries are trimmed automatically.
    read_count:
        Number of messages to fetch per ``XREADGROUP`` call.
    serializer:
        How events are encoded (#566): one field per event attribute when ``None``,
        else an ``EventSerializer`` such as
        ``SchemaRegistrySerializer(envelope="choreography")``. It encodes the whole
        event (``event.to_dict()``) under the stream name as topic into an
        ``envelope`` field, next to plain ``event_type`` and ``saga_id`` fields for
        inspection. Entries without ``envelope`` are still read, so a stream can
        switch with entries in flight.
    observer:
        Read from now on in a group of its own, deleted by ``stop()``, instead of taking
        messages from *consumer_group* (#908): ``create_event_bus(observer=True)``.
    partitions / read_partitions:
        With *partitions* above 1, events go to ``<stream_name>.<i>``, where *i* is
        ``partition_of(saga_id, partitions)``: a transaction's events stay in one stream,
        in order (#855). The bus reads *read_partitions* (default: all of them): a
        partition's tracker reads only its own, in a consumer group of its own, so it
        receives only its share. Every participant reads them all.
    """

    url: str = "redis://localhost:6379/0"
    stream_name: str = "sagaz.choreography"
    consumer_group: str = "sagaz"
    consumer_name: str = "worker-1"
    block_timeout_ms: int = 1000
    max_stream_length: int = 50_000
    read_count: int = 100
    serializer: Any = None
    observer: bool = False
    partitions: int = 1
    read_partitions: tuple[int, ...] | None = None

    def __post_init__(self) -> None:
        # 0 ms blocks until a message arrives, as XREADGROUP BLOCK 0 does (#731).
        _checks.number("block_timeout_ms", self.block_timeout_ms, inclusive=True, integer=True)
        _checks.number("max_stream_length", self.max_stream_length, integer=True)
        _checks.number("read_count", self.read_count, integer=True)
        _checks.number("partitions", self.partitions, integer=True)
        if self.read_partitions is not None:
            outside = sorted(set(self.read_partitions) - set(range(self.partitions)))
            if outside or not self.read_partitions:
                msg = f"read_partitions must be some of range({self.partitions}), not {outside or '()'}"
                raise ValueError(msg)

    def stream(self, partition: int) -> str:
        """The stream of *partition*: the stream name itself without partitions."""
        return self.stream_name if self.partitions == 1 else f"{self.stream_name}.{partition}"

    def read_streams(self) -> list[str]:
        """The streams this bus reads."""
        read = range(self.partitions) if self.read_partitions is None else self.read_partitions
        return [self.stream(i) for i in sorted(set(read))]

    @classmethod
    def from_env(cls) -> RedisStreamsBusConfig:
        """Build config from environment variables."""
        return cls(
            url=os.environ.get("SAGAZ_BUS_REDIS_URL", "redis://localhost:6379/0"),
            stream_name=os.environ.get("SAGAZ_BUS_REDIS_STREAM_NAME", "sagaz.choreography"),
            consumer_group=os.environ.get("SAGAZ_BUS_REDIS_CONSUMER_GROUP", "sagaz"),
            consumer_name=os.environ.get("SAGAZ_BUS_REDIS_CONSUMER_NAME", "worker-1"),
            block_timeout_ms=int(os.environ.get("SAGAZ_BUS_REDIS_BLOCK_TIMEOUT_MS", "1000")),
            partitions=int(os.environ.get("SAGAZ_BUS_REDIS_PARTITIONS", "1")),
        )


class RedisStreamsEventBus(AbstractEventBus):
    """
    Distributed ``EventBus`` backed by Redis Streams.

    Use ``start()`` before publishing or subscribing, and ``stop()`` on
    shutdown.  Suitable as a drop-in replacement for the in-process
    ``EventBus`` when distributed choreography is needed.

    Parameters
    ----------
    config:
        ``RedisStreamsBusConfig`` instance.  Defaults to ``from_env()``.

    Raises
    ------
    MissingDependencyError
        If the ``redis`` package is not installed.
    """

    def __init__(self, config: RedisStreamsBusConfig | None = None) -> None:
        if not _REDIS_AVAILABLE:
            pkg = "redis"
            raise MissingDependencyError(pkg, feature="RedisStreamsEventBus")
        self._config = config or RedisStreamsBusConfig.from_env()
        self._handlers: dict[str, list[HandlerT]] = defaultdict(list)
        self._client: Any = None
        self._reader_task: asyncio.Task[None] | None = None
        self._published: list[Event] = []
        self._group = self._config.consumer_group
        if self._config.observer:
            self._group = f"{self._group}-observer-{uuid4()}"

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Connect to Redis, ensure the consumer group exists, start reader."""
        if self._reader_task is not None and not self._reader_task.done():
            return
        self._client = aioredis.from_url(self._config.url, decode_responses=False)
        for stream in self._config.read_streams():  # idempotent: BUSYGROUP if it exists
            try:
                await self._client.xgroup_create(
                    stream, self._group, id="$" if self._config.observer else "0", mkstream=True
                )
            except Exception as exc:
                if "BUSYGROUP" not in str(exc):
                    raise
        self._reader_task = asyncio.create_task(self._reader_loop(), name="sagaz-chorus-reader")
        logger.info(
            "RedisStreamsEventBus started (stream=%s, group=%s)",
            self._config.stream_name,
            self._group,
        )

    async def stop(self) -> None:
        """Cancel the reader task and close the Redis connection."""
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass  # expected when cancelling the reader task — not an error
            self._reader_task = None
        if self._client:
            if self._config.observer:
                for stream in self._config.read_streams():
                    await self._client.xgroup_destroy(stream, self._group)
            await self._client.aclose()
            self._client = None
        logger.info("RedisStreamsEventBus stopped")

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
        Publish *event* to the Redis stream.

        The event is serialised to stream fields and written via ``XADD``.
        The reader loop on every consumer will receive it and dispatch
        to locally-registered handlers.
        """
        if self._client is None:
            msg = "Call start() before publish()"
            raise RuntimeError(msg)
        fields = await self._encode(event)
        partition = partition_of(event.saga_id, self._config.partitions)
        await self._client.xadd(
            self._config.stream(partition),
            fields,
            maxlen=self._config.max_stream_length,
            approximate=True,
        )
        self._published.append(event)
        logger.debug("Published %r to stream %s", event, self._config.stream_name)

    async def _encode(self, event: Event) -> dict[str, str | bytes]:
        """*event* as stream fields: one per attribute, or a serializer's envelope."""
        serializer = self._config.serializer
        if serializer is None:
            return dict(_event_to_fields(event))
        topic = self._config.stream_name
        envelope: bytes = await serializer.serialize(topic, event.to_dict(), event.event_type)
        return {
            "envelope": envelope,
            "event_type": event.event_type,
            "saga_id": event.saga_id or "",
        }

    async def _decode(self, fields: dict[bytes, bytes]) -> Event:
        """The event in *fields*; entries without an envelope use the field mapping."""
        envelope = fields.get(_FIELD_ENVELOPE)
        if envelope is None:
            return _fields_to_event(fields)
        serializer = self._config.serializer
        if serializer is None:
            msg = "an encoded envelope needs RedisStreamsBusConfig(serializer=...) to be read"
            raise ValueError(msg)
        return Event.from_dict(await serializer.deserialize(self._config.stream_name, envelope))

    # ------------------------------------------------------------------
    # Reader loop (internal)
    # ------------------------------------------------------------------

    async def _reader_loop(self) -> None:
        """Background task: read from Redis Streams and dispatch to handlers."""
        while True:
            try:
                results = await self._client.xreadgroup(
                    self._group,
                    self._config.consumer_name,
                    dict.fromkeys(self._config.read_streams(), _LAST_DELIVERED),
                    count=self._config.read_count,
                    block=self._config.block_timeout_ms,
                )
                if not results:
                    continue
                for stream, messages in results:
                    for msg_id, fields in messages:
                        await self._dispatch(fields)
                        await self._client.xack(stream, self._group, msg_id)
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("RedisStreamsEventBus reader error")
                await asyncio.sleep(0.5)

    async def _dispatch(self, fields: dict[bytes, bytes]) -> None:
        """Deserialise one stream message and invoke matching handlers."""
        try:
            event = await self._decode(fields)
        except Exception:
            logger.exception("Failed to deserialise event fields: %s", fields)
            return

        handlers = list(self._handlers.get(event.event_type, []))
        handlers += list(self._handlers.get("*", []))
        for handler in handlers:
            try:
                await handler(event)
            except Exception:
                logger.exception("Handler %s raised on event %r", handler, event.event_type)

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
