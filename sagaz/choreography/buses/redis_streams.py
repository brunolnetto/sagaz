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
    SAGAZ_BUS_REDIS_CLAIM_MIN_IDLE_MS 600000
    SAGAZ_BUS_REDIS_CLAIM_INTERVAL_MS 30000
    SAGAZ_BUS_REDIS_MAX_DELIVERIES    5
    SAGAZ_BUS_REDIS_DEAD_LETTER_STREAM (none)

Redelivery
----------
An entry is acknowledged after its handlers ran. One a consumer read and never
acknowledged (its process died in a handler) is taken back once idle for
``claim_min_idle_ms``, by any consumer of the group, and handled again, up to
``max_deliveries`` times (#630, see ``_redis_pending``). Needs Redis 6.2 or later.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sagaz.choreography._partition import partition_of
from sagaz.choreography.buses._redis_config import RedisStreamsBusConfig
from sagaz.choreography.buses._redis_fields import event_to_fields as _event_to_fields
from sagaz.choreography.buses._redis_fields import fields_to_event as _fields_to_event
from sagaz.choreography.buses._redis_pending import Entry, Pending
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

__all__ = ["RedisStreamsBusConfig", "RedisStreamsEventBus"]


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
        self._keeper_task: asyncio.Task[None] | None = None
        self._published: list[Event] = []
        self._group = self._config.consumer_group
        if self._config.observer:
            self._group = f"{self._group}-observer-{uuid4()}"
        self._pending: Pending | None = None  # an observer's group has no one to take from
        #: Each stream's entries read and not acknowledged yet, kept claimed (#630).
        self._inflight: dict[bytes | str, set[bytes]] = {}
        self._next_claim = 0.0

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
        if not self._config.observer:
            self._pending = Pending(self._client, self._config, self._group)
            self._next_claim = 0.0  # what an earlier run left pending, first
            self._keeper_task = asyncio.create_task(self._keep_claimed(), name="sagaz-chorus-keep")
        self._reader_task = asyncio.create_task(self._reader_loop(), name="sagaz-chorus-reader")
        logger.info(
            "RedisStreamsEventBus started (stream=%s, group=%s)",
            self._config.stream_name,
            self._group,
        )

    async def stop(self) -> None:
        """Cancel the reader task and close the Redis connection.

        Entries read and not acknowledged stay pending: they are handled again once
        idle for ``claim_min_idle_ms`` (#630).
        """
        for task in (self._reader_task, self._keeper_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass  # expected when cancelling the task — not an error
        self._reader_task = self._keeper_task = self._pending = None
        self._inflight.clear()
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
                await self._read_once()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("RedisStreamsEventBus reader error")
                await asyncio.sleep(0.5)

    async def _read_once(self) -> None:
        """Handle the entries left pending when due (#630), then the new ones."""
        await self._claim_due()
        block = self._config.block_timeout_ms
        if self._pending is not None:  # wake up to look for pending entries in time
            block = min(block or self._config.claim_interval_ms, self._config.claim_interval_ms)
        results = await self._client.xreadgroup(
            self._group,
            self._config.consumer_name,
            dict.fromkeys(self._config.read_streams(), _LAST_DELIVERED),
            count=self._config.read_count,
            block=block,
        )
        for stream, messages in results or []:
            await self._handle(stream, messages)

    async def _claim_due(self) -> None:
        """Every ``claim_interval_ms``: handle the group's entries idle long enough."""
        if self._pending is None or time.monotonic() < self._next_claim:
            return
        self._next_claim = time.monotonic() + self._config.claim_interval_ms / 1000
        for stream in self._config.read_streams():
            entries = await self._pending.claim(stream)
            if len(entries) >= self._config.read_count:
                self._next_claim = 0.0  # there may be more: next round
            await self._handle(stream, entries)

    async def _handle(self, stream: bytes | str, entries: list[Entry]) -> None:
        """Dispatch and acknowledge *entries*, kept claimed while they wait."""
        if not entries:
            return
        waiting = self._inflight[stream] = {msg_id for msg_id, _ in entries}
        try:
            for msg_id, fields in entries:
                if msg_id not in waiting:  # acknowledged by another consumer meanwhile
                    continue
                await self._dispatch(fields)
                await self._client.xack(stream, self._group, msg_id)
                waiting.discard(msg_id)
        finally:
            self._inflight.pop(stream, None)

    async def _keep_claimed(self) -> None:
        """Background task: reset the idle time of the entries still being handled."""
        pending = self._pending
        while pending is not None:
            await asyncio.sleep(self._config.claim_interval_ms / 1000)
            for stream, waiting in list(self._inflight.items()):
                ids = list(waiting)
                try:
                    kept = await pending.touch(stream, ids)
                except Exception:
                    logger.exception("RedisStreamsEventBus could not keep its entries claimed")
                    continue
                waiting.difference_update(set(ids) - kept)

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
