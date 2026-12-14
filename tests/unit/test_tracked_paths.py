"""No two tracked paths differ only in letter case (#780).

On a case-insensitive filesystem (default macOS, Windows) only one of them can exist,
so a checkout shows the other as modified or deleted.
"""

from __future__ import annotations

import shutil
import subprocess
from collections import defaultdict
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_no_tracked_paths_differ_only_in_case():
    git = shutil.which("git")
    if git is None or not (ROOT / ".git").exists():
        pytest.skip("needs a git checkout")
    out = subprocess.run(  # noqa: S603 - fixed arguments
        [git, "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True
    ).stdout
    by_folded: dict[str, list[str]] = defaultdict(list)
    for name in out.decode().split("\0"):
        if name:
            by_folded[name.casefold()].append(name)
    assert [names for names in by_folded.values() if len(names) > 1] == []
