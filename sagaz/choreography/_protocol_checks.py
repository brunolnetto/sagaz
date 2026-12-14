"""Well-formedness checks of a choreography's protocol (#755).

Each helper returns the checked value or raises ``SagaDefinitionError`` naming the field
(#731). They check one definition's shape only; the graph checks are #756.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import TYPE_CHECKING

from sagaz.choreography.events import COMPENSATE, COMPENSATED, PARTICIPANT, PIVOTED
from sagaz.core import _checks
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.storage.canonical import canonical_value

if TYPE_CHECKING:
    from sagaz.choreography.protocol import Role

#: The version of the layout ``Choreography.to_dict()`` writes.
SCHEMA_VERSION = 1
#: The ``kind`` of a serialized choreography.
KIND = "sagaz.choreography"
#: Event types the library publishes itself: they are part of every choreography.
CONTROL_EVENTS = frozenset({COMPENSATE, COMPENSATED, PIVOTED, PARTICIPANT})

SEMVER = re.compile(
    r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)
ROLE_KEYS = frozenset({"handles", "emits", "compensates", "pivots", "formerly", "description"})
KEYS = frozenset({"schema", "kind", "name", "version", "description", "completion_events", "roles"})
REQUIRED = frozenset({"schema", "kind", "name", "version", "completion_events", "roles"})


def fail(msg: str) -> SagaDefinitionError:
    return SagaDefinitionError(msg)


def check_event_type(field: str, value: object) -> str:
    """*value* if it is an event type a choreography may declare.

    Not empty, not the ``"*"`` wildcard (a protocol names its events) and not one of the
    :data:`CONTROL_EVENTS`, which the library owns.
    """
    event_type = _checks.text(field, value, error=SagaDefinitionError)
    if event_type == "*":
        msg = f"{field} must name an event type, not the wildcard '*'"
        raise fail(msg)
    if event_type in CONTROL_EVENTS:
        msg = f"{field}: {event_type!r} is a control event of the library, not a protocol event"
        raise fail(msg)
    return event_type


def event_types(field: str, values: object) -> frozenset[str]:
    items = _checks.texts(field, values, error=SagaDefinitionError)
    for item in items:
        check_event_type(f"each of {field}", item)
    no_duplicates(field, items)
    return frozenset(items)


def no_duplicates(field: str, items: list[str]) -> None:
    if repeated := sorted({item for item in items if items.count(item) > 1}):
        msg = f"{field} lists {repeated} more than once"
        raise fail(msg)


def participant_name(field: str, value: object) -> str:
    """*value* if it is a name a participant or a choreography may have."""
    text = _checks.text(field, value, error=SagaDefinitionError)
    if text.startswith(RESERVED_SAGA_PREFIX):
        msg = f"{field}: names starting with {RESERVED_SAGA_PREFIX!r} are reserved, not {text!r}"
        raise fail(msg)
    return text


def mapping(field: str, value: object) -> Mapping[object, object]:
    if not isinstance(value, Mapping):
        msg = f"{field} must be a mapping, not {type(value).__name__} {value!r}"
        raise fail(msg)
    return value


def handled_types(value: object) -> Mapping[str, frozenset[str]]:
    """Each handled event type mapped to the types its handler may emit."""
    handles = {}
    for event_type, emitted in mapping("handles", value).items():
        handled = check_event_type("each key of handles", event_type)
        handles[handled] = event_types(f"handles[{handled!r}]", emitted)
    return MappingProxyType(dict(sorted(handles.items())))


def within(field: str, values: frozenset[str], handled: Mapping[str, frozenset[str]]) -> None:
    if unknown := sorted(values - handled.keys()):
        msg = (
            f"{field} names {unknown}, which the role does not handle (handles: {sorted(handled)})"
        )
        raise fail(msg)


def known_keys(where: str, data: Mapping[object, object], allowed: frozenset[str]) -> None:
    if unknown := sorted(str(key) for key in data if key not in allowed):
        msg = f"{where} has unknown keys {unknown} (known: {sorted(allowed)})"
        raise fail(msg)


def encode(data: object) -> bytes:
    text = json.dumps(canonical_value(data), sort_keys=True, separators=(",", ":"))
    return text.encode("utf-8")


def participant_names(field: str, values: object) -> frozenset[str]:
    items = [
        participant_name(f"each of {field}", item)
        for item in _checks.texts(field, values, error=SagaDefinitionError)
    ]
    no_duplicates(field, items)
    return frozenset(items)


def text_field(value: object) -> str:
    if not isinstance(value, str):
        msg = f"description must be a string, not {type(value).__name__} {value!r}"
        raise fail(msg)
    return value


def texts(data: Mapping[str, object], field: str) -> list[str]:
    return _checks.texts(field, data.get(field), error=SagaDefinitionError)


def former_names(roles: Mapping[str, Role]) -> None:
    """A former name is no other role's name, current or former (ADR-044, section 7)."""
    owner: dict[str, str] = {}
    for name, role in roles.items():
        for former in sorted(role.formerly):
            if former in roles:
                msg = f"roles[{name!r}].formerly names {former!r}, the name of another role"
                raise fail(msg)
            if former in owner:
                msg = f"{former!r} is a former name of both {owner[former]!r} and {name!r}"
                raise fail(msg)
            owner[former] = name


def semver(value: object) -> str:
    """*value* if it is a semantic version, ``MAJOR.MINOR.PATCH``."""
    text = _checks.text("version", value, error=SagaDefinitionError)
    if not SEMVER.fullmatch(text):
        msg = f"version must be a semantic version such as '1.2.0', not {text!r}"
        raise fail(msg)
    return text


def header(data: Mapping[object, object]) -> None:
    if missing := sorted(REQUIRED - data.keys()):
        msg = f"choreography is missing {missing}"
        raise fail(msg)
    known_keys("choreography", data, KEYS)
    if data["kind"] != KIND:
        msg = f"kind must be {KIND!r}, not {data['kind']!r}"
        raise fail(msg)
    if data["schema"] != SCHEMA_VERSION or isinstance(data["schema"], bool):
        msg = f"schema {data['schema']!r} is not supported (this sagaz reads {SCHEMA_VERSION})"
        raise fail(msg)
