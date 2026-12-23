"""End-to-end check of the ``local/outbox``'s template: its demonstration (#865, #866).

python scripts/template_e2e/outbox.py
"""

from sagaz.demonstrations.topologies.outbox_redis.main import main

if __name__ == "__main__":
    main()
