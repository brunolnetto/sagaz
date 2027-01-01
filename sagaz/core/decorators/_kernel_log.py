"""A kernel ``WriteLog`` as the saga log's ``LogWrite`` (ADR-046 section 8, #1118).

``WriteLog.log_write`` holds the rows a transition writes
(``docs/architecture/kernel.md``); this adds what the shell owns, the transaction id,
the participant, the event kind, the event version and the tenant, and leaves the
store's numbering and times to it. The storage format does not change.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from sagaz.core.events import EVENT_VERSION
from sagaz.core.storage.saga_log import (
    Activity,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    StatusChange,
    Transaction,
)
from sagaz.kernel import JSON
from sagaz.kernel._canonical import thaw


def _time(value: object) -> datetime:
    assert isinstance(value, str)
    return datetime.fromisoformat(value)


def _maybe_time(value: object) -> datetime | None:
    return None if value is None else _time(value)


def to_log_write(
    rows: Mapping[str, JSON], transaction_id: str, participant: str, tenant_id: str
) -> LogWrite:
    """The ``LogWrite`` of a transition's rows (the chart's ``configuration`` is not a row)."""
    data = cast("dict[str, Any]", thaw(rows))
    batch = LogWrite()
    if "transaction" in data:
        row = data["transaction"]
        batch.transaction = Transaction(
            transaction_id,
            row["flow"],
            Coordination.ORCHESTRATED,
            status=row["status"],
            initiator=participant,
            started_at=_time(row["started_at"]),
            context=row["context"],
        )
    if "status" in data:
        row = data["status"]
        ended = row["ended_at"]
        batch.status = StatusChange(
            transaction_id,
            row["status"],
            row["expected_version"],
            ended_at=None if ended is None else _time(ended),
            context=row["context"],
        )
    batch.events = [
        _event(row, transaction_id, participant, tenant_id) for row in data.get("events", ())
    ]
    batch.activities = [
        _activity(row, transaction_id, participant) for row in data.get("activities", ())
    ]
    return batch


def _event(row: dict[str, Any], transaction_id: str, participant: str, tenant: str) -> LogEvent:
    return LogEvent(
        transaction_id,
        row["event_type"],
        EventKind.LIFECYCLE,
        event_id=row["event_id"],
        source=participant,
        payload=row["payload"],
        occurred_at=_time(row["occurred_at"]),
        event_version=EVENT_VERSION,
        tenant_id=tenant,
    )


def _activity(row: dict[str, Any], transaction_id: str, participant: str) -> Activity:
    return Activity(
        transaction_id,
        row["name"],
        participant,
        row["name"],
        status=row["status"],
        attempt=row["attempt"],
        result=row["result"],
        error=row["error"],
        ended_at=_maybe_time(row["ended_at"]),
        duration_ms=row["duration_ms"],
    )
