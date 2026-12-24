"""The 2.x tracker's saga records: ``ChoreographyTracker(bus, storage=...)`` (removed in 3.0).

A 2.x tracker saved each transaction's status as a saga record named ``choreography``, in
the transaction's tenant, with the status in ``context``. ``sagaz migrate unify`` and the
analytics over a 2.x saga storage still read those records; :func:`save_statuses` writes
them as the 2.x tracker did, from statuses a 3.0 tracker folded in memory.
"""

from __future__ import annotations

from collections.abc import Iterable

from sagaz.choreography._fold import stored_events
from sagaz.choreography.tracker import TransactionStatus
from sagaz.core.storage.interfaces import SagaStorage
from sagaz.core.tenant import tenant_scope
from sagaz.core.types import SagaStatus

#: The saga name of the 2.x tracker's records.
RECORD_NAME = "choreography"


async def save_status(
    storage: SagaStorage, status: TransactionStatus, completion_events: Iterable[str] = ()
) -> None:
    """Save *status* as the 2.x tracker's record (its ``_save``), in its tenant."""
    context = {
        **status.to_dict(),
        "events": stored_events(status.events, frozenset(completion_events)),
    }
    with tenant_scope(status.tenant_id):
        await storage.save_saga_state(
            status.correlation_id, RECORD_NAME, SagaStatus(status.status), [], context
        )


async def save_statuses(storage: SagaStorage, statuses: Iterable[TransactionStatus]) -> None:
    for status in statuses:
        await save_status(storage, status)
