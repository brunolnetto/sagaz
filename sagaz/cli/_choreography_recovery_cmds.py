"""``sagaz choreography resume | resolve``: answer a transaction that stopped (#908).

``sagaz choreography list --status forward_recovery`` gives the transactions that wait,
and ``sagaz choreography status`` their open stops, each with its id. Both commands here
publish a request on the choreography's event bus, where the participant that stopped
carries it out, and wait for its answer. They need no code and no access to its state.

The bus connects as ``create_event_bus`` does, from the ``SAGAZ_BUS_*`` variables, as an
observer: it takes no event from a service's consumer group.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import click

from sagaz.choreography._operating import ask, resolve_request, resume_request
from sagaz.choreography.buses import BusBackend, create_event_bus
from sagaz.cli._recovery_cmds import _BY, _NOTE, _TENANT
from sagaz.core.events import RESOLUTIONS
from sagaz.core.exceptions import MissingDependencyError
from sagaz.core.storage.saga_log import NotAwaitingRecoveryError
from sagaz.core.tenant import TenantError, tenant_scope

if TYPE_CHECKING:
    from collections.abc import Callable

    from sagaz.choreography.events import Event

#: The buses that reach another process.
_BACKENDS = tuple(b.value for b in BusBackend if b is not BusBackend.MEMORY)

_BUS = click.option(
    "--bus",
    "backend",
    required=True,
    envvar="SAGAZ_BUS",
    type=click.Choice(_BACKENDS),
    help="The choreography's event bus, connected from its SAGAZ_BUS_* variables (env: SAGAZ_BUS).",
)
_WAIT = click.option(
    "--wait",
    type=click.FloatRange(min=0, min_open=True),
    default=30.0,
    show_default=True,
    metavar="SECONDS",
    help="How long to wait for the participant's answer.",
)
_NO_WAIT = click.option("--no-wait", is_flag=True, help="Publish the request and return.")
_JSON = click.option("--json", "as_json", is_flag=True, help="Print the answer as JSON.")


@click.command(name="resume")
@click.argument("correlation_id")
@click.argument("stop_id")
@click.option(
    "--data",
    "data_json",
    metavar="JSON",
    help='Merged over the data of the event the handler failed, e.g. \'{"carrier": "backup"}\'.',
)
@click.option("--skip", is_flag=True, help="Do not run the handler: its work was done outside.")
@click.option(
    "--emit",
    multiple=True,
    metavar="TYPE[=JSON]",
    help="With --skip: an event to publish in the handler's place, with its data (repeatable).",
)
@_BY
@_NOTE
@_BUS
@_TENANT
@_WAIT
@_NO_WAIT
@_JSON
def resume_cmd(
    correlation_id: str,
    stop_id: str,
    data_json: str | None,
    skip: bool,
    emit: tuple[str, ...],
    by: str,
    note: str,
    backend: str,
    tenant: str,
    wait: float,
    no_wait: bool,
    as_json: bool,
) -> None:
    """Run the handler stopped on STOP_ID, of transaction CORRELATION_ID, again, or skip it."""
    data = None if data_json is None else _object("--data", data_json)
    events = [_emitted(given) for given in emit]
    answer = _request(
        lambda: resume_request(
            correlation_id,
            stop_id,
            data_update=data,
            skip=skip,
            emit=events,
            resumed_by=by,
            note=note,
        ),
        backend,
        tenant,
        None if no_wait else wait,
    )
    _show(answer, as_json, f"stop {stop_id} of transaction {correlation_id}", "resumed")


@click.command(name="resolve")
@click.argument("correlation_id")
@click.option(
    "--resolution",
    required=True,
    type=click.Choice(RESOLUTIONS),
    help="The status it ends in: completed (the work was done outside sagaz or by a replay) "
    "or partially_committed (it is left undone).",
)
@click.option(
    "--replayed-as", metavar="CORRELATION_ID", help="The replay that did the remaining work."
)
@_BY
@_NOTE
@_BUS
@_TENANT
@_WAIT
@_NO_WAIT
@_JSON
def resolve_cmd(
    correlation_id: str,
    resolution: str,
    replayed_as: str | None,
    by: str,
    note: str,
    backend: str,
    tenant: str,
    wait: float,
    no_wait: bool,
    as_json: bool,
) -> None:
    """End CORRELATION_ID, stopped in forward_recovery, without running a handler."""
    answer = _request(
        lambda: resolve_request(
            correlation_id,
            resolution=resolution,
            resolved_by=by,
            note=note,
            replayed_as=replayed_as,
        ),
        backend,
        tenant,
        None if no_wait else wait,
    )
    _show(answer, as_json, f"transaction {correlation_id}", f"resolved: {resolution}")


def _request(
    build: Callable[[], Event], backend: str, tenant: str, wait: float | None
) -> tuple[Event, bool]:
    """Publish the request on the bus: the answer, or the request if none is awaited."""
    try:
        return asyncio.run(_sent(build, backend, tenant, wait)), wait is not None
    except (
        MissingDependencyError,
        NotAwaitingRecoveryError,
        OSError,  # TimeoutError and a broker that cannot be reached
        TenantError,
        ValueError,
    ) as error:
        raise click.ClickException(str(error)) from error


async def _sent(build: Callable[[], Event], backend: str, tenant: str, wait: float | None) -> Event:
    with tenant_scope(tenant):
        request = build()
        bus: Any = create_event_bus(backend, observer=True)
        try:
            await bus.start()
        except Exception as error:  # each client library raises its own
            msg = f"cannot connect to the {backend} bus: {error}"
            raise click.ClickException(msg) from error
        try:
            return await ask(bus, request, bus.publish, wait)
        finally:
            await bus.stop()


def _show(answered: tuple[Event, bool], as_json: bool, what: str, done: str) -> None:
    event, answer = answered
    if as_json:
        click.echo(json.dumps(event.to_dict(), indent=2, sort_keys=True))
    elif answer:
        click.echo(f"{what} {done} (by {event.data.get('participant')})")
    else:
        click.echo(f"{what}: request {event.event_id} published, not waiting for the answer")


def _emitted(given: str) -> tuple[str, dict[str, Any]]:
    event_type, _, data = given.partition("=")
    return event_type, _object("--emit", data) if data else {}


def _object(option: str, given: str) -> dict[str, Any]:
    try:
        value = json.loads(given)
    except json.JSONDecodeError as error:
        msg = f"{option} is not JSON: {error}"
        raise click.BadParameter(msg) from error
    if not isinstance(value, dict):
        msg = f"{option} must be a JSON object"
        raise click.BadParameter(msg)
    return value
