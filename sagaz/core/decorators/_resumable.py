"""The state ``resume_compensation`` restores: from the saga log, or a 2.x record (#971).

From the log, the step chart is rebuilt from the activities (``load_resumable_log``),
then the ancestors of each completed pivot are marked tainted, as the run did: they stay
done, whatever compensates after them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sagaz.core.execution.step_statechart import step_state_value

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga


async def stored_chart(saga: Saga, saga_id: str) -> dict[str, Any] | None:
    """*saga_id*'s state and chart, from the saga log *saga* records on.

    A run the log does not hold is read from ``SagaConfig.storage``, where 2.x kept it.
    """
    from sagaz.core.decorators._stored_run import load_resumable_log
    from sagaz.core.storage.event_store.recorder import event_sourcing_settings
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

    settings = event_sourcing_settings(saga)
    store = settings[0] if settings else None
    storage = saga._config.storage if saga._config else None
    if isinstance(store, SagaLogEventStore):
        names = [s.step_id for s in saga._steps]
        found_in_log = await load_resumable_log(store.log, saga_id, names)
        if found_in_log is not None or storage is None:
            return None if found_in_log is None else with_taint(saga, found_in_log)
    if storage is None:
        msg = "resume_compensation needs a saga log or SagaConfig.storage"
        raise ValueError(msg)
    found = await storage.load_saga_state(saga_id)
    return None if found is None else dict(found)


def with_taint(saga: Saga, state: dict[str, Any]) -> dict[str, Any]:
    """*state* with the ancestors of each completed pivot ``tainted``, as a run marks them."""
    propagator = saga._get_taint_propagator()
    configuration = list(state["configuration"])
    tainted: set[str] = set()
    for step in saga._steps:
        if step.pivot and step_state_value(step.step_id, "completed") in configuration:
            tainted |= set(propagator.propagate_taint(step.step_id))
    for name in tainted:
        done = step_state_value(name, "completed")
        if done in configuration:
            configuration[configuration.index(done)] = step_state_value(name, "tainted")
    return {**state, "configuration": configuration}
