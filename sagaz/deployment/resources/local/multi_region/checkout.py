"""The saga of the multi-region template, shared by its coordinator and its workers.

``checkout`` reserves stock in the home region (us-east-1, where the coordinator
runs), charges the card in eu-west-1 and runs a compliance check in ap-south-1.
The check refuses amounts over 100; then eu-west-1 refunds the charge and the
home region releases the stock. The workers record each refund in Redis under
``refunded:<order_id>`` so that the compensation can be seen from outside.
"""

from __future__ import annotations

import os
from typing import Any

from sagaz import Saga, action, compensate

#: The compliance check refuses larger amounts.
LIMIT = 100


def _here() -> str:
    """The region this process serves (``REGION``), or the home region."""
    return os.getenv("REGION", "us-east-1")


class CheckoutSaga(Saga):
    saga_name = "checkout"

    @action("reserve")
    async def reserve(self, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"reserved_in": _here()}

    @compensate("reserve")
    async def release(self, ctx: dict[str, Any]) -> None:
        return None

    @action("charge", depends_on=["reserve"], region="eu-west-1", timeout_seconds=15)
    async def charge(self, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"charged_in": _here()}

    @compensate("charge")
    async def refund(self, ctx: dict[str, Any]) -> None:
        import redis.asyncio as aioredis

        client = aioredis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379"))
        try:
            await client.set(f"refunded:{ctx['order_id']}", _here())
        finally:
            await client.aclose()

    @action("comply", depends_on=["charge"], region="ap-south-1", timeout_seconds=15, max_retries=0)
    async def comply(self, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["amount"] > LIMIT:
            msg = f"amount {ctx['amount']} needs a manual review"
            raise ValueError(msg)
        return {"checked_in": _here()}
