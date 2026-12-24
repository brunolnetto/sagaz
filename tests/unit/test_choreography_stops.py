"""Stops for forward recovery and the deadline suspension in the participant state (#665).

ADR-045, sections 4 and 5. The contract runs against every participant state: memory,
SQLite and the unified saga log (memory and SQLite here, PostgreSQL in
tests/integration/test_choreography_stops_postgresql.py).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import pytest

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, EventBus
from sagaz.choreography._pivot import fragile
from sagaz.choreography.state import InMemoryParticipantState, ParticipantState
from sagaz.choreography.state._base import require_recovery
from sagaz.choreography.state._stop import ANSWER_COMPENSATED, RESOLVE, RESUME, Stop
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.choreography.state.unified import UnifiedParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.saga_log import InMemorySagaLogStore, SagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import system_scope, tenant_scope
from tests.unit._redis_log import redis_log

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
LEASE = timedelta(seconds=30)


@pytest.fixture(params=["memory", "sqlite", "unified-memory", "unified-sqlite", "unified-redis"])
async def state(request, tmp_path):
    if request.param == "memory":
        yield InMemoryParticipantState()
        return
    if request.param == "sqlite":
        sqlite_state = SQLiteParticipantState(str(tmp_path / "state.db"))
        yield sqlite_state
        await sqlite_state.close()
        return
    if request.param == "unified-memory":
        yield UnifiedParticipantState(InMemorySagaLogStore())
        return
    if request.param == "unified-redis":
        async with redis_log() as log:
            yield UnifiedParticipantState(log)
        return
    async with SQLiteSagaLogStore(str(tmp_path / "log.db")) as log:
        yield UnifiedParticipantState(log)


def failed(saga_id: str = "t-1", event_id: str = "e-captured") -> Event:
    return Event(
        "payment.captured",
        {"amount": 10},
        saga_id=saga_id,
        event_id=event_id,
        created_at=NOW - timedelta(minutes=1),
    )


def stop(
    stop_id: str = "s-1",
    event: Event | None = None,
    participant: str = "shipping",
    at: datetime = NOW,
) -> Stop:
    return Stop(
        participant,
        stop_id,
        event or failed(),
        "manual_intervention",
        attempts=4,
        error_type="RuntimeError",
        error_message="no carrier",
        stopped_at=at,
    )


class TestStops:
    async def test_a_stop_is_kept_with_what_it_failed_on(self, state):
        kept = await state.record_stop(stop())
        assert kept.open
        assert (kept.participant, kept.stop_id, kept.correlation_id) == ("shipping", "s-1", "t-1")
        (read,) = await state.stops("shipping", "t-1")
        assert read == kept
        assert read.event == failed()
        assert (read.reason, read.attempts) == ("manual_intervention", 4)
        assert (read.error_type, read.error_message) == ("RuntimeError", "no carrier")
        assert read.stopped_at == NOW
        assert read.tenant_id == "default"
        assert await state.stops("billing", "t-1") == []
        assert await state.stops("shipping", "t-2") == []

    async def test_recording_a_failed_event_again_keeps_its_open_stop(self, state):
        """A redelivery of the failed event publishes the notice again, same stop_id."""
        first = await state.record_stop(stop("s-1"))
        assert await state.record_stop(stop("s-2")) == first
        assert await state.record_stop(stop("s-1")) == first
        assert [s.stop_id for s in await state.stops("shipping", "t-1")] == ["s-1"]

    async def test_the_same_event_stops_again_once_its_stop_was_answered(self, state):
        """A resumed handler that fails again stops under a new stop_id."""
        await state.record_stop(stop("s-1"))
        assert await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        again = await state.record_stop(stop("s-2", at=NOW + timedelta(seconds=1)))
        assert (again.stop_id, again.open) == ("s-2", True)
        stops = await state.stops("shipping", "t-1")
        assert [(s.stop_id, s.open) for s in stops] == [("s-1", False), ("s-2", True)]
        assert await state.record_stop(stop("s-1")) == stops[0]  # its id: as stored

    async def test_one_answer_wins_and_its_redelivery_wins_again(self, state):
        await state.record_stop(stop())
        assert await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        assert not await state.answer_stop("shipping", "t-1", "s-1", "r-2", RESOLVE)
        assert await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        (answered,) = await state.stops("shipping", "t-1")
        assert (answered.answered_by, answered.answer, answered.open) == ("r-1", RESUME, False)
        assert answered.answered_at is not None

    async def test_concurrent_answers_let_exactly_one_win(self, state):
        await state.record_stop(stop())
        kinds = [RESUME, RESOLVE, ANSWER_COMPENSATED] * 3
        won = await asyncio.gather(
            *(
                state.answer_stop("shipping", "t-1", "s-1", f"r-{i}", kind)
                for i, kind in enumerate(kinds)
            )
        )
        assert won.count(True) == 1
        (answered,) = await state.stops("shipping", "t-1")
        winner = won.index(True)
        assert (answered.answered_by, answered.answer) == (f"r-{winner}", kinds[winner])

    async def test_an_unknown_stop_is_not_won(self, state):
        assert not await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        await state.record_stop(stop())
        assert not await state.answer_stop("billing", "t-1", "s-1", "r-1", RESUME)
        assert not await state.answer_stop("shipping", "t-2", "s-1", "r-1", RESUME)

    async def test_an_answer_is_one_of_the_three_kinds(self, state):
        await state.record_stop(stop())
        with pytest.raises(ValueError, match="answered by one of"):
            await state.answer_stop("shipping", "t-1", "s-1", "r-1", "skip")

    async def test_each_stop_is_answered_alone(self, state):
        """A resume answers one stop; two stops of one transaction are separate."""
        await state.record_stop(stop("s-1"))
        await state.record_stop(stop("s-2", failed(event_id="e-other"), at=NOW + LEASE))
        assert await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        assert await state.answer_stop("shipping", "t-1", "s-2", "r-2", RESOLVE)
        stops = await state.stops("shipping", "t-1")
        assert [(s.stop_id, s.answered_by) for s in stops] == [("s-1", "r-1"), ("s-2", "r-2")]

    async def test_finishing_the_transaction_leaves_its_stops(self, state):
        """forget() (a completion) and a compensation keep an open stop (ADR-045, 5)."""
        await state.record_stop(stop())
        await state.finish("shipping", "t-1", compensated=False)
        await state.finish("shipping", "t-1", compensated=True)
        assert [s.open for s in await state.stops("shipping", "t-1")] == [True]
        assert await state.answer_stop("shipping", "t-1", "s-1", "c-1", ANSWER_COMPENSATED)

    async def test_pruning_leaves_open_stops(self, state):
        await state.record_stop(stop("s-1", at=NOW - timedelta(days=30)))
        await state.record_stop(stop("s-2", failed(event_id="e-2"), at=NOW - timedelta(days=30)))
        await state.answer_stop("shipping", "t-1", "s-2", "r-1", RESUME)
        await state.prune(timedelta(0))
        kept = await state.stops("shipping", "t-1")
        assert "s-1" in [s.stop_id for s in kept if s.open]

    async def test_tenants_keep_their_own_stops(self, state):
        with tenant_scope("acme"):
            await state.record_stop(stop())
        with tenant_scope("globex"):
            assert await state.stops("shipping", "t-1") == []
            assert not await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        with tenant_scope("acme"):
            (kept,) = await state.stops("shipping", "t-1")
            assert kept.tenant_id == "acme"
            assert await state.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)


class TestDeadlineSuspension:
    async def test_a_suspended_deadline_is_not_claimed(self, state):
        await state.set_deadline("orders", "t-1", NOW)
        assert await state.suspend_deadline("orders", "t-1", NOW - timedelta(seconds=10))
        later = NOW + timedelta(hours=1)
        with system_scope():
            assert await state.claim_due_deadlines({"orders"}, later, LEASE) == []
        assert not await state.claim_deadline("orders", "t-1", later, LEASE)
        found = await state.deadline("orders", "t-1")
        if found is not None:  # a state that keeps event-time deadlines reads it back
            assert found.suspended_at == NOW - timedelta(seconds=10)

    async def test_a_resumed_deadline_falls_due_after_the_remaining_budget(self, state):
        """Due at NOW, suspended 10s before it, resumed an hour later: due 10s after that."""
        await state.set_deadline("orders", "t-1", NOW)
        await state.suspend_deadline("orders", "t-1", NOW - timedelta(seconds=10))
        resumed_at = NOW + timedelta(hours=1)
        moved = await state.resume_deadline("orders", "t-1", resumed_at)
        assert moved is not None
        assert moved.due_at == resumed_at + timedelta(seconds=10)
        assert moved.suspended_at is None
        with system_scope():
            assert await state.claim_due_deadlines({"orders"}, moved.due_at - LEASE, LEASE) == []
            (due,) = await state.claim_due_deadlines({"orders"}, moved.due_at, LEASE)
        assert (due.correlation_id, due.due_at) == ("t-1", moved.due_at)

    async def test_an_event_time_deadline_moves_on_both_axes(self, state):
        event_due = NOW - timedelta(seconds=5)
        await state.set_deadline("orders", "t-1", NOW, event_due)
        await state.suspend_deadline("orders", "t-1", NOW - timedelta(seconds=30))
        moved = await state.resume_deadline("orders", "t-1", NOW + timedelta(seconds=30))
        assert moved is not None
        assert moved.due_at == NOW + timedelta(seconds=60)
        assert moved.event_due_at == event_due + timedelta(seconds=60)

    async def test_the_first_suspension_is_kept(self, state):
        """A second stop of the transaction does not shorten the budget."""
        await state.set_deadline("orders", "t-1", NOW)
        assert await state.suspend_deadline("orders", "t-1", NOW - timedelta(seconds=10))
        assert not await state.suspend_deadline("orders", "t-1", NOW)
        moved = await state.resume_deadline("orders", "t-1", NOW)
        assert moved is not None
        assert moved.due_at == NOW + timedelta(seconds=10)
        assert await state.resume_deadline("orders", "t-1", NOW) is None  # not suspended

    async def test_a_clock_that_went_back_never_brings_it_earlier(self, state):
        await state.set_deadline("orders", "t-1", NOW)
        await state.suspend_deadline("orders", "t-1", NOW)
        moved = await state.resume_deadline("orders", "t-1", NOW - timedelta(seconds=5))
        assert moved is not None
        assert moved.due_at == NOW

    async def test_no_deadline_nothing_to_suspend(self, state):
        assert not await state.suspend_deadline("orders", "t-1", NOW)
        assert await state.resume_deadline("orders", "t-1", NOW) is None

    async def test_a_new_deadline_is_not_suspended(self, state):
        await state.set_deadline("orders", "t-1", NOW)
        await state.suspend_deadline("orders", "t-1", NOW)
        await state.set_deadline("orders", "t-1", NOW)
        with system_scope():
            assert len(await state.claim_due_deadlines({"orders"}, NOW, LEASE)) == 1

    async def test_a_finished_transaction_drops_its_suspended_deadline(self, state):
        await state.set_deadline("orders", "t-1", NOW)
        await state.suspend_deadline("orders", "t-1", NOW)
        await state.finish("orders", "t-1", compensated=False)
        assert await state.resume_deadline("orders", "t-1", NOW) is None


class Bare(ParticipantState):
    """A state written before #665: none of the stop operations."""

    async def record_action(self, participant, event):
        return False

    async def finish(self, participant, correlation_id, *, compensated):
        return []

    async def was_compensated(self, participant, correlation_id):
        return False

    async def first_delivery(self, participant, event_id):
        return True

    async def set_deadline(self, participant, correlation_id, due_at, event_due_at=None):
        return None

    async def claim_due_deadlines(self, participants, now, lease, limit=100):
        return []


class TestCapability:
    async def test_every_shipped_state_keeps_stops(self, state):
        assert state.keeps_stops()
        require_recovery(state, "shipping")

    async def test_a_state_without_stops_refuses_recovery_handlers(self):
        bare = Bare()
        assert not bare.keeps_stops()
        with pytest.raises(SagaDefinitionError, match="shipping has a forward recovery handler"):
            require_recovery(bare, "shipping")
        with pytest.raises(NotImplementedError):
            await bare.record_stop(stop())
        assert await bare.stops("shipping", "t-1") == []
        assert not await bare.answer_stop("shipping", "t-1", "s-1", "r-1", RESUME)
        assert not await bare.suspend_deadline("orders", "t-1", NOW)
        assert await bare.resume_deadline("orders", "t-1", NOW) is None

    def test_a_state_with_only_some_of_them_refuses_too(self):
        class Half(Bare):
            async def record_stop(self, stop):
                return stop

        assert not Half().keeps_stops()

    def test_a_unified_state_needs_a_log_that_keeps_them(self):
        class OldLog(InMemorySagaLogStore):
            claim_activity = SagaLogStore.claim_activity  # the default: a store before #665

        assert UnifiedParticipantState(InMemorySagaLogStore()).keeps_stops()
        old = UnifiedParticipantState(OldLog())
        assert not old.keeps_stops()
        with pytest.raises(SagaDefinitionError):
            require_recovery(old, "shipping")


class TestFragile:
    def test_a_recovery_handler_in_memory_is_warned_about(self):
        saga = ChoreographedSaga(name="shipping")
        assert fragile(saga, durable=False) is None
        saga._recovers["payment.captured"] = object()
        why = fragile(saga, durable=False)
        assert why is not None
        assert "forward recovery handler" in why
        assert fragile(saga, durable=True) is None

    async def test_the_engine_warns_on_start(self, caplog):
        saga = ChoreographedSaga(name="shipping")
        saga._recovers["payment.captured"] = object()
        engine = ChoreographyEngine(EventBus())
        engine.register(saga)
        with caplog.at_level(logging.WARNING, logger="sagaz.choreography"):
            await engine.start()
        await engine.stop()
        assert any("forward recovery handler" in r.getMessage() for r in caplog.records)
