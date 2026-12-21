"""Options whose former spellings still work, with a warning, but are not shown in ``--help``.

Every option that takes a data source's URL is named ``--<thing>-url`` and reads a
``SAGAZ_*_URL`` variable (#572). Options renamed for that keep their former spelling as
a hidden alias::

    @click.option("--saga-log-url", "--saga-log", "saga_log", cls=RenamedOption, ...)

The first name is the one ``--help`` shows; the others are accepted and not listed.
Using one prints a warning to stderr naming the new spelling (#691), so scripts that
still use it find out before 3.0 removes it; stdout, which other programs may read, is left alone. The
canonical spelling and the environment variable are silent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from collections.abc import Mapping

    from click.parser import _OptionParser


def _former_dest(name: str | None, spelling: str) -> str:
    """The parser destination of a former spelling, apart from the option's own."""
    return f"{name}\0former\0{spelling}"


class RenamedOption(click.Option):
    """A ``click.Option`` that lists only its first name and warns when another is used.

    The former spellings are registered with the parser under destinations of their
    own, so the option can tell which spelling the command line used.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.is_flag or self.multiple or self.count:
            msg = f"RenamedOption takes a single value, not a flag or a list: {self.opts}"
            raise TypeError(msg)

    @property
    def former_spellings(self) -> list[str]:
        """The accepted names other than the one ``--help`` shows."""
        return self.opts[1:]

    def get_help_record(self, ctx: click.Context) -> tuple[str, str] | None:
        shown, self.opts = self.opts, self.opts[:1]
        try:
            return super().get_help_record(ctx)
        finally:
            self.opts = shown

    def add_to_parser(self, parser: _OptionParser, ctx: click.Context) -> None:
        every, self.opts = self.opts, self.opts[:1]
        try:
            super().add_to_parser(parser, ctx)
        finally:
            self.opts = every
        for spelling in self.former_spellings:
            parser.add_option(
                obj=self, opts=[spelling], dest=_former_dest(self.name, spelling), nargs=self.nargs
            )

    def handle_parse_result(
        self, ctx: click.Context, opts: Mapping[str, Any], args: list[str]
    ) -> tuple[Any, list[str]]:
        values = dict(opts)
        for spelling in self.former_spellings:
            dest = _former_dest(self.name, spelling)
            if dest not in values:
                continue
            given = values.pop(dest)
            if self.name is not None:
                values.setdefault(self.name, given)  # the new spelling wins if both are given
            if not ctx.resilient_parsing:
                click.echo(
                    f"Warning: {spelling} is a former spelling of {self.opts[0]}, "
                    f"removed in 3.0; use {self.opts[0]} instead.",
                    err=True,
                )
        return super().handle_parse_result(ctx, values, args)
