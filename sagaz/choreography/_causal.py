"""Causal order of a choreographed transaction's events (#748, ``docs/reference/time-axes.md``).

The events of one transaction come from services with different clocks, so their
timestamps cannot order them. Their ``causation_id`` can: an event comes after the
event whose handling produced it. Events with no causal relation keep the order in
which they were recorded.

The tracker keeps each event as a small dict (``event_type``, ``event_id``,
``source``, ``at``, ``causation_id`` and, since #750, ``recorded_at``). The functions here order those dicts, mark
the ones whose cause has not been seen, and tell which events started and ended
the transaction.
"""

from __future__ import annotations

import heapq
from collections.abc import Collection, Sequence
from datetime import UTC, datetime
from typing import Any

from sagaz.choreography._status import COMPLETED, ENDED
from sagaz.choreography.events import ASKED, COMPENSATE, COMPENSATED, RESOLVED, Event

#: Set on an event whose cause has not been seen yet; removed once it is (#748).
CAUSE_PENDING = "cause_pending"

EventDict = dict[str, Any]


def entry(event: Event, recorded_at: datetime | None = None) -> EventDict:
    """The tracker's dict for *event*: ``at`` is its event time (#748).

    ``recorded_at`` is the recording time (#750): the store's, for an event read back
    from the saga log, else *recorded_at* (the tracker's clock). Absent when neither is
    known, as in records written before #750.
    """
    kept: EventDict = {
        "event_type": event.event_type,
        "event_id": event.event_id,
        "source": event.source,
        "at": event.created_at.isoformat(),
        "causation_id": event.causation_id,
    }
    recorded = event.recorded_at or recorded_at
    if recorded is not None:
        kept["recorded_at"] = recorded.isoformat()
    return kept


def causal_order(events: Sequence[EventDict]) -> list[EventDict]:
    """*events*, given in recording order, in causal order.

    A stable topological sort: an event comes after its cause; among the events
    whose causes are placed, the one recorded first comes first. An event whose
    cause is not among *events* keeps its recording position, after the events
    recorded before it, and is marked ``cause_pending``; the mark clears once its
    cause is there. A cycle of causes (malformed input) is broken in recording
    order rather than dropped.
    """
    first_at = _first_positions(events)
    waiting: dict[int, list[int]] = {}
    ready: list[int] = []
    for index, event in enumerate(events):
        cause = first_at.get(event.get("causation_id"))
        if cause is None or cause == index:
            ready.append(index)
        else:
            waiting.setdefault(cause, []).append(index)
    order = _drain(len(events), ready, waiting)
    return [_marked(dict(events[index]), first_at) for index in order]


def append(events: Sequence[EventDict], new: EventDict) -> list[EventDict]:
    """``causal_order([*events, new])``, for *events* already in causal order (#738).

    *new* goes last, with its mark, without sorting again, unless an event of *events*
    waits for it (it is their cause) or *events* holds a cycle of causes: then the
    events are sorted again. A linear scan instead of a sort for the usual arrival.
    """
    first = _first_positions(events)
    new_id = new.get("event_id")
    waited = new_id is not None and new_id not in first
    if waited:
        waited = any(event.get("causation_id") == new_id for event in events)
    if waited or not _ordered(events, first):
        return causal_order([*events, new])
    if new_id is not None:
        first.setdefault(new_id, len(events))
    return [*events, _marked(dict(new), first)]


def _ordered(events: Sequence[EventDict], first: dict[object, int]) -> bool:
    """Whether every event of *events* comes after its cause, when the cause is there."""
    return all(first.get(e.get("causation_id"), -1) <= i for i, e in enumerate(events))


def _first_positions(events: Sequence[EventDict]) -> dict[object, int]:
    """Each event id's first recording position (a redelivery repeats an id)."""
    positions: dict[object, int] = {}
    for index, event in enumerate(events):
        positions.setdefault(event.get("event_id"), index)
    positions.pop(None, None)
    return positions


def _drain(count: int, ready: list[int], waiting: dict[int, list[int]]) -> list[int]:
    """Kahn's algorithm, smallest recording position first."""
    heapq.heapify(ready)
    order: list[int] = []
    placed: set[int] = set()
    while len(order) < count:
        if not ready:  # only a cycle is left: take its earliest-recorded event
            heapq.heappush(ready, min(i for i in range(count) if i not in placed))
        index = heapq.heappop(ready)
        if index in placed:
            continue
        placed.add(index)
        order.append(index)
        for effect in waiting.pop(index, ()):
            heapq.heappush(ready, effect)
    return order


def _marked(event: EventDict, known: dict[object, int]) -> EventDict:
    cause = event.get("causation_id")
    if cause is not None and cause not in known:
        event[CAUSE_PENDING] = True
    else:
        event.pop(CAUSE_PENDING, None)
    return event


def start_event(events: Sequence[EventDict]) -> EventDict | None:
    """The event that started the transaction, in causal terms.

    An uncaused event (not a compensation order, nor an operator's request); with several
    initiators, the one with the earliest event time. Before any uncaused event is seen, the
    earliest of the events waiting for their cause stands in for it.
    """
    roots = [e for e in events if e.get("causation_id") is None and e["event_type"] not in ASKED]
    candidates = roots or [e for e in events if e.get(CAUSE_PENDING)]
    return min(candidates, key=_event_time, default=None)


def end_event(
    events: Sequence[EventDict], status: str, completion_events: Collection[str]
) -> EventDict | None:
    """The event that ended the transaction in *status*, in causal terms, if it ended.

    Completed: the first completion event, causally (the earliest event time breaks
    a tie between unrelated ones). Undone: the last compensation fact, causally
    (the latest event time breaks a tie). Never the event that happened to arrive
    last. Ended by a person (#907): the last ``choreography.resolved``, unless the
    transaction was compensated.
    """
    if status not in ENDED:
        return None
    resolved = [] if _of(events, COMPENSATE) else _of(events, RESOLVED)
    if status == COMPLETED and not resolved:
        facts = [e for e in events if e["event_type"] in completion_events]
        return min(_causal_firsts(facts), key=_event_time, default=None)
    facts = resolved or _of(events, COMPENSATE, COMPENSATED)
    return max(_causal_lasts(facts, events), key=_event_time, default=None)


def _of(events: Sequence[EventDict], *kinds: str) -> list[EventDict]:
    return [e for e in events if e["event_type"] in kinds]


def _causal_firsts(facts: list[EventDict]) -> list[EventDict]:
    """The *facts* none of the other facts caused (directly: a chain of facts is linked)."""
    ids = {e.get("event_id") for e in facts}
    return [e for e in facts if e.get("causation_id") not in ids] or facts


def _causal_lasts(facts: list[EventDict], events: Sequence[EventDict]) -> list[EventDict]:
    """The *facts* that are no other fact's cause, through any chain of *events*."""
    cause_of = {e.get("event_id"): e.get("causation_id") for e in events}
    superseded: set[object] = set()
    for fact in facts:
        seen: set[object] = {fact.get("event_id")}
        cause = cause_of.get(fact.get("event_id"))
        while cause is not None and cause not in seen:
            superseded.add(cause)
            seen.add(cause)
            cause = cause_of.get(cause)
    return [e for e in facts if e.get("event_id") not in superseded] or facts


def start_at(events: Sequence[EventDict]) -> str | None:
    """The event time (``at``) of :func:`start_event`, if any."""
    event = start_event(events)
    return event.get("at") if event is not None else None


def end_at(
    events: Sequence[EventDict], status: str, completion_events: Collection[str]
) -> str | None:
    """The event time (``at``) of :func:`end_event`, if the transaction ended."""
    event = end_event(events, status, completion_events)
    return event.get("at") if event is not None else None


def _event_time(event: EventDict) -> datetime:
    """*event*'s event time (``at``), timezone-aware; the earliest time if it has none."""
    text = event.get("at")
    if not text:
        return datetime.min.replace(tzinfo=UTC)
    at = datetime.fromisoformat(str(text))
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)
