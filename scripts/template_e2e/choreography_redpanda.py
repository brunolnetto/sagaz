"""End-to-end check of the ``local/choreography_redpanda``'s template: its demonstration (#862).

python scripts/template_e2e/choreography_redpanda.py
"""

from sagaz.demonstrations.topologies.choreography_redpanda.main import main

if __name__ == "__main__":
    main()
