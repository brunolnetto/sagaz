"""Resolve a saga stopped for forward recovery: a person settles it (#717, #835).

docs/reference/saga-lifecycle.md, "Resolving". ``SagaResolved`` ends the saga in the
status its ``resolution`` names (``completed`` or ``partially_committed``), without
running a step, on whichever layout is the saga's authority:

- **The unified saga log:** the adapter records ``SagaResolved`` and moves the
  transaction in one version-checked ``LogWrite``; it refuses a transaction that is not
  in ``forward_recovery``, so one operator wins. A classic record kept beside it follows.
- **The classic saga storage:** the decision is claimed first (:mod:`._recovery_claim`),
  then the record moves to the resolution's status, with the decision in its
  ``metadata.resolved``. An ADR-033 event store records ``SagaResolved`` after it.

The CLI calls :func:`resolve_stored` with the stores it opened; ``Saga.resolve`` with
the saga's configured ones.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import sagaz.core.decorators._recovery_claim as _claim
import sagaz.core.decorators._stored_run as _stored
from sagaz.core.events import RESOLUTIONS, SagaResolved
from sagaz.core.storage.saga_log._model import NotAwaitingRecoveryError
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.storage.event_store import SagaEventStore
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

#: The ``metadata`` key of a classic record that holds the resolution.
RESOLVED = "resolved"


def check_resolution(resolution: str, replayed_as: str | None) -> None:
    """Refuse a resolution that names no ending status, before anything is claimed."""
    if resolution not in RESOLUTIONS:
        msg = f"resolution must be one of {RESOLUTIONS}, not {resolution!r}"
        raise ValueError(msg)
    if replayed_as is not None and not isinstance(replayed_as, str):
        msg = f"replayed_as must be a saga id (str) or None, got {type(replayed_as).__name__}"
        raise TypeError(msg)


async def resolve_stored(
    saga_id: str,
    *,
    resolution: str,
    resolved_by: str,
    note: str = "",
    replayed_as: str | None = None,
    storage: SagaStorage | None = None,
    event_store: SagaEventStore | None = None,
    required: bool = False,
    claim_lease: float | None = None,
) -> SagaResolved:
    """Resolve *saga_id*, stopped in ``forward_recovery``, as *resolution*.

    *event_store* is the unified saga log's adapter (the authority) or an ADR-033 event
    store (a history, recorded after the classic *storage*); *required* makes a failure
    to record in the latter an error. *claim_lease* is how long the claim on the classic
    storage holds (seconds; default ``DEFAULT_LEASE``). Raises ``NotAwaitingRecoveryError`` unless the
    saga is in ``forward_recovery`` (or its parent ``ConcurrencyError``, when another
    operator won between the read and the write) and ``ValueError`` for an unknown saga
    or resolution.
    """
    check_resolution(resolution, replayed_as)
    fields: dict[str, Any] = {
        "resolution": resolution,
        "resolved_by": resolved_by,
        "note": note,
        "replayed_as": replayed_as,
    }
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

    if isinstance(event_store, SagaLogEventStore):
        event = await _resolve_on_log(saga_id, event_store, fields)
        if storage is not None:
            await _follow_on_storage(storage, saga_id, fields)
        return event
    if storage is None:
        msg = "resolve needs SagaConfig.storage or storage_layout='unified'"
        raise ValueError(msg)
    saga_name = await _resolve_on_storage(storage, saga_id, fields, claim_lease)
    event = SagaResolved(saga_id, saga_name=saga_name, **fields)
    if event_store is not None:  # a history of what the claim decided, after it
        await _record_history(event_store, event, required=required)
    return event


async def _resolve_on_log(
    saga_id: str, event_store: SagaLogEventStore, fields: dict[str, Any]
) -> SagaResolved:
    transaction = await event_store.log.get_transaction(saga_id)
    if transaction is None:
        msg = f"no stored state for saga {saga_id}"
        raise ValueError(msg)
    event = SagaResolved(
        saga_id, saga_name=transaction.flow, tenant_id=transaction.tenant_id, **fields
    )
    stored = await event_store.append(event)  # the guard refuses a loser
    return stored if isinstance(stored, SagaResolved) else event


def _resolved_metadata(state: dict[str, Any], fields: dict[str, Any]) -> dict[str, Any]:
    resolved = {**fields, "resolved_at": datetime.now(UTC).isoformat()}
    return {**(state.get("metadata") or {}), RESOLVED: resolved}


async def _write_resolution(
    storage: SagaStorage, saga_id: str, state: dict[str, Any], fields: dict[str, Any]
) -> None:
    """Move the classic record to the resolution's status, keeping its steps and context."""
    configuration = state.get("configuration")
    if configuration == [_claim.status_of(state)]:  # the backend's default: not a chart's
        configuration = None
    await storage.save_saga_state(
        saga_id,
        str(state.get("saga_name") or ""),
        SagaStatus(fields["resolution"]),
        _stored.from_record(state).records,  # times as datetimes: some load ISO strings
        dict(state.get("context") or {}),
        metadata=_resolved_metadata(state, fields),
        configuration=configuration,
    )


async def _resolve_on_storage(
    storage: SagaStorage, saga_id: str, fields: dict[str, Any], lease: float | None
) -> str:
    """Claim the stop, then move the record; the claim is given back if nothing moved."""
    claim = await _claim.RecoveryClaim.acquire(
        storage, saga_id, decision="resolve", by=fields["resolved_by"], lease=lease
    )
    try:
        state = await _claim.awaiting(storage, saga_id)
        await claim.fence()  # still the newest claim, within its lease
        await _write_resolution(storage, saga_id, state, fields)
    finally:
        await claim.finish()
    return str(state.get("saga_name") or "")


async def _follow_on_storage(storage: SagaStorage, saga_id: str, fields: dict[str, Any]) -> None:
    """The classic record kept beside the unified log follows it, if it waits too."""
    try:
        state = await _claim.awaiting(storage, saga_id)
    except (ValueError, NotAwaitingRecoveryError):
        return  # the log is the authority: a record it does not wait on is left as it is
    await _write_resolution(storage, saga_id, state, fields)


async def _record_history(store: SagaEventStore, event: SagaResolved, *, required: bool) -> None:
    from sagaz.core.storage.event_store.recorder import SagaEventRecorder

    recorder = SagaEventRecorder(store, event.saga_id, event.saga_name, required=required)
    await recorder.open()
    await recorder.record(event)
