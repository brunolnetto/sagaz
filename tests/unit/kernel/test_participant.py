"""The choreography participant's kernel: what the corpus does not pin down (#1122).

The flows are in ``tests/conformance/participant/``; here, that the kernel names what 3.x
names, and the inputs it refuses or ignores.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

import sagaz.choreography._control as control
import sagaz.choreography._deadlines as deadlines
import sagaz.choreography._joins as joins
import sagaz.choreography._lateness as lateness
import sagaz.choreography._tombstone as tombstone
import sagaz.choreography.events as events
from sagaz import kernel as k
from sagaz.kernel._participant import _names as names

T0 = datetime(2027, 1, 1, tzinfo=UTC)
RETRY = k.RetryPlan(2, timedelta(seconds=1), timedelta(seconds=10))
PLAN = k.ParticipantPlan("payments", handlers=(k.HandlerPlan("order.created", 3, RETRY),))


def _order(event_id: str = "e-1", saga_id: str = "tx-1", tenant: str = "default") -> k.Envelope:
    return k.Envelope(event_id, "order.created", saga_id, T0, tenant_id=tenant)


def _fold(
    plan: k.ParticipantPlan, *inputs: tuple[int, k.KernelEvent]
) -> list[k.ParticipantTransition]:
    state, out = k.empty_participation(), []
    for seconds, event in inputs:
        state, commands = k.participant_step(plan, state, event, T0 + timedelta(seconds=seconds))
        out.append((state, commands))
    return out


def test_the_kernel_names_what_3x_names():
    assert names.COMPENSATE == events.COMPENSATE
    assert names.COMPENSATED == events.COMPENSATED
    assert names.PIVOTED == events.PIVOTED
    assert names.STOPPED == events.STOPPED
    assert (names.RESUME, names.RESOLVE) == (events.RESUME, events.RESOLVE)
    assert (names.RESUMED, names.RESOLVED) == (events.RESUMED, events.RESOLVED)
    assert names.RECOVERY_REFUSED == events.RECOVERY_REFUSED
    assert frozenset(control.ACTED) == names.ACTED
    assert names.LATE == "late"
    assert names.AFTER_COMPENSATION == tombstone.AFTER_COMPENSATION
    assert names.AFTER_COMPLETION == tombstone.AFTER_COMPLETION
    assert names.LATE_EVENT == lateness.LATE_EVENT
    assert names.DEADLINE_EXCEEDED == deadlines.DEADLINE_EXCEEDED
    assert names.JOIN_INCOMPLETE == joins.JOIN_INCOMPLETE


async def _never(events: object) -> None:  # pragma: no cover - a join that is not run
    raise AssertionError(events)


def test_a_join_s_action_has_3x_s_id():
    key = joins.join_key({"a", "b"})
    plan = k.ParticipantPlan(
        "f",
        handlers=(k.HandlerPlan("a", 1, RETRY), k.HandlerPlan("b", 1, RETRY)),
        joins=(k.JoinPlan(key, ("a", "b")),),
    )
    first = k.Envelope("e-a", "a", "tx-1", T0, {"x": 1})
    second = k.Envelope("e-b", "b", "tx-1", T0, {"y": 2})
    _, (state, _) = _fold(plan, (0, k.Delivered(first)), (1, k.Delivered(second)))
    from sagaz.kernel._participant._joins import joined
    from sagaz.kernel._participant._ptx import PTx

    ours = joined(PTx(plan, state, T0), key, second)
    theirs = joins.joined(
        joins.Join(frozenset({"a", "b"}), handler=_never),
        events.Event("b", {"y": 2}, event_id="e-b", saga_id="tx-1"),
        {"a": events.Event("a", {"x": 1}), "b": events.Event("b", {"y": 2})},
    )
    assert ours.event_id == theirs.event_id
    assert {key: dict(value) for key, value in ours.data.items()} == theirs.data


def test_now_may_not_go_back_nor_be_naive():
    ((state, _),) = _fold(PLAN, (5, k.Delivered(_order())))
    with pytest.raises(ValueError, match="before the last one"):
        k.participant_step(PLAN, state, k.Recovered(), T0)
    with pytest.raises(ValueError, match="naive"):
        k.participant_step(PLAN, state, k.Recovered(), datetime(2027, 1, 2))  # noqa: DTZ001 - the naive instant the kernel refuses


def test_a_second_begin_and_another_transaction_s_event_change_nothing():
    begin = k.Begin("tx-1", "order.created")
    (state, _), (again, commands), (other, more) = _fold(
        PLAN, (0, begin), (1, begin), (2, k.Delivered(_order("e-9", "tx-2")))
    )
    assert again.actions == state.actions
    assert other.deliveries == {}
    for write in (commands[0], more[0]):
        assert set(write.log_write) == {"events"}  # the journal row alone
    assert commands[1:] == ()
    assert more[1:] == ()


def test_a_stale_emit_publishes_nothing():
    _, (_, commands) = _fold(
        PLAN, (0, k.Delivered(_order())), (1, k.Emitted("e-1", 7, "payment.done"))
    )
    assert "publish" not in commands[0].log_write


def test_ids_are_derived_per_tenant():
    ((_, commands),) = _fold(PLAN, (0, k.Delivered(_order(tenant="acme"))))
    journal = commands[0].log_write["events"][0]
    assert journal["event_id"] == k.derive_id("tx-1", "payments@acme", 0)
