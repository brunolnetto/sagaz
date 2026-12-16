# PostgreSQL runbook

Day-to-day operation of the high-availability PostgreSQL setup: partition maintenance,
monitoring, common operations, troubleshooting and tuning. The topology, services and
PgBouncer pools are described in
[High-availability PostgreSQL](../../infrastructure/deployment/ha-postgres.md).

## Partition Management

These functions, and the `saga_executions` table used in the examples below, come from
the template's partitioning SQL. Sagaz itself does not read or write the partitioned
tables: see
[the warning on partitioned tables](../../infrastructure/deployment/ha-postgres.md#partitioned-tables).

```sql
-- View current partition statistics
SELECT * FROM get_partition_statistics();

-- Create new partition manually
SELECT create_saga_executions_partition('2025-12-01'::DATE);
SELECT create_saga_outbox_partition('2025-12-15'::DATE);

-- Run full maintenance (create future, drop old, analyze recent)
SELECT * FROM maintain_all_partitions();

-- Cleanup old inbox entries (90+ days)
SELECT cleanup_consumer_inbox(90);
```

---

## 📊 Monitoring & Health Checks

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

## 🛠️ Common Operations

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

### Manual Partition Creation

```sql
-- Create next month's saga_executions partition
SELECT create_saga_executions_partition('2025-02-01'::DATE);

-- Create next week of outbox partitions
SELECT create_saga_outbox_partition('2025-01-20'::DATE);
SELECT create_saga_outbox_partition('2025-01-21'::DATE);
-- ... repeat for 7 days
```

### Force Partition Maintenance

```bash
# Local
docker-compose exec postgres-primary psql -U postgres -d sagaz -c "SELECT * FROM maintain_all_partitions();"

# Kubernetes
kubectl exec -it -n sagaz postgresql-0 -- psql -U postgres -d sagaz -c "SELECT * FROM maintain_all_partitions();"
```

### Test Replication

```bash
# Insert on primary (local)
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "INSERT INTO saga_executions (saga_name, status) VALUES ('test-saga', 'SUCCESS');"

# Wait 1-2 seconds for replication
sleep 2

# Query from replica
docker-compose exec postgres-replica psql -U postgres -d sagaz -c \
  "SELECT COUNT(*) FROM saga_executions WHERE saga_name = 'test-saga';"
# Should return: 1
```

---

## 🚨 Troubleshooting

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

# 4. If still broken, re-clone from primary
docker-compose stop postgres-replica
docker volume rm local-postgres_postgres_replica_data
docker-compose up -d postgres-replica
```

### PgBouncer Pool Exhaustion

**Symptoms:** Connection errors, "no more connections allowed"

**Solution:**
```bash
# 1. Check pool status
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW POOLS;"

# 2. Kill idle connections
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW CLIENTS;"
# Note client IDs, then:
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "KILL <client_id>;"

# 3. Increase pool size (edit docker-compose.yaml)
# DEFAULT_POOL_SIZE: 50  # was 25
docker-compose up -d pgbouncer-rw
```

### Partition Creation Failed

**Symptoms:** postgres-init container errors

**Solution:**
```bash
# 1. Check init logs
docker-compose logs postgres-init

# 2. Manually run migrations
docker-compose exec postgres-primary psql -U postgres -d sagaz -f /partitioning/001_create_partitioned_tables.sql
docker-compose exec postgres-primary psql -U postgres -d sagaz -f /partitioning/002_partition_maintenance_functions.sql
docker-compose exec postgres-primary psql -U postgres -d sagaz -f /partitioning/003_initial_partitions.sql
```

### Out of Disk Space

**Solution:**
```bash
# 1. Drop old partitions manually
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "DROP TABLE saga_outbox_y2024m11d01 CASCADE;"

# 2. Run cleanup
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "SELECT maintain_all_partitions();"

# 3. Clean up inbox
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "SELECT cleanup_consumer_inbox(30);"  -- Keep only 30 days
```

---

## 📈 Performance Tuning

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

# Autovacuum (important for partitions!)
autovacuum_max_workers = 4
autovacuum_naptime = 10s
```

### Index Optimization

```sql
-- Add custom indexes if needed
CREATE INDEX idx_saga_custom ON saga_executions (saga_name, created_at DESC) 
  WHERE status IN ('RUNNING', 'PENDING');

-- Rebuild bloated indexes
REINDEX INDEX CONCURRENTLY idx_saga_executions_status_created;
```

---

## 🎯 Performance Targets

| Metric | Target | Notes |
|--------|--------|-------|
| Saga execution write latency | < 50ms (p99) | Via pgbouncer-rw |
| Analytics query latency | < 200ms (p95) | Via pgbouncer-ro |
| Replication lag | < 5 seconds (p99) | Local/K8s |
| PgBouncer overhead | < 1ms | Connection pooling |
| Partition maintenance | < 10 seconds | Daily cron job |

---

## ✅ Deployment Checklist

### Before Production

- [ ] Change all default passwords
- [ ] Enable PostgreSQL SSL/TLS
- [ ] Configure automated backups (pg_basebackup + WAL archiving)
- [ ] Set up monitoring alerts (replication lag, pool saturation)
- [ ] Test failover scenarios
- [ ] Load test with realistic traffic
- [ ] Review partition retention policies
- [ ] Configure external volumes (K8s persistent storage)
- [ ] Set up log aggregation (ELK/Loki)
- [ ] Document runbook for operations team

### Ongoing Maintenance

- [ ] Monitor partition growth weekly
- [ ] Review replication lag daily
- [ ] Check PgBouncer pool saturation
- [ ] Vacuum analyze partitions monthly
- [ ] Test backups & restore procedures
- [ ] Update PostgreSQL minor versions
- [ ] Audit security settings quarterly

## Related

- [High-availability PostgreSQL](../../infrastructure/deployment/ha-postgres.md)
- [Kubernetes runbook](kubernetes.md)
- [Local Setup Guide](https://github.com/brunolnetto/sagaz/blob/develop/sagaz/deployment/resources/local/postgres/README.md)
