# Benchmarking Guide

Measure and optimize sagaz performance: the saga engine (`sagaz benchmark`) and the outbox worker.

## Overview

This guide covers:
1. The saga engine, with `sagaz benchmark`
2. The outbox table in a cluster, with an in-cluster job
3. Tuning the outbox worker

---

## Saga engine: `sagaz benchmark`

Measures saga throughput and latency with the installed sagaz. It works from any
installation, with no repository checkout or test suite. It runs a three-step saga
(reserve → charge → notify) many times with bounded concurrency:

```bash
sagaz benchmark --quick                       # 20 sagas, sanity check
sagaz benchmark                               # local: 500 sagas, 20 at a time
sagaz benchmark --profile production          # 5,000 x 100
sagaz benchmark --profile stress              # 20,000 x 500
sagaz benchmark --profile full --output results.json
```

It reports sagas per second and p50/p95/p99 latency per profile. The command exits with
status 1 if any saga failed.

In 3.0 the benchmark sagas record on the config's in-memory saga log, with or without
`--storage-url`: the option only sets `SagaConfig.storage`, which no longer receives saga
state ([Migrating to 3.0](../../releases/migrating-to-3.0.md)). The figures therefore
measure the engine and the in-memory log, not the backend the URL names, and the
`storage` column only echoes the URL's scheme. Comparing saga log backends needs a
`SagaConfig(saga_log=...)` of your own; the
[multi-tenancy harness](tenancy-overhead.md) runs its sagas on the SQLite, PostgreSQL and
Redis logs.

For the multi-tenancy overhead benchmark, see
[Multi-tenancy overhead](tenancy-overhead.md).

---

## Outbox table: in-cluster benchmark (Kubernetes)

`sagaz/deployment/resources/k8s/jobs/benchmark-job.yaml` measures how fast PostgreSQL
moves rows through the outbox table. It runs a standalone `asyncpg` script, not the sagaz
outbox worker: it inserts events with `COPY`, then workers claim them with
`FOR UPDATE SKIP LOCKED` and mark them sent, with no broker. Run it inside the cluster to
avoid the port-forward bottleneck.

!!! warning
    The job starts with `DELETE FROM saga_outbox`. Run it only against a database whose
    outbox you can empty.

### Run In-Cluster Benchmark

```bash
# Scale down workers (to avoid contention)
kubectl scale deployment outbox-worker --replicas=0 -nsagaz

# Apply benchmark job
kubectl apply -f sagaz/deployment/resources/k8s/jobs/benchmark-job.yaml

# Watch logs
kubectl logs -f job/outbox-benchmark -nsagaz
```

### Benchmark Configuration

Edit the job's `env` (the values it ships with):

```yaml
env:
  - name: NUM_EVENTS
    value: "50000"       # Total events to process
  - name: NUM_WORKERS
    value: "10"          # Parallel processing workers
  - name: BATCH_SIZE
    value: "500"         # Events per batch
```

---

## Benchmark Results

One run of the job above, on a single-node kind cluster; the hardware was not
recorded. Rerun the job for figures that apply to your cluster.

| Metric | Value |
|--------|-------|
| Events | 50,000 |
| Insert Rate | **1,806/sec** |
| Process Rate | **1,265/sec** |
| Time to 1M | ~13.2 min |

### Performance by Configuration

| Workers | Batch | Throughput |
|---------|-------|------------|
| 5 | 100 | ~400/sec |
| 10 | 500 | ~1,200/sec |
| 20 | 1000 | ~1,500/sec* |

*Higher worker counts may cause connection issues on single-node clusters.

These figures leave out the broker: the sagaz worker also publishes each event and waits
for the broker to accept it, so its throughput is lower and depends on the broker.

---

## Performance Optimization

### 1. Increase Batch Size

```yaml
# sagaz/deployment/resources/k8s/base/configmap.yaml
data:
  OUTBOX_BATCH_SIZE: "500"  # Default: 100
```

### 2. Scale Workers

```bash
kubectl scale deployment outbox-worker --replicas=10 -nsagaz
```

### 3. Reduce Poll Interval

```yaml
data:
  OUTBOX_POLL_INTERVAL: "0.5"  # Default: 1.0
```

### 4. Increase DB Connection Pool

No environment variable sets the pool. `PostgreSQLOutboxStorage` takes
`pool_min_size` and `pool_max_size` (5 and 20 by default) when you construct it.

---
## Bottleneck Analysis

### Database Bottlenecks

```sql
-- Check lock contention
SELECT * FROM pg_stat_activity 
WHERE wait_event_type = 'Lock';

-- Check pending events
SELECT status, COUNT(*) 
FROM saga_outbox 
GROUP BY status;
```

### Worker Bottlenecks

```bash
# Check CPU/memory usage
kubectl top pods -nsagaz

# Check worker logs for errors
kubectl logs -nsagaz -l app=outbox-worker --tail=100 | grep -i error
```

---

## Scripts Reference

| File | Purpose |
|------|---------|
| `sagaz/deployment/resources/k8s/jobs/benchmark-job.yaml` | In-cluster outbox table benchmark job |

---

## Related

- [Kubernetes Deployment](../../infrastructure/deployment/kubernetes.md)
- [Architecture Overview](../../architecture/overview.md)
- [Dataflow](../../architecture/dataflow.md)
