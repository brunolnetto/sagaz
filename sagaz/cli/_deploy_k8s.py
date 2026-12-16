"""Kubernetes deployment initialization."""

import shutil
from pathlib import Path

import click

from sagaz.cli._deploy_resources import _copy_dir_resource, _copy_resource

try:
    from rich.console import Console

    console: Console | None = Console()
except ImportError:
    console = None


def _init_k8s(
    with_observability: bool,
    with_benchmarks: bool,
    with_ha: bool = False,
    oltp_storage: str = "postgresql",
    outbox_storage: str = "same",
) -> None:
    """Copy Kubernetes manifests from the library to ``./k8s``.

    The layout of ``sagaz/deployment/resources/k8s`` is kept, so ``kubectl apply -k``
    works on ``k8s/base``, ``k8s/database/{simple,ha}`` and ``k8s/monitoring``. The
    message broker is external: its address goes in the ``sagaz-broker-credentials``
    Secret of ``k8s/base/secrets.yaml``.
    """
    _log_k8s_init_start(with_ha, oltp_storage)

    if not _prepare_k8s_directory():
        return

    try:
        _copy_k8s_manifests(with_ha, oltp_storage)
        _copy_k8s_observability(with_observability)
        _copy_k8s_benchmarks(with_benchmarks)
        _log_k8s_init_complete(with_ha, outbox_storage)
    except OSError as e:
        click.echo(f"Error copying manifests: {e}")


def _log_k8s_init_start(with_ha: bool, oltp_storage: str) -> None:
    """Log the start of K8s initialization."""
    if not console:
        return
    ha_msg = " with [bold yellow]HA PostgreSQL[/bold yellow]" if with_ha else ""
    console.print(
        f"Copying Kubernetes manifests{ha_msg} (storage:"
        f" [bold cyan]{oltp_storage}[/bold cyan]) to"
        f" [bold cyan]./k8s[/bold cyan]..."
    )


def _prepare_k8s_directory() -> bool:
    """Prepare k8s directory, prompting for overwrite if exists. Returns False to abort."""
    if Path("k8s").exists():
        if not click.confirm(
            "Directory [bold yellow]k8s/[/bold yellow] already exists. Overwrite?"
        ):
            click.echo("Aborted.")
            return False
        shutil.rmtree("k8s")
    Path("k8s").mkdir(exist_ok=True)
    return True


def _copy_k8s_manifests(with_ha: bool, oltp_storage: str = "postgresql") -> None:
    """Copy the base kustomization, the database variant and the migration job."""
    _copy_dir_resource("k8s/base", "k8s/base", required=True)

    if oltp_storage != "postgresql":
        click.echo(f"  SKIP k8s/database ({oltp_storage} storage needs no PostgreSQL)")
        return

    variant = "ha" if with_ha else "simple"
    _copy_dir_resource(f"k8s/database/{variant}", f"k8s/database/{variant}", required=True)
    _copy_resource("k8s/jobs/migration-job.yaml", "k8s/jobs/migration-job.yaml")


def _copy_k8s_observability(with_observability: bool) -> None:
    """Copy the k8s/monitoring kustomization (Prometheus rules, Grafana, Loki) if enabled."""
    if with_observability:
        _copy_dir_resource("k8s/monitoring", "k8s/monitoring", required=True)
    else:
        click.echo("  SKIP k8s/monitoring (observability disabled)")


def _copy_k8s_benchmarks(with_benchmarks: bool) -> None:
    """Copy K8s benchmark configs if enabled."""
    if with_benchmarks:
        _create_k8s_benchmark_config()
    else:
        click.echo("  SKIP k8s/benchmark (use --with-benchmarks to include)")


def _log_k8s_init_complete(with_ha: bool, outbox_storage: str = "same") -> None:
    """Log completion message for K8s initialization."""
    if not console:
        return

    console.print("[bold green]Kubernetes manifests copied successfully![/bold green]")
    console.print(
        "\n[bold yellow]Message broker:[/bold yellow] not deployed by these manifests."
        " Set its address in the sagaz-broker-credentials Secret (k8s/base/secrets.yaml)"
        " and BROKER_TYPE in k8s/base/outbox-worker.yaml."
    )
    if outbox_storage == "postgresql":
        console.print(
            "[bold yellow]Separate outbox database:[/bold yellow] not deployed either;"
            " point the connection-string of sagaz-db-credentials at it."
        )
    if with_ha:
        console.print("\n[bold yellow]HA PostgreSQL Services:[/bold yellow]")
        console.print("  - postgresql-primary:5432 (write traffic)")
        console.print("  - postgresql-read:5432 (read traffic, load-balanced)")
        console.print("  - pgbouncer-rw:6432 (write pool)")
        console.print("  - pgbouncer-ro:6433 (read pool)")


def _create_k8s_benchmark_config() -> None:
    """Create Kubernetes benchmark job configuration."""
    Path("k8s/benchmark").mkdir(parents=True, exist_ok=True)

    benchmark_job = """apiVersion: batch/v1
kind: Job
metadata:
  name: sagaz-benchmark
  namespace: sagaz
spec:
  template:
    spec:
      containers:
      - name: benchmark
        image: sagaz/sagaz:latest
        command: ["python", "-m", "pytest"]
        args:
          - "tests/test_performance.py"
          - "-v"
          - "-m"
          - "performance"
          - "--tb=short"
        env:
        - name: DATABASE_URL
          valueFrom:
            secretKeyRef:
              name: sagaz-db-credentials
              key: connection-string
        - name: REDIS_URL
          valueFrom:
            secretKeyRef:
              name: sagaz-secrets
              key: redis-url
      restartPolicy: Never
  backoffLimit: 1
"""
    Path("k8s/benchmark/job.yaml").write_text(benchmark_job)
    click.echo("  CREATE k8s/benchmark/job.yaml")

    # Create stress test job
    stress_job = """apiVersion: batch/v1
kind: Job
metadata:
  name: sagaz-stress-test
  namespace: sagaz
spec:
  template:
    spec:
      containers:
      - name: stress
        image: sagaz/sagaz:latest
        command: ["python", "-m", "pytest"]
        args:
          - "tests/test_performance.py"
          - "-v"
          - "-m"
          - "stress"
          - "--tb=short"
        resources:
          requests:
            memory: "512Mi"
            cpu: "500m"
          limits:
            memory: "2Gi"
            cpu: "2"
      restartPolicy: Never
  backoffLimit: 1
"""
    Path("k8s/benchmark/stress-job.yaml").write_text(stress_job)
    click.echo("  CREATE k8s/benchmark/stress-job.yaml")
