"""The ``sagaz.storage.*`` re-export shims warn, and still re-export, until 3.0 (#775)."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

import sagaz.core.storage.migration as migration
import sagaz.core.storage.transfer.service as transfer

SHIMS = ("sagaz.storage.migration", "sagaz.storage.transfer", "sagaz.storage.transfer.service")


def fresh(name: str):
    """Import *name* as a first import does, so that its warning is raised again."""
    for module in [
        m for m in sys.modules if m == "sagaz.storage" or m.startswith("sagaz.storage.")
    ]:
        del sys.modules[module]
    return importlib.import_module(name)


@pytest.mark.parametrize("name", SHIMS)
def test_each_shim_warns_with_its_replacement(name):
    with pytest.warns(
        DeprecationWarning, match=r"removed in 3\.0: import from sagaz\.core\.storage"
    ):
        fresh(name)


def test_one_import_warns_once():
    with pytest.warns(DeprecationWarning, match="sagaz.storage.transfer") as caught:
        fresh("sagaz.storage.transfer.service")
    assert len(caught) == 1


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_they_still_re_export_the_same_objects():
    old_migration = fresh("sagaz.storage.migration")
    old_transfer = fresh("sagaz.storage.transfer.service")
    package = importlib.import_module("sagaz.storage.transfer")
    for name in ("MigrationResult", "SagaStorageMigrator", "VerificationResult"):
        assert getattr(old_migration, name) is getattr(migration, name)
    for name in old_transfer.__all__:
        assert getattr(old_transfer, name) is getattr(transfer, name)
        assert getattr(package, name) is getattr(transfer, name)
    assert old_migration.transfer_data is transfer.transfer_data


def test_nothing_in_sagaz_imports_them():
    package = Path(__file__).resolve().parents[4] / "sagaz"
    importing = [
        str(path.relative_to(package.parent))
        for path in package.rglob("*.py")
        if "storage" not in path.relative_to(package).parts[:1]
        and ("from sagaz.storage" in path.read_text() or "import sagaz.storage" in path.read_text())
    ]
    assert importing == []
