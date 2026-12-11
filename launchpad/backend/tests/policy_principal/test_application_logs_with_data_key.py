"""No attaching, and a finding of the check, while AgentCore delivers the application logs of the
gateway or of the data service's runtime (coa-delegation.md §7) — and that holds just the same when
the token is encrypted for the data service (contract amendment 20). A key given or recorded relaxes
nothing: what a delivery records then is the envelope, the question and the answer, and the rule is
not this change's to loosen."""

# ruff: noqa: F811 — fixtures imported by name are test parameters below
from __future__ import annotations

import pytest

from app.core.errors import AppError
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
from tests.policy_principal.test_coa_interceptor_attach import RUNTIME_ARN, whole  # noqa: F401
from tests.policy_principal.test_data_key_attach import (  # noqa: F401
    KEY,
    _attach,
    _forget,
    _fresh_seal_cache,
    _journal,
    _ledger_attached,
    _recorded,
    _verify,
    key_service,
)
from tests.policy_principal.test_gateway_application_logs import Logs, delivered, logs  # noqa: F401


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_attaching_with_the_data_services_key_is_refused_all_the_same_while_the_logs_are_delivered(
        seams, logs, key_service, apply):
    logs(delivered())
    before = dict(seams["cas"].objects)
    with pytest.raises(AppError) as refused:
        _attach(apply=apply, data_key=KEY)
    assert refused.value.code == "gateway.coa_interceptor_not_ready"
    assert "this step changed nothing" in refused.value.message
    # refused before the key is even probed: KMS is asked nothing, nothing is recorded or attached
    assert key_service.requests == [] and _recorded() is None and not _ledger_attached()
    assert seams["control"].updates == [] and seams["cas"].objects == before


def test_a_gateway_that_seals_for_the_data_service_is_refused_again_once_its_logs_are_delivered(
        seams, logs, key_service):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    assert _recorded() == KEY and _ledger_attached()
    logs(delivered())
    with pytest.raises(AppError) as refused:
        _attach(apply=True)
    assert "this step changed nothing" in refused.value.message


@pytest.mark.parametrize("required", [False, True])
def test_the_check_finds_the_delivery_on_a_gateway_that_seals_for_the_data_service(
        whole, logs, key_service, required):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    assert _verify(require_data_key=required)["ok"] is True
    for client in (delivered(), delivered(to=RUNTIME_ARN)):
        logs(client)
        report = _verify(require_data_key=required)
        assert report["ok"] is False and report["application_logs"]["state"] == "on"
        assert any("the asking person's data token" in problem for problem in report["problems"])
        assert report["data_token"]["sealed_for_data_service"] is True


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_forgetting_the_key_is_refused_while_the_gateways_logs_are_delivered(
        seams, logs, key_service, apply):
    """Forgetting the key is the one command that puts the CLEAR token back on the way. Where
    AgentCore records the gateway's requests it would be recorded again — so the command is
    refused there exactly as attaching is, in a dry run too."""
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    logs(delivered())
    with pytest.raises(AppError) as refused:
        _forget(apply=apply)
    assert refused.value.code == "gateway.coa_interceptor_not_ready"
    assert "this step changed nothing" in refused.value.message
    assert "clear" in refused.value.message and KEY not in refused.value.message
    assert _recorded() == KEY
    assert [entry[0] for entry in _journal()] == ["coa.data_key.recorded"]
    # the delivery removed, the same command goes through
    logs(Logs())
    assert _forget(apply=True)["action"] == "forgotten" and _recorded() is None


def test_forgetting_the_key_is_refused_while_the_data_services_runtime_logs_are_delivered(
        whole, logs, key_service):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    logs(delivered(to=RUNTIME_ARN))
    with pytest.raises(AppError) as refused:
        _forget(apply=True)
    assert refused.value.code == "gateway.coa_interceptor_not_ready" and _recorded() == KEY


def test_with_nothing_to_forget_the_command_says_so_whatever_is_delivered(seams, logs, key_service):
    """No key anywhere: nothing would change, so there is nothing to refuse."""
    logs(delivered())
    assert _forget(apply=True)["action"] == "none"
