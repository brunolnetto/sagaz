# Sagaz High-Availability PostgreSQL Setup

Complete production-ready PostgreSQL deployment with:
- **Primary/Replica** streaming replication
- **PgBouncer** connection pooling (separate RW/RO pools)
- **The sagaz tables created by sagaz itself** (the template creates none)
- **Monitoring** (Prometheus + Grafana)

---

## Quick Start

```bash
# 1. Start all services
docker-compose up -d

# 2. Verify services are healthy
docker-compose ps

# 3. Open Grafana dashboard
open http://localhost:3000
```

---

## Architecture

```
Application
    │
    ├─► PgBouncer-RW (6432) ──► PostgreSQL Primary (5432)
    │                              │
    │                              │ (streaming replication)
    │                              ▼
    └─► PgBouncer-RO (6433) ──► PostgreSQL Replica (5433)
```

**OLTP (Write Traffic):**
- Application → `pgbouncer-rw:6432` → `postgres-primary:5432`
- Pool mode: `transaction` (fast, stateless)
- Use for: Saga executions, outbox writes, inbox checks

**OLAP (Read Traffic):**
- Dashboards → `pgbouncer-ro:6433` → `postgres-replica:5432`
- Pool mode: `session` (supports long queries)
- Use for: Analytics, Grafana dashboards, reporting

---

## Connection Strings

```bash
# OLTP - Write operations (saga orchestration)
SAGAZ_STORAGE_URL="postgresql://postgres:postgres@localhost:6432/sagaz"

# OLAP - Read operations (analytics, dashboards)
SAGAZ_ANALYTICS_URL="postgresql://postgres:postgres@localhost:6433/sagaz"

# Direct connections (for debugging)
POSTGRES_PRIMARY="postgresql://postgres:postgres@localhost:5432/sagaz"
POSTGRES_REPLICA="postgresql://postgres:postgres@localhost:5433/sagaz"
```

---

## Services

| Service | Port | Purpose | Health Check |
|---------|------|---------|--------------|
| `postgres-primary` | 5432 | Write master | `docker-compose exec postgres-primary pg_isready` |
| `postgres-replica` | 5433 | Read replica | `docker-compose exec postgres-replica pg_isready` |
| `pgbouncer-rw` | 6432 | Write pool | `psql -h localhost -p 6432 -U postgres -d pgbouncer -c 'SHOW POOLS;'` |
| `pgbouncer-ro` | 6433 | Read pool | `psql -h localhost -p 6433 -U postgres -d pgbouncer -c 'SHOW POOLS;'` |
| `redis` | 6379 | Broker/Cache | `redis-cli ping` |
| `prometheus` | 9090 | Metrics | http://localhost:9090 |
| `grafana` | 3000 | Dashboards | http://localhost:3000 |

Grafana is provisioned with the Prometheus datasource
(`monitoring/grafana/provisioning/`) and the sagaz dashboards of
`k8s/monitoring/dashboards/`, mounted from there. `sagaz init` copies those dashboards to
`./monitoring/grafana/dashboards` and mounts that copy instead.

The PostgreSQL volumes are mounted at `/var/lib/postgresql`: since PostgreSQL 18 the
image keeps its data in `/var/lib/postgresql/<major>/docker`. The replica keeps its own
in `/var/lib/postgresql/replica`.

---

## Tables

The template creates no sagaz table. The storage backends create theirs, with their own
schema, when they first initialize (`sagas`, `saga_steps`, `saga_outbox`,
`saga_outbox_archive`, `consumer_inbox`, and the unified saga log's tables): a table
created beforehand with another schema would be kept as it is and break them.
`init-primary.sh` creates the replication role, and `init-extensions.sql` enables
`pg_stat_statements`; both run once, when the primary's data directory is created.

The tables are not partitioned: their primary keys hold no time column, which
PostgreSQL requires of a table partitioned by time. Keep them small with the storage's
retention methods (`archive_sent_events`, `cleanup_inbox`, `cleanup_completed_sagas`),
see the [PostgreSQL runbook](../../../../../docs/operations/runbooks/postgres.md).

---

## PgBouncer Configuration

### Write Pool (pgbouncer-rw)

```ini
pool_mode = transaction       # Fast, stateless connections
max_client_conn = 200          # Max app connections
default_pool_size = 25         # Connections to PostgreSQL
min_pool_size = 5              # Minimum kept open
server_lifetime = 3600         # Recycle connection after 1 hour
```

**Best for:** Saga executions, outbox inserts, short transactions

### Read Pool (pgbouncer-ro)

```ini
pool_mode = session            # Supports long queries
max_client_conn = 300          # Higher for dashboard users
default_pool_size = 50         # More connections for analytics
min_pool_size = 10             # Baseline for dashboards
server_lifetime = 7200         # Longer lifetime for analytics
```

**Best for:** Grafana dashboards, reporting queries, analytics

### Monitoring PgBouncer

```bash
# View pool statistics
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW POOLS;"
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW STATS;"

# Kill idle connections
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "KILL client_id;"
```

---

## Replication Monitoring

```bash
# Check replication status on primary
docker-compose exec postgres-primary psql -U postgres -c \
  "SELECT * FROM pg_stat_replication;"

# Check replication lag
docker-compose exec postgres-primary psql -U postgres -c \
  "SELECT client_addr, state, 
          pg_wal_lsn_diff(pg_current_wal_lsn(), sent_lsn) AS sending_lag_bytes,
          pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn) AS replay_lag_bytes
   FROM pg_stat_replication;"

# Verify replica is in recovery mode
docker-compose exec postgres-replica psql -U postgres -c \
  "SELECT pg_is_in_recovery();"  -- Should return 't' (true)
```

**Expected lag:** < 1 second for local Docker setup

---

## Testing Replication

```bash
# Write on the primary, in a scratch table
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "CREATE TABLE replication_check (id int); INSERT INTO replication_check VALUES (1);"

# Verify the row is visible on the replica
sleep 2  # Wait for replication
docker-compose exec postgres-replica psql -U postgres -d sagaz -c \
  "SELECT COUNT(*) FROM replication_check;"

# Clean up
docker-compose exec postgres-primary psql -U postgres -d sagaz -c "DROP TABLE replication_check;"
```

---

## Performance Testing

```bash
# Generate load (requires pgbench)
docker-compose exec postgres-primary pgbench -i -s 10 sagaz

# Run benchmark through PgBouncer
docker-compose exec postgres-primary pgbench -h pgbouncer-rw -p 5432 -U postgres -d sagaz -c 10 -j 2 -T 60

# Monitor connection pool
watch -n 1 "psql -h localhost -p 6432 -U postgres -d pgbouncer -c 'SHOW POOLS;'"
```

---

## Troubleshooting

### Replica Not Syncing

```bash
# Check primary WAL sender status
docker-compose exec postgres-primary psql -U postgres -c \
  "SELECT * FROM pg_stat_replication;"

# Check replica logs
docker-compose logs postgres-replica

# Restart replica
docker-compose restart postgres-replica
```

### PgBouncer Connection Errors

```bash
# Check pool status
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW POOLS;"

# Check for waiting clients
psql -h localhost -p 6432 -U postgres -d pgbouncer -c "SHOW CLIENTS;"

# Increase pool size (edit docker-compose.yaml and restart)
docker-compose up -d pgbouncer-rw
```

### Out of Space

```bash
# Check disk usage
docker system df

# Find the largest tables
docker-compose exec postgres-primary psql -U postgres -d sagaz -c \
  "SELECT relname, pg_size_pretty(pg_total_relation_size(relid))
   FROM pg_statio_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 10;"
```

Then run the storage's retention methods with shorter periods (see the runbook).

---

## End-to-end check

`.github/workflows/deployment-templates.yml` brings this preset up with
`docker compose up -d --wait` and runs `scripts/template_e2e/presets.py postgres`. Two
sagas record on the unified saga log in the primary, one that completes and one that
compensates. The check reads both transactions back from the replica through
`pgbouncer-ro` (6433), which must be a standby, and checks that `pgbouncer-rw` (6432)
reaches the primary.

---

## Production Deployment

For production use:

1. **Change passwords** in `docker-compose.yaml` and `init-primary.sh`
2. **Enable SSL/TLS** for PostgreSQL connections
3. **Schedule retention** (outbox archive, inbox and finished sagas cleanup)
4. **Configure backup** (pg_basebackup, WAL archiving)
5. **Add monitoring alerts** (replication lag, pool saturation)
6. **Use external volumes** for data persistence

See the Kubernetes deployment: `sagaz/deployment/resources/k8s/database/ha/postgresql-ha.yaml`

---

## Cleanup

```bash
# Stop all services
docker-compose down

# Remove all data (WARNING: DESTRUCTIVE)
docker-compose down -v

# Remove only specific volume
docker volume rm local-postgres_postgres_primary_data
```

---

## Next Steps

- [ ] Deploy to production (Kubernetes or VM)
- [ ] Add automated backups (pg_basebackup + WAL archiving)
- [ ] Configure Grafana alerts for replication lag
- [ ] Tune autovacuum for the outbox and inbox tables
- [ ] Add more read replicas for geographic distribution

---

**Documentation:**
- [HA PostgreSQL quick reference](../../../../../docs/infrastructure/deployment/ha-postgres.md): tables, pooling and replication
- [Kubernetes guide](../../../../../docs/infrastructure/deployment/kubernetes.md): the same topology on Kubernetes

**Support:** https://github.com/brunolnetto/sagaz/issues
