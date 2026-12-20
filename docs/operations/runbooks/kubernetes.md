# Kubernetes runbook

Scaling, monitoring and troubleshooting the Sagaz outbox worker deployed from the
Kustomize manifests. How to deploy it is in
[Kubernetes deployment](../../infrastructure/deployment/kubernetes.md).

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
    - type: Pods
      pods:
        metric:
          name: sagaz_outbox_pending_events_total
        target:
          type: AverageValue
          averageValue: "1000"
    - type: Resource
      resource:
        name: cpu
        target:
          type: Utilization
          averageUtilization: 70
```

The `Pods` metric needs a custom metrics adapter (such as prometheus-adapter) that reads
the worker's `/metrics` (port 8000); without one, the HPA scales up on CPU only, and
Kubernetes skips a scale-down while a metric cannot be fetched.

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

The worker serves `/metrics` on `METRICS_PORT` (8000), with its probes:

```bash
kubectl port-forward -n sagaz deploy/outbox-worker 8000:8000
curl -i http://localhost:8000/health/live    # 200 while the event loop answers
curl -i http://localhost:8000/health/ready   # 503 with the reason until it runs with a connected broker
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

## Related

- [Kubernetes deployment](../../infrastructure/deployment/kubernetes.md)
- [PostgreSQL runbook](postgres.md)
- [K8s Topology Diagram](../../infrastructure/k8s-topology.md)
