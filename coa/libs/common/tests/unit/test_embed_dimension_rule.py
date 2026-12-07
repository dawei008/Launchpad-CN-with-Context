# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The vector-dimension rule: one implementation, the same answer for embedders and indexes.

``BEDROCK_EMBED_DIMENSIONS`` when set, else ``OSS_DIMENSIONS`` when set, else
1024; a variable that is set but is not a positive integer raises.
"""

from __future__ import annotations

import pytest
from coa_common import embeddings, vector_store
from coa_common.embeddings import make_llama_index_embedding, resolve_embed_dimensions
from coa_common.llm.embeddings import OpenAICompatEmbedder
from coa_common.vector_store import index_dimensions
from coa_llm_testing import DIMENSION_CASE_IDS, DIMENSION_CASES, DIMENSION_INVALID, check_dimension, set_dimension_env

pytestmark = pytest.mark.unit

_CASES = pytest.mark.parametrize(("env", "expected"), DIMENSION_CASES, ids=DIMENSION_CASE_IDS)


@_CASES
def test_the_rule(monkeypatch, env, expected):
    set_dimension_env(monkeypatch, env)
    check_dimension(resolve_embed_dimensions, expected)


@_CASES
def test_index_dimensions_gives_the_same_answer(monkeypatch, env, expected):
    set_dimension_env(monkeypatch, env)
    check_dimension(index_dimensions, expected)


@_CASES
def test_an_embedder_built_from_the_rule_and_its_index_agree(monkeypatch, env, expected):
    set_dimension_env(monkeypatch, env)
    if expected == DIMENSION_INVALID:
        return  # covered above: neither side resolves
    embedder = OpenAICompatEmbedder(model_id="embed-model", dimensions=resolve_embed_dimensions())
    adapter = make_llama_index_embedding(model_id="embed-model", dimensions=resolve_embed_dimensions())
    assert embedder.dimensions == adapter.embed_dimensions == index_dimensions() == expected


def test_index_dimensions_is_a_call_to_the_one_implementation(monkeypatch):
    calls = []

    def recorder(alias_env="OSS_DIMENSIONS"):
        calls.append(alias_env)
        return 321

    monkeypatch.setattr(embeddings, "resolve_embed_dimensions", recorder)
    assert index_dimensions() == 321
    assert index_dimensions("OTHER_DIMENSIONS") == 321
    assert calls == ["OSS_DIMENSIONS", "OTHER_DIMENSIONS"]


def test_the_error_names_the_variable_and_the_value(monkeypatch):
    set_dimension_env(monkeypatch, {"OSS_DIMENSIONS": "ten"})
    with pytest.raises(
        ValueError, match="OSS_DIMENSIONS='ten' is not a vector dimension; it must be a positive integer"
    ):
        resolve_embed_dimensions()


def test_alias_variable_can_be_named(monkeypatch):
    set_dimension_env(monkeypatch, {})
    monkeypatch.setenv("OTHER_DIMENSIONS", "384")
    assert resolve_embed_dimensions(alias_env="OTHER_DIMENSIONS") == 384
    assert resolve_embed_dimensions() == 1024


def test_constants_agree():
    assert embeddings.EMBED_DIMENSIONS_ENV == vector_store.EMBED_DIMENSIONS_ENV == "BEDROCK_EMBED_DIMENSIONS"
    assert embeddings.EMBED_DIMENSIONS_ALIAS_ENV == "OSS_DIMENSIONS"
    assert embeddings.DEFAULT_EMBED_DIMENSIONS == vector_store.DEFAULT_INDEX_DIMENSIONS == 1024
