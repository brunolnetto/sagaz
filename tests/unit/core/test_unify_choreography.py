"""What ``unify`` copies of a 2.x participant's stops, settled actions and suspended
deadlines, and what a rerun does after 3.0 wrote (#701, docs/releases/migrating-to-3.0.md).

The 2.x side runs the 2.x SQLite participant state (tests/old_layout); the 3.0 side the
participant state on the SQLite saga log the copy wrote.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

import sagaz.choreography.state._log_stops as _stops
from sagaz import RecoveryAction
from sagaz.choreography import ChoreographyEngine, EventBus
from sagaz.choreography.events import RESUMED, Event
from sagaz.choreography.state import ParticipantState
from sagaz.choreography.state._base import Deadline
from sagaz.choreography.state._stop import Stop
from sagaz.choreography.state.saga_log import SagaLogParticipantState
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.interfaces import SagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore, SagaLogStore
from sagaz.core.storage.saga_log._migrate_choreo import OldStop
from sagaz.core.storage.saga_log.migrate import check, open_old_tables, read_old_tables, unify
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from tests.old_layout.participant_state_sqlite import SQLiteParticipantState
from tests.old_layout.tracker_records import save_statuses
from tests.unit.core.test_saga_log_migration import migrate
from tests.unit.core.test_saga_log_migration import old_db as old_db  # noqa: F401 - fixture
from tests.unit.test_choreography_compensation import Inventory, Orders
from tests.unit.test_choreography_operator_api import during
from tests.unit.test_choreography_resume_resolve import Desk, two_stops

MANUAL = RecoveryAction.MANUAL_INTERVENTION
LATER = timedelta(days=2)


async def stopped_in_2x(path: str) -> str:
    async with SQLiteSagaStorage(path) as storage:
        return await stopped_in_2x_with(SQLiteParticipantState(path), storage)


async def stopped_in_2x_with(state: ParticipantState, storage: SagaStorage) -> str:
    """t-1 under 2.x: invoicing stopped and was resumed, shipping is still stopped, and
    the orders deadline is suspended. Returns shipping's stop id."""
    async with Desk(two_stops(), state=state) as desk:
        await desk.begin()
        await desk.resume(desk.stop_notice("invoicing"), data_update={"fixed": True})
        stop_id = desk.stop_notice("shipping").event_id
        tracked = list(desk.tracker._memory.values())
    held = await state.deadline("orders", "t-1")
    assert held is not None
    assert held.suspended_at is not None
    await state.close()
    await save_statuses(storage, tracked)
    return stop_id


async def resumed_in_3_0(log: SagaLogStore, stop_id: str) -> tuple[Event, Stop, Deadline | None]:
    """A 3.0 operator resumes shipping's stop (skipping it); its fact, stop and deadline."""
    async with Desk(two_stops(), saga_log=log) as desk:
        state = desk.shop.orders._state
        assert state is not None
        # Not due while suspended, however late.
        assert await desk.engine.deadlines.expire(datetime.now(UTC) + LATER) == 0
        fact = await during(
            desk,
            desk.engine.resume(
                "t-1", stop_id, skip=True, emit=[("order.delayed", {})], resumed_by="ana", wait=5
            ),
        )
        await desk.relayed()
        (shipping,) = await state.stops("shipping", "t-1")
        return fact, shipping, await state.deadline("orders", "t-1")


def assert_resumed(fact: Event, shipping: Stop, deadline: Deadline | None) -> None:
    assert fact.event_type == RESUMED
    assert (shipping.open, shipping.answer) == (False, "resume")
    assert deadline is not None
    assert deadline.suspended_at is None


def unified(path: str) -> str:
    result = migrate(path)
    assert result.exit_code == 0, result.output
    assert "Checked: every item is in the unified saga log." in result.output
    return result.output


@pytest.fixture
def stopped_db(tmp_path):
    path = str(tmp_path / "sagaz.db")
    stop_id = asyncio.run(stopped_in_2x(path))
    return path, stop_id


class TestStops:
    def test_open_and_answered_stops_and_the_suspended_deadline_are_copied(self, stopped_db):
        path, stop_id = stopped_db
        output = unified(path)
        assert "stops: 2" in output
        assert "stop answers" not in output  # nothing kept

        async def read():
            async with SQLiteSagaLogStore(path) as log:
                state = SagaLogParticipantState(log)
                (invoicing,) = await state.stops("invoicing", "t-1")
                (shipping,) = await state.stops("shipping", "t-1")
                deadline = await state.deadline("orders", "t-1")
            return invoicing, shipping, deadline

        invoicing, shipping, deadline = asyncio.run(read())
        assert (invoicing.open, invoicing.answer) == (False, "resume")
        assert invoicing.answered_at is not None
        assert (shipping.stop_id, shipping.open, shipping.reason) == (
            stop_id,
            True,
            "manual_intervention",
        )
        assert shipping.event.event_type == "payment.captured"
        assert deadline is not None
        assert deadline.suspended_at is not None  # still held by shipping's stop

    def test_3_0_resumes_the_open_stop_and_the_deadline_runs_again(self, stopped_db):
        path, stop_id = stopped_db
        unified(path)

        async def resume():
            async with SQLiteSagaLogStore(path) as log:
                return await resumed_in_3_0(log, stop_id)

        assert_resumed(*asyncio.run(resume()))

    def test_a_stop_answered_again_is_refused(self, stopped_db):
        """The 2.x answer is the stop's claim: a second answer does not win it."""
        path, _ = stopped_db
        unified(path)

        async def answer():
            async with SQLiteSagaLogStore(path) as log:
                state = SagaLogParticipantState(log)
                (invoicing,) = await state.stops("invoicing", "t-1")
                return await state.answer_stop(
                    "invoicing", "t-1", invoicing.stop_id, "another-request", "resolve"
                )

        assert asyncio.run(answer()) is False

    def test_the_copied_activities_are_those_3_0_writes(self):
        """``unify`` builds a stop's activities itself (core does not import the
        choreography package): they match ``_log_stops``."""
        event = Event("payment.captured", {"amount": 10}, saga_id="t-1")
        stop = Stop("shipping", "s-1", event, "manual_intervention", 2, "ValueError", "down")
        row = {
            "tenant_id": "default",
            "participant": "shipping",
            "stop_id": "s-1",
            "correlation_id": "t-1",
            "event_id": event.event_id,
            "body": json.dumps(stop.to_record()),
            "answered_by": "r-1",
            "answer": "resolve",
            "answered_at": stop.stopped_at.isoformat(),
        }
        old = OldStop.of(row)
        assert old.activity(1) == _stops.stop_activity(stop, 1)
        answer = _stops.answer_activity("shipping", "t-1", "s-1", "r-1", "resolve")
        at = stop.stopped_at
        assert old.answer_activity("r-1", "resolve") == replace(answer, started_at=at, ended_at=at)


class TestSettled:
    def test_an_action_settled_under_2x_is_not_undone_again(self, old_db):  # noqa: F811
        """c-bad was compensated under 2.x: Inventory's action was returned and settled.
        A redelivery of its event to a 3.0 participant is a late action, not undone twice."""
        unified(old_db)

        async def redeliver():
            tables = await read_old_tables(f"sqlite://{old_db}")
            async with SQLiteSagaLogStore(old_db) as log:
                c_bad = {e.event_id: e for e in await log.events("c-bad")}
                (row,) = [
                    r
                    for r in tables["choreography_settled"]
                    if r["participant"] == "inventory" and r["event_id"] in c_bad
                ]
                state = SagaLogParticipantState(log)
                cause = c_bad[row["event_id"]]
                event = Event(cause.event_type, {}, saga_id="c-bad", event_id=cause.event_id)
                late = await state.record_action("inventory", event)
                again = await state.finish("inventory", "c-bad", compensated=True)
            return late, again

        assert asyncio.run(redeliver()) == (False, [])

    async def test_each_settled_row_is_claimed(self):
        log = InMemorySagaLogStore()
        tables = {
            "choreography_settled": [
                {"tenant_id": "acme", "participant": "inventory", "event_id": "e-1"}
            ]
        }
        report = await unify(InMemorySagaStorage(), log, tables)
        assert report.counts["settled"] == 1
        with tenant_scope("acme"):
            assert not await log.claim_delivery("inventory", "undo:e-1")
        with tenant_scope("default"):
            assert await log.claim_delivery("inventory", "undo:e-1")


class TestARerunAfter3Wrote:
    """``unify`` run again after 3.0 processes wrote keeps what they wrote."""

    def test_a_deadline_3_0_ended_is_not_put_back(self, old_db):  # noqa: F811
        unified(old_db)

        async def expire():
            async with SQLiteSagaLogStore(old_db) as log:
                engine = ChoreographyEngine(EventBus(), saga_log=log)
                engine.register(Orders(name="orders"))
                engine.register(Inventory())
                await engine.start()
                try:
                    assert await engine.deadlines.expire(datetime.now(UTC) + LATER) == 1
                    assert engine.relay is not None
                    await engine.relay.relay()
                finally:
                    await engine.stop()

        async def deadline():
            async with SQLiteSagaLogStore(old_db) as log:
                return await log.deadline("orders", "c-late")

        asyncio.run(expire())
        assert asyncio.run(deadline()) is None
        output = unified(old_db)  # the check passes: the part ended
        assert asyncio.run(deadline()) is None
        assert "left as they are" in output
        assert "deadlines: 1" in output.split("left as they are")[1]

    def test_a_stop_and_its_deadline_3_0_resumed_are_kept(self, stopped_db):
        path, stop_id = stopped_db
        unified(path)

        async def resume_in_3_0():
            async with SQLiteSagaLogStore(path) as log:
                state = SagaLogParticipantState(log)
                assert await state.answer_stop("shipping", "t-1", stop_id, "r-3", "resolve")
                assert await state.resume_deadline("orders", "t-1", datetime.now(UTC))

        async def read():
            async with SQLiteSagaLogStore(path) as log:
                state = SagaLogParticipantState(log)
                (shipping,) = await state.stops("shipping", "t-1")
                return shipping, await state.deadline("orders", "t-1")

        asyncio.run(resume_in_3_0())
        before = asyncio.run(read())
        output = unified(path)
        assert asyncio.run(read()) == before
        shipping, deadline = before
        assert (shipping.answered_by, shipping.answer) == ("r-3", "resolve")
        assert deadline is not None
        assert deadline.suspended_at is None
        assert "deadlines: 1" in output.split("left as they are")[1]

    async def test_a_marker_3_0_changed_is_kept_and_reported(self):
        log, storage = InMemorySagaLogStore(), InMemorySagaStorage()
        row = {
            "tenant_id": "default",
            "participant": "inventory",
            "correlation_id": "t-9",
            "state": "completed",
            "ended_at": None,
        }
        tables = {"choreography_transactions": [row]}
        await unify(storage, log, tables)
        state = SagaLogParticipantState(log)
        with tenant_scope("default"):
            await state.finish("inventory", "t-9", compensated=True)
        report = await unify(storage, log, tables)
        assert report.kept == {"markers": 1}
        with tenant_scope("default"):
            assert await state.ended("inventory", "t-9") == "compensated"
        assert await check(storage, log, open_old_tables("memory://")) == {}
