"""``sagaz choreography``: inspect and answer choreographed transactions (ADR-029, #56).

Reads what a :class:`~sagaz.choreography.ChoreographyTracker` saved in the saga
storage given by ``--storage-url`` (or ``SAGAZ_STORAGE_URL``). ``resume`` and ``resolve``
(:mod:`sagaz.cli._choreography_recovery_cmds`) answer one that stopped.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import click

from sagaz.choreography._status import COMPENSATING, ENDED, EXECUTING, FORWARD_RECOVERY
from sagaz.choreography._stops_fold import error, open_stops
from sagaz.choreography.tracker import TransactionStatus, load_status, stalled_view
from sagaz.cli import _choreography_map_cmd, _choreography_recovery_cmds, _listing
from sagaz.cli._url_option import RenamedOption
from sagaz.core.tenant import DEFAULT_TENANT, TenantError, tenant_scope

#: The statuses a tracker stores, for ``list --status``.
_STATUSES = (EXECUTING, COMPENSATING, FORWARD_RECOVERY, *ENDED)


async def _load_from_log(
    url: str, correlation_id: str, tenant: str, completion_events: tuple[str, ...]
) -> TransactionStatus | None:
    from sagaz.choreography.tracker import status_from_log
    from sagaz.core.storage.saga_log import create_saga_log_store

    async with create_saga_log_store(url) as log:
        with tenant_scope(tenant):
            return await status_from_log(log, correlation_id, completion_events)


async def _load(storage_url: str, correlation_id: str, tenant: str) -> TransactionStatus | None:
    from sagaz.core.storage import create_storage_manager

    async with create_storage_manager(url=storage_url) as manager:
        with tenant_scope(tenant):
            return await load_status(manager.saga, correlation_id)


def _describe(status: TransactionStatus) -> list[str]:
    lines = [
        f"Transaction {status.correlation_id} (tenant {status.tenant_id}): {status.status}",
        f"  participants: {', '.join(status.participants) or '-'}",
        f"  events: {max(status.event_count, len(status.events))}",
    ]
    if status.failure:
        failure = status.failure
        lines.append(
            f"  failed: {failure.get('participant')} on {failure.get('failed_event_type')}"
            f" ({failure.get('reason')})"
        )
    for stop in open_stops(status):
        lines.append(
            f"  stopped: {stop.get('participant')} on {stop.get('failed_event_type')}"
            f" ({stop.get('reason')}: {error(stop)}), stop {stop.get('stop_id')}"
        )
    for participant, report in sorted(status.compensated_by.items()):
        undone = ", ".join(report.get("undone") or []) or "nothing to undo"
        broken = report.get("failed") or []
        suffix = f"; compensation failed for {', '.join(broken)}" if broken else ""
        lines.append(f"  compensated by {participant}: {undone}{suffix}")
    return lines


@click.group("choreography")
def choreography_cli() -> None:
    """Inspect choreographed (event-driven) transactions, and answer those that stopped."""


choreography_cli.add_command(_choreography_recovery_cmds.resume_cmd)
choreography_cli.add_command(_choreography_recovery_cmds.resolve_cmd)
choreography_cli.add_command(_choreography_map_cmd.map_cmd)


@choreography_cli.command("status")
@click.argument("correlation_id")
@click.option(
    "--storage-url",
    envvar="SAGAZ_STORAGE_URL",
    metavar="URL",
    help="Saga storage the ChoreographyTracker writes to (env: SAGAZ_STORAGE_URL).",
)
@click.option(
    "--saga-log-url",
    "--saga-log",
    "saga_log",
    cls=RenamedOption,
    envvar="SAGAZ_SAGA_LOG_URL",
    metavar="URL",
    help="Read the status from the unified saga log instead (ADR-041).",
)
@click.option(
    "--completion-event",
    "completion_events",
    multiple=True,
    help="With --saga-log-url: an event type that completes the transaction (repeatable).",
)
@click.option(
    "--tenant", default=DEFAULT_TENANT, show_default=True, help="Tenant of the transaction."
)
@click.option("--json", "as_json", is_flag=True, help="Print the full status as JSON.")
@click.option(
    "--events", "show_events", is_flag=True, help="List every event seen, in causal order."
)
@click.option(
    "--stall-after",
    type=click.FloatRange(min=0),
    metavar="SECONDS",
    help="Report an executing transaction with no event for this long as stalled.",
)
def status_cmd(
    correlation_id: str,
    storage_url: str | None,
    saga_log: str | None,
    completion_events: tuple[str, ...],
    tenant: str,
    as_json: bool,
    show_events: bool,
    stall_after: float | None,
) -> None:
    """Show the aggregate status of the transaction CORRELATION_ID."""
    if saga_log:
        loaded = asyncio.run(_load_from_log(saga_log, correlation_id, tenant, completion_events))
    elif storage_url:
        loaded = asyncio.run(_load(storage_url, correlation_id, tenant))
    else:
        msg = "Give --storage-url (tracker records) or --saga-log-url (unified saga log)"
        raise click.UsageError(msg)
    status = stalled_view(loaded, stall_after)
    if status is None:
        msg = f"No choreographed transaction '{correlation_id}' for tenant '{tenant}'"
        raise click.ClickException(msg)
    if as_json:
        click.echo(json.dumps(status.to_dict(), indent=2, sort_keys=True))
        return
    for line in _describe(status):
        click.echo(line)
    if show_events:
        for event in status.events:  # in causal order (#748)
            pending = "  [cause pending]" if event.get("cause_pending") else ""
            source = event.get("source") or "-"
            click.echo(f"    {event['at']}  {event['event_type']}  ({source}){pending}")


@choreography_cli.command("list")
@click.option(
    "--status",
    required=True,
    type=click.Choice(_STATUSES),
    help="List the transactions in this status: partially_committed and forward_recovery "
    "wait for a person.",
)
@click.option(
    "--storage-url",
    envvar="SAGAZ_STORAGE_URL",
    metavar="URL",
    help="Saga storage the ChoreographyTracker writes to (env: SAGAZ_STORAGE_URL).",
)
@click.option(
    "--saga-log-url",
    "--saga-log",
    "saga_log",
    cls=RenamedOption,
    envvar="SAGAZ_SAGA_LOG_URL",
    metavar="URL",
    help="Read the unified saga log instead (ADR-041).",
)
@_listing.listing_options
def list_cmd(
    status: str,
    storage_url: str | None,
    saga_log: str | None,
    tenant: str,
    all_tenants: bool,
    limit: int,
    offset: int,
    as_json: bool,
) -> None:
    """List the choreographed transactions in STATUS, with the participant that failed."""
    _listing.check_scope(tenant, all_tenants)
    if not (saga_log or storage_url):
        msg = "Give --storage-url (tracker records) or --saga-log-url (unified saga log)"
        raise click.UsageError(msg)
    try:
        rows = asyncio.run(_list(storage_url, saga_log, status, tenant, all_tenants, limit, offset))
    except TenantError as error:
        raise click.ClickException(str(error)) from error
    _listing.emit(rows, _listing.TRANSACTION_FIELDS, as_json, limit, offset)


async def _list(
    storage_url: str | None,
    saga_log: str | None,
    status: str,
    tenant: str,
    all_tenants: bool,
    limit: int,
    offset: int,
) -> list[dict[str, Any]]:
    if saga_log:
        from sagaz.core.storage.saga_log import create_saga_log_store

        async with create_saga_log_store(saga_log) as log:
            with _listing.listing_scope(tenant, all_tenants):
                return await _listing.list_transactions_from_log(log, status, limit, offset)
    from sagaz.core.storage import create_storage_manager

    async with create_storage_manager(url=storage_url) as manager:
        with _listing.listing_scope(tenant, all_tenants):
            return await _listing.list_transactions(manager.saga, status, limit, offset)
