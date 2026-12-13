"""The settings ``SagaConfig.from_env`` and ``SagaConfig.from_file`` read (#730).

A value that cannot be read (``SAGAZ_METRICS=maybe``, ``SAGAZ_DEFAULT_TIMEOUT=abc``) and
a key ``sagaz.yaml`` does not know (``default_timout``) are refused, naming the variable
or the key, instead of leaving the setting at its default in silence.
"""

from __future__ import annotations

import difflib
from collections.abc import Mapping
from typing import TypedDict, cast

from sagaz.core.config._broker import EnvLike


class Settings(TypedDict, total=False):
    """The SagaConfig fields the environment and ``sagaz.yaml`` may set."""

    metrics: bool
    tracing: bool
    logging: bool
    default_timeout: float
    default_max_retries: int
    failure_strategy: str
    failure_grace_period: float
    listener_timeout: float | None


_TRUE = ("true", "1", "yes", "on")
_FALSE = ("false", "0", "no", "off")

#: SagaConfig field -> its variables (the first one set wins) and its default.
_ENV_FLAGS: dict[str, tuple[tuple[str, ...], bool]] = {
    "metrics": (("SAGAZ_METRICS", "SAGAZ_METRICS_ENABLED"), True),
    "tracing": (("SAGAZ_TRACING", "SAGAZ_TRACING_ENABLED"), False),
    "logging": (("SAGAZ_LOGGING", "SAGAZ_LOGGING_ENABLED"), True),
}

#: The execution settings of ``SAGAZ_*`` variables and of ``sagaz.yaml``, and their types.
_EXECUTION: dict[str, type] = {
    "default_timeout": float,
    "default_max_retries": int,
    "failure_strategy": str,
    "failure_grace_period": float,
    "listener_timeout": float,
}

#: The top-level keys of ``sagaz.yaml``: those SagaConfig reads, and the project's own.
_TOP_LEVEL = (
    "version",
    "name",
    "profile",
    "paths",
    "project",
    "storage",
    "outbox_storage",
    "broker",
    "observability",
    "execution",
    "config",
    "regions",
)
_OBSERVABILITY = ("prometheus", "metrics", "grafana", "tracing", "logging")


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


def _convert(name: str, value: object, kind: type) -> object:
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


def settings_from_env(env: EnvLike) -> Settings:
    """The SagaConfig settings of the ``SAGAZ_*`` variables; an unset one is left out."""
    settings: dict[str, object] = {}
    for field, (names, default) in _ENV_FLAGS.items():
        settings[field] = default
        for name in names:
            if raw := env.get(name):
                settings[field] = flag(name, raw)
                break
    for field, kind in _EXECUTION.items():
        name = f"SAGAZ_{field.upper()}"
        if raw := env.get(name):
            settings[field] = _convert(name, raw, kind)
    return cast("Settings", settings)  # each value is checked by SagaConfig


def settings_from_file(data: Mapping[str, object]) -> Settings:
    """The SagaConfig settings of a ``sagaz.yaml`` mapping, its keys checked."""
    _known_keys("sagaz.yaml", data, _TOP_LEVEL, elsewhere=("execution", _EXECUTION))
    observability = section(data, "observability")
    _known_keys("observability", observability, _OBSERVABILITY)
    settings: dict[str, object] = {
        "metrics": _enabled(observability, ("prometheus", "metrics"), default=True),
        "tracing": _enabled(observability, ("tracing",), default=False),
        "logging": _enabled(observability, ("logging",), default=True),
    }
    for key in ("config", "execution"):
        execution = section(data, key)
        _known_keys(key, execution, tuple(_EXECUTION))
        for field, value in execution.items():
            settings[field] = _convert(f"{key}.{field}", value, _EXECUTION[field])
    return cast("Settings", settings)  # each value is checked by SagaConfig


def section(data: Mapping[str, object], key: str) -> Mapping[str, object]:
    """The mapping under *key*; an absent or empty one is ``{}``."""
    value = data.get(key) or {}
    if not isinstance(value, Mapping):
        msg = f"sagaz.yaml: {key} must be a mapping, not {type(value).__name__} {value!r}"
        raise TypeError(msg)
    return value


def _enabled(observability: Mapping[str, object], keys: tuple[str, ...], *, default: bool) -> bool:
    for key in keys:
        block = section(observability, key)
        if "enabled" in block:
            return flag(f"observability.{key}.enabled", block["enabled"])
    return default


def _known_keys(
    where: str,
    data: Mapping[str, object],
    known: tuple[str, ...],
    *,
    elsewhere: tuple[str, Mapping[str, object]] | None = None,
) -> None:
    for key in data:
        if key in known:
            continue
        msg = f"{where}: unknown key {key!r}"
        hint = _closest(str(key), known, "")
        if hint is None and elsewhere is not None:
            hint = _closest(str(key), tuple(elsewhere[1]), f"{elsewhere[0]}.")
        raise ValueError(msg + (f"; did you mean {hint!r}?" if hint else ""))


def _closest(key: str, known: tuple[str, ...], prefix: str) -> str | None:
    matches = difflib.get_close_matches(key, known, n=1)
    return prefix + matches[0] if matches else None
