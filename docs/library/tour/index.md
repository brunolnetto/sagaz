# Tour

What sagaz does, one feature per page. The orchestrated pages have one small script
each: copy it, run it with `python <file>.py`, and you get the output shown under it.
They need nothing but `pip install sagaz`: no database, no broker. The choreography
pages run separate services instead; see
[how the choreography steps run](#how-the-choreography-steps-run).

A **saga** is a business transaction made of steps, where each step knows how to undo
itself. If a step fails, the steps already done are undone, in reverse order. sagaz
offers two ways to coordinate the steps.

## Orchestrated sagas

One object, the saga, knows every step and runs them.

| Page | You will see |
|---|---|
| [Your first saga](first-saga.md) | Steps, compensations, and what happens when a step fails |
| [Parallel steps](parallel-steps.md) | Steps that run at the same time, and steps that wait for others |
| [Retries, timeouts and deadlines](retries-timeouts-deadlines.md) | A flaky step retried, a slow saga stopped |
| [Running once](run-once.md) | A repeated request that does not charge twice |
| [Points of no return](pivots.md) | A step that cannot be undone, and recovering forward after it |
| [Listeners](listeners.md) | Logging, metrics and auditing without touching the steps |
| [Storage](storage.md) | A saga's state kept in a database |

## Choreographed sagas

No one is in charge: each service reacts to the others' events.

| Page | You will see |
|---|---|
| [Your first choreography](choreography.md) | Participants, events, and undoing a transaction across services |
| [Pivots and diagrams](choreography-pivots-and-diagrams.md) | A point of no return across services, and a picture of who talks to whom |

Not sure which one you need? Start with an orchestrated saga: it is simpler to read and
to debug. Choose a choreography when the steps belong to different services that should
not know about each other. [Orchestration or choreography?](../../concepts/orchestration-and-choreography.md#how-sagaz-applies-it)
compares them.

When you want a complete scenario instead of one feature, go to the
[examples](../examples/index.md).

## How the choreography steps run

A choreography is made of services that do not know each other, so the tour runs it
that way: each service is a FastAPI app in its own process, with its own saga log (a
SQLite file of its own), and the services talk only through events on a Redis stream.
Each step is a folder under `docs/library/tour/code/`, with one module per service, a
`client.py` that drives the step over HTTP and prints what the page shows, and a
`docker-compose.yaml` with Redis and the services. From the step's folder:

```bash
docker compose run --rm client   # builds the image, starts Redis and the services
docker compose logs              # what each service printed
docker compose down
```

Each step has its own compose file rather than one for the whole tour: a step's
services share a protocol (`checkout.py`) that the other steps change, and a folder you
can copy alone is easier to read. Without Docker, `pip install "sagaz[redis,sqlite]"
fastapi uvicorn httpx`, start Redis, run each service with `uvicorn <service>:app --port
<port>` from the step's folder (orders on 8000, the tracker on 8001, the others on any
free port) and then `python client.py`.

The diagram of a choreography is drawn from its blueprint alone, so that step stays a
plain script.
