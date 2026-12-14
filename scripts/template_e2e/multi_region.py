"""End-to-end check of the ``local/multi_region`` template (#866).

This script is the coordinator, in the home region us-east-1. It runs the
template's checkout saga twice: the first order is charged in eu-west-1 and
checked in ap-south-1, by the template's workers; the second fails the check in
ap-south-1, so eu-west-1 refunds the charge and the saga is rolled back.
"""

from __future__ import annotations

import asyncio
import os
import sys
from uuid import uuid4

from _common import TEMPLATES, check, eventually

from sagaz.core.config import SagaConfig
from sagaz.core.regions import MultiRegionCoordinator, Region

sys.path.insert(0, str(TEMPLATES / "multi_region"))
from checkout import CheckoutSaga

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
REGIONS = [
    Region("us-east-1", "US", REDIS_URL),
    Region("eu-west-1", "EU", REDIS_URL),
    Region("ap-south-1", "IN", REDIS_URL),
]


async def refunded_in(order_id: str) -> str | None:
    import redis.asyncio as aioredis

    client = aioredis.from_url(REDIS_URL)
    try:
        value = await client.get(f"refunded:{order_id}")
    finally:
        await client.aclose()
    return value.decode() if value else None


async def main() -> None:
    coordinator = MultiRegionCoordinator.from_regions(REGIONS, home="us-east-1")
    await coordinator.start()
    config = SagaConfig(regions=coordinator, metrics=False, logging=False)
    try:

        async def regions_up() -> bool | None:
            up = all(coordinator.registry.is_healthy(r) for r in ("eu-west-1", "ap-south-1"))
            return True if up else None

        await eventually(regions_up, "heartbeats from eu-west-1 and ap-south-1", timeout=60)

        ok = f"mr-{uuid4().hex[:6]}-ok"
        result = await CheckoutSaga(config=config).run({"order_id": ok, "amount": 40})
        check(result["reserved_in"] == "us-east-1", f"{ok} reserved in {result['reserved_in']}")
        check(result["charged_in"] == "eu-west-1", f"{ok} charged in {result['charged_in']}")
        check(result["checked_in"] == "ap-south-1", f"{ok} checked in {result['checked_in']}")

        declined = f"mr-{uuid4().hex[:6]}-declined"
        try:
            await CheckoutSaga(config=config).run({"order_id": declined, "amount": 500})
        except Exception as error:
            print(f"{declined}: {type(error).__name__}: {error}")
        else:
            msg = f"{declined} should have been compensated"
            raise AssertionError(msg)
        region = await eventually(lambda: refunded_in(declined), "the refund", timeout=30)
        check(region == "eu-west-1", f"{declined} refunded in {region}")
    finally:
        await coordinator.stop()


if __name__ == "__main__":
    asyncio.run(main())
