"""The choreography engine's control events through a schema registry (#768).

The events are produced by a real engine on the in-process bus: a failed handler after a
pivot, an expired deadline (processing and event time), a late event, a handler that
completes after its participant compensated (the ``late`` report, #945), and an engine
announcing its participants. Each one must round-trip through a strict serializer
(``on_missing="error"``) in Avro and JSON Schema, so a payload field the engine adds
without a schema fails here.
"""

from __future__ import annotations

import io
import json

import pytest
from click.testing import CliRunner

pytest.importorskip("confluent_kafka.schema_registry")

import fastavro  # noqa: E402
from confluent_kafka.schema_registry._async.mock_schema_registry_client import (  # noqa: E402
    AsyncMockSchemaRegistryClient,
)

from sagaz import RecoveryAction  # noqa: E402
from sagaz.choreography import (  # noqa: E402
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    ChoreographedSaga,
    ChoreographyEngine,
    Event,
    EventBus,
)
from sagaz.choreography.events import PARTICIPANT  # noqa: E402
from sagaz.choreography.protocol import CONTROL_EVENTS  # noqa: E402
from sagaz.cli.app import cli  # noqa: E402
from sagaz.integrations._control_schemas import CONTROL_FIELDS  # noqa: E402
from sagaz.integrations.schema_registry import (  # noqa: E402
    CONTROL_EVENT_TYPES,
    SchemaError,
    SchemaRegistrySerializer,
    control_payload_schema,
)
from tests.unit.test_choreography_compensation import Orders  # noqa: E402
from tests.unit.test_choreography_inflight import Run as InFlightRun  # noqa: E402
from tests.unit.test_choreography_inflight import Shop as InFlightShop  # noqa: E402
from tests.unit.test_choreography_lateness import (  # noqa: E402
    SHIPPED,
    Shop,
    clock,  # noqa: F401 - the fixture
)
from tests.unit.test_choreography_pivot import Run  # noqa: E402
from tests.unit.test_choreography_pivot import Shop as PivotShop  # noqa: E402
from tests.unit.test_choreography_recovery_handlers import Run as StoppingRun  # noqa: E402
from tests.unit.test_choreography_recovery_handlers import Shop as StoppingShop  # noqa: E402
from tests.unit.test_choreography_resume_resolve import Desk, stopping  # noqa: E402

FORMATS = ["avro", "json"]


def control(events: list[Event]) -> list[Event]:
    return [e for e in events if e.event_type in CONTROL_EVENT_TYPES]


@pytest.fixture
async def produced(clock) -> list[Event]:  # noqa: F811
    """Control events of every kind, as the engine publishes them."""
    events: list[Event] = []
    run = Run(PivotShop(fails="ship"))  # payments pivots, then shipping fails
    await run.go()
    events += control(run.seen)
    shop = StoppingShop([RecoveryAction.MANUAL_INTERVENTION], failures=99)
    stopped = StoppingRun(shop)  # shipping stops for forward recovery after the pivot
    await stopped.go()
    events += control(stopped.seen)
    async with Desk(stopping()) as desk:  # an operator resumes, skips and resolves it
        await desk.begin()
        first = desk.stop_notice()
        await desk.resume(data_update={"carrier": {"name": "backup", "tries": [1, 2]}})
        await desk.resume(first)  # refused
        emit = [{"event_type": "order.delayed", "data": {"days": 2}}]
        await desk.resume(skip=True, emit=emit)
        events += control(desk.seen)
    async with Desk(stopping()) as desk:
        await desk.begin()
        await desk.resolve("completed", note="paid by hand", replayed_as="t-2")
        events += control(desk.seen)
    late = InFlightRun(InFlightShop(), {})  # a handler completes after it compensated
    await late.go()
    events += control(late.seen)
    async with Shop(clock) as shop:  # an event-time deadline, and a late completion
        await shop.begin()
        await shop.deliver(SHIPPED, created=20, arrives=45)
        events += control(shop.bus.published)
    for owner in (None, Orders(name="orders")):  # deadlines expiring: event, processing time
        async with Shop(clock, owner=owner) as shop:
            await shop.begin()
            await shop.engine.deadlines.expire(shop.at(100))
            events += control(shop.bus.published)
    bus = EventBus()
    engine = ChoreographyEngine(bus, service="shop")
    engine.register(ChoreographedSaga(name="orders"))
    await engine.start()
    await engine.stop()
    events += control(bus.published)
    return events


def test_every_control_event_the_engine_owns_has_a_schema():
    """A control event type added to the engine needs its schema here (#945)."""
    assert set(CONTROL_FIELDS) == set(CONTROL_EVENTS)


def test_the_scenarios_produce_every_control_event_and_payload_field(produced):
    """Guards the fixture: each type, and each field of its schema, is exercised."""
    assert {e.event_type for e in produced} == set(CONTROL_EVENTS)
    for event_type, fields in CONTROL_FIELDS.items():
        seen = {key for e in produced if e.event_type == event_type for key in e.data}
        assert seen == {name for name, *_ in fields}, event_type
    assert any(e.data.get("kept") for e in produced if e.event_type == COMPENSATED)
    assert any(e.data.get("late") is True for e in produced if e.event_type == COMPENSATED)


def test_every_payload_field_the_engine_sends_is_in_its_schema(produced):
    """A field the engine sends without a schema is dropped or refused by a reader (#945)."""
    for event in produced:
        for fmt in FORMATS:
            schema = control_payload_schema(event.event_type, fmt)
            assert schema is not None, event.event_type
            names = (
                {f["name"] for f in schema["fields"]}
                if fmt == "avro"
                else set(schema["properties"])
            )
            missing = set(event.data) - names
            assert not missing, f"{event.event_type} ({fmt}) has no schema for {sorted(missing)}"


@pytest.mark.parametrize("fmt", FORMATS)
async def test_a_strict_serializer_round_trips_every_control_event(produced, fmt):
    registry = AsyncMockSchemaRegistryClient({"url": "mock://registry"})
    serializer = SchemaRegistrySerializer(
        registry, {}, format=fmt, envelope="choreography", on_missing="error"
    )
    for event in produced:
        value = await serializer.serialize("sagaz.choreography", event.to_dict(), event.event_type)
        assert value[:1] == b"\x00"
        received = Event.from_dict(await serializer.deserialize("sagaz.choreography", value))
        assert received.to_dict() == event.to_dict(), event.event_type
    assert sorted(await registry.get_subjects()) == sorted(
        f"sagaz.choreography-sagaz.choreography.{t.replace('.', '_')}" for t in CONTROL_FIELDS
    )


@pytest.mark.parametrize("fmt", FORMATS)
async def test_a_business_event_without_a_schema_still_fails(fmt):
    registry = AsyncMockSchemaRegistryClient({"url": "mock://registry"})
    serializer = SchemaRegistrySerializer(registry, {}, format=fmt, envelope="choreography")
    event = Event("order.created", {"order_id": "o-1"}, saga_id="s-1")
    with pytest.raises(SchemaError, match="no schema for event type 'order.created'"):
        await serializer.serialize("sagaz.choreography", event.to_dict(), event.event_type)


async def test_control_schemas_belong_to_the_choreography_envelope():
    registry = AsyncMockSchemaRegistryClient({"url": "mock://registry"})
    outbox = SchemaRegistrySerializer(registry, {})
    assert outbox.payload_schema(COMPENSATE) is None
    with pytest.raises(SchemaError):
        outbox.schema(COMPENSATE)
    lenient = SchemaRegistrySerializer(registry, {}, envelope="choreography", on_missing="json")
    event = Event(PIVOTED, {"participant": "payments"}, saga_id="s-1")
    assert (await lenient.serialize("t", event.to_dict(), PIVOTED))[:1] == b"\x00"


async def test_a_schema_of_yours_takes_precedence():
    mine = {"type": "record", "name": "Mine", "fields": [{"name": "participant", "type": "string"}]}
    registry = AsyncMockSchemaRegistryClient({"url": "mock://registry"})
    serializer = SchemaRegistrySerializer(registry, {COMPENSATE: mine}, envelope="choreography")
    assert serializer.payload_schema(COMPENSATE) == mine


def test_only_participant_is_required():
    for event_type, fields in CONTROL_FIELDS.items():
        avro = control_payload_schema(event_type, "avro")
        assert [f["name"] for f in avro["fields"] if "default" not in f] == [
            name for name, _, required in fields if required
        ]
        assert control_payload_schema(event_type, "json")["required"] == [
            name for name, _, required in fields if required
        ]
    assert control_payload_schema("order.created") is None


@pytest.mark.parametrize("event_type", sorted(CONTROL_FIELDS))
def test_backward_compatible_with_a_payload_of_only_its_required_fields(event_type):
    """BACKWARD (ADR-014): the shipped schema reads a record its smallest writer wrote, so
    fields can be added; and a later schema with one more optional field reads its records.
    """
    shipped = control_payload_schema(event_type, "avro")
    required = [f for f in shipped["fields"] if "default" not in f]
    minimal = {**shipped, "fields": required}
    later = {
        **shipped,
        "fields": [*shipped["fields"], {"name": "x", "type": ["null", "string"], "default": None}],
    }
    record = {f["name"]: "p" for f in required}
    for writer, reader in ((minimal, shipped), (shipped, later)):
        buffer = io.BytesIO()
        fastavro.schemaless_writer(buffer, fastavro.parse_schema(writer), record)
        buffer.seek(0)
        read = fastavro.schemaless_reader(
            buffer, fastavro.parse_schema(writer), fastavro.parse_schema(reader)
        )
        assert {k: v for k, v in read.items() if v not in (None, [])} == record


def test_the_cli_prints_a_control_schema_without_a_payload_file():
    result = CliRunner().invoke(
        cli, ["schema", "envelope", COMPENSATE, "--envelope", "choreography"]
    )
    assert result.exit_code == 0, result.output
    schema = json.loads(result.output)
    assert schema["name"] == "choreography_compensate"
    data = next(f for f in schema["fields"] if f["name"] == "data")
    assert data["type"] == control_payload_schema(COMPENSATE)
    refused = CliRunner().invoke(cli, ["schema", "envelope", "order.created"])
    assert refused.exit_code != 0
    assert "except for a control event" in refused.output
