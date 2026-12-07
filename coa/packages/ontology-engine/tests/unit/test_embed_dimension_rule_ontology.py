# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The ontology engine's embedders and its index follow the one vector-dimension rule."""

from __future__ import annotations

import ast
import importlib
import inspect

import pytest
from coa_common.vector_store import index_dimensions
from coa_llm_testing import DIMENSION_CASE_IDS, DIMENSION_CASES, DIMENSION_INVALID, check_dimension, set_dimension_env

pytestmark = pytest.mark.unit

_CASES = pytest.mark.parametrize(("env", "expected"), DIMENSION_CASES, ids=DIMENSION_CASE_IDS)


@pytest.fixture(autouse=True)
def _restore_modules(monkeypatch):
    yield
    monkeypatch.undo()
    import coa_ontology.main as main_module
    from coa_ontology.stores import opensearch_vector

    importlib.reload(opensearch_vector)
    importlib.reload(main_module)


@_CASES
def test_app_config_and_its_embedding_client(monkeypatch, env, expected):
    import coa_ontology.main as main_module

    set_dimension_env(monkeypatch, env)

    def configured() -> int:
        module = importlib.reload(main_module)  # app.state.config is built at import
        dimensions = module.app.state.config["bedrock_embed_dimensions"]
        assert module._make_bedrock_client(module.app.state.config).dimensions == dimensions
        return dimensions

    check_dimension(configured, expected)


@_CASES
def test_vector_store_index_dimension(monkeypatch, env, expected):
    from coa_ontology.stores import opensearch_vector

    set_dimension_env(monkeypatch, env)
    check_dimension(lambda: importlib.reload(opensearch_vector).OSS_DIMENSIONS, expected)
    if expected != DIMENSION_INVALID:
        assert index_dimensions() == opensearch_vector.OSS_DIMENSIONS


def test_ingest_takes_both_of_its_dimensions_from_the_rule():
    """ingest.py passes the dimension in two places inside long functions; both must be calls to the rule."""
    from coa_common.embeddings import resolve_embed_dimensions
    from coa_ontology.catalog import ingest

    assert ingest.resolve_embed_dimensions is resolve_embed_dimensions
    tree = ast.parse(inspect.getsource(ingest))
    values: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.keyword) and node.arg == "dimensions":
            values.append(node.value)
        if isinstance(node, ast.Dict):
            values += [
                value
                for key, value in zip(node.keys, node.values, strict=True)
                if isinstance(key, ast.Constant) and key.value == "embedding_dimensions"
            ]
    assert len(values) == 2
    for value in values:
        assert isinstance(value, ast.Call) and isinstance(value.func, ast.Name)
        assert value.func.id == "resolve_embed_dimensions" and not value.args and not value.keywords
