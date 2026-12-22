# ============================================
# FILE: sagaz/core/__init__.py
# ============================================
"""
Core module for Sagaz - contains the fundamental building blocks.

This module re-exports all core components for backward compatibility
with existing imports like `from sagaz.core.saga import Saga`.
"""

from sagaz.core.compliance import ComplianceConfig, ComplianceManager
from sagaz.core.config import SagaConfig, configure, get_config
from sagaz.core.context import (
    ConfigurationError,
    ExternalReference,
    ExternalStorage,
    ExternalStorageIntegrityError,
    FileSystemExternalStorage,
    LargePayloadWarning,
    MemoryFootprintError,
    S3ExternalStorage,
    SagaContext,
)
from sagaz.core.decorators import (
    Saga,
    SagaStepDefinition,
    action,
    compensate,
    forward_recovery,
    step,
)
from sagaz.core.exceptions import (
    MissingDependencyError,
    SagaCancelledError,
    SagaCompensationError,
    SagaError,
    SagaExecutionError,
    SagaStepError,
    SagaTimeoutError,
)
from sagaz.core.hooks import (
    on_step_enter,
    on_step_failure,
    on_step_success,
    publish_on_compensate,
    publish_on_failure,
    publish_on_success,
)
from sagaz.core.listeners import (
    LoggingSagaListener,
    MetricsSagaListener,
    OutboxSagaListener,
    SagaListener,
    TracingSagaListener,
    default_listeners,
)
from sagaz.core.logger import NullLogger, get_logger, set_logger
from sagaz.core.replay import (
    ReplayConfig,
    ReplayError,
    ReplayRequest,
    ReplayResult,
    ReplayStatus,
    SagaSnapshot,
    SnapshotCaptureError,
    SnapshotNotFoundError,
    SnapshotStrategy,
)
from sagaz.core.replay.saga_replay import SagaReplay
from sagaz.core.replay.time_travel import HistoricalState, SagaTimeTravel
from sagaz.core.retry import PermanentError, RetryPolicy
from sagaz.core.saga import SagaStep
from sagaz.core.types import ParallelFailureStrategy, SagaResult, SagaStatus, SagaStepStatus

__all__ = [
    "ComplianceConfig",
    "ComplianceManager",
    "ConfigurationError",
    "ExternalReference",
    "ExternalStorage",
    "ExternalStorageIntegrityError",
    "FileSystemExternalStorage",
    "HistoricalState",
    "LargePayloadWarning",
    "LoggingSagaListener",
    "MemoryFootprintError",
    "MetricsSagaListener",
    "MissingDependencyError",
    "NullLogger",
    "OutboxSagaListener",
    "ParallelFailureStrategy",
    "PermanentError",
    "ReplayConfig",
    "ReplayError",
    "ReplayRequest",
    "ReplayResult",
    "ReplayStatus",
    "RetryPolicy",
    "S3ExternalStorage",
    "Saga",
    "SagaCancelledError",
    "SagaCompensationError",
    "SagaConfig",
    "SagaContext",
    "SagaError",
    "SagaExecutionError",
    "SagaListener",
    "SagaReplay",
    "SagaResult",
    "SagaSnapshot",
    "SagaStatus",
    "SagaStep",
    "SagaStepDefinition",
    "SagaStepError",
    "SagaStepStatus",
    "SagaTimeTravel",
    "SagaTimeoutError",
    "SnapshotCaptureError",
    "SnapshotNotFoundError",
    "SnapshotStrategy",
    "TracingSagaListener",
    "action",
    "compensate",
    "configure",
    "default_listeners",
    "forward_recovery",
    "get_config",
    "get_logger",
    "on_step_enter",
    "on_step_failure",
    "on_step_success",
    "publish_on_compensate",
    "publish_on_failure",
    "publish_on_success",
    "set_logger",
    "step",
]
