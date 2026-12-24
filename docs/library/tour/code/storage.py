"""With a saga log, a saga's state survives the process."""

import asyncio
import tempfile
from pathlib import Path

from sagaz import Saga, SagaConfig, SagaFailedError, action, compensate
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore


def order_saga(log):
    class OrderSaga(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx):
            return {"reservation": "r-1"}

        @compensate("reserve")
        async def release(self, ctx): ...

        @action("charge", depends_on=["reserve"], max_retries=0)
        async def charge(self, ctx):
            if ctx["amount"] > 100:
                raise ValueError("card declined")

    return OrderSaga(config=SagaConfig(saga_log=log, metrics=False, logging=False))


async def main():
    with tempfile.TemporaryDirectory() as folder:
        async with SQLiteSagaLogStore(str(Path(folder) / "sagas.db")) as log:
            await order_saga(log).run({"amount": 40}, saga_id="order-1")
            try:
                await order_saga(log).run({"amount": 500}, saga_id="order-2")
            except SagaFailedError:
                pass

            for saga_id in ("order-1", "order-2"):
                run = await log.get_transaction(saga_id)
                steps = {a.name: a.status for a in await log.activities(saga_id)}
                steps.pop("__transaction__", None)  # the run's own marker
                print(saga_id, run.status, dict(sorted(steps.items())))


asyncio.run(main())
