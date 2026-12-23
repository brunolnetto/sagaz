"""Redis Streams partitioned by correlation id: each tracker receives only its share (#855)."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from sagaz.choreography import Event, partition_of
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus

REDIS_URL = os.environ.get("SAGAZ_TEST_REDIS_URL")


class TestConfig:
    def test_streams(self):
        one = RedisStreamsBusConfig(stream_name="s")
        assert one.read_streams() == ["s"]
        four = RedisStreamsBusConfig(stream_name="s", partitions=4, read_partitions=(2, 0))
        assert four.read_streams() == ["s.0", "s.2"]
        assert RedisStreamsBusConfig(stream_name="s", partitions=3).read_streams() == [
            "s.0",
            "s.1",
            "s.2",
        ]

    @pytest.mark.parametrize("read", [(4,), ()])
    def test_read_partitions_are_some_of_the_partitions(self, read):
        with pytest.raises(ValueError, match="read_partitions"):
            RedisStreamsBusConfig(partitions=4, read_partitions=read)

    def test_from_env(self, monkeypatch):
        monkeypatch.setenv("SAGAZ_BUS_REDIS_PARTITIONS", "8")
        assert RedisStreamsBusConfig.from_env().partitions == 8


@pytest.mark.skipif(not REDIS_URL, reason="needs SAGAZ_TEST_REDIS_URL")
async def test_each_partition_tracker_receives_only_its_share_in_order() -> None:
    name = f"sagaz.test.{uuid.uuid4().hex[:8]}"
    config = {"url": REDIS_URL, "stream_name": name, "partitions": 2, "block_timeout_ms": 50}
    publisher = RedisStreamsEventBus(RedisStreamsBusConfig(**config, consumer_group="pub"))
    trackers = [
        RedisStreamsEventBus(
            RedisStreamsBusConfig(**config, consumer_group=f"tracker-{i}", read_partitions=(i,))
        )
        for i in range(2)
    ]
    everyone = RedisStreamsEventBus(RedisStreamsBusConfig(**config, consumer_group="engine"))
    seen: list[list[Event]] = [[], [], []]
    for i, bus in enumerate([*trackers, everyone]):

        async def note(event: Event, i: int = i) -> None:
            seen[i].append(event)

        bus.subscribe("*", note)
        await bus.start()
    await publisher.start()
    ids = [f"t-{n}" for n in range(20)]
    try:
        for step in range(3):
            for saga_id in ids:
                await publisher.publish(Event(f"step.{step}", {}, saga_id=saga_id))
        for _ in range(200):
            if len(seen[2]) == 60 and len(seen[0]) + len(seen[1]) == 60:
                break
            await asyncio.sleep(0.02)
        for i in range(2):
            assert seen[i]
            assert {partition_of(e.saga_id, 2) for e in seen[i]} == {i}
        assert len(seen[2]) == 60
        for saga_id in ids:  # a transaction's events stay in order
            steps = [e.event_type for e in seen[2] if e.saga_id == saga_id]
            assert steps == ["step.0", "step.1", "step.2"]
    finally:
        for bus in [publisher, *trackers, everyone]:
            await bus.stop()
        import redis.asyncio as aioredis

        client = aioredis.from_url(REDIS_URL)
        await client.delete(f"{name}.0", f"{name}.1")
        await client.aclose()
