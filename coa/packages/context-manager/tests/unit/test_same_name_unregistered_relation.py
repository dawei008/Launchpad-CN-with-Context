# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A relation of the same name that the data domain never registered is not part of the answer.

A data domain pools two Glue databases.
``crm.customers`` is registered and approved. ``crm_reports`` holds a view that is
also called ``customers`` and that nobody scanned. "How many customers are there?"
A writer told that two databases hold ``customers`` reads both:

* a caller without a restriction would get 24 for 12 customers;
* a caller with a column or table restriction would get 403: the same statement,
  refused by the registry check for the relation that is not registered.

Which databases hold a name is read from the relations the data domain registered
and a steward approved, not from the Glue catalog.

The lab: the real writer pipeline (retrieval result, prompt, routing), strategy,
firewall, registry reader, router and Athena executor. Stand-ins: the model (it
writes what its prompt says about ``customers``), the Athena API, the stores.
"""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.clients.base import ConverseResult, VectorClient, VectorHit
from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy

from .registered_relations_lab import ROOT, Lab
from .test_not_a_data_query import NS, _context

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

QUESTION = "How many customers are there in the customers table?"
CUSTOMERS = "Table: customers | Columns: id (int), name (varchar), ssn (varchar), signup_date (date)"

RESTRICTIONS = {
    "a column restriction": {"columnDenylist": {"customers": ["ssn", "income"]}},
    "a table list": {"tableAllowlist": ["customers", "orders"]},
}


class _Writer:
    """A model that does what its prompt says about ``customers``: reads every database the prompt lists for it."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def embed(self, text: str) -> list[float]:
        return [0.1] * 16

    async def converse(self, prompt: str, **_: object) -> ConverseResult:
        self.prompts.append(prompt)
        line = next(line for line in prompt.splitlines() if line.startswith("Table: customers"))
        several = re.search(r"\| Databases: ([^(]+) \(", line)
        one = re.search(r"\| Database: \S+ \(write it as ([^)]+)\)", line)
        if several:
            reads = " UNION ALL ".join(f"SELECT id FROM {d.strip()}.customers" for d in several.group(1).split(","))
            sql = f"SELECT COUNT(*) AS count_all FROM ({reads}) AS c"
        else:
            sql = f"SELECT COUNT(*) AS count_all FROM {one.group(1) if one else 'customers'}"
        return ConverseResult(text=f"```sql\n{sql}\n```\nConfidence: 0.9")


class _GlueCatalog:
    """The account's Glue catalog: every table and view the engine holds, registered in the data domain or not."""

    def __init__(self, lab: Lab) -> None:
        self._lab = lab
        self.listed: list[str] = []

    def get_paginator(self, operation: str) -> _GlueCatalog:
        assert operation == "get_tables"
        return self

    def paginate(self, DatabaseName: str, **_: object) -> list[dict]:  # noqa: N803 - boto3's keyword
        self.listed.append(DatabaseName)
        held = sorted(t for catalog, database, t in self._lab.held if catalog == ROOT and database == DatabaseName)
        return [{"TableList": [{"Name": name} for name in held]}]


@pytest.fixture
def lab(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        lab = Lab()
        lab.source("ds-crm", athenaDatabase="crm")
        lab.source("ds-reports", athenaDatabase="crm_reports")
        lab.approve("ds-crm", "crm", "customers")
        lab.approve("ds-crm", "crm", "orders")
        lab.approve("ds-reports", "crm_reports", "monthly_totals")
        # A view over crm.customers, made in the engine. No scan, no review.
        lab.unscanned("ds-reports", "crm_reports", "customers")
        # What the engine's own catalog would answer, if serve asked it.
        lab.glue_catalog = _GlueCatalog(lab)
        lab.sources._glue = lab.glue_catalog
        yield lab


def _strategy(lab: Lab, writer: _Writer) -> NLtoSQLStrategy:
    vector = AsyncMock(spec=VectorClient)
    vector.search.return_value = [
        VectorHit(id="c", text=CUSTOMERS, score=0.9, metadata={"entity_type": "class", "data_source_id": "ds-crm"})
    ]
    return NLtoSQLStrategy(
        sql_generator=SQLGenerator(llm_client=writer, vector_client=vector),  # type: ignore[arg-type]
        firewall=lab.firewall,
        query_executor=lab.router,
        oss_ontology_index="idx",
        max_shots=1,
        sources_registry=lab.sources,
    )


async def test_a_caller_without_a_restriction_reads_the_registered_table_only(lab):
    writer = _Writer()

    result = await _strategy(lab, writer).resolve(QUESTION, NS, _context(lab.profile()))

    assert result is not None, "the question was not answered"
    # 12 customers, not 24: the view nobody registered is not read.
    assert lab.reads() == [(ROOT, "crm", "customers")], lab.runs
    assert "crm_reports" not in writer.prompts[0]
    assert lab.glue_catalog.listed == []


@pytest.mark.parametrize("restriction", sorted(RESTRICTIONS))
async def test_a_caller_with_a_restriction_is_answered(lab, restriction):
    writer = _Writer()

    result = await _strategy(lab, writer).resolve(QUESTION, NS, _context(lab.profile(**RESTRICTIONS[restriction])))

    assert result is not None, "the question was not answered"
    assert lab.reads() == [(ROOT, "crm", "customers")], lab.runs
    assert "crm_reports" not in writer.prompts[0]
    assert lab.glue_catalog.listed == []


async def test_a_second_registered_table_of_the_name_is_still_told_to_the_writer(lab):
    """What the lookup is for: retrieval returned one of two registered tables of a name."""
    lab.approve("ds-reports", "crm_reports", "customers")
    writer = _Writer()

    await _strategy(lab, writer).resolve(QUESTION, NS, _context(lab.profile()))

    assert sorted(lab.reads()) == [(ROOT, "crm", "customers"), (ROOT, "crm_reports", "customers")], lab.runs
    assert "Databases: crm, crm_reports" in writer.prompts[0]


async def test_a_table_registered_and_turned_down_is_not_told_to_the_writer(lab):
    lab.reject("ds-reports", "crm_reports", "customers")
    writer = _Writer()

    await _strategy(lab, writer).resolve(QUESTION, NS, _context(lab.profile()))

    assert lab.reads() == [(ROOT, "crm", "customers")], lab.runs


def test_serve_reads_no_engine_catalog():
    """Nothing in the service asks an engine what tables, columns or views it holds for a writer's prompt.

    The one catalog query left is the PostgreSQL adapter's ``pg_attribute`` lookup,
    which only refuses a statement (a name that is not a column of the table the
    statement itself names) and returns nothing to a prompt.
    """
    source = Path(__file__).resolve().parents[2] / "src" / "coa_serve"
    asks = re.compile(
        r"""client\(\s*["']glue["']|get_paginator\(\s*["']get_(tables|databases|partitions)["']"""
        r"""|\.get_tables?\(|(get|list)_table_metadata|information_schema\.|pg_catalog\.|\bsys\.(tables|columns|views)\b"""
        r"""|\bSHOW\s+(TABLES|COLUMNS|CREATE|VIEWS|PARTITIONS)\b""",
    )
    found = {
        str(path.relative_to(source))
        for path in source.rglob("*.py")
        for line in path.read_text().splitlines()
        if asks.search(line) and not line.lstrip().startswith("#")
    }
    assert found == {"clients/db_adapters/postgres.py"}
