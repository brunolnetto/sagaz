"""Data-source options are named ``--<thing>-url`` (#572); the former spellings are gone (#691)."""

from __future__ import annotations

import click
import pytest
from click.testing import CliRunner

from sagaz.cli.app import cli

REMOVED = [
    (("analytics", "export"), "--saga-log-url", "--saga-log"),
    (("choreography", "status"), "--saga-log-url", "--saga-log"),
    (("choreography", "list"), "--saga-log-url", "--saga-log"),
    (("monitor",), "--saga-log-url", "--saga-log"),
    (("event-log",), "--event-store-url", "--store-url"),
    (("saga", "list"), "--saga-log-url", "--saga-log"),
]


def command_at(path: tuple[str, ...]) -> click.Command:
    command: click.Command = cli
    for name in path:
        assert isinstance(command, click.Group)
        found = command.get_command(click.Context(command), name)
        assert found is not None, name
        command = found
    return command


@pytest.mark.parametrize(("path", "new", "old"), REMOVED)
def test_only_the_url_spelling_is_accepted(path, new, old):
    names = {name for param in command_at(path).params for name in param.opts}
    assert new in names
    assert old not in names

    result = CliRunner().invoke(cli, [*path, old, "sqlite:///never-opened.db"])
    assert result.exit_code == 2
    assert f"No such option: {old}" in result.output
