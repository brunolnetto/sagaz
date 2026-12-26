# Sagaz - Saga Pattern for Python

[![codecov](https://codecov.io/gh/brunolnetto/sagaz/branch/main/graph/badge.svg)](https://codecov.io/gh/brunolnetto/sagaz)
[![Tests](https://github.com/brunolnetto/sagaz/actions/workflows/test-gates.yml/badge.svg?branch=main)](https://github.com/brunolnetto/sagaz/actions/workflows/test-gates.yml)
[![Python](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/brunolnetto/sagaz/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/sagaz.svg)](https://pypi.org/project/sagaz/)
[![Docs](https://readthedocs.org/projects/sagaz/badge/?version=latest)](https://sagaz.readthedocs.io/en/latest/)

Business transactions that span several steps or services, and undo themselves when one
fails.

A *saga* is a transaction made of steps, where each step knows how to undo itself. When a
step fails, sagaz undoes the steps already done, in reverse order, and tells you how the
saga ended. You write the steps. sagaz handles the order, retries, timeouts, compensation
and the record of each run.

## Installation

```bash
pip install sagaz
```

Extras add backends: `sagaz[sqlite]`, `sagaz[postgres]`, `sagaz[redis]`, `sagaz[kafka]`,
`sagaz[rabbitmq]`. The [configuration guide](https://sagaz.readthedocs.io/en/latest/library/configuration/)
lists what each one needs.

## Quick start

```python
import asyncio

from sagaz import Saga, SagaFailedError, action, compensate


class OrderSaga(Saga):
    saga_name = "order"

    @action("reserve_stock")
    async def reserve_stock(self, ctx):
        return {"reservation": "r-1"}  # merged into the context

    @compensate("reserve_stock")
    async def release_stock(self, ctx):
        print("releasing", ctx["reservation"])

    @action("charge", depends_on=["reserve_stock"])
    async def charge(self, ctx):
        if ctx["amount"] > 100:
            raise ValueError("card declined")
        return {"payment": "p-1"}


async def main():
    await OrderSaga().run({"order_id": "o-1", "amount": 40})
    try:
        await OrderSaga().run({"order_id": "o-2", "amount": 500})
    except SagaFailedError as failure:
        print("failed at", failure.failed_step, "->", failure.status.value)


asyncio.run(main())
```

The second order fails at `charge`, so sagaz releases the stock and raises
`SagaFailedError` with the status `rolled_back`. The
[tour](https://sagaz.readthedocs.io/en/latest/library/tour/) explains this example and the
features below, one page each.

## What it offers

- **Orchestrated sagas:** steps declared with decorators or added one by one, parallel
  steps from their dependencies, retries, timeouts and deadlines.
- **Running once:** a saga id runs once, and a step's idempotency key keeps an effect from
  happening twice.
- **Points of no return:** a pivot step, after which a saga only moves forward, with
  forward recovery.
- **Choreographed sagas:** services that react to each other's events on Redis Streams,
  Kafka or RabbitMQ, with compensation, pivots, deadlines and a tracker.
- **The saga log:** one record of every saga's state and history, in memory, SQLite,
  PostgreSQL or Redis, with a transactional outbox and event sourcing.
- **Operations:** listeners, Prometheus metrics, OpenTelemetry tracing, alerts,
  dashboards, multi-tenancy, a CLI and Kubernetes manifests.

The [feature matrix](https://sagaz.readthedocs.io/en/latest/reference/feature-matrix/)
lists every feature for both coordination styles.

## Documentation

Read it at [sagaz.readthedocs.io](https://sagaz.readthedocs.io/en/latest/):

- [Tour](https://sagaz.readthedocs.io/en/latest/library/tour/): one feature per page, each
  with a short script that runs as shown.
- [Examples](https://sagaz.readthedocs.io/en/latest/library/examples/): whole scenarios,
  and the 57 examples that ship with the package (`sagaz examples list`).
- [Your first saga service](https://sagaz.readthedocs.io/en/latest/library/first-saga-service/):
  a saga behind an HTTP endpoint, with a database.
- [Migrating to 3.0](https://sagaz.readthedocs.io/en/latest/releases/migrating-to-3.0/)
  and the [changelog](https://sagaz.readthedocs.io/en/latest/releases/changelog/).

## Development

```bash
git clone https://github.com/brunolnetto/sagaz.git
cd sagaz
uv sync --all-extras
uv run pytest
```

See [contributing](https://sagaz.readthedocs.io/en/latest/contributing/) for branches,
commits and tests.

## License

MIT. See [LICENSE](https://github.com/brunolnetto/sagaz/blob/main/LICENSE).
