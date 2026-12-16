"""One environment loader for the outbox worker (#773).

``OutboxConfig.from_env()`` reads every field with one name and one default, and
the standalone worker uses it. The names the worker read before 2.6.1 still work,
with a deprecation warning, until 3.0.
"""

from __future__ import annotations

import warnings

import pytest

from sagaz.core.outbox import worker as worker_module
from sagaz.core.outbox.types import OutboxConfig

NAMES = (
    "OUTBOX_BATCH_SIZE",
    "OUTBOX_POLL_INTERVAL",
    "OUTBOX_CLAIM_TIMEOUT",
    "OUTBOX_MAX_RETRIES",
    "OUTBOX_OPTIMISTIC",
    "OUTBOX_OPTIMISTIC_TIMEOUT_MS",
    "OUTBOX_ARCHIVE_DAYS",
    "SAGAZ_CDC_SWEEP_INTERVAL",
    "SAGAZ_CDC_SWEEP_MIN_AGE",
    "OUTBOX_METRICS_INTERVAL",
    "BATCH_SIZE",
    "POLL_INTERVAL",
    "MAX_RETRIES",
)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


def test_the_defaults_are_the_dataclass_defaults():
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # no deprecated name is read
        assert OutboxConfig.from_env() == OutboxConfig()


def test_every_field_has_one_name(monkeypatch):
    for name, value in {
        "OUTBOX_BATCH_SIZE": "250",
        "OUTBOX_POLL_INTERVAL": "0.5",
        "OUTBOX_CLAIM_TIMEOUT": "120",
        "OUTBOX_MAX_RETRIES": "4",
        "OUTBOX_OPTIMISTIC": "false",
        "OUTBOX_OPTIMISTIC_TIMEOUT_MS": "200",
        "SAGAZ_CDC_SWEEP_INTERVAL": "60",
        "SAGAZ_CDC_SWEEP_MIN_AGE": "90",
        "OUTBOX_METRICS_INTERVAL": "15",
    }.items():
        monkeypatch.setenv(name, value)
    assert OutboxConfig.from_env() == OutboxConfig(
        batch_size=250,
        poll_interval_seconds=0.5,
        claim_timeout_seconds=120.0,
        max_retries=4,
        optimistic_publish=False,
        optimistic_timeout_ms=200,
        cdc_sweep_interval_seconds=60.0,
        cdc_sweep_min_age_seconds=90.0,
        metrics_poll_interval_seconds=15.0,
    )


def test_the_archive_days_name_is_deprecated(monkeypatch):
    """``OutboxConfig.archive_after_days`` is ignored (#962): its variable warns."""
    monkeypatch.setenv("OUTBOX_ARCHIVE_DAYS", "30")
    with pytest.warns(DeprecationWarning, match="archive_after_days is deprecated"):
        assert OutboxConfig.from_env().archive_after_days == 30


def test_a_zero_metrics_interval_disables_the_health_poll(monkeypatch):
    monkeypatch.setenv("OUTBOX_METRICS_INTERVAL", "0")
    assert OutboxConfig.from_env().metrics_poll_interval_seconds is None


def test_a_zero_sweep_interval_disables_the_sweep(monkeypatch):
    monkeypatch.setenv("SAGAZ_CDC_SWEEP_INTERVAL", "0")
    assert OutboxConfig.from_env().cdc_sweep_interval_seconds is None


@pytest.mark.parametrize(
    ("old", "new", "field", "value", "expected"),
    [
        ("BATCH_SIZE", "OUTBOX_BATCH_SIZE", "batch_size", "7", 7),
        ("POLL_INTERVAL", "OUTBOX_POLL_INTERVAL", "poll_interval_seconds", "2.5", 2.5),
        ("MAX_RETRIES", "OUTBOX_MAX_RETRIES", "max_retries", "3", 3),
    ],
)
def test_the_old_names_still_work_with_a_warning(monkeypatch, old, new, field, value, expected):
    monkeypatch.setenv(old, value)
    with pytest.warns(DeprecationWarning, match=f"{old} is deprecated.*set {new}"):
        config = OutboxConfig.from_env()
    assert getattr(config, field) == expected


def test_the_new_name_wins_over_the_old_one(monkeypatch):
    monkeypatch.setenv("MAX_RETRIES", "5")
    monkeypatch.setenv("OUTBOX_MAX_RETRIES", "12")
    with warnings.catch_warnings():
        warnings.simplefilter("error")  # the old name is not even read
        assert OutboxConfig.from_env().max_retries == 12


class _CapturedError(Exception):
    def __init__(self, config: OutboxConfig) -> None:
        self.config = config


async def _worker_config(monkeypatch) -> OutboxConfig:
    """The config ``python -m sagaz.core.outbox.worker`` builds from the environment."""

    def capture(*, config, **_kwargs):
        raise _CapturedError(config)

    monkeypatch.setattr(worker_module, "get_storage", lambda: object())
    monkeypatch.setattr(worker_module, "get_broker", lambda: object())
    monkeypatch.setattr(worker_module, "get_cdc_source", lambda: None)
    monkeypatch.setattr(worker_module, "OutboxWorker", capture)
    with pytest.raises(_CapturedError) as captured:
        await worker_module.main()
    return captured.value.config


async def test_the_worker_and_from_env_build_the_same_config(monkeypatch):
    monkeypatch.setenv("OUTBOX_MAX_RETRIES", "6")
    monkeypatch.setenv("OUTBOX_CLAIM_TIMEOUT", "45")
    monkeypatch.setenv("SAGAZ_CDC_SWEEP_MIN_AGE", "15")
    assert await _worker_config(monkeypatch) == OutboxConfig.from_env()


async def test_the_worker_default_retry_budget_is_from_envs(monkeypatch):
    # The worker used MAX_RETRIES with a default of 5; from_env() has 10 (#773).
    assert (await _worker_config(monkeypatch)).max_retries == 10


# --- an unreadable value names its variable (#806) ---------------------------------

NUMERIC = [name for name in NAMES[:9] if name != "OUTBOX_OPTIMISTIC"]


@pytest.mark.parametrize("name", NUMERIC)
def test_an_unreadable_number_names_its_variable(monkeypatch, name):
    monkeypatch.setenv(name, "abc")
    with pytest.raises(ValueError, match=rf"^{name} must be an? (integer|number), not 'abc'"):
        OutboxConfig.from_env()


@pytest.mark.parametrize(("old", "new"), [("BATCH_SIZE", "OUTBOX_BATCH_SIZE")])
def test_a_deprecated_name_is_named_when_it_is_the_one_read(monkeypatch, old, new):
    monkeypatch.setenv(old, "lots")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        with pytest.raises(ValueError, match=rf"^{old} must be an integer, not 'lots'"):
            OutboxConfig.from_env()


def test_a_float_is_not_an_integer(monkeypatch):
    monkeypatch.setenv("OUTBOX_BATCH_SIZE", "2.5")
    with pytest.raises(ValueError, match="OUTBOX_BATCH_SIZE must be an integer"):
        OutboxConfig.from_env()


def test_numbers_around_spaces_still_read(monkeypatch):
    monkeypatch.setenv("OUTBOX_BATCH_SIZE", " 50 ")
    monkeypatch.setenv("OUTBOX_POLL_INTERVAL", "2")
    config = OutboxConfig.from_env()
    assert config.batch_size == 50
    assert config.poll_interval_seconds == 2.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("true", True),
        ("yes", True),
        ("1", True),
        ("ON", True),
        ("false", False),
        ("no", False),
        ("0", False),
        ("off", False),
    ],
)
def test_optimistic_reads_the_usual_boolean_spellings(monkeypatch, value, expected):
    monkeypatch.setenv("OUTBOX_OPTIMISTIC", value)
    assert OutboxConfig.from_env().optimistic_publish is expected


def test_an_unreadable_optimistic_flag_is_refused(monkeypatch):
    monkeypatch.setenv("OUTBOX_OPTIMISTIC", "maybe")
    with pytest.raises(ValueError, match="OUTBOX_OPTIMISTIC must be true or false, not 'maybe'"):
        OutboxConfig.from_env()
