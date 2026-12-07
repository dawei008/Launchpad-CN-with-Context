# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The logical schema the inducer mints is one the SQL firewall's column denylist covers.

Two sources that both hold ``public.customers`` are told apart in the mapping by a
logical schema, which the inducer mints from the real one
(``coa_ontology.inducer.strategies.base.disambiguated_refs``). Ontop's SQL names
that schema, the firewall authorizes that SQL, and only afterwards is the real
schema put back (``restore_source_schemas``). So a ``columnDenylist`` key written
with the real schema has to cover the minted one. The firewall recognizes it by its
shape; these tests feed it the name the inducer actually produces, so a change of
that shape on either side fails here.
"""

from __future__ import annotations

import pytest
from coa_ontology.inducer.services.data_catalog import CatalogTable
from coa_ontology.inducer.strategies.base import disambiguated_refs, table_identity
from coa_serve.tier2.cedar_authorizer import NullCedarAuthorizer
from coa_serve.tier2.registered_relations import RegisteredRelations
from coa_serve.tier2.sql_firewall import SQLFirewall
from coa_serve.tier2.table_qualifier import restore_source_schemas

pytestmark = pytest.mark.unit


class _EveryRelationRegistered(RegisteredRelations):
    """The registry of a data domain that scanned and approved every table these statements name.

    A grant with a column restriction reads registered relations only, and a
    firewall that is told of none refuses every statement of such a grant. These
    tests are about which key covers which schema, so the registry answers yes.
    """

    def match(self, table, comparison):
        return None, ()


_REGISTERED = _EveryRelationRegistered()


def _table(source: str, schema: str, name: str = "customers") -> CatalogTable:
    return CatalogTable(
        id=f"{source}-{schema}-{name}",
        name=name,
        fullyQualifiedName=f"{source}.{schema}.{name}",
        datasourceId=source,
        sourceSchema=schema,
    )


def _minted(schema: str) -> list[tuple[str, str]]:
    """The ``(logical schema, table)`` the inducer gives two sources' ``<schema>.customers``."""
    tables = [_table("src-a", schema), _table("src-b", schema)]
    refs = disambiguated_refs(tables)
    return [refs[table_identity(table)] for table in tables]


@pytest.mark.parametrize("schema", ["public", "crm_db", "Sales"])
def test_the_minted_schema_is_not_the_real_one_and_is_restored_to_it(schema):
    for logical, table in _minted(schema):
        assert logical != schema
        sql = f'SELECT ssn FROM "{logical}"."{table}"'
        routing = {f"{logical}.{table}": {"datasourceId": "src", "sourceSchema": schema}}
        assert restore_source_schemas(sql, routing) == f'SELECT ssn FROM "{schema}"."{table}"'


@pytest.mark.parametrize("schema", ["public", "crm_db", "Sales"])
def test_a_key_written_with_the_real_schema_covers_the_minted_one(schema):
    firewall = SQLFirewall(NullCedarAuthorizer())
    profile = {"columnDenylist": {f"{schema}.customers": ["ssn"]}}
    for logical, table in _minted(schema):
        denied = firewall.evaluate(
            f'SELECT ssn FROM "{logical}"."{table}"', profile, namespace="ns", registered_relations=_REGISTERED
        )
        assert denied.reason == "Access denied to column(s): customers.ssn"
        allowed = firewall.evaluate(
            f'SELECT id FROM "{logical}"."{table}"', profile, namespace="ns", registered_relations=_REGISTERED
        )
        assert not allowed.denied


def test_a_key_for_another_schema_does_not_cover_the_minted_one():
    firewall = SQLFirewall(NullCedarAuthorizer())
    profile = {"columnDenylist": {"private.customers": ["ssn"]}}
    for logical, table in _minted("public"):
        other = firewall.evaluate(
            f'SELECT ssn FROM "{logical}"."{table}"', profile, namespace="ns", registered_relations=_REGISTERED
        )
        assert not other.denied
