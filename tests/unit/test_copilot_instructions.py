"""Every repository path that .github/copilot-instructions.md names exists (#781)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INSTRUCTIONS = ROOT / ".github" / "copilot-instructions.md"
PATH = re.compile(r"`((?:sagaz|docs|tests|scripts|\.github)/[^`\s]*|[\w.-]+\.(?:cjs|json|toml))`")


def test_every_named_path_exists():
    text = INSTRUCTIONS.read_text()
    named = {match.group(1) for match in PATH.finditer(text)}
    assert named, "the instructions name no path"
    assert sorted(p for p in named if not (ROOT / p).exists()) == []


def test_every_make_target_exists():
    targets = set(re.findall(r"^([a-z][\w-]*):", (ROOT / "Makefile").read_text(), re.M))
    named = set(re.findall(r"`make ([\w-]+)`", INSTRUCTIONS.read_text()))
    assert named
    assert sorted(named - targets) == []
