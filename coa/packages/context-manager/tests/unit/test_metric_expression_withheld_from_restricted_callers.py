# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A metric's text through serve, and one reading of "restricted".

The first two tests assert the safe outcome of the two cases below.

1. A metric's expression is text a person wrote. The metric service and the MCP
   list give a restricted caller none of it, and serve gives none either: a
   question a metric answers runs the metric's own statement, and neither
   ``query_used`` (for a caller with ``viewSource``) nor the trace history, which
   that caller reads back, holds it.
2. A grant whose only entries deny no column is a restricted one for the
   firewall and for the sampled values of a prompt alike.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_authorization.schema_visibility import restricts_data as authorizer_restricts_data
from coa_common.metadata_store.testing import mock_metadata_store_table
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.identifier_rules import restricts_data as serve_restricts_data
from coa_serve.tier2.sampled_values import SampledValues, class_text

from .test_not_a_data_query import NO_TABLE_SQL, NS, _layered, _request
from .test_registered_view_sampled_values import _view_hit
from .test_restricted_callers_read_registered_relations import (
    BY_CASE,
    _Domain,
    _firewall,
    _lab,
    _recorder,
    _registered,
    _relation,
)
from .test_view_entry_reaches_the_firewall import _merged, _stored

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]


@pytest.fixture
def domain(monkeypatch):
    """The data domain of ``test_restricted_callers_read_registered_relations``: a real registry on a moto table."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    with mock_metadata_store_table():
        yield _Domain()


# What a person wrote into the metric: a value of the denied column ``customers.risk_grade`` as a literal
# and in a comment. The statement itself reads no denied column, so the firewall passes it.
EXPRESSION = "SELECT count(*) AS m FROM orders WHERE note = 'VAL-7Q2-DENIED' /* risk_grade VAL-7Q2-DENIED */"


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["data-steward", "namespace-owner"])
async def test_serve_does_not_hand_a_restricted_caller_the_metric_expression(domain, role):
    """Tier 1 answers the question with the metric and returns its statement as ``query_used``."""
    source_id = _lab(domain, "athena")
    recorder = _recorder(domain)
    orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=recorder.executor)
    orchestrator._firewall = recorder.firewall
    orchestrator._metric_resolver.match = AsyncMock(
        return_value=MetricMatch(
            found=True,
            metric_id="m1",
            metric_name="by name",
            sql_template=EXPRESSION,
            columns=["m"],
            data_source_id=source_id,
        )
    )
    request = _request(role, "by name", includeDebugInfo=True)
    request.profile["columnDenylist"] = {"customers": ["ssn", "income", "risk_grade"]}
    assert serve_restricts_data(request.profile) and authorizer_restricts_data(request.profile)

    response = await orchestrator.resolve(request)

    shown = repr(response.result.model_dump() if hasattr(response.result, "model_dump") else response.result)
    assert "VAL-7Q2-DENIED" not in shown, (
        f"expression text reached the restricted caller: query_used={response.result.query_used!r}"
    )


def test_a_grant_with_only_no_column_entries_is_restricted_everywhere_or_nowhere():
    """Stored grant {"orders_v": []}: the firewall, both restricts_data and the authorizer flag say restricted;
    the sampled-values policy says so too and shows no value of a view the firewall closes."""
    profile = _merged(_stored(columnDenylist={"orders_v": []}))
    registry = _registered(
        _relation("ds-1", "sales", "customers"),
        _relation("ds-1", "sales", "orders_v", view=True),
        _relation("ds-1", "sales", "customers_v", view=True),
    )
    assert serve_restricts_data(profile) and authorizer_restricts_data(profile)
    closed = _firewall().evaluate(
        "SELECT grade FROM customers_v", profile, NS, identifier_comparison=BY_CASE, registered_relations=registry
    )
    assert closed.denied and "is a view" in closed.reason  # control: the firewall closes customers_v

    values = SampledValues.for_grant(profile)
    (scoped,) = values.scope([_view_hit()])
    assert "VAL-7Q2-DENIED" not in class_text(scoped), f"unrestricted={values.unrestricted}: {class_text(scoped)}"


# ── the same expression, read back from the trace history ───────────────────


def _answered(restricted: bool):
    from coa_serve.response_assembler import ResponseAssembler
    from coa_serve.trace import TraceCollector

    result = ResponseAssembler().assemble_tier1(
        rows=[{"m": 1}],
        columns=["m"],
        metric_name="by name",
        sql_used=EXPRESSION,
        trace=TraceCollector(),
        namespace=NS,
        include_sql=not restricted,
    )
    return result.without_kept_statement() if restricted else result


def test_the_trace_history_keeps_no_statement_of_a_metric_answered_to_a_restricted_asker():
    """The asker reads their own records back (``getQueryTrace``, a restored conversation)."""
    kept = _answered(restricted=True)

    assert kept.kept_query_used is None
    assert kept.query_used is None
    # What works on the statement inside the request still has it.
    assert kept.raw_query_used == EXPRESSION


def test_the_trace_history_keeps_the_statement_for_an_asker_without_a_restriction():
    assert _answered(restricted=False).kept_query_used == EXPRESSION


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["data-steward", "namespace-owner"])
async def test_the_result_serve_returns_a_restricted_caller_is_marked_for_the_trace_history(domain, role):
    source_id = _lab(domain, "athena")
    recorder = _recorder(domain)
    orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=recorder.executor)
    orchestrator._firewall = recorder.firewall
    orchestrator._metric_resolver.match = AsyncMock(
        return_value=MetricMatch(
            found=True,
            metric_id="m1",
            metric_name="by name",
            sql_template=EXPRESSION,
            columns=["m"],
            data_source_id=source_id,
        )
    )
    request = _request(role, "by name", includeDebugInfo=True)
    request.profile["columnDenylist"] = {"customers": ["ssn", "income", "risk_grade"]}

    restricted = (await orchestrator.resolve(request)).result

    assert restricted.kept_query_used is None

    request = _request(role, "by name", includeDebugInfo=True)
    unrestricted = (await orchestrator.resolve(request)).result
    assert unrestricted.query_used == EXPRESSION and unrestricted.kept_query_used == EXPRESSION


class TestARecordSomebodyElseAsked:
    """A manager reads every record of the namespace: a restricted one is not shown a metric's expression."""

    RECORD = {
        "requestId": "r-1",
        "namespaceId": NS,
        "ts": "2026-12-04T00:00:00Z",
        "question": "by name",
        "answeredBy": "tier1",
        "status": "ok",
        "sql": EXPRESSION,
        "steps": "[]",
    }

    def _view(self, *, restricted: bool, answered_by: str = "tier1", own: bool = False):
        from coa_authorization.schema_visibility import FULL_VISIBILITY
        from coa_serve.query_trace_actions import record_view

        record = {**self.RECORD, "answeredBy": answered_by}
        return record_view(record, FULL_VISIBILITY, restricted=restricted, own=own)

    def test_a_restricted_viewer_gets_the_record_without_the_metric_s_statement(self):
        view, withheld = self._view(restricted=True)

        assert "sql" not in view and "VAL-7Q2-DENIED" not in repr(view)
        assert "sql" in withheld
        assert view["question"] == "by name"

    def test_a_viewer_without_a_restriction_gets_it(self):
        view, withheld = self._view(restricted=False)

        assert view["sql"] == EXPRESSION and "sql" not in withheld

    def test_a_statement_the_service_wrote_for_the_viewer_is_shown(self):
        """Tier 2 and 3 statements are the service's own, judged by the firewall for their asker: shown to
        the asker. Somebody else's is not (``test_restricted_viewer_of_another_s_record``)."""
        view, _ = self._view(restricted=True, answered_by="tier2-sql", own=True)

        assert view["sql"] == EXPRESSION
