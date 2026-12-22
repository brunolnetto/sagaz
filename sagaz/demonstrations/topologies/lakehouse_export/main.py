#!/usr/bin/env python3
"""
Lakehouse: the saga log exported to Fluss, tiered to Iceberg, and summarised

Order sagas record on a unified saga log in a SQLite file. An exporter reads the log from
a cursor and writes each committed event to a Fluss table, at least once and in order per
transaction; Flink's tiering job then copies the table to Iceberg, on S3 storage. The
same flow summary the embedded analytics compute is then read from Iceberg.

Template: ``sagaz/deployment/resources/local/lakehouse/`` (Fluss: ``zookeeper``,
``coordinator-server``, ``tablet-server``; the tiering job: ``jobmanager``,
``taskmanager``; an Iceberg catalog in ``catalog``; S3 storage in ``rustfs``), with the
tiering job submitted. Topology: "Fluss + Flink + Iceberg" in
``docs/infrastructure/topologies.md``. Needs the ``fluss`` and ``iceberg`` extras (pyfluss
supports Python 3.12 and earlier).

Usage:
    cd sagaz/deployment/resources/local/lakehouse && ./fetch-jars.sh \\
        && docker compose up -d --wait && docker compose exec jobmanager /opt/flink/tiering.sh
    sagaz demo run lakehouse_export
"""

from __future__ import annotations

import asyncio
import os
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sagaz.demonstrations.topologies._template import (
    check,
    eventually,
    intro,
    quiet,
    run_orders,
    unique,
)

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.storage.saga_log._model import ExportedEvent

BOOTSTRAP = os.getenv("SAGAZ_FLUSS_BOOTSTRAP", "localhost:9124")
CATALOG = {
    "type": "sql",
    "uri": os.getenv(
        "SAGAZ_ICEBERG_URI", "postgresql+psycopg2://iceberg:iceberg@localhost:15433/iceberg"
    ),
    "s3.endpoint": os.getenv("SAGAZ_S3_ENDPOINT", "http://localhost:9000"),
    "s3.access-key-id": "rustfsadmin",
    "s3.secret-access-key": "rustfsadmin",
    "s3.region": "us-east-1",
    "s3.force-virtual-addressing": "false",
}
ORDERS = 5  # pairs of orders: one completes, one compensates


async def committed_ids(log: SagaLogStore) -> set[str]:
    """The ids of every committed event of *log*."""
    from sagaz.core.tenant import system_scope

    ids: set[str] = set()
    position = None
    with system_scope():
        while batch := await log.read_committed(position, 1000):
            ids |= {e.event.event_id for e in batch.events}
            position = batch.position
    return ids


def iceberg_rows(table: str, expected: int) -> list[dict[str, Any]] | None:
    """The rows of *table* in Iceberg, once it holds *expected* of them."""
    from sagaz.integrations.iceberg_metrics import IcebergLogSource

    rows = IcebergLogSource(dict(CATALOG), table, catalog_name="iceberg").read().to_pylist()
    return rows if len(rows) >= expected else None


async def export(path: str, table: str) -> int:
    """Run the orders on a SQLite log and export it to Fluss; return how many events."""
    from sagaz.core.storage.saga_log import SagaLogExporter, SagaLogReader
    from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
    from sagaz.integrations.fluss import FlussSink

    class CountingSink(FlussSink):
        """A Fluss sink that remembers which events it wrote."""

        exported: set[str]

        async def write(self, events: list[ExportedEvent]) -> None:
            await super().write(events)
            self.exported.update(e.event.event_id for e in events)

    log = SQLiteSagaLogStore(path)
    sink = CountingSink(BOOTSTRAP, table, freshness="10s", timeout=5)
    exported: set[str] = set()
    sink.exported = exported
    exporter = SagaLogExporter(SagaLogReader(log, "demo"), sink, poll_interval=0.05)
    try:
        await exporter.start()
        print(f"1. Run {2 * ORDERS} orders on the saga log in {Path(path).name}:")
        config = quiet(storage_layout="unified", saga_log=log)
        for _ in range(ORDERS):
            await run_orders(config, unique("lake"))
        ids = await committed_ids(log)
        print("2. The exporter writes every committed event to Fluss:")

        async def caught_up() -> bool | None:
            return True if ids <= exported else None

        await eventually(caught_up, "the exporter to catch up")
        check(True, f"{len(ids)} events reached the Fluss table {table}")
        return len(ids)
    finally:
        await exporter.close()
        await log.close()


async def _run() -> None:
    """Export a saga log to Fluss, wait for Iceberg, and read the flow summary there."""
    import pyarrow as pa

    from sagaz.integrations.iceberg_metrics import flow_summary

    intro("Lakehouse export", "lakehouse", "Fluss, Flink's tiering job, an Iceberg catalog, S3")
    table = f"sagaz.saga_log_demo_{int(time.time())}"
    with tempfile.TemporaryDirectory() as folder:
        count = await export(str(Path(folder) / "log.db"), table)
    print("3. Flink tiers the table to Iceberg:")

    async def tiered() -> list[dict[str, Any]] | None:
        return await asyncio.to_thread(iceberg_rows, table, count)

    rows = await eventually(tiered, "the Iceberg table", timeout=300)
    check(len(rows) == count, f"Iceberg holds the {count} events, once each")
    print("4. The flow summary, read from Iceberg:")
    for row in flow_summary(pa.Table.from_pylist(rows)):
        print(f"  {row}")


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
