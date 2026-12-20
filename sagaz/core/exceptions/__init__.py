"""
All saga-related exceptions.

Provides comprehensive exception hierarchy for saga processing,
dependency management, and idempotency control.
"""

from sagaz.core.exceptions._dependency import MissingDependencyError
from sagaz.core.exceptions._idempotency import (
    IdempotencyKeyMissingInPayloadError,
    IdempotencyKeyRequiredError,
)
from sagaz.core.exceptions._saga import (
    ParallelPivotsWarning,
    SagaAlreadyExistsError,
    SagaCancelledError,
    SagaCompensationError,
    SagaDefinitionError,
    SagaDependencyError,
    SagaError,
    SagaExecutionError,
    SagaFailedError,
    SagaPersistenceError,
    SagaStepError,
    SagaTimeoutError,
    StepInDoubtError,
)

__all__ = [
    "IdempotencyKeyMissingInPayloadError",
    "IdempotencyKeyRequiredError",
    "MissingDependencyError",
    "ParallelPivotsWarning",
    "SagaAlreadyExistsError",
    "SagaCancelledError",
    "SagaCompensationError",
    "SagaDefinitionError",
    "SagaDependencyError",
    "SagaError",
    "SagaExecutionError",
    "SagaFailedError",
    "SagaPersistenceError",
    "SagaStepError",
    "SagaTimeoutError",
    "StepInDoubtError",
]
