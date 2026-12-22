"""``sagaz saga show <id>``: look a saga run up in storage (#538).

``sagaz saga list --status <status>``: the sagas in a status, such as the ones that
stopped after a pivot and wait for a person (#674).

``sagaz saga pending | resume | resolve <id>``: decide on a saga stopped for forward
recovery (#717, #835; :mod:`sagaz.cli._recovery_cmds`).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import click

from sagaz.cli import _listing, _recovery_cmds
from sagaz.cli._url_option import RenamedOption
from sagaz.core.tenant import DEFAULT_TENANT, TenantError, tenant_scope
from sagaz.core.types import SagaStatus


@click.group(name="saga")
def saga_cli() -> None:
    """Look up saga runs stored by a saga storage."""


@saga_cli.command(name="show")
@click.argument("saga_id")
@click.option(
    "--storage-url",
    envvar="SAGAZ_STORAGE_URL",
    required=True,
    help="Saga storage URL, e.g. postgresql://..., sqlite:///sagas.db, redis://... "
    "(env: SAGAZ_STORAGE_URL)",
)
@click.option("--tenant", default=DEFAULT_TENANT, show_default=True, help="Tenant scope.")
@click.option("--json", "as_json", is_flag=True, help="Print the stored record as JSON.")
def show_cmd(saga_id: str, storage_url: str, tenant: str, as_json: bool) -> None:
    """Show a saga run: its status, each step's status and error, and its context."""
    record = asyncio.run(_load(storage_url, saga_id, tenant))
    if record is None:
        msg = f"no saga {saga_id!r} in {_redacted(storage_url)}"
        raise click.ClickException(msg)
    if as_json:
        click.echo(json.dumps(record, indent=2, default=str))
        return
    click.echo(_render(record))


@saga_cli.command(name="list")
@click.option(
    "--status",
    required=True,
    type=click.Choice([status.value for status in SagaStatus]),
    help="List the sagas in this status: partially_committed and forward_recovery wait "
    "for a person.",
)
@click.option(
    "--storage-url",
    envvar="SAGAZ_STORAGE_URL",
    metavar="URL",
    help="Saga storage URL (env: SAGAZ_STORAGE_URL).",
)
@click.option(
    "--saga-log-url",
    "--saga-log",
    "saga_log",
    cls=RenamedOption,
    envvar="SAGAZ_SAGA_LOG_URL",
    metavar="URL",
    help="Read the unified saga log instead, for sagas with storage_layout='unified' "
    "(env: SAGAZ_SAGA_LOG_URL).",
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
    """List the sagas in STATUS, with the step that failed and when they stopped."""
    _listing.check_scope(tenant, all_tenants)
    if not (saga_log or storage_url):
        msg = "Give --storage-url (saga storage) or --saga-log-url (unified saga log)"
        raise click.UsageError(msg)
    try:
        rows = asyncio.run(_list(storage_url, saga_log, status, tenant, all_tenants, limit, offset))
    except TenantError as error:
        raise click.ClickException(str(error)) from error
    _listing.emit(rows, _listing.SAGA_FIELDS, as_json, limit, offset)


saga_cli.add_command(_recovery_cmds.pending_cmd)
saga_cli.add_command(_recovery_cmds.resume_cmd)
saga_cli.add_command(_recovery_cmds.resolve_cmd)
saga_cli.add_command(_recovery_cmds.compensate_cmd)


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
                return await _listing.list_sagas_from_log(log, status, limit, offset)
    from sagaz.core.storage import create_storage_manager

    async with create_storage_manager(url=storage_url) as manager:
        with _listing.listing_scope(tenant, all_tenants):
            return await _listing.list_sagas(manager.saga, status, limit, offset)


async def _load(url: str, saga_id: str, tenant: str) -> dict[str, Any] | None:
    from sagaz.core.storage import create_storage_manager

    manager = create_storage_manager(url)
    await manager.initialize()
    try:
        with tenant_scope(tenant):
            return await manager.saga.load_saga_state(saga_id)
    finally:
        await manager.close()


def _render(record: dict[str, Any]) -> str:
    lines = [
        f"{'saga':<11}{record.get('saga_id')}  ({record.get('saga_name')})",
        f"{'status':<11}{record.get('status')}",
    ]
    lines += [
        f"{field.replace('_', ' '):<11}{record[field]}"
        for field in ("created_at", "updated_at")
        if record.get(field)
    ]
    lines += _stop_lines(record)
    lines += _step_lines(record.get("steps") or [])
    context = {
        k: v for k, v in (record.get("context") or {}).items() if not str(k).startswith("__")
    }
    if context:
        lines.append(f"{'context':<11}" + json.dumps(context, default=str))
    return "\n".join(lines)


def _stop_lines(record: dict[str, Any]) -> list[str]:
    """Where a saga waiting for a person stopped, and whether it can still be undone."""
    stop = (record.get("metadata") or {}).get("forward_recovery")
    if record.get("status") != "forward_recovery" or not isinstance(stop, dict):
        return []
    if stop.get("reversible") is True:
        choices = "resume, resolve or compensate it (no pivot completed)"
    else:
        choices = "resume or resolve it (a pivot completed)"
    return [f"{'stopped at':<11}{stop.get('failed_step')}: {choices}"]


def _step_lines(steps: list[dict[str, Any]]) -> list[str]:
    if not steps:
        return []
    width = max(len(str(step.get("name", ""))) for step in steps)
    return ["steps", *(_step_line(step, width) for step in steps)]


def _step_line(step: dict[str, Any], width: int) -> str:
    line = f"  {step.get('name', '')!s:<{width}}  {step.get('status', '')}"
    if step.get("retry_count"):
        line += f"  (retries: {step['retry_count']})"
    if step.get("error"):
        line += f"  error: {step['error']}"
    return line


def _redacted(url: str) -> str:
    """The URL without its password, for messages."""
    if "@" not in url or "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    credentials, host = rest.rsplit("@", 1)
    user = credentials.split(":", 1)[0]
    return f"{scheme}://{user}:***@{host}" if ":" in credentials else url
