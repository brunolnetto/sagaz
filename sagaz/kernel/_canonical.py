"""The kernel's canonical JSON and the rules its values follow (ADR-046 section 6, #1117).

A value serializes as the envelope signature does: :func:`canonical_value`, then
``json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`` encoded as UTF-8,
plus ``allow_nan=False``. Datetimes are aware and in UTC, durations are integer
microseconds and user payloads are plain JSON, frozen so that a value cannot change
after it is built.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TypeAlias, cast

from sagaz.kernel._canonical_value import canonical_value

#: A JSON value as the kernel keeps it: objects are read-only mappings, arrays tuples.
JSON: TypeAlias = "None | bool | int | float | str | Sequence[JSON] | Mapping[str, JSON]"

_MICROSECOND = timedelta(microseconds=1)


def dumps(value: object) -> bytes:
    """The canonical bytes of *value*: :func:`canonical_value`, then sorted, compact JSON."""
    text = json.dumps(
        canonical_value(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return text.encode("utf-8")


def loads(data: bytes) -> object:
    """Parse canonical bytes; a NaN or an infinity is refused, as :func:`dumps` refuses it."""
    return json.loads(data.decode("utf-8"), parse_constant=_refuse_constant)


def _refuse_constant(name: str) -> object:
    msg = f"canonical JSON has no {name}"
    raise ValueError(msg)


def utc(value: datetime) -> datetime:
    """*value* in UTC; a naive datetime is refused, since its instant is unknown."""
    if not isinstance(value, datetime):
        msg = f"expected a datetime, got {type(value).__name__}"
        raise TypeError(msg)
    if value.tzinfo is None or value.utcoffset() is None:
        msg = f"the kernel takes only aware datetimes, got naive {value.isoformat()}"
        raise ValueError(msg)
    return value.astimezone(UTC)


def to_micros(value: timedelta) -> int:
    """A duration as integer microseconds, the kernel's only unit of time."""
    return value // _MICROSECOND


def from_micros(value: int) -> timedelta:
    """The duration of *value* microseconds (an int, never a float or a bool)."""
    if isinstance(value, bool) or not isinstance(value, int):
        msg = f"a duration is integer microseconds, got {value!r}"
        raise TypeError(msg)
    return timedelta(microseconds=value)


def _check(value: object) -> None:
    """Refuse what is not plain JSON: other types, non-string keys, NaN and infinities."""
    if value is None or isinstance(value, bool | int | str):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            msg = f"JSON has no {value!r}"
            raise ValueError(msg)
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if not isinstance(key, str):
                msg = f"JSON object keys are strings, got {key!r}"
                raise TypeError(msg)
            _check(item)
        return
    if isinstance(value, list | tuple):
        for item in value:
            _check(item)
        return
    msg = f"not a JSON value: {type(value).__name__} (the shell passes payloads through json_safe)"
    raise TypeError(msg)


def _freeze(value: object) -> JSON:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    return cast("JSON", value)  # _check admitted only JSON scalars


def freeze(value: object) -> JSON:
    """*value*, checked as plain JSON, in its canonical form, read-only.

    The canonical form is applied here, so a value equals what it decodes back to: a
    string under a timestamp key, such as ``created_at``, is normalized to UTC.
    """
    _check(value)
    return _freeze(canonical_value(_thaw(value)))


def _thaw(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_thaw(item) for item in value]
    return value


def thaw(value: JSON) -> object:
    """A frozen JSON value as plain dicts and lists, for :func:`dumps`."""
    return _thaw(value)
