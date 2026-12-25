#!/usr/bin/env python3
"""
SQLite Storage — embedded saga persistence for local development

Demonstrates SQLiteSagaLogStore: the saga log on an on-disk SQLite file (or
':memory:') — no Docker, no external service required. Since 3.0 the saga log
is where every saga's state is recorded.

Phases:
  1. Execute three order sagas (two succeed, one fails) on a file-based
     SQLite saga log.
  2. Open a second connection to the same file — simulating a process
     restart — and load each saga back by ID.
  3. List the recorded sagas, filtered by status.
  4. Demonstrate ':memory:' usage: the log is isolated to the connection and
     lost when it closes (useful for integration tests).

Prerequisites:
    pip install aiosqlite

Usage:
    sagaz demo run sqlite_storage
    python -m sagaz.demonstrations.reliability_recovery.sqlite_storage.main
"""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.types import SagaStatus

logging.basicConfig(level=logging.WARNING, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger("sagaz.demo.sqlite_storage")


# ---------------------------------------------------------------------------
# Minimal saga helpers
# ---------------------------------------------------------------------------


async def _run_order(
    order_id: str, log: SagaLogStore, fail: bool = False
) -> tuple[str, SagaStatus]:
    """Run an order saga recorded on the saga log *log*; (saga_id, status)."""
    from uuid import uuid4

    from sagaz import Saga, SagaConfig, SagaFailedError
    from sagaz.core.types import SagaStatus

    async def validate(ctx: dict) -> dict[str, bool]:
        return {"valid": True}

    async def cancel_validate(ctx: dict) -> None:
        pass

    async def charge(ctx: dict) -> dict[str, str]:
        if fail:
            msg = "Card declined"
            raise RuntimeError(msg)
        return {"charge_id": f"CHG-{order_id}"}

    async def refund(ctx: dict) -> None:
        pass  # pragma: no cover - the demo never compensates this step

    config = SagaConfig(saga_log=log, default_max_retries=0, metrics=False, logging=False)
    saga = Saga(config=config)
    saga.saga_name = "order"
    saga.add_step("validate", validate, cancel_validate)
    saga.add_step("charge", charge, refund, depends_on=["validate"])
    saga_id = str(uuid4())
    try:
        await saga.run({"order_id": order_id}, saga_id=saga_id)
    except SagaFailedError as failure:
        status: SagaStatus = failure.status
        return saga_id, status
    return saga_id, SagaStatus.COMPLETED


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


async def _run() -> None:
    try:
        from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
        from sagaz.core.types import SagaStatus
    except ImportError as exc:  # pragma: no cover - aiosqlite is a dev dependency
        print(f"\n  Missing dependency: {exc}")
        print("  Install with: pip install aiosqlite")
        return

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "demo_sagas.db")

        print("\n" + "=" * 60)
        print("Phase 1 — Execute sagas, recorded on a SQLite saga log")
        print("=" * 60)

        saved_ids: list[tuple[str, str, SagaStatus]] = []  # (saga_id, order_id, status)
        async with SQLiteSagaLogStore(db_path) as log:
            for order_id, should_fail in [("ORD-1", False), ("ORD-2", False), ("ORD-3", True)]:
                saga_id, status = await _run_order(order_id, log, fail=should_fail)
                print(f"\n  {order_id}  saga_id={saga_id[:8]}…  status={status.value}")
                saved_ids.append((saga_id, order_id, status))
            print(f"\n  {len(saved_ids)} sagas recorded in {db_path}")

        print("\n" + "=" * 60)
        print("Phase 2 — Simulate restart: reload them from the same file")
        print("=" * 60)

        async with SQLiteSagaLogStore(db_path) as log2:
            for saga_id, order_id, original_status in saved_ids:
                transaction = await log2.get_transaction(saga_id)
                if transaction:
                    match = "✓" if transaction.status == original_status.value else "✗"
                    print(f"\n  {match} {order_id}  loaded status={transaction.status}")
                else:  # pragma: no cover - every saga is recorded
                    print(f"\n  ✗ {order_id}  not found (unexpected)")

            print("\n" + "=" * 60)
            print("Phase 3 — List sagas by status")
            print("=" * 60)
            print(f"\n  All sagas: {len(await log2.list_transactions())}")
            for status_filter in (SagaStatus.COMPLETED, SagaStatus.ROLLED_BACK):
                filtered = await log2.list_transactions(status=status_filter.value)
                print(f"  Status={status_filter.value}: {len(filtered)} saga(s)")

        print("\n" + "=" * 60)
        print("Phase 4 — An in-memory saga log (isolated, test-friendly)")
        print("=" * 60)

        first_saga_id, _, _ = saved_ids[0]
        async with SQLiteSagaLogStore(":memory:") as mem:
            isolated = await mem.get_transaction(first_saga_id) is None
            print(f"\n  In-memory is isolated from on-disk file: {isolated}")
            await _run_order("ORD-MEM", mem)
            print(f"  In-memory sagas after one run: {len(await mem.list_transactions())}")

    print("\n" + "=" * 60)
    print("Done — SQLite saga log demonstration complete")
    print("=" * 60 + "\n")


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
