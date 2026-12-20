# sagaz Helm chart

Deploys the sagaz **transactional outbox worker** (`python -m sagaz.core.outbox.worker`)
to Kubernetes. The worker reads pending events from the PostgreSQL outbox (by polling,
or by change data capture) and publishes them to Redis, Kafka or RabbitMQ.

`sagaz deploy --provider k8s --namespace <ns>` installs this chart into the current kube
context; the equivalent Helm command is:

```bash
helm upgrade --install sagaz ./charts/sagaz \
  --namespace sagaz --create-namespace \
  --set image.repository=registry.example.com/sagaz-outbox-worker \
  --set image.tag=1.8.3 \
  -f my-values.yaml
```

## Dependencies are not bundled

The chart installs only the worker. PostgreSQL and the broker are expected to exist:
use managed services (RDS/Cloud SQL, MSK/Confluent, ElastiCache, Amazon MQ...) or
releases of their own charts (e.g. Bitnami `postgresql`, `redis`, `kafka`, `rabbitmq`).
For a local cluster, the raw manifests under `sagaz/deployment/resources/k8s/`
(`database/simple`, `database/ha`, `monitoring`) bring up PostgreSQL and observability.

The worker creates its tables on start (`CREATE TABLE IF NOT EXISTS`), so there is no
migration Job.

## Required values

Rendering fails unless both are set:

| Value | Purpose |
|---|---|
| `database.url` or `database.existingSecret` (+ `database.existingSecretKey`, default `database-url`) | PostgreSQL connection string (`DATABASE_URL`) |
| `broker.url` or `broker.existingSecret` (+ `broker.existingSecretKey`, default `broker-url`) | Broker URL, exposed as `REDIS_URL` / `KAFKA_BOOTSTRAP_SERVERS` / `RABBITMQ_URL` (per `broker.type`) and `BROKER_URL` |

Plain `url` values are stored in a Secret created by the chart. With `existingSecret`
for both (and for the CDC DSN, if used), the chart creates no Secret.

## Values

| Key | Default | Description |
|---|---|---|
| `image.repository` | `sagaz-outbox-worker` | Worker image (built from the repository `Dockerfile`) |
| `image.tag` | chart `appVersion` | Image tag |
| `image.pullPolicy` | `IfNotPresent` | |
| `imagePullSecrets` | `[]` | |
| `command` / `args` | worker entry point / `[]` | Container command |
| `replicaCount` | `1` | Workers (ignored with `autoscaling.enabled`) |
| `logLevel` | `INFO` | `LOG_LEVEL` |
| `logFormat` | `text` | `LOG_FORMAT`: `text`, or `json` (one JSON object per line) |
| `broker.type` | `kafka` | `redis`, `kafka` or `rabbitmq` (`BROKER_TYPE`) |
| `broker.rabbitmq.exchange` | `saga-events` | `RABBITMQ_EXCHANGE` |
| `outbox.mode` | `polling` | `polling` or `cdc` (`SAGAZ_OUTBOX_MODE`) |
| `outbox.batchSize` | `100` | `OUTBOX_BATCH_SIZE` |
| `outbox.pollInterval` | `1.0` | `OUTBOX_POLL_INTERVAL` (seconds) |
| `outbox.maxRetries` | `10` | `OUTBOX_MAX_RETRIES` |
| `outbox.metricsInterval` | `30` | `OUTBOX_METRICS_INTERVAL`: seconds between the health polls that set the outbox lag, DLQ and Debezium connector gauges; `0` disables |
| `outbox.cdc.source` | `pg_logical` | `pg_logical` or `debezium` (`SAGAZ_CDC_SOURCE`) |
| `outbox.cdc.sweepInterval` / `sweepMinAge` | `30` / `30` | `SAGAZ_CDC_SWEEP_INTERVAL` / `SAGAZ_CDC_SWEEP_MIN_AGE` |
| `outbox.cdc.pgLogical.slot` / `publication` | `sagaz_outbox` / `sagaz_outbox_pub` | `SAGAZ_CDC_SLOT` / `SAGAZ_CDC_PUBLICATION` |
| `outbox.cdc.pgLogical.dsn` or `existingSecret` (+ `existingSecretKey`, default `cdc-dsn`) | empty | Replication DSN (`SAGAZ_CDC_DSN`); defaults to the database URL |
| `outbox.cdc.debezium.bootstrapServers` | empty | Kafka Debezium writes to; required unless `broker.type=kafka` |
| `outbox.cdc.debezium.topicPrefix` / `groupId` | `sagaz` / `sagaz-cdc` | `SAGAZ_CDC_TOPIC_PREFIX` / `SAGAZ_CDC_GROUP_ID` |
| `outbox.cdc.debezium.connectUrl` / `connector` | empty / `sagaz-outbox` | `SAGAZ_CDC_CONNECT_URL` / `SAGAZ_CDC_CONNECTOR`: Kafka Connect REST URL and connector name; when the URL is set the worker sets `sagaz_cdc_connector_status` (`CDCConnectorDown`) |
| `extraEnv` / `extraEnvFrom` | `[]` | Extra environment |
| `extraVolumes` / `extraVolumeMounts` | `[]` | e.g. broker TLS material |
| `serviceAccount.create` / `name` / `annotations` / `automountServiceAccountToken` | `true` / `""` / `{}` / `false` | |
| `podAnnotations` / `podLabels` | `{}` | |
| `podSecurityContext` | non-root uid/gid 1000, `seccompProfile: RuntimeDefault` | |
| `securityContext` | no privilege escalation, read-only root fs, drop `ALL` capabilities | `/tmp` is an `emptyDir` |
| `resources` | 100m / 128Mi requests, 512Mi memory limit | |
| `livenessProbe` / `readinessProbe` | `httpGet` `/health/live` / `/health/ready` on the `metrics` port | Live while the worker's event loop answers; ready while it runs with a connected broker. `{}` drops a probe |
| `terminationGracePeriodSeconds` | `30` | Time to finish the in-flight batch after SIGTERM |
| `nodeSelector` / `tolerations` / `affinity` / `topologySpreadConstraints` / `priorityClassName` | empty | Scheduling |
| `autoscaling.enabled` / `minReplicas` / `maxReplicas` / `targetCPUUtilizationPercentage` / `targetMemoryUtilizationPercentage` / `behavior` | `false` / `2` / `10` / `70` / `null` / `{}` | HPA, polling mode only |
| `podDisruptionBudget.enabled` / `minAvailable` / `maxUnavailable` | `true` / `null` / `1` | Set one of the two |
| `metrics.port` | `8000` | `METRICS_PORT`: the worker serves `/metrics`, `/health/live` and `/health/ready` there; the container port and the probes use it |
| `metrics.enabled` / `path` | `false` / `/metrics` | Scrape annotations and a metrics Service |
| `metrics.serviceMonitor.enabled` / `interval` / `scrapeTimeout` / `labels` | `false` / `30s` / `10s` / `{}` | Prometheus Operator ServiceMonitor |

`values.schema.json` validates types and enums; cross-field rules are enforced at render
time (see below).

## Scaling and CDC

- **Polling** (`outbox.mode=polling`) scales horizontally: workers claim batches with
  `FOR UPDATE SKIP LOCKED`, so any number of replicas, or the HPA, is safe.
- **CDC with `pg_logical`** reads one PostgreSQL replication slot. A slot accepts a
  single consumer at a time, so a second replica would fail to attach; giving each pod
  its own slot would not help either, because every slot receives every outbox insert
  and each pod would publish each event again. The chart therefore **fails rendering
  unless `replicaCount=1`**, rejects `autoscaling.enabled`, and uses the `Recreate`
  rollout strategy so the old pod releases the slot before the new one starts. High
  availability comes from Kubernetes restarting the pod; events committed meanwhile wait
  in the slot (and the sweep picks up stragglers). Watch the slot's retained WAL
  (`pg_replication_slots`) and set `max_slot_wal_keep_size`.
- **CDC with `debezium`** consumes a Kafka consumer group, so `replicaCount` can be raised
  up to the topic's partition count; the HPA is still polling-only.

The default image installs the `postgres`, `redis`, `kafka`, `rabbitmq`, `cdc` and
`prometheus` extras; an image of your own needs `cdc` (`pip install 'sagaz[cdc]'`) for CDC
and `prometheus` for `/metrics`.
See `docs/library/integrations/cdc.md` for PostgreSQL prerequisites.

## Metrics

The worker entry point serves `/metrics` (the Prometheus registry), `/health/live` and
`/health/ready` on `metrics.port` (`METRICS_PORT`, 8000). The container port and the
default probes always use it; `metrics.enabled` adds the `prometheus.io/*` annotations,
a Service and (optionally) a ServiceMonitor, so that Prometheus scrapes it.

The worker's health poll (every `outbox.metricsInterval` seconds) sets the gauges the
outbox alerts read: `sagaz_outbox_lag_seconds` (`OutboxHighLag`), `sagaz_dlq_depth` and
`sagaz_dlq_oldest_message_age_seconds` (`DLQStaleMessages`). With Debezium, set
`outbox.cdc.debezium.connectUrl` so it also polls Kafka Connect and sets
`sagaz_cdc_connector_status` (`CDCConnectorDown`). See `docs/operations/alerting.md`.

## Linting

`ci/*.yaml` are the variants used for linting and the unit tests
(`tests/unit/deployment/test_helm_chart.py`):

```bash
for f in ci/*.yaml; do helm lint --strict . -f "$f"; helm template sagaz . -f "$f" >/dev/null; done
```
