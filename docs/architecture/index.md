# Architecture

How Sagaz is built and why. This section holds:

| Page | What it covers |
|------|----------------|
| [Overview](overview.md) | High-level architecture overview, component interactions, and system design |
| [Components](components.md) | Detailed component descriptions and responsibilities |
| [Data flow](dataflow.md) | Event and data flow patterns through the system |
| [Foundational decisions](decisions.md) | The decisions Sagaz was built on (ADR-001 to ADR-010) and their rationale |
| [Architecture Decision Records](adr/README.md) | The index of every later decision record, with its status and version |
| Diagrams: [Outbox flow](diagrams/outbox-flow.md), [Saga state machine](diagrams/saga-state-machine.md) | Mermaid architecture diagrams |

**New to Sagaz?** Start with the [overview](overview.md), then the
[components](components.md), then the [foundational decisions](decisions.md).

**New decision?** Create an ADR in `adr/adr-NNN-title.md` and add it to the
[ADR index](adr/README.md).

## Related Documentation

- [Main README](https://github.com/brunolnetto/sagaz/blob/main/README.md) - Project overview and quick start
- [Examples](https://github.com/brunolnetto/sagaz/blob/main/sagaz/examples/README.md) - Usage examples by domain
- [Library](../library/quickstart.md) - How to use Sagaz
