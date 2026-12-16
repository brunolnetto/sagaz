"""The husky git hooks block what they report (#940).

Husky 9 runs each hook with ``sh -e``. The pre-push hook used to check commit messages
in a ``while`` loop fed by a pipe: the loop ran in a subshell, so its ``exit 1`` left
only the subshell and the push went ahead after printing the error.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / ".husky"
SHELL = shutil.which("sh")

pytestmark = pytest.mark.skipif(
    SHELL is None or shutil.which("git") is None, reason="needs sh and git"
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "fix/hook-check")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "test")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "chore(tests): first commit")
    return tmp_path


def _pre_push(repo: Path, *shell_flags: str) -> subprocess.CompletedProcess[str]:
    assert SHELL is not None
    return subprocess.run(
        [SHELL, *shell_flags, str(HOOKS / "pre-push"), "origin", "git@example.com:x.git"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("flags", [(), ("-e",)], ids=["sh", "sh -e"])
def test_pre_push_blocks_an_empty_commit_message(repo: Path, flags: tuple[str, ...]):
    _git(repo, "commit", "-q", "--allow-empty", "--allow-empty-message", "-m", "")

    result = _pre_push(repo, *flags)

    assert result.returncode != 0, result.stdout + result.stderr
    assert "EMPTY COMMIT MESSAGE" in result.stdout


@pytest.mark.parametrize("flags", [(), ("-e",)], ids=["sh", "sh -e"])
def test_pre_push_passes_commits_with_messages(repo: Path, flags: tuple[str, ...]):
    _git(repo, "commit", "-q", "--allow-empty", "-m", "fix(tests): second commit")

    result = _pre_push(repo, *flags)

    assert result.returncode == 0, result.stdout + result.stderr


def test_pre_push_blocks_a_bad_branch_name(repo: Path):
    _git(repo, "checkout", "-q", "-b", "Bad_Branch")

    assert _pre_push(repo).returncode != 0


@pytest.mark.parametrize("hook", sorted(p.name for p in HOOKS.iterdir() if p.is_file()))
def test_hooks_do_not_exit_from_a_piped_loop(hook: str):
    """``... | while ...; do ... exit 1; done`` cannot stop the hook."""
    text = (HOOKS / hook).read_text(encoding="utf-8")
    assert "| while" not in text, f".husky/{hook} exits from a piped loop (a subshell)"
