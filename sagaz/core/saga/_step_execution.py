"""
Step-level execution logic for Saga pattern

Handles:
- Step execution with timeout protection
- Retry logic with exponential backoff
- Step state transitions
- Error handling and step-specific failures
"""

import asyncio
import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING

from sagaz.core.exceptions import SagaStepError, SagaTimeoutError
from sagaz.core.tenant import capped_retries, capped_timeout
from sagaz.core.types import SagaStepStatus

if TYPE_CHECKING:
    from sagaz.core.saga import Saga
    from sagaz.core.saga._step import SagaStep

logger = logging.getLogger(__name__)


class StepExecutor:
    """Handles individual step execution with retry and timeout logic"""

    def __init__(self, saga: "Saga") -> None:
        self.saga = saga

    async def execute_step_with_retry(self, step: "SagaStep") -> None:
        """
        Execute a step with retry logic and exponential backoff

        Attempts step execution with configurable retry attempts and exponential backoff
        between retries. Raises the last error if all retries are exhausted.

        Args:
            step: The SagaStep to execute

        Raises:
            SagaTimeoutError: If step times out
            SagaStepError: If step fails
        """
        last_error: SagaTimeoutError | SagaStepError | None = None
        # Initial attempt + retries; a tenant quota may lower the retries (ADR-020).
        total_attempts = capped_retries(step.max_retries) + 1
        started = time.monotonic()
        await self.saga._step_event(step.name, "start")  # retries stay in "executing"

        for attempt in range(total_attempts):
            try:
                step.retry_count = attempt
                await self.execute_step(step)
                await self.saga._step_event(step.name, "succeed")
                # On the unified log a failed write raises SagaPersistenceError (#688).
                await self.saga._es_step_executed(
                    step.name, step.result, (time.monotonic() - started) * 1000, attempt + 1
                )
                return  # Success!

            except SagaTimeoutError as e:
                last_error = e
                logger.warning(
                    f"Step '{step.name}' timed out (attempt {attempt + 1}/{total_attempts})"
                )

            except SagaStepError as e:
                last_error = e
                logger.warning(
                    f"Step '{step.name}' failed (attempt {attempt + 1}/{total_attempts}): {e}"
                )

            # Exponential backoff before retry (configurable base timeout)
            if attempt < total_attempts - 1:
                backoff_time = self.saga.retry_backoff_base * (2**attempt)
                logger.info(f"Retrying step '{step.name}' in {backoff_time}s...")
                await asyncio.sleep(backoff_time)

        # All retries exhausted
        step.error = last_error
        assert last_error is not None, "last_error should be set after exhausting retries"
        await self.saga._es_step_failed(step.name, last_error, total_attempts)
        await self.saga._step_event(step.name, "fail")
        raise last_error

    async def execute_step(self, step: "SagaStep") -> None:
        """
        Execute a single step with timeout

        Executes the step action with timeout protection. On success, stores the result
        in the saga context for subsequent steps to access.

        Args:
            step: The SagaStep to execute

        Raises:
            SagaTimeoutError: If step execution exceeds timeout
            SagaStepError: If step action raises an exception
        """
        try:
            step.status = SagaStepStatus.EXECUTING
            logger.info(f"Executing step: {step.name}")

            # Execute with timeout
            step.result = await asyncio.wait_for(
                self.saga._invoke(step.action, self.saga.context),
                timeout=capped_timeout(step.timeout),
            )

            # Store result in context for next steps
            self.saga.context.set(step.name, step.result)

            step.status = SagaStepStatus.COMPLETED
            step.executed_at = datetime.now()
            logger.info(f"Step '{step.name}' completed successfully")

        except TimeoutError as exc:
            step.status = SagaStepStatus.FAILED
            error = SagaTimeoutError(f"Step '{step.name}' timed out after {step.timeout}s")
            step.error = error
            raise error from exc

        except Exception as e:
            step.status = SagaStepStatus.FAILED
            step.error = e
            msg = f"Step '{step.name}' failed: {e!s}"
            raise SagaStepError(msg) from e
