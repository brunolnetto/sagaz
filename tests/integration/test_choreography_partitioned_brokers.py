"""Partitioned trackers on real brokers (#855).

- RabbitMQ: each partitioned tracker's queue gets a share of the transactions, through a
  consistent-hash exchange on ``saga_id``, every transaction whole and in order.
- Kafka: a tracker joins the group mid-transaction, forcing a rebalance; on the unified
  saga log each transaction's start and end are still announced once across trackers.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import defaultdict

import pytest

from sagaz.choreography import ChoreographyTracker, Event
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.tenant import tenant_scope
from tests.unit._blueprint import ending
from tests.unit.test_choreography_incremental_fold import DONE, make, write
from tests.unit.test_choreography_partition import Announcements

pytestmark = [pytest.mark.asyncio, pytest.mark.xdist_group(name="containers")]


async def eventually(condition, timeout: float = 60.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.1)
    return condition()


def amqp_url(container) -> str:
    try:
        return container.get_connection_url()
    except AttributeError:
        host = container.get_container_host_ip()
        return f"amqp://guest:guest@{host}:{container.get_exposed_port(5672)}/"


async def test_rabbitmq_trackers_each_get_a_whole_share(rabbitmq_container) -> None:
    from sagaz.choreography.buses.rabbitmq import RabbitMQEventBus, RabbitMQEventBusConfig

    url, run = amqp_url(rabbitmq_container), uuid.uuid4().hex[:8]
    exchange = f"sagaz.partitioned.{run}"

    def bus(queue: str, **options: object) -> RabbitMQEventBus:
        config = RabbitMQEventBusConfig(
            url=url, exchange_name=exchange, queue_name=f"{exchange}.{queue}", **options
        )
        return RabbitMQEventBus(config)

    publisher, everyone = bus("publisher"), bus("engine")
    trackers = [bus(f"tracker-{i}", partitioned=True) for i in range(2)]
    seen: list[list[Event]] = [[], [], []]
    for i, each in enumerate([*trackers, everyone]):

        async def note(event: Event, i: int = i) -> None:
            seen[i].append(event)

        each.subscribe("*", note)
        await each.start()
    await publisher.start()
    ids = [f"t-{n}" for n in range(40)]
    try:
        for step in range(3):
            for saga_id in ids:
                await publisher.publish(Event(f"step.{step}", {}, saga_id=saga_id))
        assert await eventually(lambda: len(seen[0]) + len(seen[1]) == 120 and len(seen[2]) == 120)
        shares = [{e.saga_id for e in seen[i]} for i in range(2)]
        assert shares[0], "both trackers get a share"
        assert shares[1], "both trackers get a share"
        assert not shares[0] & shares[1], "a transaction goes to one tracker"
        assert shares[0] | shares[1] == set(ids)
        for i in range(2):
            steps: dict[str, list[str]] = defaultdict(list)
            for event in seen[i]:
                steps[event.saga_id or ""].append(event.event_type)
            assert all(kinds == ["step.0", "step.1", "step.2"] for kinds in steps.values())
    finally:
        for each in [publisher, *trackers, everyone]:
            await each.stop()


async def test_kafka_a_rebalance_mid_transaction_announces_once(kafka_container) -> None:
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic

    from sagaz.choreography.buses.kafka import KafkaEventBus, KafkaEventBusConfig

    bootstrap, run = kafka_container.get_bootstrap_server(), uuid.uuid4().hex[:8]
    topic = f"sagaz.rebalance.{run}"
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
    await admin.start()
    try:
        await admin.create_topics([NewTopic(topic, num_partitions=4, replication_factor=1)])
    finally:
        await admin.close()

    def bus(name: str, group: str = "trackers") -> KafkaEventBus:
        return KafkaEventBus(
            KafkaEventBusConfig(
                bootstrap_servers=bootstrap,
                topic=topic,
                consumer_group=f"{group}-{run}",
                consumer_name=name,
                auto_offset_reset="earliest",
            )
        )

    log = InMemorySagaLogStore()
    listeners = [Announcements(), Announcements()]
    buses = [bus("tracker-a"), bus("tracker-b")]
    trackers = [
        ChoreographyTracker(
            buses[i], choreography=ending(DONE), saga_log=log, listeners=[listeners[i]]
        )
        for i in range(2)
    ]
    publisher = bus("publisher", group="publisher")
    ids = [f"r-{n}" for n in range(24)]
    firsts = {cid: make("order.placed", f"{cid}-a", None, "svc-a", 0, cid) for cid in ids}

    def announced(hook: str) -> list[str]:
        return [cid for one in listeners for kind, cid in one.calls if kind == hook]

    await publisher.start()
    await buses[0].start()
    await trackers[0].start()
    try:
        with tenant_scope("default"):
            for cid, first in firsts.items():
                await write(log, cid, [first], first=True)
                await publisher.publish(first)
        assert await eventually(lambda: len(announced("start")) == len(ids))
        await buses[1].start()  # a second tracker joins: the group rebalances
        await trackers[1].start()
        with tenant_scope("default"):
            for cid, first in firsts.items():
                done = make("order.done", f"{cid}-b", first.event_id, "svc-b", 1, cid)
                await write(log, cid, [done], first=False)
                await publisher.publish(done)
                await publisher.publish(first)  # redelivered, as a rebalance may do
        assert await eventually(lambda: len(announced("complete")) == len(ids))
        await asyncio.sleep(2)  # anything announced twice has had time to show
        assert sorted(announced("start")) == sorted(ids)
        assert sorted(announced("complete")) == sorted(ids)
    finally:
        for tracker in trackers:
            await tracker.stop()
        for each in [*buses, publisher]:
            await each.stop()
