"""A choreography participant whose work is an orchestrated saga: a node (#711, #714).

#677's ten scenarios: inventory reserves, payments runs a local saga (authorize ->
capture, a pivot -> receipt), shipping ships. Each ends right.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from sagaz import RecoveryAction, Saga, action, compensate, forward_recovery
from sagaz.choreography import (
    COMPENSATE,
    PIVOTED,
    STOPPED,
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
)
from sagaz.core.config import SagaConfig
from sagaz.core.exceptions import SagaDefinitionError, SagaError
from sagaz.core.nesting import NodeFailedError
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from tests.unit._blueprint import ending

pytestmark = pytest.mark.filterwarnings("ignore:.*completion_events.*:DeprecationWarning")


def payment(
    log: list[str],
    *,
    pivot: bool = True,
    fail: str | None = None,
    manual: bool = False,
    broken_undo: bool = False,
    gate: asyncio.Event | None = None,
) -> type[Saga]:
    class Payment(Saga):
        saga_name = "payment"

        @action("authorize")
        async def authorize(self, ctx: dict[str, Any]) -> None:
            log.append("authorize")

        @compensate("authorize")
        async def void(self, ctx: dict[str, Any]) -> None:
            if broken_undo:
                msg = "bank offline"
                raise RuntimeError(msg)
            log.append("void")

        @action("capture", depends_on=["authorize"], pivot=pivot)
        async def capture(self, ctx: dict[str, Any]) -> dict[str, Any]:
            log.append("capture")
            return {"captured": ctx.get("total")}

        @action("receipt", depends_on=["capture"], max_retries=0)
        async def receipt(self, ctx: dict[str, Any]) -> None:
            if gate is not None:
                await gate.wait()
            if fail == "receipt":
                msg = "printer down"
                raise RuntimeError(msg)
            log.append("receipt")

        if manual:

            @forward_recovery("receipt")
            async def recover(self, ctx: dict[str, Any], error: Exception) -> RecoveryAction:
                return RecoveryAction.MANUAL_INTERVENTION

    return Payment


class Shop:
    """*child* builds the payments saga from the shared log: ``child(log)``."""

    def __init__(self, child: Any, *, ship_fails: bool = False, **payments: Any) -> None:
        self.log: list[str] = []
        self.bus = EventBus()
        self.engine = ChoreographyEngine(self.bus, default_max_retries=0)
        self.tracker = ChoreographyTracker(self.bus, choreography=ending({"order.done"}))
        self.orders = ChoreographedSaga(name="orders")
        log = self.log

        async def reserve(e: Event, me: ChoreographedSaga) -> None:
            log.append("reserve")
            await me.emit("stock.reserved", {"total": 10})

        async def release(e: Event, me: ChoreographedSaga) -> None:
            log.append("RELEASE")

        async def ship(e: Event, me: ChoreographedSaga) -> None:
            if ship_fails:
                msg = "no carrier"
                raise RuntimeError(msg)
            log.append(f"ship {e.data.get('captured')}")
            await me.emit("order.done")

        built = child(log)
        self.payments = ChoreographedSaga(name="payments").on(
            "stock.reserved", saga=built, emits={"payment.captured"}, **payments
        )
        for participant in (
            self.orders,
            ChoreographedSaga(name="inventory").on("order.created", reserve, release),
            self.payments,
            ChoreographedSaga(name="shipping").on("payment.captured", ship),
        ):
            self.engine.register(participant)

    async def __aenter__(self) -> Shop:
        await self.engine.start()
        await self.tracker.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.tracker.stop()
        await self.engine.stop()

    async def status(self) -> str | None:
        found = await self.tracker.status("t-1")
        return found.status if found else None

    def types(self) -> list[str]:
        return [e.event_type for e in self.bus.published]


SCENARIOS = {
    "A. fails before its pivot": (
        {"pivot": False, "fail": "receipt"},
        False,
        ["reserve", "authorize", "capture", "void", "RELEASE"],
        "rolled_back",
    ),
    "B/C. fails after its pivot": (
        {"fail": "receipt"},
        False,
        ["reserve", "authorize", "capture"],
        "partially_committed",
    ),
    "E. stops for a person": (
        {"fail": "receipt", "manual": True},
        False,
        ["reserve", "authorize", "capture"],
        "forward_recovery",
    ),
    "F. its compensation fails": (
        {"pivot": False, "fail": "receipt", "broken_undo": True},
        False,
        ["reserve", "authorize", "capture", "RELEASE"],
        "failed",
    ),
    "G/H. completes with a pivot, shipping fails": (
        {},
        True,
        ["reserve", "authorize", "capture", "receipt"],
        "partially_committed",
    ),
    "completes without a pivot, shipping fails": (
        {"pivot": False},
        True,
        ["reserve", "authorize", "capture", "receipt", "RELEASE", "void"],
        "rolled_back",
    ),
    "completes": (
        {},
        False,
        ["reserve", "authorize", "capture", "receipt", "ship 10"],
        "completed",
    ),
}


def kind(**options: Any) -> Any:
    return lambda log: payment(log, **options)


def stored(storage: InMemorySagaLogStore, **options: Any) -> Any:
    """Payment sagas recorded on the saga log *storage*, as another process would read it."""
    return lambda log: lambda: payment(log, **options)(config=SagaConfig(saga_log=storage))


class TestScenarios:
    @pytest.mark.parametrize(
        ("child", "ship_fails", "effects", "status"), SCENARIOS.values(), ids=SCENARIOS
    )
    async def test_it_ends_right(self, child, ship_fails, effects, status):
        async with Shop(kind(**child), ship_fails=ship_fails) as shop:
            await shop.orders.begin("order.created", correlation_id="t-1")
            assert (shop.log, await shop.status()) == (effects, status)

    async def test_d_the_pivot_is_announced_when_its_step_completes(self):
        async with Shop(kind()) as shop:
            await shop.orders.begin("order.created", correlation_id="t-1")
        types = shop.types()
        assert types.index(PIVOTED) < types.index("payment.captured")
        (notice,) = [e for e in shop.bus.published if e.event_type == PIVOTED]
        assert notice.data["participant"] == "payments"
        async with Shop(kind(fail="receipt")) as failing:
            await failing.orders.begin("order.created", correlation_id="t-1")
        assert PIVOTED in failing.types()  # announced, though the saga then failed
        async with Shop(kind(pivot=False, fail="receipt")) as early:
            await early.orders.begin("order.created", correlation_id="t-1")
        assert PIVOTED not in early.types()

    async def test_e_a_stop_is_published_and_nothing_compensated(self):
        async with Shop(kind(fail="receipt", manual=True)) as shop:
            await shop.orders.begin("order.created", correlation_id="t-1")
        assert STOPPED in shop.types()
        assert COMPENSATE not in shop.types()

    async def test_f_the_failed_compensation_is_reported(self):
        async with Shop(kind(pivot=False, fail="receipt", broken_undo=True)) as shop:
            await shop.orders.begin("order.created", correlation_id="t-1")
            status = await shop.tracker.status("t-1")
        assert status.compensated_by["payments"]["failed"] == ["stock.reserved"]

    async def test_i_a_compensation_while_the_saga_runs_undoes_it_once_done(self):
        gate = asyncio.Event()
        async with Shop(kind(pivot=False, gate=gate)) as shop:
            task = asyncio.create_task(shop.orders.begin("order.created", correlation_id="t-1"))
            await asyncio.sleep(0.05)
            await shop.bus.publish(Event(COMPENSATE, {"reason": "deadline"}, saga_id="t-1"))
            gate.set()
            await task
            assert await shop.status() == "rolled_back"
        assert "void" in shop.log  # the completed saga was undone, late

    async def test_j_a_redelivery_reads_the_stored_run_instead_of_running_it_again(self):
        storage = InMemorySagaLogStore()
        async with Shop(stored(storage)) as shop:
            await shop.orders.begin("order.created", correlation_id="t-1")
            (reserved,) = [e for e in shop.bus.published if e.event_type == "stock.reserved"]
            await shop.bus.publish(reserved)  # redelivered
        assert shop.log.count("authorize") == 1
        assert [t.flow for t in await storage.list_transactions()] == ["payment"]


class TestRestart:
    async def test_a_participant_restarted_undoes_a_saga_it_ran_before(self):
        storage = InMemorySagaLogStore()
        async with Shop(stored(storage, pivot=False)) as first:
            await first.orders.begin("order.created", correlation_id="t-1")
        # Another process, the same storage, gets the transaction's compensation.
        again = ChoreographedSaga(name="payments").on(
            "stock.reserved",
            saga=stored(storage, pivot=False)(first.log),
            emits={"payment.captured"},
        )
        (reserved,) = [e for e in first.bus.published if e.event_type == "stock.reserved"]
        await again._compensators["stock.reserved"](reserved)
        assert first.log[-1] == "void"


class TestDefinition:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"pivot": True}, "takes no handler"),
            ({"compensation": lambda e, s: None}, "takes no handler"),
            ({"emits": {"a", "b"}}, "one result type"),
        ],
    )
    def test_what_a_node_refuses(self, kwargs, message):
        with pytest.raises(SagaDefinitionError, match=message):
            ChoreographedSaga(name="p").on("x", saga=payment([]), **kwargs)

    def test_a_handler_is_needed_without_a_saga(self):
        with pytest.raises(SagaDefinitionError, match="needs a handler"):
            ChoreographedSaga(name="p").on("x")

    def test_its_context_is_built_from_the_event(self):
        participant = ChoreographedSaga(name="p").on(
            "x", saga=payment([]), context=lambda e: {"total": e.data["amount"]}
        )
        assert participant.handles("x")
        assert participant.retry_policy("x")[0] == 0  # not retried unless asked


class TestNodeErrors:
    def event(self, event_id: str = "e-1") -> Event:
        return Event(event_type="stock.reserved", data={"total": 10}, event_id=event_id)

    async def test_a_factory_that_does_not_build_a_saga_is_refused_on_delivery(self):
        participant = ChoreographedSaga(name="payments").on("stock.reserved", saga=lambda: 42)

        with pytest.raises(SagaDefinitionError, match="returned int, not a Saga"):
            await participant.handle(self.event())

    async def test_a_failed_saga_off_the_engine_raises_without_reporting(self):
        log: list[str] = []
        participant = ChoreographedSaga(name="payments").on(
            "stock.reserved", saga=payment(log, pivot=False, fail="receipt", broken_undo=True)
        )

        with pytest.raises(NodeFailedError):  # no bus to report the failure on
            await participant.handle(self.event())

    async def test_a_completed_saga_whose_undo_fails_raises(self):
        log: list[str] = []
        participant = ChoreographedSaga(name="payments").on(
            "stock.reserved", saga=payment(log, pivot=False, broken_undo=True)
        )
        event = self.event()
        await participant.handle(event)

        with pytest.raises(SagaError, match="failed to compensate"):
            await participant._compensators["stock.reserved"](event)

    async def test_only_the_latest_runs_are_remembered(self, monkeypatch):
        import sagaz.choreography._nesting as nesting

        monkeypatch.setattr(nesting, "REMEMBERED", 1)
        storage = InMemorySagaLogStore()
        log: list[str] = []
        participant = ChoreographedSaga(name="payments").on(
            "stock.reserved", saga=stored(storage, pivot=False)(log)
        )
        first, second = self.event("e-1"), self.event("e-2")
        await participant.handle(first)
        await participant.handle(second)

        await participant._compensators["stock.reserved"](first)  # forgotten: read back
        assert log[-1] == "void"
