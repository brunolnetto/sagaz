# Concepts

What the ideas are (a saga, compensation, a pivot, choreography), independent of the API.
Each page separates the established idea, how Sagaz applies it, and its limitations, and
ends with the literature it draws on. How to use each feature is in the
[library](../library/index.md); what Sagaz guarantees is in the
[reference](../reference/execution-guarantees.md).

| Page | The idea |
|---|---|
| [Orchestration and choreography](orchestration-and-choreography.md) | The two ways to coordinate a saga, and the contract between choreography participants |
| [Pivots](pivots.md) | Steps that cannot be undone, and what stays done after a failure |
| [A saga as a node](nesting.md) | A saga inside a step of another saga, or inside a choreography participant |
| [Idempotency and at-least-once delivery](idempotency.md) | Why a consumer must recognise a message it has already processed |
| [Time and ordering](time-and-ordering.md) | Event time and recording time, causal order, and allowed lateness |
