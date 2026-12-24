"""One tracker per partition of correlation ids (#741).

Each transaction belongs to exactly one partition, its events reach that partition's
tracker in publish order, and N partitioned trackers announce each transaction once,
as one tracker does. On the unified log, the status write is a compare-and-set, so a
second tracker that observes a transaction (a rebalance, a redelivery) never announces
its end again.
"""

from __future__ import annotations

import gc
import weakref
import zlib
from collections import Counter, defaultdict
from typing import Any

import pytest

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    PartitionedBus,
    PartitionedTrackers,
    partition_of,
)
from sagaz.choreography import _retention as retention
from sagaz.choreography.buses.kafka import partition_key
from sagaz.core.listeners import SagaListener
from sagaz.core.storage import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.tenant import tenant_scope
from tests.unit._blueprint import ending
from tests.unit.test_choreography_incremental_fold import DONE, make, write

COMPLETIONS = ["order.shipped"]
TRANSACTIONS = 40


class Announcements(SagaListener):
    """Every saga-level announcement, as (hook, correlation id)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.calls.append(("start", saga_id))

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.calls.append(("complete", saga_id))

    async def on_saga_failed(
        self, saga_name: str, saga_id: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        self.calls.append(("failed", saga_id))


class Shop:
    """orders begins; inventory reserves; shipping ships, or fails for odd orders."""

    def __init__(self) -> None:
        self.orders = ChoreographedSaga(name="orders")
        self.participants = [
            self.orders,
            ChoreographedSaga(name="inventory").on(
                "order.created", self._step("stock.reserved"), self._undo
            ),
            ChoreographedSaga(name="shipping").on("stock.reserved", self._ship, self._undo),
        ]

    @staticmethod
    def _step(emits: str) -> Any:
        async def handler(event: Event, me: ChoreographedSaga) -> None:
            await me.emit(emits)

        return handler

    @staticmethod
    async def _ship(event: Event, me: ChoreographedSaga) -> None:
        if int((event.saga_id or "t-0").split("-")[1]) % 2:
            msg = "no courier"
            raise RuntimeError(msg)
        await me.emit("order.shipped")

    @staticmethod
    async def _undo(event: Event, me: ChoreographedSaga) -> None:
        return None


async def run_shop(bus: EventBus, saga_log: Any = None, count: int = TRANSACTIONS) -> None:
    """*count* transactions through the shop: even ones ship, odd ones roll back."""
    shop = Shop()
    engine = ChoreographyEngine(
        bus,
        retry_backoff_base=0,
        default_max_retries=0,
        saga_log=saga_log,
        relay_interval=3600,
    )
    for participant in shop.participants:
        engine.register(participant)
    await engine.start()
    try:
        for n in range(count):
            await shop.orders.begin("order.created", correlation_id=f"t-{n}")
            for _ in range(12):  # the unified log publishes through its relay
                if engine.relay is not None:
                    await engine.relay.relay()
    finally:
        await engine.stop()


def summary(status: Any) -> tuple[Any, ...]:
    """What a status says, without the times each tracker's own clock recorded."""
    ids = [e["event_id"] for e in status.events]
    return (status.status, ids, status.participants, status.failure, status.compensated_by)


def expected_calls(count: int = TRANSACTIONS) -> Counter[tuple[str, str]]:
    calls: Counter[tuple[str, str]] = Counter()
    for n in range(count):
        calls["start", f"t-{n}"] += 1
        calls["failed" if n % 2 else "complete", f"t-{n}"] += 1
    return calls


# -- partition_of ----------------------------------------------------------------------------


class TestPartitionOf:
    def test_it_is_a_crc32_of_the_correlation_id(self) -> None:
        """The same in every process: ``hash()`` would differ between runs."""
        for cid in ("t-1", "order-42", "ünïcode"):
            assert partition_of(cid, 7) == zlib.crc32(cid.encode()) % 7

    def test_every_partition_is_in_range_and_used(self) -> None:
        seen = {partition_of(f"t-{n}", 8) for n in range(500)}
        assert seen == set(range(8))

    def test_one_partition_owns_everything(self) -> None:
        assert {partition_of(f"t-{n}", 1) for n in range(50)} == {0}

    @pytest.mark.parametrize("cid", [None, ""])
    def test_events_without_a_correlation_id_go_to_partition_zero(self, cid: str | None) -> None:
        assert partition_of(cid, 5) == 0

    @pytest.mark.parametrize("partitions", [0, -1, 1.5, "2"])
    def test_a_partition_count_below_one_is_refused(self, partitions: Any) -> None:
        with pytest.raises((ValueError, TypeError)):
            partition_of("t-1", partitions)


# -- the bus view ----------------------------------------------------------------------------


class TestPartitionedBus:
    async def test_each_transaction_reaches_exactly_one_partition_in_order(self) -> None:
        bus = EventBus()
        n = 4
        seen: dict[int, list[Event]] = defaultdict(list)
        for index in range(n):
            view = PartitionedBus(bus, index, n)

            async def record(event: Event, index: int = index) -> None:
                seen[index].append(event)

            view.subscribe("*", record)
        published = []
        for step in range(5):
            for t in range(30):
                event = Event(f"step.{step}", saga_id=f"t-{t}")
                published.append(event)
                await bus.publish(event)
        owners: dict[str, set[int]] = defaultdict(set)
        for index, events in seen.items():
            for event in events:
                owners[event.saga_id or ""].add(index)
        assert all(len(found) == 1 for found in owners.values())
        assert len(owners) == 30
        assert sum(len(events) for events in seen.values()) == len(published)
        for index, events in seen.items():
            for t in range(30):
                cid = f"t-{t}"
                mine = [e.event_id for e in events if e.saga_id == cid]
                if mine:  # in publish order
                    assert index == partition_of(cid, n)
                    assert mine == [e.event_id for e in published if e.saga_id == cid]

    async def test_specific_event_types_are_filtered_too(self) -> None:
        bus = EventBus()
        got: list[str] = []

        async def handler(event: Event) -> None:
            got.append(event.saga_id or "")

        cids = [f"t-{n}" for n in range(20)]
        mine = [c for c in cids if partition_of(c, 3) == 1]
        PartitionedBus(bus, 1, 3).subscribe("order.created", handler)
        for cid in cids:
            await bus.publish(Event("order.created", saga_id=cid))
            await bus.publish(Event("order.other", saga_id=cid))
        assert got == mine

    async def test_keyless_events_go_to_partition_zero(self) -> None:
        bus = EventBus()
        got: dict[int, int] = Counter()
        for index in range(3):

            async def record(event: Event, index: int = index) -> None:
                got[index] += 1

            PartitionedBus(bus, index, 3).subscribe("*", record)
        await bus.publish(Event("service.started"))
        assert got == {0: 1}

    async def test_unsubscribe_publish_and_counts(self) -> None:
        bus = EventBus()
        view = PartitionedBus(bus, 0, 1)
        calls: list[Event] = []

        async def handler(event: Event) -> None:
            calls.append(event)

        view.subscribe("*", handler)
        view.subscribe("*", handler)
        assert view.handler_count("*") == 2
        assert bus.handler_count("*") == 2
        view.unsubscribe("*", handler)
        assert view.handler_count("*") == 1
        await view.publish(Event("x", saga_id="t-1"))  # published on the bus underneath
        assert len(calls) == 1
        assert bus.published[0].event_type == "x"
        view.unsubscribe("*", handler)
        view.unsubscribe("*", handler)  # not subscribed any more: a silent no-op
        assert view.handler_count("*") == 0
        assert bus.handler_count("*") == 0
        await view.start()  # the view has no lifecycle of its own
        await view.stop()
        assert "partition=0/1" in repr(view)

    @pytest.mark.parametrize(("partition", "partitions"), [(-1, 2), (2, 2), (0, 0)])
    def test_a_partition_out_of_range_is_refused(self, partition: int, partitions: int) -> None:
        with pytest.raises(ValueError):
            PartitionedBus(EventBus(), partition, partitions)


# -- partitioned trackers --------------------------------------------------------------------


class TestPartitionedTrackers:
    @pytest.mark.parametrize("partitions", [1, 3, 8])
    async def test_each_transaction_is_announced_once_across_the_trackers(
        self, partitions: int
    ) -> None:
        bus = EventBus()
        listener = Announcements()
        trackers = PartitionedTrackers(
            bus, partitions, choreography=ending(COMPLETIONS), listeners=[listener]
        )
        await trackers.start()
        try:
            await run_shop(bus)
        finally:
            await trackers.stop()
        assert Counter(listener.calls) == expected_calls()

    async def test_they_agree_with_one_tracker(self) -> None:
        bus = EventBus()
        single = ChoreographyTracker(bus, choreography=ending(COMPLETIONS))
        trackers = PartitionedTrackers(bus, 4, choreography=ending(COMPLETIONS))
        await single.start()
        await trackers.start()
        try:
            await run_shop(bus)
            for n in range(TRANSACTIONS):
                cid = f"t-{n}"
                alone, owned = await single.status(cid), await trackers.status(cid)
                assert alone is not None
                assert owned is not None
                assert summary(owned) == summary(alone)
                others = [t for t in trackers.trackers if t is not trackers.owner(cid)]
                assert [await t.status(cid) for t in others] == [None] * len(others)
        finally:
            await trackers.stop()
            await single.stop()

    async def test_with_a_shared_saga_storage(self) -> None:
        bus = EventBus()
        storage = InMemorySagaStorage()
        listener = Announcements()
        trackers = PartitionedTrackers(
            bus, 3, storage=storage, choreography=ending(COMPLETIONS), listeners=[listener]
        )
        await trackers.start()
        try:
            await run_shop(bus)
            found = [await trackers.status(f"t-{n}") for n in range(4)]
        finally:
            await trackers.stop()
        assert [s.status if s else None for s in found] == ["completed", "rolled_back"] * 2
        assert Counter(listener.calls) == expected_calls()

    async def test_on_the_unified_log(self) -> None:
        bus = EventBus()
        log = InMemorySagaLogStore()
        listener = Announcements()
        trackers = PartitionedTrackers(
            bus, 3, saga_log=log, choreography=ending(COMPLETIONS), listeners=[listener]
        )
        await trackers.start()
        try:
            await run_shop(bus, saga_log=log, count=10)
        finally:
            await trackers.stop()
        assert Counter(listener.calls) == expected_calls(10)
        for n in range(10):
            row = await log.get_transaction(f"t-{n}")
            assert row is not None
            assert row.status == ("rolled_back" if n % 2 else "completed")

    async def test_stop_stops_every_tracker_even_if_one_fails(self, monkeypatch) -> None:
        trackers = PartitionedTrackers(EventBus(), 3)
        stopped: list[int] = []

        def stopper(index: int) -> Any:
            async def stop() -> None:
                stopped.append(index)
                if index == 1:
                    msg = "boom"
                    raise RuntimeError(msg)

            return stop

        for index, tracker in enumerate(trackers.trackers):
            monkeypatch.setattr(tracker, "stop", stopper(index))
        with pytest.raises(RuntimeError, match="boom"):
            await trackers.stop()
        assert stopped == [0, 1, 2]

    def test_a_partition_count_below_one_is_refused(self) -> None:
        with pytest.raises(ValueError):
            PartitionedTrackers(EventBus(), 0)

    async def test_the_memory_gauge_sums_the_trackers_of_the_process(self, monkeypatch) -> None:
        """``sagaz_choreography_tracker_transactions`` counts every partition (#739)."""
        if retention.TRACKED is None:  # pragma: no cover - prometheus_client is optional
            pytest.skip("prometheus_client is not installed")
        monkeypatch.setattr(retention, "_HELD", weakref.WeakKeyDictionary())  # this test's
        bus = EventBus()
        trackers = PartitionedTrackers(bus, 4, choreography=ending(["order.done"]))
        await trackers.start()
        try:
            for n in range(40):  # left executing: held whatever the retention
                await bus.publish(Event("order.placed", saga_id=f"t-{n}", source="svc-a"))
        finally:
            await trackers.stop()
        held = [t.held for t in trackers.trackers]
        assert sum(held) == 40
        assert sum(1 for h in held if h) > 1  # spread over several trackers
        assert retention.TRACKED._value.get() == 40
        del trackers
        gc.collect()  # a tracker that is gone leaves the sum at its next update
        assert sum(retention._HELD.values()) == 0


# -- a rebalance on the unified log ----------------------------------------------------------


async def test_a_redelivery_to_another_tracker_does_not_announce_the_end_again() -> None:
    """A partition moved (a Kafka rebalance): its next owner gets the last event again.

    The status write is a compare-and-set on the transaction row, and the new owner
    finds it already written: it neither writes a second ``TransactionStatusChanged``
    nor tells its listeners. Its own ``_announced`` is empty: only the log knows.
    """
    log = InMemorySagaLogStore()
    cid = "t-rebalance"
    first = make("order.placed", f"{cid}-a", None, "svc-a", 0, cid)
    done = make("order.done", f"{cid}-b", first.event_id, "svc-b", 1, cid)
    old_owner, new_owner = Announcements(), Announcements()
    before = ChoreographyTracker(
        EventBus(), choreography=ending(DONE), saga_log=log, listeners=[old_owner]
    )
    after = ChoreographyTracker(
        EventBus(), choreography=ending(DONE), saga_log=log, listeners=[new_owner]
    )
    with tenant_scope("default"):
        await write(log, cid, [first], first=True)
        await before.observe(first)
        await write(log, cid, [done], first=False)
        await before.observe(done)
        await after.observe(done)  # delivered again, to the partition's next owner
        entries = await log.events(cid)
    assert old_owner.calls == [("start", cid), ("complete", cid)]
    assert new_owner.calls == []
    assert sum(1 for e in entries if e.kind == "lifecycle") == 1


async def test_two_owners_at_once_on_the_log_end_it_once() -> None:
    """During a rebalance the old and the new owner may both fold the same event."""
    log = InMemorySagaLogStore()
    cid = "t-overlap"
    first = make("order.placed", f"{cid}-a", None, "svc-a", 0, cid)
    done = make("order.done", f"{cid}-b", first.event_id, "svc-b", 1, cid)
    listeners = [Announcements(), Announcements()]
    trackers = [
        ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log, listeners=[one])
        for one in listeners
    ]
    with tenant_scope("default"):
        await write(log, cid, [first, done], first=True)
        for tracker in trackers:
            await tracker.observe(done)
    ends = [c for one in listeners for c in one.calls if c[0] == "complete"]
    assert ends == [("complete", cid)]


# -- the producer key ------------------------------------------------------------------------


async def test_every_event_the_engine_publishes_is_keyed_by_its_correlation_id() -> None:
    """Kafka partitions by message key: the engine's events, compensation included, all
    carry the correlation id, so a transaction stays on one partition and one owner."""
    bus = EventBus()
    await run_shop(bus, count=6)
    published = [e for e in bus.published if e.saga_id is not None]
    kinds = {e.event_type for e in published}
    assert {"order.created", "order.shipped", "choreography.compensate"} <= kinds
    assert len(published) == len(bus.published)
    for event in published:
        assert partition_key(event) == (event.saga_id or "").encode()


async def test_a_first_event_redelivered_to_another_tracker_does_not_announce_the_start_again() -> (
    None
):
    """The start is claimed on the log (#855): of every tracker that sees the first event,
    a redelivery after a rebalance included, one announces it."""
    log = InMemorySagaLogStore()
    cid = "t-start"
    first = make("order.placed", f"{cid}-a", None, "svc-a", 0, cid)
    listeners = [Announcements(), Announcements()]
    trackers = [
        ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log, listeners=[one])
        for one in listeners
    ]
    with tenant_scope("default"):
        await write(log, cid, [first], first=True)
        for tracker in trackers:
            await tracker.observe(first)
        await trackers[0].observe(first)  # and again to the first owner
    starts = [c for one in listeners for c in one.calls if c[0] == "start"]
    assert starts == [("start", cid)]
