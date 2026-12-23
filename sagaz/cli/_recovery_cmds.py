"""``sagaz saga resume | pending | resolve | compensate``: decide on a saga stopped for forward recovery.

Next to ``sagaz saga list --status forward_recovery`` (#674), which lists the sagas that
wait (docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve"):

- ``pending`` lists the steps a resume would run, and ``resume`` runs them, in the same
  run (#717). Both run the saga's code: ``--saga module:attr`` names the saga class (built
  with no arguments), an instance, or a factory that returns one; its configuration gives
  the storage.
- ``resolve`` settles the saga as ``completed`` or ``partially_committed`` without running
  a step (#835). It needs no code: ``--storage-url`` or ``--saga-log-url`` names where the
  saga is stored, or ``--saga`` uses the saga's configured stores.
- ``compensate`` undoes a saga stopped before any pivot completed (#974). It runs the
  saga's compensations, so it takes ``--saga``.

A request that loses to another operator, or for a saga that does not wait, is refused
with nothing recorded.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import inspect
import json
from typing import TYPE_CHECKING, Any, TypeVar

import click

from sagaz.core.events import RESOLUTIONS
from sagaz.core.exceptions import SagaFailedError
from sagaz.core.storage.saga_log import ConcurrencyError
from sagaz.core.tenant import DEFAULT_TENANT, TenantError, tenant_scope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine

    from sagaz.core.decorators import Saga

T = TypeVar("T")

_SAGA_HELP = (
    "The saga, as module:attr: its class (built with no arguments), an instance, or a "
    "factory returning one. Its configuration gives the storage."
)
_TENANT = click.option("--tenant", default=DEFAULT_TENANT, show_default=True, help="Tenant.")
_BY = click.option("--by", "by", required=True, help="Who decides, for the record.")
_NOTE = click.option("--note", default="", help="Why, for the record.")


def load_saga(path: str) -> Saga:
    """The saga *path* (``module:attr``) names: a class, an instance or a factory."""
    from sagaz.core.decorators import Saga

    module_name, _, attr = path.partition(":")
    if not module_name or not attr:
        msg = f"--saga takes module:attr, got {path!r}"
        raise click.UsageError(msg)
    target = getattr(importlib.import_module(module_name), attr)
    if isinstance(target, type) or (callable(target) and not isinstance(target, Saga)):
        target = target()
    if inspect.isawaitable(target):
        target = asyncio.run(_awaited(target))
    if not isinstance(target, Saga):
        msg = f"--saga {path} gives {type(target).__name__}, not a Saga"
        raise click.UsageError(msg)
    return target


async def _awaited(value: Awaitable[object]) -> object:
    return await value


def _decide(run: Callable[[], Coroutine[Any, Any, T]], saga: Saga | None = None) -> T:
    """Run an operator request; a refusal is an error message, not a traceback.

    ``ConcurrencyError`` covers ``NotAwaitingRecoveryError``, its subclass. The stores
    of *saga*'s configuration are closed before the event loop ends: an SQLite store's
    thread would otherwise report to a closed loop.
    """

    async def request() -> T:
        try:
            return await run()
        finally:
            if saga is not None:
                await _close_stores(saga)

    try:
        return asyncio.run(request())
    except (ConcurrencyError, ValueError, TypeError, TenantError) as error:
        raise click.ClickException(str(error)) from error


_STORES = ("storage", "saga_log", "outbox_storage", "snapshot_storage")


async def _close_stores(saga: Saga) -> None:
    from sagaz.core.storage.event_store.recorder import event_sourcing_settings

    config = saga._config
    stores = [getattr(config, name, None) for name in _STORES]
    settings = event_sourcing_settings(saga)  # the unified log a saga's Meta names
    if settings:
        stores += [settings[0], getattr(settings[0], "log", None)]
    closed: set[int] = set()
    for store in stores:
        close = getattr(store, "close", None)
        if store is None or id(store) in closed or not callable(close):
            continue
        closed.add(id(store))
        with contextlib.suppress(Exception):  # the request is done: closing is best effort
            result = close()
            if inspect.isawaitable(result):
                await result


@click.command(name="pending")
@click.argument("saga_id")
@click.option("--saga", "saga_path", required=True, metavar="MODULE:ATTR", help=_SAGA_HELP)
@_TENANT
@click.option("--json", "as_json", is_flag=True, help="Print the steps as a JSON list.")
def pending_cmd(saga_id: str, saga_path: str, tenant: str, as_json: bool) -> None:
    """List the steps `sagaz saga resume` would run for SAGA_ID, in order."""
    saga = load_saga(saga_path)
    steps = _decide(lambda: saga.pending_steps(saga_id, tenant=tenant), saga)
    click.echo(json.dumps(steps) if as_json else "\n".join(steps))


@click.command(name="resume")
@click.argument("saga_id")
@click.option("--saga", "saga_path", required=True, metavar="MODULE:ATTR", help=_SAGA_HELP)
@click.option(
    "--skip", multiple=True, metavar="STEP", help="A pending step not to run (repeatable)."
)
@click.option(
    "--context",
    "context_json",
    metavar="JSON",
    help='Merged over the stored context: the alternative the steps read, e.g. \'{"carrier": '
    '"backup"}\'.',
)
@_BY
@_NOTE
@_TENANT
@click.option("--json", "as_json", is_flag=True, help="Print the final context as JSON.")
def resume_cmd(
    saga_id: str,
    saga_path: str,
    skip: tuple[str, ...],
    context_json: str | None,
    by: str,
    note: str,
    tenant: str,
    as_json: bool,
) -> None:
    """Resume SAGA_ID, stopped in forward_recovery: its pending steps run, in the same run."""
    context = _context(context_json)
    saga = load_saga(saga_path)
    try:
        result = _decide(
            lambda: saga.resume_forward(
                saga_id, skip=skip, context=context, resumed_by=by, note=note, tenant=tenant
            ),
            saga,
        )
    except SagaFailedError as error:
        status = getattr(error.status, "value", error.status)
        msg = f"saga {saga_id} resumed, then ended {status}: {error.__cause__ or error}"
        raise click.ClickException(msg) from error
    if as_json:
        click.echo(json.dumps(result, indent=2, default=str))
        return
    click.echo(f"saga {saga_id} resumed and completed")


def _context(context_json: str | None) -> dict[str, Any] | None:
    if context_json is None:
        return None
    try:
        context = json.loads(context_json)
    except json.JSONDecodeError as error:
        msg = f"--context is not JSON: {error}"
        raise click.BadParameter(msg) from error
    if not isinstance(context, dict):
        msg = "--context must be a JSON object"
        raise click.BadParameter(msg)
    return context


@click.command(name="resolve")
@click.argument("saga_id")
@click.option(
    "--resolution",
    required=True,
    type=click.Choice(RESOLUTIONS),
    help="The status it ends in: completed (the work was done outside sagaz or by a replay) "
    "or partially_committed (it is left undone).",
)
@_BY
@_NOTE
@click.option("--replayed-as", metavar="SAGA_ID", help="The replay that did the remaining work.")
@click.option("--saga", "saga_path", metavar="MODULE:ATTR", help=_SAGA_HELP)
@click.option("--storage-url", envvar="SAGAZ_STORAGE_URL", metavar="URL", help="Saga storage URL.")
@click.option(
    "--saga-log-url",
    envvar="SAGAZ_SAGA_LOG_URL",
    metavar="URL",
    help="The unified saga log, for sagas with storage_layout='unified'.",
)
@_TENANT
def resolve_cmd(
    saga_id: str,
    resolution: str,
    by: str,
    note: str,
    replayed_as: str | None,
    saga_path: str | None,
    storage_url: str | None,
    saga_log_url: str | None,
    tenant: str,
) -> None:
    """Settle SAGA_ID, stopped in forward_recovery, without running a step."""
    fields: dict[str, Any] = {
        "resolution": resolution,
        "resolved_by": by,
        "note": note,
        "replayed_as": replayed_as,
    }
    if saga_path:
        saga = load_saga(saga_path)
        _decide(lambda: saga.resolve(saga_id, tenant=tenant, **fields), saga)
    elif saga_log_url or storage_url:
        _decide(lambda: _resolve_at(saga_id, storage_url, saga_log_url, tenant, fields))
    else:
        msg = "Give --saga, --storage-url (saga storage) or --saga-log-url (unified saga log)"
        raise click.UsageError(msg)
    click.echo(f"saga {saga_id} resolved: {resolution}")


async def _resolve_at(
    saga_id: str,
    storage_url: str | None,
    saga_log_url: str | None,
    tenant: str,
    fields: dict[str, Any],
) -> None:
    from sagaz.core.decorators._resolve import resolve_stored

    if saga_log_url:
        from sagaz.core.storage.saga_log import create_saga_log_store
        from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

        async with create_saga_log_store(saga_log_url) as log:
            with tenant_scope(tenant):
                await resolve_stored(saga_id, event_store=SagaLogEventStore(log), **fields)
        return
    from sagaz.core.storage import create_storage_manager

    async with create_storage_manager(url=storage_url) as manager:
        with tenant_scope(tenant):
            await resolve_stored(saga_id, storage=manager.saga, **fields)


@click.command(name="compensate")
@click.argument("saga_id")
@click.option("--saga", "saga_path", required=True, metavar="MODULE:ATTR", help=_SAGA_HELP)
@_BY
@_NOTE
@_TENANT
def compensate_cmd(saga_id: str, saga_path: str, by: str, note: str, tenant: str) -> None:
    """Compensate SAGA_ID, stopped in forward_recovery before any pivot completed."""
    saga = load_saga(saga_path)
    status = _decide(
        lambda: saga.compensate_stopped(saga_id, ordered_by=by, note=note, tenant=tenant), saga
    )
    click.echo(f"saga {saga_id} compensated: {getattr(status, 'value', status)}")
