# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Two things a real Redshift Serverless does that PostgreSQL does not (case R1).

* It folds a QUOTED name to lower case as well (``enable_case_sensitive_identifier``
  is off by default): ``"SSN"`` and ``sales."Customers"`` read ``ssn`` and
  ``sales.customers``. PostgreSQL's "a quoted name keeps its case" does not hold.
* A name of 128 bytes is not an error: it is cut to 127 bytes and reads that column.

The judgement rests on neither of PostgreSQL's behaviours, under the rule Redshift
is declared with and under the one the document says it could be given.
"""

from __future__ import annotations

import pytest
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.identifier_rules import MAX_COMPARABLE_BYTES, IdentifierComparison
from coa_serve.tier2.registered_relations import RegisteredRelation, RegisteredRelations
from coa_serve.tier2.sql_firewall import SQLFirewall

pytestmark = [pytest.mark.unit, pytest.mark.registered_relations]

PROFILE = {
    "userId": "u",
    "resourceRoles": [{"role": "namespace-owner", "resourceUID": "demo"}],
    "columnDenylist": {"customers": ["ssn"]},
}
REGISTERED = RegisteredRelations(
    frozenset({RegisteredRelation("ds", "awsdatacatalog", "sales", "customers", "source:ds", False, True)}),
    {"ds": frozenset({"sales"})},
    {"ds": "source:ds"},
).for_source("ds")
EACH_RULE = pytest.mark.parametrize("rule", list(IdentifierComparison))


def _judge(sql: str, rule: IdentifierComparison):
    firewall = SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))
    return firewall.evaluate(
        sql, PROFILE, namespace="demo", identifier_comparison=rule, registered_relations=REGISTERED
    )


@EACH_RULE
@pytest.mark.parametrize("spelling", ['"SSN"', '"Ssn"', '"ssn"', "SSN"])
def test_a_quoted_capital_is_the_denied_column(rule, spelling):
    result = _judge(f"SELECT {spelling} FROM customers", rule)
    assert result.denied and "customers.ssn" in result.reason


@EACH_RULE
def test_a_quoted_capital_table_is_not_read_as_another_table(rule):
    # Redshift reads sales.customers for it. It is refused as unregistered, which errs on the closed side.
    for column in ("name", "ssn"):
        assert _judge(f'SELECT {column} FROM sales."Customers"', rule).denied
    assert not _judge('SELECT name FROM sales."customers"', rule).denied


@EACH_RULE
@pytest.mark.parametrize("quote", ["", '"'])
def test_a_name_longer_than_any_engine_keeps_whole_is_not_compared(rule, quote):
    # 128 bytes: Redshift cuts it to 127 and reads that column; 64 bytes is cut by PostgreSQL.
    for length in (MAX_COMPARABLE_BYTES + 1, 127, 128):
        result = _judge(f"SELECT {quote}{'s' * length}{quote} FROM customers", rule)
        assert result.denied and "too long to compare" in result.reason
