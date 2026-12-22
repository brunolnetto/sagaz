"""``sagaz saga list`` and ``sagaz choreography list``: sagas by status, per tenant (#674).

A saga that fails after a pivot ends ``partially_committed`` or stops in
``forward_recovery``, and waits for a person (docs/reference/saga-lifecycle.md). These
readers list them, or the sagas of any other status, with the fields an operator needs:
the saga's id, name and tenant, the step (or participant) that failed and when it stopped.

Two sources each:

- **Orchestrated sagas**: the saga storage (``SagaStorage.list_sagas(status=)``, then the
  record of each saga listed for its failed step), or the unified saga log (the
  ``saga_transaction`` rows of that status, ``updated_at`` as when it stopped, the failed
  step from the last ``SagaPartiallyCommitted`` / ``SagaStoppedForRecovery``).
- **Choreographed transactions**: the records a ``ChoreographyTracker`` keeps in a saga
  storage (saga name ``choreography``), or the unified saga log's choreographed rows;
  the failed participant is the tracker's ``failure``, or the one that stopped.

Every read runs in one tenant's scope, or in the system scope when the caller asks for
every tenant; each row names its tenant. Results are a page: ``limit`` rows after
``offset``, newest first as the source orders them.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING, Any

import click

from sagaz.choreography._stops_fold import error as stop_error
from sagaz.choreography._stops_fold import open_stops
from sagaz.choreography.tracker import RECORD_NAME, TransactionStatus, status_from_log
from sagaz.core.storage._reserved import is_reserved_saga_name
from sagaz.core.storage._tenancy import TENANT_FIELD
from sagaz.core.tenant import DEFAULT_TENANT, system_scope, tenant_scope
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log import SagaLogStore, Transaction

#: The statuses that wait for a person (docs/reference/saga-lifecycle.md).
WAITING = ("partially_committed", "forward_recovery")
#: The log events that record where an orchestrated saga stopped.
_STOP_EVENTS = ("SagaPartiallyCommitted", "SagaStoppedForRecovery")
#: Rows read from storage per call while a page is filled.
_BATCH = 100

#: The fields of a listed saga, in output order.
SAGA_FIELDS = (
    "saga_id",
    "saga_name",
    "tenant_id",
    "status",
    "failed_step",
    "undoable",
    "stopped_at",
)
#: The fields of a listed choreographed transaction, in output order.
TRANSACTION_FIELDS = (
    "correlation_id",
    "flow",
    "tenant_id",
    "status",
    "failed_participant",
    "stopped_at",
)

#: Column headers that differ from the field's name.
_HEADERS = {"saga_name": "NAME", "tenant_id": "TENANT", "correlation_id": "TRANSACTION"}

Row = dict[str, Any]


@contextmanager
def listing_scope(tenant: str, all_tenants: bool) -> Iterator[None]:
    """The scope a listing reads in: *tenant*, or every tenant (the system scope)."""
    if all_tenants:
        with system_scope():
            yield
    else:
        with tenant_scope(tenant):
            yield


async def scan(
    fetch: Callable[[int, int], Awaitable[list[Row]]],
    keep: Callable[[Row], bool],
    limit: int,
    offset: int,
) -> list[Row]:
    """*limit* rows that *keep* accepts, after skipping *offset* of them.

    *fetch(count, position)* reads the source in batches, so rows the listing leaves out
    (sagaz's own records) do not shorten a page nor shift the next one.
    """
    found: list[Row] = []
    skipped = position = 0
    while len(found) < limit:
        batch = await fetch(_BATCH, position)
        position += len(batch)
        for row in filter(keep, batch):
            if skipped < offset:
                skipped += 1
            elif len(found) < limit:
                found.append(row)
        if len(batch) < _BATCH:
            break
    return found


def _iso(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    return None if value is None else str(value)


def _row_tenant(row: Row) -> str:
    return str(row.get(TENANT_FIELD) or DEFAULT_TENANT)


def _error(payload: dict[str, Any]) -> str | None:
    kind, message = payload.get("error_type") or "", payload.get("error_message") or ""
    text = f"{kind}: {message}" if kind and message else kind or message
    return text or None


# -- orchestrated sagas -------------------------------------------------------------------


def _is_user_saga(row: Row) -> bool:
    """Not a tracker's transaction record, nor one of sagaz's own records."""
    name = row.get("saga_name")
    return name != RECORD_NAME and not is_reserved_saga_name(name)


def _failed_step(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """The step whose failure stopped the saga: the first one that failed."""
    failed = [step for step in steps if step.get("status") == "failed"]
    failed.sort(key=lambda step: str(step.get("executed_at") or step.get("started_at") or ""))
    return failed[0] if failed else {}


async def _saga_row(storage: SagaStorage, summary: Row) -> Row:
    tenant = _row_tenant(summary)
    with tenant_scope(tenant):
        record = await storage.load_saga_state(summary["saga_id"]) or summary
    step = _failed_step(record.get("steps") or [])
    return {
        "saga_id": summary["saga_id"],
        "saga_name": summary.get("saga_name"),
        "tenant_id": tenant,
        "status": summary.get("status"),
        "failed_step": step.get("name"),
        "error": step.get("error"),
        "undoable": _undoable((record.get("metadata") or {}).get("forward_recovery")),
        "stopped_at": _iso(summary.get("updated_at")),
    }


def _undoable(stop: object) -> str | None:
    """``yes`` for a stop before any pivot: the saga can still be compensated (#974)."""
    return "yes" if isinstance(stop, dict) and stop.get("reversible") is True else None


async def list_sagas(storage: SagaStorage, status: str, limit: int, offset: int) -> list[Row]:
    """Orchestrated sagas of *status* in a saga storage, in the current scope."""

    async def fetch(count: int, position: int) -> list[Row]:
        return await storage.list_sagas(status=SagaStatus(status), limit=count, offset=position)

    page = await scan(fetch, _is_user_saga, limit, offset)
    return [await _saga_row(storage, summary) for summary in page]


async def _log_saga_row(log: SagaLogStore, transaction: Transaction) -> Row:
    with tenant_scope(transaction.tenant_id):
        entries = await log.events(transaction.transaction_id)
    stops = [entry for entry in entries if entry.event_type in _STOP_EVENTS]
    payload = dict(stops[-1].payload) if stops else {}
    return {
        "saga_id": transaction.transaction_id,
        "saga_name": transaction.flow,
        "tenant_id": transaction.tenant_id,
        "status": transaction.status,
        "failed_step": payload.get("failed_step"),
        "error": _error(payload),
        "undoable": _undoable(payload) if transaction.status == "forward_recovery" else None,
        "stopped_at": _iso(transaction.updated_at),
    }


async def list_sagas_from_log(log: SagaLogStore, status: str, limit: int, offset: int) -> list[Row]:
    """Orchestrated sagas of *status* on the unified saga log, in the current scope."""
    found = await log.list_transactions(
        coordination="orchestrated", status=status, limit=limit + offset
    )
    return [await _log_saga_row(log, transaction) for transaction in found[offset:]]


# -- choreographed transactions -----------------------------------------------------------


def _transaction_row(
    transaction: TransactionStatus, status: str, flow: str | None, stopped: object
) -> Row:
    failure = transaction.failure or {}
    stops = open_stops(transaction) if status == "forward_recovery" else []
    if stops:  # no failure was reported: it waits for a person (#906)
        failure = {**stops[-1], "reason": stop_error(stops[-1])}
    return {
        "correlation_id": transaction.correlation_id,
        "flow": flow,
        "tenant_id": transaction.tenant_id,
        "status": status,
        "failed_participant": failure.get("participant"),
        "failed_event_type": failure.get("failed_event_type"),
        "error": failure.get("reason"),
        "stopped_at": transaction.ended_at or _iso(stopped),
        "open_stops": [stop.get("stop_id") for stop in stops],
    }


async def _tracker_row(storage: SagaStorage, summary: Row) -> Row:
    tenant = _row_tenant(summary)
    with tenant_scope(tenant):
        record = await storage.load_saga_state(summary["saga_id"]) or {}
    context = record.get("context") or {"correlation_id": summary["saga_id"]}
    transaction = TransactionStatus.from_dict({**context, "tenant_id": tenant})
    return _transaction_row(transaction, summary["status"], None, summary.get("updated_at"))


async def list_transactions(
    storage: SagaStorage, status: str, limit: int, offset: int
) -> list[Row]:
    """Choreographed transactions of *status* a tracker keeps in a saga storage."""

    async def fetch(count: int, position: int) -> list[Row]:
        return await storage.list_sagas(
            status=SagaStatus(status), saga_name=RECORD_NAME, limit=count, offset=position
        )

    # Some backends match the name as a pattern: keep the tracker's records only.
    page = await scan(fetch, lambda row: row.get("saga_name") == RECORD_NAME, limit, offset)
    return [await _tracker_row(storage, summary) for summary in page]


async def _log_transaction_row(log: SagaLogStore, transaction: Transaction) -> Row:
    with tenant_scope(transaction.tenant_id):
        folded = await status_from_log(log, transaction.transaction_id)
    folded = folded or TransactionStatus(transaction.transaction_id)
    folded.tenant_id = transaction.tenant_id
    if transaction.ended_at is not None:
        folded.ended_at = transaction.ended_at.isoformat()
    return _transaction_row(folded, transaction.status, transaction.flow, transaction.updated_at)


async def list_transactions_from_log(
    log: SagaLogStore, status: str, limit: int, offset: int
) -> list[Row]:
    """Choreographed transactions of *status* on the unified saga log, in the current scope."""
    found = await log.list_transactions(
        coordination="choreographed", status=status, limit=limit + offset
    )
    return [await _log_transaction_row(log, transaction) for transaction in found[offset:]]


# -- output -------------------------------------------------------------------------------


def render(rows: list[Row], fields: tuple[str, ...]) -> str:
    """*rows* as a table with a header, one row per line, ``-`` for a missing value."""
    header = [_HEADERS.get(field, field.replace("_", " ").upper()) for field in fields]
    cells = [[str(row.get(field) or "-") for field in fields] for row in rows]
    widths = [max(len(line[i]) for line in [header, *cells]) for i in range(len(fields))]
    return "\n".join(
        "  ".join(value.ljust(width) for value, width in zip(line, widths, strict=True)).rstrip()
        for line in [header, *cells]
    )


def emit(rows: list[Row], fields: tuple[str, ...], as_json: bool, limit: int, offset: int) -> None:
    """Print *rows*: a JSON list, or a table and a hint when the page may continue."""
    if as_json:
        click.echo(json.dumps(rows, indent=2, sort_keys=True, default=str))
    elif not rows:
        click.echo("Nothing found." if offset == 0 else f"Nothing after the first {offset}.")
    else:
        click.echo(render(rows, fields))
        if len(rows) == limit:
            click.echo(f"More may follow: --offset {offset + limit}")


def listing_options(command: Callable[..., Any]) -> Callable[..., Any]:
    """``--tenant``, ``--all-tenants``, ``--limit``, ``--offset`` and ``--json``."""
    options = [
        click.option("--tenant", default=DEFAULT_TENANT, show_default=True, help="Tenant to list."),
        click.option(
            "--all-tenants",
            is_flag=True,
            help="List every tenant's (each row names its tenant). Not with --tenant.",
        ),
        click.option(
            "--limit",
            type=click.IntRange(min=1, max=1000),
            default=50,
            show_default=True,
            help="Rows to print.",
        ),
        click.option(
            "--offset",
            type=click.IntRange(min=0),
            default=0,
            show_default=True,
            help="Rows to skip, for the next page.",
        ),
        click.option("--json", "as_json", is_flag=True, help="Print a JSON list, for scripts."),
    ]
    for option in reversed(options):
        command = option(command)
    return command


def check_scope(tenant: str, all_tenants: bool) -> None:
    """Refuse ``--all-tenants`` with a ``--tenant`` other than the default."""
    if all_tenants and tenant != DEFAULT_TENANT:
        msg = "Give --tenant or --all-tenants, not both"
        raise click.UsageError(msg)
