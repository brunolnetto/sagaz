"""Forward recovery handlers of choreography participants and their actions (#905, ADR-045).

A handler that fails after a completed pivot asks its recovery handler, and its participant
carries out the answer in the same delivery: ``RETRY``, ``(RETRY_WITH_ALTERNATE, data)``,
``SKIP``, or a stop (``MANUAL_INTERVENTION`` and every unusable answer). Before a pivot the
failure compensates, as it always did. Runs on the memory, SQLite and unified states
(PostgreSQL: tests/integration/test_choreography_recovery_postgresql.py).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

import sagaz.choreography._recovering as _recovering
from sagaz import RecoveryAction
from sagaz.choreography import (
    COMPENSATE,
    PIVOTED,
    ChoreographedSaga,
    Choreography,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    Role,
    forward_recovery,
    on_event,
)
from sagaz.choreography._dispatch import CHOREOGRAPHY_EVENTS, LEASE_MARGIN, RetryDefaults
from sagaz.choreography.state import InMemoryParticipantState, ParticipantState
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.listeners import SagaListener
from sagaz.core.storage.saga_log import InMemorySagaLogStore

ALTERNATE = RecoveryAction.RETRY_WITH_ALTERNATE
COMPLETIONS = ["order.shipped"]


class Shop:
    """inventory reserves; payments charges (the pivot); shipping ships, and may fail.

    *answers* are what shipping's recovery handler answers, in turn (the last one
    repeats); an answer that is a callable is called with ``(event, error, participant)``.
    Shipping fails *failures* runs, or while its event's carrier is not ``backup`` when
    *needs_backup*.
    """

    def __init__(
        self,
        answers: list[Any] | None = None,
        *,
        failures: int = 1,
        needs_backup: bool = False,
        pivot: bool = True,
        recovery: dict[str, Any] | None = None,
        ship_retries: int = 0,
    ) -> None:
        self.answers = list(answers or [])
        self.failures = failures
        self.needs_backup = needs_backup
        self.undone: list[str] = []
        self.shipped: list[Event] = []  # every run of ship, with the event it got
        self.asked: list[tuple[Event, Exception]] = []
        self.orders = ChoreographedSaga(name="orders")
        recover = None
        if answers is not None:

            async def asked(event: Event, error: Exception, me: ChoreographedSaga) -> Any:
                return await self.recover(event, error, me)

            recover = forward_recovery("payment.captured", **(recovery or {}))(asked)
        self.shipping = ChoreographedSaga(name="shipping").on(
            "payment.captured",
            self.ship,
            self.undo("ship"),
            max_retries=ship_retries,
            recover=recover,
        )
        self.participants = [
            self.orders,
            ChoreographedSaga(name="inventory").on(
                "order.created", self.step("stock.reserved"), self.undo("reserve")
            ),
            ChoreographedSaga(name="payments").on(
                "stock.reserved", self.step("payment.captured"), self.undo("charge"), pivot=pivot
            ),
            self.shipping,
        ]

    def step(self, emits: str) -> Any:
        async def handler(event: Event, me: ChoreographedSaga) -> None:
            await me.emit(emits, {"amount": 10})

        return handler

    async def ship(self, event: Event, me: ChoreographedSaga) -> None:
        self.shipped.append(event)
        if self.needs_backup and event.data.get("carrier") != "backup":
            msg = "primary carrier down"
            raise ConnectionError(msg)
        if not self.needs_backup and len(self.shipped) <= self.failures:
            msg = f"ship failed ({len(self.shipped)})"
            raise ConnectionError(msg)
        await me.emit("order.shipped")

    async def recover(self, event: Event, error: Exception, me: ChoreographedSaga) -> Any:
        self.asked.append((event, error))
        answer = self.answers[min(len(self.asked), len(self.answers)) - 1]
        return await answer(event, error, me) if callable(answer) else answer

    def undo(self, name: str) -> Any:
        async def compensation(event: Event, me: ChoreographedSaga) -> None:
            self.undone.append(name)

        return compensation


class Run:
    def __init__(self, shop: Shop, *, completions: list[str] = COMPLETIONS, **engine: Any):
        self.shop = shop
        self.bus = EventBus()
        self.seen: list[Event] = []
        self.engine = ChoreographyEngine(
            self.bus,
            completion_events=completions,
            retry_backoff_base=0,
            default_max_retries=0,
            relay_interval=3600,
            **engine,
        )
        self.tracker = ChoreographyTracker(
            self.bus, completion_events=completions, saga_log=engine.get("saga_log")
        )
        for participant in shop.participants:
            self.engine.register(participant)
        self.bus.subscribe("*", self._see)

    async def _see(self, event: Event) -> None:
        self.seen.append(event)

    async def go(self) -> str:
        await self.engine.start()
        await self.tracker.start()
        try:
            await self.shop.orders.begin("order.created", correlation_id="t-1")
            for _ in range(12):  # the unified log publishes through its relay
                if self.engine.relay is not None:
                    await self.engine.relay.relay()
            status = await self.tracker.status("t-1")
        finally:
            await self.tracker.stop()
            await self.engine.stop()
        assert status is not None
        return status.status

    def of(self, event_type: str) -> list[Event]:
        return [e for e in self.seen if e.event_type == event_type]

    @property
    def state(self) -> ParticipantState:
        return self.shop.shipping._state


@pytest.fixture(params=["memory", "sqlite", "unified"])
async def backend(request, tmp_path):
    if request.param == "memory":
        yield {"state": InMemoryParticipantState()}
    elif request.param == "sqlite":
        state = SQLiteParticipantState(str(tmp_path / "state.db"))
        yield {"state": state}
        await state.close()
    else:
        yield {"saga_log": InMemorySagaLogStore()}


def outcomes(participant: str = "shipping", event_type: str = "payment.captured") -> Any:
    """A function returning how many deliveries ended in each outcome since this call."""
    assert CHOREOGRAPHY_EVENTS is not None

    def value(outcome: str) -> float:
        sample = CHOREOGRAPHY_EVENTS.labels(participant, event_type, outcome)
        return float(sample._value.get())

    names = ("handled", "failed", "recovered", "skipped", "stopped")
    before = {name: value(name) for name in names}
    return lambda: {
        name: value(name) - before[name] for name in names if value(name) != before[name]
    }


async def emit_shipped(event: Event, error: Exception, me: ChoreographedSaga) -> Any:
    await me.emit("order.shipped", {"by": "recovery"})
    return RecoveryAction.SKIP


EVERY_ACTION = [
    pytest.param([RecoveryAction.RETRY], id="retry"),
    pytest.param([(ALTERNATE, {"carrier": "backup"})], id="alternate"),
    pytest.param([emit_shipped], id="skip"),
    pytest.param([RecoveryAction.MANUAL_INTERVENTION], id="manual"),
    pytest.param(["nonsense"], id="invalid"),
]


# ----------------------------------------------------------------------
# Declaring a recovery handler
# ----------------------------------------------------------------------


class TestDeclaration:
    def test_a_declared_handler_is_found_with_its_settings(self):
        class Shipping(ChoreographedSaga):
            @on_event("payment.captured")
            async def ship(self, event: Event) -> None: ...

            @forward_recovery("payment.captured", max_retries=5, timeout_seconds=2.0)
            async def ship_failed(self, event: Event, error: Exception) -> Any:
                return RecoveryAction.RETRY

        recovery = Shipping()._recovers["payment.captured"]
        assert (recovery.max_retries, recovery.timeout_seconds) == (5, 2.0)
        assert recovery.what == "ship_failed"

    def test_the_defaults_are_those_of_orchestration(self):
        saga = ChoreographedSaga(name="s").on("a", lambda e, p: None, recover=lambda e, x, p: 1)
        recovery = saga._recovers["a"]
        assert (recovery.max_retries, recovery.timeout_seconds) == (3, 30.0)

    def test_one_for_an_event_type_not_handled_is_refused(self):
        class Shipping(ChoreographedSaga):
            @on_event("payment.captured")
            async def ship(self, event: Event) -> None: ...

            @forward_recovery("payment.refunded")
            async def lost(self, event: Event, error: Exception) -> Any: ...

        with pytest.raises(SagaDefinitionError, match="no handler of it"):
            Shipping()

    def test_two_for_one_event_type_are_refused(self):
        class Shipping(ChoreographedSaga):
            @on_event("payment.captured")
            async def ship(self, event: Event) -> None: ...

            @forward_recovery("payment.captured")
            async def first(self, event: Event, error: Exception) -> Any: ...

            @forward_recovery("payment.captured")
            async def second(self, event: Event, error: Exception) -> Any: ...

        with pytest.raises(SagaDefinitionError, match="two forward recovery handlers"):
            Shipping()

    @pytest.mark.parametrize(
        "settings",
        [
            {"max_retries": -1},
            {"max_retries": 1.5},
            {"max_retries": None},
            {"timeout_seconds": 0},
            {"timeout_seconds": None},
        ],
    )
    def test_bad_settings_are_refused(self, settings):
        with pytest.raises(SagaDefinitionError):
            forward_recovery("payment.captured", **settings)

    def test_an_empty_event_type_is_refused(self):
        with pytest.raises(SagaDefinitionError):
            forward_recovery("")

    def test_recover_must_be_callable(self):
        with pytest.raises(SagaDefinitionError, match="recover"):
            ChoreographedSaga(name="s").on("a", lambda e, p: None, recover="no")  # type: ignore[arg-type]

    def test_a_decorated_function_keeps_its_settings_and_must_match(self):
        @forward_recovery("a", max_retries=7)
        def recover(event: Event, error: Exception, me: ChoreographedSaga) -> Any: ...

        saga = ChoreographedSaga(name="s").on("a", lambda e, p: None, recover=recover)
        assert saga._recovers["a"].max_retries == 7
        with pytest.raises(SagaDefinitionError, match="forward recovery of 'a'"):
            ChoreographedSaga(name="t").on("b", lambda e, p: None, recover=recover)

    def test_a_state_without_stops_is_refused_at_registration(self):
        class NoStops(InMemoryParticipantState):
            record_stop = ParticipantState.record_stop

        engine = ChoreographyEngine(EventBus(), state=NoStops())
        with pytest.raises(SagaDefinitionError, match="does not keep stops"):
            engine.register(Shop([RecoveryAction.RETRY]).shipping)
        engine.register(Shop().shipping)  # without a recovery handler: as before

    def test_the_role_does_not_declare_recovery(self):
        checkout = Choreography(
            "checkout",
            completion_events={"order.shipped"},
            roles={
                "shipping": Role(
                    handles={"payment.captured": {"order.shipped"}},
                    compensates={"payment.captured"},
                )
            },
        )
        assert not hasattr(Role, "recovers")
        engine = ChoreographyEngine(EventBus(), choreography=checkout)
        engine.register(Shop([RecoveryAction.RETRY]).shipping)  # recovery is local policy


# ----------------------------------------------------------------------
# Before a pivot: every failure compensates
# ----------------------------------------------------------------------


class TestBeforeAPivot:
    @pytest.mark.parametrize("answers", EVERY_ACTION)
    async def test_the_recovery_handler_is_not_asked(self, backend, answers):
        shop = Shop(answers, pivot=False, needs_backup=True)
        run = Run(shop, **backend)
        counted = outcomes()
        assert await run.go() == "rolled_back"
        assert shop.asked == []
        assert len(shop.shipped) == 1
        assert sorted(shop.undone) == ["charge", "reserve"]
        assert counted() == {"failed": 1}
        assert await run.state.stops("shipping", "t-1") == []


# ----------------------------------------------------------------------
# After a pivot: the actions
# ----------------------------------------------------------------------


class TestRetry:
    async def test_a_retry_that_succeeds_recovers(self, backend):
        shop = Shop([RecoveryAction.RETRY])
        run = Run(shop, **backend)
        counted = outcomes()
        assert await run.go() == "completed"
        assert len(shop.shipped) == 2
        assert len(shop.asked) == 1
        event, error = shop.asked[0]
        assert event.event_type == "payment.captured"
        assert isinstance(error, ConnectionError)
        assert shop.undone == []
        assert run.of(COMPENSATE) == []
        assert counted() == {"recovered": 1}

    async def test_each_retry_has_a_full_retry_budget(self, backend):
        # The handler retries twice a run (3 attempts): 5 failures need a second retry.
        shop = Shop([RecoveryAction.RETRY], failures=5, ship_retries=2)
        assert await Run(shop, **backend).go() == "completed"
        assert len(shop.shipped) == 6
        assert len(shop.asked) == 1

    async def test_retries_past_max_retries_stop(self, backend):
        shop = Shop([RecoveryAction.RETRY], failures=99, recovery={"max_retries": 2})
        run = Run(shop, **backend)
        counted = outcomes()
        assert await run.go() == "executing"  # the stop notice and its status are #906's
        assert len(shop.shipped) == 3  # the first run and two retries
        assert len(shop.asked) == 3
        (stop,) = await run.state.stops("shipping", "t-1")
        assert (stop.reason, stop.attempts, stop.open) == ("retries_exhausted", 3, True)
        assert run.of(COMPENSATE) == []
        assert counted() == {"stopped": 1}


class TestRetryWithAlternate:
    async def test_the_data_is_merged_over_the_event(self, backend):
        shop = Shop([(ALTERNATE, {"carrier": "backup"})], needs_backup=True)
        run = Run(shop, **backend)
        counted = outcomes()
        assert await run.go() == "completed"
        first, second = shop.shipped
        assert first.data == {"amount": 10}
        assert second.data == {"amount": 10, "carrier": "backup"}
        assert second.event_id == first.event_id
        assert second.lineage == first.lineage
        assert second.deadline == first.deadline
        assert counted() == {"recovered": 1}

    async def test_nothing_is_republished_and_the_result_is_caused_by_the_event(self, backend):
        shop = Shop([(ALTERNATE, {"carrier": "backup"})], needs_backup=True)
        run = Run(shop, **backend)
        await run.go()
        (captured,) = run.of("payment.captured")
        assert captured.data == {"amount": 10}  # the event on the bus is not changed
        (shipped,) = run.of("order.shipped")
        assert shipped.causation_id == captured.event_id
        assert shipped.lineage[-1] == (captured.event_id, "shipping")

    async def test_the_action_recorded_is_the_alternate(self, backend):
        shop = Shop([(ALTERNATE, {"carrier": "backup"})], needs_backup=True)
        run = Run(shop, completions=[], **backend)  # nothing completes: the record stays
        await run.go()
        (done,) = [
            a
            for a in await run.state.actions("shipping", "t-1")
            if a.event_type == "payment.captured"
        ]
        assert done.data["carrier"] == "backup"

    async def test_a_second_alternate_is_merged_over_the_first(self, backend):
        answers = [
            (ALTERNATE, {"carrier": "spare"}),
            (ALTERNATE, {"carrier": "backup", "fast": True}),
        ]
        shop = Shop(answers, needs_backup=True)
        assert await Run(shop, **backend).go() == "completed"
        assert [e.data for e in shop.shipped] == [
            {"amount": 10},
            {"amount": 10, "carrier": "spare"},
            {"amount": 10, "carrier": "backup", "fast": True},
        ]
        assert shop.asked[1][0].data["carrier"] == "spare"  # asked with what failed


class TestSkip:
    async def test_it_emits_only_what_the_recovery_handler_emits(self, backend):
        shop = Shop([emit_shipped])
        run = Run(shop, completions=[], **backend)
        counted = outcomes()
        await run.go()
        (shipped,) = run.of("order.shipped")
        assert shipped.data == {"by": "recovery"}
        (captured,) = run.of("payment.captured")
        assert shipped.causation_id == captured.event_id
        assert counted() == {"skipped": 1}
        done = await run.state.actions("shipping", "t-1")
        assert [a for a in done if a.event_type == "payment.captured"] == []  # no action
        assert run.of(COMPENSATE) == []

    async def test_what_it_emits_completes_the_transaction(self, backend):
        assert await Run(Shop([emit_shipped]), **backend).go() == "completed"

    async def test_without_an_emit_the_chain_stops_executing(self, backend):
        shop = Shop([RecoveryAction.SKIP])
        run = Run(shop, **backend)
        assert await run.go() == "executing"
        assert run.of("order.shipped") == []
        assert run.of(COMPENSATE) == []
        assert await run.state.stops("shipping", "t-1") == []

    async def test_a_skipped_pivot_announces_nothing(self, backend):
        shop = Shop([emit_shipped])
        shop.shipping._pivots.add("payment.captured")  # shipping is a pivot too
        run = Run(shop, **backend)
        await run.go()
        assert [n.data["participant"] for n in run.of(PIVOTED)] == ["payments"]


class TestStop:
    @pytest.mark.parametrize(
        ("answer", "reason"),
        [
            pytest.param(RecoveryAction.MANUAL_INTERVENTION, "manual_intervention", id="manual"),
            pytest.param(RecoveryAction.COMPENSATE_PIVOT, "unsupported_answer", id="compensate"),
            pytest.param("nonsense", "invalid_answer", id="not-an-action"),
            pytest.param(ALTERNATE, "invalid_answer", id="bare-alternate"),
            pytest.param((ALTERNATE,), "invalid_answer", id="short-tuple"),
            pytest.param((ALTERNATE, {}, 1), "invalid_answer", id="long-tuple"),
            pytest.param((RecoveryAction.RETRY, {}), "invalid_answer", id="retry-tuple"),
            pytest.param((ALTERNATE, "backup"), "invalid_answer", id="not-a-mapping"),
        ],
    )
    async def test_it_records_a_stop_and_compensates_nothing(self, backend, answer, reason):
        shop = Shop([answer], failures=99)
        run = Run(shop, **backend)
        counted = outcomes()
        assert await run.go() == "executing"
        (stop,) = await run.state.stops("shipping", "t-1")
        (captured,) = run.of("payment.captured")
        assert stop.reason == reason
        assert stop.open
        assert stop.event.event_id == captured.event_id
        assert stop.event.data == captured.data
        assert (stop.error_type, stop.error_message) == ("ConnectionError", "ship failed (1)")
        assert stop.attempts == 1
        assert run.of(COMPENSATE) == []
        assert shop.undone == []
        assert counted() == {"stopped": 1}

    async def test_a_recovery_handler_that_raises_stops(self, backend):
        async def broken(event: Event, error: Exception, me: ChoreographedSaga) -> Any:
            msg = "recovery is broken"
            raise RuntimeError(msg)

        run = Run(Shop([broken], failures=99), **backend)
        await run.go()
        (stop,) = await run.state.stops("shipping", "t-1")
        assert stop.reason == "handler_error"

    async def test_a_recovery_handler_that_times_out_stops(self, backend):
        async def slow(event: Event, error: Exception, me: ChoreographedSaga) -> Any:
            await asyncio.sleep(5)

        shop = Shop([slow], failures=99, recovery={"timeout_seconds": 0.01})
        run = Run(shop, **backend)
        await run.go()
        (stop,) = await run.state.stops("shipping", "t-1")
        assert stop.reason == "handler_error"

    async def test_the_seam_of_the_stop_notice_is_called(self, backend, monkeypatch):
        seen: list[Any] = []

        async def stopped(saga: Any, stop: Any) -> None:
            seen.append((saga.name, stop))

        monkeypatch.setattr(_recovering, "stopped", stopped)
        run = Run(Shop([RecoveryAction.MANUAL_INTERVENTION], failures=99), **backend)
        await run.go()
        (kept,) = await run.state.stops("shipping", "t-1")
        assert [(name, stop.stop_id) for name, stop in seen] == [("shipping", kept.stop_id)]

    async def test_the_listeners_are_told_the_step_failed(self, backend):
        failures: list[str] = []

        class Recorder(SagaListener):
            async def on_step_failure(self, saga_name, step_name, ctx, error):
                failures.append(f"{saga_name}:{type(error).__name__}")

        shop = Shop([RecoveryAction.MANUAL_INTERVENTION], failures=99)
        await Run(shop, listeners=[Recorder()], **backend).go()
        assert failures == ["shipping:ConnectionError"]


# ----------------------------------------------------------------------
# Redelivery
# ----------------------------------------------------------------------


class Crash(BaseException):
    """The process dies: not an ``Exception``, so nothing handles it."""


@pytest.fixture(params=["memory", "sqlite"])
async def lease_state(request, tmp_path):
    if request.param == "memory":
        yield InMemoryParticipantState()
        return
    state = SQLiteParticipantState(str(tmp_path / "state.db"))
    yield state
    await state.close()


class TestRedelivery:
    @pytest.mark.parametrize("answers", EVERY_ACTION)
    async def test_a_crash_during_the_recovery_retries_starts_again(self, lease_state, answers):
        """The first delivery dies in a retry; the redelivery has a full budget."""
        shop = Shop(answers, failures=2, recovery={"max_retries": 1})
        crashes = [True]
        ship = shop.ship

        async def crashing(event: Event, me: ChoreographedSaga) -> None:
            if len(shop.shipped) == 1 and crashes:  # the recovery's retry: the process dies
                crashes.pop()
                shop.shipped.append(event)
                raise Crash
            await ship(event, me)

        shop.shipping._handlers["payment.captured"] = lambda e: crashing(e, shop.shipping)
        run = Run(shop, state=lease_state, delivery_lease=0.05)
        await run.engine.start()
        retried = isinstance(answers[0], tuple) or answers[0] is RecoveryAction.RETRY
        try:
            if retried:
                with pytest.raises(Crash):
                    await shop.orders.begin("order.created", correlation_id="t-1")
            else:
                await shop.orders.begin("order.created", correlation_id="t-1")
            (captured,) = run.of("payment.captured")
            await asyncio.sleep(0.1)  # the reservation expires
            counted = outcomes()
            shop.shipped.clear()
            shop.asked.clear()
            shop.failures = 1
            await run.engine._dispatcher.dispatch(shop.shipping, captured)
        finally:
            await run.engine.stop()
        if retried:  # the redelivery ran the handler, failed, and retried with a full budget
            assert len(shop.asked) == 1
            assert counted() == {"recovered": 1}
        else:  # the first delivery finished: the redelivery is a duplicate
            assert shop.asked == []
            assert counted() == {}

    async def test_a_redelivery_of_a_stopped_event_does_not_run_the_handler(
        self, lease_state, monkeypatch
    ):
        shop = Shop([RecoveryAction.MANUAL_INTERVENTION], failures=99)
        run = Run(shop, state=lease_state)
        await run.go()
        (stop,) = await lease_state.stops("shipping", "t-1")
        (captured,) = run.of("payment.captured")
        seen: list[Any] = []

        async def stopped(saga: Any, kept: Any) -> None:
            seen.append(kept.stop_id)

        async def run_handler(event: Event) -> None:
            msg = "the handler runs again"
            raise AssertionError(msg)

        # A crash between recording the stop and finishing the delivery: redelivered.
        monkeypatch.setattr(_recovering, "stopped", stopped)
        result = await _recovering.deliver(shop.shipping, captured, run_handler, 1)
        assert result == ("stopped", None)
        assert seen == [stop.stop_id]
        assert len(await lease_state.stops("shipping", "t-1")) == 1


# ----------------------------------------------------------------------
# The lease and the emission rules
# ----------------------------------------------------------------------


class TestLease:
    def test_the_lease_covers_the_recovery_retries(self):
        shop = Shop([RecoveryAction.RETRY], recovery={"max_retries": 2, "timeout_seconds": 5.0})
        engine = ChoreographyEngine(EventBus(), default_timeout=10.0, default_max_retries=0)
        engine.register(shop.shipping)
        event = Event("payment.captured", {}, saga_id="t-1")
        one_run = 10.0 + LEASE_MARGIN
        assert engine._dispatcher._lease(shop.shipping, event) == timedelta(
            seconds=3 * one_run + 3 * 5.0
        )
        assert RetryDefaults(timeout_seconds=10.0, max_retries=0).lease(0, 10.0) == timedelta(
            seconds=one_run
        )

    def test_a_delivery_lease_set_by_hand_is_kept(self):
        shop = Shop([RecoveryAction.RETRY])
        engine = ChoreographyEngine(EventBus(), delivery_lease=42.0)
        engine.register(shop.shipping)
        event = Event("payment.captured", {}, saga_id="t-1")
        assert engine._dispatcher._lease(shop.shipping, event) == timedelta(seconds=42.0)


class TestEmissionRules:
    """What a recovery handler emits follows the failed handler's rules (#757)."""

    CHECKOUT = Choreography(
        "checkout",
        completion_events={"order.shipped"},
        roles={
            "orders": Role(emits={"order.created"}),
            "inventory": Role(
                handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
            ),
            "payments": Role(
                handles={"stock.reserved": {"payment.captured"}},
                compensates={"stock.reserved"},
                pivots={"stock.reserved"},
            ),
            "shipping": Role(
                handles={"payment.captured": {"order.shipped"}},
                compensates={"payment.captured"},
            ),
        },
    )

    async def test_a_declared_type_is_emitted(self):
        run = Run(Shop([emit_shipped]), choreography=self.CHECKOUT)
        assert await run.go() == "completed"

    async def test_an_undeclared_type_is_refused_and_stops(self):
        async def emit_other(event: Event, error: Exception, me: ChoreographedSaga) -> Any:
            await me.emit("order.lost")
            return RecoveryAction.SKIP

        run = Run(Shop([emit_other], failures=99), choreography=self.CHECKOUT)
        assert await run.go() == "executing"
        assert run.of("order.lost") == []
        (stop,) = await run.state.stops("shipping", "t-1")
        assert stop.reason == "handler_error"

    async def test_a_skip_need_not_emit_what_the_role_expects(self):
        run = Run(Shop([RecoveryAction.SKIP], failures=99), choreography=self.CHECKOUT)
        assert await run.go() == "executing"
        assert await run.state.stops("shipping", "t-1") == []
