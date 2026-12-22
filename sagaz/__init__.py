# ============================================
# FILE: sagaz/__init__.py
# ============================================

"""
Sagaz - Enterprise Saga Pattern Implementation

A production-ready implementation of the Saga pattern for distributed transactions
with support for:
- Declarative saga definitions with @action and @compensate decorators
- Imperative saga building with add_step() method chaining
- Flexible compensation ordering with dependency graphs
- Multiple storage backends (Memory, Redis, PostgreSQL)
- OpenTelemetry distributed tracing
- Prometheus metrics
- Saga lifecycle listeners for cross-cutting concerns

Usage Mode 1 - Declarative (via inheritance + decorators):
    >>> from sagaz import Saga, action, compensate
    >>>
    >>> class OrderSaga(Saga):
    ...     saga_name = "order-processing"
    ...
    ...     @action("create_order")
    ...     async def create_order(self, ctx):
    ...         return await OrderService.create(ctx)
    ...
    ...     @compensate("create_order")
    ...     async def cancel_order(self, ctx):
    ...         await OrderService.delete(ctx["order_id"])
    >>>
    >>> saga = OrderSaga()
    >>> result = await saga.run({"items": [...], "amount": 99.99})

Usage Mode 2 - Imperative (via instance + add_step):
    >>> from sagaz import Saga
    >>>
    >>> saga = Saga(name="order-processing")
    >>> saga.add_step("create_order", create_order, cancel_order)
    >>> saga.add_step("charge", charge_payment, refund, depends_on=["create_order"])
    >>> result = await saga.run({"order_id": "123"})

With Listeners (Metrics, Logging, Outbox):
    >>> from sagaz.core.listeners import MetricsSagaListener, OutboxSagaListener
    >>>
    >>> class OrderSaga(Saga):
    ...     saga_name = "order-processing"
    ...     listeners = [MetricsSagaListener(), OutboxSagaListener(storage)]

Note: You cannot mix both approaches. Once you use decorators,
      add_step() will raise an error, and vice versa.
"""

# =============================================================================
# Configuration
# =============================================================================
from sagaz.core.config import SagaConfig, configure, get_config
from sagaz.core.decorators import (
    Saga,
    SagaStepDefinition,
    action,
    compensate,
    forward_recovery,
    step,
)
from sagaz.core.decorators._idempotency import release_step_key

# =============================================================================
# Exceptions
# =============================================================================
from sagaz.core.exceptions import (
    IdempotencyKeyRequiredError,
    MissingDependencyError,
    ParallelPivotsWarning,
    SagaAlreadyExistsError,
    SagaCancelledError,
    SagaCompensationError,
    SagaDefinitionError,
    SagaError,
    SagaExecutionError,
    SagaFailedError,
    SagaPersistenceError,
    SagaStepError,
    SagaTimeoutError,
    StepInDoubtError,
)

# =============================================================================
# Execution Graph (compensation and dependency management)
# =============================================================================
from sagaz.core.execution.graph import (
    CircularDependencyError,
    CompensationFailureStrategy,
    CompensationGraphError,
    CompensationNode,
    CompensationResult,
    CompensationType,
    SagaCompensationContext,
    SagaExecutionGraph,
)

# =============================================================================
# Orchestrator and Types
# =============================================================================
from sagaz.core.execution.orchestrator import SagaOrchestrator

# =============================================================================
# Pivot/Irreversible Steps (v1.3.0)
# =============================================================================
from sagaz.core.execution.pivot import (
    PivotInfo,
    RecoveryAction,
    SagaZones,
    StepZone,
    TaintPropagator,
)

# =============================================================================
# Listeners (observability and side effects)
# =============================================================================
from sagaz.core.listeners import (
    LoggingSagaListener,
    MetricsSagaListener,
    OutboxSagaListener,
    SagaListener,
    TracingSagaListener,
    default_listeners,
)

# =============================================================================
# Recovery (#971)
# =============================================================================
from sagaz.core.recovery_worker import Recovered, RecoveryWorker
from sagaz.core.replay import ReplayConfig, SnapshotStrategy

# =============================================================================
# Retries (#973)
# =============================================================================
from sagaz.core.retry import PermanentError, RetryPolicy

# =============================================================================
# Core Saga Classes
# =============================================================================
from sagaz.core.saga import SagaContext, SagaStep
from sagaz.core.storage import create_storage_manager
from sagaz.core.types import ParallelFailureStrategy, SagaResult, SagaStatus, SagaStepStatus

# =============================================================================
# Dry-Run Mode (ADR-019, v1.3.0)
# =============================================================================
from sagaz.dry_run import (
    DryRunEngine,
    DryRunMode,
    DryRunResult,
    SimulationResult,
    ValidationResult,
)

# =============================================================================
# Testing Utilities - Chaos Engineering (ADR-017)
# =============================================================================
from sagaz.testing import (
    ChaosDisabled,
    ChaosMonkey,
    ChaosReport,
    FaultType,
)

# =============================================================================
# Versioning & Schema Evolution (ADR-018)
# =============================================================================
from sagaz.versioning import (
    MigrationEngine,
    MigrationPathNotFoundError,
    SagaVersion,
    SagaVersionedMixin,
    SagaVersionError,
    SagaVersionNotFoundError,
    SagaVersionRegistry,
    SagaVersionResolver,
    SagaVersionSchemaError,
    VersionAlreadyRegisteredError,
)
from sagaz.versioning.version import Version

__all__ = [
    "ChaosDisabled",
    "ChaosMonkey",
    "ChaosReport",
    "CircularDependencyError",
    "CompensationFailureStrategy",
    "CompensationGraphError",
    "CompensationNode",
    "CompensationResult",
    "CompensationType",
    # =========================================================================
    # Dry-Run Mode (ADR-019, v1.3.0)
    # =========================================================================
    "DryRunEngine",
    "DryRunMode",
    "DryRunResult",
    "FaultType",
    # =========================================================================
    # Exceptions
    # =========================================================================
    "IdempotencyKeyRequiredError",
    "LoggingSagaListener",
    "MetricsSagaListener",
    "MigrationEngine",
    "MigrationPathNotFoundError",
    "MissingDependencyError",
    "OutboxSagaListener",
    "ParallelFailureStrategy",
    "ParallelPivotsWarning",
    "PermanentError",
    "PivotInfo",
    # =========================================================================
    # Pivot/Irreversible Steps (v1.3.0)
    # =========================================================================
    "Recovered",
    "RecoveryAction",
    "RecoveryWorker",
    "ReplayConfig",
    "RetryPolicy",
    # =========================================================================
    # Primary Exports (Recommended API)
    # =========================================================================
    "Saga",
    "SagaAlreadyExistsError",
    "SagaCancelledError",
    "SagaCompensationContext",
    "SagaCompensationError",
    "SagaConfig",
    "SagaContext",
    "SagaDefinitionError",
    "SagaError",
    "SagaExecutionError",
    # =========================================================================
    # Execution Graph
    # =========================================================================
    "SagaExecutionGraph",
    "SagaFailedError",
    # =========================================================================
    # Listeners
    # =========================================================================
    "SagaListener",
    # =========================================================================
    # Orchestrator
    # =========================================================================
    "SagaOrchestrator",
    "SagaPersistenceError",
    # =========================================================================
    # Types and Results
    # =========================================================================
    "SagaResult",
    "SagaStatus",
    "SagaStep",
    "SagaStepDefinition",
    "SagaStepError",
    "SagaStepStatus",
    "SagaTimeoutError",
    "SagaVersion",
    "SagaVersionError",
    "SagaVersionNotFoundError",
    "SagaVersionRegistry",
    "SagaVersionResolver",
    "SagaVersionSchemaError",
    "SagaVersionedMixin",
    "SagaZones",
    "SimulationResult",
    "SnapshotStrategy",
    "StepInDoubtError",
    "StepZone",
    "TaintPropagator",
    "TracingSagaListener",
    "ValidationResult",
    "Version",
    "VersionAlreadyRegisteredError",
    "__version__",
    "action",
    "compensate",
    "configure",
    "create_storage_manager",
    "default_listeners",
    "forward_recovery",
    "get_config",
    "release_step_key",
    "step",
]


def _installed_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("sagaz")
    except PackageNotFoundError:  # a source tree without installed metadata
        return "0+unknown"


__version__ = _installed_version()


def __getattr__(name: str) -> object:
    """Names resolved on first access, so ``import sagaz`` stays light."""
    if name == "cli_examples":  # backward compatibility; the CLI pulls in rich and click
        from sagaz.cli import examples

        return examples
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
