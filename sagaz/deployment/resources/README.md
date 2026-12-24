# Sagaz Deployment Templates

The files under `sagaz/deployment/resources/` ship in the wheel. `sagaz init --local`
and `sagaz setup` copy them into your project; `sagaz deploy` uses the Terraform
modules and the Helm chart.

---

## Directory structure

```
sagaz/deployment/resources/
├── local/                          # Docker Compose presets
│   ├── redis/                      # PostgreSQL + Redis + Prometheus + Grafana
│   │   ├── docker-compose.yaml
│   │   └── monitoring/             # prometheus.yml, Grafana provisioning and dashboards
│   ├── kafka/                      # PostgreSQL + Kafka (KRaft, no ZooKeeper) + Prometheus + Grafana
│   │   ├── docker-compose.yaml
│   │   └── monitoring/prometheus.yml
│   ├── rabbitmq/                   # PostgreSQL + RabbitMQ + Prometheus + Grafana
│   │   ├── docker-compose.yaml
│   │   └── monitoring/prometheus.yml
│   ├── postgres/                   # HA PostgreSQL: primary + replica + PgBouncer RW/RO + Redis
│   │   ├── docker-compose.yaml
│   │   ├── init-primary.sh
│   │   ├── init-extensions.sql     # pg_stat_statements (creates no table)
│   │   ├── monitoring/             # prometheus.yml, Grafana provisioning (dashboards: k8s/monitoring/)
│   │   ├── debezium/               # Debezium outbox connector (CDC)
│   │   └── README.md
│   ├── lakehouse/                  # Fluss + Iceberg + Flink analytics stack
│   ├── outbox/                     # PostgreSQL + Redis + outbox worker
│   ├── cdc/                        # PostgreSQL (logical WAL) + Kafka + Debezium + CDC worker
│   ├── cdc_pg_logical/             # PostgreSQL (logical WAL) + Redis + CDC worker, no Debezium
│   ├── choreography/               # Redis Streams bus + two participants + tracker
│   ├── choreography_kafka/         # the same on Kafka, state and tracker in PostgreSQL
│   ├── choreography_rabbitmq/      # the same on RabbitMQ, on the unified saga log
│   ├── choreography_redpanda/      # the same on Redpanda: schema registry, two trackers
│   ├── multi_region/               # shared Redis Streams bus + a worker per region
│   └── observability/              # Prometheus + Alertmanager + Loki + promtail + Jaeger + Grafana
│
├── k8s/                            # Kustomize manifests
│   ├── base/                       # namespace, configmap, secrets, outbox-worker
│   ├── database/
│   │   ├── simple/                 # single PostgreSQL
│   │   └── ha/                     # PostgreSQL StatefulSet + PgBouncer
│   ├── jobs/                       # migration-job.yaml, benchmark-job.yaml
│   ├── monitoring/                 # Grafana, Loki, Promtail, alert rules, dashboards
│   └── README.md
│
├── charts/sagaz/                   # Helm chart for the outbox worker (sagaz deploy --provider k8s)
├── infra/{aws,gcp}/                # Terraform modules (sagaz deploy --provider aws|gcp)
├── sagaz.yaml.template
├── .env.template
└── .gitignore.template
```

---

## What `sagaz setup` copies

`sagaz init --local` runs the same questions for the local mode.

### Local (Docker Compose)

| Choice | Copied from |
|--------|-------------|
| Broker redis, kafka or rabbitmq | `local/<broker>/docker-compose.yaml`, plus `local/<broker>/monitoring/` with observability |
| PostgreSQL with high availability | `local/postgres/docker-compose.yaml`, `local/postgres/init-primary.sh`, `local/postgres/init-extensions.sql`, plus `local/postgres/monitoring/` with observability |
| Development (in-memory) mode | the broker service of `local/<broker>/docker-compose.yaml`, plus its Prometheus and Grafana with observability |

Without observability, the Prometheus and Grafana services are removed from the copied
compose file. The compose files run one PostgreSQL: a separate outbox database is
yours to create, then set `outbox_url` in `sagaz.yaml`.

### Kubernetes

The layout of `k8s/` is kept in the project's `./k8s`:

| Choice | Copied from |
|--------|-------------|
| Always | `k8s/base/` |
| PostgreSQL | `k8s/database/simple/` and `k8s/jobs/migration-job.yaml` |
| PostgreSQL with high availability | `k8s/database/ha/` and `k8s/jobs/migration-job.yaml` |
| Observability | `k8s/monitoring/` |

Then:

```bash
kubectl apply -k k8s/base
kubectl apply -k k8s/database/simple      # or k8s/database/ha
kubectl apply -f k8s/jobs/migration-job.yaml
kubectl apply -k k8s/monitoring           # optional
```

**The message broker is external.** No manifest deploys Kafka, RabbitMQ or Redis: run
a managed service or an operator (Strimzi, the RabbitMQ Cluster Operator), then
point the outbox worker at it:

| Variable (`k8s/base/outbox-worker.yaml`) | Source | Meaning |
|------------------------------------------|--------|---------|
| `BROKER_TYPE` | plain value | `kafka`, `rabbitmq` or `redis` |
| `KAFKA_BOOTSTRAP_SERVERS` | Secret `sagaz-broker-credentials`, key `bootstrap-servers` | Kafka brokers |
| `RABBITMQ_URL` | Secret `sagaz-broker-credentials`, key `rabbitmq-url` | AMQP URL |
| `REDIS_URL` | add it to the worker's `env` | Redis URL |
| `BROKER_URL` | add it to the worker's `env` | fallback for any broker type |
| `DATABASE_URL` | Secret `sagaz-db-credentials`, key `connection-string` | database holding the outbox table |

The Secrets are in `k8s/base/secrets.yaml`. Edit them before applying, or create them
with `kubectl create secret generic`.

---

## Topology templates

Each runs the services one topology needs, with a README listing them, the optional
ones, how to run it and what its end-to-end check asserts. They are not copied by
`sagaz setup`: run them where they are, or copy the directory.

| Template | Topology |
|----------|----------|
| [`local/outbox/`](local/outbox/README.md) | transactional outbox: the worker polls `saga_outbox` and publishes to Redis Streams |
| [`local/cdc/`](local/cdc/README.md) | change data capture: Debezium streams `saga_outbox` to Kafka, the worker publishes in CDC mode |
| [`local/cdc_pg_logical/`](local/cdc_pg_logical/README.md) | change data capture without Debezium: the worker streams `saga_outbox` from PostgreSQL's WAL and publishes to Redis |
| [`local/choreography/`](local/choreography/README.md) | choreographed participants and a tracker on Redis Streams, the saga log in Redis |
| [`local/choreography_kafka/`](local/choreography_kafka/README.md) | the same on Kafka, participants and tracker on the saga log in PostgreSQL |
| [`local/choreography_rabbitmq/`](local/choreography_rabbitmq/README.md) | the same on RabbitMQ, participants and tracker on the unified saga log in PostgreSQL |
| [`local/choreography_redpanda/`](local/choreography_redpanda/README.md) | the same on Redpanda, every event checked against the schema registry, two trackers splitting the partitions, the saga log in PostgreSQL |
| [`local/multi_region/`](local/multi_region/README.md) | regional workers on a shared Redis Streams bus |
| [`local/observability/`](local/observability/README.md) | metrics, alerts, logs and traces, with the rules and dashboards of `k8s/monitoring/` |

[Deployment topologies](../../../docs/infrastructure/topologies.md) lists, for every
topology, the necessary and sufficient services, the template and the tests that cover it.

`.github/workflows/deployment-templates.yml` brings each one up with
`docker compose up -d --wait` and runs `scripts/template_e2e/<template>.py`: a saga that
completes and one that compensates. The images that run sagaz install it from PyPI; set
`SAGAZ_SOURCE` to a pip requirement URL to build another version.

The same workflow brings up the presets `local/postgres/`, `local/kafka/`,
`local/rabbitmq/` and `local/redis/`. They run no sagaz service, so
`scripts/template_e2e/presets.py` runs the sagas from the runner: against the broker
presets, an outbox worker in that process publishes their outcome to the broker and reads
it back; against the HA preset, the sagas write to the primary and are read back from the
replica through `pgbouncer-ro`. The lakehouse has its own workflow, `lakehouse.yml`.

The PostgreSQL services run `postgres:19-alpine` and keep their data in a volume mounted at
`/var/lib/postgresql`: since PostgreSQL 18 the image stores it in
`/var/lib/postgresql/<major>/docker`, and a volume at `/var/lib/postgresql/data` is not used.

**Image versions.** The templates use the current images: `postgres:19-alpine`,
`redis:8-alpine`, `confluentinc/cp-kafka:8.4.1` (KRaft) and
`quay.io/debezium/connect:3.7.1.Final`. The integration tests
(`tests/conftest_containers.py`) keep `postgres:16-alpine`, `redis:7-alpine` and
`confluentinc/cp-kafka:7.6.0`. They start single containers through testcontainers, and
moving them changes what the whole integration suite runs against, so they are not moved
with the templates. The templates' workflow is what runs the shipped images.

---

## Adding a local broker preset

1. Add `local/<name>/docker-compose.yaml`, with a service named `<name>` for the
   broker and, if wanted, `prometheus` and `grafana` services.
2. Add `local/<name>/monitoring/prometheus.yml` if the compose file mounts it.
3. Add `<name>` to `BROKERS` in `sagaz/cli/_deploy_local.py` and to the broker
   question in `sagaz/cli/_setup_handlers.py`.

`tests/unit/cli/test_deployment_templates.py` runs every mode against the real files,
and `tests/unit/cli/test_deployment_template_paths.py` checks that every path named by
the CLI and the docs exists here.

---

## Documentation

- **Architecture:** [docs/architecture/index.md](../../../docs/architecture/index.md)
- **HA PostgreSQL guide:** [local/postgres/README.md](local/postgres/README.md)
- **Kubernetes guide:** [docs/infrastructure/deployment/kubernetes.md](../../../docs/infrastructure/deployment/kubernetes.md)
- **Deployment topologies:** [docs/infrastructure/topologies.md](../../../docs/infrastructure/topologies.md)
- **Cloud deployment (`sagaz deploy`):** [docs/infrastructure/deployment/cloud.md](../../../docs/infrastructure/deployment/cloud.md)
