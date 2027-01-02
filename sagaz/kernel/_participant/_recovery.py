"""Forward recovery of a participant, its stops and their answers (ADR-045, #665, #906, #907).

A handler with a ``@forward_recovery`` whose run failed after a pivot (its event descends
from a pivot notice the participant recorded), or in a run after the first, emits
``AskRecovery``; the shell asks the recovery handler and returns ``RecoveryDecided``:

- ``retry`` runs the handler again, with a full budget of attempts, at most the recovery
  handler's ``max_retries`` times; ``retry_alt`` too, with its ``data`` merged over the
  event's (a bare ``retry_alt`` is no usable answer);
- ``skip`` ends the delivery (``skipped``): nothing recorded, no pivot announced;
- ``manual``, ``compensate`` and no usable answer stop the participant: it records a stop
  and publishes ``choreography.stopped``, whose ``event_id`` is the stop's id.

A person answers a stop with ``choreography.resume`` (one stop: its handler runs again, or
the request's ``emit`` goes out instead) or ``choreography.resolve`` (every open stop). The
first answer wins; a compensation answers the open stops too. A request that loses, or
cannot be carried out, gets ``choreography.recovery_refused``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import timedelta
from typing import Any

from sagaz.kernel._commands import AskRecovery, Notify
from sagaz.kernel._events import RecoveryDecided
from sagaz.kernel._participant import _handler
from sagaz.kernel._participant._names import (
    PIVOTED,
    RECOVERY_REFUSED,
    RESOLVED,
    RESUMED,
    STOPPED,
)
from sagaz.kernel._participant._ptx import PTx
from sagaz.kernel._participant._values import (
    CarriedDeadline,
    Delivery,
    Envelope,
    ParticipantStop,
)
from sagaz.kernel._values import Failure

RETRY, RETRY_ALT, SKIP, MANUAL, COMPENSATE = "retry", "retry_alt", "skip", "manual", "compensate"
#: 3.x's ``reason``s of a stop, and its resolutions.
_REASONS = {MANUAL: "manual_intervention", COMPENSATE: "unsupported_answer"}
EXHAUSTED, INVALID = "retries_exhausted", "invalid_answer"
RESOLUTIONS = ("completed", "partially_committed")
#: ``reason``s of ``choreography.recovery_refused``.
ANSWERED, COMPENSATED, UNKNOWN, INVALID_REQUEST = (
    "already_answered",
    "compensated",
    "unknown_stop",
    "invalid_request",
)


#: What a resume asks for: ``(data_update, skip, emit)``.
_Asked = tuple[Mapping[str, Any], bool, list[tuple[str, dict[str, Any]]]]


def pivots(tx: PTx, envelope: Envelope) -> list[Envelope]:
    """The pivot notices recorded here that *envelope* descends from (ADR-045 section 1)."""
    hops = set(envelope.lineage)
    return [
        notice
        for notice in tx.state.actions
        if notice.event_type == PIVOTED and notice.lineage and notice.lineage[-1] in hops
    ]


def after_pivot(tx: PTx, envelope: Envelope) -> bool:
    return bool(pivots(tx, envelope))


def ask(tx: PTx, delivery: Delivery, failure: Failure) -> None:
    event_id = delivery.envelope.event_id
    tx.put(event_id, replace(delivery, status="asking", failure=failure))
    tx.emit(AskRecovery(event_id, failure))


def on_decided(tx: PTx, event: RecoveryDecided) -> None:
    delivery = tx.delivery(event.step)
    if delivery is None or delivery.status != "asking" or delivery.failure is None:
        return
    spec = _handler.spec_of(tx, delivery)
    verdict = _verdict(event, may_retry=delivery.recoveries < (spec.recovery or 0))
    if verdict in (RETRY, RETRY_ALT):
        _again(tx, delivery, event.data if verdict == RETRY_ALT else None)
    elif verdict == SKIP:
        tx.emit(Notify("on_step_failure", event.step))
        _handler.end(tx, event.step, "skipped")
    else:
        stop(tx, delivery, verdict, delivery.runs * spec.attempts, delivery.failure)


def _verdict(event: RecoveryDecided, *, may_retry: bool) -> str:
    """What to do: run again (``retry``, ``retry_alt``), ``skip``, or a stop's reason."""
    action = event.action
    if action == RETRY_ALT and not isinstance(event.data, Mapping):
        return INVALID  # 3.x's bare RETRY_WITH_ALTERNATE
    if action in (RETRY, RETRY_ALT):
        return action if may_retry else EXHAUSTED
    if action == SKIP:
        return SKIP
    if action in _REASONS:
        return _REASONS[action]
    reason = event.data.get("reason") if isinstance(event.data, Mapping) else None
    return reason if isinstance(reason, str) and reason else INVALID


def _again(tx: PTx, delivery: Delivery, data: object) -> None:
    """A new run of the handler, with a full budget of attempts."""
    alternate = dict(delivery.alternate)
    if isinstance(data, Mapping):
        alternate.update(data)
    number = delivery.attempt + 1
    tx.put(
        delivery.envelope.event_id,
        replace(
            delivery,
            attempt=number,
            base=number,
            runs=delivery.runs + 1,
            recoveries=delivery.recoveries + 1,
            alternate=alternate,
            failure=None,
        ),
    )
    _handler.run_attempt(tx, delivery.envelope.event_id)


def stop(tx: PTx, delivery: Delivery, reason: str, attempts: int, failure: Failure) -> None:
    """Stop on *delivery*'s event: record the stop, publish its notice, end the delivery."""
    original = delivery.envelope
    stop_id = tx.mint()
    kept = ParticipantStop(
        stop_id, original, reason, attempts, failure.error_type, failure.message, tx.now
    )
    tx.set(stops=(*tx.state.stops, kept))
    data = {
        "participant": tx.plan.participant,
        "stop_id": stop_id,
        "failed_event_type": original.event_type,
        "failed_event_id": original.event_id,
        "error_type": failure.error_type,
        "error_message": failure.message,
        "reason": reason,
        "attempts": attempts,
        "pivots": [dict(notice.data) for notice in pivots(tx, original)],
    }
    tx.add("stops", stop_id)
    tx.publish(tx.envelope(STOPPED, data, original, event_id=stop_id))
    tx.emit(Notify("on_step_failure", original.event_id))
    _handler.end(tx, original.event_id, "stopped")


# -- the answers -----------------------------------------------------------------------


def _claim(tx: PTx, kept: ParticipantStop, request: Envelope, kind: str) -> bool:
    """Answer *kept* with *request*: True if it won (or won it before: a redelivery)."""
    if kept.answer is not None:
        return kept.answered_by == request.event_id
    answered = replace(kept, answer=kind, answered_by=request.event_id)
    tx.set(stops=tuple(answered if s.stop_id == kept.stop_id else s for s in tx.state.stops))
    tx.add("answers", {"stop_id": kept.stop_id, "request_id": request.event_id, "kind": kind})
    return True


def answer_compensated(tx: PTx, request: Envelope) -> None:
    """A compensation answers every open stop: none is resumed after it."""
    for kept in tx.state.stops:
        if kept.answer is None:
            _claim(tx, kept, request, "compensated")


def _fact(tx: PTx, request: Envelope, event_type: str, data: dict[str, Any]) -> Envelope:
    body = {"participant": tx.plan.participant, "request_id": request.event_id, **data}
    return tx.envelope(event_type, body, request)


def _refuse(tx: PTx, request: Envelope, stop_id: str, reason: str) -> None:
    tx.publish(_fact(tx, request, RECOVERY_REFUSED, {"stop_id": stop_id, "reason": reason}))


def _answer(tx: PTx, kept: ParticipantStop, request: Envelope, kind: str, fact: Envelope) -> bool:
    if _claim(tx, kept, request, kind):
        tx.publish(fact)
        return True
    current = next(s for s in tx.state.stops if s.stop_id == kept.stop_id)
    _refuse(tx, request, kept.stop_id, COMPENSATED if current.answer == "compensated" else ANSWERED)
    return False


def _text(request: Envelope, key: str) -> str:
    value = request.data.get(key)
    return str(value) if value else ""


def _for_us(tx: PTx, request: Envelope, found: list[ParticipantStop]) -> bool:
    """Whether this participant answers *request*: it is named, or, if none is, has the stop."""
    named = request.data.get("participant")
    return bool(found) if named is None else named in tx.names()


def resume(tx: PTx, request: Envelope) -> None:
    """Carry out a ``choreography.resume`` for one of this participant's stops (#907)."""
    stop_id = _text(request, "stop_id")
    found = [s for s in tx.state.stops if s.stop_id == stop_id]
    if not _for_us(tx, request, found):
        return  # another participant's stop
    asked = _asked(tx, found[0], request) if found else None
    if asked is None:
        _refuse(tx, request, stop_id, INVALID_REQUEST if found else UNKNOWN)
        return
    kept, held = found[0], max(tx.now - found[0].stopped_at, timedelta(0))
    if _answer(tx, kept, request, "resume", _resumed(tx, request, kept, asked, held)):
        _carry_out(tx, kept, asked, held)


def _carry_out(tx: PTx, kept: ParticipantStop, asked: _Asked, held: timedelta) -> None:
    """Run the stopped handler again, or, with ``skip``, publish the request's ``emit``."""
    update, skip, emit = asked
    event = _later(kept.envelope, update, held)
    if not skip:
        _handler.start(tx, event, resumed=True, first=kept.attempts)
        return
    for event_type, body in emit:  # in its place: no action recorded, no pivot
        tx.publish(tx.envelope(event_type, body, event))


def _resumed(
    tx: PTx, request: Envelope, kept: ParticipantStop, asked: _Asked, held: timedelta
) -> Envelope:
    """The ``choreography.resumed`` fact of *request* on *kept*."""
    update, skip, _emit = asked
    data = {
        "resumed_by": _text(request, "resumed_by"),
        "note": _text(request, "note"),
        "stop_id": kept.stop_id,
        "failed_event_type": kept.envelope.event_type,
        "data_update": dict(update),
        "skipped": skip,
        "suspended_seconds": held.total_seconds(),
    }
    return _fact(tx, request, RESUMED, data)


def _asked(tx: PTx, kept: ParticipantStop, request: Envelope) -> _Asked | None:
    """What *request* asks of *kept*: ``(data_update, skip, emit)``, or None if it cannot."""
    update, skip = request.data.get("data_update") or {}, request.data.get("skip", False)
    emit = _emitted(request.data.get("emit", []))
    if not isinstance(update, Mapping) or not isinstance(skip, bool) or emit is None:
        return None
    if (update if skip else emit) or not _may_emit(tx, kept, {kind for kind, _ in emit}):
        return None
    return update, skip, emit


def _may_emit(tx: PTx, kept: ParticipantStop, kinds: set[str]) -> bool:
    """Whether the stopped handler may emit *kinds*, as its role or ``emits=`` says."""
    spec = tx.handler(kept.envelope.event_type)
    allowed = None if spec is None else spec.emits
    return allowed is None or kinds <= set(allowed)


def _emitted(value: object) -> list[tuple[str, dict[str, Any]]] | None:
    if not isinstance(value, list | tuple):
        return None
    pairs: list[tuple[str, dict[str, Any]]] = []
    for item in value:
        kind = item.get("event_type") if isinstance(item, Mapping) else None
        data = (item.get("data") or {}) if isinstance(item, Mapping) else None
        if not isinstance(kind, str) or not kind or not isinstance(data, Mapping):
            return None
        pairs.append((kind, dict(data)))
    return pairs


def _later(envelope: Envelope, update: Mapping[str, Any], held: timedelta) -> Envelope:
    """*envelope* for the rerun: *update* over its data, its deadline later by *held*."""
    deadline: CarriedDeadline | None = envelope.deadline
    if deadline is not None:
        deadline = replace(
            deadline, event_due_at=deadline.event_due_at + held, due_at=deadline.due_at + held
        )
    return replace(envelope, data={**envelope.data, **update}, deadline=deadline)


def resolve(tx: PTx, request: Envelope) -> None:
    """Answer each open stop with a ``choreography.resolve``; run nothing (#907)."""
    stops = sorted(tx.state.stops, key=lambda s: (s.stopped_at, s.stop_id))
    waiting = [s for s in stops if s.answer is None or s.answered_by == request.event_id]
    data: dict[str, Any] = {
        "resolved_by": _text(request, "resolved_by"),
        "note": _text(request, "note"),
        "resolution": request.data.get("resolution"),
    }
    if request.data.get("replayed_as"):
        data["replayed_as"] = str(request.data["replayed_as"])
    for kept in waiting or stops[-1:]:
        if data["resolution"] not in RESOLUTIONS:
            _refuse(tx, request, kept.stop_id, INVALID_REQUEST)
            continue
        fact = _fact(tx, request, RESOLVED, {**data, "stop_id": kept.stop_id})
        _answer(tx, kept, request, "resolve", fact)
