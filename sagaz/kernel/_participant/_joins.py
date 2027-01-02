"""A participant that waits for several events of one transaction: a join (#629, 3.x's).

Each event of a join's set is a contribution, delivered as a handler run of its own
(``on_step_enter``, ``on_step_success``). It is recorded; the first one opens the join's
window, when it has one (``window:<key>``, on the participant's deadline policy). The
contribution that completes the set runs the join's handler, with its own attempts; when
it returns, the join is done (the window with it) and its action, an event of the join's
key whose data maps each event type to its event's data, is recorded for compensation.
A contribution after the join fired changes nothing. A window that ends first asks for
compensation with ``reason="join incomplete"``.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from uuid import UUID

from sagaz.kernel._commands import Notify
from sagaz.kernel._lateness import event_due
from sagaz.kernel._participant import _handler
from sagaz.kernel._participant._names import COMPENSATE, JOIN_INCOMPLETE
from sagaz.kernel._participant._ptx import PTx
from sagaz.kernel._participant._values import Delivery, Envelope, JoinPlan


def joins_of(tx: PTx, event_type: str) -> tuple[JoinPlan, ...]:
    return tuple(join for join in tx.plan.joins if event_type in join.event_types)


def _got(tx: PTx, key: str) -> dict[str, Envelope]:
    """The join's contributions by event type, the last of each type winning (as 3.x's)."""
    return {e.event_type: e for e in tx.state.joins.get(key, ())}


def contribute(tx: PTx, envelope: Envelope, joins: tuple[JoinPlan, ...]) -> None:
    """Record *envelope* for its join; run the join's handler if it completes the set now."""
    join = joins[0]  # an event type feeds one join at most
    event_id = envelope.event_id
    tx.emit(Notify("on_step_enter", event_id))
    complete = False
    if join.key not in tx.state.fired:
        kept = tx.state.joins.get(join.key, ())
        if all(e.event_id != event_id for e in kept):
            tx.set(joins={**tx.state.joins, join.key: (*kept, envelope)})
            tx.add("contributions", {"join": join.key, "event_id": event_id})
        got = _got(tx, join.key)
        if (
            len(got) == 1
            and join.within is not None
            and f"window:{join.key}" not in tx.state.timers
        ):
            _open_window(tx, join, envelope)
        complete = set(join.event_types) <= got.keys()
    if complete:
        tx.put(event_id, Delivery(envelope, join=join.key))
        _handler.run_attempt(tx, event_id)
        return
    tx.emit(Notify("on_step_success", event_id))
    _handler.close(tx, envelope, _handler.HANDLED)


def _open_window(tx: PTx, join: JoinPlan, first: Envelope) -> None:
    within = join.within
    if within is None:  # pragma: no cover - checked by the caller
        return
    if tx.plan.deadline_axis == "event":
        due_at, event_due_at = event_due(
            first.created_at, within.total_seconds(), tx.plan.allowed_lateness
        )
    else:
        due_at, event_due_at = tx.now + within, None
    window = {
        "join": join.key,
        "due_at": due_at.isoformat(),
        "event_due_at": None if event_due_at is None else event_due_at.isoformat(),
    }
    tx.add("windows", window)
    tx.schedule(f"window:{join.key}", due_at)


def joined(tx: PTx, key: str, completing: Envelope) -> Envelope:
    """The action the join's handler took: what its compensation receives (3.x's id)."""
    got = _got(tx, key)
    digest = hashlib.sha256(f"{completing.saga_id}\0{key}".encode()).hexdigest()
    return Envelope(
        str(UUID(digest[:32])),
        key,
        completing.saga_id,
        tx.now,
        {kind: got[kind].data for kind in sorted(got)},
        completing.tenant_id,
        causation_id=completing.event_id,
        source=completing.source,
    )


def fired(tx: PTx, delivery: Delivery) -> None:
    """The join's handler returned: the join is done, and its action recorded."""
    key = delivery.join
    if key is None:  # pragma: no cover - callers check
        return
    tx.set(fired=tx.state.fired | {key})
    tx.cancel_timer(f"window:{key}")
    tx.add("joins_done", key)
    spec = tx.handler(key)
    if spec is not None and spec.compensation is not None:
        action = joined(tx, key, delivery.envelope)
        if tx.record_action(action):
            from sagaz.kernel._participant._undo import undo_late

            undo_late(tx, action)


def window_over(tx: PTx, key: str, due_at: datetime) -> None:
    """The window of *key*, due at *due_at*, ended before the join fired: compensate."""
    if key in tx.state.fired:
        return
    event_due_at = due_at - tx.plan.allowed_lateness if tx.plan.deadline_axis == "event" else None
    data = {"participant": tx.plan.participant, "reason": JOIN_INCOMPLETE, "join": key}
    tx.publish(tx.envelope(COMPENSATE, {**data, **deadline_fields(due_at, event_due_at)}, None))


def deadline_fields(due_at: datetime, event_due_at: datetime | None) -> dict[str, str]:
    """A deadline as 3.x's ``choreography.compensate`` names it (``compensation_request``)."""
    if event_due_at is None:
        return {"deadline": due_at.isoformat()}
    return {
        "deadline": event_due_at.isoformat(),
        "deadline_axis": "event",
        "allowed_lateness_until": due_at.isoformat(),
    }
