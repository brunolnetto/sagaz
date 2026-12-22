"""Data-source options are named ``--<thing>-url``; former spellings still work (#572).

A former spelling prints a warning to stderr naming the new one (#691).
"""

from __future__ import annotations

import click
import pytest
from click.testing import CliRunner

from sagaz.cli._url_option import RenamedOption
from sagaz.cli.app import cli

RENAMED = [
    (("analytics", "export"), "--saga-log-url", "--saga-log"),
    (("choreography", "status"), "--saga-log-url", "--saga-log"),
    (("choreography", "list"), "--saga-log-url", "--saga-log"),
    (("monitor",), "--saga-log-url", "--saga-log"),
    (("event-log",), "--event-store-url", "--store-url"),
    (("saga", "list"), "--saga-log-url", "--saga-log"),
]
URL = "sqlite:///never-opened.db"


def command_at(path: tuple[str, ...]) -> click.Command:
    command: click.Command = cli
    for name in path:
        assert isinstance(command, click.Group)
        found = command.get_command(click.Context(command), name)
        assert found is not None, name
        command = found
    return command


def parse(path: tuple[str, ...], args: list[str]) -> None:
    """Parse ``args`` for the command at ``path``, without running it."""
    command = command_at(path)
    try:
        command.make_context(path[-1], args)
    except click.UsageError:
        pass  # a required parameter the test does not give, checked after the URL


def test_every_renamed_option_is_listed():
    def renamed(command: click.Command, path: tuple[str, ...]):
        if isinstance(command, click.Group):
            for name in command.list_commands(click.Context(command)):
                found = command.get_command(click.Context(command), name)
                assert found is not None
                yield from renamed(found, (*path, name))
        for param in command.params:
            if isinstance(param, RenamedOption):
                yield (path, param.opts[0], param.opts[1])

    assert sorted(renamed(cli, ())) == sorted(RENAMED)


@pytest.mark.parametrize(("path", "new", "old"), RENAMED)
def test_help_shows_only_the_new_name(path, new, old):
    result = CliRunner().invoke(cli, [*path, "--help"])
    assert result.exit_code == 0, result.output
    assert new in result.output
    assert f"{old} " not in result.output
    assert f"{old}," not in result.output


@pytest.mark.parametrize(("path", "new", "old"), RENAMED)
def test_both_names_set_the_same_option(path, new, old):
    (option,) = [p for p in command_at(path).params if new in getattr(p, "opts", [])]
    assert old in option.opts


@pytest.mark.parametrize(("path", "new", "old"), RENAMED)
def test_the_former_name_warns_on_stderr(path, new, old, capsys):
    parse(path, [old, URL])
    out, err = capsys.readouterr()
    assert (
        f"Warning: {old} is a former spelling of {new}, removed in 3.0; use {new} instead." in err
    )
    assert out == ""


@pytest.mark.parametrize(("path", "new", "old"), RENAMED)
def test_the_new_name_is_silent(path, new, old, capsys):
    parse(path, [new, URL])
    assert "Warning" not in capsys.readouterr().err


@click.command()
@click.option("--thing-url", "--thing", "thing", cls=RenamedOption, envvar="SAGAZ_THING_URL")
def show(thing):
    click.echo(f"thing={thing}")


@pytest.mark.parametrize(
    ("args", "env", "shown", "warned"),
    [
        (["--thing", "a"], {}, "thing=a", True),
        (["--thing-url", "a"], {}, "thing=a", False),
        (["--thing", "old", "--thing-url", "new"], {}, "thing=new", True),
        (["--thing-url", "new", "--thing", "old"], {}, "thing=new", True),
        ([], {"SAGAZ_THING_URL": "from-env"}, "thing=from-env", False),
        ([], {}, "thing=None", False),
    ],
)
def test_the_value_whichever_spelling_gives_it(args, env, shown, warned):
    result = CliRunner().invoke(show, args, env=env)
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == shown
    assert ("Warning: --thing is a former spelling" in result.stderr) is warned


def test_shell_completion_does_not_warn(capsys):
    show.make_context("show", ["--thing", "a"], resilient_parsing=True)
    assert capsys.readouterr().err == ""


def test_flags_cannot_be_renamed():
    with pytest.raises(TypeError, match="single value"):
        RenamedOption(["--quiet-mode", "--quiet"], is_flag=True)
