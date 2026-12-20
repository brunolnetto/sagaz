"""One process of a forward resume, for the restart tests (#718).

``python -m tests.unit.core.forward_resume_process COMMAND SAGA_ID ORDER [options]``
runs the ``order`` saga of ``test_forward_resume_engine`` against durable stores, as a
process of an application would, and prints one JSON line with the outcome. A crash is
``os._exit``: no ``finally`` runs, nothing is flushed or closed, as when a process is
killed. Every step call is appended to a journal file first, so the test sees which
effects happened, even in a process that crashed.

Commands: ``stop`` (run until ship stops the saga for forward recovery), ``resume``
(``Saga.resume_forward``), ``continue`` (``Saga.continue_resumed``) and ``status``.

Crash points (``--crash``):

- ``before-first-step``: after the decision is recorded, before any step runs;
- ``in:STEP``: inside STEP, after its effect (its journal line), before it returns;
- ``key-saved:STEP``: after STEP's idempotency key is stored completed, before the step
  is recorded in the saga.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from contextlib import AsyncExitStack
from typing import Any

from sagaz import SagaFailedError
from sagaz.core.decorators._execution import ExecutionEngine
from sagaz.core.decorators._idempotency import StepKeys
from sagaz.core.types import SagaStatus
from tests.unit.core.test_forward_resume_engine import Layout, World, order

CRASHED = 77


class Journal(list):
    """The step calls, appended to a file before the process may stop."""

    def __init__(self, path: str, crash_in: str | None) -> None:
        super().__init__()
        self.path, self.crash_in = path, crash_in

    def append(self, name: str) -> None:
        with open(self.path, "a", encoding="utf-8") as journal:
            journal.write(name + "\n")
            journal.flush()
            os.fsync(journal.fileno())
        super().append(name)
        if name == self.crash_in:
            os._exit(CRASHED)


def _crash_before_steps() -> None:
    drive = ExecutionEngine._drive

    async def crash(self: Any, *args: Any, **kwargs: Any) -> Any:
        os._exit(CRASHED)
        return await drive(self, *args, **kwargs)  # pragma: no cover

    ExecutionEngine._drive = crash  # type: ignore[method-assign]


def _crash_after_key(step: str) -> None:
    save = StepKeys._save

    async def saved(self: Any, step_name: str, key: str, status: Any, result: Any) -> None:
        await save(self, step_name, key, status, result)
        if step_name == step and status == SagaStatus.COMPLETED:
            os._exit(CRASHED)

    StepKeys._save = saved  # type: ignore[method-assign]


async def _stores(args: argparse.Namespace, stack: AsyncExitStack) -> Layout:
    """The layout's durable stores: SQLite files, or PostgreSQL URLs."""
    if args.url.startswith("postgresql://"):
        from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage
        from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

        def storage() -> Any:
            return PostgreSQLSagaStorage(args.url, pool_min_size=1, pool_max_size=2)

        def log() -> Any:
            return PostgreSQLSagaLogStore(args.url)
    else:
        from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
        from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

        def storage() -> Any:
            return SQLiteSagaStorage(args.url + ".sagas")

        def log() -> Any:
            return SQLiteSagaLogStore(args.url + ".log")

    # On the unified layout, the idempotency keys still live in a saga storage (#569).
    classic = args.layout == "classic" or args.keyed
    saga_storage = await stack.enter_async_context(storage()) if classic else None
    saga_log = log() if args.layout == "unified" else None
    if saga_log is not None:
        stack.push_async_callback(saga_log.close)
    return Layout(args.layout, storage=saga_storage, log=saga_log)


async def _command(args: argparse.Namespace, layout: Layout) -> dict[str, Any]:
    world = World(ship_fails=1_000 if args.command == "stop" else 0)
    world.calls = Journal(args.journal, args.crash[3:] if args.crash.startswith("in:") else None)
    saga = order(world, layout)
    if args.keyed:
        saga.get_step("ship").idempotency_key = "ship-{order}"
    if args.command == "status":
        return {"status": await layout.status(args.saga_id)}
    if args.crash == "before-first-step":
        _crash_before_steps()
    elif args.crash.startswith("key-saved:"):
        _crash_after_key(args.crash.split(":", 1)[1])
    if args.command == "stop":
        result = await saga.run({"order": args.order}, saga_id=args.saga_id)
    elif args.command == "resume":
        result = await saga.resume_forward(
            args.saga_id,
            skip=args.skip,
            context=json.loads(args.context) if args.context else None,
            resumed_by=args.by,
        )
    else:
        result = await saga.continue_resumed(args.saga_id)
    return {"outcome": "ok", "context": {k: v for k, v in result.items() if "__" not in k}}


async def main(argv: list[str]) -> dict[str, Any]:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["stop", "resume", "continue", "status"])
    parser.add_argument("saga_id")
    parser.add_argument("order")
    parser.add_argument("--layout", choices=["classic", "unified"], required=True)
    parser.add_argument("--url", required=True, help="a SQLite path prefix or PostgreSQL URL")
    parser.add_argument("--journal", required=True)
    parser.add_argument("--keyed", action="store_true")
    parser.add_argument("--crash", default="")
    parser.add_argument("--skip", action="append", default=[])
    parser.add_argument("--context", default="")
    parser.add_argument("--by", default="ops")
    args = parser.parse_args(argv)
    async with AsyncExitStack() as stack:
        layout = await _stores(args, stack)
        try:
            return await _command(args, layout)
        except SagaFailedError as failure:
            cause = failure.__cause__
            return {
                "outcome": "failed",
                "status": failure.status.value,
                "cause": type(cause).__name__ if cause else None,
            }
        except Exception as error:  # noqa: BLE001 - the outcome is the test's to judge
            return {"outcome": "refused", "error": type(error).__name__, "message": str(error)}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main(sys.argv[1:])), default=str))  # noqa: T201
