"""The transaction hooks a tracker plans: each start announced once, within a bound."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import sagaz.choreography._transaction_hooks as hooks


@dataclass
class _Status:
    correlation_id: str
    tenant_id: str = "default"
    status: str = "running"
    participants: list[str] = field(default_factory=list)
    failure: dict[str, Any] | None = None
    stops: dict[str, dict[str, Any]] = field(default_factory=dict)
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def initiators(self) -> list[str]:
        return []


def _started(key: str) -> hooks.Change:
    return hooks.Change(started=True, before=None, status=_Status(key))


def test_a_start_is_announced_once():
    announced: OrderedDict[str, None] = OrderedDict()
    assert [c[0] for c in hooks.plan(announced, _started("t-1"))] == ["on_saga_start"]
    assert hooks.plan(announced, _started("t-1")) == []  # redelivered: already announced


def test_only_the_latest_starts_are_remembered(monkeypatch):
    monkeypatch.setattr(hooks, "ANNOUNCED_LIMIT", 1)
    announced: OrderedDict[str, None] = OrderedDict()
    hooks.plan(announced, _started("t-1"))
    hooks.plan(announced, _started("t-2"))
    assert list(announced) == ["t-2"]
