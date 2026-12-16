"""
Outbox Pattern - Transactional Outbox for Reliable Message Publishing

This module provides the transactional outbox pattern implementation for
exactly-once message delivery semantics in saga executions.

The outbox pattern ensures that:
1. Messages are stored atomically with saga state changes
2. Messages are published at-least-once (with deduplication on consumer)
3. No messages are lost even if the broker is unavailable

Quick Start:
    >>> from sagaz.core.outbox import OutboxEvent, OutboxStatus
    >>>
    >>> # Create an outbox event during saga execution
    >>> event = OutboxEvent(
    ...     saga_id="order-123",
    ...     event_type="OrderCreated",
    ...     payload={"order_id": "ORD-456", "items": [...]},
    ... )
"""

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import Any, cast

import sagaz.core._checks as _checks
from sagaz.core.tenant._context import DEFAULT_TENANT


class OutboxStatus(Enum):
    """
    Status of an outbox event in its lifecycle.

    State transitions:
        PENDING → CLAIMED → SENT
                ↓         ↓
              FAILED → DEAD_LETTER
    """

    PENDING = "pending"
    """Event is waiting to be published"""

    CLAIMED = "claimed"
    """Event has been claimed by a worker for publishing"""

    SENT = "sent"
    """Event was successfully published to the broker"""

    FAILED = "failed"
    """Event failed to publish (will retry)"""

    DEAD_LETTER = "dead_letter"
    """Event exceeded max retries, moved to dead letter queue"""


@dataclass
class OutboxEvent:
    """
    Represents a message in the transactional outbox.

    Events are stored atomically with saga state changes and then
    published to the message broker by the outbox worker.

    Attributes:
        event_id: Unique identifier for this event
        saga_id: ID of the saga that produced this event
        aggregate_type: Type of aggregate (e.g., "order", "payment")
        aggregate_id: ID of the aggregate instance
        event_type: Type of event (e.g., "OrderCreated", "PaymentCharged")
        payload: Event data payload (will be serialized to JSON)
        headers: Message headers for broker (trace IDs, etc.)
        status: Current status of the event
        created_at: When the event was created
        claimed_at: When the event was claimed by a worker
        sent_at: When the event was successfully sent
        retry_count: Number of publish attempts
        last_error: Last error message on failure
        worker_id: ID of worker that claimed this event
        tenant_id: Tenant that owns the event (ADR-020). Storage sets it from
            the current tenant scope on insert; see
            :func:`sagaz.core.storage._outbox_tenancy.resolve_event_tenant`.

    Example:
        >>> event = OutboxEvent(
        ...     saga_id="order-123",
        ...     aggregate_type="order",
        ...     aggregate_id="ORD-456",
        ...     event_type="OrderCreated",
        ...     payload={"items": [{"sku": "WIDGET-001", "qty": 2}]},
        ...     headers={"trace_id": "abc123"}
        ... )
    """

    saga_id: str
    event_type: str
    payload: dict[str, Any]

    # Optional fields with defaults
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    aggregate_type: str = "saga"
    aggregate_id: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    status: OutboxStatus = OutboxStatus.PENDING
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    claimed_at: datetime | None = None
    sent_at: datetime | None = None
    retry_count: int = 0
    last_error: str | None = None
    worker_id: str | None = None
    routing_key: str | None = None
    partition_key: str | None = None
    dead_letter_at: datetime | None = None
    dead_letter_reason: str | None = None
    # Phase 1: error classification
    error_type: str | None = None
    error_classification: str | None = None
    error_fingerprint: str | None = None
    # Phase 2: replay tracking
    replay_count: int = 0
    # ADR-020: owning tenant ("default" when no tenant is used)
    tenant_id: str = DEFAULT_TENANT

    def __post_init__(self) -> None:
        """Set aggregate_id to saga_id if not specified."""
        if self.aggregate_id is None:
            self.aggregate_id = self.saga_id

    def to_dict(self) -> dict[str, Any]:
        """Convert event to dictionary for serialization."""
        return {
            "event_id": self.event_id,
            "saga_id": self.saga_id,
            "aggregate_type": self.aggregate_type,
            "aggregate_id": self.aggregate_id,
            "event_type": self.event_type,
            "payload": self.payload,
            "headers": self.headers,
            "routing_key": self.routing_key,
            "partition_key": self.partition_key,
            "status": self.status.value,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "claimed_at": self.claimed_at.isoformat() if self.claimed_at else None,
            "sent_at": self.sent_at.isoformat() if self.sent_at else None,
            "retry_count": self.retry_count,
            "last_error": self.last_error,
            "worker_id": self.worker_id,
            "dead_letter_at": self.dead_letter_at.isoformat() if self.dead_letter_at else None,
            "dead_letter_reason": self.dead_letter_reason,
            "error_type": self.error_type,
            "error_classification": self.error_classification,
            "error_fingerprint": self.error_fingerprint,
            "replay_count": self.replay_count,
            "tenant_id": self.tenant_id,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OutboxEvent":
        """Create event from dictionary."""
        return cls(
            event_id=data.get("event_id", str(uuid.uuid4())),
            saga_id=data["saga_id"],
            aggregate_type=data.get("aggregate_type", "saga"),
            aggregate_id=data.get("aggregate_id"),
            event_type=data["event_type"],
            payload=data.get("payload", {}),
            headers=data.get("headers", {}),
            routing_key=data.get("routing_key"),
            partition_key=data.get("partition_key"),
            status=cls._parse_status(data.get("status", "pending")),
            created_at=cls._parse_datetime(data.get("created_at")) or datetime.now(UTC),
            claimed_at=cls._parse_datetime(data.get("claimed_at")),
            sent_at=cls._parse_datetime(data.get("sent_at")),
            retry_count=data.get("retry_count", 0),
            last_error=data.get("last_error"),
            worker_id=data.get("worker_id"),
            dead_letter_at=cls._parse_datetime(data.get("dead_letter_at")),
            dead_letter_reason=data.get("dead_letter_reason"),
            error_type=data.get("error_type"),
            error_classification=data.get("error_classification"),
            error_fingerprint=data.get("error_fingerprint"),
            replay_count=data.get("replay_count", 0),
            tenant_id=data.get("tenant_id") or DEFAULT_TENANT,
        )

    @staticmethod
    def _parse_status(status: str | OutboxStatus) -> OutboxStatus:
        """Parse status from string or OutboxStatus."""
        if isinstance(status, str):
            return OutboxStatus(status)
        return status

    @staticmethod
    def _parse_datetime(value: str | datetime | None) -> datetime | None:
        """Parse datetime from string or return as-is."""
        if isinstance(value, str):
            return datetime.fromisoformat(value)
        return value


@dataclass
class OutboxConfig:
    """
    Configuration for the outbox pattern.

    Attributes:
        batch_size: Number of events to claim per batch
        poll_interval_seconds: Seconds between polling for events
        claim_timeout_seconds: Seconds before a claimed event is considered stuck
        max_retries: Maximum retry attempts before moving to dead letter
        optimistic_publish: Whether to attempt immediate publish after commit
        optimistic_timeout_ms: Timeout for optimistic publish in milliseconds
        archive_after_days: Deprecated (#962) and ignored, removed in 3.0: archiving is
            a storage call with its own cutoff, ``archive_sent_events(older_than_days=)``
        metrics_poll_interval_seconds: Seconds between the worker's reads of the
            backlog for its lag and DLQ gauges (None disables the poll)
    """

    batch_size: int = 100
    poll_interval_seconds: float = 1.0
    claim_timeout_seconds: float = 300.0  # 5 minutes
    max_retries: int = 10
    optimistic_publish: bool = True
    optimistic_timeout_ms: int = 500
    archive_after_days: int | None = None
    # CDC mode (ADR-011): sweep events pending longer than the min age (None disables)
    cdc_sweep_interval_seconds: float | None = 30.0
    cdc_sweep_min_age_seconds: float = 30.0
    # Health gauges read from storage (#736): lag, DLQ age and depth (None disables)
    metrics_poll_interval_seconds: float | None = 30.0

    def __post_init__(self) -> None:
        """Refuse a value no worker can run with, naming the field (#730)."""
        _checks.number("OutboxConfig.batch_size", self.batch_size, integer=True)
        _checks.number("OutboxConfig.poll_interval_seconds", self.poll_interval_seconds)
        _checks.number("OutboxConfig.claim_timeout_seconds", self.claim_timeout_seconds)
        _checks.number("OutboxConfig.max_retries", self.max_retries, inclusive=True, integer=True)
        _checks.number("OutboxConfig.optimistic_timeout_ms", self.optimistic_timeout_ms)
        _checks.number(
            "OutboxConfig.archive_after_days",
            self.archive_after_days,
            inclusive=True,
            integer=True,
            optional=True,
        )
        if self.archive_after_days is not None:
            import warnings

            warnings.warn(
                "OutboxConfig.archive_after_days is deprecated, ignored, and will be removed in "
                "3.0: nothing archives on a schedule, so pass the cutoff to the storage call "
                "(PostgreSQLOutboxStorage.archive_sent_events(older_than_days=))",
                DeprecationWarning,
                stacklevel=3,
            )
        _checks.number(
            "OutboxConfig.cdc_sweep_interval_seconds",
            self.cdc_sweep_interval_seconds,
            optional=True,
        )
        _checks.number(
            "OutboxConfig.cdc_sweep_min_age_seconds", self.cdc_sweep_min_age_seconds, inclusive=True
        )
        _checks.number(
            "OutboxConfig.metrics_poll_interval_seconds",
            self.metrics_poll_interval_seconds,
            optional=True,
        )

    @classmethod
    def from_env(cls) -> "OutboxConfig":
        """Create the config from environment variables (#773).

        The one loader, used by the standalone worker too. Each field has one name:

        ================================  =================================  ==========
        Variable                          Field                              Default
        ================================  =================================  ==========
        ``OUTBOX_BATCH_SIZE``             ``batch_size``                     100
        ``OUTBOX_POLL_INTERVAL``          ``poll_interval_seconds``          1.0
        ``OUTBOX_CLAIM_TIMEOUT``          ``claim_timeout_seconds``          300.0
        ``OUTBOX_MAX_RETRIES``            ``max_retries``                    10
        ``OUTBOX_OPTIMISTIC``             ``optimistic_publish``             true
        ``OUTBOX_OPTIMISTIC_TIMEOUT_MS``  ``optimistic_timeout_ms``          500
        ``OUTBOX_ARCHIVE_DAYS``           ``archive_after_days``             (deprecated)
        ``SAGAZ_CDC_SWEEP_INTERVAL``      ``cdc_sweep_interval_seconds``     30 (0 off)
        ``SAGAZ_CDC_SWEEP_MIN_AGE``       ``cdc_sweep_min_age_seconds``      30
        ``OUTBOX_METRICS_INTERVAL``       ``metrics_poll_interval_seconds``  30 (0 off)
        ================================  =================================  ==========

        ``BATCH_SIZE``, ``POLL_INTERVAL`` and ``MAX_RETRIES``, which the worker read
        before 2.6.1, still work with a ``DeprecationWarning`` until 3.0; the
        ``OUTBOX_*`` name wins when both are set.
        """
        sweep_interval = _number("SAGAZ_CDC_SWEEP_INTERVAL", 30.0)
        return cls(
            batch_size=_integer("OUTBOX_BATCH_SIZE", 100, old="BATCH_SIZE"),
            poll_interval_seconds=_number("OUTBOX_POLL_INTERVAL", 1.0, old="POLL_INTERVAL"),
            claim_timeout_seconds=_number("OUTBOX_CLAIM_TIMEOUT", 300.0),
            max_retries=_integer("OUTBOX_MAX_RETRIES", 10, old="MAX_RETRIES"),
            optimistic_publish=_flag("OUTBOX_OPTIMISTIC", default=True),
            optimistic_timeout_ms=_integer("OUTBOX_OPTIMISTIC_TIMEOUT_MS", 500),
            archive_after_days=_optional_integer("OUTBOX_ARCHIVE_DAYS"),
            cdc_sweep_interval_seconds=sweep_interval or None,
            cdc_sweep_min_age_seconds=_number("SAGAZ_CDC_SWEEP_MIN_AGE", 30.0),
            metrics_poll_interval_seconds=_number("OUTBOX_METRICS_INTERVAL", 30.0) or None,
        )


def _env(name: str, *, old: str | None = None) -> tuple[str, str] | None:
    """The variable set and its value: ``name``, else its pre-2.6.1 name ``old`` (deprecated).

    The name comes back with the value, so an error names the variable actually read (#806).
    """
    import os
    import warnings

    value = os.getenv(name)
    if value is not None:
        return name, value
    if old is not None and (value := os.getenv(old)) is not None:
        warnings.warn(
            f"the environment variable {old} is deprecated and will be ignored in 3.0: "
            f"set {name} instead",
            DeprecationWarning,
            stacklevel=4,
        )
        return old, value
    return None


def _integer(name: str, default: int, *, old: str | None = None) -> int:
    found = _env(name, old=old)
    return default if found is None else cast("int", _checks.convert(*found, int))


def _optional_integer(name: str) -> int | None:
    found = _env(name)
    return None if found is None else cast("int", _checks.convert(*found, int))


def _number(name: str, default: float, *, old: str | None = None) -> float:
    found = _env(name, old=old)
    return default if found is None else float(cast("float", _checks.convert(*found, float)))


def _flag(name: str, *, default: bool) -> bool:
    """true/false, 1/0, yes/no or on/off, as ``SagaConfig.from_env`` reads (#806)."""
    found = _env(name)
    return default if found is None else _checks.flag(*found)


class OutboxError(Exception):
    """Base exception for outbox errors."""


class OutboxPublishError(OutboxError):
    """Error publishing message to broker."""

    def __init__(self, event: OutboxEvent, message: str, cause: Exception | None = None) -> None:
        self.event = event
        self.cause = cause
        super().__init__(f"Failed to publish event {event.event_id}: {message}")


class OutboxClaimError(OutboxError):
    """Error claiming events from outbox."""


class ReplayLoopError(OutboxError):
    """Raised when replay_count has reached the configured maximum."""

    def __init__(self, event_id: str, replay_count: int, max_replays: int) -> None:
        self.event_id = event_id
        self.replay_count = replay_count
        self.max_replays = max_replays
        super().__init__(
            f"Event {event_id} has been replayed {replay_count} times "
            f"(max {max_replays}). Use force=True to override."
        )
