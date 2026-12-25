# Multi-tenancy overhead benchmark

How much slower are sagas when they run as many tenants instead of one? ADR-020 sets the
target: *1000 tenants × 10 concurrent sagas with < 5% overhead versus single-tenant*.
This page reports a scaled-down run on a laptop and gives the command to run the full
size yourself.

!!! note "Measured on 1.9.0, before the unified saga log"
    Every figure on this page was measured on the 1.9.0 development line (November 2026,
    commit `498c8d6`). Sagas then stored their state in the saga storage's `sagas` and
    `saga_steps` tables. Sagas now record on the
    [unified saga log](../../library/state/unified-saga-log.md), and the harness runs
    them there. The statement counts, the row-level security ablation and the
    `set_config` analysis below describe the saga storage, not the saga log. They have
    not been measured again: rerun the harness for current figures.

**Result.**

- On PostgreSQL, a single-tenant saga (the default tenant) sends 11 statements, the same
  as with no tenant SQL at all. A multi-tenant saga sends 13.
- The 2 extra statements are one `set_config` round trip per acquired connection. They
  cost about 2 ms of a 12 ms saga (16%) when the database round trip dominates, and a
  smaller share with synchronous commit.
- Row-level security costs nothing measurable.
- On the in-memory, SQLite and Redis backends, running sagas as many tenants adds no
  storage work.
- The tenancy machinery adds 2.6–4.4 µs of client CPU per saga: 0.02–0.41% of a saga's
  time on the measured backends.

The 11-statement figure comes from the
[default-tenant measurement](#the-default-tenant-skips-set_config). The tables before it
were measured earlier, when every PostgreSQL saga sent 13 statements, single-tenant
included. Multi-tenant and single-tenant sagas then did the same storage work. The
end-to-end medians are within this shared machine's run-to-run noise (about ±15%). They
neither show nor rule out a difference that small: the two load-independent
measurements established the < 5% bound.

## What is measured

The harness is in [`benchmarks/tenancy/`](https://github.com/brunolnetto/sagaz/tree/develop/benchmarks/tenancy).
It is not part of the `sagaz` package, because it needs real databases.

- **Workload**: a declarative saga with four steps, `reserve` → `charge` → `ship` →
  `notify`. The first two have compensations. Metrics and logging listeners are off.
  The harness records the saga on the backend's saga log (`SagaConfig(saga_log=...)`);
  the in-memory backend uses the config's own log. The measured runs persisted the
  state at start and end through `SagaConfig(storage=...)` instead.
- **No step work** by default (`--step-sleep-ms 0`). Sleeping would add the same fixed
  wait to both modes and hide the overhead, so this is the worst case for the ratio.
- **Modes**, on the same storage, with the same number of sagas:
  - `baseline`: every saga in the default tenant (`Saga.run(ctx)`, no `tenant=`);
  - `multi`: T tenants × S concurrent sagas, each run with
    `tenant=TenantContext(...)`. Quotas are set to exactly the load
    (`max_concurrent_sagas=S`, plus step-duration and retry caps): quota checks run on
    every saga but never reject;
  - `multi-registry`: the same, with tenant ids resolved through a `TenantRegistry`.
- **Concurrency**: T × S workers start together, each running `--sagas-per-worker` sagas
  one after another. In `baseline` the same number of workers runs without tenants.
- **Interleaving**: each round runs every mode once, back to back. The order rotates
  each round: AB, BA, AB, … for two modes.
- **Checks on each run**:
  - no saga may fail;
  - no state may fail to persist (sagaz only logs such failures);
  - sampled sagas must be stored as completed in their own tenant, and be invisible to
    the default tenant.
- **Garbage collection**: before each run, all live objects are frozen out of the
  garbage collector. The in-memory store keeps every saga, and collecting that growing
  heap made each run slower than the last.
- **Reported**:
  - throughput, in sagas per second of wall time, as the median over rounds;
  - p50/p95/p99 saga latency, as the median over rounds;
  - the overhead of a mode over a reference: `wall(mode) / wall(reference) − 1` per
    round, reported as median [min, max].
- **Load-independent measurements**:
  - *Tenancy machinery*: the work `Saga.run(..., tenant=...)` adds, timed alone in a
    loop, and its share of each backend's time per saga. That work resolves the tenant,
    checks the context, takes a quota slot, enters the scope and copies the context.
  - *Statements per saga* (PostgreSQL): every statement sent through asyncpg is counted
    while 20 sagas run in each mode.
- **PostgreSQL**: the harness creates a scratch database and a `NOSUPERUSER NOBYPASSRLS`
  role that owns the tables, so the `FORCE` row-level security policy applies. It runs
  *both* modes as that role.
- **PostgreSQL ablations** (`--postgres-ablations`):
  - `*-rls-off` turns row-level security off on the saga tables;
  - `baseline-no-tenant-sql` also skips the `set_config` that sagaz runs on every
    acquired connection. It is close to sagaz without tenancy: the tenant column and
    filters remain.

  The ablations toggle row-level security on `sagas` and `saga_steps`. Those tables no
  longer receive saga state, so the ablations no longer isolate a cost of the saga
  writes.

## Machine

| | |
|---|---|
| CPU | 11th Gen Intel Core i7-11390H, 8 logical CPUs (4 cores × 2 threads) |
| RAM | 12 GB (11,963 MB), shared with other workloads |
| OS | `Linux 6.18.58.1-microsoft-standard-WSL2 #1 SMP PREEMPT_DYNAMIC Tue Oct 27 00:24:11 UTC 2026 x86_64 GNU/Linux` (WSL2) |
| Python | 3.13.5 |
| PostgreSQL | 16.15 (`postgres:16-alpine`, Docker 29.9.3 via testcontainers) |
| Redis | 7.4.6 (`redis:7-alpine`) |
| SQLite | 3.49.1, file in a temporary directory |
| sagaz | 1.9.0 development line, commit `498c8d6` |

The machine was **not idle**. Other development sessions, test suites and containers
ran throughout: load average 4–7 during the documented runs, up to 18 during earlier
runs. Throughput varied by up to 3× between consecutive runs of the same mode. Runs
occasionally stalled for 20–25 s, on PostgreSQL with synchronous commit and on SQLite,
in every mode alike; this is consistent with disk flush stalls. Hence the interleaving,
the medians and the load-independent measurements.

## Results: 100 tenants × 10 concurrent sagas

```bash
python -m benchmarks.tenancy --backends memory,sqlite,postgres,redis \
    --postgres-admin-url postgresql://postgres:***@localhost:PORT/test \
    --redis-url redis://localhost:PORT \
    --json docs/benchmarks/tenancy-overhead.json
```

Defaults: 100 tenants × 10 concurrent sagas = 1,000 sagas per run, 1 warm-up run per
mode and 10 measured rounds. The PostgreSQL pool has 20 connections, with synchronous
commit on.
Raw data: [`tenancy-overhead.json`](tenancy-overhead.json).

| Backend | Mode | Sagas/s (median) | Sagas/s range | p50 ms | p95 ms | p99 ms | Overhead vs baseline (median [min, max]) |
|---|---|---:|---:|---:|---:|---:|---|
| memory | baseline | 936 | 538-1,447 | 719.4 | 959.0 | 983.7 | - |
| memory | multi | 873 | 483-1,097 | 762.9 | 1033.3 | 1054.9 | +15.6% [-15.5%, +73.7%] |
| memory | multi-registry | 907 | 704-1,346 | 773.1 | 1007.6 | 1026.0 | -5.7% [-23.6%, +49.2%] |
| sqlite | baseline | 452 | 205-706 | 1929.2 | 2073.3 | 2086.1 | - |
| sqlite | multi | 396 | 264-669 | 2172.3 | 2366.9 | 2374.6 | +9.4% [-30.8%, +52.1%] |
| sqlite | multi-registry | 383 | 171-659 | 2190.9 | 2460.4 | 2483.2 | +14.5% [-19.4%, +42.5%] |
| postgres | baseline | 191 | 44-243 | 3867.5 | 4949.1 | 5045.5 | - |
| postgres | multi | 211 | 166-245 | 3128.9 | 4397.0 | 4425.8 | -8.6% [-73.3%, +10.1%] |
| postgres | multi-registry | 180 | 37-223 | 3695.9 | 5245.9 | 5273.6 | +2.8% [-69.4%, +119.5%] |
| redis | baseline | 650 | 473-766 | 1149.8 | 1388.9 | 1412.0 | - |
| redis | multi | 643 | 603-848 | 1184.9 | 1403.3 | 1421.8 | +0.7% [-24.6%, +20.8%] |
| redis | multi-registry | 690 | 516-800 | 1109.2 | 1305.5 | 1322.5 | -2.6% [-26.1%, +21.2%] |

Latencies are high because all 1,000 sagas start at once. p50 is mostly time spent
queued behind the other sagas for the event loop, the SQLite connection or the
PostgreSQL pool, equally in every mode.

Load-independent measurements from the same run:

| | |
|---|---|
| Tenancy machinery per saga | 4.4 µs with a `TenantContext`, 4.3 µs with a registry id |
| Share of a saga's time (baseline `1 / throughput`) | memory 0.41%, SQLite 0.20%, PostgreSQL 0.08%, Redis 0.28% |
| PostgreSQL statements per saga | baseline 13, multi 13, multi-registry 13 |

## PostgreSQL: where tenancy support costs time

This run uses sequential sagas, so latency is not queueing. Commits do not wait for the
WAL flush, so the flush does not hide per-statement costs. It adds the ablation modes,
with 200 sagas per run and 15 rounds:

```bash
python -m benchmarks.tenancy --backends postgres --postgres-admin-url ... \
    --postgres-async-commit --postgres-ablations \
    --tenants 1 --sagas-per-tenant 1 --sagas-per-worker 200 --rounds 15 \
    --json docs/benchmarks/tenancy-overhead-postgres-ablations.json
```

Raw data: [`tenancy-overhead-postgres-ablations.json`](tenancy-overhead-postgres-ablations.json).

| Mode | RLS | `set_config` per connection | Statements per saga | p50 ms per saga (median of rounds) |
|---|---|---|---:|---:|
| baseline | on | yes | 13 | 12.1 |
| multi | on | yes | 13 | 12.3 |
| multi-registry | on | yes | 13 | 12.3 |
| baseline-rls-off | off | yes | 13 | 12.3 |
| multi-rls-off | off | yes | 13 | 12.4 |
| baseline-no-tenant-sql | off | no | 11 | 10.3 |

The paired wall-time overheads of this run are in the JSON and the harness output.
Stalls dominate them, with ranges of ±50% and more, so the per-saga p50 is the better
measure here.

- **Multi-tenant versus single-tenant**: the same statements, and p50 within 0.2 ms
  (12.3 versus 12.1 ms, inside the noise).
- **Row-level security**: no measurable cost (12.1 ms with, 12.3 ms without). The policy
  predicate is evaluated on rows already found through the `(tenant_id, saga_id)` key.
- **`set_config` per acquired connection**: 2 of the 13 statements of a saga, one per
  `save_saga_state`, that is per connection acquisition.
  - It costs 2.0 ms of 12.3 ms (about 16%, `baseline-rls-off` versus
    `baseline-no-tenant-sql`) in this round-trip-bound setup. That matches its 2/13
    share of the round trips.
  - In this measurement every mode paid it, single-tenant included. asyncpg's pool runs
    `RESET ALL` when a connection is released, so the tenant setting had to be set again
    on every acquisition.
  - With synchronous commit, the default and the main table's setting, the commit flush
    dominates and the share is smaller.

## Does it meet < 5%?

| Backend | Extra storage work per saga in `multi` | Client CPU added per saga | Share of saga time | End-to-end median (noise ±15%) |
|---|---|---:|---:|---:|
| in-memory | none (partition lookup by tenant) | 4.4 µs | 0.41% | +15.6% / −5.7% |
| SQLite | none (same statements, other tenant value) | 4.4 µs | 0.20% | +9.4% / +14.5% |
| PostgreSQL | none in these tables (13 = 13 statements; RLS not measurable). With the [default-tenant skip](#the-default-tenant-skips-set_config), 2 `set_config` statements more than the default tenant (13 versus 11) | 4.4 µs | 0.08% | −8.6% / +2.8% |
| Redis | none (same commands, tenant key prefix) | 4.4 µs | 0.28% | +0.7% / −2.6% |

Yes, by the measurements that can resolve it:

- In the tables above, multi-tenant sagas did no extra storage work on any backend.
- The extra client work is well under 1% of a saga.
- With the default-tenant skip, this still holds on the in-memory, SQLite and Redis
  backends. On PostgreSQL the default tenant became cheaper, so a multi-tenant saga does
  2 more statements than a single-tenant one.

The end-to-end medians cannot resolve 5% on this machine. `multi` and `multi-registry`
do the same work, apart from one dictionary lookup. Yet their medians differ by 21
points on the in-memory backend: that is the noise floor, and every end-to-end median
above is inside it.

The machinery once measured 27–36 µs per saga during the loaded runs: 2% of an
in-memory saga in the run that measured both. Most of it came from generator-based
context managers: an `@asynccontextmanager` for the quota slot nested with a
`@contextmanager` for the scope, plus asyncio's bookkeeping of every async generator.
`tenant_execution` became a small class: 9.7 → 3.0 µs for the wrapper alone, old and
new interleaved in one process. Inside whole in-memory sagas the difference is below
what this machine can resolve.

## The default tenant skips `set_config`

Pools that sagaz creates reset each released connection to the default tenant, within
asyncpg's own reset round trip. sagaz remembers which connections are at the default.
An acquisition for the default tenant on such a connection skips the `set_config`. Any
other tenant, and any connection sagaz does not know, is set every time, so isolation
is unchanged. Tests cover a connection released by one tenant and reused by the default
tenant, as a `NOSUPERUSER NOBYPASSRLS` role.

Statements per saga, measured before and after this change on local PostgreSQL 16.15,
with 20 tenants × 5 sagas, 3 rounds and the ablations:

| Mode | Before | After |
|---|---:|---:|
| baseline (default tenant) | 13 | **11** |
| baseline, RLS off | 13 | **11** |
| baseline, no tenant SQL | 11 | 11 |
| multi / multi-registry (other tenants) | 13 | 13 |

Single-tenant deployments send exactly the statements they would without tenancy
support. Multi-tenant sagas set their tenant once per acquisition.

## Run the full size

The criterion's configuration, 1000 tenants × 10 concurrent sagas (10,000 sagas per
run):

```bash
python -m benchmarks.tenancy --tenants 1000 --sagas-per-tenant 10 \
    --backends memory,sqlite,postgres,redis \
    --postgres-admin-url postgresql://postgres:PASSWORD@HOST:5432/postgres \
    --redis-url redis://HOST:6379 \
    --json tenancy-overhead-full.json
```

- `--postgres-admin-url` needs a role that may create databases and roles. The
  benchmark creates a `sagaz_bench_*` database and `NOSUPERUSER NOBYPASSRLS` role, and
  drops both at the end.
- `--postgres-url` uses an existing database and role as they are. Use a scratch
  database: its rows are left behind. The ablations need the role to own the tables.
- Redis keys use a unique `sagaz-bench-*` prefix (with a one-hour TTL) and are deleted
  at the end.
- Expect about 10× the time of the scaled-down run. That run took 7 minutes for all four
  backends here, so the full size takes over an hour.
- The in-memory backend keeps every saga of its session, about 8 KB each. 33 runs ×
  10,000 sagas is roughly 2.6 GB: check free memory first, or run it separately with
  fewer rounds. The other backends hold only the sagas in flight.
- On a quiet machine, add rounds (`--rounds 20`) for tighter medians. `--help` lists
  every option, including `--step-sleep-ms` for simulated step work.

The scaled-down default (100 × 10) keeps one run around a second in memory and a few
seconds on the I/O backends. So 10 interleaved rounds of three modes on four backends
fit in about 10 minutes on a shared laptop. It exercises the per-saga work and every
per-tenant structure the same way: partitions, key prefixes and quota counters.

## Automated check

`tests/integration/test_tenancy_overhead.py` runs 20 tenants × 5 sagas for 7 rounds on
every backend. Its markers are `integration`, `performance` and `slow`, so the unit
suite does not run it. PostgreSQL runs as an ordinary role, in the test containers. It
asserts:

- PostgreSQL row-level security is enforced.
- On the saga log, a multi-tenant saga sends between *steps* + 2 and *steps* + 8
  statements more than a single-tenant one. A tenant sets `set_config` on each
  acquisition, about once per log operation; the default tenant skips it.
- The median paired overhead stays below **50%**. The bound is deliberately loose: on a
  shared laptop a single pair of runs can differ by ±40% without any code change. It
  catches gross regressions, such as an extra query per step or a pool per tenant. It
  does not check the < 5% target, which the statement count and the machinery timing
  cover.

```bash
pytest tests/integration/test_tenancy_overhead.py -m performance -v -s
```
