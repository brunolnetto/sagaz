"""End-to-end check of the ``local/cdc_pg_logical``'s template: its demonstration (#862, #865).

python scripts/template_e2e/cdc_pg_logical.py
"""

from sagaz.demonstrations.topologies.cdc_pg_logical.main import main

if __name__ == "__main__":
    main()
