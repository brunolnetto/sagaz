"""The standalone worker's process settings, read from the environment (#943).

``python -m sagaz.core.outbox.worker`` reads them; a worker embedded in your own process
does not (configure your logging and your metrics server yourself):

====================  ==================================================  ========
Variable              Meaning                                             Default
====================  ==================================================  ========
``LOG_LEVEL``         ``DEBUG``, ``INFO``, ``WARNING``, ``ERROR``,        ``INFO``
                      ``CRITICAL``
``LOG_FORMAT``        ``text``, or ``json`` (one JSON object per line)    ``text``
``METRICS_PORT``      Port of ``/metrics``, ``/health/live`` and          ``8000``
                      ``/health/ready``; ``0`` serves nothing
====================  ==================================================  ========

``SAGAZ_LOG_LEVEL``, ``SAGAZ_LOG_JSON`` (true for ``json``) and ``SAGAZ_METRICS_PORT``,
which the files of earlier ``sagaz deploy`` releases set, still work with a
``DeprecationWarning`` until 3.0; the names above win when both are set.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import sagaz.core._checks as _checks
from sagaz.core.outbox.types import _env, _flag, _integer

LOG_FORMATS = ("text", "json")
_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


@dataclass(frozen=True)
class WorkerProcessSettings:
    """Logging and HTTP settings of the standalone outbox worker process."""

    log_level: str = "INFO"
    log_format: str = "text"
    metrics_port: int = 8000

    def __post_init__(self) -> None:
        """Refuse a value the worker cannot run with, naming the field (#730)."""
        _checks.one_of("WorkerProcessSettings.log_level", self.log_level, _LEVELS)
        _checks.one_of("WorkerProcessSettings.log_format", self.log_format, LOG_FORMATS)
        port = _checks.number(
            "WorkerProcessSettings.metrics_port", self.metrics_port, inclusive=True, integer=True
        )
        if port > 65535:
            msg = f"WorkerProcessSettings.metrics_port must be at most 65535, not {port}"
            raise ValueError(msg)

    @property
    def level(self) -> int:
        """The ``logging`` level number of :attr:`log_level`."""
        return int(getattr(logging, self.log_level))

    @classmethod
    def from_env(cls) -> WorkerProcessSettings:
        """Read the settings; a value that cannot be read raises ``ValueError`` naming it."""
        return cls(
            log_level=_log_level(),
            log_format=_log_format(),
            metrics_port=_metrics_port(),
        )


def _log_level() -> str:
    found = _env("LOG_LEVEL", old="SAGAZ_LOG_LEVEL")
    if found is None:
        return "INFO"
    name, value = found
    level = value.strip().upper()
    if level not in _LEVELS:
        msg = f"{name} must be one of {list(_LEVELS)}, not {value!r}"
        raise ValueError(msg)
    return level


def _log_format() -> str:
    found = _env("LOG_FORMAT")
    if found is None:
        return "json" if _old_json_flag() else "text"
    name, value = found
    log_format = value.strip().lower()
    if log_format not in LOG_FORMATS:
        msg = f"{name} must be one of {list(LOG_FORMATS)}, not {value!r}"
        raise ValueError(msg)
    return log_format


def _old_json_flag() -> bool:
    """``SAGAZ_LOG_JSON``, the boolean ``sagaz deploy`` wrote before ``LOG_FORMAT``."""
    if _env("SAGAZ_LOG_JSON") is None:
        return False
    import warnings

    warnings.warn(
        "the environment variable SAGAZ_LOG_JSON is deprecated and will be ignored in 3.0: "
        "set LOG_FORMAT=json (or text) instead",
        DeprecationWarning,
        stacklevel=4,
    )
    return _flag("SAGAZ_LOG_JSON", default=False)


def _metrics_port() -> int:
    port = _integer("METRICS_PORT", 8000, old="SAGAZ_METRICS_PORT")
    if not 0 <= port <= 65535:
        name = "METRICS_PORT" if _env("METRICS_PORT") is not None else "SAGAZ_METRICS_PORT"
        msg = f"{name} must be a port from 0 (no server) to 65535, not {port}"
        raise ValueError(msg)
    return port
