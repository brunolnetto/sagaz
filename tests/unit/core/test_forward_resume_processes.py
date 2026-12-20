"""A forward resume survives real process restarts (#718).

docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve". Each phase of
a saga's life is its own Python process (``forward_resume_process``), on durable stores:
the saga stops, an operator resumes it, the process is killed (``os._exit``, nothing
flushed or closed) at a chosen point, and a new process picks the run up with
``Saga.continue_resumed``. Every step appends to a journal before it may be killed, so the
tests count the effects that happened. On the classic saga storage and the unified saga
log, on SQLite here and on PostgreSQL in ``test_forward_resume_restart_postgresql``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.unit.core.forward_resume_process import CRASHED

ROOT = Path(__file__).resolve().parents[3]
PRE_STOP = ["reserve", "charge", "pack", "ship"]  # the first run: ship fails, saga stops


@dataclass
class Saga:
    """One saga's processes: each call is a new interpreter on the same stores."""

    layout: str
    url: str
    journal: Path
    keyed: bool = False
    saga_id: str = ""
    order: str = ""

    def __post_init__(self) -> None:
        self.saga_id = f"o-{uuid4().hex[:8]}"
        self.order = uuid4().hex[:8]  # the key ship-{order} is this saga's alone

    def process(self, command: str, *options: str) -> subprocess.Popen[str]:
        argv = [command, self.saga_id, self.order, "--layout", self.layout, "--url", self.url]
        argv += ["--journal", str(self.journal), *options]
        if self.keyed:
            argv.append("--keyed")
        return subprocess.Popen(  # noqa: S603 - our own interpreter and module
            [sys.executable, "-m", "tests.unit.core.forward_resume_process", *argv],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    def run(self, command: str, *options: str) -> dict[str, Any]:
        """Run *command* in a new process; its outcome, or ``crashed``."""
        return outcome(self.process(command, *options))

    def calls(self) -> list[str]:
        return self.journal.read_text().split() if self.journal.exists() else []

    def status(self) -> str:
        return str(self.run("status")["status"])


def outcome(process: subprocess.Popen[str]) -> dict[str, Any]:
    out, err = process.communicate(timeout=120)
    if process.returncode == CRASHED:
        return {"outcome": "crashed"}
    assert process.returncode == 0, err
    return dict(json.loads(out.strip().splitlines()[-1]))


@pytest.fixture(params=["classic", "unified"])
def stores(request, tmp_path) -> Callable[..., Saga]:
    """A factory of sagas on the layout's SQLite files."""

    def saga(*, keyed: bool = False) -> Saga:
        url = str(tmp_path / f"{request.param}-{uuid4().hex[:6]}")
        return Saga(request.param, url, tmp_path / f"{uuid4().hex}.journal", keyed=keyed)

    return saga


def stopped(stores: Callable[..., Saga], **kwargs: Any) -> Saga:
    saga = stores(**kwargs)
    assert saga.run("stop") == {
        "outcome": "failed",
        "status": "forward_recovery",
        "cause": "RuntimeError",
    }
    assert saga.calls() == PRE_STOP
    return saga


class TestCrashAfterTheDecision:
    """The process dies after ``SagaResumed`` (the classic record ``executing``)."""

    def test_before_the_first_step_a_restart_runs_each_pending_step_once(self, stores):
        saga = stopped(stores)
        assert saga.run("resume", "--crash", "before-first-step")["outcome"] == "crashed"
        assert saga.status() == "executing"  # out of forward_recovery: decided
        assert saga.calls() == PRE_STOP  # nothing ran

        done = saga.run("continue")

        assert done["outcome"] == "ok"
        assert saga.calls() == [*PRE_STOP, "ship", "notify"]  # completed steps never again
        assert done["context"]["charged"] is True  # their stored results
        assert saga.status() == "completed"

    def test_a_second_resume_is_refused_and_runs_nothing(self, stores):
        saga = stopped(stores)
        saga.run("resume", "--crash", "before-first-step")

        refused = saga.run("resume", "--by", "someone-else")

        assert refused["error"] == "NotAwaitingRecoveryError"
        assert saga.calls() == PRE_STOP
        assert saga.run("continue")["outcome"] == "ok"
        assert saga.run("resume")["error"] == "NotAwaitingRecoveryError"  # it completed
        assert saga.calls() == [*PRE_STOP, "ship", "notify"]

    def test_the_context_given_with_the_decision_survives_the_restart(self, stores):
        saga = stopped(stores)
        saga.run("resume", "--context", '{"carrier": "backup"}', "--crash", "before-first-step")

        done = saga.run("continue")

        assert done["context"]["carrier_used"] == "backup"

    def test_a_skip_given_with_the_decision_survives_the_restart(self, stores):
        saga = stopped(stores)
        saga.run("resume", "--skip", "ship", "--crash", "before-first-step")

        assert saga.run("continue")["outcome"] == "ok"

        assert saga.calls() == [*PRE_STOP, "notify"]  # ship stays skipped


class TestCrashDuringAStep:
    def test_a_step_without_a_key_runs_again(self, stores):
        """At least once: its effect happened, its result was not recorded."""
        saga = stopped(stores)
        assert saga.run("resume", "--crash", "in:ship")["outcome"] == "crashed"

        assert saga.run("continue")["outcome"] == "ok"

        assert saga.calls() == [*PRE_STOP, "ship", "ship", "notify"]

    def test_a_step_completed_before_the_crash_does_not_run_again(self, stores):
        saga = stopped(stores)
        saga.run("resume", "--crash", "in:notify")

        assert saga.run("continue")["outcome"] == "ok"

        assert saga.calls() == [*PRE_STOP, "ship", "notify", "notify"]  # ship once

    def test_repeated_crashes_each_restart_goes_on(self, stores):
        saga = stopped(stores)
        saga.run("resume", "--crash", "before-first-step")
        assert saga.run("continue", "--crash", "in:ship")["outcome"] == "crashed"
        assert saga.run("continue", "--crash", "in:notify")["outcome"] == "crashed"

        assert saga.run("continue")["outcome"] == "ok"

        assert saga.calls() == [*PRE_STOP, "ship", "ship", "notify", "notify"]
        assert saga.status() == "completed"


class TestIdempotencyKeysAcrossARestart:
    def test_a_completed_key_reuses_its_result(self, stores):
        """The key was stored completed, the step was not: it does not run again."""
        saga = stopped(stores, keyed=True)
        assert saga.run("resume", "--crash", "key-saved:ship")["outcome"] == "crashed"

        done = saga.run("continue")

        assert done["outcome"] == "ok"
        assert saga.calls() == [*PRE_STOP, "ship", "notify"]  # ship once
        assert done["context"]["carrier_used"] == "truck"  # the key's stored result

    def test_a_key_in_doubt_goes_through_the_handler_and_stops_again(self, stores):
        saga = stopped(stores, keyed=True)
        saga.run("resume", "--crash", "in:ship")

        again = saga.run("continue")

        # StepInDoubtError, not a run of ship: its handler stops the saga for a person.
        assert again == {
            "outcome": "failed",
            "status": "forward_recovery",
            "cause": "StepInDoubtError",
        }
        assert saga.calls() == [*PRE_STOP, "ship"]
        assert saga.status() == "forward_recovery"

        # The person checked that ship took effect, and skips it.
        done = saga.run("resume", "--skip", "ship", "--context", '{"carrier_used": "checked"}')
        assert done["outcome"] == "ok"
        assert saga.calls() == [*PRE_STOP, "ship", "notify"]


class TestConcurrentOperators:
    def test_of_two_processes_resuming_at_once_exactly_one_wins(self, stores):
        saga = stopped(stores)
        with ThreadPoolExecutor(2) as pool:
            processes = [saga.process("resume", "--by", by) for by in ("a", "b")]
            outcomes = list(pool.map(outcome, processes))

        won = [o for o in outcomes if o["outcome"] == "ok"]
        lost = [o for o in outcomes if o["outcome"] == "refused"]
        assert (len(won), len(lost)) == (1, 1), outcomes
        assert lost[0]["error"] in ("NotAwaitingRecoveryError", "ConcurrencyError")
        assert saga.calls() == [*PRE_STOP, "ship", "notify"]  # the steps ran once
        assert saga.status() == "completed"
