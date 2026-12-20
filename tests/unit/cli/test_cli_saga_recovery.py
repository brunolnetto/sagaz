"""``sagaz saga pending | resume | resolve``: decide on a stopped saga (#717, #835).

Each command is a new process in effect: the saga is rebuilt from ``--saga module:attr``
(:func:`make_saga` below) over SQLite stores, on the classic layout and the unified one.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit.core.test_forward_resume_engine import Layout, World, order, stop

SAGA = f"{__name__}:make_saga"
#: What :func:`make_saga` builds the saga over: set by the ``stopped`` fixture.
_WORLD: dict[str, Any] = {}


def _layout() -> Layout:
    kind, path = _WORLD["kind"], _WORLD["path"]
    if kind == "classic":
        return Layout(kind, storage=SQLiteSagaStorage(path))
    return Layout(kind, log=SQLiteSagaLogStore(path))


def make_saga() -> Any:
    """The order saga of ``test_forward_resume_engine``, over the stopped saga's store."""
    return order(_WORLD["world"], _layout())


async def _status() -> str:
    layout = _layout()
    try:
        return await layout.status()
    finally:
        await (layout.storage or layout.log).close()


@pytest.fixture(params=["classic", "unified"])
def stopped(request, tmp_path) -> str:
    """A saga ``o-1`` stopped in forward_recovery at ``ship``; the kind of its layout."""
    world = World()
    _WORLD.update(kind=request.param, path=str(tmp_path / "store.db"), world=world)

    async def run() -> None:
        layout = _layout()
        try:
            await stop(world, layout)
        finally:
            await (layout.storage or layout.log).close()

    asyncio.run(run())
    world.calls.clear()
    return request.param


def invoke(*args: str) -> Any:
    return CliRunner().invoke(cli, ["saga", *args])


def test_pending_lists_the_steps_a_resume_would_run(stopped):
    result = invoke("pending", "o-1", "--saga", SAGA, "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == ["ship", "notify"]
    assert _WORLD["world"].calls == []


def test_resume_runs_them_with_the_context_given(stopped):
    _WORLD["world"].ship_fails = 0
    context = json.dumps({"carrier": "backup"})

    result = invoke("resume", "o-1", "--saga", SAGA, "--context", context, "--by", "ops", "--json")

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["carrier_used"] == "backup"
    assert _WORLD["world"].calls == ["ship", "notify"]
    assert asyncio.run(_status()) == "completed"


def test_resume_with_a_skip(stopped):
    result = invoke("resume", "o-1", "--saga", SAGA, "--skip", "ship", "--by", "ops")

    assert result.exit_code == 0, result.output
    assert "resumed and completed" in result.output
    assert _WORLD["world"].calls == ["notify"]


def test_a_resume_that_stops_again_fails(stopped):
    result = invoke("resume", "o-1", "--saga", SAGA, "--by", "ops")

    assert result.exit_code == 1
    assert "ended forward_recovery" in result.output


def test_a_second_decision_is_refused(stopped):
    _WORLD["world"].ship_fails = 0
    assert invoke("resume", "o-1", "--saga", SAGA, "--by", "a").exit_code == 0

    result = invoke("resume", "o-1", "--saga", SAGA, "--by", "b")

    assert result.exit_code == 1
    assert "not forward_recovery" in result.output


@pytest.mark.parametrize("how", ["saga", "store"])
def test_resolve(stopped, how):
    where = ["--saga", SAGA]
    if how == "store" and stopped == "classic":
        where = ["--storage-url", f"sqlite:///{_WORLD['path']}"]
    elif how == "store":
        where = ["--saga-log-url", f"sqlite://{_WORLD['path']}"]

    result = invoke(
        "resolve", "o-1", "--resolution", "partially_committed", "--by", "ops", "--note", "n",
        *where,
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    assert "resolved: partially_committed" in result.output
    assert asyncio.run(_status()) == "partially_committed"
    again = invoke("resolve", "o-1", "--resolution", "completed", "--by", "b", *where)
    assert again.exit_code == 1
    assert "not forward_recovery" in again.output


def test_a_held_claim_is_reported_with_its_holder_and_expiry(stopped):
    if stopped != "classic":
        pytest.skip("the unified log needs no claim")
    from sagaz.core.decorators._recovery_claim import RecoveryClaim

    async def crashed_holder() -> RecoveryClaim:  # won the claim, died before recording
        layout = _layout()
        try:
            return await RecoveryClaim.acquire(layout.storage, "o-1", decision="resume", by="a")
        finally:
            await layout.storage.close()

    claim = asyncio.run(crashed_holder())
    store = ["--storage-url", f"sqlite:///{_WORLD['path']}"]

    requests = (
        ["resume", "o-1", "--saga", SAGA],
        ["resolve", "o-1", "--resolution", "completed", *store],
    )
    for args in requests:
        result = invoke(*args, "--by", "b")
        assert result.exit_code == 1, result.output
        assert "another operator (a, resume decision) holds the claim" in result.output
        assert f"until {claim.expires_at.isoformat()}" in result.output
    assert asyncio.run(_status()) == "forward_recovery"


def test_resolve_needs_a_store():
    result = invoke("resolve", "o-1", "--resolution", "completed", "--by", "ops")

    assert result.exit_code == 2
    assert "--storage-url" in result.output


def test_a_bad_context_is_refused():
    result = invoke("resume", "o-1", "--saga", SAGA, "--by", "a", "--context", "[1]")

    assert result.exit_code == 2
    assert "JSON object" in result.output


def test_a_bad_saga_path_is_refused():
    assert invoke("pending", "o-1", "--saga", "no-colon").exit_code == 2
    result = invoke("pending", "o-1", "--saga", "json:__name__")
    assert result.exit_code == 2
    assert "not a Saga" in result.output
