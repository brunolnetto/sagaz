"""End-to-end check of the ``local/choreography_rabbitmq``'s template: its demonstration (#862, #865).

python scripts/template_e2e/choreography_rabbitmq.py
"""

from sagaz.demonstrations.topologies.choreography_rabbitmq.main import main

if __name__ == "__main__":
    main()
