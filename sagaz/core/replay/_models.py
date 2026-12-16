"""Data models and errors for saga replay and time-travel."""

import warnings
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

import sagaz.core._checks as _checks


class SnapshotStrategy(StrEnum):
    """When to capture snapshots"""

    BEFORE_EACH_STEP = "before_each_step"
    AFTER_EACH_STEP = "after_each_step"
    ON_FAILURE = "on_failure"
    ON_COMPLETION = "on_completion"
    MANUAL = "manual"


class ReplayStatus(StrEnum):
    """Status of replay execution"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class ReplayConfig:
    """Configuration for saga replay features"""

    enable_snapshots: bool = False
    snapshot_strategy: SnapshotStrategy = SnapshotStrategy.ON_FAILURE
    retention_days: int = 30  # Default 30 days retention
    # Deprecated (#955), ignored: the snapshot storage compresses, from its own arguments.
    compression: str | None = None
    # Keep at most this many snapshots of a saga: saving one deletes the oldest (#962).
    max_snapshots_per_saga: int | None = None

    def __post_init__(self) -> None:
        """Refuse an invalid setting, naming the field (#730).

        ``snapshot_strategy`` may be given as its value (``"on_failure"``).
        """
        self.snapshot_strategy = SnapshotStrategy(
            _checks.one_of(
                "ReplayConfig.snapshot_strategy",
                self.snapshot_strategy,
                [strategy.value for strategy in SnapshotStrategy],
            )
        )
        _checks.number("ReplayConfig.retention_days", self.retention_days, integer=True)
        _checks.one_of("ReplayConfig.compression", self.compression, (None, "zstd", "gzip"))
        if self.compression is not None:
            warnings.warn(
                "ReplayConfig.compression is deprecated, ignored, and will be removed in 3.0: "
                "the snapshot storage compresses, so set it there (enable_compression= of "
                "FilesystemSnapshotStorage for gzip, of RedisSnapshotStorage and "
                "S3SnapshotStorage for zstd)",
                DeprecationWarning,
                stacklevel=3,
            )
        _checks.number(
            "ReplayConfig.max_snapshots_per_saga",
            self.max_snapshots_per_saga,
            integer=True,
            optional=True,
        )

    def get_retention_until(self) -> datetime:
        """Calculate retention_until timestamp"""
        return datetime.now(UTC) + timedelta(days=self.retention_days)


@dataclass
class SagaSnapshot:
    """Immutable snapshot of saga state at a point in time"""

    snapshot_id: UUID
    saga_id: UUID
    saga_name: str
    step_name: str
    step_index: int

    # State
    status: str  # SagaStatus value
    context: dict[str, Any]
    completed_steps: list[str]

    # Metadata
    created_at: datetime
    retention_until: datetime | None = None

    # External references (for large payloads)
    external_refs: dict[str, str] = field(default_factory=dict)
    configuration: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Backfill configuration for snapshots created by older callers."""
        if not self.configuration:
            self.configuration = [self.status]

    @classmethod
    def create(
        cls,
        saga_id: UUID,
        saga_name: str,
        step_name: str,
        step_index: int,
        status: str,
        context: dict[str, Any],
        completed_steps: list[str],
        retention_until: datetime | None = None,
        configuration: list[str] | None = None,
    ) -> "SagaSnapshot":
        """Factory method to create a new snapshot"""
        return cls(
            snapshot_id=uuid4(),
            saga_id=saga_id,
            saga_name=saga_name,
            step_name=step_name,
            step_index=step_index,
            status=status,
            context=context.copy(),  # Defensive copy
            completed_steps=completed_steps.copy(),
            created_at=datetime.now(UTC),
            retention_until=retention_until,
            configuration=(configuration.copy() if configuration is not None else [status]),
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert snapshot to dictionary for storage"""
        return {
            "snapshot_id": str(self.snapshot_id),
            "saga_id": str(self.saga_id),
            "saga_name": self.saga_name,
            "step_name": self.step_name,
            "step_index": self.step_index,
            "status": self.status,
            "context": self.context,
            "completed_steps": self.completed_steps,
            "configuration": self.configuration.copy(),
            "external_refs": self.external_refs,
            "created_at": self.created_at.isoformat(),
            "retention_until": self.retention_until.isoformat() if self.retention_until else None,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SagaSnapshot":
        """Reconstruct snapshot from dictionary"""
        return cls(
            snapshot_id=UUID(data["snapshot_id"]),
            saga_id=UUID(data["saga_id"]),
            saga_name=data["saga_name"],
            step_name=data["step_name"],
            step_index=data["step_index"],
            status=data["status"],
            context=data["context"],
            completed_steps=data["completed_steps"],
            configuration=data.get("configuration") or [data["status"]],
            external_refs=data.get("external_refs", {}),
            created_at=datetime.fromisoformat(data["created_at"]),
            retention_until=datetime.fromisoformat(data["retention_until"])
            if data.get("retention_until")
            else None,
        )


@dataclass
class ReplayRequest:
    """Request to replay a saga from a checkpoint"""

    original_saga_id: UUID
    checkpoint_step: str
    context_override: dict[str, Any] | None = None
    initiated_by: str = "system"
    dry_run: bool = False  # If True, don't execute, just validate

    def merge_context(self, original_context: dict[str, Any]) -> dict[str, Any]:
        """Merge context override with original context"""
        if not self.context_override:
            return original_context.copy()

        merged = original_context.copy()
        merged.update(self.context_override)
        return merged


@dataclass
class ReplayResult:
    """Result of a replay operation"""

    replay_id: UUID
    original_saga_id: UUID
    new_saga_id: UUID
    checkpoint_step: str
    replay_status: ReplayStatus
    initiated_by: str = "system"
    context_override: dict[str, Any] | None = None
    error_message: str | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None

    def mark_success(self) -> None:
        """Mark replay as successful"""
        self.replay_status = ReplayStatus.SUCCESS
        self.completed_at = datetime.now(UTC)

    def mark_failed(self, error: str) -> None:
        """Mark replay as failed"""
        self.replay_status = ReplayStatus.FAILED
        self.error_message = error
        self.completed_at = datetime.now(UTC)

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for storage"""
        return {
            "replay_id": str(self.replay_id),
            "original_saga_id": str(self.original_saga_id),
            "new_saga_id": str(self.new_saga_id),
            "checkpoint_step": self.checkpoint_step,
            "replay_status": self.replay_status.value,
            "initiated_by": self.initiated_by,
            "context_override": self.context_override,
            "error_message": self.error_message,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }


class SnapshotCaptureError(Exception):
    """Raised when snapshot capture fails"""


class ReplayError(Exception):
    """Raised when replay operation fails"""


class SnapshotNotFoundError(Exception):
    """Raised when requested snapshot doesn't exist"""


class SnapshotDecryptionError(Exception):
    """Raised when an encrypted snapshot or replay log cannot be decrypted (#947).

    The key that encrypted it is not configured, or the data does not authenticate:
    a wrong key, or a ciphertext that was altered or moved to another snapshot.
    """


class SnapshotKeyMissingError(SnapshotDecryptionError):
    """Raised when an encrypted snapshot is read by a storage with no encryption keys."""
