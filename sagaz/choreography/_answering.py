"""Answering a stop: an operator's resume and resolve, carried out (#907, ADR-045 §3-5).

A person answers a stop with a **request** any process can publish. The stopped
participant decides: it claims the stop in its state, where exactly one answer wins, and
only then publishes the **fact** and does what was asked:

- ``choreography.resume`` answers one stop: its handler runs again on the stored event,
  with ``data_update`` merged over its data, or, with ``skip``, the request's ``emit``
  events go out in its place;
- ``choreography.resolve`` answers every open stop of the transaction, and runs nothing.

A request that loses, or that cannot be carried out, gets
``choreography.recovery_refused`` and changes nothing. A redelivery of the winning request,
after a crash, wins again and is carried out again: at least once, as every handler.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import sagaz.choreography._lateness as _lateness
import sagaz.choreography._recovery as _recovery
import sagaz.choreography._stamp as _stamp
from sagaz.choreography._identity import names
from sagaz.choreography._observe import with_trace_context
from sagaz.choreography.events import RECOVERY_REFUSED, RESOLVED, RESUMED, Event
from sagaz.choreography.saga import current_cause
from sagaz.choreography.state._stop import ANSWER_COMPENSATED, RESOLVE, RESUME, Stop
from sagaz.core.events import RESOLUTIONS

if TYPE_CHECKING:
    from sagaz.choreography.saga import ChoreographedSaga

logger = logging.getLogger("sagaz.choreography")

Publish = Callable[[Event], Awaitable[None]]
Rerun = Callable[[Event], Awaitable[object]]

#: ``reason``s of ``choreography.recovery_refused``.
ANSWERED, COMPENSATED = "already_answered", "compensated"
UNKNOWN, INVALID = "unknown_stop", "invalid_request"


@dataclass(frozen=True)
class Resume:
    """What a ``choreography.resume`` asks for, checked."""

    data_update: Mapping[str, Any]
    skip: bool
    emit: list[tuple[str, dict[str, Any]]]


async def resume(saga: ChoreographedSaga, request: Event, publish: Publish, rerun: Rerun) -> None:
    """Carry out *request* if it is for a stop of *saga* and wins it; refuse it otherwise.

    *rerun* runs the handler again, with its recovery handler, on the event it is given.
    """
    stop_id = _text(request, "stop_id")
    found = [s for s in await _stops(saga, request.saga_id) if s.stop_id == stop_id]
    if not _is_for(saga, request, has_stop=bool(found)):
        return  # another participant's stop
    asked = _asked(saga, found[0], request) if found else None
    if asked is None:
        await _refuse(saga, request, stop_id, INVALID if found else UNKNOWN, publish)
        return
    stop = found[0]
    held = max(_lateness.utcnow() - stop.stopped_at, timedelta(0))
    data = {
        **_who(request, "resumed_by"),
        "stop_id": stop_id,
        "failed_event_type": stop.event.event_type,
        "data_update": dict(asked.data_update),
        "skipped": asked.skip,
        "suspended_seconds": held.total_seconds(),
    }
    fact = _fact(saga, request, RESUMED, data)
    if not await _answer(saga, stop, request, RESUME, fact, publish):
        return
    event = _later(stop.event, asked.data_update, held)
    if asked.skip:
        await _emit(saga, event, asked.emit)
    else:
        await rerun(event)


def _is_for(saga: ChoreographedSaga, request: Event, *, has_stop: bool) -> bool:
    """Whether *saga* answers *request*: it is named, or, if none is, it has the stop."""
    named = request.data.get("participant")
    return has_stop if named is None else named in names(saga)


async def resolve(saga: ChoreographedSaga, request: Event, publish: Publish) -> None:
    """Answer each open stop of *saga* in *request*'s transaction; run nothing.

    A participant with no stop there says nothing. One whose stops were all answered before
    refuses the request, on the last one.
    """
    stops = await _stops(saga, request.saga_id)
    waiting = [s for s in stops if s.open or s.answered_by == request.event_id] or stops[-1:]
    data = {**_who(request, "resolved_by"), "resolution": request.data.get("resolution")}
    if request.data.get("replayed_as"):
        data["replayed_as"] = str(request.data["replayed_as"])
    for stop in waiting:
        if data["resolution"] not in RESOLUTIONS:
            await _refuse(saga, request, stop.stop_id, INVALID, publish)
            continue
        fact = _fact(saga, request, RESOLVED, {**data, "stop_id": stop.stop_id})
        await _answer(saga, stop, request, RESOLVE, fact, publish)


def _who(request: Event, by: str) -> dict[str, Any]:
    """Who answered (*by*), and their note, as *request* gives them."""
    return {key: _text(request, key) for key in (by, "note")}


def _text(request: Event, key: str) -> str:
    return str(request.data.get(key) or "")


async def _answer(
    saga: ChoreographedSaga, stop: Stop, request: Event, kind: str, fact: Event, publish: Publish
) -> bool:
    """Claim *stop* for *request* and publish *fact*; refuse the request if it lost."""
    if not await saga._state.publish_answer(stop, request.event_id, kind, fact, publish):
        await _refuse(saga, request, stop.stop_id, await _lost(saga, stop), publish)
        return False
    logger.warning(
        "%s: a person answered the stop on %r of %s with a %s (stop %s)",
        saga.name,
        stop.event.event_type,
        request.saga_id,
        kind,
        stop.stop_id,
    )
    return True


async def compensated(saga: ChoreographedSaga, request: Event) -> None:
    """Answer *saga*'s open stops with the compensation *request*: none is resumed after it."""
    for stop in await _stops(saga, request.saga_id):
        if stop.open:
            await saga._state.answer_stop(
                stop.participant,
                stop.correlation_id,
                stop.stop_id,
                request.event_id,
                ANSWER_COMPENSATED,
            )


async def _stops(saga: ChoreographedSaga, correlation_id: str | None) -> list[Stop]:
    """*saga*'s stops of the transaction, under each of its names (#571), oldest first."""
    if not correlation_id:
        return []
    found = [s for name in names(saga) for s in await saga._state.stops(name, correlation_id)]
    return sorted(found, key=lambda s: s.stopped_at)


async def _lost(saga: ChoreographedSaga, stop: Stop) -> str:
    """Why a claim on *stop* failed: a compensation answered it, or another request."""
    for kept in await saga._state.stops(stop.participant, stop.correlation_id):
        if kept.stop_id == stop.stop_id and kept.answer == ANSWER_COMPENSATED:
            return COMPENSATED
    return ANSWERED


def _asked(saga: ChoreographedSaga, stop: Stop, request: Event) -> Resume | None:
    """What *request* asks for on *stop*, or ``None`` when it cannot be done.

    ``emit`` goes with ``skip``, and may hold only what the stopped handler may emit;
    ``data_update`` goes without it, since a skipped handler reads nothing.
    """
    update, skip = request.data.get("data_update") or {}, request.data.get("skip", False)
    emit = _emitted(request.data.get("emit", []))
    if not isinstance(update, Mapping) or not isinstance(skip, bool) or emit is None:
        return None
    misplaced = update if skip else emit
    if misplaced or not _may_emit(saga, stop.event.event_type, {kind for kind, _ in emit}):
        return None
    return Resume(update, skip, emit)


def _emitted(value: object) -> list[tuple[str, dict[str, Any]]] | None:
    """A request's ``emit``, as ``(event_type, data)`` pairs, or ``None`` if malformed."""
    if not isinstance(value, list):
        return None
    pairs = [_pair(item) for item in value]
    return None if None in pairs else [pair for pair in pairs if pair is not None]


def _pair(item: object) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(item, Mapping):
        return None
    event_type, data = item.get("event_type"), item.get("data") or {}
    if not isinstance(event_type, str) or not event_type or not isinstance(data, Mapping):
        return None
    return event_type, dict(data)


def _may_emit(saga: ChoreographedSaga, handled: str, emitted: set[str]) -> bool:
    """Whether the handler of *handled* may emit *emitted*, as its role or ``emits=`` says."""
    if saga._role is not None:
        return emitted <= saga._role.handles.get(handled, frozenset())
    declared = saga._emits.get(handled)
    return declared is None or emitted <= declared


def _later(event: Event, data_update: Mapping[str, Any], held: timedelta) -> Event:
    """*event* as the rerun gets it: *data_update* merged over its data, and the deadline
    it carries moved later by how long the stop *held* the transaction (#817)."""
    deadline = event.deadline
    if deadline is not None:
        deadline = replace(
            deadline, event_due_at=deadline.event_due_at + held, due_at=deadline.due_at + held
        )
    return replace(event, data={**event.data, **data_update}, deadline=deadline)


async def _emit(
    saga: ChoreographedSaga, event: Event, emit: list[tuple[str, dict[str, Any]]]
) -> None:
    """Emit *emit* in the place of the handler of *event*: no action recorded, no pivot."""
    token = current_cause.set(event)
    try:
        with _recovery.in_its_place():
            for event_type, data in emit:
                await saga.emit(event_type, data)
    finally:
        current_cause.reset(token)


def _fact(saga: ChoreographedSaga, request: Event, event_type: str, data: dict[str, Any]) -> Event:
    data = {"participant": saga.name, "request_id": request.event_id, **data}
    event = Event(event_type, data, source=saga.name).caused_by(request)
    return with_trace_context(_stamp.stamped(saga._stamp, event))


async def _refuse(
    saga: ChoreographedSaga,
    request: Event,
    stop_id: str,
    reason: str,
    publish: Publish,
) -> None:
    logger.warning(
        "%s refuses %r of %s on stop %s: %s",
        saga.name,
        request.event_type,
        request.saga_id,
        stop_id,
        reason,
    )
    refusal = _fact(saga, request, RECOVERY_REFUSED, {"stop_id": stop_id, "reason": reason})
    await saga._state.publish(saga.name, refusal, publish)
