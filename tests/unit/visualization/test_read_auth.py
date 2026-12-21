"""Read-side authentication of the visualization monitors (issue #643).

Every route family of the web monitor (dashboard, REST, analytics, global and
per-run SSE, OpenAPI docs) answers only to a session cookie or a bearer read
token once a read token is configured; the Gradio monitor uses Gradio's login.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
import uvicorn
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.routing import Route

from sagaz.cli.app import cli
from sagaz.visualization import server as server_module
from sagaz.visualization.auth import (
    PUBLIC_ROUTES,
    SEPARATELY_AUTHENTICATED,
    SESSION_COOKIE,
    ReadAuth,
    ReadAuthMiddleware,
    same_origin,
)
from sagaz.visualization.server import create_app
from tests.unit.test_visualization_run_api import live_server

READ_TOKEN = "read-token-0123456789abcdef"
EVENT_TOKEN = "event-token-0123456789abcdef"
SECRET = "session-signing-secret"
BEARER = {"Authorization": f"Bearer {READ_TOKEN}"}


def _app(*, session_ttl: int = 12 * 60 * 60, secure_cookie: bool = False) -> FastAPI:
    auth = ReadAuth(
        READ_TOKEN, session_secret=SECRET, session_ttl=session_ttl, secure_cookie=secure_cookie
    )
    return create_app(event_token=EVENT_TOKEN, read_auth=auth)


def _event(saga_id: str) -> dict[str, object]:
    return {
        "event_id": str(uuid4()),
        "event_type": "saga.started",
        "saga_id": saga_id,
        "saga_name": "AuthSaga",
        "occurred_at": datetime.now(UTC).isoformat(),
    }


def _cookie_header(value: str) -> dict[str, str]:
    return {"Cookie": f"{SESSION_COOKIE}={value}"}


@pytest.fixture
def client():
    with TestClient(_app()) as test_client:
        yield test_client


def _routes(app) -> list[tuple[str, str]]:
    """Every (method, concrete path) the app serves, path parameters filled in."""
    found = []
    for route in app.routes:
        if not isinstance(route, APIRoute | Route):
            continue
        path = re.sub(r"\{[^}]+\}", "x", route.path)
        found.extend((method, path) for method in sorted(route.methods or ()))
    return found


class TestEveryRouteIsProtected:
    def test_no_route_answers_without_credentials(self, client):
        routes = _routes(client.app)
        families = {path for _, path in routes}
        # The enumeration really covers each family (so the test cannot pass vacuously).
        for expected in (
            "/",
            "/static/mermaid.min.js",
            "/api/v1/sagas",
            "/api/v1/diagram",
            "/api/v1/runs",
            "/api/sagas/x",
            "/api/v1/runs/x/diagram",
            "/api/v1/runs/x/events",
            "/api/sagas/x/events",
            "/api/v1/live",
            "/api/v1/metrics/summary",
            "/api/v1/analytics",
            "/api/v1/analytics/x",
            "/openapi.json",
            "/docs",
        ):
            assert expected in families, expected

        checked = 0
        for method, path in routes:
            if (method, path) in PUBLIC_ROUTES | SEPARATELY_AUTHENTICATED:
                continue
            response = client.request(method, path, follow_redirects=False)
            assert response.status_code == 401, (method, path, response.status_code)
            assert response.headers["www-authenticate"].startswith("Bearer")
            checked += 1
        assert checked >= 20

    def test_only_login_and_ingestion_are_exempt(self, client):
        exempt = {
            route
            for route in _routes(client.app)
            if route in PUBLIC_ROUTES | SEPARATELY_AUTHENTICATED
        }
        assert exempt == {
            ("GET", "/login"),
            ("POST", "/login"),
            ("POST", "/logout"),
            ("POST", "/api/v1/events"),
        }

    def test_unknown_paths_do_not_reveal_routing(self, client):
        assert client.get("/nope").status_code == 401
        assert client.get("/api/v1/runs/x/../../../etc").status_code == 401

    def test_a_browser_is_sent_to_the_login_page(self, client):
        response = client.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"

    @pytest.mark.parametrize(
        "headers",
        [
            {"Authorization": "Bearer wrong"},
            {"Authorization": f"Basic {READ_TOKEN}"},
            {"Authorization": "Bearer"},
            {"Authorization": f"Bearer {EVENT_TOKEN}"},  # the ingest token cannot read
            _cookie_header("garbage"),
            {"Cookie": 'sagaz_session="unterminated'},
        ],
    )
    def test_wrong_credentials_are_refused(self, client, headers):
        assert client.get("/api/v1/runs", headers=headers).status_code == 401


class TestAuthenticatedAccess:
    @pytest.mark.parametrize(
        "path",
        [
            "/api/v1/runs",
            "/api/sagas",
            "/api/v1/metrics/summary",
            "/api/metrics/summary",
            "/api/v1/sagas",
            "/api/v1/analytics",
            "/openapi.json",
        ],
    )
    def test_rest_reads_accept_the_bearer_read_token(self, client, path):
        assert client.get(path, headers=BEARER).status_code == 200

    def test_dashboard_with_a_session_does_not_carry_the_token(self, client):
        login = client.post("/login", data={"token": READ_TOKEN}, follow_redirects=False)
        assert login.status_code == 303
        assert login.headers["location"] == "/"

        page = client.get("/")
        assert page.status_code == 200
        assert "Sagaz" in page.text
        assert READ_TOKEN not in page.text
        assert client.get("/login").text.count(READ_TOKEN) == 0

    def test_run_detail_and_diagram_with_a_session(self, client):
        client.post("/login", json={"token": READ_TOKEN})
        posted = client.post(
            "/api/v1/events",
            json=_event("run-1"),
            headers={"Authorization": f"Bearer {EVENT_TOKEN}"},
        )
        assert posted.status_code == 202
        assert client.get("/api/v1/runs/run-1").json()["saga_id"] == "run-1"
        assert client.get("/api/sagas/run-1/diagram").status_code == 200

    def test_ingestion_keeps_its_own_token(self, client):
        assert client.post("/api/v1/events", json=_event("r"), headers=BEARER).status_code == 401


class TestLogin:
    def test_the_session_cookie_attributes(self, client):
        response = client.post("/login", data={"token": READ_TOKEN}, follow_redirects=False)
        cookie = response.headers["set-cookie"]
        assert cookie.startswith(f"{SESSION_COOKIE}=")
        assert "HttpOnly" in cookie
        assert "SameSite=strict" in cookie
        assert "Path=/" in cookie
        assert "Max-Age=43200" in cookie
        assert "Secure" not in cookie  # plain HTTP, not forced
        assert READ_TOKEN not in cookie

    def test_secure_over_https(self):
        with TestClient(_app(), base_url="https://testserver") as https:
            response = https.post("/login", json={"token": READ_TOKEN})
        assert "Secure" in response.headers["set-cookie"]

    def test_secure_when_forced(self):
        with TestClient(_app(secure_cookie=True, session_ttl=60)) as forced:
            response = forced.post("/login", json={"token": READ_TOKEN})
        assert response.json() == {"authenticated": True, "expires_in": 60}
        assert "Secure" in response.headers["set-cookie"]
        assert "Max-Age=60" in response.headers["set-cookie"]

    def test_a_wrong_token_sets_no_cookie(self, client):
        form = client.post("/login", data={"token": "wrong"})
        assert form.status_code == 401
        assert "Invalid read token" in form.text
        assert "set-cookie" not in form.headers
        assert "wrong" not in form.text
        as_json = client.post("/login", json={"token": "wrong"})
        assert as_json.status_code == 401
        assert as_json.json() == {"detail": "Invalid read token"}

    @pytest.mark.parametrize(
        ("content", "content_type"),
        [
            (b"not json", "application/json"),
            (b'["a list"]', "application/json"),
            (b'{"token": 7}', "application/json"),
            (b"other=field", "application/x-www-form-urlencoded"),
            (b"token=" + b"a" * 5000, "application/x-www-form-urlencoded"),
        ],
    )
    def test_malformed_logins_are_refused(self, client, content, content_type):
        response = client.post("/login", content=content, headers={"Content-Type": content_type})
        assert response.status_code == 401
        assert "set-cookie" not in response.headers

    def test_logout_clears_the_session(self, client):
        client.post("/login", json={"token": READ_TOKEN})
        assert client.get("/api/v1/runs").status_code == 200
        response = client.post("/logout", follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert f'{SESSION_COOKIE}=""' in response.headers["set-cookie"]
        assert client.get("/api/v1/runs").status_code == 401


class TestCsrfAndCors:
    @pytest.mark.parametrize(
        "headers",
        [
            {"Origin": "https://evil.example"},
            {"Origin": "http://testserver.evil.example"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
        ],
    )
    def test_cross_origin_login_and_logout_are_refused(self, client, headers):
        login = client.post("/login", json={"token": READ_TOKEN}, headers=headers)
        assert login.status_code == 403
        assert "set-cookie" not in login.headers
        assert client.post("/logout", headers=headers).status_code == 403

    @pytest.mark.parametrize(
        "headers",
        [{"Origin": "http://testserver"}, {"Sec-Fetch-Site": "same-origin"}, {}],
    )
    def test_same_origin_and_non_browser_logins_are_accepted(self, client, headers):
        response = client.post("/login", json={"token": READ_TOKEN}, headers=headers)
        assert response.status_code == 200

    def test_no_cors_credentials_for_other_origins(self, client):
        client.post("/login", json={"token": READ_TOKEN})
        evil = {"Origin": "https://evil.example"}
        response = client.get("/api/v1/runs", headers=evil)
        assert "access-control-allow-origin" not in response.headers
        assert "access-control-allow-credentials" not in response.headers
        preflight = client.options(
            "/api/v1/runs",
            headers={**evil, "Access-Control-Request-Method": "GET"},
        )
        assert preflight.status_code in {401, 405}
        assert "access-control-allow-origin" not in preflight.headers

    def test_same_origin_helper_compares_host_and_port(self):
        from starlette.requests import Request

        def request(headers: dict[str, str]) -> Request:
            raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
            return Request({"type": "http", "headers": raw})

        assert same_origin(request({"Host": "mon:7070", "Origin": "http://mon:7070"}))
        assert not same_origin(request({"Host": "mon:7070", "Origin": "http://mon:7071"}))
        assert not same_origin(request({"Host": "mon", "Origin": "ftp://mon"}))


class TestSessions:
    def test_expired_sessions_are_refused(self, client):
        auth = ReadAuth(READ_TOKEN, session_secret=SECRET, session_ttl=60)
        stale = auth.issue_session(now=time.time() - 61)
        assert not auth.session_is_valid(stale)
        assert client.get("/api/v1/runs", headers=_cookie_header(stale)).status_code == 401
        fresh = auth.issue_session()
        assert client.get("/api/v1/runs", headers=_cookie_header(fresh)).status_code == 200

    def test_tampered_sessions_are_refused(self, client):
        auth = ReadAuth(READ_TOKEN, session_secret=SECRET)
        expires, nonce, signature = auth.issue_session().split(".")
        # Another last character, always: "AA" in its place matched one signature in 256
        # (the last of 43 base64 characters carries 2 bits, so it is "A" a quarter of the time).
        changed = signature[:-1] + ("B" if signature.endswith("A") else "A")
        forged = [
            f"{int(expires) + 3600}.{nonce}.{signature}",  # extended expiry
            f"{expires}.{nonce}.{changed}",
            f"{expires}.{nonce}.",
            f"soon.{nonce}.{signature}",
            "",
        ]
        for value in forged:
            assert not auth.session_is_valid(value), value
            assert client.get("/api/v1/runs", headers=_cookie_header(value)).status_code == 401

    def test_rotating_the_read_token_or_the_secret_ends_sessions(self, client):
        issued = ReadAuth(READ_TOKEN, session_secret=SECRET).issue_session()
        same = ReadAuth(READ_TOKEN, session_secret=SECRET)  # another replica, same config
        assert same.session_is_valid(issued)
        assert not ReadAuth("rotated-token", session_secret=SECRET).session_is_valid(issued)
        assert not ReadAuth(READ_TOKEN, session_secret="rotated").session_is_valid(issued)
        assert not ReadAuth(READ_TOKEN).session_is_valid(issued)  # random per-process secret

        rotated = create_app(read_auth=ReadAuth("rotated-token", session_secret=SECRET))
        with TestClient(rotated) as after:
            assert after.get("/api/v1/runs", headers=_cookie_header(issued)).status_code == 401
        assert client.get("/api/v1/runs", headers=_cookie_header(issued)).status_code == 200

    @pytest.mark.parametrize("kwargs", [{"read_token": ""}, {"read_token": "t", "session_ttl": 0}])
    def test_invalid_configuration(self, kwargs):
        with pytest.raises(ValueError):
            ReadAuth(**kwargs)

    async def test_websocket_connections_are_refused(self):
        sent: list[dict[str, object]] = []

        async def downstream(scope, receive, send):  # pragma: no cover - must not run
            raise AssertionError

        async def send(message):
            sent.append(message)

        middleware = ReadAuthMiddleware(downstream, ReadAuth(READ_TOKEN))
        await middleware({"type": "websocket", "path": "/ws", "headers": []}, None, send)
        assert sent == [{"type": "websocket.close", "code": 1008}]


async def _next_data(lines) -> dict[str, object]:
    while True:
        line = await asyncio.wait_for(anext(lines), timeout=5.0)
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))


class TestSseOverHttp:
    """The streams over a real Uvicorn server, authenticated as a browser would be."""

    @pytest.mark.parametrize("stream_path", ["/api/v1/live", "/api/sagas/sse-1/events"])
    async def test_streams_refuse_unauthenticated_clients(self, stream_path):
        async with live_server(_app()) as base_url, httpx.AsyncClient(timeout=10.0) as client:
            async with client.stream(
                "GET", f"{base_url}{stream_path}", headers={"Accept": "text/event-stream"}
            ) as stream:
                assert stream.status_code == 401

    @pytest.mark.parametrize("stream_path", ["/api/v1/live", "/api/v1/runs/sse-1/events"])
    @pytest.mark.parametrize("credential", ["cookie", "bearer"])
    async def test_streams_deliver_to_an_authenticated_client(self, stream_path, credential):
        async with live_server(_app()) as base_url, httpx.AsyncClient(timeout=10.0) as client:
            if credential == "cookie":
                # The login a browser posts; afterwards only the cookie travels, as with
                # a native EventSource on the same origin (no token in the URL).
                login = await client.post(f"{base_url}/login", data={"token": READ_TOKEN})
                assert login.status_code == 303
                assert SESSION_COOKIE in client.cookies
                headers = {"Accept": "text/event-stream"}
            else:
                headers = {"Accept": "text/event-stream", **BEARER}
            async with client.stream("GET", f"{base_url}{stream_path}", headers=headers) as stream:
                assert stream.status_code == 200
                assert stream.headers["content-type"].startswith("text/event-stream")
                assert READ_TOKEN not in str(stream.url)
                lines = stream.aiter_lines()

                emitted = _event("sse-1")
                response = await client.post(
                    f"{base_url}/api/v1/events",
                    json=emitted,
                    headers={"Authorization": f"Bearer {EVENT_TOKEN}"},
                )
                assert response.status_code == 202
                received = await _next_data(lines)

        assert received["event_id"] == emitted["event_id"]


class TestDefaultsAndServer:
    def test_without_a_read_token_reads_stay_open(self):
        with TestClient(create_app()) as open_client:
            assert open_client.get("/api/v1/runs").status_code == 200
            assert open_client.get("/").status_code == 200
            assert open_client.get("/login").status_code == 404

    def test_a_string_is_the_read_token(self):
        with TestClient(create_app(read_auth=READ_TOKEN)) as shorthand:
            assert shorthand.get("/api/v1/runs").status_code == 401
            assert shorthand.get("/api/v1/runs", headers=BEARER).status_code == 200

    def test_run_server_refuses_open_reads_beyond_loopback(self, monkeypatch):
        seen = []
        monkeypatch.setattr(uvicorn, "run", lambda app, host, port: seen.append((app, host)))
        with pytest.raises(ValueError, match="allow_unauthenticated_reads"):
            server_module.run_server(host="0.0.0.0")
        assert seen == []

        server_module.run_server(host="0.0.0.0", allow_unauthenticated_reads=True)
        server_module.run_server(host="0.0.0.0", read_auth=READ_TOKEN)
        server_module.run_server(host="localhost")
        assert [host for _, host in seen] == ["0.0.0.0", "0.0.0.0", "localhost"]
        assert seen[0][0].state.read_auth is None
        assert seen[1][0].state.read_auth.read_token == READ_TOKEN


class TestGradio:
    def test_the_auth_callable_checks_the_read_token(self):
        from sagaz.visualization.gradio import read_token_auth

        check = read_token_auth(READ_TOKEN)
        assert check("anyone", READ_TOKEN)
        assert not check("anyone", "wrong")
        assert not check(READ_TOKEN, "")

    def _fake_build(self, monkeypatch) -> dict[str, object]:
        calls: dict[str, object] = {}

        class FakeApp:
            def launch(self, **kwargs: object) -> None:
                calls.update(kwargs)

        monkeypatch.setattr("sagaz.visualization.gradio.build_app", lambda source: FakeApp())
        return calls

    def test_launch_refuses_exposure_without_a_token(self, monkeypatch):
        from sagaz.visualization.gradio import launch

        calls = self._fake_build(monkeypatch)
        with pytest.raises(ValueError, match="allow_unauthenticated"):
            launch(saga_log="memory://", host="0.0.0.0")
        with pytest.raises(ValueError, match="allow_unauthenticated"):
            launch(saga_log="memory://", share=True)
        assert calls == {}

        launch(saga_log="memory://", host="0.0.0.0", allow_unauthenticated=True)
        assert "auth" not in calls

    def test_launch_with_a_token_uses_gradio_login(self, monkeypatch):
        from sagaz.visualization.gradio import launch

        calls = self._fake_build(monkeypatch)
        launch(saga_log="memory://", host="0.0.0.0", read_token=READ_TOKEN)
        auth = calls["auth"]
        assert callable(auth)
        assert auth("u", READ_TOKEN)
        assert not auth("u", "nope")
        assert calls["server_name"] == "0.0.0.0"
        assert "read token" in str(calls["auth_message"])

    def test_cli_requires_a_token_beyond_loopback(self, monkeypatch):
        pytest.importorskip("gradio")
        calls: dict[str, object] = {}
        monkeypatch.setattr(
            "sagaz.visualization.gradio.launch", lambda **kwargs: calls.update(kwargs)
        )
        monkeypatch.delenv("SAGAZ_VISUALIZATION_READ_TOKEN", raising=False)
        args = ["monitor", "--ui", "gradio", "--saga-log-url", "memory://", "--no-browser"]
        exposed = [*args, "--host", "0.0.0.0", "--unsafe-expose"]

        refused = CliRunner().invoke(cli, exposed)
        assert refused.exit_code == 2
        assert "--insecure-no-read-auth" in refused.output
        assert calls == {}

        protected = CliRunner().invoke(
            cli, exposed, env={"SAGAZ_VISUALIZATION_READ_TOKEN": READ_TOKEN}
        )
        assert protected.exit_code == 0, protected.output
        assert calls["read_token"] == READ_TOKEN
        assert calls["allow_unauthenticated"] is False
        assert READ_TOKEN not in protected.output

        opted_out = CliRunner().invoke(cli, [*exposed, "--insecure-no-read-auth"])
        assert opted_out.exit_code == 0, opted_out.output
        assert "unauthenticated" in opted_out.output
        assert calls["allow_unauthenticated"] is True
