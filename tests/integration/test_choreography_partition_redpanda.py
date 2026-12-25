"""Trackers in one Kafka consumer group, on a real broker: Redpanda's (#741).

The bus keys each message by correlation id, so a transaction's events share a
partition, and the group gives each partition to one tracker: each transaction is
observed by one tracker, in publish order, and announced once.
"""

from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from typing import Any

import pytest

pytest.importorskip("aiokafka")
kafka = pytest.importorskip("testcontainers.kafka")

from sagaz.choreography import ChoreographyTracker, Event  # noqa: E402
from sagaz.choreography.buses.kafka import KafkaEventBus, KafkaEventBusConfig  # noqa: E402
from sagaz.core.listeners import SagaListener  # noqa: E402
from tests.unit._blueprint import ending

pytestmark = pytest.mark.integration

TOPIC = "sagaz.tracker.partitioned"
PARTITIONS = 4
TRACKERS = 2
TRANSACTIONS = 20
DONE = "order.done"


@pytest.fixture(scope="module")
def redpanda():
    try:
        container = kafka.RedpandaContainer()
        container.start()
    except Exception as exc:  # Docker unavailable
        pytest.skip(f"Redpanda container unavailable: {exc}")
    yield container
    container.stop()


class Announcements(SagaListener):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.calls.append(("start", saga_id))

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.calls.append(("complete", saga_id))


async def create_topic(bootstrap: str) -> None:
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic

    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
    await admin.start()
    try:
        await admin.create_topics([NewTopic(TOPIC, PARTITIONS, 1)])
    finally:
        await admin.close()


def bus(bootstrap: str, group: str, name: str) -> KafkaEventBus:
    return KafkaEventBus(
        KafkaEventBusConfig(
            bootstrap_servers=bootstrap,
            topic=TOPIC,
            consumer_group=group,
            consumer_name=name,
            auto_offset_reset="earliest",
        )
    )


async def until(condition: Any, timeout: float = 60.0) -> None:
    for _ in range(int(timeout / 0.1)):
        if condition():
            return
        await asyncio.sleep(0.1)
    msg = "timed out"
    raise AssertionError(msg)


def balanced(buses: list[KafkaEventBus]) -> bool:
    """Every partition assigned, each to one tracker, and every tracker has some."""
    assigned = [{tp.partition for tp in b._consumer.assignment()} for b in buses]
    every = set().union(*assigned)
    disjoint = sum(len(a) for a in assigned) == len(every)
    return all(assigned) and disjoint and every == set(range(PARTITIONS))


async def test_a_consumer_group_of_trackers_announces_each_transaction_once(redpanda) -> None:
    bootstrap = redpanda.get_bootstrap_server()
    await create_topic(bootstrap)
    listener = Announcements()
    seen: dict[int, list[Event]] = defaultdict(list)
    buses = [bus(bootstrap, "sagaz-trackers", f"tracker-{i}") for i in range(TRACKERS)]
    trackers = [
        ChoreographyTracker(b, choreography=ending({DONE}), listeners=[listener]) for b in buses
    ]
    producer = bus(bootstrap, "sagaz-producer", "producer")
    published: list[Event] = []
    try:
        for index, (one_bus, tracker) in enumerate(zip(buses, trackers, strict=True)):

            async def record(event: Event, index: int = index) -> None:
                seen[index].append(event)

            one_bus.subscribe("*", record)
            await one_bus.start()
            await tracker.start()
        await until(lambda: balanced(buses))
        await producer.start()
        chains = []
        for n in range(TRANSACTIONS):
            first = Event("order.placed", saga_id=f"t-{n}", source="orders")
            step = Event("stock.reserved", saga_id=first.saga_id, source="inventory")
            step = step.caused_by(first)
            done = Event(DONE, saga_id=first.saga_id, source="shipping").caused_by(step)
            chains.append([first, step, done])
        for position in range(3):  # transactions interleaved, as on a busy topic
            for chain in chains:
                await producer.publish(chain[position])
                published.append(chain[position])
        await until(lambda: sum(1 for c in listener.calls if c[0] == "complete") >= TRANSACTIONS)
        await asyncio.sleep(1)  # anything announced twice would show by now
    finally:
        for tracker in trackers:
            await tracker.stop()
        for one in [*buses, producer]:
            await one.stop()

    owners: dict[str, set[int]] = defaultdict(set)
    for index, events in seen.items():
        for event in events:
            owners[event.saga_id or ""].add(index)
    assert len(owners) == TRANSACTIONS
    assert all(len(found) == 1 for found in owners.values()), owners
    assert len(seen) == TRACKERS  # both trackers had work
    for events in seen.values():
        for cid in {e.saga_id for e in events}:
            mine = [e.event_id for e in events if e.saga_id == cid]
            assert mine == [e.event_id for e in published if e.saga_id == cid]
    expected = Counter(
        {(hook, f"t-{n}"): 1 for n in range(TRANSACTIONS) for hook in ("start", "complete")}
    )
    assert Counter(listener.calls) == expected
