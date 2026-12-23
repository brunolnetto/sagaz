"""The event envelope and the event-bus contract (choreography, regions).

``Event`` is a lightweight, immutable message. ``AbstractEventBus`` is the protocol
every transport backend implements. Both are public from
:mod:`sagaz.choreography.events`; they are defined here, in the base layer, so that
``sagaz.core`` (multi-region steps, ADR-034) uses them without importing
``sagaz.choreography`` (#776).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import sagaz.core._checks as _checks
from sagaz.core._shared_deadline import SharedDeadline, carried
from sagaz.core.tenant import validate_tenant_id

HandlerT = Callable[["Event"], Awaitable[None]]


def stamp_of(value: object) -> str | None:
    """The choreography stamp an envelope carries (#758): a non-empty string, else ``None``."""
    return value if isinstance(value, str) and value else None


def signature_of(value: object) -> dict[str, str] | None:
    """The signature an envelope carries (#724): a mapping of strings, else ``None``."""
    if not isinstance(value, dict) or not value:
        return None
    return {str(k): str(v) for k, v in value.items()}


def _utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


@dataclass(frozen=True)
class Event:
    """
    Immutable domain event.

    Parameters
    ----------
    event_type:
        Dot-separated event identifier, e.g. ``"order.created"``.
    data:
        Arbitrary payload dict.
    event_id:
        Auto-generated UUID if not provided.
    saga_id:
        Correlation ID of the business transaction the event belongs to
        (also available as ``correlation_id``).
    created_at:
        Timestamp; defaults to ``datetime.now(UTC)``.
    tenant_id:
        Tenant the transaction runs for (ADR-020); ``"default"`` when unused.
    causation_id:
        ``event_id`` of the event whose handling produced this one, if any.
    source:
        Name of the participant that emitted the event, if known.
    trace_context:
        W3C trace context (``traceparent``, ``tracestate``) of the span that
        published the event, so the handling span continues its trace (#563).
        Empty when OpenTelemetry is not in use.
    lineage:
        The actions this event descends from, the first one first: one
        ``(event_id, participant)`` per hop, the event that was handled and the
        participant that handled it and emitted the next one (the last hop is
        ``(causation_id, source)``). ``caused_by`` builds it. It tells a participant
        which of its actions led to a pivot (#571); it grows by one hop per step.
    recorded_at:
        Recording time: when a store recorded the event, on the store's clock
        (``created_at`` is the event time, on the publisher's). ``None`` on an event
        being published; set on an event read back from the saga log (#747). See
        ``docs/reference/time-axes.md``.
    deadline:
        The transaction's event-time deadline (#817), set by ``begin()`` when its
        deadline policy is event time (#818), and copied by ``caused_by``: every
        participant judges lateness with it. ``None`` otherwise, and on envelopes
        written before #817.
    choreography:
        The stamp ``"<name>@<version>"`` of the choreography blueprint its publisher's
        engine is bound to (#758, ADR-044), for example ``"checkout@1.2.0"``. Set by the
        engine when it publishes, never copied by ``caused_by``; ``None`` without a
        blueprint, and on envelopes written before #758.
    signature:
        The publisher's signature (#724): ``{"v", "alg", "key", "sig"}``, set by an
        engine with ``signing=`` right before the event leaves it, never copied. See
        :mod:`sagaz.choreography.signing`. ``None`` on an unsigned event.
    """

    event_type: str
    data: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: str(uuid4()))
    saga_id: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    tenant_id: str = "default"
    causation_id: str | None = None
    source: str | None = None
    trace_context: dict[str, str] = field(default_factory=dict)
    lineage: tuple[tuple[str, str | None], ...] = ()
    recorded_at: datetime | None = None
    deadline: SharedDeadline | None = None
    choreography: str | None = None
    signature: dict[str, str] | None = None

    def __post_init__(self) -> None:
        # Refused when the event is made, not in a handler or a serializer (#731).
        _checks.text("event_type", self.event_type)
        _checks.instance("data", self.data, dict)
        validate_tenant_id(self.tenant_id)

    @property
    def correlation_id(self) -> str | None:
        """The business transaction this event belongs to (``saga_id``)."""
        return self.saga_id

    @property
    def arrival_delay(self) -> timedelta | None:
        """``recorded_at - created_at``: how long the event took to be recorded (#750).

        The two times come from different clocks, so it includes clock skew and can be
        negative. ``None`` until a store recorded the event.
        """
        return None if self.recorded_at is None else self.recorded_at - self.created_at

    def with_saga(self, saga_id: str) -> Event:
        """Return a new Event with the given saga_id."""
        return replace(self, data=dict(self.data), saga_id=saga_id, signature=None)

    def caused_by(self, cause: Event) -> Event:
        """This event continuing *cause*'s transaction: same correlation and tenant.

        It carries *cause*'s deadline (#817). It also continues *cause*'s trace: a participant without OpenTelemetry passes
        the trace context on, so the trace is not broken in the middle (#563). A
        local span replaces it when there is one.
        """
        return replace(
            self,
            saga_id=self.saga_id or cause.saga_id,
            tenant_id=cause.tenant_id,
            causation_id=cause.event_id,
            trace_context=self.trace_context or dict(cause.trace_context),
            lineage=(*cause.lineage, (cause.event_id, self.source)),
            deadline=self.deadline or cause.deadline,
            signature=None,  # signed when published, by its own publisher (#724)
        )

    def to_dict(self) -> dict[str, Any]:
        """JSON-ready representation used by the distributed buses.

        ``recorded_at`` is included only when set: a published event has none, so its
        envelope is the same as before #747. So are ``deadline`` (#817) and the
        ``choreography`` stamp (#758): an event without one has the envelope it had before.
        """
        envelope: dict[str, Any] = {
            "event_type": self.event_type,
            "data": self.data,
            "event_id": self.event_id,
            "saga_id": self.saga_id,
            "created_at": self.created_at.isoformat(),
            "tenant_id": self.tenant_id,
            "causation_id": self.causation_id,
            "source": self.source,
            "trace_context": dict(self.trace_context),
            "lineage": [list(hop) for hop in self.lineage],
        }
        if self.recorded_at is not None:
            envelope["recorded_at"] = self.recorded_at.isoformat()
        if self.deadline is not None:
            envelope["deadline"] = self.deadline.to_dict()
        if self.choreography is not None:
            envelope["choreography"] = self.choreography
        if self.signature is not None:
            envelope["signature"] = dict(self.signature)
        return envelope

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Event:
        """Inverse of :meth:`to_dict`; fields added later are optional."""
        return cls(
            event_type=payload["event_type"],
            data=payload.get("data") or {},
            event_id=payload["event_id"],
            saga_id=payload.get("saga_id") or None,
            created_at=_utc(payload["created_at"]),
            tenant_id=payload.get("tenant_id") or "default",
            causation_id=payload.get("causation_id") or None,
            source=payload.get("source") or None,
            trace_context=dict(payload.get("trace_context") or {}),
            lineage=tuple((hop[0], hop[1]) for hop in payload.get("lineage") or ()),
            # Absent from published envelopes and from those written before #747.
            recorded_at=_utc(payload["recorded_at"]) if payload.get("recorded_at") else None,
            # Absent from envelopes without an event-time deadline, and before #817.
            deadline=carried(payload.get("deadline")),
            # Absent from events published without a blueprint, and before #758.
            choreography=stamp_of(payload.get("choreography")),
            # Absent from unsigned events, and before #724.
            signature=signature_of(payload.get("signature")),
        )

    def __repr__(self) -> str:
        return f"Event({self.event_type!r}, saga={self.saga_id!r}, id={self.event_id[:8]})"


class AbstractEventBus(ABC):
    """
    Shared contract for all EventBus transport backends.

    Implementations
    ---------------
    - ``EventBus``              — in-process asyncio (zero dependencies)
    - ``RedisStreamsEventBus``  — Redis Streams (requires ``sagaz[redis]``)
    - ``KafkaEventBus``        — Apache Kafka   (requires ``sagaz[kafka]``)
    - ``RabbitMQEventBus``     — RabbitMQ/AMQP  (requires ``sagaz[rabbitmq]``)

    Lifecycle
    ---------
    Call ``await bus.start()`` before publishing or subscribing with
    distributed backends.  In-process ``EventBus`` treats ``start``/``stop``
    as no-ops.
    """

    # ------------------------------------------------------------------
    # Subscription (abstract — every backend must implement)
    # ------------------------------------------------------------------

    @abstractmethod
    def subscribe(self, event_type: str, handler: HandlerT) -> None:
        """Register *handler* for *event_type* (``"*"`` = all events)."""

    @abstractmethod
    def unsubscribe(self, event_type: str, handler: HandlerT) -> None:
        """Remove *handler* from *event_type* subscribers."""

    # ------------------------------------------------------------------
    # Publishing (abstract)
    # ------------------------------------------------------------------

    @abstractmethod
    async def publish(self, event: Event) -> None:
        """Publish *event* to all registered handlers."""

    # ------------------------------------------------------------------
    # Lifecycle (optional — default implementations are no-ops)
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Connect and start background reader, if applicable.

        No-op for in-process buses.  Distributed backends must override.
        """

    async def stop(self) -> None:
        """Disconnect and stop background reader, if applicable.

        No-op for in-process buses.  Distributed backends must override.
        """

    # ------------------------------------------------------------------
    # Testing helpers (default implementations return safe empty values)
    # ------------------------------------------------------------------

    @property
    def published(self) -> list[Event]:
        """Events published via this bus instance (empty if not tracked)."""
        return []

    def clear_history(self) -> None:
        """Discard recorded publish history (no-op if not tracked)."""

    def handler_count(self, event_type: str) -> int:
        """Number of handlers registered for *event_type*."""
        return 0
