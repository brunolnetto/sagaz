"""Redis Streams fields of a choreography event: one field per attribute (#566, #758)."""

from __future__ import annotations

import json
from datetime import UTC

from sagaz.choreography._shared_deadline import carried
from sagaz.choreography.events import Event
from sagaz.core._bus import signature_of, stamp_of

__all__ = ["event_to_fields", "fields_to_event"]

_FIELD_EVENT_TYPE = b"event_type"
_FIELD_DATA = b"data"
_FIELD_EVENT_ID = b"event_id"
_FIELD_SAGA_ID = b"saga_id"
_FIELD_CREATED_AT = b"created_at"


def event_to_fields(event: Event) -> dict[str, str]:
    """Serialise an ``Event`` to Redis stream field mapping.

    ``deadline`` (#817) and the ``choreography`` stamp (#758) are fields only when the
    event carries them, as in ``to_dict``.
    """
    fields = {
        "event_type": event.event_type,
        "data": json.dumps(event.data),
        "event_id": event.event_id,
        "saga_id": event.saga_id or "",
        "created_at": event.created_at.isoformat(),
        "tenant_id": event.tenant_id,
        "causation_id": event.causation_id or "",
        "source": event.source or "",
        "trace_context": json.dumps(event.trace_context),
        "lineage": json.dumps([list(hop) for hop in event.lineage]),
    }
    if event.deadline is not None:
        fields["deadline"] = json.dumps(event.deadline.to_dict())
    if event.choreography is not None:
        fields["choreography"] = event.choreography
    if event.signature is not None:  # #724
        fields["signature"] = json.dumps(event.signature)
    return fields


def fields_to_event(fields: dict[bytes, bytes]) -> Event:
    """Deserialise Redis stream fields back to an ``Event``."""
    from datetime import datetime

    saga_id_raw = fields.get(_FIELD_SAGA_ID, b"").decode()
    raw_dt = datetime.fromisoformat(fields[_FIELD_CREATED_AT].decode())
    created_at = raw_dt.astimezone(UTC) if raw_dt.tzinfo else raw_dt.replace(tzinfo=UTC)
    return Event(
        event_type=fields[_FIELD_EVENT_TYPE].decode(),
        data=json.loads(fields[_FIELD_DATA].decode()),
        event_id=fields[_FIELD_EVENT_ID].decode(),
        saga_id=saga_id_raw or None,
        created_at=created_at,
        tenant_id=fields.get(b"tenant_id", b"").decode() or "default",
        causation_id=fields.get(b"causation_id", b"").decode() or None,
        source=fields.get(b"source", b"").decode() or None,
        trace_context=json.loads(fields.get(b"trace_context", b"") or b"{}"),
        lineage=tuple((h[0], h[1]) for h in json.loads(fields.get(b"lineage", b"") or b"[]")),
        deadline=carried(_json(fields, b"deadline")),
        choreography=stamp_of(fields.get(b"choreography", b"").decode()),
        signature=signature_of(_json(fields, b"signature")),
    )


def _json(fields: dict[bytes, bytes], name: bytes) -> object:
    """The JSON field *name*, or ``None`` when absent or blank."""
    return json.loads(fields.get(name, b"") or b"null")
