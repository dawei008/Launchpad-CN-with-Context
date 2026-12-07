"""The AWS account number is not a member's to read: not on the evaluation-plan page's
"creation result" line, not in the start-evaluation dialog, not inside a function / role
ARN under them. The judgement is the server's — the payload a member gets carries no
account number and no ARN; the resources keep their names. An administrator reads
everything."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation import cloud_names, evaluators_local
from app.evaluation.plan import assets, generation
from app.evaluation.plan.models import EvalAssetOperation
from app.main import create_app
from app.services import users as users_service
from tests import accounts
from tests.test_eval_plan_generation import (
    ACCOUNT,
    ADMIN_CREDS,
    ANSWER,
    BASE,
    REGION,
    StubModel,
    _agent,
    _ready_workspace,
)

PARTITION = "aws-cn"
FUNCTION = "launchpad-evalfn-hr-expected-tools"
FUNCTION_ARN = f"arn:{PARTITION}:lambda:{REGION}:{ACCOUNT}:function:{FUNCTION}"
ROLE_ARN = f"arn:{PARTITION}:iam::{ACCOUNT}:role/{FUNCTION}"
# what a plan with a code evaluator records on its operation (assets.py, code chain)
CODE_CHAIN = [
    {"key": "fn", "kind": "lambda_function", "name": FUNCTION, "status": "ready",
     "result": {"function_arn": FUNCTION_ARN, "version_arn": f"{FUNCTION_ARN}:1",
                "readback": {"Runtime": "python3.13", "Version": "1"}}},
    {"key": "role", "kind": "lambda_role", "name": FUNCTION, "status": "ready",
     "result": {"role_arn": ROLE_ARN}},
    {"key": "grant", "kind": "role_grant", "name": "launchpad-agent-execution-role",
     "status": "ready",
     "result": {"role_arn": f"arn:{PARTITION}:iam::{ACCOUNT}:role/launchpad-agent-execution-role",
                "policy_name": "launchpad-evalfn-invoke",
                "policy_document": {"Statement": [{"Effect": "Allow",
                                                   "Action": "lambda:InvokeFunction",
                                                   "Resource": [f"{FUNCTION_ARN}:1"]}]}}},
    {"key": "perm", "kind": "lambda_permission", "name": FUNCTION, "status": "failed",
     "error": f"AccessDenied: not authorized on resource {FUNCTION_ARN}:1 in {ACCOUNT}",
     "result": {"principal": "bedrock-agentcore.amazonaws.com",  # cn-lint: allow
                "source_account": ACCOUNT, "qualifier": "1"}},
]


@pytest.fixture
def world(monkeypatch, tmp_path):
    """An administrator, the member who generated a plan and created its assets (ada) and
    another member (bob); the plan's operation carries a code evaluator's resources."""
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN_CREDS["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN_CREDS["password"])
    get_settings.cache_clear()
    monkeypatch.setattr(generation, "MODEL_CALL", StubModel(ANSWER))
    monkeypatch.setattr(generation, "start_async", lambda source_id: generation.run(source_id))
    monkeypatch.setattr(assets, "LOCK_DIR", tmp_path / "locks")
    monkeypatch.setattr(assets, "start_async", lambda op_id, **kw: None)
    application = create_app()
    _ready_workspace()

    def member(client, name) -> str:
        accounts.first_sign_in(name, f"{name}@acme-corp.com")
        db = SessionLocal()
        try:
            user = users_service.find_by_username(db, name)
            user.status = users_service.STATUS_ACTIVE
            user.permissions = {"eval.run": True}
            user.expires_at = datetime.now(UTC) + timedelta(days=7)
            users_service.set_workspace_grants(db, user, [DEFAULT_WORKSPACE_ID])
            db.commit()
            user_id = user.id
        finally:
            db.close()
        accounts.sign_in(client, name, f"{name}@acme-corp.com")
        return user_id

    with (
        TestClient(application, client=("127.0.0.1", 4321)) as admin,
        TestClient(application, client=("127.0.0.1", 4321)) as ada,
        TestClient(application, client=("127.0.0.1", 4321)) as bob,
    ):
        assert admin.post("/api/auth/login", json=ADMIN_CREDS).status_code == 200
        ada_id = member(ada, "ada")
        member(bob, "bob")
        agent_id = _agent(created_by=ada_id)
        res = ada.post(BASE, json={"agent_id": agent_id, "language": "zh"})
        assert res.status_code == 202, res.text
        sid = res.json()["source"]["id"]
        content = ada.get(f"{BASE}/{sid}/plan").json()["plans"][0]["content"]
        for scenario in content["scenarios"]:
            scenario["review_required"] = False
        plan = ada.put(f"{BASE}/{sid}/plan", json={"content": content}).json()["plan"]
        res = ada.post(f"{BASE}/{sid}/plan/materialize", json={
            "plan_revision": plan["revision"], "plan_hash": plan["content_hash"],
            "acknowledge_disclosure": True})
        assert res.status_code == 202, res.text
        op_id = res.json()["operation"]["id"]
        db = SessionLocal()
        try:
            op = db.get(EvalAssetOperation, op_id)
            op.resources = [*(op.resources or []), *CODE_CHAIN]
            op.status = "partial"
            op.error = f"lambda_permission: AccessDenied on {FUNCTION_ARN}:1"
            db.commit()
        finally:
            db.close()
        yield {"admin": admin, "ada": ada, "bob": bob, "sid": sid, "op_id": op_id,
               "ada_id": ada_id}
    get_settings.cache_clear()


def _reads(client, world) -> list[str]:
    """Every answer that carries the operation, as text."""
    sid, op_id = world["sid"], world["op_id"]
    out = []
    for path in (f"{BASE}/{sid}/plan", f"{BASE}/{sid}/plan/operations/{op_id}"):
        res = client.get(path)
        assert res.status_code == 200, res.text
        out.append(res.text)
    return out


def test_the_plans_owner_reads_no_account_number_and_no_arn(world):
    for text in _reads(world["ada"], world):
        assert ACCOUNT not in text
        assert "arn:" not in text
        # the resources are still told apart: by name
        assert f"function:{FUNCTION}:1" in text and f"role/{FUNCTION}" in text
    operation = world["ada"].get(
        f"{BASE}/{world['sid']}/plan/operations/{world['op_id']}").json()["operation"]
    assert operation["account_id"] is None and operation["pinned"] == {}
    assert operation["region"] == REGION and operation["approved_by"] == "ada"
    by_key = {r["key"]: r for r in operation["resources"]}
    assert "source_account" not in by_key["perm"]["result"]
    assert by_key["perm"]["error"] == (
        f"AccessDenied: not authorized on resource function:{FUNCTION}:1 in {cloud_names.MASK}")
    assert by_key["grant"]["result"]["policy_document"]["Statement"][0]["Resource"] == [
        f"function:{FUNCTION}:1"]
    assert operation["error"] == f"lambda_permission: AccessDenied on function:{FUNCTION}:1"


def test_the_writes_answer_the_owner_the_same_way(world, monkeypatch):
    sid, op_id = world["sid"], world["op_id"]
    monkeypatch.setattr(assets, "retry_operation", lambda db, op: False)
    res = world["ada"].post(f"{BASE}/{sid}/plan/operations/{op_id}/retry")
    assert res.status_code == 200, res.text
    assert ACCOUNT not in res.text and "arn:" not in res.text
    res = world["ada"].post(f"{BASE}/{sid}/plan/prepare")
    assert res.status_code == 201, res.text
    assert ACCOUNT not in res.text and "arn:" not in res.text


def test_an_administrator_reads_the_account_and_the_arns(world):
    for text in _reads(world["admin"], world):
        assert FUNCTION_ARN in text and ROLE_ARN in text
    operation = world["admin"].get(
        f"{BASE}/{world['sid']}/plan/operations/{world['op_id']}").json()["operation"]
    assert operation["account_id"] == ACCOUNT
    assert operation["pinned"]["account_id"] == ACCOUNT


def test_another_member_still_gets_the_plans_not_found(world):
    res = world["bob"].get(f"{BASE}/{world['sid']}/plan")
    assert res.status_code == 404 and ACCOUNT not in res.text


def test_a_code_evaluators_function_is_an_arn_for_its_creator_and_a_name_for_others(world):
    db = SessionLocal()
    try:
        from app.services import creators

        row = evaluators_local.create_code(
            db, DEFAULT_WORKSPACE_ID, name="tool_rule", lambda_arn=f"{FUNCTION_ARN}:1",
            lambda_timeout_s=30, level="SESSION", description="",
            creator=creators.Creator(world["ada_id"], "ada"))
        evaluator_id = row.id
    finally:
        db.close()
    path = f"/api/eval/evaluators/{evaluator_id}"
    # somebody who can only look at it: the function by name
    other = world["bob"].get(path)
    assert other.status_code == 200, other.text
    assert ACCOUNT not in other.text and "arn:" not in other.text
    assert other.json()["lambda_arn"] == f"function:{FUNCTION}:1"
    # whoever may edit it gets what the edit form sends back
    for client in (world["ada"], world["admin"]):
        assert client.get(path).json()["lambda_arn"] == f"{FUNCTION_ARN}:1"


@pytest.mark.parametrize("value, expected", [
    (f"{FUNCTION_ARN}:1", f"function:{FUNCTION}:1"),
    (ROLE_ARN, f"role/{FUNCTION}"),
    (f"two: {FUNCTION_ARN} and {ROLE_ARN}", f"two: function:{FUNCTION} and role/{FUNCTION}"),
    (f"bucket launchpad-artifacts-{ACCOUNT}-{REGION}", f"bucket launchpad-artifacts-…-{REGION}"),
    ("no cloud name here", "no cloud name here"),
    ({"a": [ROLE_ARN, 3, None], "source_account": ACCOUNT, "n": 12},
     {"a": [f"role/{FUNCTION}", 3, None], "n": 12}),
])
def test_the_member_view_of_a_value(value, expected):
    assert cloud_names.for_member(value, ACCOUNT) == expected
    assert ACCOUNT not in json.dumps(cloud_names.for_member(value, ACCOUNT))
