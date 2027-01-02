"""A kernel ``WriteLog`` as the saga log's ``LogWrite`` (ADR-046 section 8, #1118).

``WriteLog.log_write`` holds the rows a transition writes
(``docs/architecture/kernel.md``); this adds what the shell owns, the transaction id,
the participant, the event kind, the event version and the tenant, and leaves the
store's numbering and times to it. The storage format does not change: the kernel's
journal rows (#1119) are lifecycle events of a type of their own, ``KernelStep``.

:func:`load_state` reads a transaction's rows back and rebuilds the kernel state from
them, so a restarted shell needs nothing but the log.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any, cast

from sagaz import kernel as k
from sagaz.core.events import EVENT_VERSION
from sagaz.core.storage.saga_log import (
    Activity,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    SagaLogStore,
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
    rows: Mapping[str, JSON],
    transaction_id: str,
    participant: str,
    tenant_id: str,
    regions: Mapping[str, str] | None = None,
) -> LogWrite:
    """The ``LogWrite`` of a transition's rows (the chart's ``configuration`` is not a row).

    *regions* maps the steps that declare a region to it (ADR-034): their events carry it
    in ``metadata.region`` and their activities in ``region``, as 3.x writes them.
    """
    data = cast("dict[str, Any]", thaw(rows))
    _add_regions(data, regions or {})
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


def _add_regions(data: dict[str, Any], regions: Mapping[str, str]) -> None:
    if not regions:
        return
    for row in data.get("events", ()):
        region = regions.get(row["payload"].get("step_name"))
        if region is not None:
            row["payload"]["metadata"]["region"] = region
    for row in data.get("activities", ()):
        region = regions.get(row["name"])
        if region is not None and row["status"] != "executing":  # 3.x: no region until it ends
            row["region"] = region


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
        region=row.get("region"),
        result=row["result"],
        error=row["error"],
        ended_at=_maybe_time(row["ended_at"]),
        duration_ms=row["duration_ms"],
    )


async def journal_rows(log: SagaLogStore, transaction_id: str) -> list[dict[str, Any]]:
    """The lifecycle rows of *transaction_id* as ``sagaz.kernel.read_log`` reads them."""
    return [
        {
            "event_type": e.event_type,
            "event_id": e.event_id,
            "occurred_at": e.occurred_at,
            "payload": e.payload,
        }
        for e in await log.events(transaction_id)
        if e.kind == EventKind.LIFECYCLE
    ]


async def load_state(
    log: SagaLogStore, transaction_id: str, plan: k.SagaPlan
) -> k.KernelState | None:
    """The kernel state of *transaction_id* rebuilt from *log*; None if nothing was journaled.

    Raises ``sagaz.kernel.LogMismatchError`` when the rows do not replay under *plan*.
    """
    return k.state_from_log(plan, await journal_rows(log, transaction_id))
