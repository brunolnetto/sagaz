"""How the ``ChoreographyTracker`` calls its listeners: inline or through a queue (#740).

``inline`` (the default) calls the hooks inside ``observe()``, as since #563: a slow
listener slows the observation of every event, up to ``listener_timeout`` per call.

``queued`` hands them to one worker task through a bounded FIFO queue, so
``observe()`` returns once the status is recorded:

- **Order.** ``observe()`` plans a change's hooks and appends them before it awaits
  anything, so they run in the order the changes were recorded: a transaction's start
  before its completion or failure, and one listener call at a time.
- **Exactly once.** Each status change is planned once, when it is observed, with its
  arguments taken then; a queued announcement is never dropped while the tracker runs.
- **Backpressure.** When more than ``listener_queue_size`` announcements are pending,
  ``observe()`` waits until the worker makes room, which slows the bus consumer instead
  of losing announcements. The wait is bounded by the listeners: each async call is cut
  at ``listener_timeout``. A listener's own events, observed while it runs, do not wait
  for it (that would deadlock).
- **Stop.** ``stop()`` waits up to ``listener_drain_timeout`` seconds for the queue to
  drain, then cancels the worker, logs what it discards and counts it.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from typing import TYPE_CHECKING

from sagaz.choreography._transaction_hooks import Change, call, plan
from sagaz.core.listeners._queue import (
    DEFAULT_LISTENER_DRAIN_TIMEOUT,
    DEFAULT_LISTENER_QUEUE_SIZE,
    INLINE,
    QUEUED,
    ListenerQueue,
    check_mode,
)

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.choreography._observe import Listeners

__all__ = [
    "DEFAULT_LISTENER_DRAIN_TIMEOUT",
    "DEFAULT_LISTENER_QUEUE_SIZE",
    "INLINE",
    "QUEUED",
    "ListenerDispatch",
]

logger = logging.getLogger("sagaz.choreography")

LISTENER_WAITS: prometheus_client.Counter | None
LISTENER_DISCARDED: prometheus_client.Counter | None

try:
    from prometheus_client import Counter

    LISTENER_WAITS = Counter(
        "sagaz_choreography_listener_waits_total",
        "Tracker observations that waited for room in the full listener queue",
    )
    LISTENER_DISCARDED = Counter(
        "sagaz_choreography_listener_discarded_total",
        "Tracker announcements discarded because stop() timed out draining the queue",
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    LISTENER_WAITS = LISTENER_DISCARDED = None


def _waited() -> None:
    if LISTENER_WAITS is not None:
        LISTENER_WAITS.inc()


def _discarded(count: int) -> None:
    if LISTENER_DISCARDED is not None:
        LISTENER_DISCARDED.inc(count)


class ListenerDispatch:
    """Calls the tracker's listeners for each change, inline or through a bounded queue."""

    def __init__(
        self,
        listeners: Listeners,
        mode: str = INLINE,
        queue_size: int = DEFAULT_LISTENER_QUEUE_SIZE,
        drain_timeout: float | None = DEFAULT_LISTENER_DRAIN_TIMEOUT,
    ) -> None:
        self.mode = check_mode(mode)
        self._queue = ListenerQueue(
            "Tracker",
            queue_size,
            drain_timeout,
            noun="announcement(s)",
            on_wait=_waited,
            on_discard=_discarded,
        )
        self.queue_size, self.drain_timeout = self._queue.queue_size, self._queue.drain_timeout
        self._listeners = listeners
        # Transactions whose start was announced: a redelivered first event is not.
        self.announced: OrderedDict[str, None] = OrderedDict()

    @property
    def depth(self) -> int:
        """Announcements queued or being made."""
        return self._queue.depth

    async def submit(self, change: Change) -> None:
        """Announce *change*: now (inline), or queued, waiting while the queue is full."""
        calls = plan(self.announced, change)
        if not calls:
            return
        if self.mode == INLINE:
            await call(self._listeners, calls)
            return
        hooks = ", ".join(hook for hook, _ in calls)
        await self._queue.put(hooks, lambda: call(self._listeners, calls))

    async def stop(self) -> int:
        """Drain the queue, for up to the drain timeout; return how many were discarded."""
        return await self._queue.stop()
