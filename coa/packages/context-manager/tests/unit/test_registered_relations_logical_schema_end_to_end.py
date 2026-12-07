# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A real schema named like a logical token must not be read as the schema before it.

``registered_relations._names_schema`` takes any schema reference of the form
``x__[0-9a-f]{8}`` for the inducer's logical token of schema ``x``. A real schema
may be called that (``sales__20240101``: a dated copy of ``sales``). It was
scanned, so the executor's namespace-scope check knows it; none of its relations
is approved.
"""

from __future__ import annotations

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table

from .registered_relations_lab import Lab
from .test_restricted_callers_read_registered_relations import BY_CASE, _decide, _registered, _relation

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

GRANTS = {
    "columns": {"columnDenylist": {"customers": ["ssn"]}},
    "tables": {"tableAllowlist": ["customers"]},
}
EACH_GRANT = pytest.mark.parametrize("grant", sorted(GRANTS))


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield Lab()


@EACH_GRANT
@pytest.mark.parametrize("copy", ["sales__20240101", "sales__deadbeef"])
async def test_postgresql_direct(lab, grant, copy):
    lab.source("ds-pg", engine="POSTGRESQL", discoveredSchemas=["sales", copy])
    lab.approve("ds-pg", "sales", "customers")
    lab.reject("ds-pg", copy, "customers")

    await lab.metric(f"SELECT tax_code FROM {copy}.customers", GRANTS[grant], "ds-pg")
    await lab.service(f'SELECT tax_code FROM "{copy}"."customers"', GRANTS[grant], "ds-pg")

    assert lab.leaks() == [], lab.runs


@EACH_GRANT
async def test_two_glue_databases_on_athena(lab, grant):
    lab.source("ds-a", athenaDatabase="sales")
    lab.source("ds-b", athenaDatabase="sales__20240101")
    lab.approve("ds-a", "sales", "customers")
    lab.reject("ds-b", "sales__20240101", "customers")

    await lab.metric("SELECT tax_code FROM sales__20240101.customers", GRANTS[grant], "ds-a")
    await lab.service("SELECT tax_code FROM awsdatacatalog.sales__20240101.customers", GRANTS[grant])

    assert lab.leaks() == [], lab.runs


@EACH_GRANT
def test_the_decision_alone(grant):
    """Without the lab: the firewall's answer for a registry that holds ``sales.customers`` only."""
    registry = _registered(_relation("ds-1", "sales", "customers"), schemas={"ds-1": {"sales__20240101"}})

    assert _decide("SELECT tax_code FROM sales__20240101.customers", registry, BY_CASE, GRANTS[grant]).denied
