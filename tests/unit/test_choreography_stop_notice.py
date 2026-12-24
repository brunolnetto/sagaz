"""The stop notice, the deadline it suspends and the ``forward_recovery`` status (#906).

A participant that stops for forward recovery publishes ``choreography.stopped``: the
tracker moves the transaction to ``forward_recovery``, and the owner of its deadline
suspends it. The transitions are in test_choreography_lifecycle_transitions.py.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import sagaz.choreography._recovering as _recovering
from sagaz import RecoveryAction
from sagaz.analytics.sources import read_saga_log
from sagaz.choreography import COMPENSATE, COMPENSATED, STOPPED, ChoreographedSaga, Event
from sagaz.choreography.state import InMemoryParticipantState, ParticipantState
from sagaz.choreography.state._stop import Stop
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.choreography.state.unified import UnifiedParticipantState
from sagaz.choreography.tracker import ChoreographyTracker
from sagaz.core.listeners import SagaListener
from sagaz.core.storage.memory import InMemorySagaStorage
from sagaz.core.storage.saga_log import (
    Activity,
    ConcurrencyError,
    EventKind,
    InMemorySagaLogStore,
    LogEvent,
    LogWrite,
    OutboxMessage,
)
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._blueprint import ending
from tests.unit._redis_log import redis_log
from tests.unit.test_choreography_lifecycle_transitions import (
    Recorder,
    captured,
    completion,
    created,
    pivot,
    recorder,  # noqa: F401 - the fixture
    stopped,
)
from tests.unit.test_choreography_recovery_handlers import COMPLETIONS, Run, Shop

LATER = timedelta(hours=1)


@pytest.fixture(params=["memory", "sqlite", "unified", "unified-sqlite"])
async def backend(request, tmp_path):
    if request.param == "memory":
        yield {"state": InMemoryParticipantState()}
    elif request.param == "sqlite":
        state = SQLiteParticipantState(str(tmp_path / "state.db"))
        yield {"state": state}
        await state.close()
    elif request.param == "unified":
        yield {"saga_log": InMemorySagaLogStore()}
    else:
        log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
        yield {"saga_log": log}
        await log.close()


def stopping(**shop: Any) -> Shop:
    return Shop([RecoveryAction.MANUAL_INTERVENTION], failures=99, **shop)


class Open(Run):
    """A run left running, whose transaction has a deadline, so more can be published."""

    async def __aenter__(self) -> Open:
        await self.engine.start()
        await self.tracker.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.tracker.stop()
        await self.engine.stop()

    async def relayed(self) -> None:
        for _ in range(12):
            if self.engine.relay is not None:
                await self.engine.relay.relay()

    async def begin(self, deadline: float | None = 60.0) -> None:
        await self.shop.orders.begin("order.created", correlation_id="t-1", deadline=deadline)
        await self.relayed()

    async def publish(self, event: Event) -> None:
        await self.shop.orders._state.publish(event.source or "", event, self.bus.publish)
        await self.relayed()

    async def status(self) -> str:
        status = await self.tracker.status("t-1")
        assert status is not None
        return status.status

    async def expired(self) -> int:
        """How many deadlines compensate an hour from now."""
        return await self.engine.deadlines.expire(datetime.now(UTC) + LATER)


class TestTheNotice:
    async def test_what_it_says(self, backend):
        run = Run(stopping(), **backend)
        assert await run.go() == "forward_recovery"
        (stop,) = await run.state.stops("shipping", "t-1")
        (notice,) = run.of(STOPPED)
        (failed,) = run.of("payment.captured")
        (pivoted,) = [e for e in run.seen if e.event_type == "choreography.pivoted"]
        assert notice.data == {
            "participant": "shipping",
            "stop_id": stop.stop_id,
            "failed_event_type": "payment.captured",
            "failed_event_id": failed.event_id,
            "error_type": "ConnectionError",
            "error_message": "ship failed (1)",
            "reason": "manual_intervention",
            "attempts": 1,
            "pivots": [dict(pivoted.data)],
        }
        assert notice.event_id == stop.stop_id
        assert (notice.causation_id, notice.saga_id) == (failed.event_id, "t-1")
        assert notice.source == "shipping"
        assert notice.lineage[-1] == (failed.event_id, "shipping")

    async def test_a_nested_saga_is_named(self):
        shop = stopping()
        run = Run(shop)
        event = Event("payment.captured", {}, saga_id="t-1")
        stop = Stop("shipping", "s-1", event, "manual_intervention", nested_saga_id="n-1")
        await _recovering.stopped(shop.shipping, stop)
        assert run.bus.published[-1].data["nested_saga_id"] == "n-1"

    async def test_a_redelivery_publishes_the_same_notice(self, backend):
        run = Run(stopping(), **backend)
        await run.go()
        (failed,) = run.of("payment.captured")

        async def handler(event: Event) -> None:
            msg = "the handler runs again"
            raise AssertionError(msg)

        run.shop.shipping._publish = run.bus.publish  # go() stopped the engine
        result = await _recovering.deliver(run.shop.shipping, failed, handler, 1)
        assert result == ("stopped", None)
        ids = {e.event_id for e in run.bus.published if e.event_type == STOPPED}
        assert len(ids) == 1
        if "saga_log" in backend:  # written once, with the stop: the outbox delivers it
            logged = await backend["saga_log"].events("t-1")
            assert [e.event_type for e in logged].count(STOPPED) == 1

    async def test_a_participant_without_an_engine_still_records_it(self):
        saga = ChoreographedSaga(name="shipping")
        event = Event("payment.captured", {}, saga_id="t-1")
        await _recovering.stopped(saga, Stop("shipping", "s-1", event, "manual_intervention"))
        assert [s.stop_id for s in await saga._state.stops("shipping", "t-1")] == ["s-1"]

    async def test_a_wildcard_handler_does_not_get_it(self):
        handled: list[str] = []
        shop = stopping()

        async def audit(event: Event, me: ChoreographedSaga) -> None:
            handled.append(event.event_type)

        shop.participants.append(ChoreographedSaga(name="audit").on("*", audit))
        run = Run(shop)
        assert await run.go() == "forward_recovery"
        assert "payment.captured" in handled
        assert STOPPED not in handled


class TestOneWrite:
    """On the unified log the stop, its log entry and its outbox message are one write."""

    @pytest.fixture(params=["memory", "sqlite", "redis"])
    async def log(self, request, tmp_path):
        made = (
            InMemorySagaLogStore()
            if request.param == "memory"
            else redis_log()
            if request.param == "redis"
            else SQLiteSagaLogStore(str(tmp_path / "log.db"))
        )
        yield made
        await made.close()

    async def test_concurrent_deliveries_keep_one_stop_and_one_notice(self, log):
        state = UnifiedParticipantState(log)
        event = Event("payment.captured", {}, saga_id="t-1")

        def notice(stop: Stop) -> Event:
            data = {"stop_id": stop.stop_id}
            return Event(STOPPED, data, event_id=stop.stop_id, saga_id="t-1", source="shipping")

        async def send(event: Event) -> None:
            msg = "the outbox publishes it"
            raise AssertionError(msg)

        kept = await asyncio.gather(
            *(
                state.publish_stop(
                    Stop("shipping", f"s-{n}", event, "manual_intervention"), notice, send
                )
                for n in range(5)
            )
        )
        (stop,) = await state.stops("shipping", "t-1")
        assert {k.stop_id for k in kept} == {stop.stop_id}
        assert [e.event_id for e in await log.events("t-1")] == [stop.stop_id]
        assert len(await log.outbox_storage().claim_batch("w")) == 1

    async def test_a_lost_claim_writes_nothing(self, log):
        claim = Activity("t-1", "a-1", "shipping", "__stop__", status="stopped")
        await log.write(LogWrite(claims=[claim]))
        batch = LogWrite(
            events=[LogEvent("t-1", STOPPED, EventKind.BUSINESS, event_id="e-2")],
            activities=[Activity("t-1", "a-2", "shipping", "x")],
            publish=[OutboxMessage("t-1", STOPPED, {})],
            claims=[Activity("t-1", "a-1", "shipping", "__stop__", status="other")],
        )
        with pytest.raises(ConcurrencyError, match="a-1"):
            await log.write(batch)
        assert await log.events("t-1") == []
        assert [(a.activity_id, a.status) for a in await log.activities("t-1")] == [
            ("a-1", "stopped")
        ]
        assert await log.outbox_storage().claim_batch("w") == []


class TestTheDeadline:
    async def test_a_stop_suspends_it(self, backend):
        async with Open(stopping(), **backend) as run:
            await run.begin()
            state: ParticipantState = run.shop.orders._state
            deadline = await state.deadline("orders", "t-1")
            assert deadline is not None
            assert deadline.suspended_at is not None
            assert await run.expired() == 0
            assert await run.status() == "forward_recovery"
            assert run.of(COMPENSATE) == []

    async def test_without_a_stop_it_compensates(self, backend):
        async with Open(Shop([RecoveryAction.SKIP]), **backend) as run:
            await run.begin()
            assert await run.expired() == 1

    async def test_a_second_stop_keeps_the_first_suspension(self, backend):
        async with Open(stopping(), **backend) as run:
            await run.begin()
            state = run.shop.orders._state
            first = await state.deadline("orders", "t-1")
            (failed,) = run.of("payment.captured")
            other = Event(STOPPED, {"participant": "invoicing"}, source="invoicing")
            await run.publish(other.caused_by(failed))
            again = await state.deadline("orders", "t-1")
            assert first is not None
            assert again is not None
            assert again.suspended_at == first.suspended_at

    async def test_only_its_owner_remembers_the_notice(self, backend):
        async with Open(stopping(), **backend) as run:
            await run.begin()
            for saga, kept in ((run.shop.orders, 1), (run.shop.participants[1], 0)):
                done = await saga._state.actions(saga.name, "t-1")
                assert [a.event_type for a in done].count(STOPPED) == kept

    async def test_a_compensation_does_not_take_the_notice_for_an_action(self, backend):
        async with Open(stopping(), **backend) as run:
            await run.begin()
            (failed,) = run.of("payment.captured")
            request = Event(COMPENSATE, {"participant": "ops", "reason": "x"}, source="ops")
            await run.publish(request.caused_by(failed))
            (report,) = [e for e in run.of(COMPENSATED) if e.source == "orders"]
            assert (report.data["undone"], report.data["failed"]) == ([], [])
            assert await run.status() == "partially_committed"

    async def test_a_notice_without_a_transaction_is_ignored(self):
        run = Run(stopping())
        await run.engine._dispatcher.dispatch(run.shop.orders, Event(STOPPED, {}))
        assert await run.shop.orders._state.actions("orders", "") == []


class TestTheStatus:
    async def test_a_stop_after_a_completion_opens_the_transaction_again(self, recorder: Recorder):  # noqa: F811
        await recorder.see(created() + captured() + pivot() + completion())
        assert await recorder.status() == "completed"
        await recorder.see(stopped())
        assert await recorder.status() == "forward_recovery"
        if recorder.log is not None:
            row = await recorder.log.get_transaction(recorder.tid)
            assert row is not None
            assert (row.status, row.ended_at) == ("forward_recovery", None)

    async def test_the_stop_is_kept_and_no_participant_is_added(self, recorder: Recorder):  # noqa: F811
        await recorder.see(created() + captured() + pivot() + stopped() + stopped())
        status = await recorder.tracker.status(recorder.tid)
        assert status is not None
        assert list(status.stops) == ["stop-1"]
        assert status.stops["stop-1"]["reason"] == "manual_intervention"
        assert status.participants == ["orders", "payments"]
        assert (status.failure, status.ended_at) == (None, None)

    async def test_it_waits_for_a_person_in_a_saga_storage(self):
        storage = InMemorySagaStorage()
        run = Run(stopping())
        run.tracker = ChoreographyTracker(
            run.bus, choreography=ending(COMPLETIONS), storage=storage
        )
        assert await run.go() == "forward_recovery"
        record = await storage.load_saga_state("t-1")
        assert record is not None
        assert record["status"] == "forward_recovery"
        waiting = await storage.saga_attention_summary()
        assert [(w.saga_name, w.status, w.sagas) for w in waiting] == [
            ("choreography", "forward_recovery", 1)
        ]

    async def test_the_reports_count_it(self):
        log = InMemorySagaLogStore()
        await Run(stopping(), saga_log=log).go()
        _sagas, _steps, (record,) = await read_saga_log(log)
        assert record["context"]["status"] == "forward_recovery"

    @pytest.mark.parametrize("message", ["no carrier", ""])
    async def test_the_tracker_tells_its_listeners_a_person_is_needed(self, message):
        told: list[tuple[str, str]] = []

        class Recorded(SagaListener):
            async def on_saga_failed(self, saga_name, saga_id, ctx, error):
                told.append((ctx["status"], str(error)))

        tracker = ChoreographyTracker(Run(stopping()).bus, listeners=[Recorded()])
        ((event_type, data, source),) = stopped()
        for n, (kind, payload, by) in enumerate(
            [*created(), (event_type, {**data, "error_message": message}, source)]
        ):
            await tracker.observe(Event(kind, payload, saga_id="t-1", event_id=f"e-{n}", source=by))
        error = "RuntimeError: no carrier" if message else "RuntimeError"
        assert told == [
            (
                "forward_recovery",
                f"shipping stopped on payment.captured for forward recovery: {error}",
            )
        ]
