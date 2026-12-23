# Testing Guide

How to run and write tests for the Sagaz library.

---

## TDD Workflow

All production code must be developed using **red-green-refactor**:

1. **Red** — Write a failing test that describes the desired behaviour.
2. **Green** — Write the minimal code to make the test pass.
3. **Refactor** — Clean up without changing observable behaviour; keep all tests green.

Never write implementation code before a failing test exists.

---

## Test Structure

Tests are separated into four categories. **Do not mix them.**

```
tests/
├── unit/                    # Fast, isolated — no I/O, no containers
│   ├── test_core.py
│   ├── test_context.py
│   ├── test_types.py
│   └── outbox/
│       ├── test_worker.py
│       ├── test_storage.py
│       └── test_brokers.py
│
├── integration/             # Real dependencies via testcontainers
│   ├── test_postgresql.py
│   ├── test_rabbitmq.py
│   └── test_kafka.py
│
├── e2e/                     # Full workflow across services
│   └── test_order_saga.py
│
├── performance/             # Benchmarks and throughput assertions
│   └── test_saga_throughput.py
│
└── conftest.py              # Shared fixtures
```

---

## Quick Start

```bash
# Install dev dependencies
pip install -e ".[dev]"

# Run all tests
pytest

# Run with coverage (enforces 95% threshold)
make coverage
```

---

## Running by Category

```bash
# Unit tests only (fast, no dependencies)
pytest tests/unit/

# Integration tests (spins up containers automatically)
pytest tests/integration/

# End-to-end tests
pytest tests/e2e/

# Performance benchmarks
pytest tests/performance/

# Single file or test
pytest tests/unit/test_core.py::test_saga_execute_success -v
```

### Which CI job runs a test

The marker decides, not the directory:

- the **unit job** runs `-m "not integration"`, under the coverage gate;
- the **integration job** runs `-m integration`, with Docker.

Everything under `tests/integration/` is marked `integration` by its `conftest.py`, so a
test there never runs in the unit job, even if it forgets the marker. A test elsewhere
that needs a service (a backend's tests next to its unit tests, for example) marks itself
with `pytestmark = pytest.mark.integration`.

---

## Integration & E2E Tests

Integration and e2e tests use **testcontainers** — no manual Docker setup required.
Containers are started and stopped automatically by the fixture.

```python
from testcontainers.postgres import PostgresContainer

@pytest.fixture(scope="session")
def postgres_url():
    with PostgresContainer("postgres:16") as pg:
        yield pg.get_connection_url()
```

If testcontainers is unavailable, start dependencies manually:

```bash
docker compose up -d
pytest tests/integration/
docker compose down
```

---

## Coverage Policy

- **Unit tests alone**: 95% minimum. The unit job enforces it with `--cov-fail-under=95`.
- **Unit and integration tests together**: 98% minimum. The `Coverage (unit + integration)`
  job combines the data of both jobs, writes the report to the run's summary and enforces
  it. The PostgreSQL, Redis and broker backends are covered by the integration tests only,
  so this is the number that says what is untested.
- The configuration is `[tool.coverage.*]` in `pyproject.toml`, and nowhere else. Code
  that never runs in the test processes is omitted there: the topology demonstrations and
  the application code of the local deployment templates, which run inside containers.
- A fallback for an optional package that is always installed in CI is marked
  `# pragma: no cover - optional package`.
- Check before opening a PR:
  ```bash
  make coverage              # terminal report
  make coverage FORMAT=html  # HTML report → htmlcov/index.html
  ```

---

## Writing Tests

### Async Tests

All saga code is async. Use `@pytest.mark.asyncio`:

```python
import pytest
from sagaz import Saga, SagaContext

@pytest.mark.asyncio
async def test_saga_executes_all_steps():
    # Arrange
    executed = []

    async def step1(ctx: SagaContext):
        executed.append("step1")

    async def step2(ctx: SagaContext):
        executed.append("step2")

    saga = Saga("test")
    await saga.add_step("first", action=step1)
    await saga.add_step("second", action=step2)

    # Act
    result = await saga.execute(SagaContext(saga_id="test-001"))

    # Assert
    assert result.status == "completed"
    assert executed == ["step1", "step2"]
```

### Common Fixtures

```python
@pytest.fixture
def saga_context():
    return SagaContext(saga_id="test-saga-001")

@pytest.fixture
async def memory_storage():
    storage = InMemoryOutboxStorage()
    await storage.initialize()
    yield storage
    await storage.close()

@pytest.fixture
async def memory_broker():
    broker = InMemoryBroker()
    await broker.connect()
    yield broker
    await broker.close()
```

---

## CI/CD

The repository uses [uv](https://docs.astral.sh/uv/) for dependency management. The `tests.yml` workflow runs unit tests across Python 3.11, 3.12, and 3.13 and enforces a 95% coverage threshold:

```yaml
- name: Install dependencies
  run: uv sync --group dev

- name: Run unit tests with coverage
  run: |
    uv run pytest tests/ \
      --cov=sagaz \
      --cov-fail-under=95 \
      -m "not integration" \
      -n auto
```

---

## Troubleshooting

```bash
# Set per-test timeout to catch hangs
pytest --timeout=30

# Verbose output with full tracebacks
pytest -v --tb=long
```

### Async Issues

```bash
# Ensure pytest-asyncio is installed
pip install pytest-asyncio

# Add to conftest.py
pytest_plugins = ('pytest_asyncio',)
```

---

## Related

- [Benchmarking Guide](../operations/performance/benchmarking.md)
- [Contributing](index.md)
