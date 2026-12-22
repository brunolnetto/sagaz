"""End-to-end check of the ``local/choreography_kafka``'s template: its demonstration (#862, #865).

python scripts/template_e2e/choreography_kafka.py
"""

from sagaz.demonstrations.topologies.choreography_kafka.main import main

if __name__ == "__main__":
    main()
