"""Every environment variable the docs and the manifests set is read by sagaz (#943).

A variable counts as read when its name is a string constant somewhere in the package
(``os.getenv("X")``, a table of names), or is built as ``f"PREFIX_{field.upper()}"``
from a field name of the same module.
"""

from __future__ import annotations

import pytest

from tests.unit.consistency._inventory import (
    documented_env_vars,
    env_reads,
    manifest_env_vars,
)

#: Read by another program than sagaz, each with the reason.
EXTERNAL = {
    "PYTHONUNBUFFERED": "read by the Python interpreter: unbuffered logs in containers",
    "PYTHONDONTWRITEBYTECODE": "read by the Python interpreter: no .pyc on a read-only root",
}


def test_the_readers_find_what_they_look_for() -> None:
    documented = documented_env_vars()
    assert {"DATABASE_URL", "OUTBOX_BATCH_SIZE", "LOG_LEVEL", "SAGAZ_STORAGE_URL"} <= documented
    assert env_reads().reads("SAGAZ_DEFAULT_TIMEOUT")  # built as f"SAGAZ_{field.upper()}"
    assert not env_reads().reads("SAGAZ_NO_SUCH_VARIABLE")
    manifests = manifest_env_vars()
    assert any("OUTBOX_BATCH_SIZE" in names for names in manifests.values())
    assert any("DATABASE_URL" in names for names in manifests.values())


def test_every_variable_in_the_configuration_reference_is_read() -> None:
    reads = env_reads()
    unread = sorted(v for v in documented_env_vars() if not reads.reads(v))
    assert unread == [], (
        "docs/reference/configuration.md documents variables sagaz never reads: "
        "read them, or remove them from the page"
    )


@pytest.mark.parametrize("manifest", sorted(manifest_env_vars()))
def test_every_variable_a_manifest_sets_is_read(manifest: str) -> None:
    reads = env_reads()
    names = manifest_env_vars()[manifest]
    unread = sorted(v for v in names if not reads.reads(v) and v not in EXTERNAL)
    assert unread == [], f"{manifest} sets variables nothing reads"
