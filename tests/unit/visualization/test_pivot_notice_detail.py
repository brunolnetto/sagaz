"""The monitor's transaction detail leaves the pivot notice out of the steps (#721).

A participant records ``choreography.pivoted`` as an activity, so a compensation can
read back what stays done; it is not a step. Its log entry is a pivot notice by event
type, whatever kind it was written with (docs/reference/lifecycle-reports.md).
"""

from __future__ import annotations

import pytest

from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log._model import (
    PIVOT_NOTICE,
    TRANSACTION_MARKER,
    Activity,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    Transaction,
)
from sagaz.visualization.gradio import _data as data
from sagaz.visualization.gradio._app import STATUSES


@pytest.mark.parametrize("kind", [EventKind.BUSINESS, EventKind.PIVOT])
async def test_the_notice_is_not_a_step_and_reads_as_pivot(kind):
    log = InMemorySagaLogStore()
    transaction = Transaction(
        "t-1", "order.created", Coordination.CHOREOGRAPHED, status="partially_committed"
    )
    created = LogEvent("t-1", "order.created", EventKind.BUSINESS, source="orders")
    notice = LogEvent("t-1", PIVOT_NOTICE, kind, source="payments", causation_id=created.event_id)
    activities = [
        Activity("t-1", "payments:a", "payments", "order.created", status="completed"),
        Activity("t-1", "payments:n", "payments", PIVOT_NOTICE, status="completed"),
        Activity("t-1", "payments:m", "payments", TRANSACTION_MARKER, status="completed"),
    ]
    await log.write(LogWrite(transaction, events=[created, notice], activities=activities))
    detail = await data.transaction_detail(log, "default", "t-1")
    assert [s["step"] for s in detail["steps"]] == ["order.created"]
    assert [e["kind"] for e in detail["events"]] == ["business", "pivot"]
    assert detail["status"] == "partially_committed"
    assert "class e1 completed" in detail["mermaid"]


def test_the_status_filter_offers_both_pivot_outcomes():
    assert {"partially_committed", "forward_recovery"} <= set(STATUSES)
