"""Payload schemas of the choreography engine's own events (#768).

The engine publishes control events on the bus: ``choreography.compensate``,
``choreography.compensated``, ``choreography.pivoted`` and, with ``service=``,
``choreography.participant``. Their payload is fixed by sagaz, so sagaz ships their
schemas: a :class:`~sagaz.integrations.schema_registry.SchemaRegistrySerializer` with the
choreography envelope knows them, and ``on_missing="error"`` stays strict for business
events.

Both formats are generated from :data:`CONTROL_FIELDS`. Every field but ``participant``
is optional with a default (null, or an empty list), because each producer fills a
different subset (a failed handler, an expired deadline, a late event) and a field added
later must keep the schema BACKWARD compatible, as the envelope is (ADR-014): add new
fields here as optional, never remove or retype one.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from sagaz.choreography.events import (
    COMPENSATE,
    COMPENSATED,
    PARTICIPANT,
    PIVOTED,
    RECOVERY_REFUSED,
    RESOLVE,
    RESOLVED,
    RESUME,
    RESUMED,
    STOPPED,
)

# A field: (name, kind, required). "string" is text; "strings" a list of text; "boolean" a
# flag, true or absent; "integer" a count; "number" a measure; "records" a list of objects whose
# values are text; "object" and "objects" any JSON, as an operator gave it, which Avro, with no
# type for it, carries as its JSON text (:func:`for_avro`).
Kind = Literal["string", "strings", "boolean", "integer", "number", "records", "object", "objects"]
_REQUIRED, _OPTIONAL = True, False

CONTROL_FIELDS: dict[str, tuple[tuple[str, Kind, bool], ...]] = {
    # A participant asks every participant to undo the transaction: its handler failed
    # (failed_event_*), its deadline expired (deadline*, allowed_lateness_until, #449,
    # #749) or an event arrived late (late_event_*, event_time, recorded_at, #817).
    COMPENSATE: (
        ("participant", "string", _REQUIRED),
        ("reason", "string", _OPTIONAL),
        ("failed_event_type", "string", _OPTIONAL),
        ("failed_event_id", "string", _OPTIONAL),
        ("deadline", "string", _OPTIONAL),
        ("deadline_axis", "string", _OPTIONAL),
        ("allowed_lateness_until", "string", _OPTIONAL),
        ("late_event_id", "string", _OPTIONAL),
        ("late_event_type", "string", _OPTIONAL),
        ("event_time", "string", _OPTIONAL),
        ("recorded_at", "string", _OPTIONAL),
    ),
    # A participant ran its compensations: the event types undone, failed and kept.
    # ``late`` marks the second report of an action that completed after its participant
    # compensated the transaction (#676, #945).
    COMPENSATED: (
        ("participant", "string", _REQUIRED),
        ("undone", "strings", _OPTIONAL),
        ("failed", "strings", _OPTIONAL),
        ("kept", "strings", _OPTIONAL),
        ("late", "boolean", _OPTIONAL),
    ),
    # A participant's pivot handler completed (#571).
    PIVOTED: (
        ("participant", "string", _REQUIRED),
        ("pivot_event_type", "string", _OPTIONAL),
        ("pivot_event_id", "string", _OPTIONAL),
    ),
    # A participant stopped for forward recovery and waits for a person (#906, ADR-045).
    STOPPED: (
        ("participant", "string", _REQUIRED),
        ("stop_id", "string", _OPTIONAL),
        ("failed_event_type", "string", _OPTIONAL),
        ("failed_event_id", "string", _OPTIONAL),
        ("error_type", "string", _OPTIONAL),
        ("error_message", "string", _OPTIONAL),
        ("reason", "string", _OPTIONAL),
        ("attempts", "integer", _OPTIONAL),
        ("pivots", "records", _OPTIONAL),
    ),
    # An operator asks to run a stopped handler again, or to skip it (#907).
    RESUME: (
        ("participant", "string", _REQUIRED),
        ("stop_id", "string", _OPTIONAL),
        ("resumed_by", "string", _OPTIONAL),
        ("note", "string", _OPTIONAL),
        ("data_update", "object", _OPTIONAL),
        ("skip", "boolean", _OPTIONAL),
        ("emit", "objects", _OPTIONAL),
    ),
    # An operator asks to end the transaction, answering every open stop.
    RESOLVE: (
        ("resolution", "string", _REQUIRED),
        ("resolved_by", "string", _OPTIONAL),
        ("note", "string", _OPTIONAL),
        ("replayed_as", "string", _OPTIONAL),
    ),
    # The facts, and the refusal, of the stopped participant.
    RESUMED: (
        ("participant", "string", _REQUIRED),
        ("stop_id", "string", _OPTIONAL),
        ("request_id", "string", _OPTIONAL),
        ("failed_event_type", "string", _OPTIONAL),
        ("resumed_by", "string", _OPTIONAL),
        ("note", "string", _OPTIONAL),
        ("data_update", "object", _OPTIONAL),
        ("skipped", "boolean", _OPTIONAL),
        ("suspended_seconds", "number", _OPTIONAL),
    ),
    RESOLVED: (
        ("participant", "string", _REQUIRED),
        ("stop_id", "string", _OPTIONAL),
        ("request_id", "string", _OPTIONAL),
        ("resolution", "string", _OPTIONAL),
        ("resolved_by", "string", _OPTIONAL),
        ("note", "string", _OPTIONAL),
        ("replayed_as", "string", _OPTIONAL),
    ),
    RECOVERY_REFUSED: (
        ("participant", "string", _REQUIRED),
        ("stop_id", "string", _OPTIONAL),
        ("request_id", "string", _OPTIONAL),
        ("reason", "string", _OPTIONAL),
    ),
    # An engine with service= announces a participant's names (#571).
    PARTICIPANT: (
        ("engine", "string", _OPTIONAL),
        ("service", "string", _OPTIONAL),
        ("names", "strings", _OPTIONAL),
    ),
}

#: What a list field holds, in each format.
_AVRO_ITEMS: dict[str, Any] = {"strings": "string", "records": {"type": "map", "values": "string"}}
_JSON_ITEMS: dict[str, Any] = {"strings": {"type": "string"}, "records": {"type": "object"}}

#: The Avro type of a kind that is not one.
_AVRO_TYPES = {"integer": "long", "number": "double", "object": "string", "objects": "string"}
#: The fields Avro carries as JSON text, by event type.
_AS_TEXT = {
    event_type: names
    for event_type, fields in CONTROL_FIELDS.items()
    if (names := {name for name, kind, _ in fields if kind in ("object", "objects")})
}

#: The control event types sagaz has a schema for.
CONTROL_EVENT_TYPES = frozenset(CONTROL_FIELDS)


def control_payload_schema(event_type: str, format: str = "avro") -> dict[str, Any] | None:
    """The payload schema of a control event type in *format*, or None for any other."""
    fields = CONTROL_FIELDS.get(event_type)
    if fields is None:
        return None
    if format == "avro":
        return {
            "type": "record",
            "name": re.sub(r"\W", "_", event_type) + "_data",
            "fields": [_avro_field(*field) for field in fields],
        }
    return {
        "type": "object",
        "properties": {name: _json_type(kind, required) for name, kind, required in fields},
        "required": [name for name, _, required in fields if required],
    }


def _avro_field(name: str, kind: Kind, required: bool) -> dict[str, Any]:
    if kind in _AVRO_ITEMS:
        return {"name": name, "type": {"type": "array", "items": _AVRO_ITEMS[kind]}, "default": []}
    avro = _AVRO_TYPES.get(kind, kind)
    if required:
        return {"name": name, "type": avro}
    return {"name": name, "type": ["null", avro], "default": None}


def _json_type(kind: Kind, required: bool) -> dict[str, Any]:
    if kind == "objects":
        return {"type": ["array", "null"], "items": {"type": "object"}}
    if kind in _JSON_ITEMS:
        return {"type": "array", "items": _JSON_ITEMS[kind]}
    return {"type": kind} if required else {"type": [kind, "null"]}


def for_avro(record: dict[str, Any]) -> dict[str, Any]:
    """*record* with the free-form fields of a control payload as JSON text (#907)."""
    names = _AS_TEXT.get(str(record.get("event_type")))
    data = record.get("data")
    if not names or not isinstance(data, dict):
        return record
    texts = {name: json.dumps(data[name], sort_keys=True) for name in names if name in data}
    return {**record, "data": {**data, **texts}}


def without_absent(record: dict[str, Any]) -> dict[str, Any]:
    """*record* with the optional fields a control payload did not carry left out.

    Avro decodes every field of the schema, so a field the producer left out comes back
    as null, and a free-form one as its JSON text; the engine never sets one to null, so the payload is returned as it was sent.
    """
    data = record.get("data")
    if record.get("event_type") in CONTROL_EVENT_TYPES and isinstance(data, dict):
        names = _AS_TEXT.get(record["event_type"], ())
        record["data"] = {
            key: json.loads(value) if key in names and isinstance(value, str) else value
            for key, value in data.items()
            if value is not None
        }
    return record
