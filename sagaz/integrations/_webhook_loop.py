"""
The event loop the synchronous integrations (Flask, Django) run sagaz on.

A WSGI view has no event loop, and the sagas a webhook triggers keep running after
``fire_event`` returns (the trigger engine starts them as tasks). Running each call on a
private loop closed right after would abandon those sagas. Instead, every call goes to one
long-lived loop running in a daemon thread owned by this module:

* :func:`run_sync` runs a coroutine there and blocks the calling (request) thread until it
  returns, so a view can still answer 202 before the sagas it started finish;
* :func:`submit` schedules a coroutine there without waiting (fire-and-forget).

The loop is started lazily, restarted if its thread is gone (as in a forked worker), and
shut down at interpreter exit: running work gets a grace period, then is cancelled.
``asyncio.run_coroutine_threadsafe`` is thread-safe, so any number of WSGI threads can
share the loop. Storage clients bound to a loop (such as asyncpg pools) are always used
from the same one.
"""

from __future__ import annotations

import asyncio
import atexit
import threading
from collections.abc import Coroutine
from concurrent.futures import Future
from typing import Any, TypeVar

from sagaz.core.logger import get_logger

logger = get_logger(__name__)

T = TypeVar("T")

#: Name of the thread running the loop.
THREAD_NAME = "sagaz-integration-loop"

#: Seconds running work is given to finish at exit before it is cancelled.
SHUTDOWN_GRACE_SECONDS = 10.0

_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None
_thread: threading.Thread | None = None
_atexit_registered = False


def _running_loop() -> asyncio.AbstractEventLoop:
    """The loop thread's loop, started if it is not running."""
    global _loop, _thread, _atexit_registered
    with _lock:
        if _loop is None or _thread is None or not _thread.is_alive():
            _loop = asyncio.new_event_loop()
            _thread = threading.Thread(target=_loop.run_forever, name=THREAD_NAME, daemon=True)
            _thread.start()
            if not _atexit_registered:
                atexit.register(shutdown)
                _atexit_registered = True
        return _loop


def submit(coro: Coroutine[Any, Any, T]) -> Future[T]:
    """Schedule ``coro`` on the loop thread and return its future, without waiting."""
    return asyncio.run_coroutine_threadsafe(coro, _running_loop())


def run_sync(coro: Coroutine[Any, Any, T]) -> T:
    """Run ``coro`` on the loop thread and wait for its result (for the sync frameworks)."""
    if threading.current_thread() is _thread:
        msg = "run_sync cannot be called from the integration loop thread (it would deadlock)"
        raise RuntimeError(msg)
    return submit(coro).result()


async def _drain(timeout: float) -> None:
    """Wait up to ``timeout`` seconds for the loop's other tasks, then cancel the rest."""
    tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
    if not tasks:
        return
    _, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    if pending:
        logger.warning(f"Cancelled {len(pending)} unfinished task(s) at integration shutdown")
        await asyncio.wait(pending)


def shutdown(timeout: float = SHUTDOWN_GRACE_SECONDS) -> None:
    """Let running work finish (up to ``timeout`` seconds), then stop and close the loop.

    Registered with :mod:`atexit`; a later call to :func:`run_sync` or :func:`submit`
    starts a new loop.
    """
    global _loop, _thread
    with _lock:
        loop, thread = _loop, _thread
        _loop = _thread = None
    if loop is None or thread is None or not thread.is_alive():
        return
    try:
        asyncio.run_coroutine_threadsafe(_drain(timeout), loop).result(timeout + 5)
    except Exception as e:
        logger.warning(f"Integration loop did not drain cleanly: {e}")
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    if not thread.is_alive():
        loop.close()
