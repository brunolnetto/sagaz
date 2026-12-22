"""A participant's retry policies, waits and compensations of started handlers (#1021).

What ``@on_event(retry=)``, ``@compensate(retry_backoff_base=, retry_max_delay=,
when=)`` and ``on(retry=, compensation_when=)`` declared, per event type, and the
engine's cap on every wait (``ChoreographyEngine(retry_max_delay=)``):

- **A handler's policy** (:class:`~sagaz.RetryPolicy`) works as a step's (#973). A
  handler without one takes :data:`~sagaz.core.retry.DEFAULT_POLICY`: permanent errors
  and ``retry_after`` still count.
- **A compensation's waits** start from its own ``retry_backoff_base``, else the
  engine's ``compensation_backoff_base``, and never exceed its own ``retry_max_delay``,
  else the engine's cap.
- **``when="started"``**: a handler that raised, after its last attempt, is remembered
  as done, so the transaction's compensation undoes it, as an orchestrated
  ``@compensate(when="started")`` does (#968). Its compensation must cope with an
  action that may not have happened.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.retry import DEFAULT_POLICY, RetryPolicy

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sagaz.choreography.events import Event
    from sagaz.choreography.saga import ChoreographedSaga

RETRY_ATTR = "_choreography_retry"
UNDO_WAITS_ATTR = "_choreography_undo_waits"
WHEN_ATTR = "_choreography_compensate_when"

COMPLETED, STARTED = "completed", "started"


def check_retry(where: str, retry: object) -> None:
    """Refuse a ``retry=`` that is not a :class:`~sagaz.RetryPolicy`."""
    if retry is not None and not isinstance(retry, RetryPolicy):
        msg = f"{where} retry must be a RetryPolicy, not {type(retry).__name__}"
        raise SagaDefinitionError(msg)


def check_when(where: str, when: object) -> None:
    """Refuse a ``when=`` other than ``"completed"`` or ``"started"``."""
    if when not in (COMPLETED, STARTED):
        msg = f'{where} when must be "completed" or "started", not {when!r}'
        raise SagaDefinitionError(msg)


def check_waits(where: str, base: object, max_delay: object) -> None:
    """Refuse a compensation's base or cap that is not a number of seconds."""
    for name, value in (("retry_backoff_base", base), ("retry_max_delay", max_delay)):
        _checks.number(
            f"{where} {name}", value, inclusive=True, optional=True, error=SagaDefinitionError
        )


@dataclass
class Waits:
    """A participant's declarations, per event type, and the engine's cap."""

    retry: dict[str, RetryPolicy] = field(default_factory=dict)
    undo: dict[str, tuple[float | None, float | None]] = field(default_factory=dict)
    started: set[str] = field(default_factory=set)
    #: Set by the engine: no wait exceeds it (None: 30 s).
    max_delay: float | None = None

    def __post_init__(self) -> None:
        _checks.number("retry_max_delay", self.max_delay, inclusive=True, optional=True)

    def discover(self, method: Callable[..., Any], handled: str | None, undone: str | None) -> None:
        """Read what the decorators put on *method*, for its event types."""
        if handled is not None and (policy := getattr(method, RETRY_ATTR, None)) is not None:
            self.retry[handled] = policy
        if undone is not None:
            waits = getattr(method, UNDO_WAITS_ATTR, (None, None))
            if waits != (None, None):
                self.undo[undone] = waits
            if getattr(method, WHEN_ATTR, COMPLETED) == STARTED:
                self.started.add(undone)

    def declare(self, event_type: str, retry: object, when: object, *, undone: bool) -> None:
        """What ``on(retry=, compensation_when=)`` declared, checked first."""
        check_retry(f"handler of {event_type!r}:", retry)
        check_when(f"compensation of {event_type!r}:", when)
        if isinstance(retry, RetryPolicy):
            self.retry[event_type] = retry
        if undone and when == STARTED:
            self.started.add(event_type)

    def policy(self, event_type: str) -> RetryPolicy:
        """The handler's policy, else the default one."""
        return self.retry.get(event_type, DEFAULT_POLICY)

    def compensation(
        self, event_type: str, base: float | None
    ) -> tuple[float | None, float | None]:
        """A compensation's ``(base, cap)``: its own, else *base* and the engine's cap."""
        own_base, own_cap = self.undo.get(event_type, (None, None))
        return (base if own_base is None else own_base), (
            self.max_delay if own_cap is None else own_cap
        )


async def run(
    saga: ChoreographedSaga,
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
    import sagaz.choreography._roles as _roles
    from sagaz.choreography._attempts import attempt
    from sagaz.choreography._late import announce_pivot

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
