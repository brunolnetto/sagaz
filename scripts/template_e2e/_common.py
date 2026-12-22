"""What the template end-to-end checks share (#866).

Each check runs against a stack started with ``docker compose up -d --wait`` from
``sagaz/deployment/resources/local/<template>/`` and exits non-zero on failure. The
templates with a demonstration (#865) are checked by running it: one code path, which
users run too.
"""

from __future__ import annotations

import json
import urllib.request
from typing import Any

from sagaz.demonstrations.topologies._template import (
    LIMIT,
    PUBLICATION,
    TEMPLATES,
    OrderSaga,
    check,
    eventually,
    quiet,
    run_orders,
)


def http_json(url: str, timeout: float = 10.0) -> Any:
    """GET ``url`` and decode its JSON body."""
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return json.loads(response.read())


__all__ = [
    "LIMIT",
    "PUBLICATION",
    "TEMPLATES",
    "OrderSaga",
    "check",
    "eventually",
    "http_json",
    "quiet",
    "run_orders",
]
