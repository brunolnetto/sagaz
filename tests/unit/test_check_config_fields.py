"""scripts/check_config_fields.py: every config setting is read, through its own class (#964)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "check_config_fields.py"
spec = importlib.util.spec_from_file_location("check_config_fields", SCRIPT)
assert spec is not None
assert spec.loader is not None
check = importlib.util.module_from_spec(spec)
sys.modules["check_config_fields"] = check  # dataclasses look the module up
spec.loader.exec_module(check)

CONFIG = """
import dataclasses
from dataclasses import InitVar, dataclass
from typing import Any, Protocol


@dataclass
class BrokerConfig:
    retry_count: int = 3
    timeout: float = 1.0
    by_any: int = 0
    by_object: int = 0
    by_protocol: int = 0
    by_getattr: int = 0
    by_optional: int = 0
    only_validated: int = 0
    only_assigned: int = 0
    _state: int = 0
    removed: InitVar[int | None] = None
    removed_qualified: dataclasses.InitVar[int | None] = None

    def __post_init__(self, removed: int | None, removed_qualified: int | None) -> None:
        assert self.only_validated >= 0


@dataclass
class EventLikeConfig:
    retry_count: int = 0  # read below, but through OutboxEvent


class OutboxEvent:
    retry_count: int = 0


class HasProtocolField(Protocol):
    by_protocol: int


def use(
    config: BrokerConfig,
    maybe: BrokerConfig | None,
    anything: Any,
    some: object,
    structural: HasProtocolField,
    event: OutboxEvent,
) -> None:
    print(config.timeout, anything.by_any, getattr(some, "by_object"), structural.by_protocol)
    print(getattr(config, "by_getattr"), maybe.by_optional if maybe else 0, event.retry_count)
    config.only_assigned = 1
"""


@pytest.fixture(scope="module")
def scan(tmp_path_factory):
    root = tmp_path_factory.mktemp("project")
    package = root / "toy"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "config.py").write_text(CONFIG)
    return check.scan(root, "toy")


def test_the_fields_of_the_config_classes(scan):
    assert set(scan.fields) == {"BrokerConfig", "EventLikeConfig"}
    assert "_state" not in scan.fields["BrokerConfig"]  # internal state, not a setting
    assert "removed" not in scan.fields["BrokerConfig"]  # an InitVar: no field
    assert "removed_qualified" not in scan.fields["BrokerConfig"]


def test_a_read_through_another_known_type_does_not_count(scan):
    assert "BrokerConfig.retry_count" in scan.unread()
    assert "EventLikeConfig.retry_count" in scan.unread()


@pytest.mark.parametrize(
    "name", ["timeout", "by_any", "by_object", "by_protocol", "by_getattr", "by_optional"]
)
def test_what_counts_as_a_read(scan, name):
    assert scan.read("BrokerConfig", name)


@pytest.mark.parametrize("name", ["only_validated", "only_assigned"])
def test_what_does_not(scan, name):
    assert f"BrokerConfig.{name}" in scan.unread()


def test_the_allow_list(scan):
    allowed = {
        "BrokerConfig.retry_count": "a reason",
        "BrokerConfig.timeout": "read now",
        "BrokerConfig.gone": "no such field",
    }
    messages = check.problems(scan, allowed)
    assert not any(m.startswith("BrokerConfig.retry_count") for m in messages)
    assert any(
        m.startswith("BrokerConfig.timeout: in UNREAD, but it is read now") for m in messages
    )
    assert any(
        m.startswith("BrokerConfig.gone: in UNREAD, but there is no such field") for m in messages
    )
    assert any(m.startswith("BrokerConfig.only_assigned: validated, but") for m in messages)
