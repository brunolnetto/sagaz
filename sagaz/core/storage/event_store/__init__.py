"""The ADR-033 view of a saga's events (#57), read from the unified saga log (ADR-041).

Every saga records its events on the saga log. :class:`SagaEventStore` is the interface
of an event stream with snapshots; :class:`~sagaz.core.storage.saga_log.event_store.SagaLogEventStore`
implements it over the log, for projections and ``sagaz event-log``. The 2.x event store
backends and their ``saga_events`` tables were removed in 3.0.0: ``sagaz migrate unify``
copies those tables into the log.
"""

from sagaz.core.storage.event_store._base import SagaEventStore, SagaSnapshot
from sagaz.core.storage.event_store.recorder import (
    DEFAULT_SNAPSHOT_THRESHOLD,
    SagaEventRecorder,
    event_sourcing_settings,
    recording_required,
)

__all__ = [
    "DEFAULT_SNAPSHOT_THRESHOLD",
    "SagaEventRecorder",
    "SagaEventStore",
    "SagaSnapshot",
    "event_sourcing_settings",
    "recording_required",
]
