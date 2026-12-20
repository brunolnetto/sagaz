"""``sagaz choreography resume`` and ``resolve``, on the in-memory bus (#908)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from click.testing import CliRunner

import sagaz.cli._choreography_recovery_cmds as cmds
from sagaz import RecoveryAction
from sagaz.choreography.events import RESOLVE, RESUME, EventBus
from sagaz.cli.choreography import choreography_cli
from tests.unit.test_choreography_recovery_handlers import Shop
from tests.unit.test_choreography_resume_resolve import Desk

MANUAL = RecoveryAction.MANUAL_INTERVENTION


class Service:
    """A choreography stopped on ``t-1`` in this process, and the CLI on its bus."""

    def __init__(self) -> None:
        self.shop = Shop([MANUAL], needs_backup=True)
        self.desk = Desk(self.shop)
        asyncio.run(self._stopped())
        self.stop_id = self.desk.stop_notice().event_id

    async def _stopped(self) -> None:
        await self.desk.engine.start()
        await self.desk.tracker.start()
        await self.desk.begin(deadline=None)

    def run(self, command: str, *args: str) -> Any:
        given = [command, "t-1", *args, "--by", "ana", "--bus", "redis"]
        return CliRunner().invoke(choreography_cli, given)

    def status(self) -> str:
        return asyncio.run(self.desk.status())


@pytest.fixture
def service(monkeypatch) -> Service:
    service = Service()
    asked: list[tuple[str, bool]] = []

    def create(backend: str, *, observer: bool) -> EventBus:
        asked.append((backend, observer))
        return service.desk.bus

    monkeypatch.setattr(cmds, "create_event_bus", create)
    yield service
    assert set(asked) <= {("redis", True)}  # never in a service's consumer group


class TestResume:
    def test_the_handler_runs_again(self, service):
        result = service.run(
            "resume", service.stop_id, "--data", '{"carrier": "backup"}', "--note", "carrier down"
        )
        assert result.exit_code == 0, result.output
        assert result.output == (
            f"stop {service.stop_id} of transaction t-1 resumed (by shipping)\n"
        )
        assert service.status() == "completed"
        assert service.desk.of(RESUME)[0].data["note"] == "carrier down"

    def test_skip_and_emit(self, service):
        result = service.run(
            "resume",
            service.stop_id,
            "--skip",
            "--emit",
            'label.printed={"n": "a=b"}',
            "--emit",
            "order.shipped",
            "--json",
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["skipped"] is True
        assert service.desk.of("label.printed")[0].data == {"n": "a=b"}
        assert service.desk.of("order.shipped")[0].data == {}
        assert service.status() == "completed"

    def test_no_wait(self, service):
        result = service.run("resume", service.stop_id, "--no-wait")
        assert result.exit_code == 0, result.output
        (request,) = service.desk.of(RESUME)
        assert f"request {request.event_id} published" in result.output

    def test_a_refusal_is_an_error(self, service):
        assert service.run("resume", service.stop_id, "--skip").exit_code == 0
        result = service.run("resume", service.stop_id)
        assert result.exit_code == 1
        assert "shipping refused (already_answered)" in result.output

    def test_no_answer_is_an_error(self, service):
        result = service.run("resume", "nope", "--wait", "0.05")
        assert result.exit_code == 1
        assert "no participant answered" in result.output

    @pytest.mark.parametrize(
        ("args", "said"),
        [
            (("--data", "{"), "--data is not JSON"),
            (("--data", "[]"), "--data must be a JSON object"),
            (("--skip", "--emit", "x=1"), "--emit must be a JSON object"),
            (("--emit", "x"), "emit goes with skip=True"),
            (("--skip", "--data", '{"a": 1}'), "data_update is for a handler"),
            (("--wait", "0"), "--wait"),
        ],
    )
    def test_what_cannot_be_asked(self, service, args, said):
        result = service.run("resume", service.stop_id, *args)
        assert result.exit_code != 0
        assert said in result.output
        assert service.desk.of(RESUME) == []


class TestResolve:
    @pytest.mark.parametrize("resolution", ["completed", "partially_committed"])
    def test_it_ends_the_transaction(self, service, resolution):
        result = service.run("resolve", "--resolution", resolution, "--replayed-as", "t-2")
        assert result.exit_code == 0, result.output
        assert result.output == f"transaction t-1 resolved: {resolution} (by shipping)\n"
        assert service.status() == resolution
        assert service.desk.of(RESOLVE)[0].data["replayed_as"] == "t-2"

    def test_another_tenant_has_no_such_transaction(self, service):
        result = service.run(
            "resolve", "--resolution", "completed", "--tenant", "acme", "--wait", "0.05"
        )
        assert result.exit_code == 1
        assert "no participant answered" in result.output
        assert service.status() == "forward_recovery"


def test_a_bus_that_cannot_be_reached(monkeypatch):
    class Down(EventBus):
        async def start(self) -> None:
            msg = "connection refused"
            raise RuntimeError(msg)

    monkeypatch.setattr(cmds, "create_event_bus", lambda backend, observer: Down())
    given = ["resolve", "t-1", "--resolution", "completed", "--by", "ana", "--bus", "kafka"]
    result = CliRunner().invoke(choreography_cli, given)
    assert result.exit_code == 1
    assert "cannot connect to the kafka bus: connection refused" in result.output


def test_the_bus_is_required_and_comes_from_the_environment(monkeypatch):
    given = ["resolve", "t-1", "--resolution", "completed", "--by", "ana"]
    assert "--bus" in CliRunner().invoke(choreography_cli, given).output
    seen: list[str] = []

    def create(backend: str, *, observer: bool) -> EventBus:
        seen.append(backend)
        return EventBus()

    monkeypatch.setattr(cmds, "create_event_bus", create)
    result = CliRunner(env={"SAGAZ_BUS": "rabbitmq"}).invoke(
        choreography_cli, [*given, "--no-wait"]
    )
    assert result.exit_code == 0, result.output
    assert seen == ["rabbitmq"]
