"""Tests for the visualization and Grafana monitor CLI command."""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli, monitor_cmd


@pytest.fixture(autouse=True)
def _no_read_auth_environment(monkeypatch):
    for name in (
        "SAGAZ_VISUALIZATION_READ_TOKEN",
        "SAGAZ_VISUALIZATION_SESSION_SECRET",
        "SAGAZ_VISUALIZATION_SESSION_TTL",
        "SAGAZ_VISUALIZATION_SECURE_COOKIE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_monitor_defaults_to_web_dashboard(monkeypatch):
    monkeypatch.delenv("SAGAZ_VISUALIZATION_TOKEN", raising=False)
    monkeypatch.delenv("SAGAZ_STORAGE_URL", raising=False)
    runner = CliRunner()

    with (
        patch("webbrowser.open") as open_browser,
        patch("sagaz.visualization.server.run_server") as run_server,
    ):
        result = runner.invoke(monitor_cmd, [])

    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:7070/" in result.output
    open_browser.assert_called_once_with("http://127.0.0.1:7070/")

    match = re.search(r"SAGAZ_VISUALIZATION_TOKEN=([A-Za-z0-9_-]+)", result.output)
    assert match is not None
    token = match.group(1)

    run_server.assert_called_once_with(
        host="127.0.0.1",
        port=7070,
        event_token=token,
        analytics_storage_url=None,
        analytics_saga_log_url=None,
        read_auth=None,
        allow_unauthenticated_reads=False,
    )


def test_monitor_uses_existing_token_and_custom_port(monkeypatch):
    monkeypatch.delenv("SAGAZ_STORAGE_URL", raising=False)
    monkeypatch.setenv("SAGAZ_VISUALIZATION_TOKEN", "existing-worker-token")

    with (
        patch("webbrowser.open") as open_browser,
        patch("sagaz.visualization.server.run_server") as run_server,
    ):
        result = CliRunner().invoke(
            monitor_cmd,
            [
                "--host",
                "0.0.0.0",
                "--port",
                "8123",
                "--no-browser",
                "--unsafe-expose",
                "--insecure-no-read-auth",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "http://127.0.0.1:8123/" in result.output
    assert "already configured" in result.output
    assert "existing-worker-token" not in result.output

    open_browser.assert_not_called()
    run_server.assert_called_once_with(
        host="0.0.0.0",
        port=8123,
        event_token="existing-worker-token",
        analytics_storage_url=None,
        analytics_saga_log_url=None,
        read_auth=None,
        allow_unauthenticated_reads=True,
    )


def test_monitor_grafana_preserves_previous_behavior():
    with (
        patch("webbrowser.open") as open_browser,
        patch("sagaz.visualization.server.run_server") as run_server,
    ):
        result = CliRunner().invoke(monitor_cmd, ["--ui", "grafana"])

    assert result.exit_code == 0, result.output
    assert "http://localhost:3000" in result.output
    open_browser.assert_called_once_with("http://localhost:3000")
    run_server.assert_not_called()


def test_monitor_grafana_no_browser():
    with patch("webbrowser.open") as open_browser:
        result = CliRunner().invoke(
            monitor_cmd,
            ["--ui", "grafana", "--no-browser"],
        )

    assert result.exit_code == 0
    assert "http://localhost:3000" in result.output
    open_browser.assert_not_called()


def test_monitor_rejects_invalid_port():
    with patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(monitor_cmd, ["--port", "70000"])

    assert result.exit_code == 2
    run_server.assert_not_called()


def test_monitor_is_registered_on_main_cli():
    result = CliRunner().invoke(cli, ["monitor", "--help"])

    assert result.exit_code == 0
    assert "--ui" in result.output
    assert "--port" in result.output
    assert "--no-browser" in result.output
    assert "--unsafe-expose" in result.output
    assert "--advertise-host" in result.output


def test_monitor_nonloopback_without_unsafe_expose_fails():
    """Binding beyond loopback without --unsafe-expose must exit with code 2."""
    with patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(monitor_cmd, ["--host", "0.0.0.0"])

    assert result.exit_code == 2
    assert "unsafe-expose" in result.output
    run_server.assert_not_called()


def test_monitor_nonloopback_without_read_auth_opt_out_warns(monkeypatch):
    """Opting out of read auth beyond loopback must warn about unauthenticated read endpoints."""
    monkeypatch.delenv("SAGAZ_VISUALIZATION_TOKEN", raising=False)

    with (
        patch("webbrowser.open"),
        patch("sagaz.visualization.server.run_server"),
    ):
        result = CliRunner().invoke(
            monitor_cmd,
            ["--host", "0.0.0.0", "--unsafe-expose", "--insecure-no-read-auth", "--no-browser"],
        )

    assert result.exit_code == 0, result.output
    assert "unauthenticated" in result.output.lower()


def test_monitor_loopback_does_not_require_unsafe_expose():
    """Loopback binding (127.0.0.1) must not require --unsafe-expose."""
    with (
        patch("webbrowser.open"),
        patch("sagaz.visualization.server.run_server"),
    ):
        result = CliRunner().invoke(monitor_cmd, ["--no-browser"])

    assert result.exit_code == 0, result.output
    assert "unsafe-expose" not in result.output


def test_monitor_advertise_host_overrides_worker_url(monkeypatch):
    """--advertise-host must replace the default 127.0.0.1 in the worker export URL."""
    monkeypatch.delenv("SAGAZ_VISUALIZATION_TOKEN", raising=False)

    with (
        patch("webbrowser.open"),
        patch("sagaz.visualization.server.run_server"),
    ):
        result = CliRunner().invoke(
            monitor_cmd,
            [
                "--host",
                "0.0.0.0",
                "--port",
                "7070",
                "--advertise-host",
                "192.168.1.5",
                "--unsafe-expose",
                "--insecure-no-read-auth",
                "--no-browser",
            ],
        )

    assert result.exit_code == 0, result.output
    assert "SAGAZ_VISUALIZATION_URL=http://192.168.1.5:7070" in result.output


def test_monitor_wildcard_binding_prints_advertise_host_note(monkeypatch):
    """Wildcard binding without --advertise-host must note that workers on other hosts need it."""
    monkeypatch.delenv("SAGAZ_VISUALIZATION_TOKEN", raising=False)

    with (
        patch("webbrowser.open"),
        patch("sagaz.visualization.server.run_server"),
    ):
        result = CliRunner().invoke(
            monitor_cmd,
            ["--host", "0.0.0.0", "--unsafe-expose", "--insecure-no-read-auth", "--no-browser"],
        )

    assert result.exit_code == 0, result.output
    assert "--advertise-host" in result.output


def test_monitor_passes_storage_url_for_analytics(monkeypatch):
    monkeypatch.delenv("SAGAZ_STORAGE_URL", raising=False)
    with patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(
            monitor_cmd, ["--no-browser", "--storage-url", "sqlite:///sagas.db"]
        )

    assert result.exit_code == 0, result.output
    assert run_server.call_args.kwargs["analytics_storage_url"] == "sqlite:///sagas.db"


def test_monitor_reads_storage_url_from_environment(monkeypatch):
    monkeypatch.setenv("SAGAZ_STORAGE_URL", "postgresql://u@db/sagas")
    with patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(monitor_cmd, ["--no-browser"])

    assert result.exit_code == 0, result.output
    assert run_server.call_args.kwargs["analytics_storage_url"] == "postgresql://u@db/sagas"


def test_monitor_nonloopback_without_read_token_refuses_to_start():
    """--unsafe-expose is not access control: beyond loopback, reads need a token."""
    with patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(monitor_cmd, ["--host", "0.0.0.0", "--unsafe-expose"])

    assert result.exit_code == 2
    assert "SAGAZ_VISUALIZATION_READ_TOKEN" in result.output
    assert "--insecure-no-read-auth" in result.output
    run_server.assert_not_called()


def test_monitor_read_token_from_environment_enables_read_auth(monkeypatch):
    monkeypatch.setenv("SAGAZ_VISUALIZATION_READ_TOKEN", "read-secret")
    monkeypatch.setenv("SAGAZ_VISUALIZATION_SESSION_SECRET", "signing-secret")
    monkeypatch.setenv("SAGAZ_VISUALIZATION_SESSION_TTL", "600")
    with patch("webbrowser.open"), patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(
            monitor_cmd, ["--host", "0.0.0.0", "--unsafe-expose", "--no-browser"]
        )

    assert result.exit_code == 0, result.output
    assert "Read authentication is on" in result.output
    assert "read-secret" not in result.output
    assert "unauthenticated" not in result.output.lower()
    kwargs = run_server.call_args.kwargs
    auth = kwargs["read_auth"]
    assert auth.read_token == "read-secret"
    assert auth.session_secret == "signing-secret"
    assert auth.session_ttl == 600
    assert auth.secure_cookie is False
    assert kwargs["allow_unauthenticated_reads"] is False


def test_monitor_read_token_option_on_loopback_with_secure_cookie():
    with patch("webbrowser.open"), patch("sagaz.visualization.server.run_server") as run_server:
        result = CliRunner().invoke(
            monitor_cmd, ["--no-browser", "--read-token", "cli-token", "--secure-cookie"]
        )

    assert result.exit_code == 0, result.output
    auth = run_server.call_args.kwargs["read_auth"]
    assert auth.read_token == "cli-token"
    assert auth.secure_cookie is True


def test_monitor_help_documents_read_auth_options():
    result = CliRunner().invoke(cli, ["monitor", "--help"])

    assert result.exit_code == 0
    for option in ("--read-token", "--session-secret", "--session-ttl", "--insecure-no-read-auth"):
        assert option in result.output
