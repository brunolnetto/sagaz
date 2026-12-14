"""A regional worker of the multi-region template.

Runs, for region ``REGION``, the steps of ``checkout.CheckoutSaga`` declared for a
region, on the bus at ``REDIS_URL``. Every region of this template shares one Redis
Streams bus: each worker has its own consumer group and takes only the requests
addressed to its region. A worker publishes a heartbeat every second; coordinators
treat its region as down when they stop.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from checkout import CheckoutSaga

from sagaz.core.regions import RegionalWorker, bus_from_url

logger = logging.getLogger("regional-worker")

#: Written once the worker listens; the compose healthcheck waits for it.
READY = Path("/tmp/ready")  # nosec B108 - a marker file inside the container


async def main() -> None:
    region = os.environ["REGION"]
    bus = bus_from_url(
        os.getenv("REDIS_URL", "redis://localhost:6379"),
        group=f"sagaz-worker-{region}",
        member=os.getenv("HOSTNAME", f"{region}-1"),
    )
    await bus.start()
    worker = RegionalWorker(region, bus)
    worker.serve(CheckoutSaga)
    await worker.start()
    READY.touch()
    logger.info("worker of %s serves %s", region, worker.steps)
    await asyncio.Event().wait()  # until the container stops


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(main())
