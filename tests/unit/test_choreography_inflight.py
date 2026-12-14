"""A handler still running when its transaction is compensated is undone when it ends (#676).

The reproduction of the issue: ``payments`` handles ``stock.reserved`` with a handler
that waits; while it waits, the transaction is compensated (``inventory`` releases,
``payments`` has nothing to undo yet); then the handler captures the payment. Its
participant undoes it at once (``refund``), and reports it.

Concurrency is made deterministic with ``asyncio.Event``s: the handler says when it
entered, and waits for the test to let it go.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from sagaz.choreography import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
)
from sagaz.choreography._compensation import CHOREOGRAPHY_COMPENSATIONS
from sagaz.choreography._transaction import TransactionStatus, merged
from sagaz.choreography.state import InMemoryParticipantState, ParticipantState
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.choreography.state.unified import UnifiedParticipantState
from sagaz.core.listeners import SagaListener
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit.test_choreography_delivery_lease import _pg_store, pg_database

__all__ = ["pg_database"]  # the PostgreSQL databases of the backends below

PG = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]
BACKENDS = [
    "memory",
    "sqlite",
    "unified",
    "unified-sqlite",
    pytest.param("postgresql", marks=PG),
    pytest.param("unified-postgresql", marks=PG),
]


def _counted(outcome: str) -> float:
    if CHOREOGRAPHY_COMPENSATIONS is None:  # pragma: no cover - prometheus is installed
        return 0.0
    return float(CHOREOGRAPHY_COMPENSATIONS.labels("payments", outcome)._value.get())


class Hooks(SagaListener):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    async def on_compensation_start(self, saga_name: str, step_name: str, ctx: Any) -> None:
        self.calls.append(("start", saga_name, step_name))

    async def on_compensation_complete(self, saga_name: str, step_name: str, ctx: Any) -> None:
        self.calls.append(("complete", saga_name, step_name))

    async def on_compensation_failed(
        self, saga_name: str, step_name: str, ctx: Any, error: Exception
    ) -> None:
        self.calls.append(("failed", saga_name, step_name))


class Shop:
    """inventory reserves; payments authorizes, waits, captures (the slow handler)."""

    def __init__(
        self, *, emits: bool = True, pivot: bool = False, refund_fails: bool = False
    ) -> None:
        self.effects: list[str] = []
        self.refunds = 0
        self.refund_fails = refund_fails
        self.entered = asyncio.Event()  # the slow handler is running
        self.go_on = asyncio.Event()  # the test lets it finish
        self.orders = ChoreographedSaga(name="orders")
        self.inventory = ChoreographedSaga(name="inventory").on(
            "order.created", self._reserve, self._effect("release")
        )
        self.payments = ChoreographedSaga(name="payments").on(
            "stock.reserved",
            self._capture(emits),
            self._refund,
            pivot=pivot,
        )
        self.participants = [self.orders, self.inventory, self.payments]

    async def _reserve(self, event: Event, me: ChoreographedSaga) -> None:
        self.effects.append("reserve")
        await me.emit("stock.reserved")

    def _capture(self, emits: bool) -> Any:
        async def capture(event: Event, me: ChoreographedSaga) -> None:
            self.effects.append("authorize")
            self.entered.set()
            await self.go_on.wait()
            self.effects.append("capture")
            if emits:
                await me.emit("payment.captured")

        return capture

    def _effect(self, name: str) -> Any:
        async def effect(event: Event, me: ChoreographedSaga) -> None:
            self.effects.append(name)

        return effect

    async def _refund(self, event: Event, me: ChoreographedSaga) -> None:
        self.refunds += 1
        if self.refund_fails:
            msg = "the bank is down"
            raise RuntimeError(msg)
        self.effects.append("refund")


@pytest.fixture(params=BACKENDS)
async def backend(request, tmp_path):
    """The engine's ``state=`` or ``saga_log=``."""
    kind = request.param
    if kind == "memory":
        yield {}
    elif kind == "sqlite":
        state = SQLiteParticipantState(str(tmp_path / "state.db"))
        yield {"state": state}
        await state.close()
    elif kind == "unified":
        yield {"saga_log": InMemorySagaLogStore()}
    elif kind == "unified-sqlite":
        log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
        yield {"saga_log": log}
        await log.close()
    elif kind == "postgresql":
        store, close = _pg_store(kind, request.getfixturevalue("pg_database")())
        yield {"state": store}
        await close()
    else:
        from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

        log = PostgreSQLSagaLogStore(request.getfixturevalue("pg_database")())
        yield {"saga_log": log}
        await log.close()


class Run:
    def __init__(self, shop: Shop, backend: dict[str, Any], **engine: Any) -> None:
        self.shop = shop
        self.bus = EventBus()
        self.hooks = Hooks()
        self.seen: list[Event] = []
        self.engine = ChoreographyEngine(
            self.bus,
            retry_backoff_base=0,
            default_max_retries=engine.pop("default_max_retries", 0),
            relay_interval=3600,
            listeners=[self.hooks],
            **backend,
            **engine,
        )
        self.tracker = ChoreographyTracker(self.bus, saga_log=backend.get("saga_log"))
        for participant in shop.participants:
            self.engine.register(participant)

    async def _see(self, event: Event) -> None:
        self.seen.append(event)

    async def pump(self) -> None:
        """Deliver what the unified log's outbox holds (on the bus: already delivered)."""
        if self.engine.relay is not None:
            await self.engine.relay.relay()

    async def go(self) -> TransactionStatus:
        """Begin, compensate while payments' handler runs, then let it finish."""
        self.bus.subscribe("*", self._see)
        await self.engine.start()
        await self.tracker.start()
        try:
            orders = self.shop.orders
            running = asyncio.create_task(self._begin())
            await self.shop.entered.wait()
            # A deadline expired, or another branch failed: compensate.
            order = Event(COMPENSATE, {"participant": "orders"}, saga_id="t-1", source="orders")
            await orders._state.publish(orders.name, order, self.bus.publish)
            await self.pump()
            assert "release" in self.shop.effects  # compensated while payments still runs
            self.shop.go_on.set()
            await running
            await self.pump()
            status = await self.tracker.status("t-1")
            # The bus redelivers what payments handled: a duplicate, never undone again.
            for event in [e for e in self.seen if e.event_type == "stock.reserved"]:
                await self.bus.publish(event)
        finally:
            await self.tracker.stop()
            await self.engine.stop()
        assert status is not None
        return status

    async def _begin(self) -> None:
        await self.shop.orders.begin("order.created", correlation_id="t-1")
        await self.pump()

    def reports(self, participant: str) -> list[dict[str, Any]]:
        return [
            e.data
            for e in self.seen
            if e.event_type == COMPENSATED and e.data["participant"] == participant
        ]


class TestInFlightHandler:
    @pytest.mark.parametrize("emits", [True, False], ids=["emits", "returns"])
    async def test_its_effect_is_undone_when_it_completes(self, backend, emits):
        shop = Shop(emits=emits)
        before = _counted("undone_late")
        run = Run(shop, backend)

        status = await run.go()

        assert shop.effects == ["reserve", "authorize", "release", "capture", "refund"]
        assert shop.refunds == 1  # emitting, returning and a redelivery undo it once
        first, late = run.reports("payments")
        assert first["undone"] == []  # nothing recorded yet when it compensated
        assert (late["undone"], late["failed"], late["late"]) == (["stock.reserved"], [], True)
        assert _counted("undone_late") == before + 1
        assert ("complete", "payments", "stock.reserved") in run.hooks.calls
        assert status.status == "rolled_back"
        assert status.compensated_by["payments"]["undone"] == ["stock.reserved"]
        assert status.compensated_by["payments"]["late"] is True

    async def test_a_compensation_that_fails_is_retried_reported_and_counted(self, backend):
        shop = Shop(refund_fails=True)
        before = _counted("failed_late")
        run = Run(shop, backend, default_max_retries=1)

        status = await run.go()

        assert shop.refunds == 2  # the engine's retries
        late = run.reports("payments")[-1]
        assert (late["undone"], late["failed"]) == ([], ["stock.reserved"])
        assert _counted("failed_late") == before + 1
        assert ("failed", "payments", "stock.reserved") in run.hooks.calls
        assert status.status == "failed"

    @pytest.mark.parametrize("compensation", [True, False])
    async def test_a_pivot_cannot_be_undone_it_is_logged_and_counted(
        self, backend, compensation, caplog
    ):
        shop = Shop(pivot=True)
        if not compensation:
            shop.payments._compensators.clear()
        before = _counted("kept_late")
        run = Run(shop, backend)

        with caplog.at_level(logging.ERROR, logger="sagaz.choreography"):
            status = await run.go()

        assert shop.refunds == 0
        assert shop.effects[-1] == "capture"
        assert _counted("kept_late") == before + 1
        assert any("pivot" in r.getMessage() for r in caplog.records)
        late = run.reports("payments")[-1]
        assert (late["kept"], late["late"]) == (["stock.reserved"], True)
        assert any(e.event_type == PIVOTED for e in run.seen)
        assert status.status == "partially_committed"


# -- The state: one atomic step, once per action ---------------------------------------


@pytest.fixture(params=BACKENDS)
async def state(request, tmp_path):
    kind = request.param
    if kind in ("postgresql", "unified-postgresql"):
        store, close = _pg_store(kind, request.getfixturevalue("pg_database")())
        yield store
        await close()
        return
    stores: dict[str, Any] = {
        "memory": InMemoryParticipantState,
        "sqlite": lambda: SQLiteParticipantState(str(tmp_path / "state.db")),
        "unified": lambda: UnifiedParticipantState(InMemorySagaLogStore()),
        "unified-sqlite": lambda: UnifiedParticipantState(
            SQLiteSagaLogStore(str(tmp_path / "log.db"))
        ),
    }
    store: ParticipantState = stores[kind]()
    yield store
    await getattr(store, "log", store).close()


def _action(name: str, correlation_id: str = "t-1") -> Event:
    return Event(name, saga_id=correlation_id, source="inventory")


class TestLateUndoClaim:
    async def test_an_action_recorded_in_time_is_not_undone_late(self, state):
        action = _action("order.created")
        assert await state.record_action("payments", action) is False
        assert await state.finish("payments", "t-1", compensated=True) == [action]
        # The handler returns after emitting: the compensation already undid it.
        assert await state.record_action("payments", action) is False

    async def test_an_action_after_a_compensation_is_undone_once(self, state):
        await state.finish("payments", "t-1", compensated=True)
        action = _action("stock.reserved")
        assert await state.record_action("payments", action) is True
        assert await state.record_action("payments", action) is False  # its redelivery
        assert await state.finish("payments", "t-1", compensated=True) == []

    async def test_an_action_after_a_completion_is_not_undone(self, state):
        await state.finish("payments", "t-1", compensated=False)
        assert await state.record_action("payments", _action("stock.reserved")) is False

    async def test_a_late_action_through_publish(self, state):
        await state.finish("payments", "t-1", compensated=True)
        cause, sent = _action("stock.reserved"), []

        async def send(event: Event) -> None:
            sent.append(event)

        for late in (True, False):  # the handler emits twice: undone once
            follow = Event("payment.captured").caused_by(cause)
            assert await state.publish("payments", follow, send, cause=cause, remember=True) is late

    async def test_concurrent_completions_claim_one_undo(self, state):
        await state.finish("payments", "t-1", compensated=True)
        action = _action("stock.reserved")
        claims = await asyncio.gather(*(state.record_action("payments", action) for _ in range(8)))
        assert sum(claims) == 1

    async def test_a_record_racing_the_compensation_is_undone_exactly_once(self, state):
        """Whichever comes first, the action is undone by one of the two, once."""
        action = _action("stock.reserved")
        late, done = await asyncio.gather(
            state.record_action("payments", action),
            state.finish("payments", "t-1", compensated=True),
        )
        assert (late, done) in ((True, []), (False, [action]))


# -- The tracker: a second report adds up ----------------------------------------------


class TestSecondReport:
    @staticmethod
    def _report(**data: Any) -> Event:
        return Event(COMPENSATED, {"participant": "payments", **data}, saga_id="t-1")

    def test_reports_merge_in_either_order(self):
        first = self._report(undone=[], failed=[], kept=["a"])
        late = self._report(undone=["b"], failed=[], kept=[], late=True)
        one = merged(merged(None, first), late)
        other = merged(merged(None, late), first)
        assert (
            one
            == other
            == {
                "participant": "payments",
                "undone": ["b"],
                "failed": [],
                "kept": ["a"],
                "late": True,
            }
        )

    def test_a_failed_late_undo_fails_the_transaction(self):
        status = TransactionStatus("t-1")
        completions: frozenset[str] = frozenset()
        status.apply(Event("order.created", saga_id="t-1", source="orders"), completions)
        status.apply(Event("stock.reserved", saga_id="t-1", source="payments"), completions)
        status.apply(
            Event(COMPENSATE, {"participant": "orders"}, saga_id="t-1", source="orders"),
            completions,
        )
        status.apply(self._report(undone=["x"], failed=[], kept=[]), completions)
        assert status.status == "rolled_back"
        status.apply(self._report(undone=[], failed=["y"], kept=[], late=True), completions)
        assert status.status == "failed"
        assert status.compensated_by["payments"]["undone"] == ["x"]
        status.apply(self._report(undone=["x"], failed=[], kept=[]), completions)  # redelivered
        assert status.compensated_by["payments"]["failed"] == ["y"]
