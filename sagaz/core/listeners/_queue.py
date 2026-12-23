"""A bounded queue that calls listeners off the hot path (#740, #851).

``listener_dispatch="queued"`` hands listener calls to one worker task through a bounded
FIFO queue, so the step, handler or observation that made them goes on at once:

- **Order.** Calls are appended before anything is awaited, so they run in the order
  they were made: a saga's or a transaction's hooks in order, one call at a time.
- **Exactly once.** A call is queued once, with its arguments taken then; it is never
  dropped while the queue runs.
- **Backpressure.** When more than ``queue_size`` calls are pending, the caller waits
  until the worker makes room, which slows the work instead of losing calls. The wait
  is bounded by the listeners: each async call is cut at the listener timeout. A call a
  listener makes while it runs does not wait for room (that would deadlock).
- **Stop.** :meth:`ListenerQueue.stop` waits up to ``drain_timeout`` seconds for the
  queue to drain, then cancels the worker, logs what it discards and counts it.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

import sagaz.core._checks as _checks

if TYPE_CHECKING:
    import prometheus_client

logger = logging.getLogger("sagaz.listeners")

INLINE = "inline"
QUEUED = "queued"
#: Calls pending before a caller waits for room.
DEFAULT_LISTENER_QUEUE_SIZE = 1000
#: Seconds ``stop()`` waits for the queued calls to be made.
DEFAULT_LISTENER_DRAIN_TIMEOUT = 10.0

#: Set in a worker, and so in the tasks a listener starts: they never wait for room.
IN_LISTENER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "sagaz_listener_worker", default=False
)

QUEUE_WAITS: prometheus_client.Counter | None
QUEUE_DISCARDED: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    QUEUE_WAITS = Counter(
        "sagaz_listener_queue_waits_total",
        "Listener calls that waited for room in a full listener queue (#851)",
        ["queue"],
    )
    QUEUE_DISCARDED = Counter(
        "sagaz_listener_queue_discarded_total",
        "Listener calls discarded because a listener queue's stop timed out draining (#851)",
        ["queue"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    QUEUE_WAITS = QUEUE_DISCARDED = None

Run = Callable[[], Awaitable[None]]


def check_mode(mode: str) -> str:
    if mode not in (INLINE, QUEUED):
        msg = f"listener_dispatch must be {INLINE!r} or {QUEUED!r}, not {mode!r}"
        raise ValueError(msg)
    return mode


class ListenerQueue:
    """One worker that runs listener calls in order, behind a bounded queue.

    *name* labels its metrics; *on_wait* and *on_discard* replace them (the tracker
    keeps the counters it had before #851).
    """

    def __init__(
        self,
        name: str,
        queue_size: int = DEFAULT_LISTENER_QUEUE_SIZE,
        drain_timeout: float | None = DEFAULT_LISTENER_DRAIN_TIMEOUT,
        *,
        noun: str = "call(s)",
        on_wait: Callable[[], None] | None = None,
        on_discard: Callable[[int], None] | None = None,
    ) -> None:
        self.name, self.noun = name, noun
        self.queue_size = _checks.number("listener_queue_size", queue_size, integer=True)
        self.drain_timeout = _checks.number(
            "listener_drain_timeout", drain_timeout, inclusive=True, optional=True
        )
        self._on_wait, self._on_discard = on_wait or self._count_wait, on_discard or self._count
        self._pending: deque[tuple[str, Run]] = deque()
        self._busy = False  # the worker is making a call
        self._changed = asyncio.Condition()
        self._worker: asyncio.Task[None] | None = None

    @property
    def depth(self) -> int:
        """Calls queued or being made."""
        return len(self._pending) + self._busy

    async def put(self, what: str, run: Run) -> None:
        """Queue *run* (*what* names it in logs), waiting while the queue is full."""
        self._pending.append((what, run))  # before any await: the order is the caller's
        if self._worker is None:
            self._worker = asyncio.create_task(
                self._run(), name=f"sagaz-{self.name}-listeners", context=contextvars.Context()
            )
        async with self._changed:
            self._changed.notify_all()
            if len(self._pending) <= self.queue_size or IN_LISTENER.get():
                return
            self._on_wait()
            await self._changed.wait_for(self._has_room)

    def _has_room(self) -> bool:
        return len(self._pending) <= self.queue_size or self._worker is None

    async def _run(self) -> None:
        IN_LISTENER.set(True)
        while True:
            async with self._changed:
                await self._changed.wait_for(lambda: bool(self._pending))
                _, run = self._pending.popleft()
                self._busy = True
                self._changed.notify_all()  # room for a waiting caller
            await run()
            async with self._changed:
                self._busy = False
                self._changed.notify_all()  # maybe drained, for stop()

    async def drain(self) -> None:
        """Wait until every queued call was made (no timeout)."""
        if self._worker is not None:
            async with self._changed:
                await self._changed.wait_for(lambda: not self.depth)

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
            names = [what for what, _ in self._pending]
            logger.warning(
                "%s stopped with %d listener %s not made after %ss: %s",
                self.name,
                discarded,
                self.noun,
                self.drain_timeout,
                ", ".join(names) or "one in progress",
            )
            self._on_discard(discarded)
        self._pending.clear()
        self._busy = False
        async with self._changed:
            self._changed.notify_all()  # callers still waiting return
        return discarded

    def _count_wait(self) -> None:
        if QUEUE_WAITS is not None:
            QUEUE_WAITS.labels(queue=self.name).inc()

    def _count(self, discarded: int) -> None:
        if QUEUE_DISCARDED is not None:
            QUEUE_DISCARDED.labels(queue=self.name).inc(discarded)


def config_queue(config: object) -> ListenerQueue | None:
    """The queue orchestrated sagas on *config* call their listeners through, if queued.

    One per ``SagaConfig``, made on first use (#851): its calls keep the order of every
    saga that uses the configuration. ``drain_listeners(config)`` waits for them.
    """
    if getattr(config, "listener_dispatch", INLINE) != QUEUED:
        return None
    queue: ListenerQueue | None = getattr(config, "_listener_queue", None)
    if queue is None:
        size = getattr(config, "listener_queue_size", DEFAULT_LISTENER_QUEUE_SIZE)
        drain = getattr(config, "listener_drain_timeout", DEFAULT_LISTENER_DRAIN_TIMEOUT)
        queue = ListenerQueue("saga", size, drain)
        object.__setattr__(config, "_listener_queue", queue)
    return queue


async def drain_listeners(config: object, *, stop: bool = False) -> int:
    """Wait until the listener calls queued on *config* are made; with *stop*, stop it.

    Returns how many calls ``stop`` discarded (0 without it).
    """
    queue: ListenerQueue | None = getattr(config, "_listener_queue", None)
    if queue is None:
        return 0
    if stop:
        return await queue.stop()
    await queue.drain()
    return 0
