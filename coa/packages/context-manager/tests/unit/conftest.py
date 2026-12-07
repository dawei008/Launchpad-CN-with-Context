# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Shared test fixtures for serve unit tests."""

from __future__ import annotations

import os

# At tests/unit/, not tests/: nothing above the unit tests needs it, and an integration
# suite added under tests/integ/ must keep the caller's region and credentials.
# These tests assume the commercial default region: endpoints in fixtures are us-east-1
# ones and partition-dependent defaults are the stock ones. Overwrite, don't setdefault:
# a region exported by the caller's shell (a China deployment shell, a CI runner in
# another region) is exactly the problem. A test about another region sets it itself.
# The profile and config files go too, so botocore resolves nothing from the caller.
os.environ["AWS_REGION"] = "us-east-1"
os.environ["AWS_DEFAULT_REGION"] = "us-east-1"
os.environ.pop("AWS_PROFILE", None)
os.environ.pop("AWS_DEFAULT_PROFILE", None)
os.environ["AWS_CONFIG_FILE"] = os.devnull
os.environ["AWS_SHARED_CREDENTIALS_FILE"] = os.devnull
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
# The deployment these tests run as: the prefix of the per-namespace Athena workgroups a
# query falls back to has no default in the service; CDK sets it on the runtime.
os.environ["ATHENA_WORKGROUP_PREFIX"] = "coa-dev-"
# The model names, which have no built-in value either: every deployment names its own.
os.environ["BEDROCK_MODEL_ID"] = "test-query-model"
os.environ["BEDROCK_EMBED_MODEL_ID"] = "test-embed-model"

SEED_METRICS_FINANCE = [
    {
        "metric_id": "m-revenue",
        "name": "total_revenue",
        "display_name": "Total Revenue",
        "description": "Total revenue across all channels",
        "sql_template": "SELECT SUM(amount) AS total_revenue FROM orders",
        "dimensions": ["channel", "region"],
        "synonyms": ["revenue", "sales total"],
        "namespace": "finance",
        "data_source_id": "ds-orders",
        "columns": ["total_revenue"],
    },
    {
        "metric_id": "m-cost",
        "name": "total_cost",
        "display_name": "Total Cost",
        "description": "Total cost from all expense categories",
        "sql_template": "SELECT SUM(cost) FROM expenses",
        "dimensions": [],
        "synonyms": ["cost", "expenses"],
        "namespace": "finance",
        "data_source_id": "ds-expenses",
        "columns": ["total_cost"],
    },
]

SEED_METRICS_INSURANCE = [
    {
        "metric_id": "m-claims",
        "name": "claims_count",
        "display_name": "Claims Count",
        "description": "Number of insurance claims filed",
        "sql_template": "SELECT COUNT(*) AS claims_count FROM claims",
        "dimensions": ["status", "type"],
        "synonyms": ["number of claims", "claim count"],
        "namespace": "insurance",
        "data_source_id": "ds-claims",
        "columns": ["claims_count"],
    },
    {
        "metric_id": "m-premium",
        "name": "total_premium",
        "display_name": "Total Premium",
        "description": "Total premium collected",
        "sql_template": "SELECT SUM(premium) AS total_premium FROM policies",
        "dimensions": ["risk_tier"],
        "synonyms": ["premium amount", "premium total"],
        "namespace": "insurance",
        "data_source_id": "ds-policies",
        "columns": ["total_premium"],
    },
]

SEED_METRICS_ALL = SEED_METRICS_FINANCE + SEED_METRICS_INSURANCE


# ── Lexical-baseline shared fixtures (tasks 1.a–9) ──────────────────
#
# Thin pytest-fixture wrappers over ``tests/unit/lexical_helpers.py`` so the
# co-located lexical suites can inject one source of truth for the StrategySpec
# factory, NDB endpoint constants, and the fake toolkit-node builder. The
# helpers remain importable as plain functions for inline use; these fixtures
# are provided for ergonomic injection. Importing the helpers does NOT import
# graphrag_toolkit (botocore sync-only invariant).

import pytest
from coa_common.sparql_config import GRAPH_SOURCES_ENV  # noqa: E402

from .lexical_helpers import (  # noqa: E402
    AOSS_ENDPOINT,
    AOSS_VECTOR_STORE_URI,
    NDB_ENDPOINT,
    NDB_GRAPH_STORE_URI,
)
from .lexical_helpers import entity_contexts as _entity_contexts  # noqa: E402
from .lexical_helpers import make_strategy_spec as _make_strategy_spec  # noqa: E402
from .lexical_helpers import make_toolkit_node as _make_toolkit_node  # noqa: E402
from .lexical_helpers import source_metadata as _source_metadata  # noqa: E402


@pytest.fixture
def strategy_spec_factory():
    """Factory fixture returning ``StrategySpec`` instances (registry-backed)."""
    return _make_strategy_spec


@pytest.fixture
def toolkit_node_factory():
    """Factory fixture for fake toolkit ``NodeWithScore`` objects."""
    return _make_toolkit_node


@pytest.fixture
def source_metadata_factory():
    """Factory fixture for the nested toolkit ``Source`` metadata shape."""
    return _source_metadata


@pytest.fixture
def entity_contexts_factory():
    """Factory fixture for the nested toolkit ``EntityContexts`` metadata shape."""
    return _entity_contexts


@pytest.fixture
def ndb_endpoint():
    """A representative Neptune Database endpoint + its derived graph-store URI."""
    return {"endpoint": NDB_ENDPOINT, "graph_store_uri": NDB_GRAPH_STORE_URI}


@pytest.fixture
def aoss_endpoint():
    """A representative AOSS endpoint + its derived vector-store URI."""
    return {"endpoint": AOSS_ENDPOINT, "vector_store_uri": AOSS_VECTOR_STORE_URI}


@pytest.fixture
def graph_sources_on(monkeypatch):
    """Deploy-time graph-sources switch on: serve behaves as it does with graph sources."""
    monkeypatch.setenv(GRAPH_SOURCES_ENV, "true")


@pytest.fixture
def graph_sources_off(monkeypatch):
    """Deploy-time graph-sources switch off (the default): serve behaves as main."""
    monkeypatch.delenv(GRAPH_SOURCES_ENV, raising=False)


# ── Registered relations (the SQL firewall's registry check) ────────────────
#
# A caller with a table or column restriction reads only relations the data domain
# registered and approved, and ``SQLFirewall.evaluate`` refuses every statement of
# such a caller when it is not told which ones those are. Most suites judge
# the grant's own entries (which column, which table, which spelling) and hand
# the firewall no registry; a stand-in executor answers with a mock. For them
# every relation counts as registered. A test about the
# registry itself carries ``@pytest.mark.registered_relations`` and gets the
# firewall as it ships: nothing is filled in.


@pytest.fixture(autouse=True)
def _every_relation_is_registered_unless_the_test_says(request, monkeypatch):
    if request.node.get_closest_marker("registered_relations") is not None:
        return
    import sys

    import coa_serve.tier2.sql_firewall  # noqa: F401
    from coa_serve.tier2.registered_relations import RegisteredRelations

    class EveryRelationRegistered(RegisteredRelations):
        def match(self, table, comparison):
            return None, ()

    firewall = sys.modules["coa_serve.tier2.sql_firewall"].SQLFirewall
    shipped = firewall.evaluate

    def evaluate(self, sql, profile=None, namespace="", dialect="trino", **how):
        given = how.get("registered_relations")
        if not isinstance(given, RegisteredRelations) or given.unreadable:
            how["registered_relations"] = EveryRelationRegistered()
        return shipped(self, sql, profile, namespace, dialect, **how)

    monkeypatch.setattr(firewall, "evaluate", evaluate)

    # The same for the last check before a statement is handed to an executor
    # (``refusal_at_run`` reads the registry through this function).
    registry = sys.modules["coa_serve.tier2.registered_relations"]
    read = registry.registered_relations_for

    async def registered_relations_for(executor, namespace, profile, sql, **how):
        given = await read(executor, namespace, profile, sql, **how)
        return EveryRelationRegistered() if given is not None and given.unreadable else given

    monkeypatch.setattr(registry, "registered_relations_for", registered_relations_for)

    # And for the sampled values a caller with a column restriction is shown: a table
    # the grant has no entry for counts as a view when nobody says otherwise, and its
    # values are held back. For these suites no table is a view.
    values = sys.modules.get("coa_serve.tier2.sampled_values")
    if values is None:
        import coa_serve.tier2.sampled_values as values
    monkeypatch.setattr(values.SampledValues, "_may_be_a_view", lambda self, table: False)
