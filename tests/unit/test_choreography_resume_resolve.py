"""Resuming and resolving a stopped choreography: requests, facts, refusals (#907, ADR-045).

An operator publishes a request; the stopped participant claims the stop in its state, and
only the winner is carried out. On the memory and SQLite states and the unified log
(PostgreSQL: tests/integration/test_choreography_resume_postgresql.py). The transitions are
in test_choreography_lifecycle_transitions.py.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import sagaz.choreography._lateness as _lateness
from sagaz import RecoveryAction
from sagaz.choreography import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    STOPPED,
    ChoreographedSaga,
    Choreography,
    ChoreographyTracker,
    Event,
    Role,
)
from sagaz.choreography._shared_deadline import SharedDeadline
from sagaz.choreography.events import (
    RECOVERY_REFUSED,
    RESOLVE,
    RESOLVED,
    RESUME,
    RESUMED,
    EventBus,
)
from sagaz.choreography.state._stop import Stop
from sagaz.core.listeners import SagaListener
from sagaz.core.storage.saga_log import STATUS_CHANGED
from tests.unit.test_choreography_recovery_handlers import Shop, outcomes
from tests.unit.test_choreography_stop_notice import Open, backend, stopping  # noqa: F401

MANUAL = RecoveryAction.MANUAL_INTERVENTION


class Desk(Open):
    """A running engine with a stopped transaction, and an operator who answers it."""

    def stop_notice(self, participant: str = "shipping") -> Event:
        return [e for e in self.of(STOPPED) if e.data["participant"] == participant][-1]

    def request(self, event_type: str, data: dict[str, Any]) -> Event:
        notice = self.of(STOPPED)[-1]
        return Event(event_type, data, source="ops").caused_by(notice)

    def resume_request(self, notice: Event | None = None, **data: Any) -> Event:
        notice = notice or self.stop_notice()
        given = {"participant": notice.data["participant"], "stop_id": notice.event_id}
        return self.request(RESUME, {**given, "resumed_by": "ana", "note": "fixed", **data})

    def resolve_request(self, resolution: str = "completed", **data: Any) -> Event:
        return self.request(RESOLVE, {"resolution": resolution, "resolved_by": "ana", **data})

    async def resume(self, notice: Event | None = None, **data: Any) -> Event:
        request = self.resume_request(notice, **data)
        await self.publish(request)
        return request

    async def resolve(self, resolution: str = "completed", **data: Any) -> Event:
        request = self.resolve_request(resolution, **data)
        await self.publish(request)
        return request

    def refusals(self) -> list[str]:
        return [e.data["reason"] for e in self.of(RECOVERY_REFUSED)]


class TestResume:
    async def test_the_handler_runs_again_with_the_data_given(self, backend):  # noqa: F811
        shop = Shop([MANUAL], needs_backup=True)
        async with Desk(shop, **backend) as desk:
            await desk.begin()
            counted = outcomes()
            request = await desk.resume(data_update={"carrier": "backup"})
            (fact,) = desk.of(RESUMED)
            stop = desk.stop_notice()
            assert fact.data.pop("suspended_seconds") >= 0
            assert fact.data == {
                "participant": "shipping",
                "stop_id": stop.event_id,
                "request_id": request.event_id,
                "failed_event_type": "payment.captured",
                "resumed_by": "ana",
                "note": "fixed",
                "data_update": {"carrier": "backup"},
                "skipped": False,
            }
            assert fact.causation_id == request.event_id
            assert [e.data for e in shop.shipped] == [
                {"amount": 10},
                {"amount": 10, "carrier": "backup"},
            ]
            assert await desk.status() == "completed"
            (shipped,) = desk.of("order.shipped")
            assert shipped.causation_id == stop.causation_id  # the event that had failed
            assert desk.refusals() == []
            assert counted() == {"handled": 1}

    async def test_it_may_stop_again_and_keeps_the_data_given(self, backend):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            first = desk.stop_notice()
            await desk.resume(data_update={"a": 1})
            second = desk.stop_notice()
            assert second.event_id != first.event_id
            assert await desk.status() == "forward_recovery"
            await desk.resume(data_update={"b": 2})
            assert desk.shop.shipped[-1].data == {"amount": 10, "a": 1, "b": 2}
            kept = await desk.state.stops("shipping", "t-1")
            assert [s.open for s in kept] == [False, False, True]
            assert len(desk.shop.asked) == 3  # the recovery handler is asked each time

    async def test_after_a_completion_it_runs_and_completes(self, backend):  # noqa: F811
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin()
            (failed,) = desk.of("payment.captured")
            other = Event("order.shipped", {}, source="billing").caused_by(failed)
            await desk.publish(other)
            assert await desk.status() == "forward_recovery"
            await desk.resume()
            assert len(desk.shop.shipped) == 2
            assert await desk.status() == "completed"

    async def test_a_rerun_that_fails_after_a_completion_stops_again(self, backend):  # noqa: F811
        """The completion made the participant forget the pivot's notice: it still stops."""
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            (failed,) = desk.of("payment.captured")
            await desk.publish(Event("order.shipped", {}, source="billing").caused_by(failed))
            await desk.resume()
            assert desk.of(COMPENSATE) == []
            assert len(desk.of(STOPPED)) == 2
            assert await desk.status() == "forward_recovery"

    async def test_another_participants_stop_is_left_alone(self, backend):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            await desk.resume(participant="invoicing")
            assert (desk.of(RESUMED), desk.refusals()) == ([], [])

    async def test_under_the_name_it_had_before_a_rename(self):
        shop = stopping()
        async with Desk(shop) as desk:
            await desk.begin()
            shop.shipping.name, shop.shipping.formerly = "dispatch", ("shipping",)
            shop.failures = 1
            await desk.resume()
            (fact,) = desk.of(RESUMED)
            assert fact.data["participant"] == "dispatch"
            assert await desk.status() == "completed"


class TestSkip:
    async def test_what_is_given_goes_out_in_its_place(self, backend):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            emit = [{"event_type": "order.shipped", "data": {"by": "hand"}}]
            await desk.resume(skip=True, emit=emit)
            assert len(desk.shop.shipped) == 1  # the handler did not run
            (fact,) = desk.of(RESUMED)
            assert fact.data["skipped"] is True
            (shipped,) = desk.of("order.shipped")
            assert shipped.data == {"by": "hand"}
            assert shipped.causation_id == desk.stop_notice().causation_id
            assert shipped.source == "shipping"
            assert await desk.status() == "completed"

    async def test_no_action_and_no_pivot(self, backend):  # noqa: F811
        shop = stopping()
        shop.shipping._pivots.add("payment.captured")
        async with Desk(shop, **backend) as desk:
            await desk.begin()
            await desk.resume(skip=True, emit=[{"event_type": "order.delayed"}])
            done = await desk.state.actions("shipping", "t-1")
            assert "payment.captured" not in [a.event_type for a in done]
            assert [n.data["participant"] for n in desk.of(PIVOTED)] == ["payments"]
            assert await desk.status() == "executing"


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
            handles={"payment.captured": {"order.shipped"}}, compensates={"payment.captured"}
        ),
    },
)


class TestRefusals:
    @pytest.mark.parametrize(
        "data",
        [
            {"data_update": "carrier"},
            {"skip": "yes"},
            {"skip": True, "data_update": {"a": 1}},
            {"emit": [{"event_type": "order.shipped"}]},
            {"skip": True, "emit": "order.shipped"},
            {"skip": True, "emit": ["order.shipped"]},
            {"skip": True, "emit": [{"data": {}}]},
            {"skip": True, "emit": [{"event_type": "order.shipped", "data": 1}]},
        ],
        ids=lambda d: "-".join(d),
    )
    async def test_an_invalid_resume_runs_nothing(self, backend, data):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            await desk.resume(**data)
            assert desk.refusals() == ["invalid_request"]
            assert len(desk.shop.shipped) == 1
            assert await desk.status() == "forward_recovery"  # and it can still be resumed
            await desk.resume()
            assert len(desk.of(RESUMED)) == 1

    async def test_an_event_its_role_does_not_declare(self):
        async with Desk(stopping(), choreography=CHECKOUT) as desk:
            await desk.begin()
            await desk.resume(skip=True, emit=[{"event_type": "order.lost"}])
            assert desk.refusals() == ["invalid_request"]
            await desk.resume(skip=True, emit=[{"event_type": "order.shipped"}])
            assert await desk.status() == "completed"

    async def test_an_event_its_emits_does_not_declare(self):
        shop = stopping()
        shop.shipping._emits["payment.captured"] = frozenset({"order.shipped"})
        async with Desk(shop) as desk:
            await desk.begin()
            await desk.resume(skip=True, emit=[{"event_type": "order.lost"}])
            assert desk.refusals() == ["invalid_request"]

    async def test_a_stop_it_does_not_have(self, backend):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            await desk.resume(stop_id="nope")
            (refusal,) = desk.of(RECOVERY_REFUSED)
            assert (refusal.data["reason"], refusal.data["stop_id"]) == ("unknown_stop", "nope")

    async def test_a_stop_answered_already(self, backend):  # noqa: F811
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin()
            first = desk.stop_notice()
            await desk.resume()
            await desk.resume(first)
            await desk.resolve()
            assert desk.refusals() == ["already_answered", "already_answered"]
            assert len(desk.shop.shipped) == 2

    async def test_a_compensated_transaction(self, backend):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            await desk.publish(desk.request(COMPENSATE, {"participant": "ops", "reason": "x"}))
            (stop,) = await desk.state.stops("shipping", "t-1")
            assert stop.answer == "compensated"
            await desk.resume()
            await desk.resolve()
            assert desk.refusals() == ["compensated", "compensated"]
            assert len(desk.shop.shipped) == 1
            assert await desk.status() == "partially_committed"

    async def test_an_unknown_resolution(self, backend):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            await desk.resolve("cancelled")
            assert desk.refusals() == ["invalid_request"]
            assert await desk.status() == "forward_recovery"


class TestResolve:
    @pytest.mark.parametrize("resolution", ["completed", "partially_committed"])
    async def test_it_ends_the_transaction_without_running_anything(self, backend, resolution):  # noqa: F811
        async with Desk(stopping(), **backend) as desk:
            await desk.begin()
            request = await desk.resolve(resolution, note="paid by hand", replayed_as="t-2")
            (fact,) = desk.of(RESOLVED)
            assert fact.data == {
                "participant": "shipping",
                "stop_id": desk.stop_notice().event_id,
                "request_id": request.event_id,
                "resolution": resolution,
                "resolved_by": "ana",
                "note": "paid by hand",
                "replayed_as": "t-2",
            }
            assert await desk.status() == resolution
            assert len(desk.shop.shipped) == 1
            assert (desk.of(COMPENSATE), desk.shop.undone) == ([], [])
            for saga in desk.shop.participants:  # every participant ended its part
                assert await saga._state.ended(saga.name, "t-1") == "completed"
            assert await desk.shop.orders._state.deadline("orders", "t-1") is None
            assert await desk.expired() == 0
            status = await desk.tracker.status("t-1")
            assert status is not None
            assert status.ended_at == fact.created_at.isoformat()

    async def test_a_later_event_is_refused_as_after_a_completion(self):
        async with Desk(stopping()) as desk:
            await desk.begin()
            await desk.resolve()
            (failed,) = desk.of("payment.captured")
            again = replace(failed, event_id="again")
            await desk.publish(again)
            assert len(desk.shop.shipped) == 1

    async def test_every_open_stop_is_answered_one_fact_each(self, backend):  # noqa: F811
        async with Desk(two_stops(), **backend) as desk:
            await desk.begin()
            assert len(desk.of(STOPPED)) == 2
            await desk.resume(desk.stop_notice("invoicing"), data_update={"fixed": True})
            assert await desk.status() == "forward_recovery"  # shipping still waits
            await desk.resolve("partially_committed")
            (fact,) = desk.of(RESOLVED)
            assert fact.data["participant"] == "shipping"
            # invoicing has no open stop any more, and says so.
            assert desk.refusals() == ["already_answered"]
            assert await desk.status() == "partially_committed"

    async def test_without_a_stop_there_nothing_is_said(self, backend):  # noqa: F811
        async with Desk(Shop(), **backend) as desk:
            desk.shop.failures = 0
            await desk.begin()
            (first,) = desk.of("order.created")
            await desk.publish(
                Event(RESOLVE, {"resolution": "completed"}, source="ops").caused_by(first)
            )
            assert (desk.of(RESOLVED), desk.refusals()) == ([], [])

    async def test_requests_without_a_transaction_are_ignored(self):
        desk = Desk(stopping())
        dispatch = desk.engine._dispatcher.dispatch
        await dispatch(desk.shop.shipping, Event(RESOLVE, {"resolution": "completed"}))
        await dispatch(desk.shop.shipping, Event(RESUMED, {}))
        await dispatch(desk.shop.shipping, Event(RESOLVED, {}))
        await dispatch(desk.shop.shipping, Event(RECOVERY_REFUSED, {}))
        assert desk.bus.published == []


def two_stops() -> Shop:
    """``invoicing`` handles the captured payment too, and stops unless it is ``fixed``."""
    shop = stopping()

    async def invoice(event: Event, me: ChoreographedSaga) -> None:
        if not event.data.get("fixed"):
            msg = "no tax number"
            raise ValueError(msg)
        await me.emit("invoice.sent")

    async def ask(event: Event, error: Exception, me: ChoreographedSaga) -> RecoveryAction:
        return MANUAL

    invoicing = ChoreographedSaga(name="invoicing").on("payment.captured", invoice, recover=ask)
    shop.participants.append(invoicing)
    return shop


class TestOneWins:
    async def test_concurrent_resumes_and_a_resolution(self, backend):  # noqa: F811
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin()
            requests = [desk.resume_request() for _ in range(3)] + [desk.resolve_request()]
            shipping, dispatch = desk.shop.shipping, desk.engine._dispatcher.dispatch
            await asyncio.gather(*(dispatch(shipping, request) for request in requests))
            await desk.relayed()
            facts = desk.of(RESUMED) + desk.of(RESOLVED)
            assert len(facts) == 1
            assert desk.refusals() == ["already_answered"] * 3
            assert len(desk.shop.shipped) == (2 if desk.of(RESUMED) else 1)
            (stop,) = await desk.state.stops("shipping", "t-1")
            assert stop.answered_by == facts[0].data["request_id"]

    async def test_the_winning_request_redelivered_runs_once_more(self, backend):  # noqa: F811
        """A crash after the claim: the redelivery wins again; another request does not."""
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin()
            request = desk.resume_request()
            (stop,) = await desk.state.stops("shipping", "t-1")
            fact = desk.request(RESUMED, {"stop_id": stop.stop_id, "participant": "shipping"})
            await desk.state.publish_answer(
                stop, request.event_id, "resume", fact, desk.bus.publish
            )
            await desk.publish(desk.resume_request())
            assert len(desk.shop.shipped) == 1  # the other one runs nothing
            await desk.publish(request)
            assert len(desk.shop.shipped) == 2
            assert desk.refusals() == ["already_answered"]
            assert await desk.status() == "completed"


class TestTheDeadline:
    async def test_it_resumes_with_the_budget_it_had(self, backend, monkeypatch):  # noqa: F811
        async with Desk(two_stops(), **backend) as desk:
            await desk.begin()
            state = desk.shop.orders._state
            before = await state.deadline("orders", "t-1")
            assert before is not None
            assert before.suspended_at is not None
            later = before.suspended_at + timedelta(minutes=30)
            monkeypatch.setattr(_lateness, "utcnow", lambda: later)
            await desk.resume(desk.stop_notice("invoicing"), data_update={"fixed": True})
            held = await state.deadline("orders", "t-1")
            assert held is not None
            assert held.suspended_at is not None  # shipping is still stopped
            desk.shop.failures = 1
            emitted = desk.shop.shipping._handlers["payment.captured"]
            assert emitted is not None
            await desk.resume(
                desk.stop_notice("shipping"), skip=True, emit=[{"event_type": "order.delayed"}]
            )
            after = await state.deadline("orders", "t-1")
            assert after is not None
            assert after.suspended_at is None
            assert abs(after.due_at - before.due_at - timedelta(minutes=30)) < timedelta(
                milliseconds=1
            )
            assert await desk.engine.deadlines.expire(before.due_at + timedelta(minutes=1)) == 0
            assert await desk.engine.deadlines.expire(after.due_at) == 1

    async def test_an_answer_that_overtook_its_stop_does_not_leave_it_suspended(self, backend):  # noqa: F811
        async with Desk(Shop([RecoveryAction.SKIP]), **backend) as desk:
            await desk.begin()
            (failed,) = desk.of("payment.captured")
            orders, dispatch = desk.shop.orders, desk.engine._dispatcher.dispatch
            fact = Event(RESUMED, {"stop_id": "s-1"}, source="shipping").caused_by(failed)
            notice = Event(STOPPED, {}, event_id="s-1", source="shipping").caused_by(failed)
            await dispatch(orders, fact)
            await dispatch(orders, notice)
            deadline = await orders._state.deadline("orders", "t-1")
            assert deadline is not None
            assert deadline.suspended_at is None

    async def test_what_the_rerun_emits_carries_the_deadline_moved(self, backend, monkeypatch):  # noqa: F811
        due = datetime.now(UTC) + timedelta(minutes=1)
        shared = SharedDeadline("orders", due, due + timedelta(seconds=5))
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin(None)
            (stop,) = await desk.state.stops("shipping", "t-1")
            event = replace(stop.event, deadline=shared, event_id="e-late")
            kept = Stop("shipping", "s-late", event, "manual_intervention")
            await desk.state.record_stop(kept)
            later = kept.stopped_at + timedelta(hours=1)
            monkeypatch.setattr(_lateness, "utcnow", lambda: later)
            request = desk.resume_request()
            request.data["stop_id"] = "s-late"
            await desk.publish(request)
            carried = desk.of("order.shipped")[-1].deadline
            assert carried is not None
            assert carried.event_due_at == due + timedelta(hours=1)
            assert carried.due_at == due + timedelta(hours=1, seconds=5)


class TestACompensation:
    async def test_a_rerun_that_completes_after_it_is_undone(self, backend):  # noqa: F811
        """The resume won its claim, then a compensation came while the handler ran (#676)."""
        shop = Shop([MANUAL])
        async with Desk(shop, **backend) as desk:
            await desk.begin()
            request = desk.request(COMPENSATE, {"participant": "ops", "reason": "changed mind"})
            dispatch, ship = desk.engine._dispatcher.dispatch, shop.ship

            async def overtaken(event: Event) -> None:
                await dispatch(shop.shipping, request)
                await ship(event, shop.shipping)

            shop.shipping._handlers["payment.captured"] = overtaken
            await desk.resume()
            assert shop.undone.count("ship") == 1
            late = [e for e in desk.of(COMPENSATED) if e.data.get("late")]
            assert [e.data["undone"] for e in late] == [["payment.captured"]]


class TestWhoIsTold:
    async def test_the_listeners_of_the_tracker(self):
        told: list[tuple[str, str]] = []

        class Recorded(SagaListener):
            async def on_saga_failed(self, saga_name, saga_id, ctx, error):
                told.append((ctx["status"], str(error)))

            async def on_saga_complete(self, saga_name, saga_id, ctx):
                told.append((ctx["status"], ""))

        tracker = ChoreographyTracker(EventBus(), listeners=[Recorded()])

        async def see(tid: str, *facts: tuple[str, dict[str, Any]]) -> None:
            for n, (kind, data) in enumerate(facts):
                await tracker.observe(
                    Event(kind, data, saga_id=tid, event_id=f"{tid}-{n}", source="shipping")
                )

        stop = (STOPPED, {"stop_id": "s", "participant": "shipping", "failed_event_type": "x"})
        named = {"stop_id": "s", "resolution": "partially_committed", "resolved_by": "ana"}
        await see("a", stop, (RESOLVED, {**named, "note": "paid by hand"}))
        await see("b", stop, (RESOLVED, {"stop_id": "s", "resolution": "partially_committed"}))
        await see("c", stop, (RESOLVED, {"stop_id": "s", "resolution": "completed"}))
        assert [t for t in told if t[0] != "forward_recovery"] == [
            (
                "partially_committed",
                "resolved as partially_committed by ana: paid by hand",
            ),
            ("partially_committed", "resolved as partially_committed by a person"),
            ("completed", ""),
        ]

    async def test_the_log_tells_the_whole_story(self, backend):  # noqa: F811
        if "saga_log" not in backend:
            pytest.skip("the log's entries")
        async with Desk(Shop([MANUAL]), **backend) as desk:
            await desk.begin()
            await desk.resume()
            await desk.relayed()
            entries = await backend["saga_log"].events("t-1")
            changes = [e.payload["status"] for e in entries if e.event_type == STATUS_CHANGED]
            assert changes[0] == "forward_recovery"
            assert changes[-1] == "completed"
            recovery = [e.event_type for e in entries if e.is_recovery_event]
            assert recovery == [STOPPED, RESUME, RESUMED]


def test_the_lease_of_a_resume_covers_the_longest_recovery():
    shop = two_stops()
    desk = Desk(shop, default_timeout=10.0)
    lease = desk.engine._dispatcher._lease
    request = Event(RESUME, {}, saga_id="t-1")
    event = Event("payment.captured", {}, saga_id="t-1")
    assert lease(shop.shipping, request) == lease(shop.shipping, event)
    assert lease(shop.orders, request) == lease(shop.orders, event)
    fixed = Desk(stopping(), delivery_lease=7.0)
    assert fixed.engine._dispatcher._lease(fixed.shop.shipping, request) == timedelta(seconds=7)
