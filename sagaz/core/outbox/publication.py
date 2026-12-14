"""Which orchestrated saga events the outbox publishes, and as what (#702).

An orchestrated saga's lifecycle events (``SagaStarted``, ``StepExecuted``, ...) are its
execution history, not a public contract. A :class:`Publication` names the few that are:
each selected lifecycle event becomes one outbox message, with the public event type the
publication gives it. Nothing else is published.

With ``storage_layout="unified"``, the message is queued in the same ``LogWrite``, so in
the same database transaction, as the saga-log transition that produced it (#703). The
outbox worker relays it like any other outbox row.

Selectors:

- a lifecycle event type: ``"SagaCompleted"``, ``"StepExecuted"``, ...;
- a step event of one step: ``"StepExecuted:charge"``. It wins over ``"StepExecuted"``.

The default payload carries identity only (saga, tenant, the lifecycle event and the
step): step results and the saga's context can hold private data, so they are published
only through a ``payload`` function, which receives the event and the context the saga
has accumulated (initial context plus step results).
"""

from __future__ import annotations

import difflib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

import sagaz.core._checks as _checks
from sagaz.core.events import (
    CompensationStarted,
    SagaCompleted,
    SagaEvent,
    SagaFailed,
    SagaPartiallyCommitted,
    SagaResolved,
    SagaResumed,
    SagaRolledBack,
    SagaStarted,
    SagaStoppedForRecovery,
    StepCompensated,
    StepCompensationFailed,
    StepExecuted,
    StepFailed,
)

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log._model import OutboxMessage

#: The function that builds a message's payload from the event and the saga's context.
PayloadFunction = Callable[[SagaEvent, Mapping[str, object]], Mapping[str, object]]

_SAGA_EVENTS = tuple(
    e.event_type
    for e in (
        SagaStarted,
        CompensationStarted,
        SagaCompleted,
        SagaRolledBack,
        SagaFailed,
        SagaPartiallyCommitted,
        SagaStoppedForRecovery,
        SagaResumed,
        SagaResolved,
    )
)
_STEP_EVENTS = tuple(
    e.event_type for e in (StepExecuted, StepFailed, StepCompensated, StepCompensationFailed)
)
#: Aggregate type of the published rows (the choreography's are "choreography").
AGGREGATE_TYPE = "saga"


@dataclass(frozen=True)
class Publication:
    """The lifecycle events an orchestrated saga publishes through its outbox.

    Args:
        events: Selector → public event type, e.g. ``{"SagaCompleted": "order.placed"}``.
        payload: Builds the message's payload from ``(event, context)``; when omitted,
            the payload carries identity only (see :func:`identity_payload`).

    Example:
        >>> Publication({
        ...     "SagaCompleted": "order.placed",
        ...     "SagaRolledBack": "order.cancelled",
        ...     "StepExecuted:charge": "payment.charged",
        ... })
    """

    events: Mapping[str, str]
    payload: PayloadFunction | None = None
    _selectors: Mapping[str, str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        _checks.instance("Publication.events", self.events, Mapping)
        if not self.events:
            msg = "Publication.events must select at least one lifecycle event"
            raise ValueError(msg)
        for selector, public in self.events.items():
            _check_selector(selector)
            _checks.text(f"Publication.events[{selector!r}]", public)
        _checks.function("Publication.payload", self.payload, optional=True)
        object.__setattr__(self, "_selectors", MappingProxyType(dict(self.events)))

    def public_type(self, event: SagaEvent) -> str | None:
        """The public event type *event* is published as, or None if it is not selected."""
        step = event.payload.get("step_name") if event.event_type in _STEP_EVENTS else None
        if step is not None and (public := self._selectors.get(f"{event.event_type}:{step}")):
            return public
        return self._selectors.get(event.event_type)

    def message(self, event: SagaEvent, context: Mapping[str, object]) -> OutboxMessage | None:
        """The outbox message for *event*, or None when the publication does not select it.

        ``log_event_id`` ties the row to the saga-log event; the partition key is the saga
        id, so a broker keeps one saga's messages in order.
        """
        from sagaz.core.storage.saga_log._model import OutboxMessage

        public = self.public_type(event)
        if public is None:
            return None
        payload = identity_payload(event) if self.payload is None else self._built(event, context)
        return OutboxMessage(
            event.saga_id,
            public,
            payload,
            log_event_id=event.event_id,
            partition_key=event.saga_id,
            aggregate_type=AGGREGATE_TYPE,
        )

    def _built(self, event: SagaEvent, context: Mapping[str, object]) -> dict[str, object]:
        assert self.payload is not None
        built = self.payload(event, MappingProxyType(dict(context)))
        if not isinstance(built, Mapping):
            msg = (
                f"Publication.payload must return a mapping for {event.event_type}, "
                f"not {type(built).__name__}"
            )
            raise TypeError(msg)
        return dict(built)


def identity_payload(event: SagaEvent) -> dict[str, object]:
    """The default payload: who and what, without step results or the saga's context."""
    payload: dict[str, object] = {
        "saga_id": event.saga_id,
        "saga_name": event.saga_name,
        "tenant_id": event.tenant_id,
        "lifecycle_event": event.event_type,
        "lifecycle_event_id": event.event_id,
        "occurred_at": event.occurred_at.isoformat(),
    }
    if event.event_type in _STEP_EVENTS:
        payload["step_name"] = event.payload.get("step_name")
    if "error_type" in event.payload:
        payload["error_type"] = event.payload["error_type"]
    return payload


def _check_selector(selector: object) -> None:
    _checks.text("a Publication selector", selector)
    name, colon, step = str(selector).partition(":")
    if (name in _SAGA_EVENTS and not colon) or (name in _STEP_EVENTS and (step or not colon)):
        return
    if name in _SAGA_EVENTS:
        msg = f"Publication selector {selector!r}: {name} is a saga event, it names no step"
    elif name in _STEP_EVENTS:
        msg = f"Publication selector {selector!r}: write the step after the colon"
    else:
        known = (*_SAGA_EVENTS, *_STEP_EVENTS)
        close = difflib.get_close_matches(name, known, n=1)
        hint = f" (did you mean {close[0]!r}?)" if close else ""
        msg = f"Publication selector {selector!r} names no lifecycle event{hint}; known: {known}"
    raise ValueError(msg)
