"""End-to-end check of the ``local/choreography``'s template: its demonstration (#865, #866).

python scripts/template_e2e/choreography.py
"""

from sagaz.demonstrations.topologies.choreography_redis.main import main

if __name__ == "__main__":
    main()
