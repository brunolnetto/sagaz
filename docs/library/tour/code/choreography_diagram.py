"""A diagram of a choreography, from what its participants declare."""

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, EventBus
from sagaz.choreography.protocol import Choreography, Role

CHECKOUT = Choreography(
    "checkout",
    roles={
        "orders": Role(emits={"order.created"}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(
            handles={"stock.reserved": {"payment.captured"}}, pivots={"stock.reserved"}
        ),
        "shipping": Role(handles={"payment.captured": {"order.shipped"}}),
    },
    completion_events={"order.shipped"},
)


async def handler(event, me): ...


engine = ChoreographyEngine(EventBus(), choreography=CHECKOUT)
for participant in (
    ChoreographedSaga(name="orders"),
    ChoreographedSaga(name="inventory").on(
        "order.created", handler, compensation=handler, emits=["stock.reserved"]
    ),
    ChoreographedSaga(name="payments").on(
        "stock.reserved", handler, pivot=True, emits=["payment.captured"]
    ),
    ChoreographedSaga(name="shipping").on("payment.captured", handler, emits=["order.shipped"]),
):
    engine.register(participant)

print(engine.to_mermaid())
