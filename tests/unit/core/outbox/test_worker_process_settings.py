"""The standalone worker's process settings: log level and format, metrics port (#943)."""

from __future__ import annotations

import json
import logging
import warnings
from typing import Any

import pytest

from sagaz.core.outbox._worker_logging import JsonLogFormatter, configure_worker_logging
from sagaz.core.outbox._worker_settings import WorkerProcessSettings

_VARIABLES = (
    "LOG_LEVEL",
    "LOG_FORMAT",
    "METRICS_PORT",
    "SAGAZ_LOG_LEVEL",
    "SAGAZ_LOG_JSON",
    "SAGAZ_METRICS_PORT",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _VARIABLES:
        monkeypatch.delenv(name, raising=False)


def test_defaults() -> None:
    assert WorkerProcessSettings.from_env() == WorkerProcessSettings(
        log_level="INFO", log_format="text", metrics_port=8000
    )


def test_reads_the_documented_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("LOG_FORMAT", "JSON")
    monkeypatch.setenv("METRICS_PORT", "9100")
    assert WorkerProcessSettings.from_env() == WorkerProcessSettings(
        log_level="DEBUG", log_format="json", metrics_port=9100
    )


def test_metrics_port_zero_disables_the_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("METRICS_PORT", "0")
    assert WorkerProcessSettings.from_env().metrics_port == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LOG_LEVEL", "LOUD"),
        ("LOG_FORMAT", "xml"),
        ("METRICS_PORT", "eighty"),
        ("METRICS_PORT", "70000"),
        ("METRICS_PORT", "-1"),
    ],
)
def test_an_unreadable_value_names_its_variable(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        WorkerProcessSettings.from_env()


@pytest.mark.parametrize(
    ("old", "value", "field", "expected"),
    [
        ("SAGAZ_LOG_LEVEL", "WARNING", "log_level", "WARNING"),
        ("SAGAZ_LOG_JSON", "true", "log_format", "json"),
        ("SAGAZ_LOG_JSON", "false", "log_format", "text"),
        ("SAGAZ_METRICS_PORT", "9000", "metrics_port", 9000),
    ],
)
def test_the_names_sagaz_deploy_wrote_still_work_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, old: str, value: str, field: str, expected: object
) -> None:
    monkeypatch.setenv(old, value)
    with pytest.warns(DeprecationWarning, match=old):
        settings = WorkerProcessSettings.from_env()
    assert getattr(settings, field) == expected


def test_the_canonical_name_wins_and_the_old_one_is_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SAGAZ_METRICS_PORT", "9000")
    monkeypatch.setenv("METRICS_PORT", "9100")
    monkeypatch.setenv("SAGAZ_LOG_JSON", "true")
    monkeypatch.setenv("LOG_FORMAT", "text")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        settings = WorkerProcessSettings.from_env()
    assert (settings.metrics_port, settings.log_format) == (9100, "text")


def test_json_formatter_writes_one_object_per_record() -> None:
    record = logging.LogRecord("sagaz.x", logging.WARNING, __file__, 1, "hello %s", ("you",), None)
    entry = json.loads(JsonLogFormatter().format(record))
    assert entry["level"] == "WARNING"
    assert entry["logger"] == "sagaz.x"
    assert entry["message"] == "hello you"
    assert "timestamp" in entry


def test_json_formatter_includes_the_exception() -> None:
    error = RuntimeError("boom")
    try:
        raise error
    except RuntimeError:
        import sys

        record = logging.LogRecord("x", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    entry = json.loads(JsonLogFormatter().format(record))
    assert "RuntimeError: boom" in entry["exception"]


def test_configure_worker_logging_applies_level_and_format() -> None:
    root = logging.getLogger()
    saved = (root.level, root.handlers[:])
    try:
        root.handlers = []
        configure_worker_logging(WorkerProcessSettings(log_level="ERROR", log_format="json"))
        assert root.level == logging.ERROR
        assert any(isinstance(h.formatter, JsonLogFormatter) for h in root.handlers)
    finally:
        root.setLevel(saved[0])
        root.handlers = saved[1]


@pytest.mark.parametrize(
    "kwargs",
    [{"log_level": "LOUD"}, {"log_format": "xml"}, {"metrics_port": -1}, {"metrics_port": 70000}],
)
def test_the_settings_refuse_an_invalid_value(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="WorkerProcessSettings"):
        WorkerProcessSettings(**kwargs)
