# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A caller whose grant restricts tables or columns reads a metric's name and description, not its expression.

An expression is text a person wrote. It can hold a value of a column the
caller's grant denies (``CASE WHEN ssn = '078-05-1120' ...``) or of a table the
grant does not list. ``viewSource`` is the right to see names; which data a
caller may see is what the grant's ``columnDenylist`` and ``tableAllowlist`` say.
The authorizer (and the MCP server, which invokes this service directly) says
which it is with ``columnRestricted``, the flag the sampled-value reads already
obey; every read here that returns an expression leaves it out unless the flag is
``"false"``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from coa_metrics.api.export_osi import handler as export_handler
from coa_metrics.api.get_metric import handler as get_handler
from coa_metrics.api.list_metrics import handler as list_handler
from coa_metrics.neptune_client import MetricDefinition, MetricDialect

pytestmark = pytest.mark.unit

SECRET = "078-05-1120"
VIEWER = {"canViewSource": "true", "canViewOntology": "true"}


def _metric() -> MetricDefinition:
    return MetricDefinition(
        name="vip_orders",
        description="Orders of the VIP customer",
        expression_dialects=[
            MetricDialect(dialect="trino", expression=f"COUNT(CASE WHEN c.ssn = '{SECRET}' THEN 1 END)"),
            MetricDialect(dialect="postgresql", expression=f"COUNT(*) FILTER (WHERE c.ssn = '{SECRET}')"),
        ],
        data_source_id="ds-1",
        source_table="orders",
        ontology_concepts=["https://example.com/ontology#Order"],
    )


def _event(flags: dict | None, *, name: str | None = None) -> dict:
    event: dict = {
        "httpMethod": "GET",
        "pathParameters": {"namespaceId": "test-ns", **({"name": name} if name else {})},
        "queryStringParameters": None,
        "requestContext": {"authorizer": {"claims": {"email": "user@example.com"}, **(flags or {})}},
    }
    return event


def _listed(flags: dict | None) -> tuple[dict, str]:
    with patch("coa_metrics.api.list_metrics._get_neptune") as neptune:
        neptune.return_value.list_metrics.return_value = [_metric()]
        response = list_handler(_event(flags), None)
    assert response["statusCode"] == 200
    return json.loads(response["body"])["metrics"][0], response["body"]


def _read(flags: dict | None) -> tuple[dict, str]:
    with patch("coa_metrics.api.get_metric._get_neptune") as neptune:
        neptune.return_value.get_metric.return_value = _metric()
        response = get_handler(_event(flags, name="vip_orders"), None)
    assert response["statusCode"] == 200
    return json.loads(response["body"])["metric"], response["body"]


READS = pytest.mark.parametrize("read", [_listed, _read], ids=["list", "get"])


@READS
def test_a_restricted_caller_reads_the_name_and_the_description_and_no_expression(read):
    metric, body = read({**VIEWER, "columnRestricted": "true"})

    assert metric["name"] == "vip_orders"
    assert metric["description"] == "Orders of the VIP customer"
    assert metric["expression"] == {"dialects": []}
    assert SECRET not in body and "ssn" not in body


@READS
def test_what_the_schema_right_shows_is_still_shown_to_a_restricted_caller(read):
    """Names are structure: the source table and the concepts follow ``viewSource`` / ``viewOntology``."""
    metric, _ = read({**VIEWER, "columnRestricted": "true"})

    assert metric["sourceTable"] == "orders"
    assert metric["ontologyConcepts"] == ["https://example.com/ontology#Order"]


@READS
def test_a_caller_without_a_restriction_reads_the_expression(read):
    metric, body = read({**VIEWER, "columnRestricted": "false"})

    assert [d["dialect"] for d in metric["expression"]["dialects"]] == ["trino", "postgresql"]
    assert SECRET in body


@READS
@pytest.mark.parametrize("value", ["TRUE", "True", "yes", "", "0", None, 1, ["false"]], ids=repr)
def test_only_the_word_false_shows_the_expression(read, value):
    _, body = read({**VIEWER, "columnRestricted": value})

    assert SECRET not in body


@READS
@pytest.mark.parametrize("value", ["false", "FALSE", "False", False], ids=repr)
def test_the_word_false_is_read_without_case(read, value):
    _, body = read({**VIEWER, "columnRestricted": value})

    assert SECRET in body


@READS
def test_a_request_that_says_who_may_see_names_and_nothing_about_restrictions_gets_no_expression(read):
    """An authorizer that emits the schema flags and not this one is not known to have looked at the grants."""
    metric, body = read(VIEWER)

    assert metric["expression"] == {"dialects": []}
    assert SECRET not in body
    assert metric["sourceTable"] == "orders"


@READS
def test_a_request_with_no_flag_at_all_keeps_the_local_development_answer(read):
    """No authorizer in front (local development, a direct invocation by an operator): nothing is withheld."""
    _, body = read(None)

    assert SECRET in body


@READS
def test_the_restriction_flag_alone_is_enough_to_withhold(read):
    """The flag without the schema flags is not the local-development case."""
    metric, body = read({"columnRestricted": "true"})

    assert SECRET not in body
    assert metric["expression"] == {"dialects": []}


class TestTheExportOfEveryDefinition:
    """``export-osi`` writes every expression into one document: a restricted caller gets none of it."""

    def _export(self, flags: dict | None) -> tuple[dict, MagicMock]:
        event = _event(flags)
        with patch("coa_metrics.api.export_osi._get_neptune") as neptune:
            neptune.return_value.get_metrics_bulk.return_value = [_metric()]
            response = export_handler(event, None)
        return response, neptune

    def test_a_restricted_caller_is_refused_before_anything_is_read(self):
        response, neptune = self._export({**VIEWER, "columnRestricted": "true"})

        assert response["statusCode"] == 403
        assert SECRET not in response["body"]
        neptune.return_value.get_metrics_bulk.assert_not_called()

    def test_the_refusal_says_why(self):
        response, _ = self._export({**VIEWER, "columnRestricted": "true"})

        assert "table or column restriction" in json.loads(response["body"])["message"]

    def test_a_request_without_the_flag_is_refused_like_a_restricted_one(self):
        response, neptune = self._export(VIEWER)

        assert response["statusCode"] == 403
        neptune.return_value.get_metrics_bulk.assert_not_called()

    def test_a_caller_without_a_restriction_exports(self):
        response, _ = self._export({**VIEWER, "columnRestricted": "false"})

        assert response["statusCode"] == 200
        assert SECRET in response["body"]
