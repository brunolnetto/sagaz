"""How long a ``ChoreographyTracker`` keeps a transaction in memory (#739).

A tracker keeps state per transaction in memory: the whole status without a store, the
fold of the log on the unified saga log (#738). An executing transaction needs it; an
ended one (``ENDED``: completed, rolled back, partially committed or failed) only for
the events that may still arrive late (time-axes.md). So an ended transaction is
dropped ``retention_grace`` seconds after the tracker saw it end, on the tracker's
clock (``_lateness.utcnow``), and earlier when more than ``max_transactions`` are held:
the one that ended first leaves first. Neither ever drops a transaction that has not
ended, nor one with an observation in progress.

What a later event of a dropped transaction does depends on where the status lives:

- **Unified saga log and saga storage.** The status is read back from the log or the
  store, so the event is folded as if nothing had been dropped: the same status, and no
  second ``on_saga_start`` (the start is the transaction's first event, and the
  announced set still holds it).
- **In memory.** Nothing else holds the status, so the tracker remembers, for the last
  :data:`EVICTED_LIMIT` transactions it dropped, how each ended. An event of one of them
  is not folded: it is logged, and the transaction keeps the status it ended with. It is
  never taken for a new transaction, so it announces nothing. A grace at least as long
  as the participants' allowed lateness (and their holds, #817) lets the facts that
  still change an ended status, such as a compensation answering a late completion, be
  folded before the transaction is dropped.
"""

from __future__ import annotations

import logging
import weakref
from collections import OrderedDict
from collections.abc import Callable, Hashable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Generic, TypeVar

import sagaz.core._checks as _checks
from sagaz.choreography._status import ENDED

if TYPE_CHECKING:
    import prometheus_client

logger = logging.getLogger("sagaz.choreography")

#: Seconds an ended transaction stays in memory, for its late events.
DEFAULT_RETENTION_GRACE = 300.0
#: Transactions a tracker holds in memory before ended ones leave early.
DEFAULT_MAX_TRANSACTIONS = 10_000
#: Dropped transactions whose end an in-memory tracker remembers, for their late events.
EVICTED_LIMIT = 100_000

TRACKED: prometheus_client.Gauge | None

try:
    from prometheus_client import Gauge

    TRACKED = Gauge(
        "sagaz_choreography_tracker_transactions",
        "Transactions the choreography trackers of the process hold in memory "
        "(statuses or log folds)",
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    TRACKED = None

K = TypeVar("K", bound=Hashable)


def grace(value: timedelta | float | None) -> timedelta | None:
    """*retention_grace* as a ``timedelta`` (``None``: only the bound drops); not negative."""
    if value is None:
        return None
    seconds = value.total_seconds() if isinstance(value, timedelta) else value
    _checks.number("retention_grace", seconds, inclusive=True)  # 0: at the next event
    return value if isinstance(value, timedelta) else timedelta(seconds=value)


class Retention(Generic[K]):
    """Which ended transactions to drop, and how the dropped ones ended."""

    def __init__(
        self,
        retention_grace: timedelta | float | None = DEFAULT_RETENTION_GRACE,
        max_transactions: int = DEFAULT_MAX_TRANSACTIONS,
    ) -> None:
        self.grace = grace(retention_grace)
        self.max_transactions = _checks.number("max_transactions", max_transactions, integer=True)
        # Ended transactions still held, by when the tracker saw them end (oldest first).
        self._ended: OrderedDict[K, datetime] = OrderedDict()
        # Dropped transactions and the status each ended with (in memory only).
        self._evicted: OrderedDict[K, str] = OrderedDict()

    def note(self, key: K, status: str, now: datetime) -> None:
        """Record *key*'s *status* after an event: ended since *now*, or not ended."""
        if status not in ENDED:
            self._ended.pop(key, None)  # a late compensation reopened it, or still running
        elif key not in self._ended:
            self._ended[key] = now

    def due(self, held: int, now: datetime, busy: Callable[[K], bool]) -> list[K]:
        """The ended transactions to drop now, of the *held* ones; never a *busy* one.

        Those ended for longer than the grace, then, while more than ``max_transactions``
        are held, the next to have ended. A busy one at the front waits for the next call.
        """
        dropped: list[K] = []
        while self._ended:
            key, since = next(iter(self._ended.items()))
            over = max(held - len(dropped), len(self._ended)) > self.max_transactions
            expired = self.grace is not None and now - since >= self.grace
            if not (over or expired) or busy(key):
                break
            del self._ended[key]
            dropped.append(key)
        return dropped

    def evicted(self, key: K, status: str) -> None:
        """Remember that *key* was dropped after it ended with *status*."""
        self._evicted[key] = status
        while len(self._evicted) > EVICTED_LIMIT:
            self._evicted.popitem(last=False)

    def ended_with(self, key: K) -> str | None:
        """The status *key* ended with, if it was dropped (and is still remembered)."""
        status = self._evicted.get(key)
        if status is not None:
            self._evicted.move_to_end(key)
        return status


def late(correlation_id: str, status: str) -> None:
    """Log an event of a transaction dropped from memory, not folded (#739)."""
    logger.warning(
        "Tracker ignored an event of transaction %s, which ended %s and left memory after its "
        "retention grace; raise retention_grace to fold such late events",
        correlation_id,
        status,
    )


#: What each live tracker of the process holds, by its retention: the gauge is their sum,
#: so that partitioned trackers in one process (#741) are all counted. A tracker that is
#: garbage collected leaves the sum.
_HELD: weakref.WeakKeyDictionary[object, int] = weakref.WeakKeyDictionary()


def gauge(owner: object, held: int) -> None:
    """Record that *owner*'s tracker holds *held* transactions; set the gauge to the sum."""
    if TRACKED is None:
        return
    _HELD[owner] = held
    TRACKED.set(sum(_HELD.values()))
