"""``SagaSummaryProjection``: a saga's state, rebuilt from its events (ADR-033, #57).

Applying a saga's events in order gives its status, the outcome of each step
and the failure, if any. The projection is also what the event store saves as
a snapshot, so loading a long stream only replays the events after the latest
snapshot (:func:`load_projection`).

It is defined in :mod:`sagaz.core.storage.event_store._summary`, so that the
event-store recorder in ``sagaz.core`` does not import this package (#776); import
it from here.
"""

from sagaz.core.storage.event_store._summary import (
    COMPENSATING,
    COMPLETED,
    ENDED,
    EXECUTING,
    FAILED,
    FORWARD_RECOVERY,
    PARTIALLY_COMMITTED,
    PENDING,
    ROLLED_BACK,
    SKIPPED,
    SagaSummaryProjection,
    StepSummary,
    build_projection,
    load_projection,
)

__all__ = [
    "COMPENSATING",
    "COMPLETED",
    "ENDED",
    "EXECUTING",
    "FAILED",
    "FORWARD_RECOVERY",
    "PARTIALLY_COMMITTED",
    "PENDING",
    "ROLLED_BACK",
    "SKIPPED",
    "SagaSummaryProjection",
    "StepSummary",
    "build_projection",
    "load_projection",
]
