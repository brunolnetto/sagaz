"""``sagaz monitor`` command: web visualization dashboard or Grafana."""

import click

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::"})  # nosec B104 - used to detect wildcard binds


def _is_loopback(host: str) -> bool:
    return host.lower() in _LOOPBACK_HOSTS


def _url_host(host: str) -> str:
    """Bracket a bare IPv6 address for use inside an http:// URL."""
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


@click.command()
@click.option(
    "--ui",
    type=click.Choice(["web", "grafana", "gradio"], case_sensitive=False),
    default="web",
    show_default=True,
    help=(
        "Dashboard backend: web (live runs, ADR-035), grafana, or gradio (persisted "
        "saga assets from --saga-log-url, ADR-039; needs sagaz[gradio])."
    ),
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Web dashboard bind address.",
)
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=7070,
    show_default=True,
    help="Web dashboard port.",
)
@click.option(
    "--advertise-host",
    default=None,
    metavar="HOST",
    help=(
        "Address advertised to Saga workers in export instructions. "
        "Defaults to the bind address (127.0.0.1 for wildcards)."
    ),
)
@click.option(
    "--no-browser",
    is_flag=True,
    help="Start the server without opening a browser.",
)
@click.option(
    "--storage-url",
    envvar="SAGAZ_STORAGE_URL",
    default=None,
    metavar="URL",
    help=(
        "Saga storage the choreography map reads its manifests from (read-only), e.g. "
        "postgresql://... or sqlite:///sagas.db. The analytics reports read only "
        "--saga-log-url since 3.0. Env: SAGAZ_STORAGE_URL."
    ),
)
@click.option(
    "--saga-log-url",
    "saga_log",
    envvar="SAGAZ_SAGA_LOG_URL",
    default=None,
    metavar="URL",
    help=(
        "Unified saga log the /api/v1/analytics/* reports and the gradio monitor read "
        "(read-only). Env: SAGAZ_SAGA_LOG_URL."
    ),
)
@click.option(
    "--unsafe-expose",
    is_flag=True,
    help=(
        "Required when binding to a non-loopback address. It is an acknowledgement, "
        "not access control: configure --read-token as well."
    ),
)
@click.option(
    "--read-token",
    envvar="SAGAZ_VISUALIZATION_READ_TOKEN",
    default=None,
    metavar="TOKEN",
    help=(
        "Require this token to read the dashboard, REST and SSE (web: sign in at /login "
        "or send 'Authorization: Bearer TOKEN'; gradio: the login password). Required "
        "beyond loopback. Prefer the env var: SAGAZ_VISUALIZATION_READ_TOKEN."
    ),
)
@click.option(
    "--session-secret",
    envvar="SAGAZ_VISUALIZATION_SESSION_SECRET",
    default=None,
    metavar="SECRET",
    help=(
        "Key that signs web session cookies (default: random per process, so a restart "
        "signs everyone out). Rotating it, or the read token, ends every session. "
        "Env: SAGAZ_VISUALIZATION_SESSION_SECRET."
    ),
)
@click.option(
    "--session-ttl",
    envvar="SAGAZ_VISUALIZATION_SESSION_TTL",
    type=click.IntRange(min=60),
    default=12 * 60 * 60,
    show_default=True,
    metavar="SECONDS",
    help="Lifetime of a web session cookie. Env: SAGAZ_VISUALIZATION_SESSION_TTL.",
)
@click.option(
    "--secure-cookie",
    is_flag=True,
    envvar="SAGAZ_VISUALIZATION_SECURE_COOKIE",
    help=(
        "Always mark the session cookie Secure (it is already when the request came over "
        "HTTPS). Use behind a TLS-terminating proxy. Env: SAGAZ_VISUALIZATION_SECURE_COOKIE."
    ),
)
@click.option(
    "--insecure-no-read-auth",
    is_flag=True,
    help=(
        "INSECURE: serve read endpoints without authentication on a non-loopback bind. "
        "Only for a network that is already access-controlled (e.g. an authenticating proxy)."
    ),
)
def monitor_cmd(
    ui: str,
    host: str,
    port: int,
    advertise_host: str | None,
    no_browser: bool,
    unsafe_expose: bool,
    storage_url: str | None = None,
    saga_log: str | None = None,
    read_token: str | None = None,
    session_secret: str | None = None,
    session_ttl: int = 12 * 60 * 60,
    secure_cookie: bool = False,
    insecure_no_read_auth: bool = False,
) -> None:
    """Start the Saga visualization dashboard, the asset monitor, or open Grafana."""
    import os
    import secrets

    if ui == "grafana":
        grafana_url = "http://localhost:3000"
        click.echo(f"Grafana dashboard: {grafana_url}")
        _maybe_open_browser(grafana_url, no_browser, announce=False)
        return
    if ui == "gradio":
        _gradio_monitor(
            host,
            port,
            unsafe_expose,
            no_browser,
            saga_log,
            storage_url,
            read_token=read_token,
            insecure_no_read_auth=insecure_no_read_auth,
        )
        return

    _require_safe_bind(host, unsafe_expose)
    _require_read_auth(host, read_token, insecure_no_read_auth)

    # Import here so the core CLI remains usable without visualization extras.
    from sagaz.visualization.server import ReadAuth, run_server

    configured_token = os.environ.get("SAGAZ_VISUALIZATION_TOKEN")
    token = configured_token or secrets.token_urlsafe(32)
    dashboard_url = f"http://{_browser_host(host)}:{port}/"

    read_auth = None
    if read_token:
        read_auth = ReadAuth(
            read_token,
            session_secret=session_secret,
            session_ttl=session_ttl,
            secure_cookie=secure_cookie,
        )
    elif not _is_loopback(host):
        click.echo(
            "WARNING: --insecure-no-read-auth: read endpoints (dashboard, SSE stream, REST) "
            "are unauthenticated. Anyone who can reach this address can read saga runs."
        )

    click.echo(f"Sagaz visualization dashboard: {dashboard_url}")
    if read_auth is not None:
        click.echo("Read authentication is on: sign in with the read token at /login.")

    if configured_token:
        click.echo(
            "SAGAZ_VISUALIZATION_TOKEN is already configured. "
            "Saga workers must inherit the same token."
        )
    else:
        _echo_worker_setup(host, port, advertise_host, token)

    _maybe_open_browser(dashboard_url, no_browser)
    run_server(
        host=host,
        port=port,
        event_token=token,
        analytics_storage_url=storage_url,
        analytics_saga_log_url=saga_log,
        read_auth=read_auth,
        allow_unauthenticated_reads=insecure_no_read_auth,
    )


def _require_safe_bind(host: str, unsafe_expose: bool) -> None:
    if not _is_loopback(host) and not unsafe_expose:
        msg = (
            f"Binding to {host!r} exposes the monitor beyond loopback. "
            "Pass --unsafe-expose to acknowledge it, and protect reads with --read-token "
            "(SAGAZ_VISUALIZATION_READ_TOKEN)."
        )
        raise click.UsageError(msg)


def _require_read_auth(host: str, read_token: str | None, insecure_no_read_auth: bool) -> None:
    """Beyond loopback, reads need a token unless the operator opts out explicitly."""
    if not _is_loopback(host) and not read_token and not insecure_no_read_auth:
        msg = (
            f"Refusing to serve unauthenticated read endpoints on {host!r}. "
            "Set SAGAZ_VISUALIZATION_READ_TOKEN (or --read-token), or pass "
            "--insecure-no-read-auth to accept open read access (insecure)."
        )
        raise click.UsageError(msg)


def _browser_host(host: str) -> str:
    """Browser address: loopback for wildcard binds, bracketed for bare IPv6."""
    return "127.0.0.1" if host in _WILDCARD_HOSTS else _url_host(host)


def _worker_host(host: str, advertise_host: str | None) -> str:
    """Address advertised to Saga workers (distinct from the browser address)."""
    if advertise_host is not None:
        return _url_host(advertise_host)
    return _browser_host(host)


def _echo_worker_setup(host: str, port: int, advertise_host: str | None, token: str) -> None:
    if host in _WILDCARD_HOSTS and advertise_host is None:
        click.echo(
            "NOTE: Server binds to all interfaces. "
            "Workers on other hosts should use --advertise-host to override the URL below."
        )
    click.echo("Generated an event-ingestion token for this monitor process.")
    click.echo("Configure Saga workers with:")
    click.echo(f"export SAGAZ_VISUALIZATION_URL=http://{_worker_host(host, advertise_host)}:{port}")
    click.echo(f"export SAGAZ_VISUALIZATION_TOKEN={token}")
    click.echo("Then register VisualizationSagaListener.from_env() on each Saga class.")


def _maybe_open_browser(url: str, no_browser: bool, *, announce: bool = True) -> None:
    import webbrowser

    if not no_browser:
        webbrowser.open(url)
    elif announce:
        click.echo("Browser launch disabled.")


def _gradio_monitor(
    host: str,
    port: int,
    unsafe_expose: bool,
    no_browser: bool,
    saga_log: str | None,
    storage_url: str | None,
    *,
    read_token: str | None = None,
    insecure_no_read_auth: bool = False,
) -> None:
    """Serve the Gradio asset monitor (ADR-039) over the saga log."""
    if not saga_log:
        msg = "the gradio monitor reads --saga-log-url URL (or SAGAZ_SAGA_LOG_URL)"
        if storage_url:
            msg += (
                "; it no longer reads a saga storage (--storage-url), which holds no saga "
                "runs since 3.0: see docs/releases/migrating-to-3.0.md"
            )
        raise click.UsageError(msg)
    _require_safe_bind(host, unsafe_expose)
    _require_read_auth(host, read_token, insecure_no_read_auth)
    import importlib.util

    if importlib.util.find_spec("gradio") is None:
        msg = "the gradio monitor needs: pip install 'sagaz[gradio]'"
        raise click.ClickException(msg)
    from sagaz.visualization.gradio import launch

    click.echo(f"Sagaz asset monitor: http://{_browser_host(host)}:{port}/")
    if read_token:
        click.echo("Read authentication is on: sign in with any username and the read token.")
    elif not _is_loopback(host):
        click.echo("WARNING: --insecure-no-read-auth: the asset monitor is unauthenticated.")
    launch(
        saga_log=saga_log,
        host=host,
        port=port,
        open_browser=not no_browser,
        read_token=read_token or None,
        allow_unauthenticated=insecure_no_read_auth,
    )
