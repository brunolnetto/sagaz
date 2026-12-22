"""
@on_event decorator for ChoreographedSaga handler methods.
"""

from __future__ import annotations

import functools
import inspect
from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Any

import sagaz.choreography._join_names as _joins
import sagaz.choreography._waits as _waits
import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.retry import RetryPolicy as StepRetryPolicy

_HANDLER_ATTR = "_choreography_event_type"
_POLICY_ATTR = "_choreography_retry_policy"
_EMITS_ATTR = "_choreography_emits"
_PIVOT_ATTR = "_choreography_pivot"

#: A handler's ``(max_retries, timeout_seconds)``; ``None`` takes the engine's default.
RetryPolicy = tuple[int | None, float | None]


def declaration(
    event_type: object,
    *,
    max_retries: object,
    timeout_seconds: object,
    emits: object = None,
    **functions: object,
) -> frozenset[str] | None:
    """Check a handler's declaration; *emits* as a set (``None`` when not declared).

    Raises ``SagaDefinitionError`` where the participant is written (#731): an empty
    event type, a single string as *emits* (it would be read as its characters), a
    negative *max_retries*, a *timeout_seconds* that is not positive, or *functions*
    (``handler=``, ``compensation=``) that are not callable (a compensation may be
    ``None``, as may a ``recover``).
    """
    error = SagaDefinitionError
    _checks.text("event_type", event_type, error=error)
    where = f"handler of {event_type!r}:"
    for role, fn in functions.items():
        optional = role in ("compensation", "recover")
        _checks.function(f"{where} {role}", fn, optional=optional, error=error)
    _checks.number(
        f"{where} max_retries",
        max_retries,
        inclusive=True,
        integer=True,
        optional=True,
        error=error,
    )
    _checks.number(f"{where} timeout_seconds", timeout_seconds, optional=True, error=error)
    return None if emits is None else frozenset(_checks.texts(f"{where} emits", emits, error=error))


def on_event(
    event_type: str,
    *,
    max_retries: int | None = None,
    timeout_seconds: float | None = None,
    emits: Iterable[str] | None = None,
    pivot: bool = False,
    retry: StepRetryPolicy | None = None,
) -> Callable:
    """
    Mark an async method as an event handler for *event_type*.

    ``pivot=True`` makes it a point of no return (#571): once it completes, what the
    participants had done in the transaction is kept, whatever fails later.

    The decorated method must accept ``(self, event: Event) -> None``.

    Parameters
    ----------
    event_type:
        The event type string to listen for (e.g. ``"order.created"``).
        Use ``"*"`` to receive all events.
    max_retries:
        Attempts after the first one when the handler raises, with exponential
        backoff (#561). Default: the engine's ``default_max_retries`` (3).
    timeout_seconds:
        Time limit of one attempt. Default: the engine's ``default_timeout`` (60 s).
    emits:
        The event types the handler publishes with ``emit()`` (#565). Optional: it
        draws the handler's edges in ``ChoreographyEngine.to_mermaid()``, and an
        ``emit()`` of an undeclared type logs a warning. With an engine's
        ``choreography=``, the role's types apply and an undeclared one is refused (#757).
    retry:
        A :class:`~sagaz.RetryPolicy`, as for an orchestrated step (#1021): errors that
        are not retried, ``retry_after`` and a slow phase. Its ``max_retries`` takes
        precedence over *max_retries*.

    Example
    -------
    ::

        class MySaga(ChoreographedSaga):
            @on_event("order.created")
            async def handle_order(self, event: Event) -> None:
                ...
    """

    declared = declaration(
        event_type, max_retries=max_retries, timeout_seconds=timeout_seconds, emits=emits
    )
    _waits.check_retry(f"handler of {event_type!r}:", retry)

    def decorator(fn: Callable) -> Callable:
        setattr(fn, _HANDLER_ATTR, event_type)

        @functools.wraps(fn)
        async def wrapper(*args: Any, **kwargs: Any) -> Any:
            return await call_maybe_async(fn, *args, **kwargs)

        setattr(wrapper, _HANDLER_ATTR, event_type)
        setattr(wrapper, _POLICY_ATTR, (max_retries, timeout_seconds))
        if declared is not None:
            setattr(wrapper, _EMITS_ATTR, declared)
        setattr(wrapper, _PIVOT_ATTR, pivot)
        setattr(wrapper, _waits.RETRY_ATTR, retry)
        return wrapper

    return decorator


def on_all(
    event_types: Iterable[str],
    *,
    within: timedelta | float | None = None,
    max_retries: int | None = None,
    timeout_seconds: float | None = None,
    retry: StepRetryPolicy | None = None,
    emits: Iterable[str] | None = None,
) -> Callable:
    """Mark a method as the handler of a join: it waits for every one of *event_types*.

    The method runs once per transaction, when all of them arrived, in any order, as
    ``method(self, events)`` with ``events`` mapping each event type to its event
    (#629). *within* (seconds or a ``timedelta``) bounds the wait from the first one:
    past it, the transaction compensates. *max_retries*, *timeout_seconds*, *retry* and
    *emits* are ``@on_event``'s. ``@compensate(join_key(event_types))`` undoes it.

    Example
    -------
    ::

        class Fulfilment(ChoreographedSaga):
            @on_all({"order.created", "payment.received"}, within=timedelta(hours=4))
            async def ship(self, events: dict[str, Event]) -> None: ...

            @compensate(join_key({"order.created", "payment.received"}))
            async def recall(self, event: Event) -> None: ...
    """
    types = _joins.check(event_types, within)
    key = _joins.join_key(types)
    declared = declaration(
        key, max_retries=max_retries, timeout_seconds=timeout_seconds, emits=emits
    )
    _waits.check_retry(f"join {key!r}:", retry)
    seconds = within.total_seconds() if isinstance(within, timedelta) else within

    def decorator(fn: Callable) -> Callable:
        setattr(fn, _joins.JOIN_ATTR, (types, seconds))
        setattr(fn, _POLICY_ATTR, (max_retries, timeout_seconds))
        setattr(fn, _waits.RETRY_ATTR, retry)
        if declared is not None:
            setattr(fn, _EMITS_ATTR, declared)
        return fn

    return decorator


def get_event_type(method: Callable) -> str | None:
    """Return the event type associated with *method*, or *None*."""
    return getattr(method, _HANDLER_ATTR, None)


def is_pivot(method: Callable) -> bool:
    """True if ``@on_event(pivot=True)`` marked *method* as a point of no return."""
    return bool(getattr(method, _PIVOT_ATTR, False))


def get_emits(method: Callable) -> frozenset[str] | None:
    """The event types ``@on_event(emits=...)`` declared for *method*, or *None*."""
    declared: frozenset[str] | None = getattr(method, _EMITS_ATTR, None)
    return declared


def get_retry_policy(method: Callable) -> RetryPolicy:
    """The ``(max_retries, timeout_seconds)`` given to ``@on_event`` for *method*."""
    policy: RetryPolicy = getattr(method, _POLICY_ATTR, (None, None))
    return policy


_COMPENSATES_ATTR = "_choreography_compensates"


def compensate(
    event_type: str,
    *,
    max_retries: int | None = None,
    timeout_seconds: float | None = None,
    retry_backoff_base: float | None = None,
    retry_max_delay: float | None = None,
    when: str = _waits.COMPLETED,
) -> Callable:
    """Mark an async method as the undo of the action taken on *event_type*.

    A compensation that raises is retried like a handler (#561): ``max_retries`` and
    ``timeout_seconds`` default to the engine's ``default_max_retries`` and
    ``default_timeout``; ``retry_backoff_base`` and ``retry_max_delay`` to the engine's
    ``compensation_backoff_base`` and ``retry_max_delay`` (#1021).

    ``when="started"`` also undoes the action of a handler that raised, after its last
    attempt, as an orchestrated ``@compensate(when="started")`` does (#968, #1021): for
    a handler whose effect may have happened before it failed. The compensation must
    cope with an action that did not happen.

    When a transaction fails, a :data:`~sagaz.choreography.COMPENSATE` event
    reaches every participant; each one runs, in reverse order, the
    compensations of the events it handled successfully in that transaction.
    The method receives the original event.

    Example
    -------
    ::

        class Payments(ChoreographedSaga):
            @on_event("inventory.reserved")
            async def charge(self, event: Event) -> None: ...

            @compensate("inventory.reserved")
            async def refund(self, event: Event) -> None: ...
    """

    declaration(event_type, max_retries=max_retries, timeout_seconds=timeout_seconds)
    where = f"compensation of {event_type!r}:"
    _waits.check_waits(where, retry_backoff_base, retry_max_delay)
    _waits.check_when(where, when)

    def decorator(fn: Callable) -> Callable:
        setattr(fn, _COMPENSATES_ATTR, event_type)
        setattr(fn, _POLICY_ATTR, (max_retries, timeout_seconds))
        setattr(fn, _waits.UNDO_WAITS_ATTR, (retry_backoff_base, retry_max_delay))
        setattr(fn, _waits.WHEN_ATTR, when)
        return fn

    return decorator


def get_compensated_event_type(method: Callable) -> str | None:
    """Return the event type whose action *method* undoes, or *None*."""
    return getattr(method, _COMPENSATES_ATTR, None)


_RECOVERS_ATTR = "_choreography_recovers"
#: A recovery handler's ``(max_retries, timeout_seconds)``: the orchestrated defaults.
DEFAULT_RECOVERY: tuple[int, float] = (3, 30.0)


def forward_recovery(
    event_type: str,
    *,
    max_retries: int = DEFAULT_RECOVERY[0],
    timeout_seconds: float = DEFAULT_RECOVERY[1],
) -> Callable:
    """Mark a method as the forward recovery handler of *event_type*'s handler (#665).

    Asked as ``method(event, error)``, once the handler's own retries ran out, and only
    when the failed event descends from a completed pivot (ADR-045); before a pivot the
    failure compensates as always. It answers a ``RecoveryAction``: ``RETRY``, the tuple
    ``(RecoveryAction.RETRY_WITH_ALTERNATE, {...})`` (data merged over the event's),
    ``SKIP`` or ``MANUAL_INTERVENTION``. ``RETRY`` runs the handler again with a full
    retry budget, at most *max_retries* times; each answer must come within
    *timeout_seconds*.

    Example
    -------
    ::

        class Shipping(ChoreographedSaga):
            @on_event("payment.captured", emits=["order.shipped"])
            async def ship(self, event: Event) -> None: ...

            @forward_recovery("payment.captured", max_retries=3)
            async def ship_failed(self, event: Event, error: Exception):
                return RecoveryAction.RETRY_WITH_ALTERNATE, {"carrier": "backup"}
    """
    recovery_policy(event_type, max_retries, timeout_seconds)

    def decorator(fn: Callable) -> Callable:
        setattr(fn, _RECOVERS_ATTR, (event_type, max_retries, timeout_seconds))
        return fn

    return decorator


def recovery_policy(event_type: object, max_retries: object, timeout_seconds: object) -> None:
    """Check a recovery handler's settings: both are required (``SagaDefinitionError``)."""
    declaration(event_type, max_retries=max_retries, timeout_seconds=timeout_seconds)
    if max_retries is None or timeout_seconds is None:
        msg = f"forward recovery of {event_type!r}: max_retries and timeout_seconds are required"
        raise SagaDefinitionError(msg)


def get_recovery(fn: object) -> tuple[str, int, float] | None:
    """``(event_type, max_retries, timeout_seconds)`` given to ``@forward_recovery``."""
    declared: tuple[str, int, float] | None = getattr(fn, _RECOVERS_ATTR, None)
    return declared


async def call_maybe_async(fn: Callable, *args: Any, **kwargs: Any) -> Any:
    """Call a handler or compensation that may be a plain ``def`` (#553)."""
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        result = await result
    return result
