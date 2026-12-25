"""A run's record as the saga log holds it, in the shape a classic record had (3.0)."""

from __future__ import annotations

from typing import Any

from sagaz.core.decorators._stored_run import step_records


async def stored(log: Any, saga_id: str) -> dict[str, Any] | None:
    """``status``, ``steps`` and ``context`` of *saga_id* on the saga log *log*."""
    transaction = await log.get_transaction(saga_id)
    if transaction is None:
        return None
    return {
        "saga_id": saga_id,
        "saga_name": transaction.flow,
        "status": transaction.status,
        "steps": step_records(await log.activities(saga_id)),
        "context": transaction.context,
    }


async def seed(
    log: Any,
    saga_id: str,
    status: str,
    steps: dict[str, str],
    *,
    flow: str = "order",
    errors: dict[str, str] | None = None,
) -> None:
    """Writes run *saga_id* in *status* to *log*, its steps in the *steps* states."""
    from datetime import UTC, datetime, timedelta

    from sagaz.core.storage.saga_log import Activity, Coordination, LogWrite, Transaction

    start = datetime(2026, 1, 1, tzinfo=UTC)
    run = Transaction(
        saga_id, flow, Coordination.ORCHESTRATED, status=status, initiator="orchestrator"
    )
    activities = [
        Activity(
            saga_id,
            name,
            "orchestrator",
            name,
            state,
            error=(errors or {}).get(name),
            started_at=start + timedelta(seconds=i),
            ended_at=None if state == "executing" else start + timedelta(seconds=i, milliseconds=1),
        )
        for i, (name, state) in enumerate(steps.items())
    ]
    await log.write(LogWrite(transaction=run, activities=activities))
