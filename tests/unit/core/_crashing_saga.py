"""A saga whose process dies part way, for the RecoveryWorker tests (#971).

Run as a script: ``python _crashing_saga.py DB_PATH MODE`` with MODE ``compensating``
(the process dies in a compensation) or ``executing`` (it dies in a step). The tests
import :class:`Order` to resume it, and read what ran from ``DB_PATH + ".log"``.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sagaz import Saga, SagaConfig, action, compensate  # noqa: E402

LEASE = 0.5


def note(what: str) -> None:
    with open(os.environ["CRASH_LOG"], "a") as log:
        log.write(what + "\n")


class Order(Saga):
    saga_name = "crashing-order"

    @action("reserve")
    async def reserve(self, ctx):
        note("reserve")

    @compensate("reserve")
    async def release(self, ctx):
        note("release")
        if os.environ.get("CRASH") == "compensating":
            os._exit(1)

    @action("charge", depends_on=["reserve"], max_retries=0)
    async def charge(self, ctx):
        note("charge")
        if os.environ.get("CRASH") == "executing":
            os._exit(1)
        msg = "declined"
        raise ValueError(msg)


def config(storage, saga_log: str | None = None) -> SagaConfig:
    """Classic, or unified on *saga_log* (the storage then keeps only the run leases)."""
    if saga_log is None:
        return SagaConfig(storage=storage, use_step_statechart=True, run_lease=LEASE)
    return SagaConfig(
        storage=storage,
        use_step_statechart=True,
        run_lease=LEASE,
        storage_layout="unified",
        saga_log=saga_log,
    )


async def main(path: str, saga_id: str) -> None:
    from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

    async with SQLiteSagaStorage(path) as storage:
        await Order(config=config(storage, os.environ.get("SAGA_LOG"))).run({}, saga_id=saga_id)


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1], sys.argv[2]))
