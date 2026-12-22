"""End-to-end check of the ``local/rabbitmq``'s template: its demonstration, then Grafana (#865, #882).

python scripts/template_e2e/rabbitmq.py
"""

import asyncio

from presets import grafana_provisioned

from sagaz.demonstrations.topologies.outbox_rabbitmq.main import _run


async def main() -> None:
    await _run()
    await grafana_provisioned()


if __name__ == "__main__":
    asyncio.run(main())
