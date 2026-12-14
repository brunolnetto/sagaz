"""The deployment-templates workflow runs a saga through every topology template (#866)."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "deployment-templates.yml"
LOCAL = REPO_ROOT / "sagaz" / "deployment" / "resources" / "local"
CHECKS = REPO_ROOT / "scripts" / "template_e2e"
# The lakehouse runs in its own workflow (lakehouse.yml).
OWN_WORKFLOW = {"lakehouse"}
SETUP_ACTION = "./.github/actions/setup-uv-env"


def _preset_checks() -> set[str]:
    """The presets ``scripts/template_e2e/presets.py`` checks: the keys of its PRESETS."""
    tree = ast.parse((CHECKS / "presets.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.AnnAssign) and ast.unparse(node.target) == "PRESETS":
            assert isinstance(node.value, ast.Dict)
            return {ast.literal_eval(key) for key in node.value.keys if key is not None}
    msg = "presets.py defines no PRESETS"
    raise AssertionError(msg)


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
    presets = _preset_checks()
    for template in templates:
        assert (LOCAL / template / "docker-compose.yaml").is_file(), template
        # Its own script, or presets.py for the presets that run no sagaz service (#877).
        assert (CHECKS / f"{template}.py").is_file() or template in presets, template
    assert not presets & {p.stem for p in CHECKS.glob("*.py")}
    # Every template with an end-to-end check runs in the matrix.
    scripts = {p.stem for p in CHECKS.glob("[!_]*.py")} - {"presets"}
    assert scripts | presets == set(templates)


def test_every_local_compose_runs_in_the_matrix() -> None:
    composes = {p.parent.name for p in LOCAL.glob("*/docker-compose.yaml")}
    assert composes - OWN_WORKFLOW == set(_job()["strategy"]["matrix"]["template"])


def test_the_preset_checks_need_the_broker_extras() -> None:
    setup = next(s for s in _job()["steps"] if s.get("uses") == SETUP_ACTION)
    extras = setup["with"]["extras"].split()
    for extra in ("postgres", "redis", "kafka", "rabbitmq"):
        assert extra in extras, extra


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


def test_actions_are_pinned_to_a_commit() -> None:
    # A commit SHA, with the release it is in as a trailing comment (#892); the shared
    # setup action is local to the repository and has no ref.
    for step in _job()["steps"]:
        if "uses" in step and step["uses"] != SETUP_ACTION:
            _, _, ref = step["uses"].partition("@")
            assert re.fullmatch(r"[0-9a-f]{40}", ref), step["uses"]
