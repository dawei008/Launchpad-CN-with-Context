# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A quoted name with a capital, sent to Athena (the engine's part is assumed, not run).

PostgreSQL holds ``"Orders"`` (scanned, approved) and its lower-case twin ``orders``
(never approved). The firewall matches ``"Orders"`` character for character with the
registered name, which is right on PostgreSQL. A statement that names the catalog
goes to Athena, and Trino lower-cases every identifier, quoted or not: the
connector is asked for ``orders``.

ASSUMPTION (the lab's resolver, not checked on Athena): the federated connector
hands PostgreSQL the lower-cased name, which is the twin's exact name.
"""

from __future__ import annotations

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table

from .registered_relations_lab import Lab

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

GRANTS = {
    "columns": {"columnDenylist": {"Orders": ["ssn"]}},
    "tables": {"tableAllowlist": ["Orders"]},
}


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield Lab()


@pytest.mark.parametrize("grant", sorted(GRANTS))
async def test_the_lower_case_twin_is_not_read_through_athena(lab, grant):
    lab.source("ds-pg", engine="POSTGRESQL", athenaDataCatalogName="pgcat", discoveredSchemas=["public"])
    lab.approve("ds-pg", "public", "Orders")
    lab.unscanned("ds-pg", "public", "orders")

    outcome = await lab.service('SELECT tax_code FROM pgcat.public."Orders"', GRANTS[grant])

    assert [run["engine"] for run in lab.runs] in ([], ["athena"]), outcome
    assert lab.leaks() == [], lab.runs
