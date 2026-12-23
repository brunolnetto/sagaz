"""Which snapshot storage ``sagaz replay`` opens, and how ``--saga`` is read (#556)."""

from __future__ import annotations

import click
import pytest

from sagaz.cli._replay_exec import load_saga_factory, open_snapshot_storage


class _Opened:
    """Stands in for a snapshot storage: records how it was built and opened."""

    instances: list[_Opened] = []

    def __init__(self, **kwargs: str) -> None:
        self.kwargs, self.open = kwargs, False
        _Opened.instances.append(self)

    async def __aenter__(self) -> _Opened:
        self.open = True
        return self

    async def __aexit__(self, *exc: object) -> None:
        self.open = False


@pytest.mark.parametrize(
    ("kind", "module", "name", "argument"),
    [
        ("redis", "redis.snapshot", "RedisSnapshotStorage", "redis_url"),
        ("postgres", "postgresql.snapshot", "PostgreSQLSnapshotStorage", "connection_string"),
    ],
)
async def test_a_server_storage_is_opened_with_its_url(monkeypatch, kind, module, name, argument):
    monkeypatch.setattr(f"sagaz.core.storage.backends.{module}.{name}", _Opened)

    async with open_snapshot_storage(kind, "scheme://host/db") as storage:
        assert storage.open
        assert storage.kwargs == {argument: "scheme://host/db"}
    assert not storage.open


class Built:
    pass


def test_a_saga_class_is_built_with_no_arguments():
    factory = load_saga_factory(f"{__name__}:Built")
    assert isinstance(factory("any"), Built)


def test_a_path_needs_a_module_and_an_attribute():
    with pytest.raises(click.UsageError, match="module:attribute"):
        load_saga_factory("no_colon")
