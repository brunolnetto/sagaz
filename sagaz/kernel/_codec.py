"""Canonical bytes of kernel values and back (ADR-046 section 6, #1117).

- An event or a command is an object tagged with its class: ``{"type": "RunStep", ...}``.
- A state carries ``"kernel"``, the version of its shape: ``KernelState``'s, or a
  participant's ``Participation``'s.
- A command list is an array, in emission order.

``from_canonical(to_canonical(value), type(value)) == value`` for every kernel value, and
``to_canonical`` of the result gives the same bytes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TypeVar, cast

from sagaz.kernel._canonical import dumps, loads
from sagaz.kernel._commands import Command
from sagaz.kernel._events import KernelEvent
from sagaz.kernel._participant._values import PARTICIPATION_VERSION, Participation
from sagaz.kernel._schema import KernelValue, decode_fields, encode_fields, schema
from sagaz.kernel._values import KERNEL_VERSION, KernelState

V = TypeVar("V", bound=KernelValue)

_TAG = "type"
_VERSION = "kernel"
_TAGGED = (KernelEvent, Command)
#: The states and the version of their shape, carried as ``"kernel"``.
_VERSIONS: dict[type[KernelValue], int] = {
    KernelState: KERNEL_VERSION,
    Participation: PARTICIPATION_VERSION,
}


def _version(cls: type[KernelValue]) -> int | None:
    return next((v for kind, v in _VERSIONS.items() if issubclass(cls, kind)), None)


def _reserved(cls: type[KernelValue]) -> str | None:
    if issubclass(cls, _TAGGED):
        return _TAG
    return _VERSION if _version(cls) is not None else None


def check_reserved(cls: type[KernelValue]) -> None:
    """Refuse a class with a field named like its reserved key (``type`` or ``kernel``)."""
    key = _reserved(cls)
    if key is not None and key in {name for name, _ in schema(cls)}:
        msg = f"{cls.__name__} may not have a field named {key!r}"
        raise TypeError(msg)


def encode(value: KernelValue) -> dict[str, object]:
    """*value* as JSON-ready data, with its tag or its version."""
    check_reserved(type(value))
    body = encode_fields(value)
    if isinstance(value, _TAGGED):
        body[_TAG] = type(value).__name__
    elif (version := _version(type(value))) is not None:
        body[_VERSION] = version
    return body


def _tagged_class(kind: type[V], data: Mapping[str, object]) -> type[V]:
    name = data.get(_TAG)
    found = KernelValue._registry.get(name) if isinstance(name, str) else None
    if found is None or not issubclass(found, kind):
        msg = f"not a {kind.__name__}: type {name!r}"
        raise ValueError(msg)
    return found


def decode(kind: type[V], data: object) -> V:
    """An instance of *kind* from :func:`encode` data; a tagged base accepts its subclasses."""
    if not isinstance(data, Mapping):
        msg = f"expected a JSON object for {kind.__name__}, got {data!r}"
        raise TypeError(msg)
    fields = dict(data)
    cls = _tagged_class(kind, fields) if issubclass(kind, _TAGGED) else kind
    key = _reserved(cls)
    expected = _version(cls)
    if key == _VERSION and fields.get(_VERSION) != expected:
        msg = f"kernel state version {fields.get(_VERSION)!r}, expected {expected}"
        raise ValueError(msg)
    if key is not None:
        fields.pop(key, None)
    check_reserved(cls)
    return cast("V", decode_fields(cls, fields))


def to_canonical(value: KernelValue) -> bytes:
    """The canonical bytes of one kernel value."""
    return dumps(encode(value))


def from_canonical(data: bytes, kind: type[V]) -> V:
    """The kernel value of *kind* whose canonical bytes are *data*."""
    return decode(kind, loads(data))


def commands_to_canonical(commands: Iterable[Command]) -> bytes:
    """The canonical bytes of a command list, in emission order."""
    return dumps([encode(command) for command in commands])


def commands_from_canonical(data: bytes) -> tuple[Command, ...]:
    """The command list whose canonical bytes are *data*."""
    items = loads(data)
    if not isinstance(items, list):
        msg = f"a command list is a JSON array, got {items!r}"
        raise TypeError(msg)
    return tuple(decode(Command, item) for item in items)
