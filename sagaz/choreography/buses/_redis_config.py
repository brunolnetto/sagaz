"""Configuration of the Redis Streams choreography bus (``RedisStreamsEventBus``)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import sagaz.core._checks as _checks

__all__ = ["RedisStreamsBusConfig"]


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
    claim_min_idle_ms:
        An entry a consumer of the group read and did not acknowledge for this long
        (its process died in the handler) is taken and handled again, by this consumer
        (#630). Default 600,000 (10 minutes). Keep it above the engine's delivery lease
        (``ChoreographyEngine(delivery_lease=...)``, by default
        ``(max_retries + 1) * timeout`` plus the backoffs and a minute, 5 minutes with
        the default retries): a redelivery the participant receives while the lease of
        the crashed delivery holds is dropped as a duplicate and acknowledged.
    claim_interval_ms:
        How often the bus looks for such entries, and resets the idle time of the
        entries it is still handling, so that a live consumer keeps them however long
        its handlers run (default 30,000; below *claim_min_idle_ms*).
    max_deliveries:
        An entry delivered this many times without being acknowledged (it crashed the
        consumer each time) is not delivered again: it is copied to
        *dead_letter_stream*, when set, logged and acknowledged (default 5).
    dead_letter_stream:
        Where such entries go, with ``dead_letter_stream``, ``dead_letter_id`` and
        ``dead_letter_deliveries`` fields added; ``None`` (default): logged only.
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
    claim_min_idle_ms: int = 600_000
    claim_interval_ms: int = 30_000
    max_deliveries: int = 5
    dead_letter_stream: str | None = None

    def __post_init__(self) -> None:
        # 0 ms blocks until a message arrives, as XREADGROUP BLOCK 0 does (#731).
        _checks.number("block_timeout_ms", self.block_timeout_ms, inclusive=True, integer=True)
        _checks.number("max_stream_length", self.max_stream_length, integer=True)
        _checks.number("read_count", self.read_count, integer=True)
        _checks.number("partitions", self.partitions, integer=True)
        _checks.number("claim_min_idle_ms", self.claim_min_idle_ms, integer=True)
        _checks.number("claim_interval_ms", self.claim_interval_ms, integer=True)
        _checks.number("max_deliveries", self.max_deliveries, integer=True)
        if self.claim_interval_ms >= self.claim_min_idle_ms:
            msg = (
                f"claim_interval_ms ({self.claim_interval_ms}) must be below claim_min_idle_ms "
                f"({self.claim_min_idle_ms}), or entries still being handled are taken"
            )
            raise ValueError(msg)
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
        env = os.environ.get
        return cls(
            url=env("SAGAZ_BUS_REDIS_URL", "redis://localhost:6379/0"),
            stream_name=env("SAGAZ_BUS_REDIS_STREAM_NAME", "sagaz.choreography"),
            consumer_group=env("SAGAZ_BUS_REDIS_CONSUMER_GROUP", "sagaz"),
            consumer_name=env("SAGAZ_BUS_REDIS_CONSUMER_NAME", "worker-1"),
            block_timeout_ms=int(env("SAGAZ_BUS_REDIS_BLOCK_TIMEOUT_MS", "1000")),
            partitions=int(env("SAGAZ_BUS_REDIS_PARTITIONS", "1")),
            claim_min_idle_ms=int(env("SAGAZ_BUS_REDIS_CLAIM_MIN_IDLE_MS", "600000")),
            claim_interval_ms=int(env("SAGAZ_BUS_REDIS_CLAIM_INTERVAL_MS", "30000")),
            max_deliveries=int(env("SAGAZ_BUS_REDIS_MAX_DELIVERIES", "5")),
            dead_letter_stream=env("SAGAZ_BUS_REDIS_DEAD_LETTER_STREAM") or None,
        )
