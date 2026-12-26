# PostgreSQL runbook

Day-to-day operation of the high-availability PostgreSQL setup. The topology, services
and PgBouncer pools are in
[High-availability PostgreSQL](../../infrastructure/deployment/ha-postgres.md). Run the
`docker-compose` commands from `sagaz/deployment/resources/local/postgres/`.

## Retention

The sagaz storage backends create their own tables, and the tables are not partitioned
([Tables and retention](../../infrastructure/deployment/ha-postgres.md#tables-and-retention)).
Keep them small with the storage's retention methods. Run them from your own scheduler,
such as a cron job or a Kubernetes CronJob running the worker image. The saga log's
history is never deleted: see
[Saga log maintenance](../saga-log-maintenance.md#retention).

```python
from datetime import timedelta

from sagaz.core.outbox import ConsumerInbox
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from sagaz.integrations.webhook_status import cleanup_webhook_status

outbox = PostgreSQLOutboxStorage(database_url)
await outbox.initialize()
await outbox.archive_sent_events(older_than_days=7)  # sent events -> saga_outbox_archive
await outbox.close()

log = PostgreSQLSagaLogStore(database_url)
# a consumer's finished deliveries in saga_delivery (current tenant scope)
await ConsumerInbox(log, "order-service").cleanup_old_entries(older_than_days=90)
await log.close()

async with PostgreSQLSagaStorage(database_url) as sagas:
    # webhook status records (FastAPI/Flask/Django integrations), see webhook-status-tracking
    await cleanup_webhook_status(sagas, older_than=timedelta(days=90))
```

---

## Monitoring & Health Checks

### PgBouncer Monitoring

```bash
# View pool statistics (local)
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW POOLS;"
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW STATS;"

# K8s (exec into pod)
kubectl exec -it -n sagaz pgbouncer-rw-xxx -- psql -h 127.0.0.1 -p 5432 -U postgres -d pgbouncer -c "SHOW POOLS;"
```

### Replication Monitoring

```bash
# Check replication status (local)
docker-compose exec postgres-primary psql -U postgres -c "SELECT * FROM pg_stat_replication;"

# Check replication lag
docker-compose exec postgres-primary psql -U postgres -c "
  SELECT 
    client_addr, 
    state,
    pg_wal_lsn_diff(pg_current_wal_lsn(), sent_lsn) AS sending_lag_bytes,
    pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS replay_lag_bytes
  FROM pg_stat_replication;
"

# Verify replica is in recovery mode
docker-compose exec postgres-replica psql -U postgres -c "SELECT pg_is_in_recovery();"  # Should return 't'
```

### Kubernetes Monitoring

```bash
# Check StatefulSet status
kubectl get statefulset postgresql -n sagaz

# Check pod status
kubectl get pods -n sagaz -l app=postgresql

# Check PgBouncer deployment
kubectl get deploy -n sagaz | grep pgbouncer

# View logs
kubectl logs -n sagaz postgresql-0  # Primary
kubectl logs -n sagaz postgresql-1  # Replica 1
kubectl logs -n sagaz -l app=pgbouncer,pool-type=write  # Write pool
```

---

## Common Operations

### Add/Remove Read Replicas

**Docker Compose:**
```yaml
# Edit docker-compose.yaml - add postgres-replica-2
```

**Kubernetes:**
```bash
# Scale StatefulSet
kubectl scale statefulset postgresql --replicas=5 -n sagaz

# Verify
kubectl get pods -n sagaz -l app=postgresql
```

### Test Replication

```bash
# Write on primary (local), in a scratch table
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "CREATE TABLE replication_check (id int); INSERT INTO replication_check VALUES (1);"

# Wait 1-2 seconds for replication
sleep 2

# Query from replica
docker-compose exec postgres-replica psql -U postgres -d sagaz -c \
  "SELECT COUNT(*) FROM replication_check;"
# Should return: 1

# Clean up
docker-compose exec postgres-primary psql -U postgres -d sagaz -c "DROP TABLE replication_check;"
```

---

## Troubleshooting

### Replica Not Syncing

**Symptoms:** Replication lag growing, replica not receiving updates

**Solution:**
```bash
# 1. Check primary's replication status
docker-compose exec postgres-primary psql -U postgres -c "SELECT * FROM pg_stat_replication;"

# 2. Check replica logs
docker-compose logs postgres-replica | grep -i error

# 3. Restart replica
docker-compose restart postgres-replica

# 4. If still broken, re-clone from the primary: an empty volume starts with pg_basebackup
docker-compose stop postgres-replica
docker-compose rm -f postgres-replica
docker volume rm "$(basename "$PWD")_postgres_replica_data"
docker-compose up -d postgres-replica
```

### PgBouncer Pool Exhaustion

**Symptoms:** Connection errors, "no more connections allowed"

**Solution:**
```bash
# 1. Check pool status
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW POOLS;"

# 2. Find the clients that hold connections, and fix or stop that application
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW CLIENTS;"
# Last resort: drop every client and server connection of the database
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "KILL sagaz;"
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "RESUME sagaz;"

# 3. Raise DEFAULT_POOL_SIZE of pgbouncer-rw in docker-compose.yaml (25), then:
docker-compose up -d pgbouncer-rw
```

### Out of Disk Space

1. Find the largest tables:

    ```bash
    docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
      "SELECT relname, pg_size_pretty(pg_total_relation_size(relid))
       FROM pg_statio_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 10;"
    ```

2. Run the [retention methods](#retention) with shorter periods: `archive_sent_events`,
   `cleanup_old_entries`, `cleanup_webhook_status`.
3. `VACUUM` reclaims the space for reuse. `VACUUM FULL` returns it to the file system,
   but locks the table while it runs.

---

## Performance Tuning

### Recommended Settings (postgresql.conf)

```ini
# Memory
shared_buffers = 1GB              # 25% of system RAM
effective_cache_size = 3GB        # 75% of system RAM
work_mem = 10MB                   # Per-operation memory
maintenance_work_mem = 256MB      # For VACUUM, index creation

# Checkpoints
checkpoint_completion_target = 0.9
wal_buffers = 16MB
min_wal_size = 1GB
max_wal_size = 4GB

# Query Planner
random_page_cost = 1.1            # For SSD
effective_io_concurrency = 200    # For SSD

# Connections
max_connections = 200             # + PgBouncer = many more clients

# Autovacuum (the outbox and inbox churn)
autovacuum_max_workers = 4
autovacuum_naptime = 10s
```

### Index Optimization

```sql
-- Rebuild bloated indexes
REINDEX INDEX CONCURRENTLY idx_outbox_pending;
```

---

## Performance Targets

| Metric | Target | Notes |
|--------|--------|-------|
| Saga execution write latency | < 50ms (p99) | Via pgbouncer-rw |
| Analytics query latency | < 200ms (p95) | Via pgbouncer-ro |
| Replication lag | < 5 seconds (p99) | Local/K8s |
| PgBouncer overhead | < 1ms | Connection pooling |

---

## Deployment Checklist

### Before Production

- [ ] Change all default passwords
- [ ] Enable PostgreSQL SSL/TLS
- [ ] Configure automated backups (pg_basebackup + WAL archiving)
- [ ] Set up monitoring alerts (replication lag, pool saturation)
- [ ] Test failover scenarios
- [ ] Load test with realistic traffic
- [ ] Schedule the retention methods (outbox archive, inbox, webhook status)
- [ ] Configure external volumes (K8s persistent storage)
- [ ] Set up log aggregation (ELK/Loki)
- [ ] Document runbook for operations team

### Ongoing Maintenance

- [ ] Monitor table growth weekly
- [ ] Review replication lag daily
- [ ] Check PgBouncer pool saturation
- [ ] Check autovacuum keeps up on `saga_outbox` and `saga_delivery`
- [ ] Test backups & restore procedures
- [ ] Update PostgreSQL minor versions
- [ ] Audit security settings quarterly

## Related

- [High-availability PostgreSQL](../../infrastructure/deployment/ha-postgres.md)
- [Kubernetes runbook](kubernetes.md)
- [Local Setup Guide](https://github.com/brunolnetto/sagaz/blob/develop/sagaz/deployment/resources/local/postgres/README.md)
