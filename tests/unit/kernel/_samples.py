"""One sample of every kernel value, for the round-trip tests (#1117)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

from sagaz import kernel as k

T0 = datetime(2027, 1, 1, tzinfo=UTC)
ERROR = k.Failure("charge", 0, "CardDeclined", "declined")

PLAN = k.SagaPlan(
    name="order",
    steps=(
        k.PlanStep(
            "reserve",
            timeout=timedelta(seconds=30),
            retry=k.RetryPlan(2, timedelta(seconds=1), timedelta(seconds=10), 1, timedelta(5)),
            compensation=k.CompensationPlan(
                timedelta(seconds=30), 3, timedelta(seconds=1), timedelta(seconds=60), "started"
            ),
        ),
        k.PlanStep(
            "charge",
            depends_on=("reserve",),
            pivot=True,
            recovery=k.RecoveryPlan(2, True),
            hooks=("on_enter", "on_exit"),
        ),
    ),
    failure_strategy="fail_fast_grace",
    grace=timedelta(seconds=2),
    deadline=timedelta(minutes=5),
)

STATE = k.KernelState(
    transaction_id="tx-1",
    status="executing",
    version=3,
    last_now=datetime(2027, 1, 1, 3, tzinfo=timezone(timedelta(hours=3))),
    context={"hold": "h9", "amount": 12.5, "items": [1, {"sku": "a"}], "ok": True, "n": None},
    steps={
        "reserve": k.StepState("completed", 0, T0, pivot=False, tainted=True),
        "charge": k.StepState("executing", 1, T0 + timedelta(microseconds=1), failure=ERROR),
    },
    level=1,
    timers={"timeout:charge:1": T0 + timedelta(seconds=31), "deadline": T0 + timedelta(minutes=5)},
    failure=ERROR,
    next_id=7,
    started_at=T0,
    stop=k.Stop("charge", "manual_intervention", 3, False),
    finished=("reserve",),
)

EVENTS: list[k.KernelEvent] = [
    k.Start("tx-1", {"order": 1}),
    k.StepSucceeded("reserve", 0, {"hold": "h9"}),
    k.StepFailed("charge", 0, "CardDeclined", "declined", True, timedelta(milliseconds=1500)),
    k.StepCancelled("reserve", 0),
    k.TimerFired("timeout:reserve:0"),
    k.CompensationSucceeded("reserve", 1),
    k.CompensationFailed("reserve", "IOError", "down", 1),
    k.RecoveryDecided("charge", "retry_with_alternate", {"carrier": "b"}),
    k.OperatorResumed(("charge",), {"note": "x"}, "ops", "ok"),
    k.OperatorResolved("rolled_back", "ops", "done", None),
    k.HookReturned("on_enter", "reserve", {"seen": True}),
    k.Recovered(),
    k.RunCancelled(),
]

COMMANDS: list[k.Command] = [
    k.WriteLog({"transaction": {"id": "tx-1"}, "events": [{"type": "SagaStarted"}]}),
    k.RunStep("reserve", 0),
    k.CancelStep("reserve", 0),
    k.RunCompensation("reserve", 0),
    k.CancelCompensation("reserve", 0),
    k.AskRecovery("charge", ERROR),
    k.ScheduleTimer("timeout:reserve:0", T0 + timedelta(seconds=30)),
    k.CancelTimer("timeout:reserve:0"),
    k.CallHook("on_enter", "reserve"),
    k.Notify("step_completed", "reserve", {"x": 1}),
]
