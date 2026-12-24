"""End-to-end chaos tests: real ``sagaz.Saga`` runs through ``ChaosMonkey`` (ADR-017).

Each step action goes through :meth:`ChaosMonkey.intercept_step`, so faults are injected
inside the real engine and must trigger real compensation.
"""

from __future__ import annotations

from typing import Any

import pytest

from sagaz import Saga, SagaFailedError, action, compensate
from sagaz.core.types import SagaStatus
from sagaz.testing import ChaosMonkey, FaultType

pytestmark = pytest.mark.integration


def three_step_saga(monkey: ChaosMonkey, ledger: dict[str, list[str]], timeout: float) -> Saga:
    """step_1 -> step_2 -> step_3, each recording its action and compensation in *ledger*."""

    async def run(name: str, ctx: Any) -> dict[str, str]:
        async def act(ctx: Any) -> dict[str, str]:
            ledger["actions"].append(name)
            return {name: "done"}

        return await monkey.intercept_step(name, act, ctx)

    class ChaosE2E(Saga):
        saga_name = "chaos-e2e"

        @action("step_1", max_retries=0, timeout_seconds=timeout)
        async def step_1(self, ctx: Any) -> dict[str, str]:
            return await run("step_1", ctx)

        @compensate("step_1")
        async def undo_1(self, ctx: Any) -> None:
            ledger["compensations"].append("step_1")

        @action("step_2", depends_on=["step_1"], max_retries=0, timeout_seconds=timeout)
        async def step_2(self, ctx: Any) -> dict[str, str]:
            return await run("step_2", ctx)

        @compensate("step_2")
        async def undo_2(self, ctx: Any) -> None:
            ledger["compensations"].append("step_2")

        @action("step_3", depends_on=["step_2"], max_retries=0, timeout_seconds=timeout)
        async def step_3(self, ctx: Any) -> dict[str, str]:
            return await run("step_3", ctx)

    return ChaosE2E()


def ledger() -> dict[str, list[str]]:
    return {"actions": [], "compensations": []}


async def outcome(saga: Saga) -> SagaStatus:
    try:
        await saga.run({})
    except SagaFailedError as failure:
        return failure.status
    return SagaStatus.COMPLETED


@pytest.mark.parametrize(
    ("chaos", "timeout", "fault"),
    [
        pytest.param({"failure_rate": 1.0}, 5.0, FaultType.FAILURE, id="injected-failure"),
        pytest.param({"timeout_probability": 1.0}, 5.0, FaultType.TIMEOUT, id="injected-timeout"),
        pytest.param(
            {"latency_range": (200, 250)}, 0.05, FaultType.LATENCY, id="latency-exceeds-timeout"
        ),
    ],
)
async def test_fault_in_step_2_compensates_step_1(chaos, timeout, fault):
    monkey = ChaosMonkey(target_steps=["step_2"], seed=7, **chaos)
    seen = ledger()

    assert await outcome(three_step_saga(monkey, seen, timeout)) == SagaStatus.ROLLED_BACK
    assert seen["compensations"] == ["step_1"]
    assert "step_3" not in seen["actions"]
    assert monkey.report().by_type[fault] >= 1


async def test_untargeted_steps_run_normally():
    monkey = ChaosMonkey(failure_rate=1.0, target_steps=["not_in_saga"])
    seen = ledger()

    assert await outcome(three_step_saga(monkey, seen, 5.0)) == SagaStatus.COMPLETED
    assert seen == {"actions": ["step_1", "step_2", "step_3"], "compensations": []}
    assert monkey.report().total_injections == 0


async def failure_pattern(seed: int, runs: int = 12) -> list[bool]:
    monkey = ChaosMonkey(failure_rate=0.5, target_steps=["step_2"], seed=seed)
    return [
        await outcome(three_step_saga(monkey, ledger(), 5.0)) == SagaStatus.COMPLETED
        for _ in range(runs)
    ]


async def test_same_seed_reproduces_the_same_failure_pattern():
    first = await failure_pattern(seed=1234)
    assert first == await failure_pattern(seed=1234)
    assert True in first
    assert False in first  # the pattern actually mixes outcomes


async def test_different_seeds_change_the_pattern():
    assert await failure_pattern(seed=1) != await failure_pattern(seed=2)
