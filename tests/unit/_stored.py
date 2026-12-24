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
