"""How a kernel value checks, encodes and decodes its fields (ADR-046 section 6, #1117).

Every kernel value is a frozen dataclass that derives from :class:`KernelValue`. Its
fields are read from the dataclass annotations, which use a small grammar:

- ``str``, ``int``, ``bool``;
- ``datetime`` (aware, kept in UTC) and ``timedelta`` (encoded as integer microseconds);
- ``JSON`` and ``Mapping[str, JSON]``, a user payload, frozen;
- ``frozenset[str]`` (encoded as a sorted list), ``tuple[X, ...]``, ``Mapping[str, X]``;
- the name of another kernel value, nested as an object;
- any of these followed by ``| None``.

A field outside this grammar is refused the first time its class is used.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any, ClassVar, cast

from sagaz.kernel._canonical import freeze, from_micros, thaw, to_micros, utc


class KernelValue:
    """The base of every kernel value; each subclass is a frozen dataclass."""

    _registry: ClassVar[dict[str, type[KernelValue]]] = {}

    def __init_subclass__(cls, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        known = KernelValue._registry.get(cls.__name__)
        if known is not None and known.__qualname__ != cls.__qualname__:
            msg = f"two kernel values are named {cls.__name__}"
            raise TypeError(msg)
        KernelValue._registry[cls.__name__] = cls

    def __post_init__(self) -> None:
        for name, codec in schema(type(self)):
            object.__setattr__(self, name, codec.normalize(getattr(self, name)))


def _expect(value: object, kind: type | tuple[type, ...], name: str) -> None:
    """Refuse *value* unless it is a *kind*; a bool is not an int."""
    if (isinstance(value, bool) and kind is not bool) or not isinstance(value, kind):
        msg = f"expected {name}, got {value!r}"
        raise TypeError(msg)


def _items(value: object, name: str) -> list[object]:
    if not isinstance(value, list | tuple | set | frozenset):
        msg = f"expected {name}, got {value!r}"
        raise TypeError(msg)
    return list(value)


def _mapping(value: object) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        msg = f"expected a mapping, got {value!r}"
        raise TypeError(msg)
    for key in value:
        _expect(key, str, "a str key")
    return value


class Codec:
    """The rules of one field type; the base accepts exactly one Python type."""

    def __init__(self, kind: type, name: str) -> None:
        self.kind, self.name = kind, name

    def normalize(self, value: object) -> object:
        _expect(value, self.kind, self.name)
        return value

    def encode(self, value: object) -> object:
        return value

    def decode(self, data: object) -> object:
        return self.normalize(data)


class _Datetime(Codec):
    def normalize(self, value: object) -> object:
        _expect(value, datetime, self.name)
        return utc(cast("datetime", value))

    def decode(self, data: object) -> object:
        _expect(data, str, "an ISO 8601 string")
        return utc(datetime.fromisoformat(cast("str", data)))


class _Duration(Codec):
    def encode(self, value: object) -> object:
        _expect(value, timedelta, self.name)
        return to_micros(cast("timedelta", value))

    def decode(self, data: object) -> object:
        _expect(data, int, "integer microseconds")
        return from_micros(cast("int", data))


class _Json(Codec):
    def normalize(self, value: object) -> object:
        if self.kind is Mapping:
            _expect(value, Mapping, "a JSON object")
        return freeze(value)

    def encode(self, value: object) -> object:
        return thaw(freeze(value))


class _Optional(Codec):
    def __init__(self, inner: Codec) -> None:
        super().__init__(object, f"{inner.name} | None")
        self.inner = inner

    def normalize(self, value: object) -> object:
        return None if value is None else self.inner.normalize(value)

    def encode(self, value: object) -> object:
        return None if value is None else self.inner.encode(value)

    def decode(self, data: object) -> object:
        return None if data is None else self.inner.decode(data)


class _Tuple(Codec):
    def __init__(self, inner: Codec) -> None:
        super().__init__(tuple, f"tuple[{inner.name}, ...]")
        self.inner = inner

    def normalize(self, value: object) -> object:
        _expect(value, (list, tuple), "a tuple")
        return tuple(self.inner.normalize(item) for item in _items(value, "a tuple"))

    def encode(self, value: object) -> object:
        return [self.inner.encode(item) for item in _items(value, "a tuple")]

    def decode(self, data: object) -> object:
        _expect(data, list, "a JSON array")
        return tuple(self.inner.decode(item) for item in _items(data, "a JSON array"))


class _StrSet(Codec):
    def normalize(self, value: object) -> object:
        _expect(value, (set, frozenset), "a frozenset")
        items = _items(value, "a frozenset")
        for item in items:
            _expect(item, str, "str")
        return frozenset(cast("list[str]", items))

    def encode(self, value: object) -> object:
        return sorted(cast("frozenset[str]", self.normalize(value)))

    def decode(self, data: object) -> object:
        _expect(data, list, "a JSON array")
        return self.normalize(frozenset(_items(data, "a JSON array")))


class _Map(Codec):
    def __init__(self, inner: Codec) -> None:
        super().__init__(Mapping, f"Mapping[str, {inner.name}]")
        self.inner = inner

    def normalize(self, value: object) -> object:
        items = _mapping(value)
        return MappingProxyType({key: self.inner.normalize(items[key]) for key in items})

    def encode(self, value: object) -> object:
        items = _mapping(value)
        return {key: self.inner.encode(items[key]) for key in items}

    def decode(self, data: object) -> object:
        items = _mapping(data)
        return MappingProxyType({key: self.inner.decode(items[key]) for key in items})


class _Nested(Codec):
    def __init__(self, kind: type[KernelValue], name: str) -> None:
        super().__init__(kind, name)
        self.value_class = kind

    def encode(self, value: object) -> object:
        _expect(value, self.value_class, self.name)
        return encode_fields(cast("KernelValue", value))

    def decode(self, data: object) -> object:
        return decode_fields(self.value_class, data)


_NAMED: dict[str, Callable[[], Codec]] = {
    "str": lambda: Codec(str, "str"),
    "int": lambda: Codec(int, "int"),
    "bool": lambda: Codec(bool, "bool"),
    "datetime": lambda: _Datetime(datetime, "an aware datetime"),
    "timedelta": lambda: _Duration(timedelta, "a timedelta"),
    "JSON": lambda: _Json(object, "JSON"),
}


def _generic(head: str, inner: str) -> Codec:
    if head == "tuple" and inner.endswith(", ..."):
        return _Tuple(parse(inner.removesuffix(", ...")))
    if head == "frozenset" and inner == "str":
        return _StrSet(frozenset, "frozenset[str]")
    key, _, item = inner.partition(", ")
    if head == "Mapping" and key == "str":
        return _Json(Mapping, "a JSON object") if item == "JSON" else _Map(parse(item))
    msg = f"the kernel has no field type {head}[{inner}]"
    raise TypeError(msg)


def parse(annotation: str) -> Codec:
    """The codec of a field annotation, in the grammar of this module's docstring."""
    text = annotation.strip()
    if text.endswith(" | None"):
        return _Optional(parse(text.removesuffix(" | None")))
    head, bracket, rest = text.partition("[")
    if bracket:
        return _generic(head, rest.removesuffix("]"))
    if text in _NAMED:
        return _NAMED[text]()
    nested = KernelValue._registry.get(text)
    if nested is None:
        msg = f"the kernel has no field type {text!r}"
        raise TypeError(msg)
    return _Nested(nested, text)


_SCHEMAS: dict[str, tuple[tuple[str, Codec], ...]] = {}


def schema(cls: type[KernelValue]) -> tuple[tuple[str, Codec], ...]:
    """The fields of *cls* and their codecs, in declaration order (parsed once per class)."""
    key = f"{cls.__module__}.{cls.__qualname__}"
    if key not in _SCHEMAS:
        fields = dataclasses.fields(cast("Any", cls))
        _SCHEMAS[key] = tuple((f.name, parse(str(f.type))) for f in fields)
    return _SCHEMAS[key]


def encode_fields(value: KernelValue) -> dict[str, object]:
    """The fields of *value* as JSON-ready data; datetimes stay for ``canonical_value``."""
    return {name: codec.encode(getattr(value, name)) for name, codec in schema(type(value))}


def decode_fields(cls: type[KernelValue], data: object) -> KernelValue:
    """An instance of *cls* from :func:`encode_fields` data; a missing or extra key is refused."""
    fields = _mapping(data)
    names = [name for name, _ in schema(cls)]
    if sorted(fields) != sorted(names):
        msg = f"{cls.__name__} has fields {sorted(names)}, got {sorted(fields)}"
        raise ValueError(msg)
    return cls(**{name: codec.decode(fields[name]) for name, codec in schema(cls)})
