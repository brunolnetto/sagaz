"""The unified saga log is required persistence for orchestrated sagas (#688).

A transition the log cannot record stops the run: no later step runs, completed
steps are compensated, and the run never reports a durable success. An optional
ADR-033 event store keeps its best-effort contract, and
``tolerate_persistence_errors=True`` is the explicit way to get it on the log.
"""

from __future__ import annotations

import pytest

from sagaz import Saga, action, compensate
from sagaz.core.config import SagaConfig
from sagaz.core.exceptions import SagaFailedError, SagaPersistenceError, SagaStepError
from sagaz.core.storage.event_store import (
    InMemoryEventStore,
    SagaEventRecorder,
    recording_required,
)
from sagaz.core.storage.saga_log import InMemorySagaLogStore, LogWrite
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.types import SagaStatus


class FailingLog(InMemorySagaLogStore):
    """An in-memory saga log whose write fails for the chosen event types."""

    def __init__(self, *failing: str) -> None:
        super().__init__()
        self.failing = set(failing)

    async def write(self, batch: LogWrite):
        if any(event.event_type in self.failing for event in batch.events):
            msg = "saga log unavailable"
            raise ConnectionError(msg)
        return await super().write(batch)


class FailingEventStore(InMemoryEventStore):
    async def append(self, event):
        msg = "event store unavailable"
        raise ConnectionError(msg)


def order_saga(*, tolerate: bool = False, fail_charge: bool = False, ran=None, **meta):
    """reserve -> charge -> ship, recording on ``meta`` (``saga_log`` or ``event_store``)."""
    ran = ran if ran is not None else []

    class OrderSaga(Saga):
        saga_name = "order"

        class Meta:
            pass

        @action("reserve")
        async def reserve(self, ctx):
            ran.append("reserve")
            return {"reservation": "r-1"}

        @compensate("reserve")
        async def release(self, ctx):
            ran.append("release")

        @action("charge", depends_on=["reserve"], max_retries=0)
        async def charge(self, ctx):
            ran.append("charge")
            if fail_charge:
                msg = "card declined"
                raise ValueError(msg)
            return {"charge": "ch-1"}

        @compensate("charge")
        async def refund(self, ctx):
            ran.append("refund")

        @action("ship", depends_on=["charge"])
        async def ship(self, ctx):
            ran.append("ship")

    for key, value in meta.items():
        setattr(OrderSaga.Meta, key, value)
    config = SagaConfig(metrics=False, logging=False, tolerate_persistence_errors=tolerate)
    return OrderSaga(config=config), ran


def unified(log, **kwargs):
    return order_saga(storage_layout="unified", saga_log=log, **kwargs)


class TestPolicy:
    def test_the_unified_log_is_authoritative(self):
        assert SagaLogEventStore.authoritative is True
        assert InMemoryEventStore.authoritative is False

    def test_required_on_the_log_unless_tolerated(self):
        log = SagaLogEventStore(InMemorySagaLogStore())
        assert recording_required(log, SagaConfig(metrics=False, logging=False)) is True
        tolerant = SagaConfig(metrics=False, logging=False, tolerate_persistence_errors=True)
        assert recording_required(log, tolerant) is False
        assert recording_required(log, None) is True

    def test_never_required_on_an_optional_event_store(self):
        config = SagaConfig(metrics=False, logging=False)
        assert recording_required(InMemoryEventStore(), config) is False

    async def test_a_required_recorder_raises_and_counts(self):
        from sagaz.core.events import SagaStarted

        recorder = SagaEventRecorder(FailingEventStore(), "s-1", "order", required=True)
        with pytest.raises(SagaPersistenceError) as raised:
            await recorder.record(SagaStarted("s-1", initial_context={}))
        assert raised.value.saga_id == "s-1"
        assert raised.value.phase == "record SagaStarted"
        assert isinstance(raised.value.__cause__, ConnectionError)

    async def test_an_optional_recorder_returns_none(self):
        from sagaz.core.events import SagaStarted

        recorder = SagaEventRecorder(FailingEventStore(), "s-1", "order")
        assert await recorder.record(SagaStarted("s-1", initial_context={})) is None


class TestDeclarativeUnified:
    async def test_a_failed_start_runs_no_step(self):
        log = FailingLog("SagaStarted")
        saga, ran = unified(log)
        with pytest.raises(SagaPersistenceError) as raised:
            await saga.run({}, saga_id="s-1")
        assert raised.value.phase == "record SagaStarted"
        assert ran == []
        assert await log.get_transaction("s-1") is None

    async def test_a_failed_step_record_stops_and_compensates(self):
        log = FailingLog("StepExecuted")
        saga, ran = unified(log)
        with pytest.raises(SagaFailedError) as raised:
            await saga.run({}, saga_id="s-1")
        # reserve ran, its record failed: no later step runs, and reserve is undone.
        assert ran == ["reserve", "release"]
        assert isinstance(raised.value.__cause__, SagaPersistenceError)
        assert raised.value.__cause__.phase == "record StepExecuted"
        assert raised.value.status == SagaStatus.ROLLED_BACK
        transaction = await log.get_transaction("s-1")
        assert transaction.status == "rolled_back"

    async def test_a_failed_completion_record_is_not_a_success(self):
        log = FailingLog("SagaCompleted")
        saga, ran = unified(log)
        with pytest.raises(SagaPersistenceError) as raised:
            await saga.run({}, saga_id="s-1")
        assert raised.value.phase == "record SagaCompleted"
        assert ran == ["reserve", "charge", "ship"]
        transaction = await log.get_transaction("s-1")
        assert transaction.status != "completed"

    async def test_a_failed_compensation_record_keeps_the_original_failure(self):
        log = FailingLog("StepCompensated")
        saga, ran = unified(log, fail_charge=True)
        with pytest.raises(SagaFailedError) as raised:
            await saga.run({}, saga_id="s-1")
        assert ran == ["reserve", "charge", "release"]
        # The step's error stays the cause; the missed write is reported in a note.
        assert isinstance(raised.value.__cause__, ValueError)
        notes = "\n".join(getattr(raised.value, "__notes__", []))
        assert "record StepCompensated" in notes

    async def test_a_failed_terminal_record_of_a_failing_run_is_a_note(self):
        log = FailingLog("SagaRolledBack")
        saga, ran = unified(log, fail_charge=True)
        with pytest.raises(SagaFailedError) as raised:
            await saga.run({}, saga_id="s-1")
        assert isinstance(raised.value.__cause__, ValueError)
        notes = "\n".join(getattr(raised.value, "__notes__", []))
        assert "record SagaRolledBack" in notes

    async def test_tolerate_persistence_errors_keeps_going(self):
        log = FailingLog("StepExecuted")
        saga, ran = unified(log, tolerate=True)
        result = await saga.run({}, saga_id="s-1")
        assert ran == ["reserve", "charge", "ship"]
        assert result["charge"] == "ch-1"

    async def test_a_healthy_log_completes(self):
        log = InMemorySagaLogStore()
        saga, ran = unified(log)
        await saga.run({}, saga_id="s-1")
        assert ran == ["reserve", "charge", "ship"]
        assert (await log.get_transaction("s-1")).status == "completed"


class TestDeclarativeEventSourced:
    """ADR-033 event sourcing stays best effort (unchanged by #688)."""

    async def test_a_failing_event_store_does_not_fail_the_saga(self):
        saga, ran = order_saga(storage_strategy="event_sourced", event_store=FailingEventStore())
        result = await saga.run({}, saga_id="s-1")
        assert ran == ["reserve", "charge", "ship"]
        assert result["charge"] == "ch-1"
