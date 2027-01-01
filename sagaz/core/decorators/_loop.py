"""The clock, the ids and the asyncio primitives the orchestration engines share (ADR-046).

The 3.x engine and the asyncio shell of the kernel (#1118) read the wall clock, mint a
run's id, start tasks, wait for them and pause through these functions only, so each kind
of side effect has one site in the package (``scripts/check_side_effects.py``) and one
place to inject a stand-in later.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Coroutine, Iterable
from datetime import UTC, datetime
from typing import Any, TypeVar

T = TypeVar("T")


def wall_now() -> datetime:
    """The wall clock, in UTC."""
    return datetime.now(UTC)


def new_run_id() -> str:
    """A new run's id: the root id of ADR-046 section 5, from outside the kernel."""
    return str(uuid.uuid4())


def spawn(coroutine: Coroutine[Any, Any, T]) -> asyncio.Task[T]:
    """Run *coroutine* as a task on the running loop."""
    return asyncio.ensure_future(coroutine)


async def wait(
    tasks: Iterable[asyncio.Future[Any]],
    *,
    timeout: float | None = None,
    return_when: str = asyncio.ALL_COMPLETED,
) -> tuple[set[asyncio.Future[Any]], set[asyncio.Future[Any]]]:
    """``asyncio.wait``: the tasks done and the tasks pending."""
    return await asyncio.wait(list(tasks), timeout=timeout, return_when=return_when)


async def pause(seconds: float) -> None:
    """Sleep *seconds* on the running loop."""
    await asyncio.sleep(seconds)


async def alarm(seconds: float) -> None:
    """Return after *seconds*, as ``asyncio.wait_for``'s timeout does: with no sleep."""
    done = asyncio.get_running_loop().create_future()
    handle = asyncio.get_running_loop().call_later(seconds, done.set_result, None)
    try:
        await done
    finally:
        handle.cancel()
