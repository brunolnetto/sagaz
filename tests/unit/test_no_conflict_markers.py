"""No tracked file keeps a merge's conflict markers.

A merge once left ``<<<<<<<`` / ``>>>>>>>`` blocks in the local PostgreSQL
``docker-compose.yaml`` template, which shipped broken: nothing parsed that file.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MARKER = re.compile(rb"^(<<<<<<< |>>>>>>> )", re.M)


def tracked_files() -> list[Path]:
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    out = subprocess.run(  # noqa: S603 - fixed arguments
        [git, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout
    return [ROOT / name for name in out.decode().split("\0") if name]


def test_no_tracked_file_has_conflict_markers():
    found = []
    for path in tracked_files():
        if not path.is_file():
            continue
        data = path.read_bytes()
        if b"\0" in data[:8000]:  # binary
            continue
        if MARKER.search(data):
            found.append(str(path.relative_to(ROOT)))
    assert found == []
