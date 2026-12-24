"""Orchestrated runs as sagaz 2.x stored them, for the migration tests (3.0).

3.0 records every run in the saga log only, so these tests cannot make the classic rows
by running a saga any more. This writes what a 2.x run wrote: the saga storage record
(``sagas`` and its steps) and, for an event-sourced saga, its ADR-033 event stream with
the projection snapshots the recorder took.
"""

from __future__ import annotations

from typing import Any

from sagaz.core.events import (
    CompensationStarted,
    SagaCompleted,
    SagaRolledBack,
    SagaStarted,
    StepCompensated,
    StepExecuted,
    StepFailed,
)
from sagaz.core.storage.event_store.recorder import SagaEventRecorder
from sagaz.core.tenant import tenant_scope
from sagaz.core.types import SagaStatus


async def old_run(
    storage: Any,
    events: Any,
    saga_id: str,
    context: dict[str, Any],
    *,
    failed: bool = False,
    tenant: str = "default",
    threshold: int = 3,
) -> None:
    """An ``order`` run (reserve -> charge) that completed, or whose charge failed."""
    name = "order"
    reserved = {"reserved": context["order_id"]}
    steps = [{"name": "reserve", "status": "compensated" if failed else "completed"}]
    steps.append({"name": "charge", "status": "failed" if failed else "completed",
                  "error": "card declined" if failed else None})  # fmt: skip
    with tenant_scope(tenant):
        recorder = SagaEventRecorder(events, saga_id, name, threshold)
        await recorder.open()
        lifecycle: list[Any] = [
            SagaStarted(saga_id, saga_name=name, initial_context=context),
            StepExecuted(saga_id, saga_name=name, step_name="reserve", step_result=reserved),
        ]
        if failed:
            lifecycle += [
                StepFailed(
                    saga_id,
                    saga_name=name,
                    step_name="charge",
                    error_type="ValueError",
                    error_message="card declined",
                ),  # fmt: skip
                CompensationStarted(saga_id, saga_name=name),
                StepCompensated(saga_id, saga_name=name, step_name="reserve"),
                SagaRolledBack(saga_id, saga_name=name),
            ]
        else:
            lifecycle += [
                StepExecuted(
                    saga_id, saga_name=name, step_name="charge", step_result={"charged": 40}
                ),  # fmt: skip
                SagaCompleted(saga_id, saga_name=name),
            ]
        for event in lifecycle:
            await recorder.record(event)
        status = SagaStatus.ROLLED_BACK if failed else SagaStatus.COMPLETED
        final = {**context, **reserved, **({} if failed else {"charged": 40})}
        await storage.save_saga_state(saga_id, name, status, steps, final)
