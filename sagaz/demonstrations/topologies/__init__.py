"""Domain 7 — Deployment topologies: a saga through each local template's services (#865)."""

DOMAIN: dict = {
    "order": 7,
    "name": "topologies",
    "label": "Domain 7 — Deployment Topologies",
    "short_label": "Topologies",
    "description": (
        "A saga through the services of each local template: the outbox over Redis, Kafka "
        "and RabbitMQ, CDC with Debezium, multi-region, choreography over Redis Streams, "
        "and the lakehouse. Start the template first (docker compose up)."
    ),
}
