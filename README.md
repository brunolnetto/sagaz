# Sagaz - Production-Ready Saga Pattern for Python

[![codecov](https://codecov.io/gh/brunolnetto/sagaz/branch/main/graph/badge.svg)](https://codecov.io/gh/brunolnetto/sagaz)
[![Tests](https://github.com/brunolnetto/sagaz/actions/workflows/test-gates.yml/badge.svg?branch=main)](https://github.com/brunolnetto/sagaz/actions/workflows/test-gates.yml)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/brunolnetto/sagaz/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/sagaz.svg)](https://pypi.org/project/sagaz/)
[![Docs](https://readthedocs.org/projects/sagaz/badge/?version=latest)](https://sagaz.readthedocs.io/en/latest/)

**Enterprise-grade distributed transaction orchestration with transactional event delivery.**

---

## Features

### Core Saga Pattern
- **Sequential & Parallel (DAG) execution** - Optimize throughput with dependency graphs
- **Automatic compensation** - Rollback on failures with transaction safety
- **Three failure strategies** - FAIL_FAST, WAIT_ALL, FAIL_FAST_WITH_GRACE
- **Retry logic** - Exponential backoff with configurable limits
- **Timeout protection** - Per-step and global timeouts
- **Idempotency support** - Safe retries and recovery

### Transactional Outbox Pattern
- **Transactional publishing** - Events are stored with your data and published at least once
- **Optimistic sending** - 10x latency improvement (<10ms)
- **Consumer inbox** - A redelivered event is skipped; its claim commits with the handler's writes
- **Multiple brokers** - Redis Streams, Kafka, RabbitMQ, or in-memory
- **Dead letter queue** - Automatic failure handling
- **Worker auto-scaling** - Kubernetes HPA support

### Configuration & Developer Experience
- **Unified SagaConfig** - Single config for storage, broker, observability
- **Environment variables** - 12-factor app support via `SagaConfig.from_env()`
- **Mermaid diagrams** - `saga.to_mermaid()` for flowchart visualization
- **Connected graph validation** - Enforces single connected component in DAG sagas
- **Global configuration** - Configure once, all sagas inherit
- **Type-safe instances** - Real storage/broker instances, not brittle strings

### Choreography & Event-Driven Sagas
- **Choreographed sagas** - Participants react to events on a bus, with compensation requests and reports
- **Guarantees** - Idempotent delivery, tombstones for late events, deadlines, durable participant state
- **Tracker** - Status of every choreographed transaction, with stalled-transaction detection

### Unified Saga Log
- **One OLTP model** - Orchestrated and choreographed sagas in the same append-only log, shareable between services
- **Atomic publication** - Choreography state and events written together, delivered through the outbox
- **Per-participant write policies** - PostgreSQL row-level security per tenant and per service role
- **Event sourcing** - Rebuild any saga from its events, with snapshots and replay

### Multi-Tenancy & Multi-Region
- **Tenant isolation** - Tenant scope on every store, with PostgreSQL row-level security
- **Multi-region routing** - Step affinity, data residency, and same-jurisdiction failover

### Analytics
- **Embedded pipeline** - DuckDB reports over the saga log (`sagaz[analytics]`), served by `sagaz monitor`
- **Streaming and history** - Export the log to Apache Fluss, tiered to Apache Iceberg (`sagaz[fluss]`)
- **Flink SQL reports** - `sagaz analytics flink-sql` over the Iceberg history
- **Prometheus metrics** - Flow summary from Iceberg (`sagaz[iceberg]`), with a Grafana dashboard

### Storage Backends
- **SQLite** - File-based persistence for local development and smaller deployments
- **PostgreSQL** - Production-grade with ACID guarantees
- **Redis** - High-performance storage backend
- **In-Memory** - Testing and development

### Monitoring & Operations
- **Prometheus metrics** - 40+ metrics exposed
- **OpenTelemetry tracing** - Distributed tracing support
- **Structured logging** - JSON logs with correlation IDs
- **Grafana dashboard** - Ready-to-import JSON template
- **Change data capture** - Outbox relay through PostgreSQL logical replication or Debezium
- **Kubernetes manifests** - Production-ready deployment
- **Health checks** - Liveness and readiness probes
- **Chaos engineering tests** - 12 resilience tests validating production readiness

---

## Installation

```bash
# Core library (includes the CLI)
pip install sagaz

# With SQLite persistence
pip install "sagaz[sqlite]"

# With PostgreSQL support
pip install "sagaz[postgres]"

# With Redis support
pip install "sagaz[redis]"

# With both PostgreSQL and Redis storage adapters
pip install "sagaz[storage]"

# With Kafka broker
pip install "sagaz[kafka]"

# Analytics: embedded (DuckDB), Fluss export, Iceberg metrics
pip install "sagaz[analytics]" "sagaz[fluss]" "sagaz[iceberg]"

# Change data capture (PostgreSQL logical replication, Debezium)
pip install "sagaz[cdc]"
```

### CLI Deployment Scenarios

The CLI is included in the core package; use it for your deployment scenario:

```bash
# Local development (Docker Compose)
sagaz init --local
sagaz dev

# Self-hosted/on-premise servers
sagaz init --selfhost

# Kubernetes (cloud-native)  
sagaz init --k8s

# Hybrid (local DB + cloud broker)
sagaz init --hybrid

# Run benchmarks
sagaz benchmark
sagaz benchmark --profile stress
```

### CLI Examples Browser

Explore and run built-in examples directly from the CLI:

```bash
# List all available examples
sagaz examples list

# Filter by industry (display or folder name)
sagaz examples list --domain consumer_goods
sagaz examples list --domain "Banking & Financial Services"

# Run a specific example
sagaz examples run retail_ecommerce/commerce/order_processing
sagaz examples run consumer_goods/product/product_recall

# Interactive selection menu
sagaz examples select
sagaz examples select --category ml
```

**Available Categories:**
- `ecommerce` - Order processing workflows
- `fintech` - Payment & trading systems  
- `healthcare` - Patient onboarding
- `integrations` - FastAPI, Flask, Django integration examples (requires `uv pip install uvicorn werkzeug asgiref`)
- `iot` - Device orchestration, smart grid
- `logistics` - Drone delivery
- `ml` - Training pipelines, federated learning
- `monitoring` - Metrics and observability
- `travel` - Booking systems

---

## Quick Start

`sagaz.Saga` (`from sagaz import Saga`) is the class to use. It supports two usage modes;
you choose one approach per saga, since mixing is not allowed. A failed `run()` raises
`SagaFailedError` (see the [quickstart](https://github.com/brunolnetto/sagaz/blob/main/docs/library/quickstart.md#3-when-a-saga-fails)).

### Mode 1: Declarative (Decorators)

Best for sagas defined as classes with clear step methods:

```python
from sagaz import Saga, action, compensate

class OrderSaga(Saga):
    saga_name = "order-processing"
    
    @action("reserve_inventory")
    async def reserve_inventory(self, ctx):
        inventory_id = await inventory_service.reserve(ctx["order_id"])
        return {"inventory_id": inventory_id}
    
    @compensate("reserve_inventory")
    async def release_inventory(self, ctx):
        await inventory_service.release(ctx["inventory_id"])
    
    @action("charge_payment", depends_on=["reserve_inventory"])
    async def charge_payment(self, ctx):
        return await payment_service.charge(ctx["amount"])

# Execute saga
saga = OrderSaga()
result = await saga.run({"order_id": "123", "amount": 99.99})
```

### Mode 2: Imperative (add_step)

Best for dynamic sagas or when steps are defined at runtime:

```python
from sagaz import Saga

# Create saga and add steps programmatically
saga = Saga(name="order-processing")

# Method chaining for fluent API
saga.add_step("validate", validate_order)
saga.add_step("reserve", reserve_inventory, release_inventory, depends_on=["validate"])
saga.add_step("charge", charge_payment, refund_payment, depends_on=["reserve"])
saga.add_step("ship", ship_order, depends_on=["charge"])

# Execute
result = await saga.run({"order_id": "123", "amount": 99.99})
```

> **Note:** You cannot mix both approaches. Once you use decorators, `add_step()` will raise an error, and vice versa.

> **Which `Saga`?** `sagaz.Saga`, the only one. The older `sagaz.core.saga.Saga`
> (`await add_step(...)`, `execute()` returning a `SagaResult`) was removed in 3.0:
> `sagaz.Saga` has everything it had, snapshot replay and `SagaOrchestrator` included. See
> [Migrating from the classic Saga](docs/releases/migrating-from-the-classic-saga.md).

### Transactional Outbox + Optimistic Sending

```python
from sagaz.core.outbox import OptimisticPublisher, OutboxWorker
from sagaz.core.storage.backends.postgresql import PostgreSQLOutboxStorage
from sagaz.core.outbox import KafkaBroker

# Setup
storage = PostgreSQLOutboxStorage("postgresql://localhost/db")
broker = KafkaBroker(bootstrap_servers="localhost:9092")
publisher = OptimisticPublisher(storage, broker, enabled=True)

# Publish event transactionally
async with db.transaction():
    await saga_storage.save(saga)
    await outbox_storage.insert(event)
    # Transaction committed

# Immediate publish (< 10ms)
await publisher.publish_after_commit(event)
# Falls back to worker if fails
```

### Consumer Inbox

```python
from sagaz.core.outbox import ConsumerInbox
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

# deduplicates in the saga log's saga_delivery table
inbox = ConsumerInbox(PostgreSQLSagaLogStore(dsn), consumer_name="order-service")

async def process_order(payload: dict, conn):
    # Written through the claim's transaction: committed with it, or not at all
    await conn.execute("INSERT INTO orders (id) VALUES ($1)", payload["order_id"])
    return {"order_id": payload["order_id"]}

result = await inbox.process_in_transaction(
    event_id=msg.headers['message_id'],
    source_topic=msg.topic,
    event_type="OrderCreated",
    payload=msg.value,
    handler=process_order
)  # None for an event already processed
await consumer.commit()  # ack only after the database commit
```

### Unified Configuration

```python
from sagaz import SagaConfig, configure, create_storage_manager  

# NEW: Unified StorageManager (recommended)
# Manages connection pooling for both saga and outbox storage
manager = create_storage_manager("postgresql://localhost/db")
await manager.initialize()

config = SagaConfig(
    storage_manager=manager,
    broker=KafkaBroker(bootstrap_servers="localhost:9092"),
    metrics=True,
)
configure(config)

# OR: Traditional separate configuration
config = SagaConfig(
    storage=PostgreSQLSagaStorage("postgresql://localhost/db"),
    broker=KafkaBroker(...),
    metrics=True,
)
configure(config)

# Or from environment variables (12-factor app)
config = SagaConfig.from_env()  # Reads SAGAZ_STORAGE_URL, etc.
```

### Mermaid Diagram Visualization

```python
from sagaz import Saga, action, compensate

class OrderSaga(Saga):
    saga_name = "order"
    
    @action("reserve")
    async def reserve(self, ctx): return {}
    
    @compensate("reserve")
    async def release(self, ctx): pass
    
    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx): return {}
    
    @compensate("charge")
    async def refund(self, ctx): pass

saga = OrderSaga()

# Generate Mermaid diagram with state markers
print(saga.to_mermaid())

# Visualize specific execution from storage
diagram = await saga.to_mermaid_with_execution(
    saga_id="abc-123",
    storage=PostgreSQLSagaStorage(...)
)
```

**Output:** State machine diagram with START/SUCCESS/ROLLED_BACK markers, color-coded paths (green=success, amber=compensation, red=failure), and execution trail highlighting.

---

## Kubernetes Deployment

```bash
# One-command deployment
kubectl create namespace sagaz
kubectl apply -f k8s/

# Deployed components:
# - PostgreSQL StatefulSet (20Gi persistent storage)
# - Outbox Worker Deployment (3-10 replicas with HPA)
# - Prometheus ServiceMonitor + 8 Alert Rules
# - Database Migration Job
```

**Features:**
- Auto-scaling based on pending events
- Zero-downtime rolling updates
- Built-in health checks
- Production security (non-root, read-only fs)
- Complete monitoring stack

See [`sagaz/deployment/resources/k8s/README.md`](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/k8s/README.md) for the detailed deployment guide.

---

## Monitoring

### Prometheus Metrics

```python
# Saga metrics
sagaz_saga_execution_total{status}
sagaz_saga_execution_duration_seconds
sagaz_saga_step_duration_seconds{step_name}

# Outbox metrics
sagaz_outbox_pending_events_total
sagaz_outbox_published_events_total
sagaz_outbox_optimistic_send_success_total
sagaz_inbox_duplicates_total
```

### Grafana Dashboard

Ready-to-import dashboards:

- **Sagas and outbox:** [`main-dashboard.json`](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/k8s/monitoring/dashboards/main-dashboard.json) and [`outbox-dashboard.json`](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/k8s/monitoring/dashboards/outbox-dashboard.json).
- **Saga flows from the Iceberg history:** ["Sagaz - Saga Flows"](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/local/lakehouse/grafana/dashboards/sagaz-flows.json).

### Grafana Alerts

- **OutboxHighLag** - >5000 pending events for 10min
- **OutboxWorkerDown** - No workers running
- **OutboxHighErrorRate** - >1% publish failures
- **OptimisticSendHighFailureRate** - >10% optimistic failures

---

## Chaos Engineering

Production readiness validated through deliberate failure injection.

The library includes comprehensive chaos engineering tests that verify system resilience:

### Test Categories

- **Worker Crash Recovery** - Workers can recover from crashes, no data loss
- **Database Connection Loss** - Graceful handling of DB failures with retry
- **Broker Downtime** - Messages not lost when broker unavailable
- **Network Partitions** - No duplicate processing under split-brain
- **Concurrent Failures** - System recovers from multiple simultaneous failures
- **Data Consistency** - Consistency guarantees maintained under chaos

### Run Chaos Tests

```bash
# Run all chaos engineering tests
pytest tests/integration/test_chaos_engineering.py -v -m chaos

# Test specific failure scenario
pytest tests/integration/test_chaos_engineering.py::TestWorkerCrashRecovery -v
```

**Key Findings:**
- No data loss even with 30% random failure rate
- Each event processed once with 5 concurrent workers
- Graceful handling of 50 events under extreme load
- Automatic recovery with exponential backoff

See [ADR-017](https://github.com/brunolnetto/sagaz/blob/main/docs/architecture/adr/adr-017-chaos-engineering.md) for the chaos engineering design.

---

## Documentation

**Read it at [sagaz.readthedocs.io](https://sagaz.readthedocs.io/en/latest/).** Start with the [tour](https://sagaz.readthedocs.io/en/latest/library/tour/): one feature per page, each with a short script that runs as shown. The [examples](https://sagaz.readthedocs.io/en/latest/library/examples/) are whole scenarios.

| Topic | Link |
|-------|------|
| **Documentation Home** | [docs/README.md](https://github.com/brunolnetto/sagaz/blob/main/docs/README.md) |
| **Configuration Guide** | [docs/library/configuration.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/configuration.md) |
| **DAG Pattern** | [project/archive/reports/compensation-graph-deep-dive.md](https://github.com/brunolnetto/sagaz/blob/develop/project/archive/reports/compensation-graph-deep-dive.md) |
| **Optimistic Sending** | [docs/library/messaging/optimistic-sending.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/messaging/optimistic-sending.md) |
| **Consumer Inbox** | [docs/library/messaging/consumer-inbox.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/messaging/consumer-inbox.md) |
| **Unified Saga Log** | [docs/library/state/unified-saga-log.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/state/unified-saga-log.md) |
| **Event Sourcing** | [docs/library/state/event-sourcing.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/state/event-sourcing.md) |
| **Multi-Tenancy** | [docs/library/orchestration/multi-tenancy.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/orchestration/multi-tenancy.md) |
| **Multi-Region** | [docs/library/orchestration/multi-region.md](https://github.com/brunolnetto/sagaz/blob/main/docs/library/orchestration/multi-region.md) |
| **Fluss & Iceberg Analytics** | [docs/operations/analytics.md](https://github.com/brunolnetto/sagaz/blob/main/docs/operations/analytics.md) |
| **Kubernetes Deploy** | [sagaz/deployment/resources/k8s/README.md](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/k8s/README.md) |
| **Observability Reference** | [docs/operations/observability.md](https://github.com/brunolnetto/sagaz/blob/main/docs/operations/observability.md) |
| **Architecture Decisions** | [docs/architecture/adr/README.md](https://github.com/brunolnetto/sagaz/blob/main/docs/architecture/adr/README.md) |
| **Changelog** | [docs/releases/changelog.md](https://github.com/brunolnetto/sagaz/blob/main/docs/releases/changelog.md) |

---

## Performance

| Operation | Latency | Notes |
|-----------|---------|-------|
| Saga execution | ~50ms | Baseline |
| Outbox polling | ~100ms | Baseline |
| Optimistic publish | <10ms | 10x faster |
| Inbox dedup check | <1ms | Sub-millisecond |

**Tested on:**
- PostgreSQL 16
- Kafka 3.x
- 4 CPU cores, 8GB RAM

---

## Production Stats

- **98% unit test coverage** (4,800+ passing tests), plus integration, chaos and lakehouse end-to-end suites
- **Type-safe** - Full type hints, checked with mypy
- **Small core** - Integrations are optional extras
- **Well-documented** - Comprehensive examples
- **Battle-tested** - Production-ready
- **Kubernetes-native** - Cloud-ready deployment
- **Mermaid visualization** - Auto-generated saga diagrams

---

## Development

```bash
# Clone repository
git clone https://github.com/brunolnetto/sagaz.git
cd sagaz

# Install dependencies (using uv)
uv sync --all-extras

# Run tests
uv run pytest

# With coverage
uv run pytest --cov=sagaz --cov-report=html
```

---

## License

MIT License - see [LICENSE](https://github.com/brunolnetto/sagaz/blob/main/LICENSE) file for details.

---

## Project Status

**Current Version**: 3.0.0 (December 2026)

**Recent releases:**
- **v3.0.0** - Removals: the saga log is the only record of a saga's state, on memory, SQLite, PostgreSQL and Redis; the classic storage layout, participant states, tracker records, ADR-033 event store backends and `consumer_inbox` are gone, and what 2.x deprecated is removed. `sagaz migrate unify` moves a 2.x database ([Migrating to 3.0](docs/releases/migrating-to-3.0.md))
- **v2.12.0** - Choreography map, signing & nesting: the map of a choreography across services (manifests, declared, registered and observed views, cycles, drift, `sagaz choreography map`), signed events, a saga as a node of another saga or of a participant, joins in the protocol, listeners off the hot path, and partitioned trackers on Redis and RabbitMQ
- **v2.11.0** - Deployment topologies: a local template for every topology that needs a service (CDC without Debezium, choreography on Kafka, RabbitMQ and Redpanda, a schema registry, partitioned trackers), each with a demonstration (`sagaz demo run ...`) that CI runs against it.
- **v2.10.0** - Choreography retries and joins: choreography handlers take a retry policy, a wait cap and compensations of a handler that started, and a participant can wait for several events of a transaction (`@on_all`), once, durably, within a window.
- **v2.9.0** - Orchestration resilience: a retry policy for steps, longer and capped compensation retries, compensations for steps that started, a worker that finishes sagas whose process died, a person deciding before a pivot, and trigger limits shared by every replica.
- **v2.8.0** - 3.0 preparation: deprecated CLI spellings and import paths warn, `sagaz migrate unify` reads in batches and checks its copy, and the 3.0 cutover and public class names are inventoried.
- **v2.7.1** - Saga reliability fixes: a step running at a crash is reported as in doubt, and a cancelled saga compensates before it raises `CancelledError`, in both engines.
- **v2.7.0** - Choreography protocol and forward recovery: a choreography declared once, checked, enforced and versioned; a person resumes or resolves a saga, orchestrated or choreographed, that stopped after a pivot, from Python or the CLI; a saga's events leave the outbox in order; snapshots encrypted at rest. Several behaviour changes; see the changelog.
- **v2.6.2** - Deployment templates and fixes: `sagaz init` copies templates that exist, local templates for the outbox, CDC, choreography, multi-region and observability topologies, every local template brought up in CI with a saga run through it, a deployment topology reference, a choreography handler compensated while it runs is undone, `PrometheusMetrics()` exports through the default registry, and `sagaz.core` free of upward imports and import cycles
- **v2.6.1** - Distributed correctness and reliability: the two time axes of choreography (event time, recording time, deadlines with allowed lateness), the pivot outcomes in the event stream, the unified log, the projections, the reports and the CLI, alerts that all query emitted metrics, a choreography tracker that scales with transactions and events, and configuration and definitions checked where they are written. Several behaviour changes; see the changelog.
- **v2.6.0** - Mode parity: orchestrated and choreographed sagas offer the same capabilities. Choreography gains an imperative API, retries, run-once correlation ids, tracing and listeners, tenancy, diagrams and pivots; `sagaz.Saga` gains parallel failure strategies, deadlines, per-step idempotency keys, snapshots and forward recovery, and replaces the classic engine. Several behaviour changes; see the changelog.
- **v2.5.0** - Security and typing: signed external context storage, dependencies without known advisories, CI gates on mypy, bandit, pip-audit and coverage, every function annotated, and three outbox and CLI bugs the types exposed. Two breaking changes; see the changelog.
- **v2.4.0** - Developer experience: retries, durability and a run-once saga id that keep their promises, one failure contract (`SagaFailedError`), a 1 MB package, documentation that runs, and a feature × mode matrix.
- **v2.3.0** - StateChart step charts with pivot/taint states and compensation re-entry, a CDC reader for the saga log export, a Gradio asset monitor and a schema registry for saga events.
- **v2.2.0** - Streaming and historical analytics on the saga log. The log is exported to Apache Fluss and tiered to Apache Iceberg, with Flink SQL reports, Prometheus metrics and a Grafana dashboard.
- **v2.1.0** - Unified saga log: one OLTP model for orchestrated and choreographed sagas, with atomic choreography publication and analytics over both coordination styles.
- **v2.0.0** - Event sourcing and multi-region routing with data residency.
- **v1.10.0** - Event-driven choreography with delivery guarantees.

See the [changelog](https://github.com/brunolnetto/sagaz/blob/main/docs/releases/changelog.md) for every release and the [release plan](https://github.com/brunolnetto/sagaz/blob/main/docs/planning/release-plan.md) for what comes next.
