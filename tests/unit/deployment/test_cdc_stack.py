"""One Debezium stack, with the outbox worker that publishes what it captures (#944).

The repository's root ``docker-compose.yaml`` had a ``cdc`` profile running Debezium
with no outbox worker, documented next to ``local/cdc/``. ``local/cdc/`` is now the
only compose stack that runs Kafka Connect, and it runs a worker in CDC mode.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
RESOURCES = ROOT / "sagaz" / "deployment" / "resources"


def _compose_files() -> list[Path]:
    return [ROOT / "docker-compose.yaml", *sorted(RESOURCES.glob("local/*/docker-compose.yaml"))]


def _services(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["services"]


def _runs_connect(path: Path) -> bool:
    return any("debezium/connect" in str(s.get("image", "")) for s in _services(path).values())


def test_local_cdc_is_the_only_debezium_stack():
    stacks = [p.relative_to(ROOT).as_posix() for p in _compose_files() if _runs_connect(p)]
    assert stacks == ["sagaz/deployment/resources/local/cdc/docker-compose.yaml"]


def test_the_debezium_stack_runs_a_cdc_worker():
    services = _services(RESOURCES / "local" / "cdc" / "docker-compose.yaml")
    workers = [
        s for s in services.values() if s.get("environment", {}).get("SAGAZ_OUTBOX_MODE") == "cdc"
    ]
    assert workers, "local/cdc runs Debezium but no outbox worker in CDC mode"
    assert workers[0]["environment"]["SAGAZ_CDC_SOURCE"] == "debezium"
