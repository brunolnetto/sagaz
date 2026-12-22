"""End-to-end check of the ``local/cdc``'s template: its demonstration (#865, #866).

python scripts/template_e2e/cdc.py
"""

from sagaz.demonstrations.topologies.cdc_debezium.main import main

if __name__ == "__main__":
    main()
