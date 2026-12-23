"""Hygiene of the GitHub Actions workflows (#886, #888, #889, #890, #891, #892, #893, #894, #896)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
GITHUB = ROOT / ".github"
SCRIPTS = GITHUB / "scripts"
WORKFLOWS = GITHUB / "workflows"
ALL = sorted(WORKFLOWS.glob("*.yml"))
ACTIONS = sorted((GITHUB / "actions").glob("*/action.yml"))
SETUP_ACTION = "./.github/actions/setup-uv-env"
# owner/repo[/path]@<commit SHA> # vX.Y.Z
PINNED = re.compile(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40} # v\d+\.\d+\.\d+")
USES = re.compile(r"^\s*(?:- )?uses:\s*(.+?)\s*$", re.MULTILINE)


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


@pytest.mark.parametrize("name", ["lakehouse.yml", "deployment-templates.yml"])
def test_path_filtered_workflows_run_when_the_setup_action_changes(name: str) -> None:
    triggers = _workflow(name)["on"]
    for event in ("push", "pull_request"):
        assert ".github/actions/setup-uv-env/**" in triggers[event]["paths"], event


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
    assert _runs(jobs["security"]).count("bandit -r") == 1
    assert "commitlint" not in jobs


def test_bandit_results_go_to_code_scanning() -> None:
    job = _workflow("quality-gates.yml")["jobs"]["security"]
    assert job["permissions"] == {"contents": "read", "security-events": "write"}
    steps = job["steps"]
    (run,) = [s for s in steps if "bandit -r" in s.get("run", "")]
    assert "-f sarif -o bandit.sarif" in run["run"]
    assert "-ll" in run["run"]
    (upload,) = [
        s for s in steps if s.get("uses", "").startswith("github/codeql-action/upload-sarif@")
    ]
    assert upload["with"] == {"sarif_file": "bandit.sarif", "category": "bandit"}
    assert "!cancelled()" in upload["if"]
    # The upload uses the same release as CodeQL's init and analyze.
    codeql = _workflow("quality-gates.yml")["jobs"]["codeql"]["steps"]
    init = next(s["uses"] for s in codeql if s.get("uses", "").startswith("github/codeql-action/"))
    assert upload["uses"].split("@")[1] == init.split("@")[1]
    # The gate follows the upload and fails on the bandit run's exit code.
    gate = steps[steps.index(upload) + 1]
    assert gate["env"]["BANDIT_STATUS"] == f"${{{{ steps.{run['id']}.outputs.status }}}}"
    assert 'if [ "$BANDIT_STATUS" != "0" ]' in gate["run"]


def test_bandit_has_its_sarif_formatter() -> None:
    pyproject = (GITHUB.parent / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'"bandit\[[^]]*\bsarif\b[^]]*\]', pyproject)
    lock = (GITHUB.parent / "uv.lock").read_text(encoding="utf-8")
    assert 'name = "sarif-om"' in lock


# ─── Scheduled run failures (#893) ────────────────────────────────────────────

WATCHED = {"Tests", "Quality Gates", "Lakehouse", "Deployment templates"}


def test_the_watched_workflows_are_the_scheduled_ones() -> None:
    scheduled = {_load(path)["name"] for path in ALL if "schedule" in _load(path)["on"]}
    watcher = _workflow("scheduled-runs.yml")
    assert set(watcher["on"]["workflow_run"]["workflows"]) == WATCHED == scheduled
    assert watcher["on"]["workflow_run"]["types"] == ["completed"]


def test_the_scheduled_run_tracker_acts_only_on_schedules_with_least_privilege() -> None:
    watcher = _workflow("scheduled-runs.yml")
    assert watcher["permissions"] == {"contents": "read", "issues": "write"}
    (job,) = watcher["jobs"].values()
    assert job["if"] == "github.event.workflow_run.event == 'schedule'"
    assert "permissions" not in job
    script = job["steps"][-1]
    assert script["uses"].startswith("actions/github-script@")
    assert "/.github/scripts/scheduled-run-issue.js" in script["with"]["script"]


def test_tests_run_weekly_on_an_unchanged_main() -> None:
    # Every push to develop and main runs the tests: the schedule only catches drift.
    (schedule,) = _workflow("test-gates.yml")["on"]["schedule"]
    assert schedule["cron"].split()[2:] == ["*", "*", "1"]
    assert "paths" not in _workflow("test-gates.yml")["on"]["push"]


_HARNESS = r"""
const track = require(process.argv[1]);
const [run, open] = JSON.parse(process.argv[2]);
const calls = [];
const github = {
  paginate: async (fn, params) => { calls.push(['list', params]); return open; },
  rest: { issues: {
    listForRepo: 'listForRepo',
    create: async (p) => { calls.push(['create', p]); return { data: { number: 99 } }; },
    createComment: async (p) => { calls.push(['comment', p]); },
    update: async (p) => { calls.push(['update', p]); },
  } },
};
const core = { info: () => {} };
const context = { payload: { workflow_run: run }, repo: { owner: 'o', repo: 'r' } };
track({ github, context, core }).then((outcome) => console.log(JSON.stringify({ outcome, calls })));
"""


def _track(conclusion: str, open_titles: list[str], event: str = "schedule") -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    run = {
        "name": "Tests",
        "event": event,
        "conclusion": conclusion,
        "head_branch": "main",
        "head_sha": "0123456789abcdef",
        "run_number": 7,
        "html_url": "https://github.com/o/r/actions/runs/1",
        "run_started_at": "2026-12-14T02:00:00Z",
    }
    issues = [{"number": n, "title": title} for n, title in enumerate(open_titles, 1)]
    issues.append({"number": 50, "title": "ci: scheduled Tests failed on main", "pull_request": {}})
    out = subprocess.run(
        [node, "-e", _HARNESS, str(SCRIPTS / "scheduled-run-issue.js"), json.dumps([run, issues])],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return json.loads(out.stdout)


TITLE = "ci: scheduled Tests failed on main"


@pytest.mark.parametrize("conclusion", ["failure", "timed_out"])
def test_a_failed_scheduled_run_opens_an_issue(conclusion: str) -> None:
    result = _track(conclusion, ["ci: scheduled Lakehouse failed on main"])
    assert result["outcome"] == "opened"
    (_, listed), (kind, created) = result["calls"]
    assert listed["labels"] == "ci"
    assert listed["state"] == "open"
    assert kind == "create"
    assert created["title"] == TITLE
    assert created["labels"] == ["ci"]
    assert "https://github.com/o/r/actions/runs/1" in created["body"]


def test_a_failed_scheduled_run_comments_on_the_open_issue() -> None:
    result = _track("failure", [TITLE])
    assert result["outcome"] == "commented"
    kind, comment = result["calls"][-1]
    assert kind == "comment"
    assert comment["issue_number"] == 1
    assert "https://github.com/o/r/actions/runs/1" in comment["body"]


def test_a_successful_scheduled_run_closes_the_open_issue() -> None:
    result = _track("success", ["other", TITLE])
    assert result["outcome"] == "closed"
    (_, comment), (_, update) = result["calls"][1:]
    assert comment["issue_number"] == update["issue_number"] == 2
    assert update["state"] == "closed"


@pytest.mark.parametrize(
    ("conclusion", "titles", "event"),
    [
        ("success", [], "schedule"),
        ("cancelled", [TITLE], "schedule"),
        ("failure", [TITLE], "push"),
    ],
)
def test_other_runs_change_nothing(conclusion: str, titles: list[str], event: str) -> None:
    result = _track(conclusion, titles, event)
    assert result["outcome"] == "ignored"
    assert all(kind == "list" for kind, _ in result["calls"])


# ─── Shared setup action (#891) ───────────────────────────────────────────────


def _setup_steps() -> dict[str, dict]:
    """The setup-uv-env step of each job that uses it, keyed ``workflow:job``."""
    return {
        f"{path.name}:{name}": step
        for path in ALL
        for name, job in _load(path)["jobs"].items()
        for step in job.get("steps", [])
        if step.get("uses") == SETUP_ACTION
    }


def test_the_setup_action_pins_uv_and_caches_on_the_lock_file() -> None:
    action = _load(GITHUB / "actions" / "setup-uv-env" / "action.yml")
    assert action["runs"]["using"] == "composite"
    assert set(action["inputs"]) == {"python-version", "groups", "extras", "sync-args"}
    assert action["inputs"]["python-version"]["required"] == "true"
    steps = action["runs"]["steps"]
    python = next(s for s in steps if s.get("uses", "").startswith("actions/setup-python@"))
    assert python["with"]["python-version"] == "${{ inputs.python-version }}"
    uv = next(s for s in steps if s.get("uses", "").startswith("astral-sh/setup-uv@"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", uv["with"]["version"])
    assert uv["with"]["enable-cache"] == "true"
    assert uv["with"]["cache-dependency-glob"] == "uv.lock"
    sync = steps[-1]
    assert "uv sync" in sync["run"]
    # A job's defaults.run.working-directory does not reach the action's steps.
    assert sync["working-directory"] == "${{ github.workspace }}"


def test_no_workflow_sets_up_python_or_uv_itself() -> None:
    for path in ALL:
        for name, job in _load(path)["jobs"].items():
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                assert not uses.startswith(("actions/setup-python@", "astral-sh/setup-uv@")), (
                    f"{path.name}:{name} should use {SETUP_ACTION}"
                )
            assert "uv sync" not in _runs(job), f"{path.name}:{name}"


def test_each_job_syncs_its_python_version_groups_and_extras() -> None:
    expected = {
        "test-gates.yml:unit-tests": (
            "${{ matrix.python-version }}",
            "dev",
            "analytics fluss iceberg gradio schema-registry",
            "",
        ),
        "test-gates.yml:coverage-gate": ("3.14", "dev", "", ""),
        "test-gates.yml:coverage-combined": ("3.14", "dev", "", ""),
        "test-gates.yml:integration-tests": (
            "3.14",
            "dev",
            "integration-tests analytics fluss iceberg schema-registry",
            "",
        ),
        "test-gates.yml:benchmark": ("3.14", "dev", "prometheus", ""),
        "quality-gates.yml:lint": ("3.13", "dev", "", ""),
        "quality-gates.yml:security": ("3.14", "dev", "", ""),
        "quality-gates.yml:complexity": ("3.14", "dev", "", ""),
        "lakehouse.yml:gates": ("3.12", "dev", "analytics fluss iceberg cdc", "--python 3.12"),
        "deployment-templates.yml:template": (
            "3.13",
            "",
            "postgres redis kafka rabbitmq cdc prometheus tracing schema-registry",
            "--python 3.13",
        ),
        "release.yml:build": (
            "3.13",
            "dev",
            "analytics fluss iceberg gradio schema-registry",
            "--locked",
        ),
    }
    actual = {
        job: (
            step["with"]["python-version"],
            step["with"].get("groups", ""),
            step["with"].get("extras", ""),
            step["with"].get("sync-args", ""),
        )
        for job, step in _setup_steps().items()
    }
    assert actual == expected


# ─── Actions pinned to commits (#892) ─────────────────────────────────────────


@pytest.mark.parametrize("path", ALL + ACTIONS, ids=lambda p: f"{p.parent.name}/{p.name}")
def test_every_action_is_pinned_to_a_commit_sha(path: Path) -> None:
    # Read the text, not the YAML: the "# vX.Y.Z" comment is what Dependabot updates.
    refs = USES.findall(path.read_text(encoding="utf-8"))
    assert refs, path
    for ref in refs:
        if ref.startswith("./"):
            continue  # an action of this repository, checked out with it
        assert PINNED.fullmatch(ref), f"{path.name}: {ref}"


def test_dependabot_bumps_the_pinned_actions_on_develop() -> None:
    config = _load(GITHUB / "dependabot.yml")
    (actions,) = [u for u in config["updates"] if u["package-ecosystem"] == "github-actions"]
    assert actions["target-branch"] == "develop"


# ─── Promotion gate (#890) ────────────────────────────────────────────────────

GATED = {
    "test-gates.yml": {
        "unit-tests": "Unit Tests (Python ${{ matrix.python-version }})",
        "coverage-gate": "Coverage Gate (codebase-stats)",
        "coverage-combined": "Coverage (unit + integration)",
        "integration-tests": "Integration Tests",
        "benchmark": "Run Benchmarks",
    },
    "quality-gates.yml": {
        "lint": "Lint & Format (Python 3.13)",
        "security": "Security Checks",
        "codeql": "CodeQL Analysis",
        "complexity": "Code Complexity",
    },
    "lakehouse.yml": {"gates": "Lakehouse release gates (${{ matrix.reader }})"},
    "deployment-templates.yml": {"template": "Template ${{ matrix.template }}"},
}
# Code scanning keeps an analysis per branch, so these still run on the push to main.
SCANNING = {"quality-gates.yml:security", "quality-gates.yml:codeql"}
GATE_SCRIPT = SCRIPTS / "promotion-gate.sh"
# The gate itself, and the aggregate check branch protection requires (#894).
UNGATED = {"gate", "unit-tests-result"}


@pytest.mark.parametrize("name", sorted(GATED))
def test_the_heavy_workflows_start_with_a_promotion_gate(name: str) -> None:
    gate = _workflow(name)["jobs"]["gate"]
    assert gate["name"] == "Promotion gate"
    assert "needs" not in gate
    assert "if" not in gate
    assert gate["permissions"] == {"contents": "read", "actions": "read"}
    assert int(gate["timeout-minutes"]) <= 5
    assert gate["outputs"] == {"skip": "${{ steps.gate.outputs.skip }}"}
    checkout, compare = gate["steps"]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["fetch-depth"] == "2"
    assert compare["id"] == "gate"
    assert compare["run"] == "bash .github/scripts/promotion-gate.sh"
    # A crash of the script leaves skip unset: the jobs run.
    assert compare["continue-on-error"] == "true"
    assert compare["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "PR_HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "PR_HEAD_REPO": "${{ github.event.pull_request.head.repo.full_name }}",
    }
    # The four gate jobs are copies of one another.
    assert gate == _workflow("test-gates.yml")["jobs"]["gate"]


@pytest.mark.parametrize("name", sorted(GATED))
def test_every_heavy_job_waits_for_the_gate_and_keeps_its_name(name: str) -> None:
    jobs = _workflow(name)["jobs"]
    assert {job: jobs[job]["name"] for job in jobs if job not in UNGATED} == GATED[name]
    for job_id in GATED[name]:
        job = jobs[job_id]
        needs = job["needs"] if isinstance(job["needs"], list) else [job["needs"]]
        assert "gate" in needs, job_id
        condition = job["if"]
        # !cancelled(): a failed gate job runs the jobs instead of skipping them.
        assert condition.startswith("${{ !cancelled() && "), job_id
        if f"{name}:{job_id}" in SCANNING:
            assert "(needs.gate.outputs.skip != 'true' || github.event_name == 'push')" in condition
        else:
            assert condition.endswith("needs.gate.outputs.skip != 'true' }}"), job_id
        for upstream in needs:
            if upstream != "gate":
                assert f"needs.{upstream}.result == 'success'" in condition, job_id


def test_the_release_workflow_has_no_gate() -> None:
    assert "gate" not in _workflow("release.yml")["jobs"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def history(tmp_path: Path) -> dict[str, str]:
    """main <- develop promotion merges: one with develop's tree, one after a main hotfix."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "ci@example.com")
    _git(repo, "config", "user.name", "ci")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "develop")
    (repo / "b.txt").write_text("b\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feature")
    develop = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "-m", "promote", "develop")
    same = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "hotfixed", "main~1")
    (repo / "hotfix.txt").write_text("fix\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "hotfix")
    _git(repo, "merge", "-q", "--no-ff", "-m", "promote", "develop")
    differs = _git(repo, "rev-parse", "HEAD")
    return {"repo": str(repo), "develop": develop, "same": same, "differs": differs}


# A stand-in for gh: the run's workflow id, then the URL the --jq filter selects.
_FAKE_GH = """#!/usr/bin/env bash
[[ "$FAKE_GH" == fail ]] && exit 1
case "$2" in
  */actions/runs/*) echo 42 ;;
  */actions/runs\\?*) echo "$FAKE_GH" ;;
esac
"""
_RUN = "https://github.com/o/r/actions/runs/1"


def _gate(history: dict[str, str], head: str, gh: str = _RUN, **env: str) -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash is not installed")
    repo = Path(history["repo"])
    _git(repo, "checkout", "-q", "--detach", history[head])
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "gh"
    fake.write_text(_FAKE_GH)
    fake.chmod(0o755)
    output = repo.parent / "output"
    output.write_text("")
    base = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "FAKE_GH": gh,
        "GITHUB_OUTPUT": str(output),
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "7",
    }
    subprocess.run([bash, str(GATE_SCRIPT)], cwd=repo, env={**base, **env}, check=True, timeout=60)
    return output.read_text()


def _push(ref: str = "refs/heads/main") -> dict[str, str]:
    return {"GITHUB_EVENT_NAME": "push", "GITHUB_REF": ref}


def _pr(history: dict[str, str], head: str = "develop", base: str = "main", **extra: str) -> dict:
    return {
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_HEAD_REF": head,
        "GITHUB_BASE_REF": base,
        "PR_HEAD_SHA": history["develop"],
        "PR_HEAD_REPO": "o/r",
        **extra,
    }


def test_the_gate_skips_a_promotion_pr_whose_tree_passed_on_develop(history) -> None:
    assert _gate(history, "same", **_pr(history)) == "skip=true\n"


def test_the_gate_skips_the_push_to_main_that_merges_a_tested_tree(history) -> None:
    assert _gate(history, "same", **_push()) == "skip=true\n"


@pytest.mark.parametrize(
    ("head", "gh", "case"),
    [
        ("differs", _RUN, "push"),  # a hotfix on main: the trees differ
        ("same", "", "push"),  # no successful push run on develop
        ("same", "fail", "push"),  # the API fails
        ("develop", _RUN, "push"),  # not a merge commit
        ("same", _RUN, "push-develop"),
        ("differs", _RUN, "pr"),
        ("same", "", "pr"),
        ("same", "fail", "pr"),
        ("same", _RUN, "pr-feature"),
        ("same", _RUN, "pr-fork"),
        ("same", _RUN, "pr-unknown-head"),
        ("same", _RUN, "schedule"),
    ],
)
def test_the_gate_fails_closed(history, head: str, gh: str, case: str) -> None:
    env = {
        "push": _push(),
        "push-develop": _push("refs/heads/develop"),
        "pr": _pr(history),
        "pr-feature": _pr(history, head="feat/x", base="develop"),
        "pr-fork": _pr(history, PR_HEAD_REPO="someone/r"),
        "pr-unknown-head": _pr(history, PR_HEAD_SHA="f" * 40),
        "schedule": {"GITHUB_EVENT_NAME": "schedule"},
    }[case]
    assert _gate(history, head, gh, **env) == "skip=false\n"


# ─── Branch protection (#894) ─────────────────────────────────────────────────

PROTECTION_SCRIPT = ROOT / "scripts" / "setup-branch-protection.sh"


def test_one_unit_tests_check_stands_for_the_matrix() -> None:
    """A matrix skipped by the promotion gate may report an unexpanded name."""
    job = _workflow("test-gates.yml")["jobs"]["unit-tests-result"]
    assert job["name"] == "Unit Tests"
    assert job["needs"] == ["gate", "unit-tests"]
    assert job["if"] == "${{ !cancelled() }}"
    assert job["permissions"] == {}
    (step,) = job["steps"]
    assert step["env"] == {
        "RESULT": "${{ needs.unit-tests.result }}",
        "SKIP": "${{ needs.gate.outputs.skip }}",
    }
    assert "exit 1" in step["run"]


def _required_checks() -> set[str]:
    text = PROTECTION_SCRIPT.read_text(encoding="utf-8")
    block = text.split("REQUIRED_CHECKS=(", 1)[1].split(")", 1)[0]
    return set(re.findall(r'"([^"]+)"', block))


def _check_names() -> set[str]:
    names = set()
    for path in ALL:
        for job in _load(path).get("jobs", {}).values():
            names.add(job.get("name", ""))
    return names


def test_every_required_check_is_a_job_that_exists() -> None:
    required = _required_checks()
    assert required, "no required checks parsed"
    assert required <= _check_names(), required - _check_names()


def test_no_required_check_is_a_matrix_or_path_filtered() -> None:
    """A skipped matrix or an untriggered workflow would leave a required check pending."""
    filtered = {"lakehouse.yml", "deployment-templates.yml"}
    filtered_names = {
        job.get("name", "")
        for path in ALL
        if path.name in filtered
        for job in _load(path)["jobs"].values()
    }
    for check in _required_checks():
        assert "${{" not in check, check
        assert check not in filtered_names, check
