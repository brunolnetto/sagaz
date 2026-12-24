# Choreography template

Services react to each other's events on a shared bus; nobody is in charge
(ADR-029). A tracker reads every event and records each transaction's status. Participants
and tracker keep what they record on one saga log (`SAGA_LOG_URL`, ADR-041), here in Redis.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `redis` | `redis:8-alpine` | yes | the bus (Redis Streams, stream `sagaz.orders`) and the saga log (`SAGA_LOG_URL`); host port 6379 |
| `inventory` | built from `Dockerfile` | yes | participant: reserves stock on `order.created`, releases it on compensation |
| `payments` | built from `Dockerfile` | yes | participant: charges on `stock.reserved`, declines amounts over 100 |
| `tracker` | built from `Dockerfile` | yes | `ChoreographyTracker(saga_log=...)`, each transaction's status on the saga log |

The three services run `services.py`, mounted into the image, with their role as
argument. Each has its own consumer group, so each sees every event. Replace them
with your own participants.

**Optional:** more replicas of a participant (same consumer group), the
[observability template](../observability/README.md).

**The same services on other topologies.** `services.py` reads the topology from the
environment: `BUS` (`redis`, `kafka` or `rabbitmq`),
and `SAGA_LOG_URL` (the saga log: participant state and the tracker's statuses; without
it, both stay in memory). Three sibling templates use it:

- [`../choreography_kafka/`](../choreography_kafka/README.md): Kafka as the bus, the
  saga log in PostgreSQL;
- [`../choreography_rabbitmq/`](../choreography_rabbitmq/README.md): RabbitMQ as the
  bus, participants and tracker on the unified saga log in PostgreSQL;
- [`../choreography_redpanda/`](../choreography_redpanda/README.md): Redpanda, every
  event checked against a schema registry, two trackers splitting the partitions, the
  saga log in PostgreSQL.

## Run it

```bash
docker compose up -d --wait
sagaz demo run choreography_redis
```

The image installs `sagaz[redis]` from PyPI. Set `SAGAZ_SOURCE` to a pip requirement
URL to build another version, then `docker compose build`.

Start a transaction from your application:

```python
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus

from services import CHECKOUT  # the protocol every service plays its part of

bus = RedisStreamsEventBus(RedisStreamsBusConfig(
    url="redis://localhost:6379", stream_name="sagaz.orders", consumer_group="orders"))
engine = ChoreographyEngine(bus, choreography=CHECKOUT, saga_log="redis://localhost:6379")
orders = ChoreographedSaga(name="orders")
engine.register(orders)
await bus.start()
await engine.start()
await orders.begin("order.created", {"order_id": "o-1", "amount": 40})
```

Keep the initiator's engine running: it is a participant too, and a transaction is
rolled back only once every participant, the initiator included, has reported its
compensation. On the saga log the initiator's events leave through the log's outbox: the
engine's relay publishes them every `relay_interval` seconds. Read a transaction's status
from the log with
`sagaz choreography status <correlation-id> --saga-log-url redis://localhost:6379
--completion-event payment.charged`, or in Python with
`sagaz.choreography.tracker.status_from_log(log, correlation_id, ("payment.charged",))`.
Stop it with `docker compose down -v`.

## End-to-end check

`scripts/template_e2e/choreography.py` (run by
`.github/workflows/deployment-templates.yml`) begins two orders. It asserts that the
tracker recorded the first as `completed`, through inventory and payments, and the
second, which payments declines, as `rolled_back`, failed in payments and compensated
by inventory.
