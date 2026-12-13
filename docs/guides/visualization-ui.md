# Visualization UI — CORS and authentication

This page answers the security questions for the `sagaz monitor` dashboard.
Installation, views, the HTTP API and analytics reports are covered in the
full setup guide: [docs/monitoring/visualization-ui.md](../monitoring/visualization-ui.md).

## Allowed origins

**Same origin only.** The monitor installs no CORS middleware, so browsers only
let pages served by the monitor itself read its API. Pages on other origins
cannot read the REST or SSE responses, and their cross-origin `POST /api/v1/events`
(which carries an `Authorization` header) fails the CORS preflight.

There is **no `SAGAZ_VIZ_ALLOWED_ORIGINS` setting**. If another web app must call
the API, put both behind the same reverse proxy so they share an origin, or
mount the app returned by `create_app()` inside your own FastAPI application and
add `CORSMiddleware` there with an explicit origin list. With read authentication on,
never combine `allow_credentials=True` with a wildcard or reflected origin: that
would let any site read the API with a signed-in user's session cookie.

## Authentication

| Surface | Policy |
|---------|--------|
| Event ingestion (`POST /api/v1/events`) | Requires `Authorization: Bearer <event token>` (constant-time comparison). Disabled with `503` unless a token is configured. `sagaz monitor` uses `SAGAZ_VISUALIZATION_TOKEN`, or generates a random 256-bit token per process and prints it for workers |
| Read endpoints (dashboard, `/static/*`, REST, analytics, both SSE families, OpenAPI docs) | Open on loopback when no read token is configured. With `SAGAZ_VISUALIZATION_READ_TOKEN` (or `--read-token`) set, they require a session cookie from `/login` or `Authorization: Bearer <read token>` |
| Bind address | `127.0.0.1`. Any other address requires `--unsafe-expose` **and** a read token, unless you pass `--insecure-no-read-auth` |
| Gradio asset monitor | Same read token, through Gradio's own login form; refused beyond loopback without one |

`--unsafe-expose` is an acknowledgement that the listener is reachable from other
hosts. It is **not** access control: the read token is.

The full threat model, the session-cookie design and the migration steps are in
[Read authentication](../monitoring/visualization-ui.md#read-authentication).

## Recommended patterns

- **Local development:** the defaults. Loopback bind, generated ingest token, no
  read token, so the dashboard opens without a login.
- **Remote access for a team:** set a long random read token and serve over HTTPS:

    ```bash
    export SAGAZ_VISUALIZATION_READ_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
    export SAGAZ_VISUALIZATION_SESSION_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
    sagaz monitor --host 0.0.0.0 --unsafe-expose --secure-cookie --no-browser
    ```

    Users sign in once at `/login`. An SSH tunnel (`ssh -L 7070:127.0.0.1:7070 host`)
    is still the smallest exposure.
- **Scripts:** send `Authorization: Bearer $SAGAZ_VISUALIZATION_READ_TOKEN` on
  REST and SSE requests. Never put the token in a URL.
- **Behind an authenticating proxy (OAuth2 proxy, mTLS):** keep the read token as
  a second layer, or pass `--insecure-no-read-auth` only when the proxy is the
  sole way to reach the monitor.
- **Workers on other hosts:** set the same `SAGAZ_VISUALIZATION_TOKEN` on the
  monitor and every worker, and use HTTPS across untrusted networks. Workers do
  not need the read token.
