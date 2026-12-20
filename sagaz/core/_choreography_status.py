"""The statuses of a choreographed transaction (ADR-029), shared by the tracker and
its listener hooks. Import them from :mod:`sagaz.choreography.tracker`.

They are defined in ``sagaz.core`` so that the saga-log migration reads a tracker
record without importing ``sagaz.choreography`` (#776)."""

from __future__ import annotations

#: Saga name of the records the tracker writes, and of its listener hooks (#563).
RECORD_NAME = "choreography"

EXECUTING, COMPLETED, COMPENSATING, ROLLED_BACK, FAILED = (
    "executing",
    "completed",
    "compensating",
    "rolled_back",
    "failed",
)
#: Compensated after a pivot: what could be undone was, the rest stays done (#571).
PARTIALLY_COMMITTED = "partially_committed"
#: A handler stopped after a pivot and waits for a person (#665): open, not ended.
FORWARD_RECOVERY = "forward_recovery"
#: The statuses a transaction does not leave.
ENDED = (COMPLETED, ROLLED_BACK, PARTIALLY_COMMITTED, FAILED)

#: A rolled-back transaction's status before 2.6.0, when choreography named it apart
#: from orchestration (#572). Still read, never written.
OLD_ROLLED_BACK = "compensated"


def transaction_status(value: str) -> str:
    """*value*, with the pre-2.6.0 ``"compensated"`` read as ``"rolled_back"`` (#572).

    A transaction that was undone is ``rolled_back`` in both coordination styles;
    ``compensated`` is a step's (or a participant's) status.
    """
    return ROLLED_BACK if value == OLD_ROLLED_BACK else value
