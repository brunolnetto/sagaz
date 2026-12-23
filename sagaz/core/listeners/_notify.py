"""Calling listeners without letting them hold up a saga (#563, #633).

Listeners run on the hot path: an orchestrated step, a choreography handler or the
choreography tracker's observation of an event waits for them. So both coordination
styles call them through :func:`notify`, which logs and skips a listener that raises,
and cancels, logs and skips an async listener call slower than the timeout. With a
queue (``listener_dispatch="queued"``, #851), :func:`notify` only queues the call, with
its arguments taken now, and a worker makes it (``sagaz.core.listeners._queue``).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

import sagaz.core._checks as _checks

if TYPE_CHECKING:
    from sagaz.core.listeners._base import SagaListener
    from sagaz.core.listeners._queue import ListenerQueue

logger = logging.getLogger("sagaz.listeners")

#: Seconds an async listener call may take before it is skipped.
DEFAULT_LISTENER_TIMEOUT = 5.0


class Listeners:
    """``SagaListener`` instances, and how long each call may take.

    An async listener call that takes longer than *timeout* seconds is cancelled,
    logged and skipped, as one that raises is. ``None`` waits as long as it takes. A
    synchronous listener cannot be interrupted.
    """

    __slots__ = ("items", "queue", "timeout")

    def __init__(
        self,
        items: Iterable[SagaListener] = (),
        timeout: float | None = DEFAULT_LISTENER_TIMEOUT,
        queue: ListenerQueue | None = None,
    ) -> None:
        self.items: list[SagaListener] = list(items)
        self.timeout = _checks.number("listener_timeout", timeout, optional=True)
        #: Where calls go when ``listener_dispatch="queued"`` (#851); ``None``: inline.
        self.queue = queue

    def __bool__(self) -> bool:
        return bool(self.items)


async def notify(listeners: Listeners, hook: str, *args: object) -> None:
    """Call *hook* on every listener; one that raises or is too slow is logged and skipped.

    With a queue, the call is queued (its dict arguments copied now) and made later.
    """
    if listeners.queue is not None and listeners.items:
        taken = tuple(dict(arg) if isinstance(arg, dict) else arg for arg in args)
        await listeners.queue.put(hook, lambda: notify_now(listeners, hook, *taken))
        return
    await notify_now(listeners, hook, *args)


async def notify_now(listeners: Listeners, hook: str, *args: object) -> None:
    """Call *hook* on every listener now."""
    for listener in listeners.items:
        try:
            method = getattr(listener, hook, None)
            if method is None:
                continue
            result = method(*args)
            if inspect.isawaitable(result):
                async with asyncio.timeout(listeners.timeout):
                    await result
        except TimeoutError:
            name = f"{type(listener).__name__}.{hook}"
            logger.warning("Listener %s took longer than %ss: skipped", name, listeners.timeout)
        except Exception as error:
            logger.warning("Listener %s.%s error: %s", type(listener).__name__, hook, error)
