"""Running a handler with its retries, its pivot notice and ``when="started"`` (#561, #1021).

The settings it reads (policies, caps, which compensations cover a started handler) are
in :mod:`._waits`, which imports no choreography module, so the decorators can use it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Protocol

import sagaz.choreography._roles as _roles
from sagaz.choreography._attempts import attempt
from sagaz.choreography._late import Late, announce_pivot

if TYPE_CHECKING:
    from sagaz.choreography._waits import Waits
    from sagaz.choreography.events import Event


class Handled(Late, _roles.Participant, Protocol):
    """What running a handler reads of a ``ChoreographedSaga`` (no import: no cycle)."""

    _waits: Waits

    async def _remember(self, event: Event) -> None: ...


async def run(
    saga: Handled,
    handler: Callable[[Event], Awaitable[object]],
    event: Event,
    max_retries: int,
    timeout_seconds: float | None,
    retry_backoff_base: float,
) -> None:
    """Run *event*'s handler with its retries, then announce a pivot that emitted nothing.

    A handler covered by ``when="started"`` that still raises is remembered as done
    first, so the transaction's compensation undoes it.
    """
    waits, kind = saga._waits, event.event_type
    try:
        await attempt(
            lambda: _roles.attempt(saga, handler, event),
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            retry_backoff_base=retry_backoff_base,
            what=f"{saga.name} handling {kind!r}",
            max_delay=waits.max_delay,
            policy=waits.policy(kind if kind in saga._handlers else "*"),
            counted=(saga.name, kind),
        )
        await announce_pivot(saga, event)
    except Exception:
        if kind in waits.started:
            await saga._remember(event)
        raise
