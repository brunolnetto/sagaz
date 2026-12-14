"""Checks of the settings and arguments saga storages are given (#730).

Each backend behaved differently with an invalid value (``list_sagas(limit=-1)`` gave
every saga on one, none on another, an error on a third) or failed only on first use.
They are refused where they are given, the same way on every backend.
"""

from __future__ import annotations

import sagaz.core._checks as _checks

#: The URL schemes redis-py connects to.
REDIS_SCHEMES = ("redis://", "rediss://", "unix://")


def page(limit: int, offset: int) -> None:
    """Refuse a ``limit`` or ``offset`` of ``list_sagas`` that is not an integer >= 0."""
    _checks.number("list_sagas limit", limit, inclusive=True, integer=True)
    _checks.number("list_sagas offset", offset, inclusive=True, integer=True)


def url(name: str, value: object, schemes: tuple[str, ...]) -> str:
    """*value* if it is a string that starts with one of *schemes* (``"redis://"``)."""
    text = _checks.text(name, value)
    if not text.startswith(schemes):
        msg = f"{name} must start with one of {', '.join(schemes)}, not {text!r}"
        raise ValueError(msg)
    return text


def pool(owner: str, min_size: int, max_size: int) -> None:
    """Refuse pool sizes asyncpg would refuse only when the pool opens."""
    _checks.number(f"{owner}.pool_min_size", min_size, inclusive=True, integer=True)
    _checks.number(f"{owner}.pool_max_size", max_size, integer=True)
    if min_size > max_size:
        msg = f"{owner}.pool_min_size ({min_size}) must not exceed pool_max_size ({max_size})"
        raise ValueError(msg)


def ttl(name: str, value: int | None) -> int | None:
    """*value* if it is ``None`` (no expiry) or a whole number of seconds > 0."""
    return _checks.number(name, value, integer=True, optional=True)
