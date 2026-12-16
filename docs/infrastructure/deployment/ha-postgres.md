# Sagaz High-Availability PostgreSQL - Quick Reference

**Version:** 1.1.2  
**Last Updated:** 2026-04-08

---

## 🚀 Quick Start

### Local Development (Docker Compose)

```bash
# Initialize HA setup: answer yes to high availability
# (copies local/postgres/docker-compose.yaml, init-primary.sh and partitioning/)
sagaz init --local

# Start all services (PostgreSQL primary + replica + PgBouncer + monitoring)
docker-compose up -d

# Wait for initialization (check logs)
docker-compose logs -f postgres-init

# Verify all services are running
docker-compose ps

# Check partition statistics
docker-compose exec postgres-primary psql -U postgres -d sagaz -c "SELECT * FROM get_partition_statistics();"
```

### Kubernetes (Production)

```bash
# Copy the K8s manifests: mode k8s, PostgreSQL, high availability
sagaz setup

# Namespace, config, secrets and outbox workers
# (edit k8s/base/secrets.yaml first; the broker is external)
kubectl apply -k k8s/base

# Deploy HA PostgreSQL (StatefulSet + PgBouncer + partitioning SQL)
kubectl apply -k k8s/database/ha

# Run migrations
kubectl apply -f k8s/jobs/migration-job.yaml

# Monitor deployment
kubectl get pods -n sagaz -w
```

---

## 📐 Architecture

### Component Overview

```
┌─────────────────────────────────────────────────────────────────┐
│                        Application Layer                         │
│  ┌──────────────────┐                 ┌──────────────────┐       │
│  │  Saga Workers    │                 │  Analytics/      │       │
│  │  (OLTP writes)   │                 │  Dashboards      │       │
│  └────────┬─────────┘                 └────────┬─────────┘       │
└───────────┼──────────────────────────────────┼<br/>────────────────┘
            │                                  │
   ┌────────▼──────────┐            ┌──────────▼──────────┐
   │  PgBouncer-RW     │            │  PgBouncer-RO       │
   │  (Transaction)    │            │  (Session)          │
   │  Port: 6432       │            │  Port: 6433         │
   └────────┬──────────┘            └──────────┬──────────┘
            │                                  │
      ┌─────▼──────────────────────────────────▼──────┐
      │         PostgreSQL Primary (pod-0)            │
      │  - OLTP transactions                          │
      │  - Partitioned tables                         │
      │  - Port: 5432                                 │
      └─────┬─────────────────────────────────────────┘
            │ (streaming replication)
            │
   ┌────────▼──────────┐          ┌─────────────────┐
   │  Replica (pod-1)  │          │  Replica (pod-2) │
   │  OLAP queries     │          │  OLAP queries   │
   │  Port: 5432       │          │  Port: 5432     │
   └───────────────────┘          └─────────────────┘
```

### Services & Endpoints

| Component | Port | Purpose | Connection String |
|-----------|------|---------|-------------------|
| **postgres-primary** | 5432 | Write master | `postgresql://postgres:postgres@postgres-primary:5432/sagaz` |
| **postgres-replica** | 5433 (local)<br/>5432 (K8s) | Read replicas | `postgresql://postgres:postgres@postgres-replica:5433/sagaz` |
| **pgbouncer-rw** | 6432 | Write pool (transaction mode) | `postgresql://postgres:postgres@pgbouncer-rw:6432/sagaz` |
| **pgbouncer-ro** | 6433 | Read pool (session mode) | `postgresql://postgres:postgres@pgbouncer-ro:6433/sagaz` |

---

## 🗂️ Table Partitioning

### Partitioned Tables

| Table | Partition Interval | Retention | Purpose |
|-------|-------------------|-----------|---------|
| `saga_executions` | Monthly | 12 months | Saga state & history |
| `saga_outbox` | Daily | 30 days | Transactional outbox events |
| `saga_audit_log` | Monthly | 12 months | Audit trail |
| `consumer_inbox` | **Not partitioned** | 90 days | Idempotency (fast PK lookups) |

### Partition Naming

```sql
-- saga_executions partitions (monthly)
saga_executions_y2025m01  -- January 2025
saga_executions_y2025m02  -- February 2025
...

-- saga_outbox partitions (daily)
saga_outbox_y2025m01d15   -- January 15, 2025
saga_outbox_y2025m01d16   -- January 16, 2025
...

-- saga_audit_log partitions (monthly)
saga_audit_log_y2025m01   -- January 2025
...
```

Creating, maintaining and dropping partitions is covered in the
[PostgreSQL runbook](../../operations/runbooks/postgres.md#partition-management).

---

## 🔧 PgBouncer Configuration

### Write Pool (pgbouncer-rw)

**Configuration:**
```ini
pool_mode = transaction     # Stateless, fast
max_client_conn = 200        # App connections
default_pool_size = 25       # Postgres connections
min_pool_size = 5            # Keep-alive
server_lifetime = 3600       # 1 hour
```

**Use for:**
- ✅ Saga executions
- ✅ Outbox inserts
- ✅ Inbox deduplication checks
- ✅ Short OLTP transactions

### Read Pool (pgbouncer-ro)

**Configuration:**
```ini
pool_mode = session          # Supports long queries
max_client_conn = 300        # More clients
default_pool_size = 50       # More connections
min_pool_size = 10           # Baseline
server_lifetime = 7200       # 2 hours
```

**Use for:**
- ✅ Grafana dashboards
- ✅ Analytics queries
- ✅ Reporting APIs
- ✅ Long-running SELECT queries

---

## 📚 Additional Resources

- **Operations runbook:** [PostgreSQL runbook](../../operations/runbooks/postgres.md) (monitoring, common operations, troubleshooting, tuning, checklist)
- **Local Setup Guide:** [sagaz/deployment/resources/local/postgres/README.md](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/local/postgres/README.md)

---

**Questions or Issues?**  
Open an issue: https://github.com/brunolnetto/sagaz/issues

**Want to contribute?**  
See [CONTRIBUTING.md](../../contributing/index.md)
