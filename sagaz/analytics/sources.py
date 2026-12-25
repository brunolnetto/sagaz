"""Bronze-layer extraction from the unified saga log (ADR-041).

Turns the log's transactions and activities into the raw saga and step records that
:meth:`SagaAnalyticsPipeline.load_from_records` promotes to Silver, and each
choreographed transaction into the tracker-record shape the choreography tables are
built from. The log is only read, never written.

3.0 removed the 2.x saga storage source (``read_storage``): a saga storage holds no
saga runs since 3.0. ``sagaz migrate unify`` copies 2.x records onto the log
(docs/releases/migrating-to-3.0.md).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.storage.saga_log import PIVOT_NOTICE, TRANSACTION_MARKER

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.storage.saga_log._model import Activity, Transaction


def _timestamp(raw: datetime | None) -> datetime | None:
    """Normalise a log time to naive UTC (DuckDB ``TIMESTAMP``)."""
    if raw is None or raw.tzinfo is None:
        return raw
    return raw.astimezone(UTC).replace(tzinfo=None)


#: Activity statuses outside the step vocabulary, mapped as the classic layout
#: recorded them (a step whose compensation failed ended ``failed``).
_ACTIVITY_OUTCOME = {"compensation_failed": "failed"}


#: Activity statuses whose row no longer holds the action's duration: compensating a step
#: rewrites its activity, and the duration stays on the ``StepExecuted`` event.
_UNDONE = frozenset({"compensated", "compensation_failed"})


def _activity_record(
    transaction: Transaction, activity: Activity, durations: dict[str, float]
) -> dict[str, Any]:
    return {
        "saga_id": transaction.transaction_id,
        "saga_name": transaction.flow,
        "step_name": activity.name,
        "action": activity.name,
        "outcome": _ACTIVITY_OUTCOME.get(activity.status, activity.status),
        "duration_ms": activity.duration_ms
        if activity.duration_ms is not None or activity.status not in _UNDONE
        else durations.get(activity.name),
        "attempt": activity.attempt,
        "executed_at": _timestamp(activity.ended_at or activity.started_at),
    }


async def _step_records(log: SagaLogStore, transaction: Transaction) -> list[dict[str, Any]]:
    """The transaction's steps; an undone step keeps the duration of its action, as a
    2.x saga storage recorded it."""
    activities = [
        a for a in await log.activities(transaction.transaction_id) if a.name not in _NOT_STEPS
    ]
    durations: dict[str, float] = {}
    if any(a.status in _UNDONE and a.duration_ms is None for a in activities):
        for event in await log.events(transaction.transaction_id):
            duration = event.payload.get("duration_ms")
            if event.event_type == "StepExecuted" and duration is not None:
                durations[str(event.payload.get("step_name"))] = float(duration)
    return [_activity_record(transaction, a, durations) for a in activities]


async def _choreography_record(
    log: SagaLogStore, transaction: Transaction
) -> dict[str, Any] | None:
    """A choreographed transaction in the tracker-record shape the Silver layer reads."""
    from sagaz.choreography.tracker import RECORD_NAME, status_from_log, transaction_status

    status = await status_from_log(log, transaction.transaction_id)
    if status is None:
        return None
    if transaction_status(transaction.status) in _CHOREOGRAPHY_STATUSES:
        status.status = transaction_status(transaction.status)
    return {
        "saga_id": transaction.transaction_id,
        "saga_name": RECORD_NAME,
        "tenant_id": transaction.tenant_id,
        "context": status.to_dict(),
    }


#: The transaction row's status (kept by the tracker) wins over the projection,
#: which cannot tell completion without the completion event types.
_CHOREOGRAPHY_STATUSES = frozenset(
    {
        "executing",
        "completed",
        "compensating",
        "rolled_back",
        "partially_committed",
        "forward_recovery",
        "failed",
    }
)

#: Activities that are not steps: a participant's ``__transaction__`` marker, and the
#: pivot notice it keeps as state for its compensation (docs/reference/lifecycle-reports.md).
_NOT_STEPS = frozenset({TRANSACTION_MARKER, PIVOT_NOTICE})


async def read_saga_log(
    log: SagaLogStore,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """One pass over a unified saga log (ADR-041), for orchestrated and choreographed
    transactions alike: saga records, their step records, and choreography records."""
    from sagaz.core.tenant import system_scope, tenant_scope

    saga_records: list[dict[str, Any]] = []
    step_records: list[dict[str, Any]] = []
    choreography: list[dict[str, Any]] = []
    with system_scope():
        transactions = await log.list_transactions(limit=2**31 - 1)
    for transaction in transactions:
        with tenant_scope(transaction.tenant_id):
            if transaction.coordination == "choreographed":
                record = await _choreography_record(log, transaction)
                if record is not None:
                    choreography.append(record)
                continue
            saga_records.append(
                {
                    "saga_id": transaction.transaction_id,
                    "saga_name": transaction.flow,
                    "status": transaction.status,
                    "created_at": _timestamp(transaction.started_at),
                    "updated_at": _timestamp(transaction.ended_at or transaction.updated_at),
                }
            )
            step_records.extend(await _step_records(log, transaction))
    return saga_records, step_records, choreography
