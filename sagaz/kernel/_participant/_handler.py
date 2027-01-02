"""A participant's handler at work: attempts, retries, timeouts, emits and its end.

As 3.x's ``Dispatcher._handle`` and ``sagaz.choreography._handling``: ``on_step_enter``,
then ``attempts`` runs at most, each under a ``timeout:<event_id>:<attempt>`` timer, with a
``retry:<event_id>:<attempt>`` wait between them. An event the handler publishes records
its action first, once (a handler with a compensation) and, for a pivot, announces it
first (#571). When it returns, a pivot that published nothing is announced and the action
recorded. When its last attempt fails, forward recovery decides after a pivot
(``sagaz.kernel._participant._recovery``); otherwise a handler covered by
``when="started"`` is recorded, and the participant asks for compensation. A completion
or an emit of an attempt that no longer runs is stale: it changes nothing.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

from sagaz.kernel._commands import Notify
from sagaz.kernel._participant._events import (
    CancelHandler,
    Emitted,
    HandlerFailed,
    HandlerSucceeded,
    Observe,
    RunHandler,
)
from sagaz.kernel._participant._names import COMPENSATE, LATE, PIVOTED
from sagaz.kernel._participant._ptx import PTx
from sagaz.kernel._participant._values import Delivery, Envelope, HandlerPlan
from sagaz.kernel._retry import wait
from sagaz.kernel._values import Failure

HANDLED, RECOVERED, FAILED = "handled", "recovered", "failed"


def start(tx: PTx, envelope: Envelope, *, resumed: bool = False, first: int = 0) -> None:
    """Run *envelope*'s handler: ``on_step_enter``, then its first attempt, number *first*.

    A resumed run (#907) numbers its attempts after those of the run that stopped, so a
    late outcome of those is stale.
    """
    delivery = Delivery(envelope, attempt=first, base=first, resumed=resumed)
    tx.put(envelope.event_id, delivery)
    tx.emit(Notify("on_step_enter", envelope.event_id))
    run_attempt(tx, envelope.event_id)


def spec_of(tx: PTx, delivery: Delivery) -> HandlerPlan:
    spec = tx.handler(delivery.envelope.event_type)
    if spec is None:  # pragma: no cover - a delivery starts only for a handled type
        msg = f"no handler for {delivery.envelope.event_type!r}"
        raise KeyError(msg)
    return spec


def run_attempt(tx: PTx, event_id: str) -> None:
    """Run the delivery's current attempt, under its timeout timer."""
    delivery = tx.put(event_id, replace(_get(tx, event_id), status="running", started_at=tx.now))
    tx.emit(RunHandler(event_id, delivery.attempt))
    timeout = spec_of(tx, delivery).timeout
    if timeout is not None:
        tx.schedule(f"timeout:{event_id}:{delivery.attempt}", tx.now + timeout)


def _get(tx: PTx, event_id: str) -> Delivery:
    found = tx.delivery(event_id)
    if found is None:  # pragma: no cover - callers check
        raise KeyError(event_id)
    return found


def running(tx: PTx, event_id: str, attempt: int, *, asking: bool = False) -> Delivery | None:
    """The delivery if its attempt *attempt* runs now (or asks, with *asking*); else stale."""
    found = tx.delivery(event_id)
    statuses = ("running", "asking") if asking else ("running",)
    if found is None or found.attempt != attempt or found.status not in statuses:
        return None
    return found


# -- what a running handler publishes --------------------------------------------------


def announce(tx: PTx, delivery: Delivery) -> Delivery:
    """Publish the pivot notice of *delivery* once, if it is a pivot and is done (#571).

    A pivot without a compensation that completes after its participant compensated is
    undone late: that is, reported kept (#676).
    """
    spec = spec_of(tx, delivery)
    if delivery.announced or not (spec.pivot or delivery.pivoted):
        return delivery
    cause = delivery.envelope
    data = {
        "participant": tx.plan.participant,
        "pivot_event_type": cause.event_type,
        "pivot_event_id": cause.event_id,
    }
    tx.publish(tx.envelope(PIVOTED, data, cause))
    delivery = tx.put(cause.event_id, replace(delivery, announced=True))
    if spec.compensation is None and tx.state.ended == "compensated":
        _undo_late(tx, cause)
    return delivery


def record(tx: PTx, delivery: Delivery) -> Delivery:
    """Record *delivery*'s action once, if its handler has a compensation (#676)."""
    if delivery.recorded or spec_of(tx, delivery).compensation is None:
        return delivery
    delivery = tx.put(delivery.envelope.event_id, replace(delivery, recorded=True))
    if tx.record_action(delivery.current):
        _undo_late(tx, delivery.current)
    return delivery


def _undo_late(tx: PTx, action: Envelope) -> None:
    from sagaz.kernel._participant._undo import undo_late

    undo_late(tx, action)


def on_emitted(tx: PTx, event: Emitted) -> None:
    """The handler publishes an event, caused by the one it handles (``emit()``).

    From a recovery handler (the delivery asks), nothing is recorded nor announced (#665).
    """
    delivery = running(tx, event.event_id, event.attempt, asking=True)
    if delivery is None:
        return
    if delivery.status == "running":
        delivery = record(tx, announce(tx, delivery))
    tx.publish(tx.envelope(event.event_type, dict(event.data), delivery.current))


# -- the outcome of an attempt ---------------------------------------------------------


def on_succeeded(tx: PTx, event: HandlerSucceeded) -> None:
    delivery = running(tx, event.event_id, event.attempt)
    if delivery is None:
        return
    tx.cancel_timer(f"timeout:{event.event_id}:{event.attempt}")
    if event.pivoted:  # a node whose saga reached its pivot (#711)
        delivery = tx.put(event.event_id, replace(delivery, pivoted=True))
    if delivery.join is not None:  # a join's handler: the join is done (#629)
        from sagaz.kernel._participant._joins import fired

        fired(tx, delivery)
    else:
        record(tx, announce(tx, delivery))
    tx.emit(Notify("on_step_success", event.event_id))
    end(tx, event.event_id, RECOVERED if delivery.runs > 1 else HANDLED)


def on_failed(tx: PTx, event: HandlerFailed) -> None:
    delivery = running(tx, event.event_id, event.attempt)
    if delivery is None:
        return
    tx.cancel_timer(f"timeout:{event.event_id}:{event.attempt}")
    if event.pivoted:
        delivery = tx.put(event.event_id, replace(delivery, pivoted=True))
    failure = Failure(event.event_id, event.attempt, event.error_type, event.message, event.timeout)
    failed_attempt(tx, delivery, failure, event.permanent, event.retry_after, event.stopped)


def timed_out(tx: PTx, event_id: str, attempt: int) -> None:
    """The ``timeout:`` timer fired: the attempt is cancelled and counts as failed."""
    delivery = running(tx, event_id, attempt)
    if delivery is None:
        return
    tx.emit(CancelHandler(event_id, attempt))
    spec = spec_of(tx, delivery)
    permanent = spec.policy and spec.retry.timeout_permanent
    failed_attempt(tx, delivery, Failure(event_id, attempt, "TimeoutError", "", True), permanent)


def failed_attempt(
    tx: PTx,
    delivery: Delivery,
    failure: Failure,
    permanent: bool,
    retry_after: timedelta | None = None,
    stopped: bool = False,
) -> None:
    """Wait for the next attempt, or end the run: no attempts left, or a permanent error."""
    spec = spec_of(tx, delivery)
    used = delivery.attempt - delivery.base + 1
    event_id = delivery.envelope.event_id
    if permanent or used >= spec.attempts:
        delivery = tx.put(event_id, replace(delivery, failure=failure))
        _run_failed(tx, delivery, failure, stopped)
        return
    retry = spec.retry
    seconds = wait(
        used - 1,
        retry.base.total_seconds(),
        retry.max_delay.total_seconds(),
        after=None if retry_after is None else retry_after.total_seconds(),
        fast_retries=retry.fast_retries,
        slow_interval=None if retry.slow_interval is None else retry.slow_interval.total_seconds(),
    )
    tx.put(event_id, replace(delivery, status="waiting"))
    tx.schedule(f"retry:{event_id}:{delivery.attempt}", tx.now + timedelta(seconds=seconds))


def retry_due(tx: PTx, event_id: str, attempt: int) -> None:
    """The ``retry:`` timer fired: the next attempt runs."""
    delivery = tx.delivery(event_id)
    if delivery is None or delivery.status != "waiting" or delivery.attempt != attempt:
        return
    tx.put(event_id, replace(delivery, attempt=attempt + 1))
    run_attempt(tx, event_id)


def _run_failed(tx: PTx, delivery: Delivery, failure: Failure, stopped: bool) -> None:
    """The run failed for good: forward recovery, a stop for a stopped node, or compensation."""
    from sagaz.kernel._participant import _recovery

    spec = spec_of(tx, delivery)
    asks = delivery.runs > 1 or delivery.resumed or _recovery.after_pivot(tx, delivery.envelope)
    if spec.recovery is not None and asks:
        _recovery.ask(tx, delivery, failure)
    elif stopped and spec.recovery is None:  # its saga waits for a person: so does it
        _recovery.stop(tx, delivery, "manual_intervention", spec.attempts, failure)
    else:
        fail(tx, delivery, failure)


def fail(tx: PTx, delivery: Delivery, failure: Failure) -> None:
    """The handler failed: ``when="started"`` records it, then compensation is asked for."""
    spec = spec_of(tx, delivery)
    if spec.compensation is not None and spec.compensation.when == "started":
        record(tx, delivery)
    original = delivery.envelope
    tx.emit(Notify("on_step_failure", original.event_id))
    data = {
        "participant": tx.plan.participant,
        "failed_event_type": original.event_type,
        "failed_event_id": original.event_id,
        "reason": f"{failure.error_type}: {failure.message}",
    }
    tx.publish(tx.envelope(COMPENSATE, data, original))
    end(tx, original.event_id, FAILED)


def end(tx: PTx, event_id: str, outcome: str) -> None:
    """The delivery is done: its outcome, its record, and a completion's end."""
    delivery = tx.delivery(event_id)
    envelope = delivery.envelope if delivery is not None else None
    tx.drop(event_id)
    if envelope is not None:
        close(tx, envelope, outcome)


def close(tx: PTx, envelope: Envelope, outcome: str | None) -> None:
    """Finish the delivery of *envelope*; a completion event then ends the transaction.

    A late completion holds the actions instead, for the owner's compensation (#817).
    """
    if outcome is not None:
        tx.emit(Observe(envelope.event_id, envelope.event_type, outcome))
    tx.finish_delivery(envelope.event_id)
    if envelope.event_type not in tx.plan.completion_events:
        return
    if outcome != LATE:
        tx.finish(compensated=False)
    elif tx.state.ended is None and not tx.state.held:
        tx.set(held=True)
        hold = tx.plan.late_completion_hold
        if hold is not None:
            tx.schedule("hold", tx.now + hold)
