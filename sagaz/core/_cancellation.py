"""A cancelled saga compensates before it raises ``CancelledError`` (#969, #988).

Shared by both engines: ``Saga.run()`` and the classic ``Saga.execute()``.

Cancelling the task that awaits ``saga.run()`` (a client that disconnects, a shutdown,
an ``asyncio.timeout`` around it) stops the steps still running, as a failure would. The
saga then compensates the steps that completed, stores its outcome, tells the listeners,
and ``run()`` raises ``CancelledError``.

That ending runs where a cancellation cannot interrupt it: a compensation already
running finishes, and so do the ones after it. A second cancellation does not stop them
either. ``run()`` raises ``CancelledError`` once they ended, so a cancelled ``run()`` may
take as long as its compensations, which their own timeouts bound. A step the
cancellation interrupted did not complete, so it is not compensated.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Iterable
from typing import Any, TypeVar

T = TypeVar("T")


async def uninterrupted(work: Coroutine[Any, Any, T]) -> T:
    """Await *work* to its end, whatever cancels the caller meanwhile.

    Raises:
        asyncio.CancelledError: the caller was cancelled while *work* ran: raised once
            it ended, instead of its result.
    """
    task = asyncio.ensure_future(work)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.done():  # the work itself was cancelled
                raise
            cancelled = True
            continue
        break
    if cancelled:
        raise asyncio.CancelledError
    return result


def raise_interruption(results: Iterable[object]) -> None:
    """Raise the first of *results* that is a ``BaseException`` but not an ``Exception``.

    For ``gather(..., return_exceptions=True)`` over compensations: an error is logged and
    the others go on, but ``SystemExit`` or ``KeyboardInterrupt`` must end the
    compensation, not pass for a compensated step (#969).
    """
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, Exception):
            raise result
