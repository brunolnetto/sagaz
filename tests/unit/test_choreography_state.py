"""Choreography participant state (#448): in memory and on the saga log (3.0)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sagaz.choreography import COMPENSATE, ChoreographyEngine, Event, EventBus
from sagaz.choreography.state import (
    InMemoryParticipantState,
    SagaLogParticipantState,
    create_participant_state,
)
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.tenant import system_scope, tenant_scope
from tests.unit._log_state import sqlite_log_state
from tests.unit.test_choreography_compensation import Inventory


@pytest.fixture(params=["memory", "log-sqlite"])
async def state(request, tmp_path):
    if request.param == "memory":
        yield InMemoryParticipantState()
        return
    sqlite_state = sqlite_log_state(str(tmp_path / "state.db"))
    yield sqlite_state
    await sqlite_state.close()


MINUTE = timedelta(seconds=60)


def created(saga_id: str, order_id: str = "o-1") -> Event:
    return Event("order.created", {"order_id": order_id}, saga_id=saga_id)


class TestContract:
    async def test_actions_come_back_oldest_first_once(self, state):
        first, second = created("t-1", "a"), created("t-1", "b")
        for event in (first, second, first):
            await state.record_action("inventory", event)
        await state.record_action("inventory", Event("x"))  # no transaction: ignored
        done = await state.finish("inventory", "t-1", compensated=True)
        assert [e.event_id for e in done] == [first.event_id, second.event_id]
        assert done[0] == first
        assert await state.finish("inventory", "t-1", compensated=True) == []

    async def test_finished_transactions_record_nothing(self, state):
        await state.finish("inventory", "t-1", compensated=False)
        await state.record_action("inventory", created("t-1"))
        assert await state.finish("inventory", "t-1", compensated=True) == []

    async def test_compensated_wins_over_completed(self, state):
        assert not await state.was_compensated("inventory", "t-1")
        await state.finish("inventory", "t-1", compensated=True)
        await state.finish("inventory", "t-1", compensated=False)
        assert await state.was_compensated("inventory", "t-1")
        assert not await state.was_compensated("payments", "t-1")

    async def test_ended_tells_completed_from_compensated(self, state):
        """#816: the completion tombstone is the end of the transaction, kept since #448."""
        assert await state.ended("inventory", "t-1") is None
        await state.finish("inventory", "t-1", compensated=False)
        assert await state.ended("inventory", "t-1") == "completed"
        assert not await state.was_compensated("inventory", "t-1")
        await state.finish("inventory", "t-1", compensated=True)
        assert await state.ended("inventory", "t-1") == "compensated"
        assert await state.ended("payments", "t-1") is None
        with tenant_scope("globex"):
            assert await state.ended("inventory", "t-1") is None

    async def test_deliveries_are_claimed_once_per_participant(self, state):
        assert await state.first_delivery("inventory", "e-1")
        assert not await state.first_delivery("inventory", "e-1")
        assert await state.first_delivery("payments", "e-1")

    async def test_tenants_are_separate(self, state):
        with tenant_scope("acme"):
            await state.record_action("inventory", created("t-1"))
            await state.finish("inventory", "t-2", compensated=True)
            assert await state.first_delivery("inventory", "e-1")
        with tenant_scope("globex"):
            assert await state.finish("inventory", "t-1", compensated=True) == []
            assert not await state.was_compensated("inventory", "t-2")
            assert await state.first_delivery("inventory", "e-1")
        with tenant_scope("acme"):
            assert len(await state.finish("inventory", "t-1", compensated=True)) == 1

    async def test_event_time_deadlines_are_kept_and_claimed_once(self, state):
        """#749: the event-time deadline comes back; a claim holds against the watcher."""
        now = datetime.now(UTC).replace(microsecond=0)
        due, event_due = now + timedelta(seconds=40), now + timedelta(seconds=30)
        lease = timedelta(seconds=60)
        with tenant_scope("acme"):
            await state.set_deadline("orders", "t-1", due, event_due)
            await state.set_deadline("orders", "t-2", due)  # processing time
            found = await state.deadline("orders", "t-1")
            assert (found.due_at, found.event_due_at, found.claimed_until) == (due, event_due, None)
            assert (await state.deadline("orders", "t-2")).event_due_at is None
            assert await state.deadline("payments", "t-1") is None
            assert await state.claim_deadline("orders", "t-1", now, lease)
            assert not await state.claim_deadline("orders", "t-1", now, lease)  # held
            assert not await state.claim_deadline("orders", "t-9", now, lease)  # none
        with tenant_scope("globex"):
            assert await state.deadline("orders", "t-1") is None
        with system_scope():  # the claim holds against the watcher too, until it expires
            assert [
                d.correlation_id for d in await state.claim_due_deadlines({"orders"}, due, lease)
            ] == ["t-2"]
            (retried,) = await state.claim_due_deadlines(
                {"orders"}, now + lease + timedelta(seconds=1), lease
            )
        assert (retried.correlation_id, retried.event_due_at) == ("t-1", event_due)
        with tenant_scope("acme"):
            await state.finish("orders", "t-1", compensated=True)
            assert await state.deadline("orders", "t-1") is None

    async def test_prune_keeps_how_transactions_ended(self, state):
        """Memory is bounded; the saga log deletes deliveries only, never the history (#696)."""
        await state.record_action("inventory", created("t-1"))
        await state.finish("inventory", "t-1", compensated=True)
        await state.prune(timedelta(seconds=-1))
        assert await state.was_compensated("inventory", "t-1")
        assert await state.finish("inventory", "t-1", compensated=True) == []  # undone once


@pytest.fixture(params=["log-memory", "log-sqlite"])
async def log_state(request, tmp_path):
    if request.param == "log-memory":
        yield SagaLogParticipantState(InMemorySagaLogStore())
        return
    sqlite_state = sqlite_log_state(str(tmp_path / "state.db"))
    yield sqlite_state
    await sqlite_state.close()


class TestSagaLogRetention:
    """``SagaLogParticipantState.prune`` deletes old finished deliveries (#696)."""

    async def test_a_delivery_is_handled_again_once_pruned(self, log_state):
        await log_state.claim_delivery("inventory", "e-1", MINUTE)
        await log_state.finish_delivery("inventory", "e-1")
        assert await log_state.first_delivery("payments", "e-1")
        assert await log_state.prune(timedelta(hours=1)) == 0  # handled since the cutoff
        assert not await log_state.claim_delivery("inventory", "e-1", MINUTE)
        assert await log_state.prune(timedelta(seconds=-1), "inventory") == 1
        assert await log_state.claim_delivery("inventory", "e-1", MINUTE)  # gone
        assert not await log_state.first_delivery("payments", "e-1")  # not that participant
        assert await log_state.prune(timedelta(seconds=-1)) == 1  # every participant
        assert await log_state.first_delivery("payments", "e-1")

    async def test_an_in_flight_reservation_survives_a_prune(self, log_state):
        assert await log_state.claim_delivery("inventory", "e-1", MINUTE)
        assert await log_state.prune(timedelta(seconds=-1)) == 0
        assert not await log_state.claim_delivery("inventory", "e-1", MINUTE)  # still held

    async def test_prune_keeps_the_history(self, log_state):
        await log_state.record_action("inventory", created("t-1"))
        await log_state.finish("inventory", "t-1", compensated=True)
        assert await log_state.prune(timedelta(seconds=-1)) == 0  # the finish claim stays
        assert len(await log_state.actions("inventory", "t-1")) == 1
        assert len(await log_state.log.activities("t-1")) == 2  # the action and the marker

    async def test_prune_stays_in_the_tenant(self, log_state):
        with tenant_scope("acme"):
            assert await log_state.first_delivery("inventory", "e-1")
        assert await log_state.prune(timedelta(seconds=-1)) == 0
        with tenant_scope("acme"):
            assert not await log_state.first_delivery("inventory", "e-1")
            assert await log_state.prune(timedelta(seconds=-1)) == 1


class TestFactory:
    def test_urls(self, tmp_path):
        assert isinstance(create_participant_state("memory://"), InMemoryParticipantState)
        with pytest.raises(ValueError, match="Unsupported"):
            create_participant_state("mongodb://x")

    @pytest.mark.parametrize("url", ["sqlite://s.db", "postgresql://u@h/db"])
    def test_a_classic_state_url_points_at_the_saga_log(self, url):
        """3.0 removed the SQLite and PostgreSQL participant states."""
        with pytest.raises(ValueError, match="saga_log=.*migrating-to-3.0"):
            create_participant_state(url)
        with pytest.raises(ValueError, match="removed in 3.0"):
            ChoreographyEngine(EventBus(), state=url)


async def run_inventory(url: str, *events: Event) -> Inventory:
    """One 'process': a fresh engine and participant on the shared saga log."""
    bus = EventBus()
    engine = ChoreographyEngine(bus, saga_log=url)
    inventory = Inventory()
    engine.register(inventory)
    await engine.start()
    for event in events:
        await bus.publish(event)
    await engine.relay.relay()
    await engine.stop()  # closes the log it built from the URL
    return inventory


class TestAcrossProcesses:
    async def test_a_restarted_participant_compensates_earlier_actions(self, tmp_path):
        url = f"sqlite://{tmp_path / 'log.db'}"
        order = created("t-1")
        before = await run_inventory(url, order)
        assert before.reserved == ["o-1"]

        after = await run_inventory(url, Event(COMPENSATE, saga_id="t-1"))
        assert after.released == ["o-1"]

    async def test_a_redelivery_after_restart_is_not_handled_again(self, tmp_path):
        url = f"sqlite://{tmp_path / 'log.db'}"
        order = created("t-1")
        await run_inventory(url, order)
        again = await run_inventory(url, order)
        assert again.reserved == []

    async def test_a_late_event_after_restart_still_hits_the_tombstone(self, tmp_path):
        url = f"sqlite://{tmp_path / 'log.db'}"
        await run_inventory(url, Event(COMPENSATE, saga_id="t-1"))
        late = await run_inventory(url, created("t-1"))
        assert late.reserved == []

    async def test_without_durable_state_a_restart_forgets(self):
        bus = EventBus()
        first, second = ChoreographyEngine(bus), ChoreographyEngine(EventBus())
        inventory = Inventory()
        first.register(inventory)
        await bus.publish(created("t-1"))
        replacement = Inventory()
        second.register(replacement)
        await second._bus.publish(Event(COMPENSATE, saga_id="t-1"))
        assert replacement.released == []  # the documented limitation
