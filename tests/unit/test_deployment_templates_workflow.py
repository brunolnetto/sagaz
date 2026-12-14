"""The deployment-templates workflow runs a saga through every topology template (#866)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "deployment-templates.yml"
LOCAL = REPO_ROOT / "sagaz" / "deployment" / "resources" / "local"


def _workflow() -> dict:
    return yaml.load(WORKFLOW_PATH.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _job() -> dict:
    return _workflow()["jobs"]["template"]


def test_runs_on_template_changes_weekly_and_on_demand() -> None:
    triggers = _workflow()["on"]
    for event in ("pull_request", "push"):
        paths = triggers[event]["paths"]
        assert "sagaz/deployment/**" in paths
        assert "sagaz/cli/_deploy_*" in paths
        assert ".github/workflows/deployment-templates.yml" in paths
    assert triggers["schedule"][0]["cron"]
    assert "workflow_dispatch" in triggers


def test_one_job_per_template_and_each_has_a_check() -> None:
    strategy = _job()["strategy"]
    assert strategy["fail-fast"] == "false"
    templates = strategy["matrix"]["template"]
    assert len(templates) == len(set(templates))
    for template in templates:
        assert (LOCAL / template / "docker-compose.yaml").is_file(), template
        assert (REPO_ROOT / "scripts" / "template_e2e" / f"{template}.py").is_file(), template
    # Every template with an end-to-end check runs in the matrix.
    scripts = {p.stem for p in (REPO_ROOT / "scripts" / "template_e2e").glob("[!_]*.py")}
    assert scripts == set(templates)


def test_brings_the_stack_up_runs_the_check_and_tears_it_down() -> None:
    steps = _job()["steps"]
    commands = [step.get("run", "") for step in steps]
    up = next(i for i, c in enumerate(commands) if "docker compose up" in c)
    check = next(i for i, c in enumerate(commands) if "scripts/template_e2e/" in c)
    down = next(i for i, c in enumerate(commands) if "docker compose down -v" in c)
    assert "-d" in commands[up].split()
    assert "--wait" in commands[up].split()
    assert up < check < down
    assert steps[down]["if"] == "always()"
    # The images run this commit's sagaz, not the release on PyPI.
    assert "archive/" in _job()["env"]["SAGAZ_SOURCE"]


def test_actions_are_pinned_to_a_version() -> None:
    for step in _job()["steps"]:
        if "uses" in step:
            _, _, version = step["uses"].partition("@")
            assert version.startswith("v"), step["uses"]
