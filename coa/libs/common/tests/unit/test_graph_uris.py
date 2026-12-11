# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Tests for coa_common.graph_uris: the one base metric-service and ontology-engine write graphs under."""

from __future__ import annotations

import pytest
from coa_common.graph_uris import DEFAULT_GRAPH_URI_BASE, graph_uri_base

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _no_graph_env(monkeypatch):
    monkeypatch.delenv("NDB_GRAPH_URI_BASE", raising=False)
    monkeypatch.delenv("NDB_GRAPH_URI", raising=False)


def test_unset_is_the_default_base():
    assert graph_uri_base() == DEFAULT_GRAPH_URI_BASE == "https://ontology-workbench.local"


def test_the_base_variable_wins_without_its_trailing_slash(monkeypatch):
    monkeypatch.setenv("NDB_GRAPH_URI_BASE", " https://wb.example/ ")
    monkeypatch.setenv("NDB_GRAPH_URI", "https://legacy.example/graph/catalog")
    assert graph_uri_base() == "https://wb.example"


@pytest.mark.parametrize(
    ("legacy", "base"),
    [
        ("https://legacy.example/graph/catalog", "https://legacy.example"),
        ("https://legacy.example/a/graph/b/graph/c", "https://legacy.example/a/graph/b"),
        ("https://legacy.example/plain/", "https://legacy.example/plain"),
    ],
)
def test_the_legacy_graph_uri_gives_its_base(monkeypatch, legacy, base):
    monkeypatch.setenv("NDB_GRAPH_URI", legacy)
    assert graph_uri_base() == base
