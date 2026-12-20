"""``engine.resume()`` and ``engine.resolve()``: the operator API (#908, ADR-045 §3).

On the memory and SQLite states and the unified log. What the participant does with a
request is in test_choreography_resume_resolve.py; the CLI is in
cli/test_cli_choreography_recovery.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import pytest

from sagaz import RecoveryAction
from sagaz.choreography import ChoreographyEngine, EventBus
from sagaz.choreography.events import (
    COMPENSATE,
    RECOVERY_REFUSED,
    RESOLVE,
    RESOLVED,
    RESUME,
    RESUMED,
    STOPPED,
    Event,
)
from sagaz.core.storage.saga_log import NotAwaitingRecoveryError
from sagaz.core.tenant import tenant_scope
from tests.unit.test_choreography_recovery_handlers import Shop
from tests.unit.test_choreography_resume_resolve import Desk, two_stops
from tests.unit.test_choreography_stop_notice import backend, stopping  # noqa: F401

MANUAL = RecoveryAction.MANUAL_INTERVENTION


async def during(desk: Desk, asked: Coroutine[Any, Any, Event]) -> Event:
    """The result of *asked*, with the outbox relayed while it waits."""
    task = asyncio.ensure_future(asked)
    while not task.done():
        await desk.relayed()
        await asyncio.sleep(0)
    return await task


def stop_id(desk: Desk) -> str:
    return desk.stop_notice().event_id


class TestResume:
    async def test_it_returns_the_fact_and_the_transaction_completes(self, backend):  # noqa: F811
        async with Desk(Shop([MANUAL], needs_backup=True), **backend) as desk:
            await desk.begin()
            fact = await during(
                desk,
                desk.engine.resume(
                    "t-1",
                    stop_id(desk),
                    data_update={"carrier": "backup"},
                    resumed_by="ana",
                    note="carrier down",
                    wait=5,
                ),
            )
            (request,) = desk.of(RESUME)
            assert (fact.event_type, fact.data["request_id"]) == (RESUMED, request.event_id)
            assert (fact.data["resumed_by"], fact.data["note"]) == ("ana", "carrier down")
            assert request.causation_id == stop_id(desk)
            await desk.relayed()
            assert await desk.status() == "completed"

    async def test_without_wait_it_returns_the_request(self, backend):  # noqa: F811
        async with Desk(Shop([MANUAL], needs_backup=True), **backend) as desk:
            await desk.begin()
            request = await desk.engine.resume(
                "t-1", stop_id(desk), data_update={"carrier": "backup"}, resumed_by="ana"
            )
            assert request.event_type == RESUME
            await desk.relayed()
            assert await desk.status() == "completed"

    async def test_skip_publishes_the_events_given(self, backend):  # noqa: F811
        shop = stopping()
        async with Desk(shop, **backend) as desk:
            await desk.begin()
            fact = await during(
                desk,
                desk.engine.resume(
                    "t-1",
                    stop_id(desk),
                    skip=True,
                    emit=[("order.shipped", {"by": "hand"})],
                    resumed_by="ana",
                    wait=5,
                ),
            )
            assert fact.data["skipped"] is True
            await desk.relayed()
            assert [e.data for e in desk.of("order.shipped")] == [{"by": "hand"}]
            assert len(shop.shipped) == 1
            assert await desk.status() == "completed"

    async def test_an_answered_stop_is_refused(self, backend):  # noqa: F811
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin()
            stop = stop_id(desk)
            await during(desk, desk.engine.resume("t-1", stop, resumed_by="ana", wait=5))
            with pytest.raises(NotAwaitingRecoveryError, match=rf"shipping.*already_.*{stop}"):
                await during(desk, desk.engine.resume("t-1", stop, resumed_by="bob", wait=5))

    async def test_an_unknown_stop_has_no_answer(self):
        async with Desk(stopping()) as desk:
            await desk.begin()
            with pytest.raises(TimeoutError, match=r"no participant answered.*no such stop"):
                await desk.engine.resume("t-1", "nope", resumed_by="ana", wait=0.05)
            assert desk.of(RECOVERY_REFUSED) == []

    async def test_nothing_stays_subscribed(self):
        async with Desk(stopping()) as desk:
            await desk.begin()
            before = desk.bus.handler_count(RESUMED)
            await desk.engine.resume("t-1", stop_id(desk), skip=True, resumed_by="ana", wait=5)
            with pytest.raises(NotAwaitingRecoveryError):
                await desk.engine.resume("t-1", stop_id(desk), resumed_by="ana", wait=5)
            assert desk.bus.handler_count(RESUMED) == before

    @pytest.mark.parametrize(
        ("given", "said"),
        [
            ({"skip": True, "data_update": {"a": 1}}, "data_update is for a handler"),
            ({"emit": [("x", {})]}, "emit goes with skip=True"),
            ({"skip": True, "emit": [("", {})]}, "event type of emit"),
            ({"resumed_by": ""}, "resumed_by"),
            ({"stop_id": ""}, "stop_id"),
            ({"correlation_id": ""}, "correlation_id"),
            ({"wait": 0}, "wait"),
        ],
    )
    async def test_what_cannot_be_carried_out_is_not_published(self, given, said):
        bus = EventBus()
        asked = {"correlation_id": "t-1", "stop_id": "s-1", "resumed_by": "ana", **given}
        with pytest.raises(ValueError, match=said):
            await ChoreographyEngine(bus).resume(**asked)
        assert bus.published == []


class TestResolve:
    @pytest.mark.parametrize("resolution", ["completed", "partially_committed"])
    async def test_it_ends_the_transaction(self, backend, resolution):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            fact = await during(
                desk,
                desk.engine.resolve(
                    "t-1", resolution=resolution, resolved_by="ana", replayed_as="t-2", wait=5
                ),
            )
            assert fact.event_type == RESOLVED
            assert (fact.data["resolution"], fact.data["replayed_as"]) == (resolution, "t-2")
            await desk.relayed()
            assert await desk.status() == resolution

    async def test_every_open_stop_is_answered(self, backend):  # noqa: F811
        async with Desk(two_stops(), **backend) as desk:
            await desk.begin()
            assert len(desk.of(STOPPED)) == 2
            await during(
                desk,
                desk.engine.resolve("t-1", resolution="completed", resolved_by="ana", wait=5),
            )
            await desk.relayed()
            assert len(desk.of(RESOLVED)) == 2
            assert await desk.status() == "completed"

    async def test_a_refusal_waits_for_another_participant(self):
        """One participant's stops were answered, another's is open: it is resolved."""
        async with Desk(two_stops()) as desk:
            await desk.begin()
            first = desk.of(STOPPED)[0]
            await desk.engine.resume("t-1", first.event_id, skip=True, resumed_by="ana", wait=5)
            fact = await desk.engine.resolve(
                "t-1", resolution="completed", resolved_by="ana", wait=5
            )
            assert fact.event_type == RESOLVED
            assert fact.data["stop_id"] != first.event_id

    async def test_a_transaction_already_resolved_is_refused(self):
        async with Desk(stopping()) as desk:
            await desk.begin()
            asked = {"resolution": "completed", "resolved_by": "ana", "wait": 0.05}
            await desk.engine.resolve("t-1", **asked)
            with pytest.raises(NotAwaitingRecoveryError, match="already_answered"):
                await desk.engine.resolve("t-1", **asked)

    async def test_an_unknown_resolution(self):
        with pytest.raises(ValueError, match="resolution"):
            await ChoreographyEngine(EventBus()).resolve(
                "t-1", resolution="compensated", resolved_by="ana"
            )


class TestTheRequest:
    async def test_the_tenant_is_the_one_given_or_the_ambient_one(self):
        engine = ChoreographyEngine(EventBus())
        given = await engine.resume("t-1", "s-1", resumed_by="ana", tenant="acme")
        with tenant_scope("other"):
            ambient = await engine.resolve("t-1", resolution="completed", resolved_by="ana")
        assert (given.tenant_id, ambient.tenant_id) == ("acme", "other")

    async def test_an_unowned_request_does_not_start_the_transaction(self):
        """A tracker that sees only the request has no start event nor initiator (#748)."""
        from sagaz.choreography._causal import entry, start_event

        for kind in (COMPENSATE, RESUME, RESOLVE):
            assert start_event([entry(Event(kind, {}, saga_id="t-1"))]) is None

    async def test_it_is_on_the_unified_log(self):
        from sagaz.core.storage.saga_log import InMemorySagaLogStore

        log = InMemorySagaLogStore()
        async with Desk(stopping(), saga_log=log) as desk:
            await desk.begin()
            await during(
                desk,
                desk.engine.resolve("t-1", resolution="completed", resolved_by="ana", wait=5),
            )
            await desk.relayed()
            assert RESOLVE in [e.event_type for e in await log.events("t-1")]
            assert (await log.get_transaction("t-1")).status == "completed"
