"""Environment variables the operations and infrastructure docs tell a reader to set (#956).

Three places on those pages give a process a variable:

- a YAML block's ``env:`` / ``extraEnv:`` lists (``- name: X``) and Compose ``environment:``;
- a ``KEY=value`` in a shell block (``export KEY=...``, ``KEY=... cmd``, ``-e KEY=...``);
- a line of prose or a table row that names the chart's ``extraEnv``: each backticked
  variable on it.

Static: the pages are read as text, no imports of sagaz.
"""

from __future__ import annotations

import re
import textwrap
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from tests.unit.consistency._inventory import ROOT

DOC_DIRS = (ROOT / "docs" / "infrastructure", ROOT / "docs" / "operations")
SHELL_LANGS = {"bash", "sh", "shell", "console", "env", "dotenv", "text", ""}
YAML_LANGS = {"yaml", "yml"}

_FENCE = re.compile(r"^([ \t]*)```(\w*)[^\n]*\n(.*?)^[ \t]*```", re.MULTILINE | re.DOTALL)
_NAME = r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+"
_SHELL_ASSIGN = re.compile(rf"(?:^|[\s;(])(?:export\s+)?({_NAME})=")
_LIST_NAME = re.compile(rf"^\s*-\s*name:\s*[\"']?({_NAME})[\"']?\s*$", re.MULTILINE)
_BACKTICKED = re.compile(rf"`({_NAME})`")


@dataclass(frozen=True)
class DocEnvVar:
    name: str
    page: str  # relative to the repository root
    where: str  # "yaml", "shell" or "prose"


def doc_pages() -> list[Path]:
    return sorted(path for directory in DOC_DIRS for path in directory.rglob("*.md"))


def _yaml_names(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("env", "extraEnv") and isinstance(value, list):
                yield from (str(e["name"]) for e in value if isinstance(e, dict) and "name" in e)
            elif key == "environment" and isinstance(value, dict):
                yield from (str(k) for k in value)
            elif key == "environment" and isinstance(value, list):
                yield from (str(e).split("=", 1)[0] for e in value)
            yield from _yaml_names(value)
    elif isinstance(node, list):
        for value in node:
            yield from _yaml_names(value)


def yaml_block_names(block: str) -> set[str]:
    """``env``/``extraEnv`` names and Compose ``environment`` keys; ``- name: X`` lines
    when the block is an excerpt that does not parse."""
    try:
        documents = list(yaml.safe_load_all(block))
    except yaml.YAMLError:
        return set(_LIST_NAME.findall(block))
    return {name for name in _yaml_names(documents) if re.fullmatch(_NAME, name)}


def shell_block_names(block: str) -> set[str]:
    names: set[str] = set()
    for line in block.splitlines():
        line = line.split(" #", 1)[0].removeprefix("$ ")
        names.update(_SHELL_ASSIGN.findall(line))
    return names


def prose_names(text: str) -> set[str]:
    """Backticked variables on the lines, outside code blocks, that name ``extraEnv``."""
    prose = _FENCE.sub("", text)
    return {
        name
        for line in prose.splitlines()
        if "extraEnv" in line
        for name in _BACKTICKED.findall(line)
    }


def documented_doc_env_vars() -> list[DocEnvVar]:
    found: set[DocEnvVar] = set()
    for path in doc_pages():
        text = path.read_text(encoding="utf-8")
        page = path.relative_to(ROOT).as_posix()
        for indent, lang, body in _FENCE.findall(text):
            block = textwrap.dedent(body) if indent else body
            if lang in YAML_LANGS:
                found.update(DocEnvVar(n, page, "yaml") for n in yaml_block_names(block))
            elif lang in SHELL_LANGS:
                found.update(DocEnvVar(n, page, "shell") for n in shell_block_names(block))
        found.update(DocEnvVar(n, page, "prose") for n in prose_names(text))
    return sorted(found, key=lambda v: (v.page, v.name))
