# Kubernetes Deployment Guide

Deploy sagaz to Kubernetes with a local `kind` cluster or a production cluster.

The manifests are Kustomize directories shipped in
`sagaz/deployment/resources/k8s/`. `sagaz setup` (deployment mode `k8s`) copies them
into your project's `./k8s`, keeping the layout:

| Directory | Contents |
|-----------|----------|
| `k8s/base/` | `sagaz` namespace, worker ConfigMap, Secrets, outbox worker (Deployment, Service, PDB, HPA) |
| `k8s/database/simple/` | single PostgreSQL StatefulSet |
| `k8s/database/ha/` | PostgreSQL primary + replicas, PgBouncer RW/RO pools, partitioning SQL |
| `k8s/jobs/migration-job.yaml` | schema migration Job |
| `k8s/monitoring/` | Grafana, Loki, Promtail, alert rules, dashboards (optional) |

**The message broker is not deployed by these manifests.** Run Kafka, RabbitMQ or
Redis as a managed service or with an operator (Strimzi, the RabbitMQ Cluster
Operator, ...), then point the outbox worker at it (step 4).

For a Helm-based install of the outbox worker, see
[Cloud deployment](cloud-deployment.md) (`sagaz deploy --provider k8s`).

Which topologies these manifests and the Helm chart cover, and which services stay
external, is in [Deployment topologies](../reference/deployment-topologies.md#kubernetes).

## Prerequisites

- Docker installed and running
- `kubectl` configured (1.14+ for `kubectl apply -k`)
- For local: `kind` installed
- A reachable message broker (Kafka, RabbitMQ or Redis)

## Quick Start (Local - kind)

### 1. Create Cluster

```bash
# Install kind (if needed)
curl -Lo ./kind https://kind.sigs.k8s.io/dl/latest/kind-linux-amd64
chmod +x ./kind && sudo mv ./kind /usr/local/bin/kind

# Create cluster
kind create cluster --name sagaz

# Verify
kubectl get nodes
```

### 2. Copy the manifests

```bash
sagaz setup    # deployment mode: k8s
```

### 3. Configure secrets

Edit `k8s/base/secrets.yaml` before applying it:

- `sagaz-db-credentials`: `postgres-password` and `connection-string` (the
  database holding the outbox table, read by the worker as `DATABASE_URL`);
- `sagaz-broker-credentials`: `bootstrap-servers` for Kafka or `rabbitmq-url` for
  RabbitMQ.

### 4. Point the worker at the broker

In `k8s/base/outbox-worker.yaml`, set `BROKER_TYPE` to `kafka`, `rabbitmq` or `redis`.
The worker reads the broker address from:

| Variable | Set by default from | Broker |
|----------|---------------------|--------|
| `KAFKA_BOOTSTRAP_SERVERS` | Secret `sagaz-broker-credentials`, key `bootstrap-servers` | Kafka |
| `RABBITMQ_URL` | Secret `sagaz-broker-credentials`, key `rabbitmq-url` | RabbitMQ |
| `REDIS_URL` | add it to the worker's `env` | Redis |
| `BROKER_URL` | add it to the worker's `env` | fallback for any type |

`RABBITMQ_EXCHANGE` (default `saga-events`) and `REDIS_STREAM` are optional.

For a throwaway broker on kind, a single RabbitMQ pod is enough:

```bash
kubectl create namespace sagaz
kubectl -n sagaz create deployment rabbitmq --image=rabbitmq:4.4-management-alpine
kubectl -n sagaz expose deployment rabbitmq --port=5672
# rabbitmq-url: amqp://guest:guest@rabbitmq:5672/
```

### 5. Deploy

```bash
kubectl apply -k k8s/base
kubectl apply -k k8s/database/simple      # or k8s/database/ha

# Wait for PostgreSQL
kubectl wait --for=condition=ready pod -l app=postgresql -n sagaz --timeout=120s

# Run migrations
kubectl apply -f k8s/jobs/migration-job.yaml
kubectl logs -f job/sagaz-migration -n sagaz
```

### 6. Build & Load Worker Image

```bash
# Build image
docker build -t sagaz-outbox-worker:latest .

# Load into kind
kind load docker-image sagaz-outbox-worker:latest --name sagaz
```

### 7. Monitoring (optional)

```bash
kubectl apply -k k8s/monitoring
```

---

## Verify Deployment

```bash
# All pods should be Running
kubectl get pods -n sagaz

# Expected output:
# NAME                            READY   STATUS      RESTARTS   AGE
# outbox-worker-xxx-xxx           1/1     Running     0          1m
# outbox-worker-xxx-yyy           1/1     Running     0          1m
# postgresql-0                    1/1     Running     0          5m
# sagaz-migration-xxx             0/1     Completed   0          4m
```

---

## Access Services

### PostgreSQL

```bash
kubectl port-forward -n sagaz svc/postgresql 5433:5432

# Connect with the password from sagaz-db-credentials
psql postgresql://postgres:<password>@localhost:5433/saga_db
```

---

## Scaling

### Manual Scaling

```bash
# Scale up
kubectl scale deployment outbox-worker --replicas=10 -n sagaz

# Scale down
kubectl scale deployment outbox-worker --replicas=3 -n sagaz
```

### Auto Scaling (HPA)

`k8s/base/outbox-worker.yaml` includes an HPA:

```yaml
apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
spec:
  minReplicas: 3
  maxReplicas: 10
  metrics:
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

---

## Monitoring

### View Logs

```bash
# All workers
kubectl logs -n sagaz -l app=outbox-worker --tail=50

# Specific pod
kubectl logs -n sagaz outbox-worker-xxx-xxx -f
```

### Check Metrics

```bash
kubectl port-forward -n sagaz svc/outbox-worker-metrics 8000:8000
curl http://localhost:8000/metrics
```

---

## Troubleshooting

### Pod Not Starting

```bash
# Check events
kubectl describe pod -n sagaz <pod-name>

# Check logs
kubectl logs -n sagaz <pod-name> --previous
```

### Connection Issues

```bash
# Verify secrets
kubectl get secret sagaz-db-credentials -n sagaz -o yaml

# Test PostgreSQL connection
kubectl run -it --rm debug --image=postgres:19-alpine -n sagaz -- \
  psql postgresql://postgres:<password>@postgresql:5432/saga_db -c '\l'
```

The worker exits with `No broker URL configured` when the variable for its
`BROKER_TYPE` is empty: check `sagaz-broker-credentials`.

### Image Pull Errors

```bash
# For kind, ensure image is loaded
kind load docker-image sagaz-outbox-worker:latest --name sagaz

# Verify
docker exec -it sagaz-control-plane crictl images | grep sagaz
```

---

## Production Considerations

### 1. Use External PostgreSQL

Skip `k8s/database/` and set `connection-string` in `sagaz-db-credentials` to the
managed database.

### 2. Use a Managed Broker

Set `BROKER_TYPE` and the broker credentials as in step 4.

### 3. Size Persistent Storage

```yaml
# k8s/database/simple/postgresql.yaml
spec:
  volumeClaimTemplates:
    - metadata:
        name: data
      spec:
        accessModes: ["ReadWriteOnce"]
        storageClassName: "gp2"  # AWS EBS
        resources:
          requests:
            storage: 100Gi
```

### 4. Configure Resource Limits

```yaml
resources:
  requests:
    cpu: "500m"
    memory: "512Mi"
  limits:
    cpu: "2000m"
    memory: "2Gi"
```

---

## Cleanup

```bash
# Delete all resources
kubectl delete namespace sagaz

# Delete kind cluster
kind delete cluster --name sagaz
```

---

## Related

- [Architecture Overview](../architecture/overview.md)
- [Benchmarking Guide](benchmarking.md)
- [K8s Topology Diagram](../architecture/diagrams/k8s-topology.md)
- [Manifest reference](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/k8s/README.md)
