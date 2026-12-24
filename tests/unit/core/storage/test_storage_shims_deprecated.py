"""The ``sagaz.storage.*`` import paths deprecated in 2.8.0 are gone in 3.0 (#775)."""

from __future__ import annotations

import importlib

import pytest


@pytest.mark.parametrize(
    "module",
    ["sagaz.storage.migration", "sagaz.storage.transfer", "sagaz.storage.transfer.service"],
)
def test_the_old_path_no_longer_imports(module):
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(module)


def test_the_new_paths_import():
    from sagaz.core.storage.migration import SagaStorageMigrator
    from sagaz.core.storage.transfer.service import transfer_data

    assert SagaStorageMigrator is not None
    assert transfer_data is not None
