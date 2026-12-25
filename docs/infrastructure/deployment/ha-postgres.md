# Sagaz High-Availability PostgreSQL - Quick Reference

---

## Quick Start

### Local Development (Docker Compose)

```bash
# Initialize HA setup: answer yes to high availability
# (copies local/postgres/docker-compose.yaml, init-primary.sh and init-extensions.sql)
sagaz init --local

# Start all services (PostgreSQL primary + replica + PgBouncer + monitoring)
docker-compose up -d

# Verify all services are running
docker-compose ps

# Once a sagaz process has initialized its storage, list the tables it created
docker-compose exec postgres-primary psql -U postgres -d sagaz -c "\dt"
```

### Kubernetes (Production)

```bash
# Copy the K8s manifests: mode k8s, PostgreSQL, high availability
sagaz setup

# Namespace, config, secrets and outbox workers
# (edit k8s/base/secrets.yaml first; the broker is external)
kubectl apply -k k8s/base

# Deploy HA PostgreSQL (StatefulSet + PgBouncer)
kubectl apply -k k8s/database/ha

# Create the sagaz tables (the storage backends' own DDL, run by the worker image)
kubectl apply -f k8s/jobs/migration-job.yaml

# Monitor deployment
kubectl get pods -n sagaz -w
```

---

## Architecture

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
      │  - The sagaz tables                           │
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

## Tables and retention

The template creates no sagaz table. The storage backends create theirs, with their own
schema, the first time they initialize. They use `CREATE TABLE IF NOT EXISTS` and record
the version in `sagaz_schema_version`. The tables are:

- `sagas` and `saga_steps`, from the saga storage;
- `saga_outbox` and `saga_outbox_archive`, from the outbox storage;
- the saga log's tables, among them `saga_delivery`, where consumers deduplicate.

On Kubernetes the migration Job runs the same DDL before the workers start. A table
created beforehand with another schema would be kept as it is and break the backends.
So `tests/unit/deployment/test_postgres_template_schema.py` rejects a template that
creates one. `tests/integration/test_postgres_template_schema.py` runs the backends on a
database the template's SQL prepared.

The only SQL the template runs, `init-extensions.sql`, enables `pg_stat_statements` on
the `sagaz` database when the primary is first initialized.

The tables are not partitioned. PostgreSQL requires the partition key in every primary
key and unique constraint of a partitioned table. The sagaz keys hold no time column:
`event_id` for the outbox, `(tenant_id, saga_id)` for sagas. Partitioning them by time
would change the constraints the backends rely on. Keep the tables small with the
storage's retention methods instead, run from your own scheduler. The saga log's history
is never deleted ([Saga log maintenance](../../operations/saga-log-maintenance.md#retention)).

| Table | Retention | Method |
|-------|-----------|--------|
| `saga_outbox` | sent events move to `saga_outbox_archive` | `PostgreSQLOutboxStorage.archive_sent_events(older_than_days=7)` |
| `saga_delivery` (consumers and participants) | per participant and tenant | `ConsumerInbox.cleanup_old_entries(older_than_days)`, `SagaLogParticipantState.prune(older_than)`, or `PostgreSQLSagaLogStore.delete_deliveries(name, before)` |
| `sagas`, `saga_steps` | finished sagas written by 2.x, before `sagaz migrate unify` | `PostgreSQLSagaStorage.cleanup_completed_sagas(older_than, statuses=None)` |
| `sagas` (`__sagaz_webhooks__` records) | finished webhooks | `sagaz.integrations.webhook_status.cleanup_webhook_status(storage, older_than)` |

---

## PgBouncer Configuration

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

## Additional Resources

- **Operations runbook:** [PostgreSQL runbook](../../operations/runbooks/postgres.md) (monitoring, common operations, troubleshooting, tuning, checklist)
- **Local Setup Guide:** [sagaz/deployment/resources/local/postgres/README.md](https://github.com/brunolnetto/sagaz/blob/main/sagaz/deployment/resources/local/postgres/README.md)

---

**Questions or Issues?**  
Open an issue: https://github.com/brunolnetto/sagaz/issues

**Want to contribute?**  
See [CONTRIBUTING.md](../../contributing/index.md)
