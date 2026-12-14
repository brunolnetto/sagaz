"""What the template end-to-end checks share (#866).

Each check runs against a stack started with ``docker compose up -d --wait`` from
``sagaz/deployment/resources/local/<template>/`` and exits non-zero on failure.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.request
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, TypeVar

from sagaz import Saga, action, compensate
from sagaz.core.config import SagaConfig
from sagaz.core.outbox.publication import Publication

T = TypeVar("T")

TEMPLATES = Path(__file__).resolve().parents[2] / "sagaz" / "deployment" / "resources" / "local"

#: The lifecycle events the order saga publishes through the outbox.
PUBLICATION = Publication({"SagaCompleted": "order.placed", "SagaRolledBack": "order.cancelled"})

#: An order of this amount or less is charged; a larger one is declined and compensated.
LIMIT = 100


async def eventually(
    probe: Callable[[], Awaitable[T | None]], what: str, timeout: float = 120.0
) -> T:
    """Poll ``probe`` until it returns something other than ``None``."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = await probe()
        except Exception as error:  # the stack may still be settling
            found, last = None, error
        else:
            last = None
        if found is not None:
            return found
        if time.monotonic() > deadline:
            msg = f"timed out after {timeout:.0f}s waiting for {what} (last error: {last!r})"
            raise TimeoutError(msg)
        await asyncio.sleep(1)


def http_json(url: str, timeout: float = 10.0) -> Any:
    """GET ``url`` and decode its JSON body."""
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


class OrderSaga(Saga):
    """Reserve stock, then charge; a declined charge releases the stock."""

    saga_name = "order"

    @action("reserve")
    async def reserve(self, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"reservation": f"r-{ctx['order_id']}"}

    @compensate("reserve")
    async def release(self, ctx: dict[str, Any]) -> None:
        return None

    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["amount"] > LIMIT:
            msg = "card declined"
            raise ValueError(msg)
        return {"charge": f"ch-{ctx['order_id']}"}


async def run_orders(config: SagaConfig, prefix: str) -> tuple[str, str]:
    """Run an order that completes and one that compensates; return their saga ids."""
    completed, compensated = f"{prefix}-ok", f"{prefix}-declined"
    await OrderSaga(config=config).run({"order_id": completed, "amount": 40}, saga_id=completed)
    try:
        await OrderSaga(config=config).run(
            {"order_id": compensated, "amount": 500}, saga_id=compensated
        )
    except Exception as error:
        print(f"{compensated}: {type(error).__name__}: {error}")
    else:
        msg = f"{compensated} should have been compensated"
        raise AssertionError(msg)
    print(f"ran {completed} (completes) and {compensated} (compensates)")
    return completed, compensated


def quiet(**kwargs: Any) -> SagaConfig:
    """A config without the default listeners, where a failed step is not retried."""
    return SagaConfig(metrics=False, logging=False, default_max_retries=0, **kwargs)


def check(condition: bool, message: str) -> None:
    """Fail the check with ``message`` unless ``condition`` holds."""
    if not condition:
        raise AssertionError(message)
    print(f"ok: {message}")
