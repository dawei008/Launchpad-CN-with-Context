"""A gateway without the data target is not a whole sealed path."""

from __future__ import annotations

from tests.graph.test_graph_policy_principal import (  # noqa: F401 — fixtures by name
    cas,
    compiler,
    engine,
    engines,
    gateway,
    kms,
    s3,
    seams,
)
from tests.policy_principal.test_coa_interceptor_attach import (  # noqa: F401 — fixtures, helpers
    RUNTIME_ARN,
    _fresh_seal_cache,
    _verify,
    whole,
)


def test_a_gateway_without_the_data_target_is_not_a_whole_sealed_path(
        whole, monkeypatch):  # noqa: F811
    monkeypatch.setattr(whole["control"], "list_gateway_targets", lambda **_kw: {"items": [
        {"name": "hr-database", "targetId": "t-hr"}]}, raising=False)

    report = _verify(RUNTIME_ARN)  # the deployment tool names the runtime: a target is expected

    assert report["data_target"]["present"] is False
    assert report["ok"] is False, "no data target on the gateway, and the sealed path reads whole"
