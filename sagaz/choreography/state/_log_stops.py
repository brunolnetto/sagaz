"""Stops for forward recovery as saga log activities (#665, ADR-045).

A stop is a ``__stop__`` activity of the participant, in the failed event's
transaction: ``triggered_by`` is the failed event, ``result`` what the stop keeps
(:meth:`Stop.to_record`) and its ``stop_id``. The request that wins it is a
``__stop_answer__`` activity, ``triggered_by`` the request, ``status`` the answer's kind.
Both are claimed with ``SagaLogStore.claim_activity``, an atomic insert-if-absent, so of
two answers to one stop exactly one is stored, and every replica reads that one.
Neither is a completed action: ``status`` is never ``completed``, so a compensation
does not undo them.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sagaz.choreography.state._stop import Stop
from sagaz.core.storage.saga_log import Activity
from sagaz.core.storage.saga_log._model import STOP_ACTIVITY, STOP_ANSWER_ACTIVITY, STOPPED

#: ``Activity.name`` of a stop and of the answer that won it.
STOP, STOP_ANSWER = STOP_ACTIVITY, STOP_ANSWER_ACTIVITY


def stop_activity(stop: Stop, earlier: int) -> Activity:
    """*stop* as an activity; *earlier* counts the failed event's answered stops."""
    return Activity(
        stop.correlation_id,
        f"{stop.participant}:{STOP}:{stop.failed_event_id}:{earlier}",
        stop.participant,
        STOP,
        status=STOPPED,
        attempt=max(stop.attempts, 1),
        triggered_by=stop.failed_event_id,
        result={"stop_id": stop.stop_id, **stop.to_record()},
        error=stop.error_message or None,
        started_at=stop.stopped_at,
    )


def kept(stops: list[Stop], stop: Stop) -> tuple[Stop | None, Activity]:
    """The one of *stops* to keep instead of *stop*, if any, and the activity of *stop*.

    The activity's id counts the failed event's earlier (answered) stops: two concurrent
    records of one failed event claim the same row, so one of them is kept.
    """
    same = [s for s in stops if s.failed_event_id == stop.failed_event_id]
    found = [s for s in stops if s.stop_id == stop.stop_id] or [s for s in same if s.open]
    return (found[0] if found else None), stop_activity(stop, len(same))


def answer_activity(
    participant: str, correlation_id: str, stop_id: str, request_id: str, kind: str
) -> Activity:
    """The answer of *request_id* to *stop_id*: one row per stop, the first one kept."""
    now = datetime.now(UTC)
    return Activity(
        correlation_id,
        f"{participant}:{STOP_ANSWER}:{stop_id}",
        participant,
        STOP_ANSWER,
        status=kind,
        triggered_by=request_id,
        result={"stop_id": stop_id},
        started_at=now,
        ended_at=now,
    )


def to_stop(row: Activity, answer: Activity | None) -> Stop:
    record = dict(row.result)
    stop_id = str(record.pop("stop_id"))
    answered: tuple[str | None, str | None, datetime | None] = (None, None, None)
    if answer is not None:
        answered = (answer.triggered_by, answer.status, answer.ended_at)
    return Stop.from_record(row.participant, stop_id, record, row.tenant_id, answered)


def read(activities: list[Activity], participant: str) -> list[Stop]:
    """*participant*'s stops among a transaction's *activities*, oldest first."""
    mine = [a for a in activities if a.participant == participant and isinstance(a.result, dict)]
    answers = {a.result["stop_id"]: a for a in mine if a.name == STOP_ANSWER}
    stops = [to_stop(a, answers.get(a.result["stop_id"])) for a in mine if a.name == STOP]
    return sorted(stops, key=lambda s: (s.stopped_at, s.stop_id))
