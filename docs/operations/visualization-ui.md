# Saga Visualization UI

`sagaz monitor` starts a small, self-contained web dashboard that shows Saga runs
as they happen. You don't need to deploy Grafana, Prometheus or a database for it.
It implements [ADR-035](../architecture/adr/adr-035-saga-visualization-ui.md).

## Install

```bash
pip install "sagaz[visualization]"   # or the alias: sagaz[monitor]
```

The extra installs `fastapi`, `uvicorn` and `sse-starlette`. The core `sagaz`
package does not depend on them.

## Quick start

1. Start the monitor:

    ```bash
    sagaz monitor            # http://127.0.0.1:7070, opens a browser tab
    sagaz monitor --port 8080 --no-browser
    ```

    On startup it prints the two environment variables that workers need:

    ```text
    export SAGAZ_VISUALIZATION_URL=http://127.0.0.1:7070
    export SAGAZ_VISUALIZATION_TOKEN=<generated token>
    ```

2. Register the listener on the Sagas you want to see (in the worker process
   where those variables are set):

    ```python
    from sagaz import Saga, action
    from sagaz.visualization import VisualizationSagaListener

    class OrderSaga(Saga):
        saga_name = "OrderSaga"
        listeners = [VisualizationSagaListener.from_env()]

        @action("charge")
        async def charge(self, ctx):
            ...
    ```

Event delivery is best-effort. Each event is one HTTP POST with a 0.5 s
timeout. If the monitor is down, the Saga listener dispatcher logs the failure
and the Saga carries on running.

## Dashboard views

| View | URL hash | Shows |
|------|----------|-------|
| Dashboard | `#/dashboard` | Run totals, success rate, p95 duration, counts per Saga |
| Runs | `#/runs` | Paginated run list with status and Saga-name filters |
| Run detail | `#/runs/<saga_id>` | Runtime diagram plus step timeline (durations, compensation, error type) |
| Live | `#/live` | Raw event feed from the SSE stream |
| Steps | `#/steps` | Executions, failures, compensations and average duration per step |

The runtime diagram colours each step by state:

- green: completed
- red: failed
- amber: compensating
- indigo: compensated
- blue: running

The page is one HTML file with vanilla JS and no build step.

### Mermaid asset

Mermaid (about 2.5 MB) is not shipped in the wheel. Browsers load it from the
monitor itself at `/static/mermaid.min.js`, never from a CDN:

1. On the first request, the monitor downloads the pinned build
   (`mermaid@11.4.1` from jsDelivr) over HTTPS.
2. It checks the file against a pinned SHA-384 digest and rejects anything else.
3. It caches the file on disk and in memory, then serves it with
   `Cache-Control: immutable`.

The cache directory is `$SAGAZ_CACHE_DIR`, else `$XDG_CACHE_HOME/sagaz`, else
`~/.cache/sagaz`. A cached file that fails the digest check is deleted and
downloaded again.

In **air-gapped** environments, copy the verified file into the cache directory
ahead of time. The file name and digest are in `sagaz.visualization.assets.MERMAID`
(`MERMAID.filename`, `MERMAID.sha384`). If the asset can't be fetched, the
endpoint returns `503`; the page then shows the diagram source as text, and the
other views keep working.

Diagrams are never rendered by an external service such as mermaid.ink or kroki,
so Saga and step names never leave your infrastructure.

## HTTP API

All routes are under `/api/v1`.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/runs?status=&saga_name=&limit=50&offset=0` | Runs, newest first. `status` ∈ `running`, `compensating`, `completed`, `failed`; `limit` ≤ 500. Returns `{items, total, limit, offset}` |
| `GET` | `/runs/{saga_id}` | Full run: steps, timings, error type, last 200 events |
| `GET` | `/runs/{saga_id}/diagram?direction=LR` | Runtime-state Mermaid diagram |
| `GET` | `/runs/{saga_id}/events` | SSE stream for one run. Sends a `snapshot` event first if the run is already known, then only that run's events |
| `GET` | `/live` | SSE stream of every event |
| `GET` | `/metrics/summary` | Status counts, success rate, duration avg/p50/p95/max, per-Saga and per-step aggregates |
| `GET` | `/sagas` | Saga classes registered with `create_app(registered_sagas=...)` |
| `GET` | `/diagram?saga=module:Class` | Static definition diagram from the class's `to_mermaid()` |
| `POST` | `/events` | Event ingestion. Requires the event bearer token |

With a read token configured, the monitor also serves `GET /login` (the sign-in
form), `POST /login` (form field or JSON `token`) and `POST /logout`, at the root,
not under `/api/v1`. Every other route then needs a session or the bearer read
token; see [Read authentication](#read-authentication).

The monitor also serves `GET /static/mermaid.min.js`; see [Mermaid asset](#mermaid-asset).

SSE streams send a keep-alive ping every 15 s. Each subscriber has a bounded
queue of 100 events, and at most 100 subscribers can connect at once. If a slow
client falls behind, the oldest queued events are dropped and the client gets an
`event: gap` message with `{"dropped": N}`.

### Analytics reports (`sagaz[analytics]`)

The live views above are built from events. For history across every run, start
the monitor with the saga log the sagas record to (ADR-041):

```bash
pip install "sagaz[monitor,analytics]"
sagaz monitor --saga-log-url postgresql://user:pass@db/sagas   # or env SAGAZ_SAGA_LOG_URL
```

Each request rebuilds the Bronze → Silver → Gold pipeline from that log
(read-only) and returns one Gold query:

| Method | Path | Gold query |
|--------|------|------------|
| `GET` | `/analytics` | `{reports, configured}` |
| `GET` | `/analytics/summary` | Per-Saga totals, completed / compensated counts, compensation rate |
| `GET` | `/analytics/step-latency` | Per-step executions, p50 / p95 / p99 latency, error rate |
| `GET` | `/analytics/compensations` | Compensation count and average duration per step |
| `GET` | `/analytics/lifecycle` | Per-run milestones (created, started, ended) and step/compensation counts |
| `GET` | `/analytics/choreography` | Choreographed transactions per flow: outcomes, compensation rate, p50 / p95 duration |
| `GET` | `/analytics/choreography-participants` | Per participant: events emitted, failures caused, actions undone, compensation failures |
| `GET` | `/analytics/choreography-hops` | Per participant and event type: p50 / p95 / p99 latency from the causing event |
| `GET` | `/analytics/choreography-arrivals` | Per participant and event type: p50 / p95 / p99 arrival delay (event time to recording time) and how many arrived before their event time (clock skew) |
| `GET` | `/analytics/flows` | Orchestrated and choreographed transactions per flow: outcomes, compensation rate, p50 / p95 duration |
| `GET` | `/analytics/choreography-failures` | Failing participant, event and reason, and how many transactions were left inconsistent |

Responses are `{report, rows, sagas_loaded, choreography_loaded, quality_errors}`.
Without `--saga-log-url` the reports answer `503`; without the `sagaz[analytics]` extra
they answer `501`. Step latency comes from the `duration_ms` the log records per step.

Since 3.0 the reports read only the saga log. `--storage-url` (`SAGAZ_STORAGE_URL`)
names the saga storage the choreography map reads its manifests from; it no longer
feeds the reports, because a saga storage holds no saga runs since 3.0. Copy 2.x records
onto the log with `sagaz migrate unify` ([migrating to 3.0](../releases/migrating-to-3.0.md)).

### Event schema

`POST /api/v1/events` accepts only these fields; any other field is rejected
with `422`:

```json
{
  "event_id": "uuid",
  "event_type": "saga.started | saga.completed | saga.failed | step.started | step.succeeded | step.failed | step.compensation_started | step.compensated",
  "saga_id": "≤256 chars",
  "saga_name": "≤256 chars",
  "step_name": "≤256 chars or null",
  "error_type": "exception class name or null",
  "occurred_at": "ISO-8601 timestamp"
}
```

Saga context, step results and exception messages are never sent, so the
dashboard cannot leak business data. Events with a duplicate `event_id` are
acknowledged with `"duplicate": true` and are not re-broadcast.

## Data retention

Run state is held **in memory by the monitor process**:

- The monitor keeps the last 1,000 runs. When it is full, finished runs are evicted before running ones.
- It remembers the last 10,000 event IDs for de-duplication.
- Restarting the monitor clears the history.
- Each monitor process keeps its own state; replicas do not share it.

Use the [Prometheus/Grafana stack](observability.md) (`sagaz monitor --ui grafana`)
when you need long-term history or several replicas.

## Security: authentication and CORS

| Surface | Policy |
|---------|--------|
| Event ingestion (`POST /api/v1/events`) | Requires `Authorization: Bearer <event token>`, compared in constant time. Ingestion is **disabled** (`503`) unless a token is configured. `sagaz monitor` reads `SAGAZ_VISUALIZATION_TOKEN`, or generates a random 256-bit token per process |
| Read endpoints (dashboard, `/static/*`, REST, analytics, both SSE families, OpenAPI docs) | Open when no read token is configured, which `sagaz monitor` allows only on loopback. With a read token, they need a session cookie or `Authorization: Bearer <read token>`. See [Read authentication](#read-authentication) |
| Bind address | Defaults to `127.0.0.1`. Any other address requires `--unsafe-expose` **and** a read token (or the insecure `--insecure-no-read-auth` opt-out) |
| CORS | **No CORS middleware is installed**, so browsers allow same-origin access only. Pages on other origins cannot read the API, and their cross-origin `POST /api/v1/events` (which sends a custom `Authorization` header) fails the preflight. No response carries `Access-Control-Allow-Credentials`. There is no `SAGAZ_VIZ_ALLOWED_ORIGINS` setting |
| Gradio asset monitor | Same read token, through Gradio's own login form; refused beyond loopback without one. See [Asset monitor (Gradio)](#asset-monitor-gradio) |

`--unsafe-expose` is an acknowledgement that the listener is reachable from other
hosts. It is **not** access control: the read token is.

### Allowed origins

If another web app must call the API, put both behind the same reverse proxy so they
share an origin, or mount the app returned by `create_app()` inside your own FastAPI
application and add `CORSMiddleware` there with an explicit origin list. With read
authentication on, never combine `allow_credentials=True` with a wildcard or reflected
origin: that would let any site read the API with a signed-in user's session cookie.

### Read authentication

**Threat model.** The monitor shows saga names, ids, step names, error types and
timings, and the analytics reports and the Gradio monitor read persisted saga
state, context included. Anyone who can reach an exposed listener could read all
of it. The read token protects that data against other users of the network. It
does not protect against someone who already has the token, a compromised host,
or traffic read on the wire: serve over HTTPS (a TLS-terminating proxy) whenever
the monitor is reachable from other hosts. `--unsafe-expose` only acknowledges
that the listener is reachable; it is not access control.

**What is protected.** One ASGI middleware sits in front of the whole app, so
every route answers `401` without credentials (browsers asking for HTML are
redirected to `/login`), including routes added later and unknown paths. The
only exemptions are `GET /login`, `POST /login`, `POST /logout` and
`POST /api/v1/events`, which keeps its own event token. A test enumerates the
app's routes and fails if any other route answers without credentials.

**How a client authenticates.**

- **Browsers:** sign in at `/login` with the read token. The server compares it in
  constant time and sets the `sagaz_session` cookie: `HttpOnly` (scripts cannot
  read it), `SameSite=Strict`, `Path=/`, `Max-Age` = the session lifetime, and
  `Secure` when the request came over HTTPS or `--secure-cookie` is set. The
  cookie holds an expiry, a random nonce and an HMAC-SHA256 signature; the token
  itself never leaves the login request. The dashboard's `fetch` calls and its
  native `EventSource` streams send the cookie on their own, because they are
  same-origin, so no token ever appears in a URL or in the page source. When a
  session expires, the next REST call gets `401` and the dashboard returns to the
  login page. A stream that is already open stays open until it reconnects.
- **Scripts and other non-browser clients:** send `Authorization: Bearer <read token>`
  on REST and SSE requests, or `POST /login` with `{"token": "..."}` and keep the
  cookie.

**CSRF and CORS.** The protected routes only read, and the `SameSite=Strict`
cookie is not sent on requests started by other sites. `POST /login` and
`POST /logout` are the only state-changing routes; they refuse (`403`) a request
whose `Origin` is not this server's own `Host`, or whose `Sec-Fetch-Site` is not
`same-origin`. Requests with neither header (curl, scripts) are not a browser CSRF
and are accepted. Behind a reverse proxy, forward the original `Host` header
(nginx: `proxy_set_header Host $host;`) so the origin check matches. The monitor
installs no CORS middleware.

**Configuration** (`sagaz monitor` options; prefer the environment variables, so
secrets stay out of the process list):

| Option | Environment variable | Default | Meaning |
|--------|----------------------|---------|---------|
| `--read-token` | `SAGAZ_VISUALIZATION_READ_TOKEN` | none | Turns read authentication on, for the web and the Gradio monitor. Use at least 32 random bytes; there is no rate limit on `/login` |
| `--session-secret` | `SAGAZ_VISUALIZATION_SESSION_SECRET` | random per process | Key that signs session cookies. Set the same value on every replica |
| `--session-ttl` | `SAGAZ_VISUALIZATION_SESSION_TTL` | `43200` (12 h) | Session lifetime in seconds, at least 60 |
| `--secure-cookie` | `SAGAZ_VISUALIZATION_SECURE_COOKIE` | off | Always mark the cookie `Secure`. Set it behind a TLS-terminating proxy: Uvicorn trusts the proxy's `X-Forwarded-Proto` only from 127.0.0.1 |
| `--insecure-no-read-auth` | none | off | **Insecure.** Serves open read endpoints on a non-loopback bind. Use only when another layer (an authenticating proxy, a private network) already controls access |

**Rotation and failure behaviour.** The signing key is derived from both the
session secret and the read token, so changing either one, and restarting,
invalidates every session already issued. Without a session secret, a restart
does the same. A missing, expired, tampered or foreign cookie is treated as no
session: `401`, or the redirect to `/login`. A wrong token at `/login` answers
`401` and sets no cookie.

**Local development.** On a loopback bind with no read token, nothing changes:
the dashboard, REST and SSE are open, as before. Setting a read token on loopback
turns the login on there too.

**Migrating a remote deployment.** `sagaz monitor --host <non-loopback> --unsafe-expose`
now refuses to start without a read token. Either:

1. set `SAGAZ_VISUALIZATION_READ_TOKEN` (and `SAGAZ_VISUALIZATION_SESSION_SECRET`
   for stable sessions), serve over HTTPS, and sign in at `/login`; give scripts
   the bearer read token; or
2. keep the previous open behaviour, knowingly, with `--insecure-no-read-auth`.

`run_server()` from Python applies the same rule when it builds the app: a
non-loopback `host` needs `read_auth=` or `allow_unauthenticated_reads=True`.
Workers are unaffected: they keep sending events with `SAGAZ_VISUALIZATION_TOKEN`.

### Recommended deployment patterns

- **Local development**: use the defaults (loopback bind, generated token, no
  read token), so the dashboard opens without a login.
- **Shared or remote access**: an SSH tunnel to a loopback bind
  (`ssh -L 7070:127.0.0.1:7070 host`) is the smallest exposure. Otherwise set a
  long random read token, serve behind a TLS-terminating proxy and bind with
  `--unsafe-expose`. Use `--advertise-host` to set the URL printed for workers:

    ```bash
    export SAGAZ_VISUALIZATION_READ_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
    export SAGAZ_VISUALIZATION_SESSION_SECRET=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
    sagaz monitor --host 0.0.0.0 --unsafe-expose --secure-cookie --no-browser
    ```

    Users sign in once at `/login`.
- **Scripts**: send `Authorization: Bearer $SAGAZ_VISUALIZATION_READ_TOKEN` on
  REST and SSE requests. Never put the token in a URL.
- **Behind an authenticating proxy (OAuth2 proxy, mTLS)**: keep the read token as
  a second layer, or pass `--insecure-no-read-auth` only when the proxy is the
  sole way to reach the monitor.
- **Workers on other hosts**: set the same `SAGAZ_VISUALIZATION_TOKEN` on the
  monitor and on every worker, and use HTTPS when traffic crosses untrusted
  networks. Workers do not need the read token.

## Embedding the API

```python
from sagaz.visualization.server import ReadAuth, create_app, run_server

app = create_app(
    registered_sagas=["myapp.sagas:OrderSaga"],
    event_token="...",
    read_auth=ReadAuth("<read token>", session_secret="<signing secret>"),
    max_runs=5_000,
    event_queue_size=100,
    max_sse_subscribers=100,
)
run_server(app, host="127.0.0.1", port=7070)
```

## Asset monitor (Gradio)

The dashboard above shows runs as they happen, from a listener, and keeps nothing.
The asset monitor (ADR-039) shows what is **persisted** instead: transactions of the
unified saga log, for both coordination styles.

```bash
pip install 'sagaz[gradio]'
sagaz monitor --ui gradio --saga-log-url postgresql://...      # or sqlite:///log.db
```

3.0 removed its classic-storage mode: `--storage-url` without `--saga-log-url`, and
`launch(storage=...)` or `AssetSource(storage=...)`, are refused with a message naming the
saga log ([migrating to 3.0](../releases/migrating-to-3.0.md)).

The monitor reads only. It has these views:

- **Transactions:** filter by coordination, flow, status and tenant. The statuses
  include `partially_committed` and `forward_recovery`
  ([saga lifecycle](../reference/saga-lifecycle.md)).
- **Detail of a selected transaction:**
  - **Diagram:** a Mermaid diagram. For an orchestrated saga, the steps in start order,
    colored by status. For a choreographed one, its events as a causation graph labelled
    by participant.
  - **Steps:** status, attempt, duration and error. A participant's
    `choreography.pivoted` activity is not a step and is left out.
  - **Events:** kind, source and causation. A pivot notice's kind is `pivot`, also for
    rows written as `business` before the kind existed.
  - **Context:** the transaction's context.

From Python:

```python
from sagaz.visualization.gradio import build_app, launch, AssetSource

launch(saga_log="postgresql://...")               # serves on 127.0.0.1:7860
app = build_app(AssetSource(saga_log=my_log))     # gr.Blocks, to mount or launch yourself
```

It binds to loopback. With a read token (`SAGAZ_VISUALIZATION_READ_TOKEN` or
`--read-token`, as for the dashboard), Gradio's own login form guards it: any
username, the read token as password. A non-loopback `--host` needs
`--unsafe-expose` and the read token, or the insecure `--insecure-no-read-auth`.
From Python, `launch(..., read_token="...")` does the same, and `launch()` refuses
a non-loopback `host` or `share=True` without a token unless
`allow_unauthenticated=True`. Gradio manages its own login cookie, so the session
settings above do not apply to it; a restart with a new token signs everyone out.
