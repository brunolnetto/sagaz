"""The tracker drops ended transactions from memory, after a grace or past a bound (#739).

The tracker's clock is ``_lateness.utcnow``: the ``clock`` fixture sets it, so no test
sleeps. A late event of a dropped transaction must neither announce it again nor change
the status it ended with: in memory the tracker remembers how it ended, on the saga log
and in a saga storage the status is read back.
"""

from __future__ import annotations

import logging
import weakref
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sagaz.choreography import EventBus
from sagaz.choreography import _retention as retention
from sagaz.choreography._fold import STORED_EVENTS
from sagaz.choreography._retention import (
    DEFAULT_MAX_TRANSACTIONS,
    DEFAULT_RETENTION_GRACE,
    Retention,
)
from sagaz.choreography._transaction_hooks import ANNOUNCED_LIMIT
from sagaz.choreography.events import COMPENSATE, COMPENSATED, Event
from sagaz.choreography.state.saga_log import to_log_event
from sagaz.choreography.tracker import ChoreographyTracker
from sagaz.core.listeners import SagaListener
from sagaz.core.storage import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore, LogWrite
from sagaz.core.storage.saga_log._model import Coordination, Transaction
from sagaz.core.tenant import tenant_scope
from tests.unit._blueprint import ending

T0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
DONE = "order.shipped"
GRACE = 60.0


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr("sagaz.choreography._lateness.utcnow", lambda: fake.now)
    return fake


class Recorder(SagaListener):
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


def placed(cid: str) -> Event:
    return Event("order.placed", saga_id=cid, source="orders", event_id=f"{cid}-placed")


def shipped(cid: str) -> Event:
    return Event(
        DONE, saga_id=cid, source="shipping", event_id=f"{cid}-done", causation_id=f"{cid}-placed"
    )


def compensate(cid: str) -> Event:
    data = {"participant": "shipping", "reason": "late event"}
    return Event(
        COMPENSATE, data, saga_id=cid, source="shipping", event_id=f"{cid}-x", causation_id=None
    )


def compensated(cid: str) -> Event:
    data = {"participant": "orders", "undone": ["reserve"], "failed": []}
    return Event(
        COMPENSATED,
        data,
        saga_id=cid,
        source="orders",
        event_id=f"{cid}-y",
        causation_id=f"{cid}-x",
    )


def tracker(**options: Any) -> ChoreographyTracker:
    options.setdefault("retention_grace", GRACE)
    return ChoreographyTracker(EventBus(), choreography=ending({DONE}), **options)


async def run(t: ChoreographyTracker, cid: str) -> None:
    await t.observe(placed(cid))
    await t.observe(shipped(cid))


# -- configuration -----------------------------------------------------------------------


class TestConfiguration:
    def test_defaults(self):
        t = ChoreographyTracker(EventBus())
        assert t._retention.grace == timedelta(seconds=DEFAULT_RETENTION_GRACE)
        assert t._retention.max_transactions == DEFAULT_MAX_TRANSACTIONS == 10_000
        assert t._folds._limit == DEFAULT_MAX_TRANSACTIONS

    def test_grace_takes_seconds_a_timedelta_or_none(self):
        assert Retention(timedelta(minutes=2)).grace == timedelta(seconds=120)
        assert Retention(0).grace == timedelta(0)
        assert Retention(None).grace is None

    @pytest.mark.parametrize("grace", [-1, -0.5, "60", True])
    def test_a_bad_grace_is_refused(self, grace):
        with pytest.raises(ValueError, match="retention_grace"):
            ChoreographyTracker(EventBus(), retention_grace=grace)

    @pytest.mark.parametrize("bound", [0, -3, 1.5, "10", True, None])
    def test_a_bad_bound_is_refused(self, bound):
        with pytest.raises(ValueError, match="max_transactions"):
            ChoreographyTracker(EventBus(), max_transactions=bound)

    def test_the_bound_sizes_the_log_fold_cache(self):
        t = ChoreographyTracker(EventBus(), saga_log=InMemorySagaLogStore(), max_transactions=7)
        assert t._folds._limit == 7


# -- in memory -----------------------------------------------------------------------------


class TestMemory:
    async def test_an_ended_transaction_leaves_after_the_grace(self, clock):
        t = tracker()
        await run(t, "t-1")
        clock.advance(GRACE - 1)
        await t.observe(placed("t-2"))  # any event sweeps
        assert (await t.status("t-1")).status == "completed"
        clock.advance(1)
        await t.observe(placed("t-3"))
        assert await t.status("t-1") is None
        assert set(t._memory) == {"t-2", "t-3"}
        assert t.held == 2

    async def test_the_grace_runs_from_the_end_not_the_last_event(self, clock):
        t = tracker()
        await run(t, "t-1")
        clock.advance(GRACE / 2)
        await t.observe(shipped("t-1"))  # a redelivered completion, within the grace
        clock.advance(GRACE / 2)
        await t.observe(placed("t-2"))
        assert "t-1" not in t._memory

    async def test_a_transaction_that_has_not_ended_never_leaves(self, clock):
        t = tracker(max_transactions=1)
        for cid in ("a", "b", "c"):
            await t.observe(placed(cid))
        await t.observe(placed("d"))
        await t.observe(compensate("d"))  # compensating: not ended either
        assert t._memory["d"].status == "compensating"
        clock.advance(GRACE * 100)
        await t.observe(placed("e"))
        assert set(t._memory) == {"a", "b", "c", "d", "e"}

    async def test_past_the_bound_the_first_to_end_leaves_first(self, clock):
        t = tracker(retention_grace=None, max_transactions=3)
        await t.observe(placed("live"))
        for cid in ("e1", "e2", "e3", "e4"):
            clock.advance(1)
            await run(t, cid)
        assert set(t._memory) == {"live", "e3", "e4"}
        assert t.held == 3

    async def test_a_transaction_being_observed_does_not_leave(self, clock):
        t = tracker()
        await run(t, "t-1")
        clock.advance(GRACE)
        t._in_flight["t-1"] = 1  # another observation of it waits on its lock
        t._evict()
        assert "t-1" in t._memory
        del t._in_flight["t-1"]
        t._evict()
        assert "t-1" not in t._memory

    async def test_a_late_event_after_it_left_announces_nothing(self, clock, caplog):
        listener = Recorder()
        t = tracker(listeners=[listener])
        await run(t, "t-1")
        clock.advance(GRACE)
        await t.observe(placed("t-2"))
        assert "t-1" not in t._memory
        with caplog.at_level(logging.WARNING, "sagaz.choreography"):
            await t.observe(placed("t-1"))  # its first event, redelivered
            await t.observe(shipped("t-1"))  # its completion, redelivered
            await t.observe(compensate("t-1"))  # a compensation after the grace
            await t.observe(compensated("t-1"))
        assert listener.calls == [("start", "t-1"), ("complete", "t-1"), ("start", "t-2")]
        assert "t-1" not in t._memory  # never taken for a new transaction
        assert t._retention.ended_with(("default", "t-1")) == "completed"
        assert caplog.text.count("ignored an event of transaction t-1") == 4

    async def test_a_late_compensation_within_the_grace_is_folded(self, clock):
        listener = Recorder()
        t = tracker(listeners=[listener])
        await run(t, "t-1")
        clock.advance(GRACE - 1)
        await t.observe(compensate("t-1"))  # answers a late completion (#817)
        assert (await t.status("t-1")).status == "compensating"
        clock.advance(GRACE)  # compensating: it does not leave
        await t.observe(placed("t-2"))
        assert "t-1" in t._memory
        await t.observe(compensated("t-1"))
        assert (await t.status("t-1")).status == "rolled_back"
        clock.advance(GRACE)
        await t.observe(placed("t-3"))
        assert "t-1" not in t._memory
        assert ("failed", "t-1") in listener.calls
        assert t._retention.ended_with(("default", "t-1")) == "rolled_back"

    async def test_the_ends_it_remembers_are_bounded(self, clock, monkeypatch):
        monkeypatch.setattr(retention, "EVICTED_LIMIT", 2)
        t = tracker(retention_grace=0)
        for cid in ("a", "b", "c"):
            await run(t, cid)
        assert t._retention.ended_with(("default", "a")) is None
        assert t._retention.ended_with(("default", "c")) == "completed"

    async def test_its_events_are_capped_as_a_stored_record(self, clock):
        t = tracker()
        cid = "long"
        await t.observe(placed(cid))
        previous = f"{cid}-placed"
        for i in range(STORED_EVENTS + 50):
            step = Event(
                f"step.{i}", saga_id=cid, source="svc", event_id=f"{cid}-{i}", causation_id=previous
            )
            previous = step.event_id
            await t.observe(step)
        status = await t.status(cid)
        assert status.event_count == STORED_EVENTS + 51
        assert len(status.events) <= STORED_EVENTS + 1  # the latest, plus the first (anchor)
        assert status.events[0]["event_id"] == f"{cid}-placed"
        assert status.status == "executing"

    async def test_memory_stays_bounded_over_many_transactions(self, clock, monkeypatch):
        monkeypatch.setattr(retention, "EVICTED_LIMIT", 500)
        t = tracker(max_transactions=100)
        for n in range(3000):
            clock.advance(0.01)
            await run(t, f"t-{n}")
            if n % 7 == 0:
                await t.observe(placed(f"open-{n}"))  # some stay open
        open_ = 3000 // 7 + 1
        assert len(t._memory) <= 100 + open_
        assert sum(s.status == "completed" for s in t._memory.values()) <= 100
        assert len(t._retention._ended) <= 100
        assert len(t._retention._evicted) == 500
        assert len(t._dispatch.announced) <= ANNOUNCED_LIMIT
        assert t._locks == {}
        assert t._in_flight == {}

    async def test_the_gauge_counts_what_is_held(self, clock, monkeypatch):
        if retention.TRACKED is None:  # pragma: no cover - prometheus_client is optional
            pytest.skip("prometheus_client is not installed")
        monkeypatch.setattr(retention, "_HELD", weakref.WeakKeyDictionary())  # this test's
        t = tracker(retention_grace=0)
        await t.observe(placed("open"))
        await run(t, "done")
        assert retention.TRACKED._value.get() == t.held == 1


# -- on the unified saga log and in a saga storage ------------------------------------------


def row(cid: str) -> Transaction:
    created = Transaction(cid, "order.placed", Coordination.CHOREOGRAPHED, initiator="orders")
    created.started_at = T0
    return created


async def logged(log, event: Event, first: bool = False) -> Event:
    transaction = row(event.saga_id or "") if first else None
    await log.write(LogWrite(transaction=transaction, events=[to_log_event(event)]))
    return event


class TestLog:
    async def test_an_ended_fold_leaves_after_the_grace_and_is_folded_again(self, clock):
        log = InMemorySagaLogStore()
        listener = Recorder()
        t = tracker(saga_log=log, listeners=[listener])
        with tenant_scope("default"):
            await t.observe(await logged(log, placed("t-1"), first=True))
            await t.observe(await logged(log, placed("t-2"), first=True))
            await t.observe(await logged(log, shipped("t-1")))
            assert len(t._folds) == 2
            clock.advance(GRACE)
            await t.observe(await logged(log, Event("step", saga_id="t-2", source="svc")))
            assert len(t._folds) == 1  # t-2 has not ended: it stays
            # Late events of t-1: its first, redelivered, and a business event.
            await t.observe(placed("t-1"))
            late = Event("audit", saga_id="t-1", source="svc", causation_id="t-1-placed")
            await t.observe(await logged(log, late))
            status = await t.status("t-1")
            transaction = await log.get_transaction("t-1")
        assert status.status == "completed"
        assert status.event_count == 3
        assert transaction.status == "completed"
        assert listener.calls.count(("start", "t-1")) == 1
        assert listener.calls.count(("complete", "t-1")) == 1

    async def test_the_folds_stay_bounded(self, clock):
        log = InMemorySagaLogStore()
        t = tracker(saga_log=log, max_transactions=20, retention_grace=None)
        with tenant_scope("default"):
            for n in range(200):
                cid = f"t-{n}"
                await t.observe(await logged(log, placed(cid), first=True))
                await t.observe(await logged(log, shipped(cid)))
        assert len(t._folds) <= 20
        assert len(t._retention._ended) <= 20
        assert len(t._retention._evicted) == 0  # the log holds the status


class TestStorage:
    async def test_a_late_event_reads_the_status_back(self, clock):
        storage = InMemorySagaStorage()
        listener = Recorder()
        t = tracker(storage=storage, listeners=[listener], retention_grace=0)
        with tenant_scope("default"):
            await run(t, "t-1")
            clock.advance(GRACE)
            await t.observe(placed("t-1"))
            await t.observe(shipped("t-1"))
            status = await t.status("t-1")
        assert status.status == "completed"
        assert t.held == 0
        assert listener.calls == [("start", "t-1"), ("complete", "t-1")]
