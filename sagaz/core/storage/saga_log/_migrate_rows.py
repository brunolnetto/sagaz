"""Old-layout rows as unified saga log records, for ``unify`` (ADR-041, #464)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sagaz.core._choreography_status import transaction_status
from sagaz.core.events import RESOLUTIONS, SagaEvent
from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log._model import (
    ORCHESTRATOR,
    TRANSACTION_MARKER,
    Activity,
    Coordination,
    Deadline,
    EventKind,
    LogEvent,
    LogWrite,
    Snapshot,
    SnapshotKind,
    Transaction,
    choreography_kind,
    status_changed,
)

#: Ended statuses (ended_at set). ``forward_recovery`` is open: the saga waits (#720).
FINISHED = frozenset({"completed", "rolled_back", "partially_committed", "failed", "compensated"})


def value(raw: Any) -> Any:
    return getattr(raw, "value", raw)


def when(raw: Any) -> datetime | None:
    return codec.as_datetime(raw) if raw else None


def json_value(raw: Any) -> Any:
    return json.loads(raw) if isinstance(raw, str) else raw


# -- sagas, steps and tracker records -----------------------------------------------


def step_activity(tid: str, step: dict[str, Any]) -> Activity:
    executed = when(step.get("executed_at"))
    return Activity(
        tid,
        str(step["name"]),
        ORCHESTRATOR,
        str(step["name"]),
        status=str(value(step.get("status")) or "pending"),
        attempt=int(step.get("retry_count") or 0) + 1,
        result=step.get("result"),
        error=step.get("error"),
        started_at=executed,
        ended_at=when(step.get("compensated_at")) or executed,
        duration_ms=step.get("duration_ms"),
    )


def orchestrated(record: dict[str, Any]) -> LogWrite:
    tid, status = record["saga_id"], str(value(record.get("status")) or "executing")
    transaction = Transaction(
        tid,
        record.get("saga_name") or "unknown",
        Coordination.ORCHESTRATED,
        status=status,
        initiator=ORCHESTRATOR,
        started_at=when(record.get("created_at")) or datetime.now(UTC),
        ended_at=when(record.get("updated_at")) if status in FINISHED else None,
        context=dict(record.get("context") or {}),
    )
    steps = [s for s in record.get("steps") or [] if s.get("name")]
    return LogWrite(transaction=transaction, activities=[step_activity(tid, s) for s in steps])


def payload(kind: EventKind, source: str | None, status: dict[str, Any]) -> dict[str, Any]:
    """The tracker kept compensation data beside its events; put it back on them."""
    if kind == EventKind.COMPENSATE:
        return dict(status.get("failure") or {})
    if kind == EventKind.COMPENSATED:
        return dict((status.get("compensated_by") or {}).get(source) or {})
    return {}


def tracked_events(tid: str, status: dict[str, Any]) -> list[LogEvent]:
    events = []
    for e in sorted(status.get("events") or [], key=lambda e: str(e.get("at"))):
        kind = choreography_kind(str(e.get("event_type")))  # the notice: PIVOT_NOTICE_KIND
        events.append(
            LogEvent(
                tid,
                str(e.get("event_type")),
                kind,
                event_id=str(e.get("event_id")),
                source=e.get("source"),
                causation_id=e.get("causation_id"),
                payload=payload(kind, e.get("source"), status),
                occurred_at=when(e.get("at")) or datetime.now(UTC),
            )
        )
    return events


def choreographed(record: dict[str, Any]) -> LogWrite:
    status = dict(record.get("context") or {})
    tid = status.get("correlation_id") or record["saga_id"]
    events = tracked_events(tid, status)
    # A record stored before 2.6.0 says ``compensated``: the log holds ``rolled_back`` (#572).
    state = transaction_status(status.get("status") or "executing")
    transaction = flow_transaction(tid, state, events)
    if events and state != "executing":  # what the tracker records on the log
        at = events[-1].occurred_at
        events.append(
            status_changed(tid, state, "executing", source=transaction.initiator, occurred_at=at)
        )
    return LogWrite(transaction=transaction, events=events)


def flow_transaction(tid: str, state: str, events: list[LogEvent]) -> Transaction:
    """A choreographed transaction: its flow and initiator come from its first business event."""
    first = next((e for e in events if e.classified_kind == EventKind.BUSINESS), None)
    if not events:
        return Transaction(tid, "unknown", Coordination.CHOREOGRAPHED, status=state)
    return Transaction(
        tid,
        first.event_type if first else "unknown",
        Coordination.CHOREOGRAPHED,
        status=state,
        initiator=first.source if first else None,
        started_at=events[0].occurred_at,
        ended_at=events[-1].occurred_at if state in FINISHED else None,
    )


# -- event store and participant state ----------------------------------------------


def lifecycle(row: dict[str, Any]) -> LogEvent:
    body = SagaEvent.from_dict(json_value(row["body"]))
    return LogEvent(
        row["saga_id"],
        body.event_type,
        EventKind.LIFECYCLE,
        event_id=body.event_id,
        source=ORCHESTRATOR,
        payload={**body.payload, "saga_name": body.saga_name},
        occurred_at=body.occurred_at,
        event_version=body.event_version,
    )


def action(row: dict[str, Any]) -> Activity:
    body = json_value(row["body"])
    return Activity(
        row["correlation_id"],
        f"{row['participant']}:{row['event_id']}",
        row["participant"],
        str(body.get("event_type")),
        status="completed",
        triggered_by=row["event_id"],
        result=body,  # the event: a 3.0 participant compensates from it (#701)
        started_at=when(body.get("created_at")),
    )


def marker(row: dict[str, Any]) -> Activity:
    return Activity(
        row["correlation_id"],
        f"{row['participant']}:{TRANSACTION_MARKER}",
        row["participant"],
        TRANSACTION_MARKER,
        status=row["state"],
        ended_at=when(row.get("ended_at")),
    )


def deadline(row: dict[str, Any]) -> Deadline:
    return Deadline(
        row["correlation_id"],
        row["participant"],
        codec.as_datetime(row["due_at"]),  # type: ignore[arg-type]
        event_due_at=codec.as_datetime(row.get("event_due_at")),  # #749
        suspended_at=codec.as_datetime(row.get("suspended_at")),  # held by a stop (#665)
    )


def projection(r: dict[str, Any]) -> Snapshot:
    return Snapshot(
        r["saga_id"],
        r["sequence"],
        json_value(r["state"]),
        SnapshotKind.PROJECTION,
        r["tenant_id"],
        codec.as_datetime(r["created_at"]),  # type: ignore[arg-type]
    )


def replay(r: dict[str, Any]) -> Snapshot:
    return Snapshot(
        str(r["saga_id"]),
        int(r["step_index"]),
        codec.loads(codec.dumps(r)),
        SnapshotKind.REPLAY,
        r.get("tenant_id") or "default",
    )


def status_from(events: list[LogEvent]) -> str:
    terminal = {
        "SagaCompleted": "completed",
        "SagaRolledBack": "rolled_back",
        "SagaFailed": "failed",
        "SagaPartiallyCommitted": "partially_committed",
        "SagaStoppedForRecovery": "forward_recovery",
        "SagaResumed": "executing",  # the stopped run goes on (#715)
    }
    for event in reversed(events):
        resolved = event.event_type == "SagaResolved"  # the status a person settled it to
        status = event.payload.get("resolution") if resolved else terminal.get(event.event_type)
        if status is not None and (not resolved or status in RESOLUTIONS):
            return str(status)
    return "executing"
