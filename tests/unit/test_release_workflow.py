"""The release workflow publishes on a version tag, as trouchet/eule does."""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOW_PATH = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release.yml"


def _workflow() -> dict:
    return yaml.load(WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def test_release_workflow_keeps_trusted_publisher_filename() -> None:
    assert WORKFLOW_PATH.is_file()
    assert not WORKFLOW_PATH.with_suffix(".yaml").exists()


def test_only_a_version_tag_triggers_a_release() -> None:
    triggers = _workflow()["on"]
    assert set(triggers) == {"push"}
    assert triggers["push"] == {"tags": ["v*.*.*"]}


def test_the_tag_must_match_the_version_main_and_the_changelog() -> None:
    commands = _runs(_workflow()["jobs"]["verify"])
    assert "pyproject.toml" in commands
    assert "merge-base --is-ancestor" in commands
    assert "origin/main" in commands
    assert "docs/development/changelog.md" in commands


def test_publishing_waits_for_the_tests_and_the_build() -> None:
    jobs = _workflow()["jobs"]
    assert jobs["build"]["needs"] == "verify"
    assert set(jobs["publish"]["needs"]) == {"verify", "build"}
    assert "publish" in jobs["github-release"]["needs"]
    build = _runs(jobs["build"])
    assert "pytest" in build
    assert "scripts/check_dist.py" in build


def test_only_the_publish_job_can_mint_a_pypi_token() -> None:
    jobs = _workflow()["jobs"]
    for name, job in jobs.items():
        token = job.get("permissions", {}).get("id-token")
        assert (token == "write") == (name == "publish"), name
    # The PyPI trusted publisher was set up for this file with no environment.
    assert "environment" not in jobs["publish"]
    assert _workflow()["permissions"] == {"contents": "read"}


def test_the_github_release_is_made_from_the_pushed_tag() -> None:
    commands = _runs(_workflow()["jobs"]["github-release"])
    assert "--verify-tag" in commands
    assert "git push" not in commands
