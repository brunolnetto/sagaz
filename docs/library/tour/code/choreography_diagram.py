"""A diagram of a choreography, drawn from its blueprint alone: no service runs."""

from sagaz.choreography.map import declared_view
from sagaz.choreography.protocol import Choreography, Role

# The blueprint of the previous step's services (choreography_pivot/checkout.py).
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

print(declared_view(CHECKOUT).to_mermaid())
