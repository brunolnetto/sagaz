# Saga diagrams

This guide shows how to draw a saga as a [Mermaid](https://mermaid.js.org) flowchart,
with or without the path a run took. For choreography, see
[Draw the choreography](choreography/status.md#draw-the-choreography).

## Draw a saga

Call `to_mermaid()` on a saga:

```python
from sagaz import Saga, action, compensate

class OrderSaga(Saga):
    saga_name = "order"

    @action("reserve")
    async def reserve(self, ctx): return {}

    @compensate("reserve")
    async def release(self, ctx): pass

    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx): return {}

    @compensate("charge")
    async def refund(self, ctx): pass

    @action("ship", depends_on=["charge"])
    async def ship(self, ctx): return {}

    @compensate("ship")
    async def cancel_ship(self, ctx): pass

saga = OrderSaga()
print(saga.to_mermaid())
```

It prints:

```mermaid
flowchart TB
    START((●))
    charge[charge]
    reserve([reserve])
    ship[ship]
    SUCCESS((◎))
    ROLLED_BACK((◎))
    comp_charge{{undo charge}}
    comp_reserve{{undo reserve}}
    comp_ship{{undo ship}}
    START --> reserve
    reserve --> charge
    charge --> ship
    ship --> SUCCESS
    charge -. compensate .-> comp_charge
    reserve -. compensate .-> comp_reserve
    ship -. compensate .-> comp_ship
    comp_charge -.-> comp_reserve
    comp_ship -.-> comp_charge
    comp_reserve -.-> ROLLED_BACK

    %% Styling
    classDef success fill:#d4edda,stroke:#28a745,color:#155724
    classDef failure fill:#f8d7da,stroke:#dc3545,color:#721c24
    classDef compensation fill:#fff3cd,stroke:#ffc107,color:#856404
    classDef highlighted stroke-width:3px
    classDef startEnd fill:#333,stroke:#333,color:#fff
    classDef dimmed fill:#e9ecef,stroke:#adb5bd,color:#6c757d
    class charge,reserve,ship success
    class comp_charge,comp_reserve,comp_ship compensation
    class START,SUCCESS,ROLLED_BACK startEnd

    linkStyle default stroke:#adb5bd
    linkStyle 7,8,9 stroke-width:3px,stroke:#ffc107
```

## Read the diagram

| Shape | Meaning |
|-------|---------|
| `([name])` | Root step (stadium) |
| `[name]` | Step with a compensation (rectangle) |
| `[/name/]` | Step without a compensation (parallelogram) |
| `{{undo name}}` | Compensation (hexagon) |
| `((●))` | Start |
| `((◎))` | End: `SUCCESS` or `ROLLED_BACK` |

| Colour | Meaning |
|-------|---------|
| Green (`#d4edda`) | Steps on the success path |
| Amber (`#fff3cd`) | Compensations |
| Red (`#f8d7da`) | The step that failed |
| Black (`#333`) | Start and end markers |
| Grey edges | Edges no run took |
| Thick edges | The path a run took: green forward, amber compensating |

## Change the layout

`to_mermaid()` takes these arguments:

| Argument | Default | Effect |
|-----------|---------|-------------|
| `direction` | `"TB"` | Flow direction: `"TB"`, `"LR"`, `"BT"` or `"RL"` |
| `show_compensation` | `True` | Draw the compensations and their edges |
| `highlight_trail` | `None` | Highlight a run's path: see the next section |
| `show_state_markers` | `True` | Draw the ● and ◎ markers |

```python
print(saga.to_mermaid(direction="LR"))             # wide sagas with parallel branches
print(saga.to_mermaid(show_compensation=False))    # the success path only
print(saga.to_mermaid(show_state_markers=False))   # a lighter diagram for docs
```

## Highlight the path of a run

Read the run's trail from the [saga log](state/unified-saga-log.md) the run recorded on:

```python
from sagaz.core.storage.saga_log import create_saga_log_store

async with create_saga_log_store("postgresql://localhost/sagaz") as log:
    diagram = await saga.to_mermaid_with_execution("abc-123-def", log)

print(diagram)
```

`to_mermaid_with_execution()` reads which steps completed, failed and were compensated,
and highlights that path. It takes the same `direction`, `show_compensation` and
`show_state_markers` as `to_mermaid()`. For a saga id the log does not hold, it draws
the diagram without a trail.

You can also build the trail yourself and pass it as `highlight_trail`:

```python
highlight_trail = {
    "completed_steps": ["reserve", "charge"],
    "failed_step": "ship",                        # None if no step failed
    "compensated_steps": ["charge", "reserve"],
}
print(saga.to_mermaid(highlight_trail=highlight_trail))
```

## Show the diagram elsewhere

`to_mermaid_markdown()` takes the same arguments and wraps the diagram in a fenced
`mermaid` block. GitHub renders such a block in a README or an issue.

In Jupyter, display it as Markdown:

```python
from IPython.display import Markdown
display(Markdown(saga.to_mermaid_markdown()))
```

In Grafana, use the
[Mermaid panel plugin](https://grafana.com/grafana/plugins/volkovlabs-mermaid-panel/).
To experiment with a diagram, paste it into [mermaid.live](https://mermaid.live).
