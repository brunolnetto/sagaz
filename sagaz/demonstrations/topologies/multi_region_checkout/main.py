#!/usr/bin/env python3
"""
Multi-region: one saga whose steps run in the regions their data belongs to

This process is the coordinator, in the home region us-east-1. It runs the template's
checkout saga twice. The first order is reserved here, charged in eu-west-1 and checked in
ap-south-1, by the template's regional workers. The second fails its check in ap-south-1,
so eu-west-1 refunds the charge and the saga is rolled back, each compensation in the
region of its step.

Template: ``sagaz/deployment/resources/local/multi_region/`` (``redis``,
``worker-eu-west-1``, ``worker-ap-south-1``). Topology: "Multi-region" in
``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/multi_region && docker compose up -d --wait
    sagaz demo run multi_region_checkout
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
from types import ModuleType

from sagaz.demonstrations.topologies._template import TEMPLATES, check, eventually, intro, unique

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")


def checkout_module() -> ModuleType:
    """The template's ``checkout.py``: the saga its workers run steps of."""
    path = TEMPLATES / "multi_region" / "checkout.py"
    spec = importlib.util.spec_from_file_location("sagaz_template_checkout", path)
    if spec is None or spec.loader is None:
        msg = f"cannot load {path}"
        raise ImportError(msg)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def refunded_in(order_id: str) -> str | None:
    """The region that refunded *order_id*, once one did."""
    import redis.asyncio as aioredis

    client = aioredis.from_url(REDIS_URL)
    try:
        value = await client.get(f"refunded:{order_id}")
    finally:
        await client.aclose()
    return value.decode() if value else None


async def _run() -> None:
    """Run a checkout across three regions, then one that compensates across them."""
    from sagaz.core.config import SagaConfig
    from sagaz.core.regions import MultiRegionCoordinator, Region

    intro("Multi-region checkout", "multi_region", "Redis and one worker per remote region")
    regions = [
        Region("us-east-1", "US", REDIS_URL),
        Region("eu-west-1", "EU", REDIS_URL),
        Region("ap-south-1", "IN", REDIS_URL),
    ]
    checkout = checkout_module().CheckoutSaga
    coordinator = MultiRegionCoordinator.from_regions(regions, home="us-east-1")
    await coordinator.start()
    config = SagaConfig(regions=coordinator, metrics=False, logging=False)
    try:

        async def regions_up() -> bool | None:
            up = all(coordinator.registry.is_healthy(r) for r in ("eu-west-1", "ap-south-1"))
            return True if up else None

        print("1. Wait for the regional workers' heartbeats:")
        await eventually(regions_up, "heartbeats from eu-west-1 and ap-south-1", timeout=60)
        check(True, "eu-west-1 and ap-south-1 are healthy")

        print("2. A checkout that completes, each step in its region:")
        ok = unique("mr") + "-ok"
        result = await checkout(config=config).run({"order_id": ok, "amount": 40})
        check(result["reserved_in"] == "us-east-1", f"{ok} reserved in {result['reserved_in']}")
        check(result["charged_in"] == "eu-west-1", f"{ok} charged in {result['charged_in']}")
        check(result["checked_in"] == "ap-south-1", f"{ok} checked in {result['checked_in']}")

        print("3. A checkout whose check fails, compensated in the regions:")
        declined = unique("mr") + "-declined"
        try:
            await checkout(config=config).run({"order_id": declined, "amount": 500})
        except Exception as error:
            print(f"  {declined}: {type(error).__name__}: {error}")
        else:
            msg = f"{declined} should have been compensated"
            raise AssertionError(msg)
        region = await eventually(lambda: refunded_in(declined), "the refund", timeout=30)
        check(region == "eu-west-1", f"{declined} refunded in {region}")
    finally:
        await coordinator.stop()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
