# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""kg-build's embedder and the index it creates follow the one vector-dimension rule."""

from __future__ import annotations

import sys

import pytest
from coa_common.vector_store import index_dimensions
from coa_llm_testing import DIMENSION_CASE_IDS, DIMENSION_CASES, DIMENSION_INVALID, check_dimension, set_dimension_env

from . import test_graph_build as base

pytestmark = pytest.mark.unit


def _forget_module() -> None:
    sys.modules.pop("coa_sources.documents.kg_build.graph_build", None)
    pkg = sys.modules.get("coa_sources.documents.kg_build")
    if pkg and hasattr(pkg, "graph_build"):
        delattr(pkg, "graph_build")


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for key, value in base._BASE_ENV.items():
        monkeypatch.setenv(key, value)
    yield
    _forget_module()


@pytest.mark.parametrize(("env", "expected"), DIMENSION_CASES, ids=DIMENSION_CASE_IDS)
def test_module_dimension(monkeypatch, env, expected):
    set_dimension_env(monkeypatch, env)

    def imported() -> int:
        _forget_module()
        from coa_sources.documents.kg_build import graph_build  # the dimension is read at import

        return graph_build.BEDROCK_EMBED_DIMENSIONS

    check_dimension(imported, expected)
    if expected != DIMENSION_INVALID:
        # vector_patches refuses to create an index whose dimension differs from index_dimensions().
        assert imported() == index_dimensions()
