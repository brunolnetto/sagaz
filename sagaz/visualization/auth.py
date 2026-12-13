"""Read-side authentication of the visualization server (issue #643).

With a read token configured, every HTTP route of the app answers only to an
authenticated client, except the login page itself and event ingestion (which
has its own bearer token). A client authenticates with either:

* a session cookie, set by ``POST /login`` after it checks the read token. The
  cookie is ``HttpOnly``, ``SameSite=Strict``, signed with HMAC-SHA256 and
  expires; browsers send it on same-origin ``fetch`` and native ``EventSource``
  requests, so the SSE streams need no token in their URL;
* ``Authorization: Bearer <read token>``, for scripts and other non-browser clients.

The policy is one ASGI middleware in front of the whole app, so a route added
later is protected by default. Tokens are compared in constant time. The
signing key is derived from the session secret *and* the read token, so
rotating either invalidates every session already issued.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

SESSION_COOKIE = "sagaz_session"
DEFAULT_SESSION_TTL = 12 * 60 * 60
LOGIN_PATH = "/login"
LOGOUT_PATH = "/logout"
#: Routes reachable without a read session: the login form and its endpoints.
PUBLIC_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {("GET", LOGIN_PATH), ("POST", LOGIN_PATH), ("POST", LOGOUT_PATH)}
)
#: Routes guarded by their own credential instead of the read session.
SEPARATELY_AUTHENTICATED: frozenset[tuple[str, str]] = frozenset({("POST", "/api/v1/events")})
_MAX_LOGIN_BODY = 4096


@dataclass(frozen=True)
class ReadAuth:
    """Read-side access policy: the read token and how sessions are issued.

    ``secure_cookie`` forces the cookie's ``Secure`` attribute; left ``False``,
    it is still set whenever the request arrived over HTTPS (behind a proxy,
    Uvicorn derives the scheme from ``X-Forwarded-Proto`` of trusted proxies).
    Without a ``session_secret`` a random one is drawn per process, so a
    restart signs everybody out; replicas behind one load balancer need the
    same secret.
    """

    read_token: str
    session_secret: str | None = None
    session_ttl: int = DEFAULT_SESSION_TTL
    secure_cookie: bool = False
    _key: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.read_token:
            msg = "read_token must be a non-empty string"
            raise ValueError(msg)
        if self.session_ttl < 1:
            msg = "session_ttl must be positive"
            raise ValueError(msg)
        secret = (self.session_secret or secrets.token_urlsafe(32)).encode()
        key = hmac.new(
            secret, b"sagaz-visualization-session\0" + self.read_token.encode(), "sha256"
        )
        object.__setattr__(self, "_key", key.digest())

    def check_token(self, supplied: str) -> bool:
        return hmac.compare_digest(supplied.encode(), self.read_token.encode())

    def _sign(self, payload: str) -> str:
        digest = hmac.new(self._key, payload.encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def issue_session(self, now: float | None = None) -> str:
        expires = int((time.time() if now is None else now) + self.session_ttl)
        payload = f"{expires}.{secrets.token_urlsafe(16)}"
        return f"{payload}.{self._sign(payload)}"

    def session_is_valid(self, value: str, now: float | None = None) -> bool:
        payload, _, signature = value.rpartition(".")
        expires, _, nonce = payload.partition(".")
        if not (signature and nonce and expires.isdigit()):
            return False
        if not hmac.compare_digest(signature, self._sign(payload)):
            return False
        return int(expires) > (time.time() if now is None else now)

    def authenticated(self, headers: Mapping[str, str]) -> bool:
        scheme, _, supplied = headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and supplied and self.check_token(supplied.strip()):
            return True
        cookie = SimpleCookie()
        try:
            cookie.load(headers.get("cookie", ""))
        except CookieError:  # a malformed Cookie header is just no session
            return False
        morsel = cookie.get(SESSION_COOKIE)
        return morsel is not None and self.session_is_valid(morsel.value)


def _is_public(method: str, path: str) -> bool:
    return (method, path) in PUBLIC_ROUTES or (method, path) in SEPARATELY_AUTHENTICATED


class ReadAuthMiddleware:
    """Pure ASGI gate (so SSE responses stream untouched) in front of every route."""

    def __init__(self, app: ASGIApp, auth: ReadAuth) -> None:
        self.app = app
        self.auth = auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":  # no websocket routes exist: refuse them outright
            await send({"type": "websocket.close", "code": 1008})
            return
        request = Request(scope)
        if _is_public(request.method, request.url.path) or self.auth.authenticated(request.headers):
            await self.app(scope, receive, send)
            return
        await _unauthenticated(request)(scope, receive, send)


def _unauthenticated(request: Request) -> Response:
    if request.method in {"GET", "HEAD"} and "text/html" in request.headers.get("accept", ""):
        return RedirectResponse(LOGIN_PATH, status_code=303)
    return JSONResponse(
        {"detail": "Authentication required"},
        status_code=401,
        headers={"WWW-Authenticate": 'Bearer realm="sagaz-visualization"'},
    )


def same_origin(request: Request) -> bool:
    """Whether a state-changing request comes from this server's own origin.

    Browsers send ``Origin`` on every POST; when they omit it, ``Sec-Fetch-Site``
    still tells. A request with neither (curl, scripts) is not a browser CSRF.
    """
    origin = request.headers.get("origin")
    if origin is not None:
        parts = urlsplit(origin)
        host = request.headers.get("host", "")
        return parts.scheme in {"http", "https"} and parts.netloc.lower() == host.lower()
    fetch_site = request.headers.get("sec-fetch-site")
    return fetch_site is None or fetch_site in {"same-origin", "none"}


_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sagaz monitor: sign in</title>
<style>
body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0;
  display: flex; align-items: center; justify-content: center; min-height: 100vh; margin: 0; }}
form {{ background: #1e293b; padding: 2rem; border-radius: 8px; width: 20rem; }}
input {{ width: 100%; box-sizing: border-box; padding: .5rem; margin: .5rem 0 1rem; }}
button {{ padding: .5rem 1rem; }}
.error {{ color: #fca5a5; }}
</style>
</head>
<body>
<form method="post" action="/login">
<h1>Sagaz monitor</h1>
{error}
<label for="token">Read token</label>
<input id="token" name="token" type="password" autocomplete="current-password" required autofocus>
<button type="submit">Sign in</button>
</form>
</body>
</html>
"""


def _login_page(error: str | None = None, status_code: int = 200) -> HTMLResponse:
    message = f'<p class="error">{html.escape(error)}</p>' if error else ""
    return HTMLResponse(
        _LOGIN_PAGE.format(error=message),
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


async def _supplied_token(request: Request) -> tuple[str | None, bool]:
    """The token in a login request and whether the client posted JSON."""
    body = await request.body()
    is_json = request.headers.get("content-type", "").startswith("application/json")
    if len(body) > _MAX_LOGIN_BODY:
        return None, is_json
    if is_json:
        try:
            data = json.loads(body)
        except ValueError:
            return None, True
        token = data.get("token") if isinstance(data, dict) else None
        return (token if isinstance(token, str) else None), True
    values = parse_qs(body.decode("utf-8", errors="replace")).get("token")
    return (values[0] if values else None), False


def _set_session(response: Response, auth: ReadAuth, request: Request) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        auth.issue_session(),
        max_age=auth.session_ttl,
        path="/",
        httponly=True,
        samesite="strict",
        secure=auth.secure_cookie or request.url.scheme == "https",
    )


def register_auth_routes(app: FastAPI, auth: ReadAuth) -> None:
    """Add ``GET``/``POST /login`` and ``POST /logout`` to *app*."""

    @app.get(LOGIN_PATH, include_in_schema=False)
    async def login_form() -> HTMLResponse:
        return _login_page()

    @app.post(LOGIN_PATH, include_in_schema=False)
    async def login(request: Request) -> Response:
        if not same_origin(request):
            return JSONResponse({"detail": "Cross-origin login refused"}, status_code=403)
        token, is_json = await _supplied_token(request)
        if token is None or not auth.check_token(token):
            if is_json:
                return JSONResponse({"detail": "Invalid read token"}, status_code=401)
            return _login_page("Invalid read token.", status_code=401)
        response: Response = (
            JSONResponse({"authenticated": True, "expires_in": auth.session_ttl})
            if is_json
            else RedirectResponse("/", status_code=303)
        )
        _set_session(response, auth, request)
        return response

    @app.post(LOGOUT_PATH, include_in_schema=False)
    async def logout(request: Request) -> Response:
        if not same_origin(request):
            return JSONResponse({"detail": "Cross-origin logout refused"}, status_code=403)
        response = RedirectResponse(LOGIN_PATH, status_code=303)
        response.delete_cookie(SESSION_COOKIE, path="/", httponly=True, samesite="strict")
        return response


__all__ = [
    "DEFAULT_SESSION_TTL",
    "PUBLIC_ROUTES",
    "SEPARATELY_AUTHENTICATED",
    "SESSION_COOKIE",
    "ReadAuth",
    "ReadAuthMiddleware",
    "register_auth_routes",
    "same_origin",
]
