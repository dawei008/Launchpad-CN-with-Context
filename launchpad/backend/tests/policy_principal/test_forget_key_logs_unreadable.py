"""Forgetting the data service's key when the state of the application logs cannot be read.

Forgetting is the one command that puts the CLEAR token back on the way. A read that failed is
not "no delivery": the command is refused then as it is under a delivery that was read, and says
so — it used to go through without a word. An operator who has looked themselves (an urgent
way back must not hang on a missing ``logs:Describe*``) says so with a switch of the command;
the switch counts only where the state could not be read, never against a delivery that was.
"""

# ruff: noqa: F811 — fixtures imported by name are test parameters below
from __future__ import annotations

import pytest

from app.core.db import SessionLocal
from app.core.errors import AppError
from app.services import policy_gateway_state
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
    _journal,
    _recorded,
    key_service,
)
from tests.policy_principal.test_gateway_application_logs import (  # noqa: F401
    Logs,
    Refused,
    delivered,
    logs,
)

REPLACED = "gw-replaced-0001"
SWITCH = "--application-logs-checked"


def unreadable() -> Logs:
    return Logs(fail={"describe_delivery_sources": Refused()})


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_forgetting_is_refused_when_the_logs_state_cannot_be_read(
        seams, logs, key_service, apply):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    logs(unreadable())
    with pytest.raises(AppError) as refused:
        _forget(apply=apply)
    message = refused.value.message
    assert refused.value.code == "gateway.coa_interceptor_not_ready"
    assert "could NOT be confirmed (Refused: AccessDeniedException)" in message
    assert "this step changed nothing" in message and SWITCH in message
    assert KEY not in message
    assert _recorded() == KEY
    assert [entry[0] for entry in _journal()] == ["coa.data_key.recorded"]


def test_and_also_when_only_another_row_holds_the_key(seams, logs, key_service):
    logs(Logs())
    _attach(apply=True)  # attached, no key of its own
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, REPLACED, KEY)
    logs(unreadable())
    with pytest.raises(AppError) as refused:
        _forget(apply=True)
    assert SWITCH in refused.value.message
    with SessionLocal() as db:
        assert policy_gateway_state.gateways_with_data_key(db) == [REPLACED]


def test_an_operator_who_looked_says_so_and_it_is_on_the_record(seams, logs, key_service):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    logs(unreadable())
    planned = _forget(apply=False, logs_checked=True)
    assert planned["action"] == "would_forget" and _recorded() == KEY
    lines: list[str] = []
    done = _forget(apply=True, logs_checked=True, lines=lines)
    assert done["action"] == "forgotten" and _recorded() is None
    assert done["application_logs"] == {"state": "unknown", "taken_on_the_operators_word": True}
    said = " ".join(lines)
    assert "could NOT be confirmed" in said and "the operator says" in said
    operation, _before, after = _journal()[-1]
    assert operation == "coa.data_key.forgotten"
    assert after == {"gateway_id": GW_A, "data_key_arn": None,
                     "application_logs": "not confirmed; the operator says none is delivered"}


@pytest.mark.parametrize("apply", [False, True], ids=["dry-run", "apply"])
def test_the_switch_counts_for_nothing_against_a_delivery_that_was_read(
        seams, logs, key_service, apply):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    logs(delivered())
    with pytest.raises(AppError) as refused:
        _forget(apply=apply, logs_checked=True)
    assert "this step changed nothing" in refused.value.message
    assert SWITCH not in refused.value.message  # there is nothing the switch could do here
    assert _recorded() == KEY


def test_where_the_state_was_read_the_switch_leaves_no_mark(seams, logs, key_service):
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    done = _forget(apply=True, logs_checked=True)
    assert done["action"] == "forgotten"
    assert done["application_logs"] == {"state": "off", "taken_on_the_operators_word": False}
    assert _journal()[-1][2] == {"gateway_id": GW_A, "data_key_arn": None}


def test_with_nothing_to_forget_an_unreadable_state_refuses_nothing(seams, logs, key_service):
    logs(unreadable())
    report = _forget(apply=True)
    assert report["action"] == "none" and report["application_logs"] is None


# ── the command line ──────────────────────────────────────────────────────────────


def test_the_command_line_hands_the_switch_to_the_step(monkeypatch):
    mod = _script()
    seen: list[dict] = []
    monkeypatch.setattr(mod, "control_client", lambda *_a, **_k: object())
    monkeypatch.setattr(mod, "_gateway_id", lambda _control, _name: GW_A)
    monkeypatch.setattr(mod, "_forget_data_key",
                        lambda gateway_id, **kwargs: seen.append(kwargs) or 0)
    assert mod.main(["--function-arn", LAMBDA, "--forget-data-key", "--apply", SWITCH]) == 0
    assert mod.main(["--function-arn", LAMBDA, "--forget-data-key"]) == 0
    assert seen == [{"apply": True, "logs_checked": True},
                    {"apply": False, "logs_checked": False}]


@pytest.mark.parametrize("argv", [[SWITCH], [SWITCH, "--apply"], [SWITCH, "--verify"],
                                  [SWITCH, "--detach", "--apply"]])
def test_the_switch_goes_with_forgetting_and_nothing_else(argv, capsys, monkeypatch):
    mod = _script()
    monkeypatch.setattr(mod, "control_client", lambda *_a, **_k: pytest.fail("AWS was asked"))
    assert mod.main(argv) == 2
    assert capsys.readouterr().err.startswith("refused: ")


def test_the_command_prints_the_refusal_and_exits_1(seams, logs, key_service, capsys):
    mod = _script()
    logs(Logs())
    _attach(apply=True, data_key=KEY)
    logs(unreadable())
    assert mod._forget_data_key(GW_A, apply=True, logs_checked=False) == 1
    err = capsys.readouterr().err
    assert err.startswith("FAILED: gateway.coa_interceptor_not_ready") and SWITCH in err
    assert _recorded() == KEY
    assert mod._forget_data_key(GW_A, apply=True, logs_checked=True) == 0
    assert _recorded() is None
