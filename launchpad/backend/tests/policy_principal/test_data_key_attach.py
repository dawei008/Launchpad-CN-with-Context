"""The data service's key in the attach step, its check and the one command that forgets it
(contract amendment 20; ``coa_gateway_identity.attach`` / ``verify`` / ``forget_data_key``,
``scripts/attach_policy_interceptor.py``).

Driven over the seams of ``test_coa_interceptor_attach.py``: the real attach step against a
control plane with the service's replace semantics, the CAS S3 and the hub's ledger. The key
service is ``Kms`` — what the hub asks of it is one ``Encrypt``.
"""

# ruff: noqa: F811 — fixtures imported by name are test parameters below
from __future__ import annotations

import json

import pytest
from botocore.exceptions import ClientError
from sqlalchemy import select

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.models.policy import PolicyChange
from app.services import coa_data_seal, coa_gateway_identity, coa_seal, policy_gateway_state
from tests.graph.test_graph_policy_principal import (  # noqa: F401 — fixtures by name
    GW_A,
    cas,
    compiler,
    engine,
    engines,
    gateway,
    kms,
    s3,
    seams,
)
from tests.policy_principal.test_coa_interceptor_attach import (  # noqa: F401
    RUNTIME_ARN,
    _ledger_attached,
    _script,
    _seal_objects,
    whole,
)

WS = DEFAULT_WORKSPACE_ID
KEY = "arn:aws-cn:kms:cn-northwest-1:111122223333:key/11111111-2222-4333-8444-555555555555"
OTHER_KEY = "arn:aws-cn:kms:cn-northwest-1:111122223333:key/99999999-2222-4333-8444-555555555555"
MARK = "do-not-log-this-text"


class Kms:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.fail: Exception | None = None
        self.answers_as: str | None = None

    def encrypt(self, **request):
        self.requests.append(request)
        if self.fail is not None:
            raise self.fail
        return {"KeyId": self.answers_as or request["KeyId"], "CiphertextBlob": bytes(300)}


@pytest.fixture
def key_service(monkeypatch) -> Kms:
    fake = Kms()
    monkeypatch.setattr(coa_data_seal, "_kms", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def _fresh_seal_cache():
    coa_seal.reset_cache()
    yield
    coa_seal.reset_cache()


def _attach(*, apply: bool, data_key: str | None = None, lines: list[str] | None = None) -> dict:
    with SessionLocal() as db:
        return coa_gateway_identity.attach(
            db, WS, GW_A, apply=apply, operator="test", data_key=data_key,
            log=(lines if lines is not None else []).append)


def _recorded() -> str | None:
    with SessionLocal() as db:
        return policy_gateway_state.data_key(db, GW_A)


def _sealing_key() -> str | None:
    """The data-service key the hub would encrypt under for this workspace's gateway now."""
    from app.services.workspace import context_for_workspace

    seal = coa_seal.for_workspace(context_for_workspace(WS))
    return seal.data_key if seal is not None else None


def _journal() -> list[tuple[str, dict | None, dict | None]]:
    with SessionLocal() as db:
        rows = db.execute(select(PolicyChange).where(
            PolicyChange.operation.like("coa.data_key.%")).order_by(PolicyChange.created_at)).scalars()
        return [(row.operation, row.before, row.after) for row in rows]


def _untouched(seams, before: dict) -> bool:
    return (seams["control"].updates == [] and seams["cas"].objects == before
            and not _ledger_attached() and _recorded() is None)


# ── the attach step ────────────────────────────────────────────────────────────


def test_the_key_is_probed_first_and_recorded_before_the_gateway_reads_attached(
        seams, key_service, monkeypatch):
    control = seams["control"]
    order: list[str] = []
    probe = coa_data_seal.probe
    monkeypatch.setattr(coa_data_seal, "probe",
                        lambda key, **kw: (order.append("probe"), probe(key, **kw))[1])
    update = control.update_gateway

    def recording_update(**payload):
        order.append("update-gateway")
        # the key is in the ledger while the gateway does not read "attached" yet: the first
        # token the hub seals for this gateway is already encrypted for the data service
        assert _recorded() == KEY and not _ledger_attached()
        return update(**payload)

    monkeypatch.setattr(control, "update_gateway", recording_update)
    lines: list[str] = []
    report = _attach(apply=True, data_key=KEY, lines=lines)
    assert order == ["probe", "update-gateway"]
    assert _ledger_attached() and _recorded() == KEY and _sealing_key() == KEY
    assert report["data_key"] == {"recorded": "…555555555555", "given": "…555555555555",
                                  "probe": "ok"}
    said = "\n".join(lines)
    assert "the data service's key …555555555555 recorded" in said
    assert "encrypted for the data service from now on" in said
    # the key is named by its tail in what the step prints; the ARN is in the journal
    assert KEY not in said + json.dumps(report, default=str)
    assert _journal() == [("coa.data_key.recorded",
                           {"gateway_id": GW_A, "data_key_arn": None},
                           {"gateway_id": GW_A, "data_key_arn": KEY})]
    (request,) = key_service.requests
    assert request["KeyId"] == KEY and request["EncryptionContext"]["lp:exp"] == "0"


def test_a_dry_run_probes_and_records_nothing(seams, key_service):
    before = dict(seams["cas"].objects)
    report = _attach(apply=False, data_key=KEY)
    assert report["data_key"] == {"recorded": None, "given": "…555555555555", "probe": "ok"}
    assert "record the data service's key" in report["would"]
    assert len(key_service.requests) == 1
    assert _untouched(seams, before) and _journal() == []


def test_without_the_option_nothing_is_probed_and_nothing_recorded(seams, key_service):
    report = _attach(apply=True)
    assert report["data_key"] == {"recorded": None, "given": None, "probe": None}
    assert key_service.requests == [] and _recorded() is None and _sealing_key() is None
    assert _journal() == []


def test_attaching_again_without_the_option_keeps_the_key(seams, key_service):
    """An operator who repeats the step and leaves the option out does not take the gateway
    back to sealing the clear token — and the recorded key is probed all the same."""
    _attach(apply=True, data_key=KEY)
    lines: list[str] = []
    report = _attach(apply=True, lines=lines)
    assert _recorded() == KEY and _sealing_key() == KEY
    assert report["data_key"] == {"recorded": "…555555555555", "given": None, "probe": "ok"}
    assert len(key_service.requests) == 2 and len(_journal()) == 1
    assert not [line for line in lines if "the data service's key" in line]


def test_another_key_replaces_the_recorded_one_and_the_journal_says_so(seams, key_service):
    _attach(apply=True, data_key=KEY)
    lines: list[str] = []
    _attach(apply=True, data_key=OTHER_KEY, lines=lines)
    assert _recorded() == OTHER_KEY
    assert "recorded (it was …555555555555)" in "\n".join(lines)
    assert [entry[0] for entry in _journal()] == ["coa.data_key.recorded"] * 2
    assert _journal()[-1][2] == {"gateway_id": GW_A, "data_key_arn": OTHER_KEY}


@pytest.mark.parametrize(("key", "why"), [
    ("alias/launchpad-coa-user-token-t1", "not the ARN of a KMS key"),
    ("11111111-2222-4333-8444-555555555555", "not the ARN of a KMS key"),
    (KEY.replace("cn-northwest-1", "cn-north-1"), "another region"),
    (KEY.replace("111122223333", "444455556666"), "another account"),
    (KEY.replace("aws-cn", "aws"), "another partition"),
])
def test_what_is_not_this_environments_key_arn_stops_the_step_before_anything(
        seams, key_service, key, why):
    """An alias can be pointed at another key; a key of another account is not the data
    service's. Neither is probed, and nothing of the step is done."""
    before = dict(seams["cas"].objects)
    for apply in (False, True):
        with pytest.raises(AppError) as refused:
            _attach(apply=apply, data_key=key)
        assert refused.value.code == coa_gateway_identity.CODE_NOT_READY
        assert why in refused.value.message and "changed nothing" in refused.value.message
    assert key_service.requests == [] and _untouched(seams, before)


@pytest.mark.parametrize("failure", [
    ClientError({"Error": {"Code": "AccessDeniedException", "Message": MARK}}, "Encrypt"),
    ClientError({"Error": {"Code": "DisabledException", "Message": MARK}}, "Encrypt"),
    ClientError({"Error": {"Code": "NotFoundException", "Message": MARK}}, "Encrypt"),
    RuntimeError(MARK),
], ids=["denied", "disabled", "not-found", "unreachable"])
def test_a_key_this_host_cannot_encrypt_under_stops_the_step_before_anything(
        seams, key_service, failure):
    key_service.fail = failure
    before = dict(seams["cas"].objects)
    for apply in (False, True):
        with pytest.raises(AppError) as refused:
            _attach(apply=apply, data_key=KEY)
        assert "(data_key_unavailable)" in refused.value.message
        assert MARK not in refused.value.message and KEY not in refused.value.message
    assert _untouched(seams, before)


def test_an_answer_for_another_key_stops_the_step(seams, key_service):
    key_service.answers_as = OTHER_KEY
    before = dict(seams["cas"].objects)
    with pytest.raises(AppError) as refused:
        _attach(apply=True, data_key=KEY)
    assert "(data_key_mismatch)" in refused.value.message and _untouched(seams, before)


def test_a_recorded_key_that_stopped_answering_stops_attaching_again(seams, key_service):
    """The gateway stays as it is — attached, the key recorded — and the step says why it
    did nothing: it never goes on without the key."""
    _attach(apply=True, data_key=KEY)
    updates = len(seams["control"].updates)
    key_service.fail = RuntimeError(MARK)
    with pytest.raises(AppError):
        _attach(apply=True)
    assert len(seams["control"].updates) == updates
    assert _ledger_attached() and _recorded() == KEY


# ── forgetting it ──────────────────────────────────────────────────────────────


def _forget(*, apply: bool, lines: list[str] | None = None, **options) -> dict:
    with SessionLocal() as db:
        return coa_gateway_identity.forget_data_key(
            db, WS, GW_A, apply=apply, operator="test",
            log=(lines if lines is not None else []).append, **options)


def test_forgetting_is_a_command_of_its_own_with_a_dry_run_and_a_journal_line(
        seams, key_service):
    _attach(apply=True, data_key=KEY)
    assert _forget(apply=False) == {
        "gateway_id": GW_A, "apply": False, "others": [], "data_key": "…555555555555",
        "application_logs": {"state": "off", "taken_on_the_operators_word": False},
        "action": "would_forget"}
    assert _recorded() == KEY
    lines: list[str] = []
    assert _forget(apply=True, lines=lines)["action"] == "forgotten"
    assert _recorded() is None and _sealing_key() is None and _ledger_attached()
    assert "FORGOTTEN" in lines[0] and "reaches the data service in the clear" in lines[0]
    assert _journal()[-1] == ("coa.data_key.forgotten",
                              {"gateway_id": GW_A, "data_key_arn": KEY},
                              {"gateway_id": GW_A, "data_key_arn": None})
    # nothing to forget is said, not journalled; attaching again does not bring it back
    assert _forget(apply=True)["action"] == "none" and len(_journal()) == 2
    _attach(apply=True)
    assert _recorded() is None


def test_detaching_and_attaching_do_not_forget(seams, key_service):
    _attach(apply=True, data_key=KEY)
    with SessionLocal() as db:
        policy_gateway_state.record_detach(db, GW_A)
    assert _sealing_key() is None and _recorded() == KEY  # nothing is sealed while detached
    _attach(apply=True)
    assert _sealing_key() == KEY


# ── the check ──────────────────────────────────────────────────────────────────


def _verify(**kwargs) -> dict:
    with SessionLocal() as db:
        return coa_gateway_identity.verify(db, WS, GW_A, runtime_arn=RUNTIME_ARN, **kwargs)


def test_a_gateway_without_a_key_is_whole_as_before_and_says_it_is_not_sealed_for_the_service(
        whole, key_service):
    report = _verify()
    assert report["ok"] is True and report["problems"] == []
    assert report["data_token"] == {"key": None, "sealed_for_data_service": False,
                                    "probe": None}
    (line,) = report["unsealed"]
    assert "reaches the data service in the clear" in line and "--coa-user-token-key" in line
    assert key_service.requests == []


def test_an_installations_and_an_upgrades_check_requires_the_key(whole, key_service):
    report = _verify(require_data_key=True)
    assert report["ok"] is False and report["unsealed"] == []
    assert any("no key of the data service is recorded" in p for p in report["problems"])


@pytest.mark.parametrize("required", [False, True])
def test_a_gateway_without_the_key_is_a_finding_where_the_environment_has_one(
        whole, key_service, required):
    """Another row of the ledger holds a key (a gateway that was replaced): this environment
    encrypts for the data service, so the hub seals nothing for a gateway without one — and
    the check says so whether or not it was told to require the key."""
    with SessionLocal() as db:
        policy_gateway_state.record_data_key(db, "gw-replaced-0001", KEY)
    report = _verify(require_data_key=required)
    assert report["ok"] is False and report["unsealed"] == []
    assert report["data_token"] == {"key": None, "sealed_for_data_service": False,
                                    "probe": None, "required": True}
    (problem,) = [p for p in report["problems"] if "data service" in p]
    assert "gw-replaced-0001" in problem and "seal_unavailable" in problem
    assert "--coa-user-token-key" in problem and KEY not in problem
    assert key_service.requests == []
    # recorded for this gateway too, the check is whole again
    _attach(apply=True, data_key=KEY)
    assert _verify(require_data_key=required)["ok"] is True


def test_the_check_compares_the_recorded_key_with_the_one_it_is_given(whole, key_service):
    """The deployment tool reads the key's ARN from the parameter the data service's stack
    writes and hands it to the check: the ledger must hold exactly that key. A gateway that
    encrypts under another key reads no data (the data service names its own), and the check
    says so before anybody asks a question."""
    _attach(apply=True, data_key=KEY)
    same = _verify(expected_data_key=KEY)
    assert same["ok"] is True and same["data_token"]["matches_given"] is True
    other = _verify(expected_data_key=OTHER_KEY)
    assert other["ok"] is False and other["data_token"]["matches_given"] is False
    (problem,) = other["problems"]
    assert "…555555555555" in problem and "…" + OTHER_KEY[-12:] in problem
    assert KEY not in problem and OTHER_KEY not in problem and "--coa-user-token-key" in problem
    # not given: nothing is compared
    assert "matches_given" not in _verify()["data_token"]


def test_a_key_given_to_the_check_makes_a_missing_key_a_finding(whole, key_service):
    report = _verify(expected_data_key=KEY)
    assert report["ok"] is False and report["unsealed"] == []
    assert report["data_token"]["matches_given"] is False
    assert any("no key of the data service is recorded" in p for p in report["problems"])


def test_what_is_not_a_key_arn_is_not_compared(whole, key_service):
    with pytest.raises(AppError) as refused:
        _verify(expected_data_key="alias/launchpad-coa-user-token-t1")
    assert refused.value.code == coa_gateway_identity.CODE_NOT_READY


def test_the_check_probes_the_recorded_key(whole, key_service):
    _attach(apply=True, data_key=KEY)
    asked = len(key_service.requests)
    for required in (False, True):
        report = _verify(require_data_key=required)
        assert report["ok"] is True and report["unsealed"] == []
        assert report["data_token"] == {"key": "…555555555555",
                                        "sealed_for_data_service": True, "probe": "ok"}
    assert len(key_service.requests) == asked + 2
    assert KEY not in json.dumps(report, default=str)


def test_a_recorded_key_that_does_not_answer_is_a_finding_either_way(whole, key_service):
    _attach(apply=True, data_key=KEY)
    key_service.fail = ClientError(
        {"Error": {"Code": "DisabledException", "Message": MARK}}, "Encrypt")
    for required in (False, True):
        report = _verify(require_data_key=required)
        assert report["ok"] is False and report["data_token"]["probe"] == "data_key_unavailable"
        (problem,) = report["problems"]
        assert "cannot encrypt a person's token under the data service's key" in problem
        assert "seal_unavailable" in problem and MARK not in problem


def test_the_console_is_told_whether_the_token_is_sealed_for_the_data_service(
        whole, key_service):
    with SessionLocal() as db:
        assert coa_gateway_identity.status(db, GW_A)["sealed_for_data_service"] is False
    _attach(apply=True, data_key=KEY)
    with SessionLocal() as db:
        assert coa_gateway_identity.status(db, GW_A)["sealed_for_data_service"] is True
        policy_gateway_state.record_detach(db, GW_A)
        assert coa_gateway_identity.status(db, GW_A)["sealed_for_data_service"] is False


# ── the command ────────────────────────────────────────────────────────────────


def test_the_command_says_not_sealed_and_exits_0_or_1_by_what_was_asked(
        whole, key_service, capsys):
    mod = _script()
    assert mod._verify(GW_A, RUNTIME_ARN) == 0
    err = capsys.readouterr().err
    assert "NOT SEALED FOR THE DATA SERVICE: no key of the data service" in err
    assert "NOT WHOLE" not in err
    assert mod._verify(GW_A, RUNTIME_ARN, require_data_key=True) == 1
    assert "NOT WHOLE: no key of the data service is recorded" in capsys.readouterr().err
    _attach(apply=True, data_key=KEY)
    assert mod._verify(GW_A, RUNTIME_ARN, require_data_key=True) == 0
    assert capsys.readouterr().err == ""


def test_the_command_hands_a_given_key_to_the_check(whole, key_service, capsys):
    mod = _script()
    _attach(apply=True, data_key=KEY)
    assert mod._verify(GW_A, RUNTIME_ARN, require_data_key=True, expected_data_key=KEY) == 0
    assert capsys.readouterr().err == ""
    assert mod._verify(GW_A, RUNTIME_ARN, require_data_key=True, expected_data_key=OTHER_KEY) == 1
    assert "NOT WHOLE: the key recorded for this gateway" in capsys.readouterr().err


def test_the_command_forgets_only_when_told_to_apply(whole, key_service, capsys):
    mod = _script()
    _attach(apply=True, data_key=KEY)
    assert mod._forget_data_key(GW_A, apply=False) == 0
    assert json.loads(capsys.readouterr().out)["action"] == "would_forget" and _recorded() == KEY
    assert mod._forget_data_key(GW_A, apply=True) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["action"] == "forgotten" and "FORGOTTEN" in captured.err
    assert _recorded() is None


@pytest.mark.parametrize("argv", [
    ["--coa-user-token-key", ""],
    ["--coa-user-token-key", "  "],
    ["--coa-user-token-key", KEY, "--detach"],
    ["--coa-user-token-key", KEY, "--forget-data-key"],
    ["--require-data-key"],
    ["--require-data-key", "--apply"],
    ["--forget-data-key", "--detach"],
    ["--forget-data-key", "--verify"],
])
def test_the_command_refuses_options_that_do_not_go_together(argv, capsys, monkeypatch):
    """Before it reads the gateway: an empty key must not silently mean "record none"."""
    mod = _script()
    monkeypatch.setattr(mod, "control_client", lambda *_a, **_k: pytest.fail("AWS was asked"))
    assert mod.main(argv) == 2
    assert capsys.readouterr().err.startswith("refused: ")
