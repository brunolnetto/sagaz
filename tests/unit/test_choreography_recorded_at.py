"""Recording time on choreography events (#747, docs/reference/time-axes.md).

``Event.recorded_at`` is ``None`` on an event being published and set on an event
read back from the saga log; an envelope without it still parses.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

from sagaz.choreography.events import Event, EventBus
from sagaz.choreography.relay import ChoreographyRelay
from sagaz.choreography.state.saga_log import (
    SagaLogParticipantState,
    from_log_event,
    to_log_event,
)
from sagaz.core.storage.saga_log import ExportedEvent, InMemorySagaLogStore
from sagaz.integrations.cdc.saga_log import log_event_from_row
from sagaz.integrations.fluss import COLUMNS, fluss_row
from sagaz.integrations.schema_registry import envelope_schema
from tests.unit.test_saga_log_cdc_reader import row

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
T1 = datetime(2026, 11, 20, 12, 0, 3, tzinfo=UTC)


class TestEnvelope:
    def test_a_published_event_has_none_and_its_envelope_is_unchanged(self):
        event = Event("order.created", {"n": 1}, saga_id="t-1")
        assert event.recorded_at is None
        assert "recorded_at" not in event.to_dict()

    def test_an_envelope_written_before_747_parses(self):
        old = {
            "event_type": "order.created",
            "data": {"n": 1},
            "event_id": "e-1",
            "saga_id": "t-1",
            "created_at": T0.isoformat(),
        }
        assert Event.from_dict(old).recorded_at is None
        assert Event.from_dict({**old, "recorded_at": None}).recorded_at is None

    def test_a_recorded_event_round_trips(self):
        event = Event("order.created", saga_id="t-1", created_at=T0, recorded_at=T1)
        payload = json.loads(json.dumps(event.to_dict()))
        assert payload["recorded_at"] == T1.isoformat()
        back = Event.from_dict(payload)
        assert back.recorded_at == T1
        assert back.created_at == T0

    def test_a_naive_recording_time_is_utc(self):
        payload = Event("x", created_at=T0).to_dict()
        payload["recorded_at"] = "2026-11-20T12:00:03"
        assert Event.from_dict(payload).recorded_at == T1

    def test_the_registry_envelope_has_no_recording_time(self):
        """Published events never carry it, so the registered schemas do not change."""
        payload = {"type": "record", "name": "p", "fields": []}
        schema = json.loads(envelope_schema("x", payload, envelope="choreography"))
        assert "recorded_at" not in [f["name"] for f in schema["fields"]]


class TestUnifiedLog:
    def test_the_log_entry_does_not_take_the_events_recording_time(self):
        entry = to_log_event(Event("x", saga_id="t-1", created_at=T0, recorded_at=T1))
        assert entry.occurred_at == T0
        assert entry.recorded_at is None  # the log sets its own on write

    async def test_an_event_read_back_from_the_log_carries_it(self):
        log = InMemorySagaLogStore()
        state = SagaLogParticipantState(log)
        sent: list[Event] = []

        async def send(event: Event) -> None:
            sent.append(event)

        published = Event("order.created", saga_id="t-1", created_at=T0)
        await state.publish("orders", published, send, begin=True)
        (entry,) = await log.events("t-1")
        read = from_log_event(entry)
        assert entry.recorded_at is not None
        assert read.recorded_at == entry.recorded_at
        assert read.created_at == T0
        assert published.recorded_at is None

    async def test_publishing_through_the_outbox_leaves_it_unset(self):
        log = InMemorySagaLogStore()
        bus = EventBus()
        received: list[Event] = []

        async def collect(event: Event) -> None:
            received.append(event)

        bus.subscribe("*", collect)
        state = SagaLogParticipantState(log)
        await state.publish("orders", Event("x", saga_id="t-1"), bus.publish, begin=True)
        relay = ChoreographyRelay(log.outbox_storage(), bus)
        assert await relay.relay() == 1
        await relay.close()
        assert [e.recorded_at for e in received] == [None]
        assert "recorded_at" not in received[0].to_dict()


class TestExporters:
    def test_cdc_rows_carry_it(self):
        assert log_event_from_row(row()).recorded_at is None  # before #747
        recorded = log_event_from_row(row(recorded_at="2026-11-20 12:00:03+00"))
        assert recorded.recorded_at == T1

    def test_the_fluss_table_leaves_it_out(self):
        """Existing Fluss and Iceberg tables have no such column (see fluss.COLUMNS)."""
        entry = log_event_from_row(row(recorded_at="2026-11-20 12:00:03+00"))
        assert "recorded_at" not in fluss_row(ExportedEvent(entry))
        assert "recorded_at" not in dict(COLUMNS)
