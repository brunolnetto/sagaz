"""The Debezium connector config and its Kafka Connect registration (ADR-011, #50)."""

from __future__ import annotations

import json

import httpx
import pytest

from sagaz.integrations.cdc import CDCError
from sagaz.integrations.cdc.debezium import DEFAULT_TOPIC_PREFIX
from sagaz.integrations.cdc.debezium_connect import (
    CONNECTOR_NAME,
    connector_status,
    is_running,
    outbox_connector_config,
    register_connector,
    wait_until_running,
)

CONNECT = "http://connect:8083/"


class TestOutboxConnectorConfig:
    def test_shipped_config(self):
        config = outbox_connector_config()
        assert config["connector.class"] == "io.debezium.connector.postgresql.PostgresConnector"
        assert config["plugin.name"] == "pgoutput"
        assert config["table.include.list"] == "public.saga_outbox"
        assert config["publication.autocreate.mode"] == "filtered"
        assert config["topic.prefix"] == DEFAULT_TOPIC_PREFIX
        assert config["value.converter.schemas.enable"] == "false"
        assert config["key.converter.schemas.enable"] == "false"
        assert int(config["heartbeat.interval.ms"]) > 0
        assert config["slot.name"]
        assert all(isinstance(value, str) for value in config.values())

    def test_overrides(self):
        config = outbox_connector_config(
            {
                "database.hostname": "db",
                "database.port": 6543,
                "slot.drop.on.stop": True,
                "provide.transaction.metadata": False,
                "heartbeat.interval.ms": None,
            }
        )
        assert config["database.hostname"] == "db"
        assert config["database.port"] == "6543"
        assert config["slot.drop.on.stop"] == "true"
        assert config["provide.transaction.metadata"] == "false"
        assert "heartbeat.interval.ms" not in config

    def test_returns_a_fresh_copy(self):
        outbox_connector_config()["topic.prefix"] = "changed"
        assert outbox_connector_config()["topic.prefix"] == DEFAULT_TOPIC_PREFIX


def transport(handler):
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    return httpx.MockTransport(record), requests


@pytest.mark.asyncio
class TestRegisterConnector:
    async def test_puts_the_shipped_config(self):
        mock, requests = transport(
            lambda request: httpx.Response(
                201, json={"name": CONNECTOR_NAME, "config": json.loads(request.content)}
            )
        )
        result = await register_connector(CONNECT, transport=mock)
        (request,) = requests
        assert request.method == "PUT"
        assert str(request.url) == "http://connect:8083/connectors/sagaz-outbox/config"
        assert json.loads(request.content) == outbox_connector_config()
        assert result["name"] == CONNECTOR_NAME

    async def test_custom_name_and_config(self):
        mock, requests = transport(lambda request: httpx.Response(200, json={"name": "x"}))
        await register_connector(CONNECT, {"topic.prefix": "p"}, name="x", transport=mock)
        assert requests[0].url.path == "/connectors/x/config"
        assert json.loads(requests[0].content) == {"topic.prefix": "p"}

    async def test_rejected_config(self):
        mock, _ = transport(
            lambda request: httpx.Response(
                400, json={"message": "Connector configuration is invalid"}
            )
        )
        with pytest.raises(CDCError, match=r"400.*invalid"):
            await register_connector(CONNECT, transport=mock)

    async def test_unreachable(self):
        def refuse(request):
            msg = "connection refused"
            raise httpx.ConnectError(msg, request=request)

        mock, _ = transport(refuse)
        with pytest.raises(CDCError, match="cannot reach"):
            await register_connector(CONNECT, transport=mock)


@pytest.mark.asyncio
class TestConnectorStatus:
    async def test_status(self):
        body = {
            "name": CONNECTOR_NAME,
            "connector": {"state": "RUNNING"},
            "tasks": [{"id": 0, "state": "RUNNING"}],
        }
        mock, requests = transport(lambda request: httpx.Response(200, json=body))
        status = await connector_status(CONNECT, transport=mock)
        assert requests[0].method == "GET"
        assert requests[0].url.path == "/connectors/sagaz-outbox/status"
        assert is_running(status)

    async def test_empty_body(self):
        mock, _ = transport(lambda request: httpx.Response(204))
        assert await connector_status(CONNECT, transport=mock) == {}

    async def test_unknown_connector(self):
        mock, _ = transport(lambda request: httpx.Response(404, text="not found"))
        with pytest.raises(CDCError, match="404"):
            await connector_status(CONNECT, transport=mock)

    async def test_unreachable(self):
        def refuse(request):
            msg = "timed out"
            raise httpx.ReadTimeout(msg, request=request)

        mock, _ = transport(refuse)
        with pytest.raises(CDCError, match="cannot reach"):
            await connector_status(CONNECT, transport=mock)


@pytest.mark.parametrize(
    "status",
    [
        {},
        {"connector": {"state": "RUNNING"}, "tasks": []},
        {"connector": {"state": "RUNNING"}, "tasks": [{"state": "FAILED"}]},
        {"connector": {"state": "PAUSED"}, "tasks": [{"state": "RUNNING"}]},
    ],
)
def test_not_running(status):
    assert not is_running(status)


RUNNING = {"connector": {"state": "RUNNING"}, "tasks": [{"id": 0, "state": "RUNNING"}]}
STARTING = {"connector": {"state": "RUNNING"}, "tasks": [{"id": 0, "state": "UNASSIGNED"}]}


def answers(*responses: httpx.Response):
    """A transport replying with ``responses`` in turn, then the last one again."""
    replies = list(responses)
    return transport(lambda request: replies.pop(0) if len(replies) > 1 else replies[0])


@pytest.mark.asyncio
class TestWaitUntilRunning:
    async def test_waits_through_no_status_yet(self):
        # Kafka Connect answers 404 between the registration and the first status (#998).
        mock, requests = answers(
            httpx.Response(404, json={"error_code": 404, "message": "No status found"}),
            httpx.Response(200, json=STARTING),
            httpx.Response(200, json=RUNNING),
        )
        status = await wait_until_running(CONNECT, interval=0, transport=mock)
        assert status == RUNNING
        assert len(requests) == 3
        assert requests[0].url.path == "/connectors/sagaz-outbox/status"

    async def test_gives_up_with_the_last_status(self):
        mock, _ = answers(httpx.Response(200, json=STARTING))
        with pytest.raises(CDCError, match="not running after 0s: .*UNASSIGNED"):
            await wait_until_running(CONNECT, timeout=0, interval=0, transport=mock)

    async def test_gives_up_when_there_is_never_a_status(self):
        mock, _ = answers(httpx.Response(404))
        with pytest.raises(CDCError, match="no status yet"):
            await wait_until_running(CONNECT, timeout=0, interval=0, transport=mock)

    async def test_other_refusals_raise_at_once(self):
        mock, requests = answers(httpx.Response(500, text="boom"))
        with pytest.raises(CDCError, match="500"):
            await wait_until_running(CONNECT, interval=0, transport=mock)
        assert len(requests) == 1

    async def test_unreachable_connect_raises(self):
        def refuse(request):
            msg = "connection refused"
            raise httpx.ConnectError(msg, request=request)

        mock, _ = transport(refuse)
        with pytest.raises(CDCError, match="cannot reach"):
            await wait_until_running(CONNECT, transport=mock)
