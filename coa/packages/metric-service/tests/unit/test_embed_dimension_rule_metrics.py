# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The metric index and its embedder follow the one vector-dimension rule, case by case."""

from __future__ import annotations

import importlib

import pytest
from coa_common.vector_store import index_dimensions
from coa_llm_testing import DIMENSION_CASE_IDS, DIMENSION_CASES, DIMENSION_INVALID, check_dimension, set_dimension_env
from coa_metrics import opensearch_client

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _restore_module(monkeypatch):
    yield
    monkeypatch.undo()
    importlib.reload(opensearch_client)  # back to the suite's environment


@pytest.mark.parametrize(("env", "expected"), DIMENSION_CASES, ids=DIMENSION_CASE_IDS)
def test_module_dimension_and_embedder(monkeypatch, env, expected):
    set_dimension_env(monkeypatch, env)
    # The module reads the dimension at import, as in the Lambda.
    check_dimension(lambda: importlib.reload(opensearch_client).OSS_DIMENSIONS, expected)
    if expected != DIMENSION_INVALID:
        assert opensearch_client._make_embedder().dimensions == expected == index_dimensions()
