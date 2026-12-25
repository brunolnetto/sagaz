"""A tracker on a saga log of its own: ``records_events=True`` (#630).

As microservices, each participant keeps its own saga log and the tracker is a service
of its own: it records every event it observes on its log. Its statuses are those of an
in-memory tracker fed the same events (parity, on every backend), they survive a
restart, two trackers on one log write each event once, and on a log the participants
write it writes nothing. ``tests/integration/test_choreography_tracker_own_log_backends.py``
re-runs :class:`TestParity` and :class:`TestTwoTrackers` on PostgreSQL and Redis.
"""

from __future__ import annotations

import asyncio
import json
import random
from datetime import timedelta
from uuid import uuid4

import pytest
from click.testing import CliRunner

from sagaz.choreography import EventBus, TransactionStatus
from sagaz.choreography._recording import RECORDED_BY, TRACKER
from sagaz.choreography.events import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    RESOLVED,
    RESUMED,
    STOPPED,
    Event,
)
from sagaz.choreography.state.saga_log import to_log_event
from sagaz.choreography.tracker import ChoreographyTracker, status_from_log
from sagaz.cli.app import cli
from sagaz.core.storage.saga_log import InMemorySagaLogStore, LogWrite
from sagaz.core.storage.saga_log._model import Coordination, Transaction
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._blueprint import ending
from tests.unit._redis_log import redis_log
from tests.unit.test_choreography_incremental_fold import DONE, arrival, make, scenario

#: Random scenarios per backend: the slower stores run fewer.
SCENARIOS = {"memory": 60, "sqlite": 10, "redis": 15, "postgresql": 8}


@pytest.fixture(params=["memory", "sqlite", "redis"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = (
        redis_log() if request.param == "redis" else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    yield store
    await store.close()


@pytest.fixture(params=["memory", "sqlite", "redis"])
async def new_log(request, tmp_path):
    """Makes saga logs of one backend, each a new one."""
    made = []

    def make():
        n = len(made)
        if request.param == "memory":
            store = InMemorySagaLogStore()
        elif request.param == "redis":
            store = redis_log()
        else:
            store = SQLiteSagaLogStore(str(tmp_path / f"log{n}.db"))
        made.append(store)
        return store

    yield make
    for store in made:
        await store.close()


def scenarios(store: object) -> int:
    name = type(store).__name__.lower()
    return SCENARIOS[next((k for k in SCENARIOS if k in name), "memory")]


def trackers(log, **options) -> tuple[ChoreographyTracker, ChoreographyTracker]:
    """An in-memory tracker, and one recording on *log*."""
    bus = EventBus()
    choreography = ending(DONE)
    memory = ChoreographyTracker(bus, choreography=choreography, **options)
    recording = ChoreographyTracker(
        bus, choreography=choreography, saga_log=log, records_events=True, **options
    )
    return memory, recording


def comparable(status: TransactionStatus | None) -> dict | None:
    """*status* without the recording times: the tracker's clock, or the store's."""
    if status is None:
        return None
    data = status.to_dict()
    data["events"] = [{k: v for k, v in e.items() if k != "recorded_at"} for e in data["events"]]
    return data


async def same_status(memory, recording, log, cid: str) -> None:
    expected = comparable(await memory.status(cid))
    assert comparable(await recording.status(cid)) == expected
    assert comparable(await status_from_log(log, cid, DONE)) == expected


# -- explicit streams ------------------------------------------------------------------------


def completed(cid: str) -> list[Event]:
    return [
        make("order.placed", f"{cid}-1", None, "orders", 0, cid),
        make("stock.reserved", f"{cid}-2", f"{cid}-1", "inventory", 1, cid),
        make("order.done", f"{cid}-3", f"{cid}-2", "shipping", 2, cid),
    ]


def rolled_back(cid: str, *, pivot: bool = False, broken: bool = False) -> list[Event]:
    order = make(COMPENSATE, f"{cid}-x", f"{cid}-2", "payments", 3, cid, participant="payments")
    report = {"participant": "inventory", "undone": ["stock.reserved"]}
    report["failed"] = ["stock.reserved"] if broken else []
    stream = [
        make("order.placed", f"{cid}-1", None, "orders", 0, cid),
        make("stock.reserved", f"{cid}-2", f"{cid}-1", "inventory", 1, cid),
        order,
        make(COMPENSATED, f"{cid}-y1", order.event_id, "inventory", 4, cid, **report),
        make(COMPENSATED, f"{cid}-y2", order.event_id, "orders", 5, cid, participant="orders"),
    ]
    if pivot:  # announced after the compensation: it was in flight
        data = {"participant": "inventory", "pivot_event_type": "stock.reserved"}
        stream.append(make(PIVOTED, f"{cid}-p", f"{cid}-2", "inventory", 2, cid, **data))
    return stream


def stopped(cid: str, answer: str) -> list[Event]:
    stop = {"stop_id": "s1", "participant": "payments", "failed_event_type": "stock.reserved"}
    stream = [
        make("order.placed", f"{cid}-1", None, "orders", 0, cid),
        make("stock.reserved", f"{cid}-2", f"{cid}-1", "inventory", 1, cid),
        make(STOPPED, f"{cid}-s", f"{cid}-2", "payments", 2, cid, **stop),
    ]
    if answer == "resumed":
        stream.append(make(RESUMED, f"{cid}-r", f"{cid}-s", "payments", 3, cid, stop_id="s1"))
        stream.append(make("order.done", f"{cid}-3", f"{cid}-r", "shipping", 4, cid))
    elif answer == "resolved":
        data = {"stop_id": "s1", "resolution": "partially_committed", "resolved_by": "ops"}
        stream.append(make(RESOLVED, f"{cid}-r", f"{cid}-s", "payments", 3, cid, **data))
    return stream


def late_compensation(cid: str) -> list[Event]:
    """Completed, then a late compensation answered by every participant (#676)."""
    return [*completed(cid)[:3], *rolled_back(cid)[2:]]


STREAMS = {
    "completed": completed,
    "rolled_back": rolled_back,
    "partially_committed": lambda cid: rolled_back(cid, pivot=True),
    "failed": lambda cid: rolled_back(cid, broken=True),
    "forward_recovery": lambda cid: stopped(cid, "open"),
    "resumed_and_completed": lambda cid: stopped(cid, "resumed"),
    "resolved": lambda cid: stopped(cid, "resolved"),
    "late_compensation": late_compensation,
}


class TestParity:
    """One event stream, an in-memory tracker and a recording one: the same statuses."""

    @pytest.mark.parametrize("name", sorted(STREAMS))
    async def test_each_outcome(self, log, name):
        memory, recording = trackers(log)
        cid = f"{name}-{uuid4().hex[:6]}"
        for event in STREAMS[name](cid):
            await memory.observe(event)
            await recording.observe(event)
            await same_status(memory, recording, log, cid)
        assert (await recording.status(cid)).status == (await memory.status(cid)).status

    async def test_random_scenarios(self, log):
        rng = random.Random(630)
        memory, recording = trackers(log)
        for _ in range(scenarios(log)):
            cid = f"r-{uuid4().hex[:8]}"
            for event in arrival(rng, scenario(rng, cid)):
                await memory.observe(event)
                await recording.observe(event)
            await same_status(memory, recording, log, cid)

    async def test_each_event_is_logged_once_and_the_row_is_the_trackers(self, log):
        _, recording = trackers(log)
        cid = f"once-{uuid4().hex[:6]}"
        stream = rolled_back(cid, pivot=True)
        for event in [*stream, stream[1], stream[3]]:  # two redeliveries
            await recording.observe(event)
        logged = [e.event_id for e in await log.events(cid) if e.kind != "lifecycle"]
        assert logged == [e.event_id for e in stream]
        row = await log.get_transaction(cid)
        assert row is not None
        assert (row.flow, row.initiator, row.status) == (
            "order.placed",
            "orders",
            "partially_committed",
        )
        assert row.coordination == Coordination.CHOREOGRAPHED
        assert row.context == {RECORDED_BY: TRACKER}
        status = await recording.status(cid)
        assert status is not None
        assert status.event_count == len(stream)


class TestTwoTrackers:
    """One tracker per log is the model; two never write an event twice."""

    async def test_concurrent_trackers_write_each_event_once(self, log):
        bus = EventBus()
        first, second = (
            ChoreographyTracker(bus, choreography=ending(DONE), saga_log=log, records_events=True)
            for _ in range(2)
        )
        memory, _ = trackers(log)
        cids = [f"two-{uuid4().hex[:6]}-{n}" for n in range(3)]
        streams = [rolled_back(cids[0], pivot=True), completed(cids[1]), stopped(cids[2], "open")]
        for stream in streams:
            for event in stream:
                await asyncio.gather(first.observe(event), second.observe(event))
                await memory.observe(event)
        for cid, stream in zip(cids, streams, strict=True):
            logged = [e.event_id for e in await log.events(cid) if e.kind != "lifecycle"]
            assert sorted(logged) == sorted(e.event_id for e in stream)
            expected = comparable(await memory.status(cid))
            assert comparable(await first.status(cid)) == expected

    async def test_two_connections_to_one_sqlite_file(self, tmp_path):
        path = str(tmp_path / "shared.db")
        logs = [SQLiteSagaLogStore(path), SQLiteSagaLogStore(path)]
        try:
            first, second = (
                ChoreographyTracker(
                    EventBus(), choreography=ending(DONE), saga_log=one, records_events=True
                )
                for one in logs
            )
            cid = f"files-{uuid4().hex[:6]}"
            stream = rolled_back(cid, pivot=True)
            for event in stream:
                await asyncio.gather(first.observe(event), second.observe(event))
            logged = [e.event_id for e in await logs[0].events(cid) if e.kind != "lifecycle"]
            assert sorted(logged) == sorted(e.event_id for e in stream)
            assert (await second.status(cid)).status == "partially_committed"
        finally:
            for one in logs:
                await one.close()

    async def test_a_row_that_keeps_changing_is_logged_and_left(self, monkeypatch, caplog):
        from sagaz.core.storage.saga_log import ConcurrencyError

        log = InMemorySagaLogStore()
        _, recording = trackers(log)

        async def lost(batch):
            msg = "moved"
            raise ConcurrencyError(msg)

        monkeypatch.setattr(log, "write", lost)
        with caplog.at_level("WARNING", logger="sagaz.choreography"):
            await recording.observe(completed("busy")[0])
        assert "could not record event busy-1" in caplog.text
        assert await recording.status("busy") is None


class TestRestart:
    async def test_a_new_tracker_on_the_same_file_goes_on(self, tmp_path):
        path = str(tmp_path / "tracker.db")
        cid = f"restart-{uuid4().hex[:6]}"
        stream = rolled_back(cid, pivot=True)
        memory, _ = trackers(InMemorySagaLogStore())
        for event in stream:
            await memory.observe(event)

        log = SQLiteSagaLogStore(path)
        before = ChoreographyTracker(
            EventBus(), choreography=ending(DONE), saga_log=log, records_events=True
        )
        for event in stream[:3]:
            await before.observe(event)
        assert (await before.status(cid)).status == "compensating"
        await log.close()

        log = SQLiteSagaLogStore(path)
        after = ChoreographyTracker(
            EventBus(), choreography=ending(DONE), saga_log=log, records_events=True
        )
        for event in [stream[2], *stream[3:]]:  # the last one seen is redelivered
            await after.observe(event)
        assert comparable(await after.status(cid)) == comparable(await memory.status(cid))
        assert (await after.status(cid)).status == "partially_committed"
        await log.close()


class TestRetention:
    async def test_an_ended_transaction_leaves_memory_and_a_late_event_is_still_recorded(self, log):
        _, recording = trackers(log, retention_grace=0)
        memory, _ = trackers(log)  # keeps it: folds the late events
        cid = f"late-{uuid4().hex[:6]}"
        stream = late_compensation(cid)
        for event in stream:
            await memory.observe(event)
        for event in stream[:3]:
            await recording.observe(event)
        await recording.observe(make("noise", "other-1", None, "x", 0, "other"))
        assert recording.held == 1  # only "other": the completed one left memory
        for event in stream[3:]:  # late: folded from the log, as on a shared log
            await recording.observe(event)
        assert comparable(await recording.status(cid)) == comparable(await memory.status(cid))
        assert (await recording.status(cid)).status == "compensating"  # shipping did not answer
        logged = [e.event_id for e in await log.events(cid) if e.kind != "lifecycle"]
        assert logged == [e.event_id for e in stream]


class TestTheParticipantsLog:
    """On a log the participants write, a recording tracker writes no event."""

    async def test_a_row_the_participants_wrote_is_left_alone(self, log):
        cid = f"theirs-{uuid4().hex[:6]}"
        stream = completed(cid)
        row = Transaction(cid, "order.placed", Coordination.CHOREOGRAPHED, initiator="orders")
        await log.write(LogWrite(transaction=row, events=[to_log_event(stream[0])]))
        _, recording = trackers(log)
        await recording.observe(stream[0])
        await recording.observe(stream[1])  # not logged by them: not the tracker's to log
        logged = [e.event_id for e in await log.events(cid) if e.kind != "lifecycle"]
        assert logged == [stream[0].event_id]

    async def test_events_logged_without_a_row_are_left_alone(self, log):
        cid = f"rowless-{uuid4().hex[:6]}"
        stream = completed(cid)
        await log.write(LogWrite(events=[to_log_event(stream[0])]))
        _, recording = trackers(log)
        await recording.observe(stream[0])
        assert await log.get_transaction(cid) is None
        assert len(await log.events(cid)) == 1

    @pytest.mark.parametrize("amount", [40, 500], ids=["completed", "rolled_back"])
    async def test_a_shared_log_flow_is_logged_as_without_the_option(self, new_log, amount):
        logged = {}
        for records in (False, True):  # a log each: an engine closes its log when it stops
            logged[records] = await self._shop(new_log(), records, amount)
        assert logged[True] == logged[False]
        assert logged[True][-1] == ("TransactionStatusChanged", "lifecycle")

    @staticmethod
    async def _shop(log, records: bool, amount: int) -> list[tuple[str, str]]:
        from sagaz.choreography import ChoreographyEngine
        from tests.unit.test_choreography_compensation import (
            Inventory,
            Orders,
            Payments,
            Shipping,
        )

        bus = EventBus()
        engine = ChoreographyEngine(bus, saga_log=log, relay_interval=3600)
        orders = Orders(name="orders")
        for participant in (orders, Inventory(), Payments(), Shipping()):
            engine.register(participant)
        tracker = ChoreographyTracker(
            bus, choreography=ending({"order.shipped"}), saga_log=log, records_events=records
        )
        await tracker.start()
        await engine.start()
        await engine.relay.stop()
        try:
            start = await orders.begin("order.created", {"order_id": "o", "amount": amount})
            await engine.relay.relay()
        finally:
            await engine.stop()
            await tracker.stop()
        cid = start.saga_id
        row = await log.get_transaction(cid)
        assert row is not None
        assert RECORDED_BY not in row.context
        entries = await log.events(cid)
        assert len({e.event_id for e in entries}) == len(entries)
        return [(e.event_type, str(e.kind)) for e in entries]


class TestOptions:
    def test_records_events_needs_a_saga_log(self):
        with pytest.raises(ValueError, match="saga_log="):
            ChoreographyTracker(EventBus(), records_events=True)

    def test_off_by_default(self):
        tracker = ChoreographyTracker(EventBus(), saga_log=InMemorySagaLogStore())
        assert tracker.records_events is False

    async def test_without_it_a_log_of_its_own_reports_nothing(self):
        log = InMemorySagaLogStore()
        tracker = ChoreographyTracker(EventBus(), choreography=ending(DONE), saga_log=log)
        for event in completed("quiet"):
            await tracker.observe(event)
        assert await tracker.status("quiet") is None
        assert await log.get_transaction("quiet") is None


class TestCli:
    async def test_status_and_list_read_the_trackers_log(self, tmp_path):
        path = tmp_path / "tracker.db"
        log = SQLiteSagaLogStore(str(path))
        tracker = ChoreographyTracker(
            EventBus(), choreography=ending(DONE), saga_log=log, records_events=True
        )
        for event in [*rolled_back("c-1", pivot=True), *completed("c-2")]:
            await tracker.observe(event)
        await log.close()
        url = f"sqlite://{path}"

        runner = CliRunner()
        shown = await asyncio.to_thread(
            runner.invoke,
            cli,
            ["choreography", "status", "c-1", "--saga-log-url", url, "--json"],
        )
        assert shown.exit_code == 0, shown.output
        assert json.loads(shown.output)["status"] == "partially_committed"
        listed = await asyncio.to_thread(
            runner.invoke,
            cli,
            ["choreography", "list", "--status", "completed", "--saga-log-url", url, "--json"],
        )
        assert listed.exit_code == 0, listed.output
        assert [r["correlation_id"] for r in json.loads(listed.output)] == ["c-2"]


async def test_stall_after_applies():
    """``stall_after`` reads the recorded status as on a shared log."""
    tracker = ChoreographyTracker(
        EventBus(),
        saga_log=InMemorySagaLogStore(),
        records_events=True,
        stall_after=timedelta(seconds=1),
    )
    await tracker.observe(completed("stall")[0])  # its event time is long past
    status = await tracker.status("stall")
    assert status is not None
    assert status.status == "stalled"
