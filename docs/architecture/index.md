# Architecture

How Sagaz is built and why. This section holds:

| Page | What it covers |
|------|----------------|
| [Overview](overview.md) | The coordination styles, the saga log, the package map and the deployment |
| [Components](components.md) | What each package of `sagaz/` is responsible for, and how they interact |
| [Data flow](dataflow.md) | How a saga run, an outbox event and a choreographed transaction flow through the system |
| [Foundational decisions](decisions.md) | The decisions Sagaz was built on (ADR-001 to ADR-010) and their rationale |
| [Architecture Decision Records](adr/README.md) | The index of every later decision record, with its status and version |
| [Saga kernel](kernel.md) | The pure saga kernel of ADR-046, which drives `Saga.run()` since v3.2.0: internal |
| Diagrams: [Outbox flow](diagrams/outbox-flow.md), [Saga state machine](diagrams/saga-state-machine.md) | Mermaid architecture diagrams |

**New to Sagaz?** Start with the [overview](overview.md), then the
[components](components.md), then the [foundational decisions](decisions.md).

**New decision?** Create an ADR in `adr/adr-NNN-title.md` and add it to the
[ADR index](adr/README.md).

## Related Documentation

- [Main README](https://github.com/brunolnetto/sagaz/blob/main/README.md) - Project overview and quick start
- [Examples](https://github.com/brunolnetto/sagaz/blob/main/sagaz/examples/README.md) - Usage examples by domain
- [Library](../library/quickstart.md) - How to use Sagaz
- [Concepts](../concepts/index.md) - The ideas behind the design, independent of the API
