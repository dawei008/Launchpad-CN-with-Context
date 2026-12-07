# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The import-jobs table is the deployment's: its name has no default.

A default table name is another deployment's table, and the jobs written and claimed
there would be that deployment's imports.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from coa_metrics.api import import_job_store

pytestmark = pytest.mark.unit


def test_the_table_is_the_one_the_deployment_names(monkeypatch):
    monkeypatch.setenv("IMPORT_JOBS_TABLE", "acme-prod-metric-import-jobs")
    resource = MagicMock()
    monkeypatch.setattr(import_job_store, "_dynamodb", resource)

    import_job_store._get_table()

    resource.Table.assert_called_once_with("acme-prod-metric-import-jobs")


@pytest.mark.parametrize("value", [None, "", "  "])
def test_without_a_name_no_table_is_guessed(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("IMPORT_JOBS_TABLE", raising=False)
    else:
        monkeypatch.setenv("IMPORT_JOBS_TABLE", value)
    resource = MagicMock()
    monkeypatch.setattr(import_job_store, "_dynamodb", resource)

    with pytest.raises(RuntimeError, match="IMPORT_JOBS_TABLE is not set"):
        import_job_store._get_table()
    resource.Table.assert_not_called()


def test_importing_the_module_asks_for_nothing(monkeypatch):
    """Other functions import this module for its types; only a table access needs the name."""
    assert not hasattr(import_job_store, "_TABLE_NAME")
