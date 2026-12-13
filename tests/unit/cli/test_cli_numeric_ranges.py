"""Numeric CLI options refuse values outside their range before doing anything (#732)."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli

#: (command, option, a value it must refuse). Each command gets the arguments it needs
#: to reach option parsing; a refused value stops it with a usage error (exit code 2).
REFUSED = [
    (["analytics", "export", "memory://"], "--poll-interval", "0"),
    (["analytics", "export", "memory://"], "--metrics-port", "0"),
    (["analytics", "export", "memory://"], "--metrics-port", "70000"),
    (["analytics", "metrics"], "--days", "0"),
    (["analytics", "metrics"], "--refresh", "-1"),
    (["analytics", "metrics"], "--port", "-1"),
    (["choreography", "status", "t-1"], "--stall-after", "-10"),
    (["dlq", "list"], "--limit", "0"),
    (["migrate", "run"], "--batch-size", "0"),
    (["region", "list"], "--listen", "-3"),  # 0: do not wait for heartbeats
    (["replay", "list-changes", "s-1"], "--limit", "-1"),
]


@pytest.mark.parametrize(("command", "option", "value"), REFUSED)
def test_an_out_of_range_value_is_a_usage_error(command, option, value):
    result = CliRunner().invoke(cli, [*command, option, value])
    assert result.exit_code == 2, result.output
    assert option in result.output
    assert "range" in result.output.lower()
