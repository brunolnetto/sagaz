"""``sagaz event-log``: a saga's event stream as a timeline (ADR-033, #57)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import TYPE_CHECKING, Any

import click

from sagaz.cli._url_option import RenamedOption
from sagaz.core.events import SagaEvent
from sagaz.core.tenant import DEFAULT_TENANT, tenant_scope

if TYPE_CHECKING:
    from sagaz.core.storage.event_store import SagaEventStore
    from sagaz.core.storage.saga_log._model import Transaction
    from sagaz.projections import SagaSummaryProjection


def _store(url: str, layout: str) -> SagaEventStore:
    if layout == "unified":  # ADR-041: the event store is a view on the saga log
        from sagaz.core.storage.saga_log import create_saga_log_store
        from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

        return SagaLogEventStore(create_saga_log_store(url))
    from sagaz.core.storage.event_store import create_event_store

    return create_event_store(url)


async def _load(
    url: str, saga_id: str, tenant: str, layout: str = "classic"
) -> tuple[list[SagaEvent], Any]:
    from sagaz.projections import load_projection

    async with _store(url, layout) as store:
        with tenant_scope(tenant):
            return await store.load_stream(saga_id), await load_projection(store, saga_id)


async def _load_choreographed(url: str, saga_id: str, tenant: str) -> tuple[Any, list] | None:
    """A choreographed transaction and its events, or None for an orchestrated saga (#557).

    The event store view on the log reads orchestrated lifecycle events; a
    choreography's business events are read from the log directly.
    """
    from sagaz.core.storage.saga_log import create_saga_log_store
    from sagaz.core.storage.saga_log._model import Coordination

    async with create_saga_log_store(url) as log:
        with tenant_scope(tenant):
            transaction = await log.get_transaction(saga_id)
            if transaction is None or transaction.coordination != Coordination.CHOREOGRAPHED:
                return None
            return transaction, await log.events(saga_id)


def _show_choreographed(transaction: Transaction, events: list, as_json: bool) -> None:
    if as_json:
        document = {
            "transaction": dataclasses.asdict(transaction),
            "events": [dataclasses.asdict(event) for event in events],
        }
        click.echo(json.dumps(document, indent=2, sort_keys=True, default=str))
        return
    click.echo(
        f"Transaction {transaction.transaction_id} (choreographed flow {transaction.flow}, "
        f"tenant {transaction.tenant_id}): {transaction.status}"
    )
    for event in events:
        when = event.occurred_at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        source = event.source or "?"
        click.echo(f"  {event.sequence:>4}  {when}  {source:<18}  {event.event_type}".rstrip())


def _details(event: SagaEvent) -> str:
    payload = event.payload
    step = payload.get("step_name") or payload.get("failed_step")
    error = payload.get("error_message")
    parts = [step] if step else []
    if error:
        parts.append(f"{payload.get('error_type') or 'error'}: {error}")
    parts += _outcome(payload)
    if "duration_ms" in payload:
        parts.append(f"{payload['duration_ms']:.1f} ms")
    return "  ".join(parts)


def _outcome(payload: dict[str, Any]) -> list[str]:
    """What a pivot outcome adds (#721): the pivots kept and why recovery stopped.

    A resume or a resolution (#715) adds who decided, the skipped steps and the outcome.
    """
    parts = []
    if payload.get("pivot_steps"):
        parts.append("pivots " + ",".join(payload["pivot_steps"]))
    if payload.get("reason"):
        parts.append(f"{payload['reason']} after {payload.get('attempts', 0)} attempt(s)")
    if payload.get("skipped_steps"):
        parts.append("skipped " + ",".join(payload["skipped_steps"]))
    if payload.get("resolution"):
        parts.append(f"resolved {payload['resolution']}")
    if who := payload.get("resumed_by") or payload.get("resolved_by"):
        parts.append(f"by {who}")
    return parts


def _header(saga_id: str, state: SagaSummaryProjection) -> str:
    line = f"Saga {saga_id} ({state.saga_name or '?'}, tenant {state.tenant_id}): {state.status}"
    if state.awaiting_recovery:  # open: the run stopped, nothing was undone (#721)
        line += f" (stopped at {state.failed_step or '?'}, waiting for a person)"
    return line


@click.command("event-log")
@click.argument("saga_id")
@click.option(
    "--event-store-url",
    "--store-url",
    "store_url",
    cls=RenamedOption,
    envvar="SAGAZ_EVENT_STORE_URL",
    required=True,
    metavar="URL",
    help="Event store: postgresql://..., sqlite://<path> (env: SAGAZ_EVENT_STORE_URL).",
)
@click.option("--tenant", default=DEFAULT_TENANT, show_default=True, help="Tenant of the saga.")
@click.option("--json", "as_json", is_flag=True, help="Print the events and state as JSON.")
@click.option(
    "--layout",
    type=click.Choice(["classic", "unified", "legacy"]),
    default="classic",
    show_default=True,
    help="Read the ADR-033 event store (classic; 'legacy' is its former name) or the "
    "unified saga log (ADR-041).",
)
def event_log_cmd(saga_id: str, store_url: str, tenant: str, as_json: bool, layout: str) -> None:
    """Show every recorded event of the saga or choreographed transaction SAGA_ID."""
    if layout == "unified":
        choreographed = asyncio.run(_load_choreographed(store_url, saga_id, tenant))
        if choreographed is not None:
            _show_choreographed(*choreographed, as_json)
            return
    events, state = asyncio.run(_load(store_url, saga_id, tenant, layout))
    if not events:
        msg = f"No events for saga '{saga_id}' (tenant '{tenant}')"
        raise click.ClickException(msg)
    if as_json:
        document = {"events": [e.to_dict() for e in events], "state": state.to_dict()}
        click.echo(json.dumps(document, indent=2, sort_keys=True))
        return
    click.echo(_header(saga_id, state))
    for event in events:
        when = event.occurred_at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        click.echo(
            f"  {event.sequence:>4}  {when}  {event.event_type:<22}  {_details(event)}".rstrip()
        )
