# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""Unit tests for the shared EMF metrics emitter."""

from __future__ import annotations

import json

import pytest
import structlog.testing
from coa_common import metrics
from coa_common.metrics import METRIC_NAMESPACE_PREFIX_ENV, emit_metric, metric_namespace

pytestmark = pytest.mark.unit


def test_emit_metric_writes_valid_emf(capsys):
    emit_metric("SemanticContext/Test", "RequestCount", 1, "Count", Reason="ok")
    doc = json.loads(capsys.readouterr().out.strip())

    assert doc["RequestCount"] == 1
    assert doc["Reason"] == "ok"
    meta = doc["_aws"]["CloudWatchMetrics"][0]
    assert meta["Namespace"] == "SemanticContext/Test"
    assert meta["Metrics"][0] == {"Name": "RequestCount", "Unit": "Count"}
    assert meta["Dimensions"] == [["Reason"]]


def test_emit_metric_without_dimensions(capsys):
    emit_metric("SemanticContext/Test", "ErrorCount", 0, "Count")
    doc = json.loads(capsys.readouterr().out.strip())

    assert doc["ErrorCount"] == 0
    assert doc["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [[]]


def test_emit_metric_drops_none_dimensions(capsys):
    emit_metric("SemanticContext/Test", "DenyCount", 1, "Count", Action=None)
    doc = json.loads(capsys.readouterr().out.strip())

    assert "Action" not in doc
    assert doc["_aws"]["CloudWatchMetrics"][0]["Dimensions"] == [[]]


def test_emit_metric_swallows_serialization_errors(capsys):
    # An unserializable value must not raise — metrics emission is best-effort
    # and must never break the caller's request handling.
    emit_metric("SemanticContext/Test", "BadMetric", object(), "Count")  # type: ignore[arg-type]
    assert capsys.readouterr().out == ""


# ── the deployment's namespace ──────────────────────────────────────


@pytest.fixture
def fresh_missing_log(monkeypatch):
    """Forget which components already logged a missing prefix."""
    monkeypatch.setattr(metrics, "_missing_logged", set())


def test_metric_namespace_is_the_deployments_prefix_and_the_component(monkeypatch):
    assert METRIC_NAMESPACE_PREFIX_ENV == "COA_METRIC_NAMESPACE_PREFIX"
    monkeypatch.setenv("COA_METRIC_NAMESPACE_PREFIX", "coa3-v3")
    assert metric_namespace("Ontology") == "coa3-v3/Ontology"
    assert metric_namespace("Embeddings") == "coa3-v3/Embeddings"
    # Read on every call, not at import: two deployments, two namespaces.
    monkeypatch.setenv("COA_METRIC_NAMESPACE_PREFIX", "coa-dev")
    assert metric_namespace("Ontology") == "coa-dev/Ontology"


@pytest.mark.parametrize("value", [None, "", "   "])
def test_metric_namespace_without_a_prefix_is_none_never_a_shared_namespace(monkeypatch, fresh_missing_log, value):
    if value is None:
        monkeypatch.delenv("COA_METRIC_NAMESPACE_PREFIX", raising=False)
    else:
        monkeypatch.setenv("COA_METRIC_NAMESPACE_PREFIX", value)
    with structlog.testing.capture_logs() as logs:
        assert metric_namespace("Ontology") is None
    assert logs == [
        {
            "event": "metric_namespace_prefix_missing",
            "log_level": "error",
            "component": "Ontology",
            "variable": "COA_METRIC_NAMESPACE_PREFIX",
            "effect": "metrics of this component are not published by this process",
        }
    ]


def test_missing_prefix_is_logged_once_per_component(monkeypatch, fresh_missing_log):
    monkeypatch.delenv("COA_METRIC_NAMESPACE_PREFIX", raising=False)
    with structlog.testing.capture_logs() as logs:
        for _ in range(3):
            assert metric_namespace("Ontology") is None
        assert metric_namespace("Sources") is None
    assert [(entry["event"], entry["component"]) for entry in logs] == [
        ("metric_namespace_prefix_missing", "Ontology"),
        ("metric_namespace_prefix_missing", "Sources"),
    ]


def test_metric_namespace_does_not_raise_when_logging_fails(monkeypatch, fresh_missing_log):
    """It sits on paths that must not fail (an embedding, an induction job)."""
    monkeypatch.delenv("COA_METRIC_NAMESPACE_PREFIX", raising=False)

    class _BrokenLogger:
        def error(self, *args, **kwargs):
            raise OSError("stdout is closed")

    monkeypatch.setattr(metrics, "logger", _BrokenLogger())
    assert metric_namespace("Ontology") is None


def test_emit_metric_publishes_nothing_without_a_namespace(capsys):
    emit_metric(None, "RequestCount", 1, "Count", Reason="ok")
    assert capsys.readouterr().out == ""
