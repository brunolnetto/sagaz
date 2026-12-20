"""Hybrid deployment and local benchmark initialization."""

from pathlib import Path

import click

try:
    from rich.console import Console

    console: Console | None = Console()
except ImportError:
    console = None


def _init_hybrid(
    broker: str, oltp_storage: str = "postgresql", outbox_storage: str = "same"
) -> None:
    """Create hybrid deployment configuration."""
    if console:
        console.print("Creating hybrid deployment configuration...")

    Path("hybrid").mkdir(exist_ok=True)

    # Create hybrid config explaining the setup
    readme = f"""# Hybrid Deployment Configuration

This directory contains configuration for a hybrid Sagaz deployment where:
- **OLTP Storage ({oltp_storage})**: Runs locally or on-premise
- **Message Broker ({broker})**: Cloud-managed service
- **Workers**: Kubernetes or local Docker

## Architecture

```
┌─────────────────┐     ┌─────────────────────────┐
│  On-Premise     │     │        Cloud            │
│                 │     │                         │
│  ┌───────────┐  │     │  ┌─────────────────┐    │
│  │ {oltp_storage:11s}│◄─┼─────┼──│  Message Broker │    │
│  └───────────┘  │     │  │  (managed)      │    │
│                 │     │  └────────┬────────┘    │
│  ┌───────────┐  │     │           │             │
│  │  Workers  │◄─┼─────┼───────────┘             │
│  │  (Docker) │  │     │                         │
│  └───────────┘  │     │  ┌─────────────────┐    │
│                 │     │  │  Kubernetes GKE │    │
│                 │     │  │  Workers (opt)  │    │
│                 │     │  └─────────────────┘    │
└─────────────────┘     └─────────────────────────┘
```

## Configuration

Edit `hybrid.env` with your cloud broker credentials.
"""
    Path("hybrid/README.md").write_text(readme, encoding="utf-8")
    click.echo("  CREATE hybrid/README.md")

    # Create hybrid docker-compose based on storage type
    if oltp_storage == "postgresql":
        compose = _hybrid_compose(broker, separate_outbox=outbox_storage == "postgresql")
        Path("hybrid/docker-compose.yaml").write_text(compose)
        click.echo("  CREATE hybrid/docker-compose.yaml")

    # Create environment template
    env = f"""# Hybrid Deployment Environment
# Cloud-managed broker credentials

BROKER_URL={
        "redis://your-cloud-redis:6379"
        if broker == "redis"
        else "kafka://your-cloud-kafka:9092"
        if broker == "kafka"
        else "amqp://user:pass@your-cloud-rabbitmq:5672"
    }
"""
    Path("hybrid/hybrid.env").write_text(env)
    click.echo("  CREATE hybrid/hybrid.env")

    if console:
        console.print("\n[bold green]Hybrid setup complete![/bold green]")
        console.print("Next steps:")
        console.print("  1. Edit [bold cyan]hybrid/hybrid.env[/bold cyan] with cloud credentials")
        console.print("  2. Run [bold cyan]cd hybrid && docker compose up[/bold cyan]")


_POSTGRES_SERVICE = """  {name}:
    image: postgres:15
    environment:
      POSTGRES_USER: sagaz
      POSTGRES_PASSWORD: sagaz
      POSTGRES_DB: {database}
    ports:
      - "{port}:5432"
    volumes:
      - {name}_data:/var/lib/postgresql/data
"""


def _hybrid_compose(broker: str, *, separate_outbox: bool) -> str:
    """The compose file: local PostgreSQL, the worker, and a cloud broker.

    The worker's ``DATABASE_URL`` is the database holding the outbox table: the separate
    outbox database when one is chosen, the saga database otherwise (#954).
    """
    databases = [("postgres", "sagaz", 5432)]
    if separate_outbox:
        databases.append(("outbox-postgres", "sagaz_outbox", 5433))
    services = "\n".join(
        _POSTGRES_SERVICE.format(name=name, database=database, port=port)
        for name, database, port in databases
    )
    outbox_host, outbox_database, _ = databases[-1]
    database_url = f"postgresql://sagaz:sagaz@{outbox_host}:5432/{outbox_database}"
    volumes = "".join(f"  {name}_data:\n" for name, _, _ in databases)
    return f"""version: '3.8'

# Hybrid: Local Postgres + Cloud Broker
# Set BROKER_URL in environment

services:
{services}
  worker:
    build: .
    environment:
      DATABASE_URL: {database_url}  # the database holding the outbox table
      BROKER_TYPE: {broker}
      BROKER_URL: ${{BROKER_URL}}  # Set from environment
      METRICS_PORT: 8000  # /metrics, /health/live, /health/ready
    depends_on:
      - {outbox_host}
    ports:
      - "8000:8000"

volumes:
{volumes}"""


def _init_benchmarks() -> None:
    """Create local benchmark configuration."""
    Path("benchmarks").mkdir(exist_ok=True)

    benchmark_script = """#!/bin/bash
# Sagaz Benchmark Runner

set -e

echo "=============================================="
echo "       Sagaz Performance Benchmark"
echo "=============================================="

# Parse arguments
PROFILE="${1:-local}"

case $PROFILE in
    local)
        echo "Running LOCAL profile (fast, development)"
        pytest tests/test_performance.py -v -m "performance and not slow" --tb=short
        ;;
    production)
        echo "Running PRODUCTION profile (comprehensive)"
        pytest tests/test_performance.py -v -m "performance" --tb=short
        ;;
    stress)
        echo "Running STRESS profile (high concurrency)"
        pytest tests/test_performance.py -v -m "stress" --tb=short
        ;;
    full)
        echo "Running FULL profile (all tests)"
        pytest tests/test_performance.py -v --tb=short
        ;;
    *)
        echo "Usage: $0 {local|production|stress|full}"
        exit 1
        ;;
esac

echo ""
echo "Benchmark complete!"
"""
    Path("benchmarks/run.sh").write_text(benchmark_script)
    Path("benchmarks/run.sh").chmod(0o755)
    click.echo("  CREATE benchmarks/run.sh")
