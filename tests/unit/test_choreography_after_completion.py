"""Late events after a transaction completed: the completion tombstone (#816).

A participant that saw a transaction complete does not act on its later business
events, as it does not after a compensation (#446): on every state, after a restart,
counted, logged with both times, and deduplicated first.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY

from sagaz.choreography import (
    COMPENSATE,
    COMPENSATED,
    ChoreographyEngine,
    Event,
    EventBus,
    on_event,
)
from sagaz.choreography.state import InMemoryParticipantState, ParticipantState
from sagaz.choreography.state.unified import UnifiedParticipantState
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from tests.unit._blueprint import blueprint
from tests.unit._redis_log import redis_log
from tests.unit.test_choreography_compensation import Inventory
from tests.unit.test_choreography_lateness import events_counted

SHIPPED = "order.shipped"


class Store(Inventory):
    """Reserves stock on ``order.created`` and notifies on the completion event."""

    def __init__(self) -> None:
        super().__init__()
        self.notified: list[str] = []

    @on_event(SHIPPED)
    async def notify(self, event: Event) -> None:
        self.notified.append(event.event_id)


def created(saga_id: str, order_id: str = "o-1", **fields: Any) -> Event:
    return Event("order.created", {"order_id": order_id}, saga_id=saga_id, **fields)


def shipped(saga_id: str) -> Event:
    return Event(SHIPPED, saga_id=saga_id)


@dataclass
class Run:
    store: Store
    bus: EventBus


async def run(where: dict[str, Any], *events: Event, store: Store | None = None, **options) -> Run:
    """One 'process': a fresh engine and participant on *where* (``state=``/``saga_log=``).

    A state or log given as a URL is opened for this run and closed after it.
    """
    bus = EventBus()
    participant = store or Store()
    protocol = blueprint([participant], SHIPPED)
    engine = ChoreographyEngine(bus, choreography=protocol, relay_interval=3600, **where, **options)
    engine.register(participant)
    await engine.start()
    try:
        for event in events:
            await bus.publish(event)
        if engine.relay is not None:
            await engine.relay.relay()  # what the participant published, onto the bus
    finally:
        await engine.stop()
        if isinstance(where.get("saga_log"), str):
            assert isinstance(engine._state, UnifiedParticipantState)
            await engine._state.log.close()
        elif isinstance(where.get("state"), str):
            await engine._state.close()
    return Run(participant, bus)


DURABLE = ("sqlite", "log-sqlite")


@pytest.fixture(params=["memory", "sqlite", "log-memory", "log-sqlite"])
def where(request, tmp_path) -> dict[str, Any]:
    """Where participants keep their state; the same for every run of a test."""
    return {
        "memory": lambda: {"state": InMemoryParticipantState()},
        "sqlite": lambda: {"state": f"sqlite://{tmp_path / 'state.db'}"},
        "log-memory": lambda: {"saga_log": InMemorySagaLogStore()},
        "log-sqlite": lambda: {"saga_log": f"sqlite://{tmp_path / 'log.db'}"},
    }[request.param]()


def counted(outcome: str, event_type: str = "order.created") -> float:
    return events_counted("inventory", event_type, outcome)


def delays_observed(outcome: str) -> float:
    labels = {"participant": "inventory", "event_type": "order.created", "outcome": outcome}
    sample = REGISTRY.get_sample_value("sagaz_choreography_arrival_delay_seconds_count", labels)
    return sample or 0.0


class TestAfterCompletion:
    async def test_a_late_business_event_is_not_acted_on(self, where, caplog):
        late = created("t-1", "late", created_at=datetime.now(UTC) - timedelta(seconds=5))
        refused, duplicates = counted("after_completion"), counted("duplicate")
        observed = delays_observed("after_completion")

        done = await run(where, created("t-1"), shipped("t-1"), late, late, created("t-2", "o-2"))

        assert done.store.reserved == ["o-1", "o-2"]  # other transactions are unaffected
        assert counted("after_completion") == refused + 1
        assert counted("duplicate") == duplicates + 1  # its redelivery is dropped
        assert delays_observed("after_completion") == observed + 1  # once (#750)
        assert "transaction t-1 was already completed" in caplog.text
        assert f"(event time {late.created_at.isoformat()}, recorded at " in caplog.text

    async def test_it_still_holds_after_a_restart(self, where, request):
        if request.node.callspec.params["where"] not in DURABLE:
            pytest.skip("memory is lost on restart")
        await run(where, created("t-1"), shipped("t-1"))
        late = created("t-1", "late")
        refused, duplicates = counted("after_completion"), counted("duplicate")

        restarted = await run(where, late)
        again = await run(where, late)

        assert restarted.store.reserved == again.store.reserved == []
        assert counted("after_completion") == refused + 1
        assert counted("duplicate") == duplicates + 1

    async def test_a_completion_event_is_not_late(self, where):
        """A redelivered completion is a duplicate; a second one is handled, as before."""
        first, second = shipped("t-1"), shipped("t-1")
        refused, duplicates = counted("after_completion", SHIPPED), counted("duplicate", SHIPPED)

        done = await run(where, created("t-1"), first, first, second)

        assert done.store.notified == [first.event_id, second.event_id]
        assert counted("after_completion", SHIPPED) == refused
        assert counted("duplicate", SHIPPED) == duplicates + 1

    async def test_deduplication_comes_first(self, where):
        """An event handled before the completion and redelivered after it is a duplicate."""
        order = created("t-1")
        refused, duplicates = counted("after_completion"), counted("duplicate")

        done = await run(where, order, shipped("t-1"), order)

        assert done.store.reserved == ["o-1"]
        assert counted("after_completion") == refused
        assert counted("duplicate") == duplicates + 1

    async def test_a_compensation_after_completion_undoes_nothing(self, where):
        """The actions were forgotten at completion; the tombstone turns compensated."""
        refused = counted("after_compensation")

        done = await run(
            where, created("t-1"), shipped("t-1"), Event(COMPENSATE, saga_id="t-1"), created("t-1")
        )

        assert done.store.reserved == ["o-1"]
        assert done.store.released == []
        (report,) = [e for e in done.bus.published if e.event_type == COMPENSATED]
        assert (report.data["undone"], report.data["failed"]) == ([], [])
        assert counted("after_compensation") == refused + 1

    async def test_the_engine_can_keep_acting_after_completion(self, where):
        refused = counted("after_completion")

        done = await run(
            where, created("t-1"), shipped("t-1"), created("t-1", "late"), act_after_completion=True
        )

        assert done.store.reserved == ["o-1", "late"]
        assert counted("after_completion") == refused

    async def test_after_compensation_wins_over_the_opt_out(self, where):
        done = await run(
            where,
            Event(COMPENSATE, saga_id="t-1"),
            created("t-1"),
            act_after_completion=True,
        )
        assert done.store.reserved == []


class TestLimits:
    def test_the_opt_out_is_a_flag(self):
        with pytest.raises(ValueError, match="act_after_completion"):
            ChoreographyEngine(EventBus(), act_after_completion="maybe")

    async def test_the_tombstones_are_bounded_by_max_tracked_transactions(self):
        class Small(Store):
            max_tracked_transactions = 2

        store = Small()
        # Without an engine state the participant keeps its own bounded memory.
        await run({}, *(shipped(f"t-{i}") for i in range(3)), store=store)
        await run({}, created("t-0", "evicted"), created("t-2", "remembered"), store=store)
        assert store.reserved == ["evicted"]  # the oldest tombstone was evicted

    async def test_a_state_without_ended_keeps_the_old_behaviour(self):
        class Legacy(InMemoryParticipantState):
            ended = ParticipantState.ended  # a custom state written before #816

        where = {"state": Legacy()}
        done = await run(where, created("t-1"), shipped("t-1"), created("t-1", "late"))
        assert done.store.reserved == ["o-1", "late"]
        undone = await run(where, Event(COMPENSATE, saga_id="t-2"), created("t-2"))
        assert undone.store.reserved == []  # compensation tombstones still hold

    async def test_a_store_written_before_816_already_has_its_tombstones(self, tmp_path):
        """No migration: the end of each transaction was stored since #448."""
        path = tmp_path / "old.db"
        with (
            closing(sqlite3.connect(path)) as conn,
            conn,
        ):  # the table as releases since #448 made it
            conn.execute(
                "CREATE TABLE choreography_transactions (tenant_id TEXT NOT NULL,"
                " participant TEXT NOT NULL, correlation_id TEXT NOT NULL,"
                " state TEXT NOT NULL, ended_at TEXT NOT NULL,"
                " PRIMARY KEY (tenant_id, participant, correlation_id))"
            )
            conn.execute(
                "INSERT INTO choreography_transactions"
                " VALUES ('default', 'inventory', 't-1', 'completed', '2026-01-01')"
            )
        done = await run({"state": f"sqlite://{path}"}, created("t-1"), created("t-2", "o-2"))
        assert done.store.reserved == ["o-2"]  # t-1 completed before the upgrade


@pytest.fixture(params=["memory", "sqlite", "redis"])
async def log_state(request, tmp_path):
    log = (
        InMemorySagaLogStore()
        if request.param == "memory"
        else redis_log()
        if request.param == "redis"
        else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    yield UnifiedParticipantState(log)
    await log.close()


class TestUnifiedLog:
    async def test_the_marker_tells_how_a_transaction_ended(self, log_state):
        assert await log_state.ended("inventory", "t-1") is None
        await log_state.finish("inventory", "t-1", compensated=False)
        assert await log_state.ended("inventory", "t-1") == "completed"
        assert not await log_state.was_compensated("inventory", "t-1")
        await log_state.finish("inventory", "t-1", compensated=True)
        await log_state.finish("inventory", "t-1", compensated=False)  # stays compensated
        assert await log_state.ended("inventory", "t-1") == "compensated"
        assert await log_state.ended("payments", "t-1") is None
        with tenant_scope("globex"):
            assert await log_state.ended("inventory", "t-1") is None
