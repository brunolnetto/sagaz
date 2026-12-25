# Kubernetes Topology

Mermaid diagrams of the Kubernetes deployment built from
`sagaz/deployment/resources/k8s/` (see the [Kubernetes guide](deployment/kubernetes.md)).
The message broker runs outside these manifests: a managed service or one deployed by
its own operator. So do the services that run sagas; they record them on the saga log,
which can live in the same PostgreSQL ([Kubernetes guide](deployment/kubernetes.md)).
The workers read only the outbox.

## Cluster Overview

```mermaid
flowchart TB
    subgraph K8S["Kubernetes Cluster"]
        subgraph NS["Namespace: sagaz"]

            subgraph Data["Data Layer (k8s/database)"]
                PG[(PostgreSQL)]
            end

            subgraph Workers["Worker Pool (k8s/base)"]
                W1[Worker 1]
                W2[Worker 2]
                W3[Worker 3]
                WN[Worker N...]
            end

            subgraph Config["Configuration (k8s/base)"]
                SEC[Secrets]
                CM[ConfigMap]
            end

            subgraph Jobs["Jobs (k8s/jobs)"]
                MIG[Migration Job]
                BENCH[Benchmark Job]
            end
        end
    end

    BROKER[["Message broker (external)<br/>Kafka / RabbitMQ / Redis"]]

    W1 --> PG
    W2 --> PG
    W3 --> PG
    WN --> PG

    W1 --> BROKER
    W2 --> BROKER
    W3 --> BROKER
    WN --> BROKER

    SEC --> W1
    SEC --> W2
    SEC --> W3
    CM --> W1
    CM --> W2
    CM --> W3

    MIG --> PG
```

## Resource Dependencies

```mermaid
flowchart LR
    subgraph Secrets
        DB_SEC[sagaz-db-credentials]
        BROKER_SEC[sagaz-broker-credentials]
    end

    subgraph ConfigMaps
        WORKER_CM[outbox-worker-config]
    end

    subgraph Services
        PG_SVC[postgresql:5432]
        METRICS_SVC[outbox-worker-metrics:8000]
    end

    subgraph Workloads
        PG_STS[postgresql StatefulSet]
        WORKER_DEPLOY[outbox-worker Deployment]
    end

    BROKER[["external broker"]]

    DB_SEC --> PG_STS
    DB_SEC --> WORKER_DEPLOY
    BROKER_SEC --> WORKER_DEPLOY
    WORKER_CM --> WORKER_DEPLOY

    PG_STS --> PG_SVC
    WORKER_DEPLOY --> METRICS_SVC
    WORKER_DEPLOY -.->|BROKER_TYPE + broker URL| BROKER
```

## Deployment Sequence

```mermaid
sequenceDiagram
    participant User
    participant kubectl
    participant K8s as Kubernetes

    User->>User: sagaz setup (mode k8s), edit k8s/base/secrets.yaml

    User->>kubectl: apply -k k8s/base
    kubectl->>K8s: Namespace, ConfigMap, Secrets, outbox worker

    User->>kubectl: apply -k k8s/database/simple (or ha)
    kubectl->>K8s: PostgreSQL deployed
    Note over K8s: Wait for PostgreSQL ready

    User->>kubectl: apply -f k8s/jobs/migration-job.yaml
    kubectl->>K8s: Migration runs
    Note over K8s: Schema created

    Note over K8s: Workers connect to PostgreSQL and the external broker
```

## Worker Pod Internals

```mermaid
flowchart TB
    subgraph Pod["outbox-worker-xxx-yyy"]
        subgraph Container["worker container"]
            PROCESS[Python Process]

            subgraph Probes["Health Probes"]
                LIVE[Liveness: GET /health/live on :8000]
                READY[Readiness: GET /health/ready on :8000]
            end
        end

        subgraph Volumes
            TMP[/tmp emptyDir]
        end

        subgraph EnvVars["Environment"]
            DB_URL[DATABASE_URL]
            WORKER_ID[WORKER_ID = pod name]
            BROKER_TYPE[BROKER_TYPE]
            BROKER[KAFKA_BOOTSTRAP_SERVERS / RABBITMQ_URL]
            CONFIG[from ConfigMap]
        end
    end

    EnvVars --> Container
    TMP --> Container
```

## Horizontal Pod Autoscaler

```mermaid
flowchart LR
    subgraph HPA["HorizontalPodAutoscaler"]
        METRICS[Metrics Server]
        SCALE_UP[Scale Up Policy]
        SCALE_DOWN[Scale Down Policy]
    end

    subgraph Deploy["outbox-worker Deployment"]
        POD1[Pod 1]
        POD2[Pod 2]
        POD3[Pod 3]
        PODN[...Pod N]
    end

    METRICS --> |pending events > 1000 per pod, or CPU > 70%| SCALE_UP
    SCALE_UP --> |"+100% or +4 pods per 15 s, the larger"| Deploy

    METRICS --> |below target for 5 min| SCALE_DOWN
    SCALE_DOWN --> |"-50% per minute"| Deploy

    POD1 --> METRICS
    POD2 --> METRICS
    POD3 --> METRICS
```

The HPA (`outbox-worker-hpa`) keeps 3 to 10 replicas. Its pending-events target reads
`sagaz_outbox_pending_events_total` through the custom metrics API, which needs an adapter
such as prometheus-adapter; without one, only the CPU target acts.

## Network Flow

```mermaid
flowchart TB
    subgraph External["Outside the cluster"]
        USER[User/Script]
        BROKER[["Message broker"]]
    end

    subgraph Cluster["Kubernetes Cluster"]
        subgraph Services["ClusterIP Services"]
            PG_SVC[postgresql:5432]
            METRICS_SVC[outbox-worker-metrics:8000]
        end

        subgraph Pods
            PG[PostgreSQL Pod]
            W1[Worker Pod 1]
            W2[Worker Pod 2]
        end
    end

    USER -->|port-forward| PG_SVC
    USER -->|port-forward| METRICS_SVC

    W1 --> PG_SVC --> PG
    W2 --> PG_SVC --> PG
    W1 --> BROKER
    W2 --> BROKER
```

## Manifest Files

Paths are relative to `sagaz/deployment/resources/` (and to the project after `sagaz setup`).

| File | Resources Created |
|------|-------------------|
| `k8s/base/namespace.yaml` | Namespace `sagaz` |
| `k8s/base/configmap.yaml` | ConfigMap `outbox-worker-config` |
| `k8s/base/secrets.yaml` | Secrets `sagaz-db-credentials`, `sagaz-broker-credentials` |
| `k8s/base/outbox-worker.yaml` | Deployment, Service, ServiceAccount, PDB, HPA |
| `k8s/database/simple/postgresql.yaml` | StatefulSet, Services |
| `k8s/database/ha/postgresql-ha.yaml` | ConfigMap, StatefulSet (primary + replicas), Services |
| `k8s/database/ha/pgbouncer.yaml` | PgBouncer RW/RO ConfigMaps, Deployments, Services, HPA |
| `k8s/jobs/migration-job.yaml` | Job |
| `k8s/jobs/benchmark-job.yaml` | Job |
