"""Three places around the data service's key that the other tests left unheld.

1. Forgetting the key is refused under delivered logs also when only ANOTHER row of the ledger
   holds the key (an environment whose gateway was replaced).
2. The command line hands ``--coa-user-token-key`` to the check: the line of ``main`` between the
   host script and ``_verify``.
3. A workspace other than the hub's gets no engine attach on its own gateway BECAUSE it has no
   interceptor function — through the real derivation of the gateway's facts, not through
   hand-made facts (which another check refuses under the same code).
"""

# ruff: noqa: F811 — fixtures imported by name are test parameters below
from __future__ import annotations

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.models.ledger import Workspace
from app.services import policy_engines, policy_gateway_state
from tests.graph.test_graph_policy_principal import (  # noqa: F401 — fixtures by name
    GW_A,
    LAMBDA,
    cas,
    compiler,
    engine,
    engines,
    gateway,
    kms,
    s3,
    seams,
)
from tests.policy_principal.test_coa_interceptor_attach import _script
from tests.policy_principal.test_data_key_attach import (  # noqa: F401
    KEY,
    _attach,
    _forget,
    _fresh_seal_cache,
    key_service,
)
from tests.policy_principal.test_gateway_application_logs import Logs, delivered, logs  # noqa: F401

REPLACED = "gw-replaced-0001"


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_forgetting_is_refused_under_delivered_logs_also_when_only_another_row_holds_the_key(
        seams, logs, key_service, apply):
    logs(Logs())
    _attach(apply=True)  # attached, no key of its own
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, REPLACED, KEY)
    logs(delivered())
    with pytest.raises(AppError) as refused:
        _forget(apply=apply)
    assert "this step changed nothing" in refused.value.message
    with SessionLocal() as db:
        assert policy_gateway_state.gateways_with_data_key(db) == [REPLACED]


def test_the_command_line_hands_the_key_to_the_check(monkeypatch):
    mod = _script()
    seen: dict = {}
    monkeypatch.setattr(mod, "control_client", lambda *_a, **_k: object())
    monkeypatch.setattr(mod, "_gateway_id", lambda _control, _name: GW_A)
    monkeypatch.setattr(
        mod, "_verify",
        lambda gateway_id, runtime_arn, **kwargs: seen.update(kwargs, gateway_id=gateway_id) or 0)
    assert mod.main(["--function-arn", LAMBDA, "--verify", "--require-data-key",
                     "--coa-user-token-key", KEY]) == 0
    assert seen == {"gateway_id": GW_A, "expected_data_key": KEY, "require_data_key": True}
    seen.clear()
    assert mod.main(["--function-arn", LAMBDA, "--verify"]) == 0
    assert seen == {"gateway_id": GW_A, "expected_data_key": None, "require_data_key": False}


def test_a_workspace_other_than_the_hubs_gets_no_engine_attach_for_want_of_a_function(seams):
    with SessionLocal() as db:
        # (a workspace is one per account and region: another workspace is elsewhere)
        db.add(Workspace(
            id="ws-spoke", name="spoke", account_id="111122223333", region="cn-north-1",
            resources={"gateway_id": "gw-spoke-0001",
                       "gateway_url": "https://gw-spoke.example.test/mcp",
                       "artifacts_bucket": "launchpad-artifacts-spoke"}))
        db.commit()
        hub = policy_engines.gateway_facts(db, GW_A, workspace_id="default")
        assert hub["interceptor_function_arn"]
        spoke = policy_engines.gateway_facts(db, "gw-spoke-0001", workspace_id="ws-spoke")
        assert spoke["interceptor_function_arn"] == "" and spoke["artifacts_bucket"]
        with pytest.raises(AppError) as refused:
            policy_engines._default_interceptor_hook(db, spoke, True)
        assert refused.value.code == "gateway.policy_engine_not_ready"
        assert "function is not configured" in refused.value.message
        assert not policy_gateway_state.gateway_interceptor_attached(db, "gw-spoke-0001")
