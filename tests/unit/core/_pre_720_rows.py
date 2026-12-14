"""Rows written before #720, as sagaz 2.6.0 wrote them (#723).

docs/reference/saga-lifecycle.md, "Rows written before": nothing already written is
rewritten, so these fixtures are what an upgraded deployment still holds.

- :func:`old_orchestrated`: a saga that failed after a pivot, recorded by the 2.6.0
  recorder: ``CompensationStarted`` then ``SagaRolledBack`` (it was partially
  committed) or ``SagaFailed`` (it stopped for forward recovery).
- :func:`old_choreography`: a partially committed choreography whose pivot notice has
  the kind ``business``.
- :func:`old_tracker_record`: the classic tracker's record, before 2.6.0 (status
  ``compensated``) or after it (``partially_committed``, with its pivot notice).
- :func:`migrate_exception`: the one parity exception, a saga ``migrate`` copies from
  a classic record that says ``partially_committed`` (or ``forward_recovery``) and an
  event stream that ends ``SagaRolledBack`` (or ``SagaFailed``).
- :func:`downgrade_sqlite`: a SQLite log file in the 2.6.0 schema.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from sagaz.choreography import COMPENSATE, COMPENSATED, PIVOTED
from sagaz.choreography.tracker import TransactionStatus
from sagaz.core.events import (
    CompensationStarted,
    SagaEvent,
    SagaFailed,
    SagaRolledBack,
    SagaStarted,
    StepCompensated,
    StepExecuted,
    StepFailed,
)
from sagaz.core.storage.saga_log import (
    STATUS_CHANGED,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    SagaLogStore,
    StatusChange,
    Transaction,
)
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.types import SagaStatus

T0 = datetime(2026, 1, 1, tzinfo=UTC)
FAILURE = {"error_type": "RuntimeError", "error_message": "no truck"}


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def old_stream(tid: str, outcome: str, saga_name: str = "order") -> list[SagaEvent]:
    """reserve -> charge (pivot) -> pack -> ship fails, as the 2.6.0 recorder wrote it.

    *outcome* ``partial``: ``pack`` was undone, the saga ended ``SagaRolledBack``;
    ``stopped``: nothing was undone, it ended ``SagaFailed``.
    """
    meta = {"saga_name": saga_name}
    events: list[SagaEvent] = [
        SagaStarted(tid, occurred_at=at(0), initial_context={"o": 1}, **meta)
    ]
    for n, step in enumerate(("reserve", "charge", "pack"), 1):
        events.append(StepExecuted(tid, occurred_at=at(n), step_name=step, **meta))
    events.append(StepFailed(tid, occurred_at=at(4), step_name="ship", **FAILURE, **meta))
    events.append(
        CompensationStarted(tid, occurred_at=at(5), failed_step="ship", **FAILURE, **meta)
    )
    if outcome == "partial":
        events.append(StepCompensated(tid, occurred_at=at(6), step_name="pack", **meta))
        events.append(SagaRolledBack(tid, occurred_at=at(7), duration_ms=7000.0, **meta))
    else:
        events.append(SagaFailed(tid, occurred_at=at(6), error_message="no truck", **meta))
    return events


async def old_orchestrated(log: SagaLogStore, tid: str, outcome: str) -> None:
    """Record :func:`old_stream` on the unified log through its event store adapter."""
    store = SagaLogEventStore(log)
    for event in old_stream(tid, outcome):
        await store.append(event)


async def old_choreography(log: SagaLogStore, tid: str = "c-old") -> None:
    """A partially committed choreography from before #720: its notice is ``business``."""
    business = EventKind.BUSINESS
    facts = [
        ("order.created", business, "orders"),
        ("payment.captured", business, "payments"),
        (PIVOTED, business, "payments"),  # the kind 2.6.0 wrote
        (COMPENSATE, EventKind.COMPENSATE, "shipping"),
        (COMPENSATED, EventKind.COMPENSATED, "orders"),
    ]
    events = [
        LogEvent(
            tid,
            event_type,
            kind,
            event_id=f"{tid}-{n}",
            source=source,
            payload={"participant": source},
            occurred_at=at(n),
        )
        for n, (event_type, kind, source) in enumerate(facts)
    ]
    row = Transaction(
        tid, "order.created", Coordination.CHOREOGRAPHED, initiator="orders", started_at=at(0)
    )
    await log.write(LogWrite(transaction=row, events=events))
    change = LogEvent(
        tid,
        STATUS_CHANGED,
        EventKind.LIFECYCLE,
        source="orders",
        payload={"status": "partially_committed", "previous": "executing"},
        occurred_at=at(4),
    )
    status = StatusChange(tid, "partially_committed", 1, ended_at=at(4))
    await log.write(LogWrite(status=status, events=[change]))


def old_tracker_record(tid: str, *, before_260: bool) -> dict[str, Any]:
    """The classic tracker's record of a choreography undone after a failure.

    Before 2.6.0 it was stored ``compensated``, with no pivot and no event times
    (#572, #748); a 2.6.0 record of a pivot choreography says ``partially_committed``.
    """
    events = [
        {"event_id": f"{tid}-1", "event_type": "order.created", "source": "orders"},
        {"event_id": f"{tid}-2", "event_type": "payment.captured", "source": "payments"},
        {"event_id": f"{tid}-4", "event_type": COMPENSATE, "source": "shipping"},
        {"event_id": f"{tid}-5", "event_type": COMPENSATED, "source": "orders"},
        {"event_id": f"{tid}-6", "event_type": COMPENSATED, "source": "payments"},
    ]
    if not before_260:
        notice = {"event_id": f"{tid}-3", "event_type": PIVOTED, "source": "payments"}
        events.insert(2, notice)
    for n, entry in enumerate(events):
        entry["at"] = at(n).isoformat()
    status = TransactionStatus(tid, events=events, participants=["orders", "payments"])
    status.failure = {"participant": "shipping"}
    status.compensated_by = {p: {"participant": p} for p in ("orders", "payments")}
    record = status.to_dict()
    if before_260:  # no pivots, no event times, and the old name of rolled_back
        for field in ("pivots", "started_at", "ended_at"):
            del record[field]
        return {**record, "status": "compensated"}
    record["pivots"] = [{"participant": "payments"}]
    record["started_at"], record["ended_at"] = events[0]["at"], events[-1]["at"]
    return {**record, "status": "partially_committed"}


async def save_tracker_record(storage: Any, record: dict[str, Any]) -> None:
    saga_status = (
        SagaStatus.ROLLED_BACK
        if record["status"] == "compensated"
        else SagaStatus(record["status"])
    )
    await storage.save_saga_state(record["correlation_id"], "choreography", saga_status, [], record)


#: What 2.6.0 wrote for each outcome: the classic record's status, the stream's end.
MIGRATED = {
    "partial": (SagaStatus.PARTIALLY_COMMITTED, "SagaRolledBack", "rolled_back"),
    "stopped": (SagaStatus.FORWARD_RECOVERY, "SagaFailed", "failed"),
}


async def migrate_exception(
    storage: Any, outcome: str = "partial", tid: str = "p-1"
) -> dict[str, list[dict[str, Any]]]:
    """The classic record (``partially_committed`` or ``forward_recovery``, written by
    2.6.0's classic storage) of a saga that was also event-sourced, with the stream the
    2.6.0 recorder wrote (:data:`MIGRATED`).

    Returns the old tables ``migrate`` reads, holding that stream.
    """
    steps = [
        {"name": "reserve", "status": "completed", "executed_at": at(1).isoformat()},
        {"name": "charge", "status": "completed", "executed_at": at(2).isoformat()},
        {"name": "pack", "status": "compensated", "executed_at": at(3).isoformat()},
        {"name": "ship", "status": "failed", "error": "no truck"},
    ]
    await storage.save_saga_state(tid, "order", MIGRATED[outcome][0], steps, {"o": 1})
    rows = [
        {"tenant_id": "default", "saga_id": tid, "sequence": n, "body": json.dumps(e.to_dict())}
        for n, e in enumerate(old_stream(tid, outcome), 1)
    ]
    return {"saga_events": rows}


#: The SQLite saga log DDL of sagaz 2.6.0, before ``recorded_at`` (#747) and
#: ``event_due_at`` (#749). Its ``saga_log_event.kind`` had no CHECK, then as now.
PRE_720_SQLITE_SCHEMA = """
CREATE TABLE saga_participant (
    tenant_id TEXT NOT NULL, name TEXT NOT NULL, region TEXT, owner TEXT, db_role TEXT,
    PRIMARY KEY (tenant_id, name)
);
CREATE TABLE saga_transaction (
    tenant_id TEXT NOT NULL, transaction_id TEXT NOT NULL, flow TEXT NOT NULL,
    coordination TEXT NOT NULL, status TEXT NOT NULL, initiator TEXT,
    started_at TEXT NOT NULL, ended_at TEXT, context TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1, updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, transaction_id)
);
CREATE TABLE saga_activity (
    tenant_id TEXT NOT NULL, transaction_id TEXT NOT NULL, activity_id TEXT NOT NULL,
    participant TEXT NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
    attempt INTEGER NOT NULL DEFAULT 1, region TEXT, triggered_by TEXT, result TEXT,
    error TEXT, started_at TEXT, ended_at TEXT, duration_ms REAL,
    PRIMARY KEY (tenant_id, transaction_id, activity_id)
);
CREATE TABLE saga_log_event (
    tenant_id TEXT NOT NULL, transaction_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    event_id TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL, kind TEXT NOT NULL,
    source TEXT, causation_id TEXT, payload TEXT NOT NULL DEFAULT '{}',
    occurred_at TEXT NOT NULL, event_version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant_id, transaction_id, sequence)
);
CREATE TABLE saga_snapshot (
    tenant_id TEXT NOT NULL, transaction_id TEXT NOT NULL, kind TEXT NOT NULL,
    sequence INTEGER NOT NULL, state TEXT NOT NULL, created_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, transaction_id, kind, sequence)
);
CREATE TABLE saga_delivery (
    tenant_id TEXT NOT NULL, participant TEXT NOT NULL, event_id TEXT NOT NULL,
    consumed_at TEXT NOT NULL, claimed_until TEXT,
    PRIMARY KEY (tenant_id, participant, event_id)
);
CREATE TABLE saga_deadline (
    tenant_id TEXT NOT NULL, transaction_id TEXT NOT NULL, owner TEXT NOT NULL,
    due_at TEXT NOT NULL, claimed_until TEXT,
    PRIMARY KEY (tenant_id, transaction_id, owner)
);
CREATE TABLE saga_export_cursor (
    name TEXT PRIMARY KEY, position TEXT NOT NULL, updated_at TEXT NOT NULL
);
"""
_COPIED = ("saga_transaction", "saga_activity", "saga_log_event")


def downgrade_sqlite(written: str, old: str) -> None:
    """Copy the log rows of the SQLite log file *written* into a new file *old* in
    the 2.6.0 schema: the same rows, as 2.6.0 stored them, without the later columns."""
    conn = sqlite3.connect(old)
    try:
        conn.executescript(PRE_720_SQLITE_SCHEMA)
        conn.execute("ATTACH DATABASE ? AS written", (written,))
        for name in _COPIED:
            columns = [r[1] for r in conn.execute(f"PRAGMA main.table_info({name})")]  # nosec B608
            listed = ", ".join(columns)
            conn.execute(f"INSERT INTO main.{name} ({listed}) SELECT {listed} FROM written.{name}")  # nosec B608 - fixed names
        conn.commit()
        conn.execute("DETACH DATABASE written")
    finally:
        conn.close()


async def old_sqlite_file(directory: Any) -> str:
    """A SQLite log file in the 2.6.0 schema holding the old rows: a partially committed
    saga (``o-partial``), a stopped one (``o-stopped``) and a choreography (``c-old``)."""
    from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

    written, old = str(directory / "written.db"), str(directory / "old.db")
    log = SQLiteSagaLogStore(written)
    try:
        await old_orchestrated(log, "o-partial", "partial")
        await old_orchestrated(log, "o-stopped", "stopped")
        await old_choreography(log)
    finally:
        await log.close()
    downgrade_sqlite(written, old)
    return old
