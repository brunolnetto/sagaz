"""Resolve a saga stopped for forward recovery: a person settles it (#717, #835).

docs/reference/forward-recovery.md, "Resolving". ``SagaResolved`` ends the saga in the
status its ``resolution`` names (``completed`` or ``partially_committed``), without
running a step: the saga log's adapter records it and moves the transaction in one
version-checked ``LogWrite``, and refuses a transaction that is not in
``forward_recovery``, so one operator wins.

The CLI calls :func:`resolve_stored` with the log it opened; ``Saga.resolve`` with the
saga's configured one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sagaz.core.events import RESOLUTIONS, SagaResolved

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore


def check_resolution(resolution: str, replayed_as: str | None) -> None:
    """Refuse a resolution that names no ending status, before anything is recorded."""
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
    event_store: SagaLogEventStore | None = None,
) -> SagaResolved:
    """Resolve *saga_id*, stopped in ``forward_recovery``, as *resolution*.

    *event_store* is the saga log's adapter. Raises ``NotAwaitingRecoveryError`` unless
    the saga is in ``forward_recovery`` (or its parent ``ConcurrencyError``, when another
    operator won between the read and the write) and ``ValueError`` for an unknown saga,
    resolution or a missing log.
    """
    check_resolution(resolution, replayed_as)
    if event_store is None:
        msg = "resolve needs the saga log the saga records on"
        raise ValueError(msg)
    fields: dict[str, Any] = {
        "resolution": resolution,
        "resolved_by": resolved_by,
        "note": note,
        "replayed_as": replayed_as,
    }
    transaction = await event_store.log.get_transaction(saga_id)
    if transaction is None:
        msg = f"no stored state for saga {saga_id}"
        raise ValueError(msg)
    event = SagaResolved(
        saga_id, saga_name=transaction.flow, tenant_id=transaction.tenant_id, **fields
    )
    stored = await event_store.append(event)  # the guard refuses a loser
    return stored if isinstance(stored, SagaResolved) else event
