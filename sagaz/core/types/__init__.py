"""
Type definitions, enums, and dataclasses for Saga execution.

Extended in v1.3.0 with pivot/irreversible step support: the PARTIALLY_COMMITTED and
FORWARD_RECOVERY saga statuses. ``SagaResult``, what the classic engine's ``execute()``
returned, went with it in 3.0 (#692).
"""

from sagaz.core.types._enums import ParallelFailureStrategy, SagaStatus, SagaStepStatus

__all__ = [
    "ParallelFailureStrategy",
    "SagaStatus",
    "SagaStepStatus",
]
