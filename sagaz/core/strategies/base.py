"""
Base classes for parallel execution strategies

Defines the interface for handling parallel step failures in DAG sagas.
"""

from abc import ABC, abstractmethod
from typing import Any

# The one enum, from sagaz.core.types: this module defined a second one with the same
# members, which SagaConfig refused (#692).
from sagaz.core.types import ParallelFailureStrategy as ParallelFailureStrategy


class ParallelExecutionStrategy(ABC):
    """
    Base class for parallel execution strategies

    Defines how to handle parallel step execution and failures.
    """

    @abstractmethod
    async def execute_parallel_steps(self, steps: list[Any]) -> list[Any]:
        """
        Execute parallel steps according to the strategy

        Args:
            steps: List of steps to execute in parallel

        Returns:
            List of results from successful steps

        Raises:
            Exception: If strategy determines execution should fail
        """
        msg = "Subclasses must implement execute_parallel_steps"
        raise NotImplementedError(msg)
