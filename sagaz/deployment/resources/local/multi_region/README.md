# Multi-region template

A saga runs some of its steps in other regions (ADR-034,
[docs/library/orchestration/multi-region.md](../../../../../docs/library/orchestration/multi-region.md)). The
coordinator, your application, runs in the home region us-east-1. It sends the steps
declared for eu-west-1 and ap-south-1 to those regions' workers, and waits for the
result.

## Services

| Service | Image | Necessary | Role |
|---------|-------|-----------|------|
| `redis` | `redis:8-alpine` | yes | the bus every region shares (Redis Streams, stream `sagaz.regions`, host port 6379) |
| `worker-eu-west-1` | built from `Dockerfile` | yes | `RegionalWorker` of eu-west-1 |
| `worker-ap-south-1` | built from `Dockerfile` | yes | `RegionalWorker` of ap-south-1 |

The workers run `worker.py`, mounted into the image, with `REGION` set. They serve the
region-assigned steps of `checkout.py`: the coordinator and the workers must know the
same saga. Each worker has its own consumer group and takes only the requests for its
region.

**Optional:** one bus per region instead of the shared one (closer to production, and
needed when the data must stay in the region), a stand-in region of the same
jurisdiction for failover, more replicas of a worker (same consumer group), the
[observability template](../observability/README.md) (`sagaz_cross_region_latency_seconds`).

## Run it

```bash
docker compose up -d --wait
```

The image installs `sagaz[redis]` from PyPI. Set `SAGAZ_SOURCE` to a pip requirement
URL to build another version, then `docker compose build`.

Run the coordinator in your application:

```python
from sagaz import SagaConfig
from sagaz.core.regions import MultiRegionCoordinator, Region

coordinator = MultiRegionCoordinator.from_regions(
    [Region("us-east-1", "US", "redis://localhost:6379"),
     Region("eu-west-1", "EU", "redis://localhost:6379"),
     Region("ap-south-1", "IN", "redis://localhost:6379")],
    home="us-east-1",
)
result = await CheckoutSaga(config=SagaConfig(regions=coordinator)).run(
    {"order_id": "o-1", "amount": 40}
)
```

`sagaz region list` shows the regions and their workers. Stop it with
`docker compose down -v`.

## End-to-end check

`scripts/template_e2e/multi_region.py` (run by
`.github/workflows/deployment-templates.yml`) is the coordinator. It waits for both
regions' heartbeats, then runs two checkouts. It asserts that the first was charged in
eu-west-1 and checked in ap-south-1, and that the second, which fails the check in
ap-south-1, was compensated: eu-west-1 refunded the charge.
