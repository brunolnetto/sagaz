"""Side-by-side sagas for what the kernel shell took over from the 3.x engine (#1118).

The divergences the shell closed (a refused result, a cancelled run, a refused write) and
the features ``shell_refusal`` no longer sends to 3.x: idempotency keys, regions, outbox
publication, replay snapshots and reruns. A scenario's settings may hold, besides the
``SagaConfig`` fields:

- ``_fresh``: config fields built anew for each run (a storage, a coordinator);
- ``_log``: the saga log class of the run;
- ``_prepare``: a coroutine function of the config, awaited before the run;
- ``_drive``: a coroutine function of the saga that runs it and returns the outcome.

:func:`extras` reads what such a run leaves besides the saga log's rows: the outbox
messages, the replay snapshots and the idempotency key records.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from sagaz import Saga, SagaConfig
from sagaz.choreography import EventBus
from sagaz.core.decorators._idempotency import StepKeys, record_id
from sagaz.core.decorators._snapshots import snapshot_saga_id
from sagaz.core.outbox.publication import Publication
from sagaz.core.regions import MultiRegionCoordinator, Region, RegionRegistry
from sagaz.core.replay import ReplayConfig, SnapshotStrategy
from sagaz.core.retry import RetryPolicy
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore, LogWrite
from tests.unit.kernel_shell._scenarios import Build, DeclinedError, blocked, fails, ok, undo

#: The context every side-by-side run starts from, and its id.
CONTEXT, SAGA_ID = {"order": "o-1"}, "tx-1"
KEY = "charge-o-1"


def _saga(config: SagaConfig) -> Saga:
    return Saga(name="order", config=config)


async def run(saga: Saga, settings: dict[str, Any]) -> object:
    """The outcome of the scenario's run of *saga*: its result or its error."""
    drive: Callable[[Saga], Awaitable[object]] | None = settings.get("_drive")
    try:
        if drive is not None:
            return await drive(saga)
        return await saga.run(dict(CONTEXT), saga_id=SAGA_ID)
    except (Exception, asyncio.CancelledError) as error:
        return error


def config_of(settings: dict[str, Any], **fields: Any) -> tuple[SagaConfig, Any]:
    """The run's config and its saga log, from a scenario's *settings*."""
    log = settings.get("_log", InMemorySagaLogStore)()
    plain = {k: v for k, v in settings.items() if not k.startswith("_")}
    fresh = {k: make() for k, make in settings.get("_fresh", {}).items()}
    return SagaConfig(saga_log=log, **plain, **fresh, **fields), log


async def extras(config: SagaConfig, log: InMemorySagaLogStore) -> object:
    """The outbox messages, the replay snapshots and the key record a run left."""
    messages = [
        {
            "type": m.event_type,
            "aggregate": m.aggregate_type,
            "payload": {
                k: v for k, v in m.payload.items() if k not in ("lifecycle_event_id", "occurred_at")
            },
        }
        for m in await log.outbox_storage().get_events_by_saga(SAGA_ID)
    ]
    snapshots = []
    if isinstance(config.snapshot_storage, InMemorySnapshotStorage):
        found = await config.snapshot_storage.list_snapshots(snapshot_saga_id(SAGA_ID))
        snapshots = [
            (s.step_name, s.step_index, s.status, s.context, s.completed_steps)
            for s in sorted(found, key=lambda s: s.created_at)
        ]
    key = None
    if config.storage is not None:
        record = await config.storage.load_saga_state(record_id(KEY))
        if record is not None:
            held = record.get("context") or {}
            status = record.get("status")
            key = (str(getattr(status, "value", status)), held.get("saga_id"), held.get("result"))
    return {"outbox": messages, "snapshots": snapshots, "key": key}


# -- the divergences -------------------------------------------------------------------------


def returns(value: object):
    async def action(ctx: dict[str, Any]) -> object:
        return value

    return action


def result_refused(config: SagaConfig) -> Saga:
    """``charge`` returns a list: it ran, so it is compensated with ``reserve`` (#729)."""
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", returns(["c1"]), undo, depends_on=["reserve"])
    saga.add_step("ship", ok(), undo, depends_on=["charge"])
    return saga


def _in_step(config: SagaConfig) -> tuple[Saga, asyncio.Event]:
    saga, entered = _saga(config), asyncio.Event()

    async def charge(ctx: dict[str, Any]) -> None:
        entered.set()
        await asyncio.Event().wait()

    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", charge, undo, depends_on=["reserve"])
    saga.add_step("notify", blocked(), depends_on=["reserve"])
    return saga, entered


async def _cancel_when(saga: Saga, ready: asyncio.Event, then: Callable[[], None]) -> object:
    task = asyncio.ensure_future(saga.run(dict(CONTEXT), saga_id=SAGA_ID))
    await ready.wait()
    task.cancel()
    then()
    return await task


def cancelled_in_a_step(config: SagaConfig) -> Saga:
    """The run's task is cancelled while ``charge`` runs: it compensates (#969)."""
    saga, entered = _in_step(config)
    saga._cover_test_drive = lambda: _cancel_when(saga, entered, lambda: None)  # type: ignore[attr-defined]
    return saga


def cancelled_while_compensating(config: SagaConfig) -> Saga:
    """Cancelled while ``reserve`` compensates: the compensation ends, then it raises."""
    saga, undoing, let_go = _saga(config), asyncio.Event(), asyncio.Event()

    async def release(ctx: dict[str, Any]) -> None:
        undoing.set()
        await let_go.wait()

    saga.add_step("reserve", ok({"hold": "h9"}), release)
    saga.add_step("charge", fails(DeclinedError("declined")), undo, depends_on=["reserve"])
    saga._cover_test_drive = lambda: _cancel_when(saga, undoing, let_go.set)  # type: ignore[attr-defined]
    return saga


async def _driven(saga: Saga) -> object:
    drive: Callable[[], Awaitable[object]] = saga._cover_test_drive  # type: ignore[attr-defined]
    return await drive()


class RefusingLog(InMemorySagaLogStore):
    """A saga log that refuses each write holding the event ``refused`` of step ``step``."""

    refused, step = "StepCompensated", "b"

    async def write(self, batch: LogWrite) -> Any:
        for event in batch.events:
            if event.event_type == self.refused and event.payload.get("step_name") == self.step:
                msg = "saga log unavailable"
                raise ConnectionError(msg)
        return await super().write(batch)


class RefusingStepExecuted(RefusingLog):
    refused, step = "StepExecuted", "b"


def three_steps(config: SagaConfig) -> Saga:
    """``a`` and ``b`` complete, ``c`` fails."""
    saga = _saga(config)
    saga.add_step("a", ok({"a": 1}), undo)
    saga.add_step("b", ok({"b": 2}), undo, depends_on=["a"])
    saga.add_step("c", fails(DeclinedError("c broke")), undo, depends_on=["b"])
    return saga


def three_succeed(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("a", ok({"a": 1}), undo)
    saga.add_step("b", ok({"b": 2}), undo, depends_on=["a"])
    saga.add_step("c", ok(), undo, depends_on=["b"])
    return saga


# -- idempotency keys (#569) -----------------------------------------------------------------


def _keyed(config: SagaConfig, charge: Any, ship: Any = None, **step: Any) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", charge, undo, depends_on=["reserve"],
                  idempotency_key="charge-{order}", **step)  # fmt: skip
    saga.add_step("ship", ship or ok(), undo, depends_on=["charge"])
    return saga


def keyed_success(config: SagaConfig) -> Saga:
    return _keyed(config, ok({"charge": "c1"}))


def keyed_failure(config: SagaConfig) -> Saga:
    """``charge`` fails after a retry: its key is freed."""
    return _keyed(config, fails(OSError("busy")), retry=RetryPolicy(max_retries=1, base=0.001))


def keyed_compensated(config: SagaConfig) -> Saga:
    """``ship`` fails: ``charge`` is undone and its key freed."""
    return _keyed(config, ok({"charge": "c1"}), fails(DeclinedError("no truck")))


def keyed_started(config: SagaConfig) -> Saga:
    """A compensation covering a start leaves a step whose key is in doubt alone."""
    return _keyed(config, ok({"charge": "c1"}), compensation_when="started")


async def _completed_elsewhere(config: SagaConfig) -> None:
    keys = StepKeys(config.storage, "other")

    async def charged() -> dict[str, str]:
        return {"charge": "c0"}

    await keys.run("charge", KEY, {}, charged)


async def _claimed_elsewhere(config: SagaConfig) -> None:
    await StepKeys(config.storage, "other").claim("charge", KEY, {})


# -- regions (ADR-034) -----------------------------------------------------------------------


REGIONS = [Region("us-east-1", "US"), Region("eu-west-1", "EU")]


def coordinator() -> MultiRegionCoordinator:
    """A coordinator at home in us-east-1 whose remote runs answer at once."""
    registry = RegionRegistry(REGIONS, "us-east-1", stale_after=60)
    found = MultiRegionCoordinator(registry, {r.name: EventBus() for r in REGIONS})

    async def remote(target: str, *, step: str, kind: str, **rest: Any) -> Any:
        return {"charged_in": target} if kind == "action" else None

    found.run = remote  # type: ignore[method-assign]
    return found


def regions(config: SagaConfig) -> Saga:
    """``reserve`` runs at home, ``charge`` in the EU; ``ship`` fails: both are undone."""
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo, region="us-east-1")
    saga.add_step("charge", ok(), undo, depends_on=["reserve"], region="eu-west-1")
    saga.add_step("ship", fails(DeclinedError("no truck")), undo, depends_on=["charge"])
    return saga


def regions_success(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo, region="us-east-1")
    saga.add_step("charge", ok(), undo, depends_on=["reserve"], region="eu-west-1")
    return saga


# -- outbox publication (#702) ---------------------------------------------------------------


def _payload(event: Any, context: Any) -> dict[str, object]:
    return {"order": context.get("order"), "hold": context.get("hold")}


PUBLISHED = Publication(
    {
        "SagaCompleted": "order.placed",
        "SagaRolledBack": "order.cancelled",
        "StepExecuted:reserve": "stock.held",
        "StepFailed": "order.step_failed",
        "StepCompensated": "order.undone",
    },
    payload=_payload,
)
IDENTITY = Publication({"SagaStarted": "order.started", "StepExecuted": "order.step_done"})


def publishing_success(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", ok({"charge": "c1"}), undo, depends_on=["reserve"])
    return saga


def publishing_rollback(config: SagaConfig) -> Saga:
    saga = _saga(config)
    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", fails(DeclinedError("declined")), undo, depends_on=["reserve"])
    return saga


# -- reruns (allow_rerun) --------------------------------------------------------------------


def rerun(config: SagaConfig) -> Saga:
    """The first run fails at ``charge`` and rolls back; the rerun of its id completes."""
    saga, calls = _saga(config), {"n": 0}

    async def charge(ctx: dict[str, Any]) -> dict[str, Any]:
        calls["n"] += 1
        if calls["n"] == 1:
            msg = "declined"
            raise DeclinedError(msg)
        return {"charge": "c1"}

    saga.add_step("reserve", ok({"hold": "h9"}), undo)
    saga.add_step("charge", charge, undo, depends_on=["reserve"])

    async def twice() -> object:
        try:
            await saga.run(dict(CONTEXT), saga_id=SAGA_ID)
        except Exception:  # noqa: BLE001 - the first run fails on purpose
            pass
        return await saga.run(dict(CONTEXT), saga_id=SAGA_ID, allow_rerun=True)

    saga._cover_test_drive = twice  # type: ignore[attr-defined]
    return saga


def _replay(strategy: SnapshotStrategy) -> dict[str, Any]:
    return {
        "replay_config": ReplayConfig(enable_snapshots=True, snapshot_strategy=strategy),
        "_fresh": {"snapshot_storage": InMemorySnapshotStorage},
    }


_KEYS = {"_fresh": {"storage": InMemorySagaStorage}}
_REGIONS = {"_fresh": {"regions": coordinator}}

#: The scenarios, and the config settings each runs with.
COVERAGE: dict[str, tuple[Build, dict[str, Any]]] = {
    "result_refused": (result_refused, {}),
    "cancelled_in_a_step": (cancelled_in_a_step, {"_drive": _driven}),
    "cancelled_while_compensating": (cancelled_while_compensating, {"_drive": _driven}),
    "refused_compensation_write": (three_steps, {"_log": RefusingLog}),
    "refused_step_record": (three_succeed, {"_log": RefusingStepExecuted}),
    "keyed_success": (keyed_success, _KEYS),
    "keyed_failure": (keyed_failure, _KEYS),
    "keyed_compensated": (keyed_compensated, _KEYS),
    "keyed_reused": (keyed_success, {**_KEYS, "_prepare": _completed_elsewhere}),
    "keyed_in_doubt": (keyed_started, {**_KEYS, "_prepare": _claimed_elsewhere}),
    "regions": (regions, _REGIONS),
    "regions_success": (regions_success, _REGIONS),
    "publishing_success": (publishing_success, {"publish": PUBLISHED}),
    "publishing_rollback": (publishing_rollback, {"publish": PUBLISHED}),
    "publishing_identity": (publishing_success, {"publish": IDENTITY}),
    "replay_before_each_step": (publishing_success, _replay(SnapshotStrategy.BEFORE_EACH_STEP)),
    "replay_after_each_step": (publishing_success, _replay(SnapshotStrategy.AFTER_EACH_STEP)),
    "replay_on_completion": (publishing_success, _replay(SnapshotStrategy.ON_COMPLETION)),
    "replay_on_failure": (three_steps, _replay(SnapshotStrategy.ON_FAILURE)),
    "rerun": (rerun, {"_drive": _driven}),
}

#: On the step chart too (ADR-040): the chart moves as 3.x moves it.
CHART_COVERAGE: dict[str, tuple[Build, dict[str, Any]]] = {
    f"chart_{name}": (build, {**settings, "use_step_statechart": True})
    for name, (build, settings) in COVERAGE.items()
    if name in ("result_refused", "cancelled_in_a_step", "keyed_in_doubt", "refused_step_record")
}
