"""
Sagaz CLI — Storage Migration Commands.

Provides commands to migrate saga and outbox data between different
storage backends (memory → Redis, PostgreSQL → Redis, etc.).

See sagaz.core.storage.transfer for the underlying transfer service.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Mapping

import click

from sagaz.core.storage import create_storage_manager
from sagaz.core.storage.migration import SagaStorageMigrator
from sagaz.core.tenant import system_scope


@click.group("migrate")
def migrate_cmd() -> None:
    """Migrate saga and outbox data between storage backends."""


@migrate_cmd.command("run")
@click.option("--source", required=True, help="Source storage backend URL.")
@click.option("--target", required=True, help="Target storage backend URL.")
@click.option(
    "--batch-size",
    default=100,
    show_default=True,
    type=click.IntRange(min=1),
    help="Batch size for migration.",
)
@click.option("--validate", is_flag=True, default=False, help="Validate data after transfer.")
@click.option(
    "--on-error",
    type=click.Choice(["abort", "skip", "retry"]),
    default="abort",
    show_default=True,
    help="Error handling strategy.",
)
@click.option("--dry-run", is_flag=True, default=False, help="Preview actions without executing.")
def migrate_run(
    source: str,
    target: str,
    batch_size: int,
    validate: bool,
    on_error: str,
    dry_run: bool,
) -> None:
    """Transfer all saga and outbox data from SOURCE to TARGET backend.

    Every tenant is migrated, each record into its own tenant.
    """
    if dry_run:
        click.echo(f"[dry-run] Would migrate from {source} to {target}.")
        click.echo(f"[dry-run] batch_size={batch_size}, validate={validate}, on_error={on_error}")
        return

    async def _run() -> None:
        click.echo(f"Starting migration from {source} → {target} …")
        click.echo(f"  batch_size={batch_size}, validate={validate}, on_error={on_error}")

        async with create_storage_manager(url=source) as source_manager:
            async with create_storage_manager(url=target) as target_manager:
                migrator = SagaStorageMigrator(source_manager, target_manager)
                result = await migrator.migrate(
                    dry_run=False,
                    batch_size=batch_size,
                    on_error=on_error,
                )

                click.echo(
                    "Migration result: "
                    f"sagas={result.sagas_transferred} (failed={result.sagas_failed}), "
                    f"events={result.events_transferred} (failed={result.events_failed})"
                )

                if validate:
                    verification = await migrator.verify()
                    status = "passed" if verification.ok else "failed"
                    click.echo(
                        "Verification "
                        f"{status}: sagas {verification.source_sagas}->{verification.dest_sagas}, "
                        f"events {verification.source_events}->{verification.dest_events}"
                    )
                    if not verification.ok:
                        msg = "Migration verification failed."
                        raise click.ClickException(msg)

                if not result.success:
                    msg = "Migration completed with failures."
                    raise click.ClickException(msg)

                click.echo("Migration complete.")

    # Infrastructure command: span every tenant (ADR-020).
    with system_scope():
        asyncio.run(_run())


@migrate_cmd.command("status")
@click.option("--source", required=True, help="Source storage backend URL.")
def migrate_status(source: str) -> None:
    """Show the current record counts in SOURCE backend, across all tenants."""

    async def _run() -> None:
        click.echo(f"Fetching record counts from {source} …")
        async with create_storage_manager(url=source) as manager:
            saga_count = await manager.saga.count()
            event_count = await manager.outbox.count()
            click.echo(f"  sagas={saga_count}")
            click.echo(f"  outbox_events={event_count}")

    # Infrastructure command: span every tenant (ADR-020).
    with system_scope():
        asyncio.run(_run())


@migrate_cmd.command("unify")
@click.option("--source", required=True, help="Storage URL holding the classic layout.")
@click.option(
    "--target",
    default=None,
    help="Saga log URL to write to (default: the source database).",
)
@click.option("--dry-run", is_flag=True, default=False, help="Count, do not write.")
@click.option(
    "--batch-size",
    type=click.IntRange(min=1),
    default=1000,
    show_default=True,
    help="Rows read from each old table per query.",
)
@click.option(
    "--verify/--no-verify",
    default=True,
    show_default=True,
    help="After copying, check that everything is in the log; exit 1 if not.",
)
def migrate_unify(
    source: str, target: str | None, dry_run: bool, batch_size: int, verify: bool
) -> None:
    """Copy the classic storage layout into the unified saga log (ADR-041).

    Reads sagas and steps, the tracker's choreography records, the event store,
    choreography participant state, consumer inboxes and snapshots, a batch at a time.
    The old tables are not changed. Running it again adds only what is missing and
    overwrites nothing in the log, so a run that stopped part way is finished by running
    it again, and rows 3.0 changed since are kept (and listed). Progress goes to stderr.
    """
    from sagaz.core.storage.saga_log import create_saga_log_store
    from sagaz.core.storage.saga_log.migrate import check, open_old_tables, unify

    def progress(kind: str, count: int) -> None:
        click.echo(f"  ... {kind}: {count}", err=True)

    async def _run() -> int:
        old_tables = open_old_tables(source, batch_size)
        async with (
            create_storage_manager(url=source) as manager,
            create_saga_log_store(target or source) as log,
        ):
            report = await unify(manager.saga, log, old_tables, dry_run=dry_run, progress=progress)
            _print_report(report.counts, dry_run, target or source)
            _print_kept(report.kept)
            if dry_run or not verify:
                return 0
            missing = await check(manager.saga, log, old_tables)
        return _print_check(missing)

    sys.exit(asyncio.run(_run()))


def _print_report(counts: Mapping[str, int], dry_run: bool, where: str) -> None:
    click.echo(f"{'Would copy' if dry_run else 'Copied'} into the unified saga log ({where}):")
    for kind, count in sorted(counts.items()):
        click.echo(f"  {kind}: {count}")
    if not counts:
        click.echo("  nothing to migrate")


def _print_kept(kept: Mapping[str, int]) -> None:
    if not kept:
        return
    click.echo("Already in the log with other values, left as they are (3.0 wrote them):")
    for kind, count in sorted(kept.items()):
        click.echo(f"  {kind}: {count}")


def _print_check(missing: Mapping[str, int]) -> int:
    if not missing:
        click.echo("Checked: every item is in the unified saga log.")
        return 0
    click.echo("Missing from the unified saga log after the copy:", err=True)
    for kind, count in sorted(missing.items()):
        click.echo(f"  {kind}: {count}", err=True)
    click.echo("Run it again to finish the copy; the old tables are untouched.", err=True)
    return 1
