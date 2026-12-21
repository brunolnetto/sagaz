"""Local (Docker Compose) deployment initialization.

Every mode copies a compose file shipped under ``sagaz/deployment/resources/local``:

- ``local/<broker>/``: PostgreSQL, the broker, Prometheus and Grafana;
- ``local/postgres/`` (HA): primary + replica + PgBouncer pools, Redis, Prometheus and Grafana;
- dev mode: only the broker service of ``local/<broker>/``, so the images match.

Without observability the Prometheus and Grafana services are left out of the copy.
"""

from pathlib import Path
from typing import Any

import click
import yaml

from sagaz.cli._deploy_resources import _copy_dir_resource, _copy_resource, _resources

try:
    from rich.console import Console

    console: Console | None = Console()
except ImportError:
    console = None

BROKERS = ("redis", "rabbitmq", "kafka")
HA_DIR = "local/postgres"
# The presets mount the dashboards shipped for Kubernetes; a copy gets its own.
DASHBOARDS = "k8s/monitoring/dashboards"
COPIED_DASHBOARDS = "monitoring/grafana/dashboards"
OBSERVABILITY_SERVICES = ("prometheus", "grafana")


def _init_local(
    broker: str,
    with_observability: bool,
    with_ha: bool = False,
    oltp_storage: str = "postgresql",
    outbox_storage: str = "same",
    dev_mode: bool = False,
) -> None:
    """Create local Docker Compose setup."""
    broker = _broker_or_default(broker)
    _log_local_init_start(broker, with_ha, oltp_storage, dev_mode)

    # 1. Create docker-compose.yaml
    _init_docker_compose(broker, with_ha, with_observability, dev_mode)

    # 2. Copy the monitoring folder the Prometheus and Grafana services mount
    if with_observability:
        _init_monitoring(broker, with_ha)

    _log_local_init_complete(with_observability, with_ha, dev_mode, outbox_storage)


def _broker_or_default(broker: str) -> str:
    """Return ``broker`` when a local template exists for it, else ``redis``."""
    return broker if broker in BROKERS else "redis"


def _log_local_init_start(broker: str, with_ha: bool, oltp_storage: str, dev_mode: bool) -> None:
    """Log the start of local initialization."""
    if not console:
        return

    if dev_mode:
        console.print(
            "Creating [bold yellow]in-memory development[/bold yellow] environment"
            " (broker only, storage in memory)..."
        )
    elif with_ha:
        console.print(
            "Creating local HA PostgreSQL environment with [bold green]primary +"
            " replica + PgBouncer[/bold green]..."
        )
    else:
        msg = (
            f"Creating local development environment (storage:"
            f" [bold green]{oltp_storage}[/bold green], broker:"
            f" [bold green]{broker}[/bold green])..."
        )
        console.print(msg)


def _init_docker_compose(
    broker: str,
    with_ha: bool,
    with_observability: bool = True,
    dev_mode: bool = False,
) -> None:
    """Initialize docker-compose.yaml with optional overwrite confirmation."""
    target = "docker-compose.yaml"

    if Path(target).exists() and not click.confirm(f"{target} already exists. Overwrite?"):
        click.echo(f"Skipping {target}")
        return

    _copy_docker_compose_files(broker, with_ha, with_observability, dev_mode)


def _copy_docker_compose_files(
    broker: str,
    with_ha: bool,
    with_observability: bool = True,
    dev_mode: bool = False,
) -> None:
    """Copy the appropriate docker-compose files."""
    if dev_mode:
        _create_inmemory_docker_compose(broker, with_observability)
        return

    if with_ha:
        _copy_resource(f"{HA_DIR}/docker-compose.yaml", "docker-compose.yaml")
        _point_at_copied_dashboards(Path("docker-compose.yaml"))
        _copy_resource(f"{HA_DIR}/init-primary.sh", "init-primary.sh")
        _copy_resource(f"{HA_DIR}/init-extensions.sql", "init-extensions.sql")
    else:
        _copy_resource(f"local/{broker}/docker-compose.yaml", "docker-compose.yaml")
        _point_at_copied_dashboards(Path("docker-compose.yaml"))

    if not with_observability:
        _drop_observability_services(Path("docker-compose.yaml"))


def _point_at_copied_dashboards(target: Path) -> None:
    """Mount the dashboards ``_init_monitoring`` copies, not the package's k8s tree."""
    text = target.read_text(encoding="utf-8")
    target.write_text(text.replace(f"../../{DASHBOARDS}", f"./{COPIED_DASHBOARDS}"), "utf-8")


def _load_compose(resource_path: str) -> dict[str, Any]:
    """Parse a compose file shipped under the resources tree."""
    text = _resources().joinpath(resource_path).read_text(encoding="utf-8")
    compose: dict[str, Any] = yaml.safe_load(text)
    return compose


def _write_compose(compose: dict[str, Any], target: Path) -> None:
    target.write_text(yaml.safe_dump(compose, sort_keys=False), encoding="utf-8")


def _drop_observability_services(target: Path) -> None:
    """Remove Prometheus, Grafana and the volumes only they used from a copied compose."""
    compose = yaml.safe_load(target.read_text(encoding="utf-8"))
    services = compose["services"]
    for name in OBSERVABILITY_SERVICES:
        services.pop(name, None)

    used = {
        str(volume).split(":", 1)[0]
        for service in services.values()
        for volume in service.get("volumes", [])
    }
    volumes = {name: spec for name, spec in (compose.get("volumes") or {}).items() if name in used}
    if volumes:
        compose["volumes"] = volumes
    else:
        compose.pop("volumes", None)
    _write_compose(compose, target)


def _create_inmemory_docker_compose(broker: str, with_observability: bool = False) -> None:
    """Create a docker-compose.yaml with the broker only (storage runs in memory).

    With observability, Prometheus and Grafana from the same preset are added.
    """
    broker = _broker_or_default(broker)
    source = _load_compose(f"local/{broker}/docker-compose.yaml")["services"]

    services = {broker: source[broker]}
    if with_observability:
        services.update({name: source[name] for name in OBSERVABILITY_SERVICES})

    _write_compose({"services": services}, Path("docker-compose.yaml"))
    click.echo("  CREATE docker-compose.yaml")


def _init_monitoring(broker: str, with_ha: bool) -> None:
    """Copy monitoring configuration."""
    preset = HA_DIR if with_ha else f"local/{_broker_or_default(broker)}"
    _copy_dir_resource(f"{preset}/monitoring", "monitoring")
    _copy_dir_resource(DASHBOARDS, COPIED_DASHBOARDS, required=True)


def _log_local_init_complete(
    with_observability: bool, with_ha: bool, dev_mode: bool, outbox_storage: str = "same"
) -> None:
    """Log completion message for local initialization."""
    if not console:
        return

    console.print("\n[bold green]Deployment setup complete![/bold green]")

    if dev_mode:
        console.print("\n[bold yellow]Development Mode Active:[/bold yellow]")
        console.print("  - OLTP and Outbox storage run [bold]in-memory[/bold]")
        console.print("  - No data persistence between restarts")
        console.print("  - Fastest startup, ideal for testing")

    if outbox_storage == "postgresql":
        console.print(
            "\n[bold yellow]Separate outbox database:[/bold yellow] the compose file runs"
            " one PostgreSQL. Create the outbox database yourself and set"
            " [cyan]outbox_url[/cyan] in sagaz.yaml."
        )

    console.print("\nNext steps:")
    console.print("  1. Run [bold cyan]sagaz dev[/bold cyan] to start the services")
    console.print("  2. Check status with [bold cyan]sagaz status[/bold cyan]")
    if with_observability:
        console.print("  3. Open monitoring at http://localhost:3000")
    if with_ha:
        console.print("\n[bold yellow]HA PostgreSQL Info:[/bold yellow]")
        console.print("  - Primary (writes): localhost:5432")
        console.print("  - Replica (reads): localhost:5433")
        console.print("  - PgBouncer-RW: localhost:6432")
        console.print("  - PgBouncer-RO: localhost:6433")
