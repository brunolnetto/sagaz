"""``sagaz choreography map``: the map of a choreography across services (#754).

Reads the manifests and observed edges the engines and trackers published to the saga
storage given by ``--storage-url`` (a ``StorageManifestRegistry``), and the declared
view from ``--definition`` (a JSON file of ``Choreography.to_dict()``, or
``module:attribute``), else from the definitions the engines published.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import click

if TYPE_CHECKING:
    from datetime import datetime

    from sagaz.choreography.map import ChoreographyMap, MapView
    from sagaz.choreography.protocol import Choreography


def load_definition(spec: str) -> Choreography:
    """The ``Choreography`` *spec* names: a JSON file, or ``module:attribute``."""
    from sagaz.choreography.protocol import Choreography

    path = Path(spec)
    if path.suffix == ".json" or path.is_file():
        return Choreography.from_dict(json.loads(path.read_text(encoding="utf-8")))
    if ":" not in spec:
        msg = f"--definition {spec!r}: give a .json file or module:attribute"
        raise click.BadParameter(msg)
    module, attribute = spec.split(":", 1)
    value = getattr(importlib.import_module(module), attribute, None)
    if not isinstance(value, Choreography):
        msg = f"--definition {spec!r} is not a Choreography"
        raise click.BadParameter(msg)
    return value


async def _load(storage_url: str, name: str, declared: Choreography | None) -> ChoreographyMap:
    from sagaz.choreography.map import load_map
    from sagaz.choreography.registry import StorageManifestRegistry
    from sagaz.core.storage import create_storage_manager

    async with create_storage_manager(url=storage_url) as manager:
        registry = StorageManifestRegistry(manager.saga)
        return await load_map(registry, name, declared)


def _text(found: ChoreographyMap, views: list[str]) -> list[str]:
    now = found.generated_at
    head = f"Choreography {found.name}"
    if found.definition is not None:
        head += f" (declared {found.definition.version}, {found.definition.digest[:19]})"
    lines = [head]
    for name in views:
        view = found.view(name)
        if view is None:
            lines.append(f"  {name}: none")
            continue
        lines.append(f"  {name}: {len(view.nodes)} participant(s)")
        lines += _nodes(view, now)
    cycles = found.cycles()
    for name, findings in cycles.items():
        lines += [f"  cycle ({name}): {f.message}" for f in findings]
    drift = found.drift()
    lines.append(f"  drift: {len(drift) or 'none'}")
    lines += [f"    {finding}" for finding in drift]
    return lines


def _nodes(view: MapView, now: datetime) -> list[str]:
    lines = []
    for participant, node in sorted(view.nodes.items()):
        handled = ", ".join(
            f"{k} -> {'?' if v is None else ','.join(sorted(v)) or '(end)'}"
            for k, v in sorted(node.handles.items())
        )
        entries = f" begins {','.join(sorted(node.emits))};" if node.emits else ""
        lines.append(f"    {participant}:{entries} {handled or '-'}")
        for m in node.instances:
            lines.append(
                f"      {m.service}/{m.instance} definition {m.definition_version}"
                f" sagaz {m.sagaz_version}, beat {m.age(now):.0f}s ago"
            )
    return lines


@click.command("map")
@click.argument("name")
@click.option(
    "--storage-url",
    envvar="SAGAZ_STORAGE_URL",
    metavar="URL",
    required=True,
    help="Saga storage holding the manifests (env: SAGAZ_STORAGE_URL).",
)
@click.option(
    "--definition",
    metavar="FILE|MODULE:ATTR",
    help="The declared Choreography (default: the newest one the engines published).",
)
@click.option(
    "--view",
    "views",
    type=click.Choice(["declared", "registered", "observed"]),
    multiple=True,
    help="Views to show (repeatable; default: all).",
)
@click.option(
    "--format",
    "output",
    type=click.Choice(["text", "json", "mermaid"]),
    default="text",
    show_default=True,
)
def map_cmd(
    name: str, storage_url: str, definition: str | None, views: tuple[str, ...], output: str
) -> None:
    """Show the map of choreography NAME: its declared, registered and observed views,
    with each instance's freshness, the cycles across services and the drift."""
    from sagaz.choreography.map import VIEWS

    declared = None if definition is None else load_definition(definition)
    found = asyncio.run(_load(storage_url, name, declared))
    shown = list(views) or list(VIEWS)
    if output == "json":
        data: dict[str, Any] = found.to_dict()
        data["views"] = {k: v for k, v in data["views"].items() if k in shown}
        click.echo(json.dumps(data, indent=2, sort_keys=True))
    elif output == "mermaid":
        for view_name in shown:
            view = found.view(view_name)
            if view is not None:
                click.echo(f"%% {found.name}: {view_name}")
                click.echo(view.to_mermaid())
    else:
        click.echo("\n".join(_text(found, shown)))
