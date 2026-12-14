"""Checks of the values a definition or a setting is given (#660).

Each helper returns the value when it is valid and raises ``error`` (``ValueError`` by
default) with a message naming the parameter when it is not, so an invalid value is
refused where it is written, not far from it at run time.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TypeVar, cast

T = TypeVar("T")

_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")


def number(
    name: str,
    value: T,
    *,
    minimum: float = 0,
    inclusive: bool = False,
    integer: bool = False,
    optional: bool = False,
    error: type[Exception] = ValueError,
) -> T:
    """*value* if it is a number above *minimum* (or equal, when *inclusive*).

    A boolean is not a number here, though Python counts ``True`` as 1. ``None`` passes
    when *optional*.
    """
    if value is None and optional:
        return value
    if not _in_range(value, minimum, inclusive=inclusive, integer=integer):
        bound = f">= {minimum}" if inclusive else f"> {minimum}"
        msg = f"{name} must be {'an integer' if integer else 'a number'} {bound}, not {value!r}"
        raise error(msg)
    return value


def _in_range(value: object, minimum: float, *, inclusive: bool, integer: bool) -> bool:
    kinds: tuple[type, ...] = (int,) if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, kinds):
        return False
    amount = cast("float", value)  # an int or a float: checked just above
    return amount > minimum or (inclusive and amount == minimum)


def probability(name: str, value: T, *, error: type[Exception] = ValueError) -> T:
    """*value* if it is a number from 0 to 1."""
    number(name, value, inclusive=True, error=error)
    if cast("float", value) > 1:
        msg = f"{name} must be a number from 0 to 1, not {value!r}"
        raise error(msg)
    return value


def text(name: str, value: object, *, error: type[Exception] = ValueError) -> str:
    """*value* if it is a non-empty string."""
    if not isinstance(value, str) or not value:
        msg = f"{name} must be a non-empty string, not {value!r}"
        raise error(msg)
    return value


def texts(name: str, value: object, *, error: type[Exception] = ValueError) -> list[str]:
    """*value* as a list of non-empty strings; ``None`` is an empty list.

    A single string is refused: iterated, it would be read as its characters.
    """
    if value is None:
        return []
    if isinstance(value, str) or not isinstance(value, Iterable):
        msg = f"{name} must be a list of strings, not {value!r}"
        if isinstance(value, str):
            msg += f": write [{value!r}]"
        raise error(msg)
    items = list(value)
    for item in items:
        text(f"each of {name}", item, error=error)
    return items


def function(
    name: str, value: T, *, optional: bool = False, error: type[Exception] = ValueError
) -> T:
    """*value* if it is callable (or ``None``, when *optional*)."""
    if value is None and optional:
        return value
    if not callable(value):
        msg = f"{name} must be callable, not {value!r}"
        raise error(msg)
    return value


def one_of(name: str, value: T, choices: Iterable[T], *, error: type[Exception] = ValueError) -> T:
    """*value* if it is one of *choices*."""
    allowed = list(choices)
    if isinstance(value, bool) or value not in allowed:
        msg = f"{name} must be one of {allowed}, not {value!r}"
        raise error(msg)
    return value


def instance(
    name: str,
    value: T,
    kind: type | tuple[type, ...],
    *,
    optional: bool = False,
    error: type[Exception] = TypeError,
) -> T:
    """*value* if it is an instance of *kind* (or ``None``, when *optional*)."""
    if value is None and optional:
        return value
    if not isinstance(value, kind):
        names = " or ".join(k.__name__ for k in (kind if isinstance(kind, tuple) else (kind,)))
        msg = f"{name} must be a {names}, not {type(value).__name__} {value!r}"
        raise error(msg)
    return value


def flag(name: str, value: object) -> bool:
    """*value* as a boolean: a ``bool``, or one of true/false, 1/0, yes/no, on/off."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        text = value.strip().lower()
        if text in _TRUE or text in _FALSE:
            return text in _TRUE
    msg = f"{name} must be true or false, not {value!r}"
    raise ValueError(msg)


def convert(name: str, value: object, kind: type) -> object:
    """*value* as *kind*: a value of that type, or text that reads as one."""
    if value is None or kind is str:
        return value
    if isinstance(value, str):
        try:
            return kind(value.strip())
        except ValueError:
            pass
    elif isinstance(value, int if kind is int else (int, float)) and not isinstance(value, bool):
        return value
    msg = f"{name} must be {'an integer' if kind is int else 'a number'}, not {value!r}"
    raise ValueError(msg)
