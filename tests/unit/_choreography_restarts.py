"""A choreography in several processes on one durable state (#909, ADR-045).

Each :class:`Process` opens its own state, tracker, engine and bus on the same database,
with participants of its own, as a restarted service or another replica does. The
scenarios run on SQLite (tests/unit/test_choreography_recovery_restarts.py) and PostgreSQL
(tests/integration/test_choreography_recovery_restarts_postgresql.py).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest

from sagaz import RecoveryAction
from sagaz.choreography import ChoreographyTracker, Event
from sagaz.choreography.events import PIVOTED, RECOVERY_REFUSED, RESUME, RESUMED
from sagaz.core.storage import create_storage_manager
from tests.unit._blueprint import ending
from tests.unit.test_choreography_recovery_handlers import COMPLETIONS, Shop
from tests.unit.test_choreography_resume_resolve import Desk
from tests.unit.test_choreography_stop_notice import stopping

MANUAL = RecoveryAction.MANUAL_INTERVENTION


@dataclass
class Database:
    """One database: how a process opens its state, and where its tracker saves."""

    open: Callable[[], Awaitable[tuple[dict[str, Any], Callable[[], Awaitable[None]]]]]
    tracker_url: str | None  # None: the tracker reads the unified log

    @asynccontextmanager
    async def process(
        self, shop: Shop, *, relays: bool = True, **engine: Any
    ) -> AsyncIterator[Process]:
        """A process on this database; with ``relays=False``, it leaves the outbox alone.

        Each process here has a bus of its own, where replicas share a broker. Two that
        relayed one unified log's outbox would split its events between their buses, out
        of order: one relay per outbox, as #920 documents.

        On a saga storage, only the relaying process's tracker saves there. Each tracker
        folds only its own bus's events, and two trackers that save one record lose each
        other's writes (docs/operations/choreography.md: fixed owners only), which made
        the replica scenarios time out (#1006). The other keeps its tracker in memory.
        """
        backend, close = await self.open()
        desk = Process(shop, **backend, **engine)
        if not relays:
            desk.engine.relay = None
        if self.tracker_url is None or not relays:
            async with desk:
                yield desk
        else:
            async with create_storage_manager(url=self.tracker_url) as manager:
                desk.tracker = ChoreographyTracker(
                    desk.bus, storage=manager.saga, choreography=ending(COMPLETIONS)
                )
                async with desk:
                    yield desk
        await close()


async def until(holds: Callable[[], Awaitable[bool]], *processes: Process) -> None:
    """Relay every process until *holds*.

    Replicas on one log each relay it: an event may go out on any of their buses, so a
    scenario waits for what must happen, not for one process to relay.
    """
    async with asyncio.timeout(10):
        while not await holds():
            for process in processes:
                await process.relayed()
            await asyncio.sleep(0.01)


class Process(Desk):
    async def stops(self) -> list[str]:
        return [s.stop_id for s in await self.state.stops("shipping", "t-1") if s.open]

    async def open_stop(self) -> str:
        (stop,) = await self.stops()
        return stop

    async def suspended(self, *others: Process) -> None:
        """Until the deadline's owner suspended it: the stop notice reached it."""

        async def held() -> bool:
            deadline = await self.state.deadline("orders", "t-1")
            return deadline is not None and deadline.suspended_at is not None

        await until(held, self, *others)

    async def stopped(self, *others: Process) -> None:
        async def stopped() -> bool:
            return bool(await self.stops())

        await until(stopped, self, *others)

    async def reaches(self, status: str, *others: Process) -> None:
        """Until a process's tracker says *status*: each sees only its own bus's events."""

        async def reached() -> bool:
            return any([await p.status() == status for p in (self, *others)])

        await until(reached, self, *others)

    async def operate(self, **asked: Any) -> Event:
        request = await self.engine.resume("t-1", await self.open_stop(), resumed_by="ana", **asked)
        await self.relayed()
        return request


def shop() -> Shop:
    """Shipping stops, unless it is told to use the backup carrier."""
    return Shop([MANUAL], needs_backup=True)


async def stopped(database: Database, **begin: Any) -> None:
    """A process that stops on ``t-1``, then goes away."""
    async with database.process(shop()) as first:
        await first.begin(**begin)
        assert await first.status() == "forward_recovery"
        if begin.get("deadline"):
            await first.suspended()


class RestartScenarios:
    """What holds whatever process receives the request."""

    async def test_a_stop_survives_a_restart_and_is_resumed(self, database):
        await stopped(database)
        ours = shop()
        async with database.process(ours) as second:
            assert await second.status() == "forward_recovery"
            await second.operate(data_update={"carrier": "backup"})
            assert await second.status() == "completed"
            (event,) = ours.shipped  # the event that failed, from the state
            assert (event.event_type, event.data["carrier"]) == ("payment.captured", "backup")

    @pytest.mark.parametrize("resolution", ["completed", "partially_committed"])
    async def test_a_stop_is_resolved_after_a_restart(self, database, resolution):
        await stopped(database)
        async with database.process(shop()) as second:
            await second.engine.resolve("t-1", resolution=resolution, resolved_by="ana")
            await second.relayed()
            assert await second.status() == resolution
            assert await second.expired() == 0  # its deadline went with it
        async with database.process(shop()) as third:
            assert await third.status() == resolution

    async def test_the_pivots_are_still_known(self, database):
        """The rerun in another process stops again after the pivot, and does not compensate."""
        await stopped(database)
        ours = shop()
        async with database.process(ours) as second:
            await second.operate(data_update={"carrier": "also down"})
            assert await second.status() == "forward_recovery"
            assert ours.undone == []
            assert second.of(PIVOTED) == []
            await second.operate(data_update={"carrier": "backup"})
            assert await second.status() == "completed"

    async def test_the_deadline_stays_suspended_until_the_answer(self, database):
        await stopped(database, deadline=60.0)
        async with database.process(stopping()) as second:
            assert await second.expired() == 0
            await second.operate(skip=True)  # nothing emitted: the transaction goes on
            assert await second.status() == "executing"
        async with database.process(stopping()) as third:
            assert await third.expired() == 1
            await third.relayed()
            assert await third.status() == "partially_committed"

    async def test_a_process_that_dies_after_the_claim_runs_it_on_redelivery(self, database):
        """Once the dead process's reservation of the request expired (#561)."""
        await stopped(database)
        async with database.process(shop(), delivery_lease=0.05) as second:

            async def die(saga: Any, event: Event) -> None:
                msg = "killed"
                raise RuntimeError(msg)

            second.engine._dispatcher.rerun = die  # type: ignore[method-assign]
            await second.operate(data_update={"carrier": "backup"})
            assert second.shop.shipped == []
            (request,) = second.of(RESUME)
        await asyncio.sleep(0.1)
        ours = shop()
        async with database.process(ours) as third:
            await third.bus.publish(request)
            await third.relayed()
            assert len(ours.shipped) == 1
            assert third.of(RECOVERY_REFUSED) == []
            assert await third.status() == "completed"


class ReplicaScenarios:
    async def test_a_replica_answers_the_stop_of_another(self, database):
        ours, theirs = shop(), shop()
        async with database.process(ours) as one, database.process(theirs, relays=False) as other:
            await one.begin()
            await one.stopped(other)
            await other.operate(data_update={"carrier": "backup"})
            await other.reaches("completed", one)
            # The failure and the rerun, each once, on whichever replica's bus carried it.
            assert len(ours.shipped) + len(theirs.shipped) == 2

    async def test_of_two_requests_on_two_replicas_one_wins(self, database):
        ours, theirs = shop(), shop()
        async with database.process(ours) as one, database.process(theirs, relays=False) as other:
            await one.begin()
            await one.stopped(other)
            stop = await one.open_stop()
            await asyncio.gather(
                *(
                    replica.engine.resume(
                        "t-1", stop, data_update={"carrier": "backup"}, resumed_by=by
                    )
                    for replica, by in ((one, "ana"), (other, "bob"))
                )
            )

            def answers() -> list[Event]:
                kinds = (RESUMED, RECOVERY_REFUSED)
                return [e for d in (one, other) for kind in kinds for e in d.of(kind)]

            async def both_answered() -> bool:
                return len({e.event_id for e in answers()}) >= 2

            await until(both_answered, one, other)
            await other.reaches("completed", one)
            facts = {e.event_id for e in answers() if e.event_type == RESUMED}
            refused = {e.event_id: e.data["reason"] for e in answers() if e.event_type != RESUMED}
            refused = sorted(refused.values())
            assert (len(facts), refused) == (1, ["already_answered"])
            assert len(ours.shipped) + len(theirs.shipped) == 2  # the failure and one rerun

    async def test_no_replica_expires_the_deadline_of_a_stop(self, database):
        async with database.process(shop()) as one, database.process(shop(), relays=False) as other:
            await one.begin(deadline=60.0)
            await one.stopped(other)
            await one.suspended(other)
            assert (await one.expired(), await other.expired()) == (0, 0)
