"""Declaring a participant's forward recovery handlers (#665, ADR-045 section 1).

A participant declares at most one recovery handler per handled event type, next to the
handler and its compensation: ``@forward_recovery(event_type)`` on a method, asked as
``method(event, error)``, or ``on(event_type, handler, recover=fn)``, asked as
``fn(event, error, participant)``. A recovery handler for an event type the participant
does not handle, or two for one event type, is a ``SagaDefinitionError``.

Recovery is local policy: ``Role`` does not declare it, so adding or removing one changes
no other participant's obligation. What the recovery handler emits obeys the emission
rules of the failed handler (``emits=`` and its role), and is never the handler's action:
it is not recorded for compensation, and it does not announce the handler's pivot.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from sagaz.choreography.decorators import DEFAULT_RECOVERY, call_maybe_async, get_recovery
from sagaz.core.exceptions import SagaDefinitionError

if TYPE_CHECKING:
    from sagaz.choreography.events import Event

#: True while a recovery handler runs, in its context only (#665).
_asking: ContextVar[bool] = ContextVar("sagaz_choreography_recovering", default=False)


@dataclass(frozen=True)
class Recovery:
    """A recovery handler: *ask* is ``(event, error) -> answer``, sync or async."""

    ask: Callable[[Event, Exception], Awaitable[object]]
    max_retries: int
    timeout_seconds: float
    what: str


class Participant(Protocol):
    """What declaring a recovery handler reads of a ``ChoreographedSaga``."""

    name: str
    _handlers: dict[str, Any]
    _compensators: dict[str, Any]
    _recovers: dict[str, Any]


def discover(saga: Participant, method: Callable[..., Any]) -> None:
    """Add *method* as a recovery handler if ``@forward_recovery`` marked it."""
    declared = get_recovery(method)
    if declared is None:
        return
    event_type, max_retries, timeout_seconds = declared

    async def ask(event: Event, error: Exception) -> object:
        return await call_maybe_async(method, event, error)

    _add(saga, event_type, Recovery(ask, max_retries, timeout_seconds, method.__name__))


def add(saga: Participant, event_type: str, fn: Callable[..., Any]) -> None:
    """Add *fn* as the recovery handler of *event_type*: ``on(..., recover=fn)``.

    A function marked with ``@forward_recovery`` keeps its settings, and must name
    *event_type*; a plain one gets the defaults (3 retries, 30 seconds).
    """
    declared = get_recovery(fn)
    named, max_retries, timeout_seconds = declared or (event_type, *DEFAULT_RECOVERY)
    if named != event_type:
        msg = f"{saga.name}: recover= of {event_type!r} is a forward recovery of {named!r}"
        raise SagaDefinitionError(msg)

    async def ask(event: Event, error: Exception) -> object:
        return await call_maybe_async(fn, event, error, saga)

    what = getattr(fn, "__name__", repr(fn))
    _add(saga, event_type, Recovery(ask, max_retries, timeout_seconds, what))


def _add(saga: Participant, event_type: str, recovery: Recovery) -> None:
    if event_type in saga._recovers:
        msg = (
            f"{saga.name} has two forward recovery handlers for event type {event_type!r} "
            f"(the second: {recovery.what})"
        )
        raise SagaDefinitionError(msg)
    saga._recovers[event_type] = recovery


def check(saga: Participant) -> None:
    """Refuse a recovery handler of an event type *saga* does not handle."""
    for event_type, recovery in saga._recovers.items():
        if event_type not in saga._handlers:
            msg = (
                f"{saga.name} has a forward recovery handler for {event_type!r} "
                f"({recovery.what}) but no handler of it"
            )
            raise SagaDefinitionError(msg)


def of(saga: Participant, event_type: str) -> Recovery | None:
    """The recovery handler of the handler that runs for *event_type*, or None."""
    key = event_type if event_type in saga._handlers else "*"
    recovery = saga._recovers.get(key)
    return recovery if isinstance(recovery, Recovery) else None


def asking() -> bool:
    """True inside a recovery handler: what it emits is not its handler's action."""
    return _asking.get()


@contextmanager
def in_its_place() -> Iterator[None]:
    """What is emitted inside stands for the handler, as a recovery handler's does (#907)."""
    token = _asking.set(True)
    try:
        yield
    finally:
        _asking.reset(token)


def remembers(saga: Participant, cause: Event | None) -> bool:
    """True if an ``emit()`` in *cause*'s handler records the handler's action as done."""
    if cause is None or not cause.saga_id or asking():
        return False
    return cause.event_type in saga._compensators


async def ask(recovery: Recovery, event: Event, error: Exception) -> object:
    """*recovery*'s answer to *error* on *event*, within its timeout (raises otherwise)."""
    with in_its_place():
        return await asyncio.wait_for(recovery.ask(event, error), recovery.timeout_seconds)
