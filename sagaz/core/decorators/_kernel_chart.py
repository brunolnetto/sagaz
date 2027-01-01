"""The step chart of a run on the asyncio shell (ADR-046 section 10, #1121).

Under ``use_step_statechart`` the kernel writes the chart's configuration with each
transition that changes it (``WriteLog.log_write["configuration"]``). The shell keeps it
in ``saga._state_chart``, so ``Saga.state_configuration``, ``get_step_states()`` and
``in_doubt_steps()`` read what they read on the 3.x engine. The chart is bound to the
configuration the way a stored one is restored: nothing is sent to it, so no guard or
callback of the chart calls into the saga.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from statemachine.model import Model
from statemachine.orderedset import OrderedSet

from sagaz.core.decorators._step_chart import _chart_class

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga


async def mirror_chart(saga: Saga, configuration: Sequence[str]) -> None:
    """Bind *saga*'s chart to *configuration*; the first one builds the chart."""
    chart = saga._state_chart
    if chart is not None:
        chart.model.state = OrderedSet(configuration)
        return
    model = Model()
    model.state = OrderedSet(configuration)
    chart = _chart_class(saga._steps)(None, model=model)
    await chart.activate_initial_state()
    saga._state_chart = chart
