# Choreography template

Four services react to each other's events on a shared bus; nobody is in charge
(ADR-029). Each service is a FastAPI app run by uvicorn in its own container, with its own
saga log (`SAGA_LOG_URL`, ADR-041), here a Redis database per service. The services share
nothing but the bus: each publishes its events through its own log's outbox.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `redis` | `redis:8-alpine` | yes | the bus (Redis Streams, stream `sagaz.orders`, database 0) and one database per service for its saga log; host port 6379 |
| `orders` | built from `Dockerfile` | yes | the initiator: `POST /orders` begins a transaction and answers with its correlation id; saga log in database 1; host port 8000 |
| `inventory` | built from `Dockerfile` | yes | participant: reserves stock on `order.created`, releases it on compensation; saga log in database 2 |
| `payments` | built from `Dockerfile` | yes | participant: charges on `stock.reserved`, declines amounts over 100; saga log in database 3 |
| `tracker` | built from `Dockerfile` | yes | `GET /transactions/{correlation_id}`: each transaction's status, on its own saga log; host port 8001 |

Each service is one file of `services/`, mounted into the image at `/app` and run with
`uvicorn <service>:app`; `services/checkout.py` is what they share: the protocol
(`CHECKOUT`), the bus and the environment they read. Each has its own consumer group, so
each sees every event. A participant's engine starts and stops with its app
(`sagaz.integrations.fastapi.choreography_lifespan`). Each answers `GET /health` once its
engine runs, which the compose healthchecks use. Replace them with your own services.

**The tracker has a saga log of its own** (Redis database 4): each service records on its
own log, so the tracker records the events it observes there
(`ChoreographyTracker(bus, saga_log=..., records_events=True)`) and a restart keeps the
statuses. Without `SAGA_LOG_URL` it keeps them in memory.

**Optional:** more replicas of a service (same consumer group, same saga log), the
[observability template](../observability/README.md).

**The same services on other topologies.** The services read the topology from the
environment: `BUS` (`redis`, `kafka` or `rabbitmq`) and `SAGA_LOG_URL` (the service's own
saga log; without it, its state stays in memory). Three sibling templates use them, with
a PostgreSQL database per service (`databases.sh` creates them):

- [`../choreography_kafka/`](../choreography_kafka/README.md): Kafka as the bus;
- [`../choreography_rabbitmq/`](../choreography_rabbitmq/README.md): RabbitMQ as the bus;
- [`../choreography_redpanda/`](../choreography_redpanda/README.md): Redpanda, every
  event checked against a schema registry, two trackers splitting the partitions.

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_redis
```

The image installs `sagaz[redis]` from PyPI, with FastAPI and uvicorn. Set
`SAGAZ_SOURCE` to a pip requirement URL to build another version, then
`docker compose build`.

Place an order and read how it ended:

```bash
curl -s -X POST localhost:8000/orders -H 'content-type: application/json' \
  -d '{"order_id": "o-1", "amount": 40}'
# {"correlation_id": "..."}
curl -s localhost:8001/transactions/<correlation-id>
```

An amount over 100 is declined by payments: the transaction is rolled back, inventory
releases its stock, and the tracker reports `rolled_back` with the failure and the
compensations. A service's own log holds only its part (what it handled, emitted and
compensated): the whole transaction's status is the tracker's. Stop it with
`docker compose down -v`.

## End-to-end check

`scripts/template_e2e/choreography.py` (run by
`.github/workflows/deployment-templates.yml`) runs the demonstration: it places two orders
on `POST /orders` and polls the tracker. It asserts that the first is `completed`,
through inventory and payments, and the second, which payments declines, `rolled_back`,
failed in payments and compensated by inventory.
