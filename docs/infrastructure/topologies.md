# Deployment topologies

Which services each way of running sagaz needs. [Execution guarantees](../reference/execution-guarantees.md)
says what each configuration guarantees; this page says what you deploy to get it.

For each topology:

- **Necessary**: the services without which it does not run.
- **Sufficient**: the smallest set that runs it with its guarantees. When a local template
  exists, it is that template's service set.
- **Optional**: services you can add, and what each adds.
- **Selected by**: the configuration that chooses the topology.
- **Coverage**: the template, the demonstration (`sagaz demo`) and the automated tests.
  "CI job" is a job of `.github/workflows/deployment-templates.yml`, which brings the
  template up and runs a saga that completes and one that compensates through it.
  Integration tests run in the `integration-tests` job of `.github/workflows/test-gates.yml`,
  against single containers started by testcontainers.

[Formations](formations.md) describes the same ground without products: the roles a
deployment has, the rules that combine them, and the formations they make.

Template paths are relative to `sagaz/deployment/resources/`. "Your process" means the
application that runs the sagas; sagaz is a library and runs inside it.

## Orchestrated sagas

| Topology | Necessary | Sufficient | Optional | Selected by | Coverage |
|---|---|---|---|---|---|
| In memory | your process | your process | — | the default: `SagaConfig()` with no `storage`, `SAGAZ_STORAGE_TYPE=memory` or `SAGAZ_STORAGE_URL=memory://` | no template (needs no service). Demo `sagaz/demonstrations/orchestration_config/storage_backends/`. Unit tests, e.g. `tests/unit/core/storage/test_storage.py` |
| SQLite | your process and a file | your process and a file | — | `SagaConfig(storage=SQLiteSagaStorage(path))`, or `storage: {type: sqlite}` in `sagaz.yaml`; unified: `saga_log="sqlite://<path>"`. `SAGAZ_STORAGE_URL` (`SagaConfig.from_env`) does not take `sqlite://` | no template (needs no service). Demo `sagaz/demonstrations/reliability_recovery/sqlite_storage/`. `tests/unit/core/storage/test_sqlite_concurrent_init.py` |
| PostgreSQL | PostgreSQL | one PostgreSQL | a replica and PgBouncer pools (`local/postgres/`: reads from the replica); Prometheus and Grafana | `SAGAZ_STORAGE_URL=postgresql://...`, or `SAGAZ_STORAGE_TYPE=postgresql` with `SAGAZ_STORAGE_HOST`, `_PORT`, `_DB`, `_USER`, `_PASSWORD`; or `SagaConfig(storage=PostgreSQLSagaStorage(url))` | `local/postgres/` (HA), and the PostgreSQL of `local/kafka/`, `local/rabbitmq/`, `local/redis/`; CI job `postgres`. Demo `sagaz/demonstrations/reliability_recovery/postgres_storage/`. `tests/integration/test_storage_integration.py` |
| Redis | Redis | one Redis | — | `SAGAZ_STORAGE_URL=redis://...` or `SAGAZ_STORAGE_TYPE=redis`; classic layout, or the unified saga log (`redis://` log URL, run with AOF) | no template of its own (`local/redis/` uses Redis as the broker). Demo `sagaz/demonstrations/orchestration_config/storage_backends/`. `tests/integration/test_storage_integration.py`, `tests/integration/test_saga_tenancy_redis.py` |
| Unified log, with or without the outbox | the log's store: memory, SQLite, PostgreSQL or Redis. PostgreSQL to share it between processes | one PostgreSQL | a `Publication` (`publish=`) queues the events it selects in `saga_outbox` in the same write; an outbox worker then publishes them (next rows) | `SagaConfig(storage_layout="unified", saga_log=...)`, where `saga_log` is a store or a `memory://`, `sqlite://` or `postgresql://` URL | the presets' CI jobs run it on PostgreSQL (`scripts/template_e2e/presets.py`), as do `local/outbox/` and `local/cdc/`. `tests/integration/test_unified_orchestration_postgresql.py`, `tests/integration/test_saga_log_postgresql.py` |
| Outbox worker, Redis Streams | PostgreSQL (the worker reads `saga_outbox` there), Redis, the worker | `local/outbox/`: `postgres`, `redis`, `outbox-worker` | more worker replicas (claims use `SKIP LOCKED`); `local/observability/` | the worker, `python -m sagaz.core.outbox.worker`: `DATABASE_URL`, `BROKER_TYPE=redis`, `REDIS_URL` (or `BROKER_URL`); `SAGAZ_OUTBOX_MODE=polling` (the default). In the application: `SAGAZ_BROKER_URL=redis://...` (classic) or a `Publication` (unified) | `local/outbox/`, CI job `outbox`; `local/redis/`, CI job `redis` (the worker runs in the check). Demo `sagaz demo run outbox_redis`. `tests/integration/test_storage_integration.py` (`TestRedisBrokerIntegration`) |
| Outbox worker, Kafka | PostgreSQL, Kafka, the worker | PostgreSQL, Kafka and the worker: `local/kafka/` runs the first two | more worker replicas | `BROKER_TYPE=kafka`, `KAFKA_BOOTSTRAP_SERVERS`; application: `SAGAZ_BROKER_URL=kafka://...` | `local/kafka/`, CI job `kafka` (the worker runs in the check). Demo `sagaz demo run outbox_kafka`. `tests/integration/test_broker_containers.py`, `tests/integration/test_orchestration_outbox_postgresql.py` |
| Outbox worker, RabbitMQ | PostgreSQL, RabbitMQ, the worker | PostgreSQL, RabbitMQ and the worker: `local/rabbitmq/` runs the first two | more worker replicas; `RABBITMQ_EXCHANGE` | `BROKER_TYPE=rabbitmq`, `RABBITMQ_URL`; application: `SAGAZ_BROKER_URL=amqp://...` or `rabbitmq://...` | `local/rabbitmq/`, CI job `rabbitmq` (the worker runs in the check). Demo `sagaz demo run outbox_rabbitmq`. `tests/integration/test_broker_containers.py` |
| CDC, `pg_logical` | PostgreSQL with `wal_level=logical`, a broker, one worker (a replication slot has one consumer) | PostgreSQL, a broker, one worker | the polling sweep for events CDC missed (`SAGAZ_CDC_SWEEP_INTERVAL`) | `SAGAZ_OUTBOX_MODE=cdc`, `SAGAZ_CDC_SOURCE=pg_logical` (the default source), `SAGAZ_CDC_SLOT`, `SAGAZ_CDC_PUBLICATION`, `SAGAZ_CDC_DSN` | `local/cdc_pg_logical/`, CI job `cdc_pg_logical`. Demo `sagaz demo run cdc_pg_logical`. `tests/integration/test_cdc_pg_logical.py`, `tests/integration/test_cdc_worker_e2e.py` |
| CDC, Debezium | PostgreSQL with `wal_level=logical`, Kafka, Kafka Connect with Debezium and its connector, the worker | `local/cdc/`: `postgres`, `kafka`, `connect`, `register-connector` (once), `outbox-worker` | a broker other than Kafka for the published events (`BROKER_TYPE`); a schema registry | `SAGAZ_OUTBOX_MODE=cdc`, `SAGAZ_CDC_SOURCE=debezium`, `SAGAZ_CDC_CONNECT_URL`, `SAGAZ_CDC_CONNECTOR`, `SAGAZ_CDC_TOPIC_PREFIX`, `SAGAZ_CDC_GROUP_ID` | `local/cdc/`, CI job `cdc`. Demo `sagaz demo run cdc_debezium`. `tests/integration/test_cdc_debezium.py`. The only compose stack with Debezium, used in [Debezium CDC](../library/integrations/cdc-debezium.md) |
| Multi-region | a bus every region reaches (or one per region), a `RegionalWorker` per region | `local/multi_region/`: `redis`, `worker-eu-west-1`, `worker-ap-south-1` (the coordinator is your process) | one bus per region; a stand-in region of the same jurisdiction | `SagaConfig(regions=MultiRegionCoordinator.from_regions(...))`, each `Region` with a bus URL: `redis://`, `kafka://`, `amqp://` or `memory://`; `RegionalWorker(region, bus)` | `local/multi_region/`, CI job `multi_region`. Demo `sagaz demo run multi_region_checkout`. `tests/integration/test_multi_region.py`, `tests/unit/core/test_regions.py` |
| Multi-tenant | as the store it runs on; no extra service | as the store it runs on | PostgreSQL row-level security, enforced only for an ordinary role (not a superuser or `BYPASSRLS`); per-tenant encryption keys | `SagaConfig(tenant_registry=await TenantRegistry.from_storage(storage))`, and a tenant per run: `saga.run(ctx, tenant=...)` or `SagaOrchestrator(tenant=...)` | no template. Demo `sagaz/demonstrations/integrations/multi_tenancy/`. `tests/integration/test_saga_tenancy_postgresql.py`, `tests/integration/test_tenant_isolation_e2e.py` |

## Choreographed sagas

| Topology | Necessary | Sufficient | Optional | Selected by | Coverage |
|---|---|---|---|---|---|
| In process | your process | your process | — | `create_event_bus("memory")`, the default bus | no template (needs no service). `tests/unit/test_choreography.py`, `tests/unit/test_bus_factory.py` |
| Redis Streams bus | Redis, the participants | `local/choreography/`: `redis` (the bus, and a database per service for its saga log), the FastAPI services `orders`, `inventory`, `payments`, `tracker` | more replicas of a participant (same consumer group) | `create_event_bus("redis")`; `SAGAZ_BUS_REDIS_URL`, `SAGAZ_BUS_REDIS_STREAM_NAME`, `SAGAZ_BUS_REDIS_CONSUMER_GROUP` | `local/choreography/`, CI job `choreography`. Demo `sagaz demo run choreography_redis`. `tests/integration/test_choreography_containers.py` |
| Kafka bus | Kafka, the participants | Kafka and the participants | a schema registry | `create_event_bus("kafka")`; `SAGAZ_BUS_KAFKA_BOOTSTRAP_SERVERS`, `SAGAZ_BUS_KAFKA_TOPIC`, `SAGAZ_BUS_KAFKA_CONSUMER_GROUP` | `local/choreography_kafka/`, CI job `choreography_kafka`. Demo `sagaz demo run choreography_kafka`. `tests/integration/test_choreography_containers.py`, `tests/unit/test_kafka_bus.py` |
| RabbitMQ bus | RabbitMQ, the participants | RabbitMQ and the participants | — | `create_event_bus("rabbitmq")`; `SAGAZ_BUS_RABBITMQ_URL`, `SAGAZ_BUS_RABBITMQ_EXCHANGE`, `SAGAZ_BUS_RABBITMQ_QUEUE` | `local/choreography_rabbitmq/`, CI job `choreography_rabbitmq`. Demo `sagaz demo run choreography_rabbitmq`. `tests/integration/test_choreography_containers.py`, `tests/unit/test_rabbitmq_bus.py` |
| Participant state | memory, or the saga log | a saga log per service (a PostgreSQL database each), shared by its replicas | — | `ChoreographyEngine(bus, saga_log=...)`, a store or a `sqlite://`, `postgresql://` or `redis://` URL (3.0 removed the SQLite and PostgreSQL participant states) | `local/choreography_kafka/`, `local/choreography_rabbitmq/` and `local/choreography_redpanda/` (a PostgreSQL database per service), `local/choreography/` (a Redis database per service), CI job `choreography_kafka`. `tests/integration/test_choreography_stops_postgresql.py` |
| Unified log | the log's store: memory, SQLite or PostgreSQL | one PostgreSQL (a database per service) | — | `ChoreographyEngine(bus, saga_log=...)` | `local/choreography_rabbitmq/`, CI job `choreography_rabbitmq`. `tests/integration/test_choreography_unified_postgresql.py` |
| Tracker | the bus | the bus and one tracker process | the saga log (`saga_log=`), where other processes read the statuses: the participants' log, or, when each service has its own, a log of the tracker's own (`records_events=True`, where it records the events it observes); without it they stay in its memory (3.0 removed `storage=`) | `ChoreographyTracker(bus, saga_log=...)`, `ChoreographyTracker(bus, saga_log=own_log, records_events=True)` | `local/choreography/` (`tracker`, on a log of its own with `records_events=True`, statuses on `GET /transactions/{id}`), CI job `choreography`. `tests/unit/test_choreography_compensation.py`, `tests/unit/test_choreography_retention.py`, `tests/unit/test_choreography_tracker_own_log.py` |
| Partitioned trackers | the bus | the bus and one tracker per partition | — | `PartitionedTrackers(bus, partitions, ...)`, with the tracker's own arguments | `local/choreography_redpanda/` (two trackers in one Kafka group), CI job `choreography_redpanda`. `tests/integration/test_choreography_partition_redpanda.py`, `tests/unit/test_choreography_partition.py` |
| Schema registry | a Confluent-compatible registry (Confluent, Redpanda, Apicurio), a bus or broker | the registry and Kafka | — | `SchemaRegistrySerializer(url, payload_schemas=...)` as the `serializer` of a broker or bus; extra `schema-registry` | `local/choreography_redpanda/` (Redpanda's registry), CI job `choreography_redpanda`. Demo `sagaz demo run choreography_redpanda`. `tests/integration/test_schema_registry_redpanda.py`, `tests/unit/test_schema_registry.py` |

## Observability

Each signal is independent: deploy the ones you use. `local/observability/` runs them all,
with the alert rules and dashboards of `k8s/monitoring/`; CI job `observability`.

| Topology | Necessary | Sufficient | Optional | Selected by | Coverage |
|---|---|---|---|---|---|
| Metrics | Prometheus, scraping your process | `prometheus` | Grafana dashboards; Alertmanager | `SagaConfig(metrics=True)` (the default) and `start_metrics_server(port)` from `sagaz/observability/monitoring/prometheus.py` | `local/observability/`, CI job `observability`. `tests/integration/test_observability_integration.py` |
| Dashboards | Grafana and the datasource it reads | `grafana` and `prometheus` | Loki and Jaeger datasources | the dashboards of `k8s/monitoring/dashboards/` | `local/observability/`, and the Grafana of `local/postgres/`; CI jobs `observability`, `postgres`. `tests/integration/test_observability_integration.py` (`TestGrafanaDashboardValidity`) |
| Logs | Loki and a shipper | `loki` and `promtail` | the log dashboard `k8s/monitoring/grafana-dashboard-logs.json` | `SagaConfig(logging=True)` (the default); promtail reads the containers' logs | `local/observability/`, CI job `observability` |
| Alerts | Prometheus with the rules, Alertmanager | `prometheus` and `alertmanager` | your receivers (`/etc/alertmanager/alertmanager.yml`) | the rules of `k8s/monitoring/alertmanager-rules.yml` | `local/observability/`, CI job `observability` |
| Tracing | an OTLP receiver | `jaeger` | Tempo instead of Jaeger | `SagaConfig(tracing=True)`; spans exported by `setup_tracing(endpoint=...)` in `sagaz/observability/monitoring/tracing.py`; extra `tracing` | `local/observability/`, CI job `observability`. Demo `sagaz/demonstrations/observability/otel_tracing/`. `tests/integration/test_tracing_integration.py` |

## Analytics

| Topology | Necessary | Sufficient | Optional | Selected by | Coverage |
|---|---|---|---|---|---|
| DuckDB, embedded | your process, and the saga log it reads | your process | — | `SagaAnalyticsPipeline(saga_log)` (`sagaz.analytics`, extra `analytics`); `sagaz monitor --saga-log-url` serves its reports | no template (needs no service; reads the saga log). `tests/unit/analytics/test_log_pipeline.py`, `tests/integration/test_unified_analytics_postgresql.py` |
| Fluss + Flink + Iceberg | Fluss (`zookeeper`, `coordinator-server`, `tablet-server`); for the Iceberg tier, the Flink tiering job (`jobmanager`, `taskmanager`), an Iceberg catalog (JDBC, in the `catalog` PostgreSQL) and S3 storage (`rustfs`, `rustfs-init`) | `local/lakehouse/`, without its `metrics` profile | the `metrics` profile: `prometheus` and `grafana`; `sagaz analytics metrics` (Iceberg table metrics for Prometheus) | `sagaz analytics export --saga-log-url ... --to fluss://host:port` (`SAGAZ_SAGA_LOG_URL`); extras `fluss`, `iceberg` | `local/lakehouse/`, run by `.github/workflows/lakehouse.yml`. Demo `sagaz demo run lakehouse_export`. `tests/integration/test_lakehouse_e2e.py` |

## Monitors

| Topology | Necessary | Sufficient | Optional | Selected by | Coverage |
|---|---|---|---|---|---|
| Web monitor | the `sagaz monitor` process | `sagaz monitor` | `--saga-log-url` for its analytics reports (extra `analytics`); `--storage-url` for the choreography map; `--read-token` beyond loopback | `sagaz monitor` (`--ui web`, port 7070); workers send live runs with `VisualizationSagaListener` (`SAGAZ_VISUALIZATION_URL`, `SAGAZ_VISUALIZATION_TOKEN`) | no template (needs no service). `tests/unit/test_visualization_server.py`, `tests/unit/test_visualization_events.py` |
| Gradio monitor | the `sagaz monitor` process and the saga log it reads | `sagaz monitor --ui gradio` | `--read-token` beyond loopback | `sagaz monitor --ui gradio` with `--saga-log-url` (`SAGAZ_SAGA_LOG_URL`), read-only; extra `gradio` | no template (reads the saga log). `tests/unit/visualization/test_gradio_monitor.py` |

## The local presets

`sagaz init --local` and `sagaz setup` copy these. They run no sagaz service: your process
runs the sagas, and the outbox worker if you use one. CI brings each up and runs
`scripts/template_e2e/presets.py` against it.

| Preset | Services |
|---|---|
| `local/redis/` | `postgres`, `redis`, `prometheus`, `grafana` |
| `local/kafka/` | `postgres`, `kafka` (KRaft), `prometheus`, `grafana` |
| `local/rabbitmq/` | `postgres`, `rabbitmq`, `prometheus`, `grafana` |
| `local/postgres/` | `postgres-primary`, `postgres-replica`, `pgbouncer-rw`, `pgbouncer-ro`, `redis`, `prometheus`, `grafana` |

## Kubernetes

The manifests under `k8s/` and the Helm chart `charts/sagaz/` cover the orchestrated
topologies with PostgreSQL and the outbox worker. **The broker is external**: no manifest
deploys Kafka, RabbitMQ or Redis; use a managed service or an operator.

| Topology | Kubernetes | External |
|---|---|---|
| PostgreSQL | `k8s/database/simple/`, and `k8s/jobs/migration-job.yaml` | — |
| PostgreSQL, HA | `k8s/database/ha/`: a PostgreSQL StatefulSet and PgBouncer | — |
| Outbox worker, polling | `k8s/base/` (`outbox-worker.yaml`, its ConfigMap and Secrets), or the chart (`charts/sagaz/ci/polling-redis.yaml`, `charts/sagaz/ci/kafka.yaml`) | the broker; PostgreSQL when you do not use `k8s/database/` |
| CDC, `pg_logical` | the chart with `outbox.mode: cdc` (`charts/sagaz/ci/cdc-pglogical.yaml`): one replica | the broker; PostgreSQL with `wal_level=logical` |
| CDC, Debezium | the chart (`charts/sagaz/ci/cdc-debezium.yaml`) | Kafka, Kafka Connect with Debezium, the broker |
| Metrics, dashboards, logs, alerts | `k8s/monitoring/`: Grafana, Loki, Promtail, ServiceMonitors, the alert rules and dashboards as ConfigMaps | Prometheus and Alertmanager (the ServiceMonitors need the Prometheus Operator) |
| Tracing | — | an OTLP receiver for your application processes, which call `setup_tracing(endpoint=...)` and register `TracingSagaListener` ([Observability](../operations/observability.md#opentelemetry-tracing)). The outbox worker creates no spans, so the chart has no tracing setting |

Choreography, multi-region, the monitors and the lakehouse have no manifests: run your
participants, regional workers and monitors as your own Deployments. No CI job applies the
manifests to a cluster: `tests/unit/deployment/test_kustomizations.py` checks the
kustomizations, and `tests/unit/deployment/test_helm_chart.py` renders the chart with
`helm template` (skipped when `helm` is not installed). See the
[Kubernetes guide](deployment/kubernetes.md).

## Keeping this current

`tests/unit/docs/test_deployment_topologies.py` checks that every path this page names
exists, and that every template under `local/` appears on it.
