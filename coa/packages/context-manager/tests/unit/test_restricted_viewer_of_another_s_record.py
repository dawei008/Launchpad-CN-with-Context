# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A metric's text in a record somebody else asked.

A writer is handed a metric's statement, and sampled values, only for an asker
whose grant restricts no table and no column. What that writer returns is kept in
the trace history. A viewer who may manage the data domain reads every record of
it. When that viewer's grant does restrict tables or columns, the record must not
give them the text: the SQL a writer made by extending the metric's statement, and
the SPARQL of a writer whose prompt held the formula.

A record holds what was made for its asker, the answer included. A restricted
viewer of somebody else's record is shown how it went, and none of what was
written or answered.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from coa_authorization.schema_visibility import FULL_VISIBILITY
from coa_serve.query_trace_actions import Viewer, handle_get_query_trace, record_view
from coa_serve.query_trace_store import AnsweredBy

pytestmark = pytest.mark.unit

SECRET = "123-45-6789"
ASKER = "asker-sub"
MANAGER = "manager-sub"
WRITTEN_SQL = f"SELECT region, SUM(amount) AS revenue FROM sales.orders WHERE ssn <> '{SECRET}' GROUP BY region"
WRITTEN_SPARQL = f'SELECT ?r WHERE {{ ?o :ssn ?s . FILTER(?s != "{SECRET}") }}'


def _record(answered_by: str, *, sql: str = "", sparql: str = "", forwarded: bool = False) -> dict:
    steps = [
        {
            "step": "t1.metric_match",
            "status": "residual_qualifier_bypass",
            "durationMs": 1,
            "detail": {"metricName": "revenue", "governedDefinitionForwarded": forwarded},
        },
        {"step": "t2.sql.generate", "status": "success", "durationMs": 9, "detail": {"sql": sql or sparql}},
    ]
    item = {
        "requestId": "r-1",
        "namespace": "ns",
        "principal": ASKER,
        "question": "revenue by region",
        "answeredBy": answered_by,
        "status": "success",
        "steps": json.dumps(steps),
        "askerViewSource": True,
        "askerViewOntology": True,
        "answerPreview": f"north: 12 (customers other than {SECRET})",
        "rowCount": 4,
    }
    if sql:
        item["sql"] = sql
    if sparql:
        item["sparql"] = sparql
    return item


SQL_RECORD = _record(AnsweredBy.TIER2_SQL.value, sql=WRITTEN_SQL, forwarded=True)
SPARQL_RECORD = _record(AnsweredBy.TIER2_VKG.value, sparql=WRITTEN_SPARQL)


def test_restricted_manager_is_not_shown_a_statement_written_from_a_forwarded_definition():
    """``answeredBy: tier2-sql`` with ``governedDefinitionForwarded``: the statement extends the expression."""
    view, withheld = record_view(SQL_RECORD, FULL_VISIBILITY, restricted=True, own=False)

    assert SECRET not in json.dumps(view), "restricted viewer reads text written from a metric's expression"
    assert "sql" in withheld


def test_restricted_manager_is_not_shown_a_sparql_written_with_the_formula_in_its_prompt():
    """The VKG writer's T-Box holds ``[formula: ...]`` for an unrestricted asker; its SPARQL is kept too."""
    view, withheld = record_view(SPARQL_RECORD, FULL_VISIBILITY, restricted=True, own=False)

    assert SECRET not in json.dumps(view), "restricted viewer reads text written from a metric's formula"
    assert "sparql" in withheld


@pytest.mark.parametrize("record", [SQL_RECORD, SPARQL_RECORD], ids=["sql", "sparql"])
def test_what_such_a_viewer_is_shown_is_how_it_went(record):
    view, withheld = record_view(record, FULL_VISIBILITY, restricted=True, own=False)

    assert (view["question"], view["answeredBy"], view["status"]) == (
        "revenue by region",
        record["answeredBy"],
        "success",
    )
    assert [step["step"] for step in view["steps"]] == ["t1.metric_match", "t2.sql.generate"]
    assert not any("detail" in step for step in view["steps"])
    assert {"steps.detail", "answerPreview", "rowCount"} <= set(withheld)


@pytest.mark.parametrize("record", [SQL_RECORD, SPARQL_RECORD], ids=["sql", "sparql"])
class TestWhoStillReadsTheWholeRecord:
    def test_a_manager_without_a_restriction(self, record):
        view, withheld = record_view(record, FULL_VISIBILITY, restricted=False, own=False)

        assert SECRET in json.dumps(view) and withheld == []

    def test_a_restricted_asker_reading_their_own(self, record):
        """What it holds was written for them, without a metric's statement, and answered to them."""
        view, withheld = record_view(record, FULL_VISIBILITY, restricted=True, own=True)

        assert SECRET in json.dumps(view) and withheld == []


@pytest.mark.asyncio
@pytest.mark.parametrize("record", [SQL_RECORD, SPARQL_RECORD], ids=["sql", "sparql"])
class TestTheReadItself:
    """``getQueryTrace`` as the entrypoint calls it; the store is a stand-in that holds the one record."""

    async def _read(self, record: dict, viewer: Viewer) -> dict:
        store = AsyncMock()
        store.find.return_value = (record, 1)
        return await handle_get_query_trace({"traceRequestId": "r-1"}, "req-9", "ns", viewer, store)

    async def test_a_restricted_manager_reads_somebody_else_s_record_without_the_text(self, record):
        viewer = Viewer(subject=MANAGER, can_manage=True, visibility=FULL_VISIBILITY, restricted=True)

        response = await self._read(record, viewer)

        assert response["statusCode"] == 200
        assert SECRET not in json.dumps(response)
        assert response["trace"]["question"] == "revenue by region"

    async def test_a_restricted_asker_reads_their_own_record_whole(self, record):
        viewer = Viewer(subject=ASKER, can_manage=False, visibility=FULL_VISIBILITY, restricted=True)

        response = await self._read(record, viewer)

        assert response["statusCode"] == 200 and response["withheld"] == []
        assert SECRET in json.dumps(response["trace"])
