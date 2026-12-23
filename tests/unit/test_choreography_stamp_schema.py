"""The choreography stamp through the wire formats (#758, ADR-044 section 7).

The stamp ``"<name>@<version>"`` is an optional envelope field with a null default: an
envelope that lacks it reads newer messages (FORWARD), the envelope that has it reads
older ones (BACKWARD), and a stamping producer never loses it without an error.
"""

from __future__ import annotations

import io
import json

import pytest

from sagaz.choreography import Event
from sagaz.choreography.buses.redis_streams import _event_to_fields, _fields_to_event

STAMPED = Event("order.created", {"order_id": "o-1"}, saga_id="s-1", choreography="checkout@1.2.0")
ORDER = {"type": "record", "name": "Order", "fields": [{"name": "order_id", "type": "string"}]}
ORDER_JSON = {"type": "object", "properties": {"order_id": {"type": "string"}}}


def redis(fields: dict[str, str]) -> dict[bytes, bytes]:
    return {k.encode(): v.encode() for k, v in fields.items()}


def test_redis_streams_carry_the_stamp_only_when_set():
    assert _fields_to_event(redis(_event_to_fields(STAMPED))) == STAMPED
    plain = Event("order.created", saga_id="s-1")
    assert "choreography" not in _event_to_fields(plain)
    assert _fields_to_event(redis(_event_to_fields(plain))).choreography is None


def test_an_envelope_written_before_the_stamp_reads_as_unstamped():
    older = {k: v for k, v in STAMPED.to_dict().items() if k != "choreography"}
    assert Event.from_dict(older).choreography is None
    assert Event.from_dict(json.loads(json.dumps(STAMPED.to_dict()))) == STAMPED


class TestSchemaRegistry:
    @pytest.fixture(autouse=True)
    def _needs_the_registry(self):
        pytest.importorskip("confluent_kafka.schema_registry")
        pytest.importorskip("fastavro")

    def envelopes(self) -> tuple[dict, dict]:
        from sagaz.integrations.schema_registry import envelope_schema

        new = json.loads(envelope_schema("order.created", ORDER, envelope="choreography"))
        old = {**new, "fields": [f for f in new["fields"] if f["name"] != "choreography"]}
        return old, new

    def test_the_stamp_is_optional_with_a_null_default(self):
        from sagaz.integrations.schema_registry import envelope_schema

        _, new = self.envelopes()
        field = next(f for f in new["fields"] if f["name"] == "choreography")
        assert field == {"name": "choreography", "type": ["null", "string"], "default": None}
        schema = json.loads(
            envelope_schema("order.created", ORDER, format="json", envelope="choreography")
        )
        assert schema["properties"]["choreography"] == {"type": ["string", "null"]}
        assert "choreography" not in schema["required"]

    @pytest.mark.parametrize(
        ("writer", "reader", "expected"),
        [("old", "new", None), ("new", "old", "absent"), ("new", "new", "checkout@1.2.0")],
        ids=["backward", "forward", "same"],
    )
    def test_both_directions_are_compatible(self, writer, reader, expected):
        import fastavro

        schemas = dict(zip(("old", "new"), self.envelopes(), strict=True))
        record = {**STAMPED.to_dict(), "data": dict(STAMPED.data)}
        if writer == "old":
            record.pop("choreography")
        buffer = io.BytesIO()
        fastavro.schemaless_writer(buffer, fastavro.parse_schema(schemas[writer]), record)
        buffer.seek(0)
        read = fastavro.schemaless_reader(
            buffer, fastavro.parse_schema(schemas[writer]), fastavro.parse_schema(schemas[reader])
        )
        assert read.get("choreography", "absent") == expected

    @pytest.mark.parametrize("fmt", ["avro", "json"])
    async def test_a_stamped_event_round_trips(self, fmt):
        from confluent_kafka.schema_registry._async.mock_schema_registry_client import (
            AsyncMockSchemaRegistryClient,
        )

        from sagaz.integrations.schema_registry import SchemaRegistrySerializer

        registry = AsyncMockSchemaRegistryClient({"url": "mock://registry"})
        serializer = SchemaRegistrySerializer(
            registry,
            {"order.created": ORDER if fmt == "avro" else ORDER_JSON},
            format=fmt,
            envelope="choreography",
        )
        for event in (STAMPED, Event("order.created", {"order_id": "o-2"}, saga_id="s-2")):
            value = await serializer.serialize("t", event.to_dict(), event.event_type)
            assert Event.from_dict(await serializer.deserialize("t", value)) == event

    async def test_an_envelope_without_the_field_refuses_rather_than_drops_it(self, monkeypatch):
        """ADR-044's trap: Avro writes only the schema's fields, so a stamping producer on an
        envelope without the stamp would lose it silently."""
        from confluent_kafka.schema_registry._async.mock_schema_registry_client import (
            AsyncMockSchemaRegistryClient,
        )

        import sagaz.integrations.schema_registry as schema_registry

        older = [f for f in schema_registry._FIELDS["choreography"] if f[0] != "choreography"]
        monkeypatch.setitem(schema_registry._FIELDS, "choreography", older)
        registry = AsyncMockSchemaRegistryClient({"url": "mock://registry"})
        serializer = schema_registry.SchemaRegistrySerializer(
            registry, {"order.created": ORDER}, envelope="choreography"
        )
        with pytest.raises(schema_registry.SchemaError, match=r"no field for \['choreography'\]"):
            await serializer.serialize("t", STAMPED.to_dict(), STAMPED.event_type)
        plain = Event("order.created", {"order_id": "o-1"}, saga_id="s-1")
        assert await serializer.serialize("t", plain.to_dict(), plain.event_type)

    def test_every_field_an_event_publishes_is_in_the_envelope(self):
        from sagaz.choreography._shared_deadline import SharedDeadline
        from sagaz.integrations.schema_registry import _FIELDS

        full = Event(
            "order.created",
            saga_id="s",
            causation_id="c",
            source="orders",
            trace_context={"traceparent": "x"},
            lineage=(("e", "orders"),),
            deadline=SharedDeadline("orders", STAMPED.created_at, STAMPED.created_at),
            choreography="checkout@1.2.0",
            signature={"v": "1", "alg": "ed25519", "key": "k", "sig": "s"},
        )
        assert set(full.to_dict()) == {name for name, *_ in _FIELDS["choreography"]}
