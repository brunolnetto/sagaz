"""Compensating a declarative saga's run, pivot-aware (v1.3.0, #550).

Split from ``_execution`` (#716): the execution engine compensates the steps that ran,
in the compensation graph's order, and stops at pivot boundaries.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from sagaz.core.events import StepCompensated, StepCompensationFailed
from sagaz.core.logger import get_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sagaz.core.decorators import Saga
    from sagaz.core.decorators._idempotency import StepKeys
    from sagaz.core.decorators._step_ledger import StepLedger
    from sagaz.core.events import SagaEvent

logger = get_logger("sagaz.core.decorators._execution")


class _EngineCompensationMixin:
    """Runs the compensations of a failed run for the execution engine."""

    saga: Saga
    _ledger: StepLedger
    _step_keys: StepKeys
    _compensation_failed: bool
    _compensation_errors: dict[str, BaseException]

    if TYPE_CHECKING:

        def _get_saga_name(self) -> str: ...
        def _compensable(self, step_id: str) -> bool: ...
        async def _notify_listeners(self, event_name: str, *args: Any) -> None: ...
        async def _call_hook(self, hook: object, *args: Any) -> None: ...
        async def _chart_compensating(self, step_id: str) -> None: ...
        async def _chart_step(self, step_id: str, event: str) -> None: ...
        async def _chart_compensation_failed(self, step_id: str) -> None: ...
        async def _attempt_compensation(self, step_id: str, node: object) -> None: ...
        async def _checkpoint(self) -> None: ...
        async def _record_after_failure(
            self, event_type: type[SagaEvent], **fields: Any
        ) -> None: ...

    async def _compensate(self) -> None:
        """Execute compensations in dependency order, respecting pivot boundaries.

        v1.3.0: Compensation stops at pivot boundaries. Tainted steps (ancestors
        of completed pivots) are skipped, as are pivot steps themselves.
        """
        comp_levels = self.saga._compensation_graph.get_compensation_order()

        # Track how many steps we skip due to taint
        skipped_count = 0

        for level in comp_levels:
            compensable_steps = [step_id for step_id in level if self._compensable(step_id)]
            skipped_count += len(level) - len(compensable_steps)

            if compensable_steps:
                tasks = [self._execute_compensation(step_id) for step_id in compensable_steps]
                # In parallel: each logs its own error, and the others still run. An
                # interruption that is not an error (SystemExit, KeyboardInterrupt) ends
                # the compensation, instead of passing for a compensated step (#969).
                results = await asyncio.gather(*tasks, return_exceptions=True)
                _raise_interruption(results)

        if skipped_count > 0:
            logger.info(f"Pivot-aware compensation: skipped {skipped_count} tainted/pivot steps")

    async def _execute_compensation(self, step_id: str) -> None:
        """Execute a single compensation with lifecycle hook and listeners."""
        node = self.saga._compensation_graph.get_compensation_info(step_id)
        if not node:
            return

        if not self._compensable(step_id):  # taint may have changed since the level was built
            return

        saga_name = self._get_saga_name()

        # Get the on_compensate hook from the step definition
        step = self.saga._step_registry.get(step_id)
        on_compensate = step.on_compensate if step else None

        try:
            # Notify listeners: compensation starting
            await self._notify_listeners(
                "on_compensation_start", saga_name, step_id, self.saga._context
            )

            # Call on_compensate hook before compensation
            await self._call_hook(on_compensate, self.saga._context, step_id)

            await self._chart_compensating(step_id)
            await self._attempt_compensation(step_id, node)  # retries, backoff (#550)
            self.saga._context[f"__{step_id}_compensated"] = True
            await self._step_keys.compensated(step_id)
            self._ledger.compensated(step_id)
            await self._chart_step(step_id, "compensated")
            await self._checkpoint()
            await self._record_after_failure(StepCompensated, step_name=step_id)

            # Notify listeners: compensation complete
            await self._notify_listeners(
                "on_compensation_complete", saga_name, step_id, self.saga._context
            )
        except Exception as e:
            # Log but don't fail - we want all compensations to attempt
            self.saga._context[f"__{step_id}_compensation_error"] = str(e)
            self._compensation_failed = True
            self._compensation_errors[step_id] = e
            await self._chart_compensation_failed(step_id)
            await self._notify_listeners(
                "on_compensation_failed", saga_name, step_id, self.saga._context, e
            )
            await self._record_after_failure(
                StepCompensationFailed,
                step_name=step_id,
                error_type=type(e).__name__,
                error_message=str(e) or type(e).__name__,
            )


def _raise_interruption(results: Sequence[object]) -> None:
    """Raise the first result that is a ``BaseException`` but not an ``Exception``."""
    for result in results:
        if isinstance(result, BaseException) and not isinstance(result, Exception):
            raise result
