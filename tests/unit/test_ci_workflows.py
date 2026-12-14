"""Hygiene of the GitHub Actions workflows (#886, #888, #889)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
ALL = sorted(WORKFLOWS.glob("*.yml"))


def _load(path: Path) -> dict:
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _workflow(name: str) -> dict:
    return _load(WORKFLOWS / name)


def _pr_triggered() -> list[Path]:
    return [path for path in ALL if "pull_request" in _load(path)["on"]]


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []))


def test_the_pr_triggered_workflows_are_the_expected_ones() -> None:
    assert {path.name for path in _pr_triggered()} == {
        "deployment-templates.yml",
        "gitflow-compliance.yml",
        "lakehouse.yml",
        "maintenance.yml",
        "quality-gates.yml",
        "test-gates.yml",
    }


@pytest.mark.parametrize("path", _pr_triggered(), ids=lambda p: p.name)
def test_a_new_push_cancels_the_previous_pr_run(path: Path) -> None:
    concurrency = _load(path)["concurrency"]
    # One group per pull request; any other event gets a group of its own, so pushes,
    # schedules and issue events are never queued behind or cancelled by another run.
    assert "github.event.pull_request.number" in concurrency["group"]
    assert "github.run_id" in concurrency["group"]
    assert concurrency["group"].startswith("${{ github.workflow }}-")
    assert concurrency["cancel-in-progress"] == "${{ github.event_name == 'pull_request' }}"


@pytest.mark.parametrize("path", _pr_triggered(), ids=lambda p: p.name)
def test_pr_triggered_workflows_declare_top_level_permissions(path: Path) -> None:
    permissions = _load(path)["permissions"]
    assert permissions["contents"] == "read"
    if path.name != "maintenance.yml":  # the labeler writes labels on PRs and issues
        assert permissions == {"contents": "read"}


@pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
def test_every_job_has_a_timeout(path: Path) -> None:
    for name, job in _load(path)["jobs"].items():
        assert int(job["timeout-minutes"]) > 0, f"{path.name}:{name}"


@pytest.mark.parametrize("path", ALL, ids=lambda p: p.name)
def test_python_step_names_match_the_installed_version(path: Path) -> None:
    for job in _load(path)["jobs"].values():
        for step in job.get("steps", []):
            named = re.fullmatch(r"Set up Python (\d+\.\d+)", step.get("name", ""))
            if named:
                assert step["with"]["python-version"] == named.group(1), step["name"]


def test_lakehouse_runs_on_push_only_when_its_paths_change() -> None:
    triggers = _workflow("lakehouse.yml")["on"]
    assert triggers["push"]["paths"] == triggers["pull_request"]["paths"]
    assert triggers["schedule"][0]["cron"]


def test_the_benchmark_reads_a_dispatch_input_of_its_own_workflow() -> None:
    workflow = _workflow("test-gates.yml")
    assert "config" in workflow["on"]["workflow_dispatch"]["inputs"]
    conditions = [step.get("if", "") for step in workflow["jobs"]["benchmark"]["steps"]]
    assert any("inputs.config == 'production'" in c for c in conditions)
    assert "inputs" not in (_workflow("quality-gates.yml")["on"]["workflow_dispatch"] or {})


def test_the_integration_tests_use_the_runner_docker() -> None:
    assert "services" not in _workflow("test-gates.yml")["jobs"]["integration-tests"]


def test_commitlint_runs_in_one_job() -> None:
    jobs = [
        f"{path.name}:{name}"
        for path in ALL
        for name, job in _load(path)["jobs"].items()
        if "commitlint" in _runs(job)
    ]
    assert jobs == ["gitflow-compliance.yml:pr-commitlint"]
    job = _workflow("gitflow-compliance.yml")["jobs"]["pr-commitlint"]
    assert job["name"] == "Validate Commit Messages"
    assert '--to "$HEAD_SHA"' in _runs(job)
    assert "empty commit" in _runs(job).lower()


def test_the_branch_checks_share_one_job() -> None:
    jobs = _workflow("gitflow-compliance.yml")["jobs"]
    assert "pr-branch-flow" not in jobs
    job = jobs["pr-branch-name"]
    assert job["name"] == "Validate Branch Name"
    commands = _runs(job)
    # The flow check (develop -> main promotion) and the strict name pattern.
    assert '"$HEAD" == "develop" && "$BASE" == "main"' in commands
    assert "[a-z0-9][a-z0-9-]*$" in commands
    # The branch name reaches the script through the environment, not interpolation.
    assert "github.head_ref" not in commands


def test_the_type_labelers_share_one_job() -> None:
    jobs = _workflow("maintenance.yml")["jobs"]
    assert set(jobs) == {"label-pr-and-issues", "label-dependencies"}
    script = jobs["label-pr-and-issues"]["steps"][-1]["with"]["script"]
    assert "BRANCH_LABEL_MAP" in script
    assert "TYPE_LABEL_MAP" in script


def test_lint_runs_once_and_bandit_runs_once() -> None:
    jobs = _workflow("quality-gates.yml")["jobs"]
    assert "strategy" not in jobs["lint"]
    lint = _runs(jobs["lint"])
    for check in ("ruff check", "ruff format --check", "mypy", "check_doc_links.py"):
        assert check in lint, check
    assert _runs(jobs["security"]).count("bandit ") == 1
    assert "commitlint" not in jobs
