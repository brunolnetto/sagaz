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

import asyncio
import contextlib
import contextvars
import logging
from collections import OrderedDict, deque
from typing import TYPE_CHECKING

import sagaz.core._checks as _checks
from sagaz.choreography._transaction_hooks import Call, Change, call, plan

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.choreography._observe import Listeners

logger = logging.getLogger("sagaz.choreography")

INLINE = "inline"
QUEUED = "queued"
#: Announcements (one per observed status change) pending before ``observe()`` waits.
DEFAULT_LISTENER_QUEUE_SIZE = 1000
#: Seconds ``stop()`` waits for the queued announcements to be made.
DEFAULT_LISTENER_DRAIN_TIMEOUT = 10.0

#: Set in the worker, and so in the tasks a listener starts: they never wait for room.
_IN_LISTENER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "sagaz_tracker_listener", default=False
)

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


class ListenerDispatch:
    """Calls the tracker's listeners for each change, inline or through a bounded queue."""

    def __init__(
        self,
        listeners: Listeners,
        mode: str = INLINE,
        queue_size: int = DEFAULT_LISTENER_QUEUE_SIZE,
        drain_timeout: float | None = DEFAULT_LISTENER_DRAIN_TIMEOUT,
    ) -> None:
        if mode not in (INLINE, QUEUED):
            msg = f"listener_dispatch must be {INLINE!r} or {QUEUED!r}, not {mode!r}"
            raise ValueError(msg)
        self.mode = mode
        self.queue_size = _checks.number("listener_queue_size", queue_size, integer=True)
        self.drain_timeout = _checks.number(
            "listener_drain_timeout", drain_timeout, inclusive=True, optional=True
        )
        self._listeners = listeners
        # Transactions whose start was announced: a redelivered first event is not.
        self.announced: OrderedDict[str, None] = OrderedDict()
        self._pending: deque[list[Call]] = deque()
        self._busy = False  # the worker is making an announcement
        self._changed = asyncio.Condition()
        self._worker: asyncio.Task[None] | None = None

    @property
    def depth(self) -> int:
        """Announcements queued or being made."""
        return len(self._pending) + self._busy

    async def submit(self, change: Change) -> None:
        """Announce *change*: now (inline), or queued, waiting while the queue is full."""
        calls = plan(self.announced, change)
        if not calls:
            return
        if self.mode == INLINE:
            await call(self._listeners, calls)
            return
        self._pending.append(calls)  # before any await: the order is the observed one
        if self._worker is None:
            self._worker = asyncio.create_task(
                self._run(), name="sagaz-tracker-listeners", context=contextvars.Context()
            )
        async with self._changed:
            self._changed.notify_all()
            if len(self._pending) <= self.queue_size or _IN_LISTENER.get():
                return
            if LISTENER_WAITS is not None:
                LISTENER_WAITS.inc()
            await self._changed.wait_for(self._has_room)

    def _has_room(self) -> bool:
        return len(self._pending) <= self.queue_size or self._worker is None

    async def _run(self) -> None:
        _IN_LISTENER.set(True)
        while True:
            async with self._changed:
                await self._changed.wait_for(lambda: bool(self._pending))
                calls = self._pending.popleft()
                self._busy = True
                self._changed.notify_all()  # room for a waiting observe()
            await call(self._listeners, calls)
            async with self._changed:
                self._busy = False
                self._changed.notify_all()  # maybe drained, for stop()

    async def stop(self) -> int:
        """Drain the queue, for up to the drain timeout; return how many were discarded."""
        worker = self._worker
        if worker is None:
            return 0
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(self.drain_timeout), self._changed:
                await self._changed.wait_for(lambda: not self.depth)
        discarded = self.depth
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        self._worker = None
        if discarded:
            hooks = [hook for calls in self._pending for hook, _ in calls]
            logger.warning(
                "Tracker stopped with %d listener announcement(s) not made after %ss: %s",
                discarded,
                self.drain_timeout,
                ", ".join(hooks) or "one in progress",
            )
            if LISTENER_DISCARDED is not None:
                LISTENER_DISCARDED.inc(discarded)
        self._pending.clear()
        self._busy = False
        async with self._changed:
            self._changed.notify_all()  # observe() calls still waiting return
        return discarded
