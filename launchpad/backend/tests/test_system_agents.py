"""System-managed presets: server-owned identity, protected mutation paths,
idempotent admin install, durable repair and uninstall claims, no AWS on reads — all
hermetic (deploy launch stubbed, AWS client factory made to fail loudly wherever a read
path might reach for it).

The one preset of the catalogue is the evaluation worker: a template rendered into a bare
`zip_runtime` Runtime. Everything here runs against it; the worker's own template, IAM
and job protocol are in `test_eval_worker_template.py`.
"""

import json
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import app.routers.agents as agents_router
import app.routers.system_agents as system_router
from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.deployer import zip_runtime
from app.deployer.environment import runtime_environment
from app.deployer.pipeline import StageContext, create_deployment
from app.deployer.zip_runtime import STAGES
from app.main import create_app
from app.models.ledger import Agent, Deployment, Job, Workspace
from app.schemas.agent import AgentSpec
from app.services import agent_iam, aws_clients
from app.services import users as users_service
from app.system_agents import presets, service
from app.system_agents.presets import EVAL_WORKER as PRESET
from tests import accounts
from tests.conftest import settle_deploy_jobs
from tests.model_fixtures import GW_GLM as DEFAULT_MODEL_ID

from .conftest import ws_ctx

KEY = PRESET.key
INSTALL = f"/api/system-agents/{KEY}/install"
BUCKET = "launchpad-artifacts-test"
VER = PRESET.version  # the template version this build ships
READY_RESOURCES = {
    "artifacts_bucket": BUCKET,
    "execution_role_arn": "arn:aws-cn:iam::111122223333:role/launchpad-agent-execution-role",
    "memory_arn": ("arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:memory/"
                   "launchpad_memory-x"),
    "memory_id": "launchpad_memory-x",
}
RUNTIME_ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/arch-1"


def _rt_ctx(resources: dict | None = None, **fields):
    """``ws_ctx`` pinned to the CN region/partition this preset actually deploys to."""
    fields.setdefault("region", "cn-northwest-1")
    return ws_ctx(resources if resources is not None else READY_RESOURCES, **fields)


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_real_deploy(monkeypatch):
    launched: list[str] = []
    monkeypatch.setattr(agents_router, "start_deploy_async", lambda jid: launched.append(jid))
    monkeypatch.setattr(system_router, "start_deploy_async", lambda jid: launched.append(jid))
    yield launched


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Independent of the client-factory stubs: any socket connect is a failure, so a
    test that lost its stubs cannot quietly reach AWS (or anything else)."""
    import socket

    def refuse(self, *args, **kwargs):
        raise AssertionError(f"network connect attempted during a hermetic test: {args}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


@pytest.fixture(autouse=True)
def no_aws_clients(monkeypatch):
    """Any AWS client construction during these tests is a bug (reads must be
    ledger-only; refusals must happen before the teardown helper)."""

    def boom(*args, **kwargs):
        raise AssertionError(f"AWS client requested during a hermetic test: {args} {kwargs}")

    monkeypatch.setattr(aws_clients, "client", boom)
    monkeypatch.setattr(aws_clients, "get_session", boom)


def _mark_ready(workspace_id: str = DEFAULT_WORKSPACE_ID, resources: dict | None = None) -> None:
    db = SessionLocal()
    try:
        row = db.get(Workspace, workspace_id)
        row.bootstrap_status = "ready"
        row.resources = dict(resources or READY_RESOURCES)
        db.commit()
    finally:
        db.close()


def _set_status(agent_id: str, status: str, arn: str | None = None) -> None:
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        agent.status = status
        if arn:
            agent.arn = arn
            agent.resource_id = arn.rsplit("/", 1)[-1]
        db.commit()
    finally:
        db.close()


def _rows(**filters) -> list[Agent]:
    db = SessionLocal()
    try:
        q = db.query(Agent)
        for key, value in filters.items():
            q = q.filter(getattr(Agent, key) == value)
        return q.all()
    finally:
        db.close()


def _job_count() -> int:
    db = SessionLocal()
    try:
        return db.query(Job).count()
    finally:
        db.close()


def _status(client: TestClient, headers: dict | None = None) -> dict:
    res = client.get("/api/system-agents", headers=headers or {})
    assert res.status_code == 200, res.text
    presets_ = {p["key"]: p for p in res.json()["presets"]}
    return presets_[KEY]


# ---------------------------------------------------------------------------
# the preset itself: bundle, spec, IAM
# ---------------------------------------------------------------------------


def test_build_spec_is_server_owned_and_constrained():
    spec = presets.build_spec(PRESET)
    assert spec.name == PRESET.name and spec.method == "zip_runtime"
    assert spec.model_id == DEFAULT_MODEL_ID
    # the template's release rides in the env: the one thing that ties the spec to a build
    release = presets.template_release(PRESET)
    assert release["tag"].startswith(f"{VER}-") and len(release["tag"]) == len(VER) + 13
    assert spec.env[release["env_key"]] == release["tag"]
    assert presets.template_release_from_spec(spec.model_dump()) == release["tag"]
    assert presets.release_version_from_spec(spec.model_dump()) == VER
    assert presets.release_version_from_spec({}) is None
    # its code is the template: no tool, no skill bundle, no knowledge base
    assert spec.tools == [] and spec.skills == [] and spec.knowledge_bases == []
    assert spec.allowed_tools is None and spec.max_tokens is None
    # no secrets / account ids in the prompt
    assert "arn:aws" not in spec.system_prompt and "111122223333" not in spec.system_prompt
    # persistent memory is explicitly opted out
    assert spec.memory.short_term is False and spec.memory.long_term is False
    assert "LAUNCHPAD_MEMORY_ID" not in runtime_environment(spec, READY_RESOURCES)
    # nothing about it comes from a caller: the function takes the preset and nothing else
    assert presets.build_spec(PRESET).model_dump() == spec.model_dump()


# ---------------------------------------------------------------------------
# status + install (open console ⇒ implicit admin)
# ---------------------------------------------------------------------------


def _mark_unready(workspace_id: str = DEFAULT_WORKSPACE_ID) -> None:
    """A workspace whose bootstrap never ran (the seeded row mirrors whatever
    config the developer's box has, so the test pins the state explicitly)."""
    db = SessionLocal()
    try:
        row = db.get(Workspace, workspace_id)
        row.bootstrap_status = "registered"
        row.resources = {}
        db.commit()
    finally:
        db.close()


def test_startup_and_reads_provision_nothing(client):
    """create_app + a status read + an agents list leave the ledger without a preset
    and build no AWS client (the autouse factory stub would raise)."""
    _mark_unready()
    assert _rows(system_key=KEY) == []
    status = _status(client)
    assert status["status"] == "configuration_required"
    assert status["can_install"] is False
    assert "bootstrap_not_ready" in {r["code"] for r in status["requirements"]}
    assert all(r["message"] for r in status["requirements"])
    assert client.get("/api/agents").json()["agents"] == []
    assert _rows(system_key=KEY) == [] and _job_count() == 0


def test_install_refused_until_workspace_is_ready(client):
    _mark_unready()
    res = client.post(INSTALL, json={})
    assert res.status_code == 409
    assert res.json()["code"] == "system_agent.workspace_not_ready"
    assert _rows() == [] and _job_count() == 0


def test_install_is_explicit_and_idempotent_while_deploying(client, no_real_deploy):
    _mark_ready()
    assert _status(client)["status"] == "not_installed"
    first = client.post(INSTALL, json={})
    assert first.status_code == 202, first.text
    body = first.json()
    assert body["created"] is True and body["changed"] is True
    agent = body["agent"]
    assert agent["name"] == PRESET.name
    assert agent["system"] == {
        "managed": True, "key": KEY, "label": PRESET.label, "version": VER,
        "protected_actions": ["redeploy", "delete", "convert", "canary"],
    }
    assert agent["method"] == "zip_runtime" and agent["spec"]["skills"] == []
    assert no_real_deploy == [body["job_id"]]
    assert _status(client)["status"] == "deploying"

    # repeated click while the job runs: same job, no new row, no new job
    second = client.post(INSTALL, json={})
    assert second.status_code == 202
    assert second.json()["job_id"] == body["job_id"]
    assert second.json()["created"] is False and second.json()["changed"] is False
    assert len(_rows(system_key=KEY)) == 1 and _job_count() == 1
    assert no_real_deploy == [body["job_id"]]

    listed = client.get("/api/agents").json()["agents"]
    assert [a["system"]["managed"] for a in listed] == [True]
    detail = client.get(f"/api/agents/{agent['id']}").json()
    assert detail["system"]["key"] == KEY
    assert [s["name"] for s in detail["deployments"][0]["stages"]] == [
        "generate", "package", "provision", "deploy", "register",
    ]


def test_install_on_active_preset_is_a_no_op_unless_forced(client, no_real_deploy):
    _mark_ready()
    first = client.post(INSTALL, json={}).json()
    agent_id, first_job = first["agent"]["id"], first["job_id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    assert _status(client)["status"] == "active"

    same = client.post(INSTALL, json={})
    assert same.status_code == 200 and same.json()["changed"] is False
    # the stable outcome: the job that produced the active preset, no new one
    assert same.json()["job_id"] == first_job and _job_count() == 1

    forced = client.post(INSTALL, json={"force": True})
    assert forced.status_code == 202 and forced.json()["changed"] is True
    assert _job_count() == 2
    db = SessionLocal()
    try:
        assert db.get(Job, forced.json()["job_id"]).payload["mode"] == "update"
    finally:
        db.close()


@pytest.mark.parametrize("body", [
    {"model_id": "modelgw.kimi-k3"},
    {"max_tokens": 1024},
    {"system_prompt": "be someone else"},
    {"max_iterations": 3},
    {"timeout_seconds": 60},
    {"knowledge_bases": [{"kb_id": "kb1", "name": "kb"}]},
    {"reset": ["model_id"]},
    {"clear": ["max_tokens"]},
    {"name": "another-name"},
    {"skills": ["s3://elsewhere/x/"]},
    {"tools": [{"type": "builtin", "name": "code-interpreter"}]},
    {"allowed_tools": ["*"]},
    {"memory": {"short_term": True}},
    {"system_key": "something-else"},
])
def test_nothing_about_the_spec_is_reachable_from_the_request_body(client, body):
    """The body may only ask for a forced re-publish: every other member — a setting of
    the preset included — is 422 before
    anything is read or written, on a first install and on a repair alike."""
    _mark_ready()
    res = client.post(INSTALL, json=body)
    assert res.status_code == 422, res.text
    assert _rows(system_key=KEY) == [] and _job_count() == 0
    installed = client.post(INSTALL, json={}).json()
    _set_status(installed["agent"]["id"], "active")
    before = _rows(system_key=KEY)[0].spec
    res = client.post(INSTALL, json=body)
    assert res.status_code == 422, res.text
    assert _rows(system_key=KEY)[0].spec == before and _job_count() == 1


def test_failed_preset_is_repaired_by_install(client):
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "failed")
    status = _status(client)
    assert status["status"] == "failed"
    res = client.post(INSTALL, json={})
    assert res.status_code == 202 and res.json()["changed"] is True
    assert _status(client)["status"] == "deploying" and len(_rows(system_key=KEY)) == 1


def test_reserved_name_is_refused_for_ordinary_agents_and_spoofed_metadata_is_refused(client):
    res = client.post("/api/agents", json={
        "name": PRESET.name, "method": "harness", "system_prompt": "impostor",
    })
    assert res.status_code == 422 and res.json()["code"] == "agent.name_reserved"
    assert res.json()["detail"] == {"name": PRESET.name, "reserved_for": PRESET.key}
    assert _rows() == []

    # the spoof rule: the system metadata is never honoured —
    # a body naming it is 422 naming the keys (never silently dropped with 202)
    spoof = client.post("/api/agents", json={
        "name": "totally-ordinary", "method": "harness", "system_prompt": "hi",
        "system_key": KEY, "system": {"managed": True}, "owner": "system",
    })
    assert spoof.status_code == 422
    assert spoof.json()["code"] == "validation.invalid_request"
    assert sorted(e["loc"][-1] for e in spoof.json()["detail"]) == ["owner", "system", "system_key"]
    assert _rows(name="totally-ordinary") == []


def test_preexisting_ordinary_agent_with_the_reserved_name_is_never_adopted(client):
    _mark_ready()
    db = SessionLocal()
    try:  # a row under the reserved name, written past the API guard on purpose
        squatter = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=PRESET.name,
                         method="harness", status="active", spec={"name": PRESET.name})
        db.add(squatter)
        db.commit()
        squatter_id = squatter.id
    finally:
        db.close()
    status = _status(client)
    assert status["name_collision"]["agent_id"] == squatter_id
    assert status["can_install"] is False
    res = client.post(INSTALL, json={})
    assert res.status_code == 409
    assert res.json()["code"] == "system_agent.name_collision"
    assert res.json()["detail"]["agent_id"] == squatter_id
    assert _rows(system_key=KEY) == [] and _job_count() == 0
    assert _rows(name=PRESET.name)[0].system_key is None


def test_concurrent_installs_collapse_onto_one_agent_and_one_job(client):
    _mark_ready()
    # One ledger-only READ first. FastAPI 0.139's `_IncludedRouter`
    # materializes its effective route candidates lazily on first match, so the very
    # first concurrent requests into a router of a fresh app can race that setup and
    # one of them be answered 404. The read warms
    # nothing the install race depends on (no rows, no jobs, no AWS) and every thread
    # below still races the SAME durable insert. Non-success bodies are captured.
    assert client.get("/api/system-agents").status_code == 200
    codes: list[int] = []
    bodies: list[str] = []
    errors: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            res = client.post(INSTALL, json={})
            with lock:
                codes.append(res.status_code)
                if res.status_code not in (200, 202):
                    bodies.append(res.text)
        except Exception as exc:  # noqa: BLE001 — collected, asserted below
            with lock:
                errors.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert set(codes) <= {200, 202}, (codes, bodies)
    assert len(_rows(system_key=KEY)) == 1
    assert _job_count() == 1


def test_install_race_loser_returns_the_winner(client, monkeypatch):
    """Deterministic version of the race: the winner's row lands between the
    handler's existence check and its INSERT."""
    _mark_ready()
    real = service.find_installed
    calls = {"n": 0}

    def sneaky(db, workspace_id, preset):
        calls["n"] += 1
        found = real(db, workspace_id, preset)
        if calls["n"] == 1 and found is None:  # the install's own existence check
            other = SessionLocal()
            try:
                twin = Agent(workspace_id=workspace_id, name=preset.name, method=preset.method,
                             status="deploying", spec={}, system_key=preset.key)
                other.add(twin)
                other.flush()
                _dep, job = create_deployment(other, twin)
                winner["job"] = job.id
            finally:
                other.close()
        return found

    winner: dict = {}
    monkeypatch.setattr(service, "find_installed", sneaky)
    res = client.post(INSTALL, json={})
    assert res.status_code == 202, res.text  # the winner's job is in flight
    assert res.json()["created"] is False and res.json()["changed"] is False
    assert res.json()["job_id"] == winner["job"]  # stable outcome id, not None
    assert len(_rows(system_key=KEY)) == 1 and _job_count() == 1



def test_uninstall_refused_while_deploying(client):
    _mark_ready()
    client.post(INSTALL, json={})
    res = client.delete(f"/api/system-agents/{KEY}")
    assert res.status_code == 409 and res.json()["code"] == "agent.deploy_in_progress"


def test_unknown_preset_is_404(client):
    _mark_ready()
    assert client.post("/api/system-agents/nope/install", json={}).status_code == 404
    assert client.delete("/api/system-agents/nope").status_code == 404


def test_cross_workspace_isolation(client):
    _mark_ready()
    db = SessionLocal()
    try:
        db.add(Workspace(id="lab-2", name="lab", account_id="111122223333",
                         region="us-east-2", bootstrap_status="ready",
                         resources=dict(READY_RESOURCES)))
        db.commit()
    finally:
        db.close()
    other = {"X-Workspace": "lab-2"}
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    assert _status(client, other)["status"] == "not_installed"
    # the default workspace's preset is invisible + immutable from the other one
    assert client.get(f"/api/agents/{agent_id}", headers=other).status_code == 404
    assert client.delete(f"/api/agents/{agent_id}", headers=other).status_code == 404
    assert client.delete(f"/api/system-agents/{KEY}", headers=other).status_code == 404
    res = client.post(INSTALL, json={}, headers=other)
    assert res.status_code == 202 and res.json()["agent"]["id"] != agent_id
    assert sorted(a.workspace_id for a in _rows(system_key=KEY)) == ["default", "lab-2"]


def test_ordinary_mutations_are_refused_before_any_aws_call(client, monkeypatch):
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    monkeypatch.setattr(agents_router, "_delete_agent_resources",
                        lambda *a, **k: pytest.fail("teardown reached for a system agent"))
    spec = client.get(f"/api/agents/{agent_id}").json()["spec"]

    res = client.delete(f"/api/agents/{agent_id}")
    assert res.status_code == 403 and res.json()["code"] == "agent.system_managed"
    assert res.json()["detail"]["action"] == "delete"
    res = client.post(f"/api/agents/{agent_id}/redeploy", json=spec)
    assert res.status_code == 403 and res.json()["detail"]["action"] == "redeploy"
    # there is no /convert route (conversion has no CN implementation): nothing to test
    row = _rows(system_key=KEY)[0]
    assert row.status == "active" and row.spec == spec and _job_count() == 1


# ---------------------------------------------------------------------------
# gated console: member vs administrator
# ---------------------------------------------------------------------------

ADMIN_CREDS = {"username": "operator", "password": "s3cret-pass"}
MEMBER_CREDS = {
    "username": "member-user",
    "email": "member-user@acme-corp.com",
    "password": "sufficient-pass",
}


@pytest.fixture
def gated(monkeypatch):
    monkeypatch.setenv("LAUNCHPAD_AUTH_USERNAME", ADMIN_CREDS["username"])
    monkeypatch.setenv("LAUNCHPAD_AUTH_PASSWORD", ADMIN_CREDS["password"])
    get_settings.cache_clear()
    app = create_app()
    with (
        TestClient(app, client=("127.0.0.1", 4321)) as admin,
        TestClient(app, client=("127.0.0.1", 4321)) as member,
    ):
        assert admin.post("/api/auth/login", json=ADMIN_CREDS).status_code == 200
        accounts.first_sign_in(MEMBER_CREDS["username"], MEMBER_CREDS["email"])
        db = SessionLocal()
        try:
            user = users_service.find_by_username(db, MEMBER_CREDS["username"])
            user.status = users_service.STATUS_ACTIVE
            # a builder: this suite's member creates and changes things
            user.permissions = dict(accounts.BUILDER)
            user.expires_at = datetime.now(UTC) + timedelta(days=7)
            users_service.set_workspace_grants(db, user, [DEFAULT_WORKSPACE_ID])
            db.commit()
        finally:
            db.close()
        login = accounts.sign_in(member, MEMBER_CREDS["username"], MEMBER_CREDS["email"])
        assert login["role"] == "member"
        yield admin, member
    get_settings.cache_clear()


def test_member_with_full_lifecycle_permissions_cannot_touch_the_preset(gated, monkeypatch):
    admin, member = gated
    _mark_ready()
    installed = admin.post(INSTALL, json={})
    assert installed.status_code == 202, installed.text
    agent_id = installed.json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    monkeypatch.setattr(agents_router, "_delete_agent_resources",
                        lambda *a, **k: pytest.fail("teardown reached for a system agent"))

    # the member holds every perm:agents.* (the fixture grants `accounts.BUILDER`) …
    perms = member.get("/api/auth/status").json()
    assert perms["role"] == "member"
    # … can see and use the preset like any agent …
    listed = member.get("/api/agents").json()["agents"]
    assert [a["system"]["managed"] for a in listed] == [True]
    assert _status(member)["status"] == "active"
    assert _status(member)["can_install"] is False  # server says: admin only
    # … but every mutation path refuses before AWS
    spec = listed[0]["spec"]
    assert member.delete(f"/api/agents/{agent_id}").json()["code"] == "agent.system_managed"
    assert member.post(f"/api/agents/{agent_id}/redeploy", json=spec).status_code == 403
    # there is no /convert route (conversion has no CN implementation): nothing to test
    assert member.post(INSTALL, json={}).status_code == 403
    assert member.post(INSTALL, json={}).json()["code"] == "auth.forbidden"
    assert member.delete(f"/api/system-agents/{KEY}").status_code == 403
    assert _rows(system_key=KEY)[0].status == "active" and _job_count() == 1


def test_member_keeps_ordinary_agent_lifecycle_parity(gated, monkeypatch):
    admin, member = gated
    _mark_ready()
    created = member.post("/api/agents", json={
        "name": "member-harness", "method": "harness", "system_prompt": "hi",
    })
    assert created.status_code == 202, created.text
    agent_id = created.json()["agent"]["id"]
    assert created.json()["agent"]["system"] is None
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h2")
    spec = created.json()["agent"]["spec"]
    assert member.post(f"/api/agents/{agent_id}/redeploy", json=spec).status_code == 202
    _set_status(agent_id, "active")
    settle_deploy_jobs(agent_id)  # the redeploy job must end before a delete
    monkeypatch.setattr(agents_router, "_delete_agent_resources", lambda *a, **k: True)
    res = member.delete(f"/api/agents/{agent_id}")
    assert res.status_code == 200 and res.json()["deleted"] is True


def test_admin_maintains_the_preset_through_the_dedicated_routes_only(gated, monkeypatch):
    admin, _member = gated
    _mark_ready()
    agent_id = admin.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    # even the administrator does not edit a preset through the ordinary routes
    assert admin.delete(f"/api/agents/{agent_id}").status_code == 403
    assert admin.post(INSTALL, json={"force": True}).status_code == 202
    _set_status(agent_id, "active")
    monkeypatch.setattr(system_router, "start_uninstall_async", lambda _jid: None)
    assert admin.delete(f"/api/system-agents/{KEY}").status_code == 202


# ---------------------------------------------------------------------------
# the deploy stages a preset shares with every zip_runtime agent
# ---------------------------------------------------------------------------

from app.core.config import get_settings as _real_settings  # noqa: E402


def _settings(**over):
    return _real_settings().model_copy(update=over)


class _Control:
    """create_agent_runtime/update_agent_runtime/get_agent_runtime stub — the shape
    `zip_runtime`'s provision/deploy stages talk to (a copy of
    test_zip_runtime_deployer.py's fake)."""

    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, fail_first_create: bool = False):
        self.creates: list[dict] = []
        self.updates: list[dict] = []
        self.fail_first_create = fail_first_create

    def create_agent_runtime(self, **kwargs):
        self.creates.append(kwargs)
        if self.fail_first_create and len(self.creates) == 1:
            raise ConnectionError("socket closed after the request was accepted")
        return {"agentRuntimeId": "rt-1", "agentRuntimeArn": RUNTIME_ARN,
                "agentRuntimeVersion": "1", "status": "READY"}

    def update_agent_runtime(self, **kwargs):
        self.updates.append(kwargs)
        return {"agentRuntimeId": kwargs["agentRuntimeId"], "agentRuntimeArn": RUNTIME_ARN,
                "agentRuntimeVersion": "2", "status": "READY"}

    def list_agent_runtimes(self, **_kwargs):  # nothing to adopt here
        return {"agentRuntimes": []}

    def get_agent_runtime(self, agentRuntimeId):
        return {"agentRuntimeId": agentRuntimeId, "agentRuntimeArn": RUNTIME_ARN,
                "status": "READY", "agentRuntimeVersion": "2" if self.updates else "1"}


def _persist_preset(status="deploying", resource_id=None, spec=None) -> str:
    db = SessionLocal()
    try:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=PRESET.name, method=PRESET.method,
                      status=status, system_key=KEY, resource_id=resource_id,
                      arn=RUNTIME_ARN if resource_id else None,
                      spec=spec or presets.build_spec(PRESET).model_dump())
        db.add(agent)
        db.flush()
        deployment, job = create_deployment(db, agent, mode="update" if resource_id else "create")
        return agent.id, deployment.id, job.id
    finally:
        db.close()


def _ctx(agent_id, deployment_id, job_id, **scratch):
    logs: list[str] = []
    ctx = StageContext(agent_id=agent_id, deployment_id=deployment_id, job_id=job_id,
                       workspace=_rt_ctx(), log=logs.append)
    ctx.scratch.update(scratch)
    ctx.logs = logs
    return ctx


def _agent(agent_id):
    db = SessionLocal()
    try:
        return db.get(Agent, agent_id)
    finally:
        db.close()


def test_preset_provision_and_deploy_fail_closed_when_per_agent_roles_are_disabled(
    monkeypatch,
):
    """A preset is never deployed on the shared workspace role. zip_runtime's
    shared provision/deploy stages call service.require_dedicated_role for every
    system_key agent — toggling the global per-agent-roles setting off must fail
    closed, not silently fall back to the shared role."""
    agent_id, dep_id, job_id = _persist_preset()
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    monkeypatch.setattr(zip_runtime, "get_settings",
                        lambda: _settings(per_agent_execution_roles=False))
    with pytest.raises(RuntimeError, match="per-agent execution roles"):
        STAGES["provision"](_ctx(agent_id, dep_id, job_id), _agent(agent_id))
    assert control.creates == []  # refused before any AWS call
    # the deploy stage refuses too, even on a resumed job with no provision scratch
    deploy_ctx = _ctx(agent_id, dep_id, job_id,
                      execution_role_arn=READY_RESOURCES["execution_role_arn"])
    with pytest.raises(RuntimeError, match="per-agent execution roles"):
        STAGES["deploy"](deploy_ctx, _agent(agent_id))
    assert control.creates == []
    monkeypatch.setattr(zip_runtime, "get_settings", _real_settings)


def _resume_at_deploy(dep_id: str, job_id: str) -> None:
    """The ledger a restart leaves behind: generate, package and provision recorded as
    done, the job still `running` — and nothing of those stages in memory."""
    db = SessionLocal()
    try:
        deployment = db.get(Deployment, dep_id)
        stages = [dict(s) for s in deployment.stages]
        for stage in stages:
            if stage["name"] in ("generate", "package", "provision"):
                stage["status"] = "succeeded"
        deployment.stages = stages
        db.get(Job, job_id).status = "running"
        db.commit()
    finally:
        db.close()


def _iam_only(monkeypatch, iam, extra=None):
    """Every AWS client but IAM (and ``extra``) stays a failure."""
    clients = {"iam": iam, **(extra or {})}

    def client(service_name, ws, **kw):
        if service_name in clients:
            return clients[service_name]
        raise AssertionError(f"unexpected AWS client {service_name}")

    monkeypatch.setattr(aws_clients, "client", client)


def test_a_resumed_preset_job_resolves_its_dedicated_role_again_and_deploys(monkeypatch):
    """A resumed deploy takes the preset's own role, not the workspace's shared one. The
    backend can restart while an eval-worker
    repair is between `provision` and `deploy`; the resumed job enters `deploy`
    with an empty scratch (it lives in memory). The deploy stage resolves the role again
    (provision is idempotent), so the job the restart interrupted finishes on the dedicated
    role instead of being refused on the shared one."""
    from tests.test_agent_iam_lifecycle import StubIam

    _mark_ready()
    fake = _S3()
    ctx, agent = _pinned_preset(monkeypatch, fake)
    role_name = agent_iam.role_name_for(agent.name, agent.id)
    # the first attempt's provision created the role before the process died
    first = StubIam()
    agent_iam.ensure_role(first, agent, AgentSpec(**agent.spec),
                          agent_iam.role_context(_rt_ctx()))
    iam = StubIam(existing=first.roles)
    _iam_only(monkeypatch, iam, {"s3": fake})
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    monkeypatch.setitem(STAGES, "register", lambda c, a: pipeline_module.StageResult())
    _resume_at_deploy(ctx.deployment_id, ctx.job_id)

    pipeline_module.execute_deploy_job(ctx.job_id)

    job = _job(ctx.job_id)
    assert job.status == "succeeded", job.error
    assert _agent(agent.id).status == "active"
    [create] = control.creates
    assert create["roleArn"].endswith(f"role/{role_name}")
    assert create["roleArn"] != READY_RESOURCES["execution_role_arn"]
    # the existing role was adopted (the same reconciliation every provision does): no
    # second role, and the unchanged trust policy is not written again
    assert list(iam.roles) == [role_name]
    assert not [c for c in iam.calls if c.startswith(("update_trust", "delete_role:"))]


def test_a_resumed_preset_deploy_fails_closed_without_per_agent_roles(monkeypatch):
    """Resolving the role again must not open a way onto the shared role: with the
    setting off the re-run provision refuses, before any runtime call."""
    agent_id, dep_id, job_id = _persist_preset()
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    monkeypatch.setattr(zip_runtime, "get_settings",
                        lambda: _settings(per_agent_execution_roles=False))
    with pytest.raises(RuntimeError, match="per-agent execution roles"):
        STAGES["deploy"](_ctx(agent_id, dep_id, job_id), _agent(agent_id))
    assert control.creates == [] and control.updates == []
    monkeypatch.setattr(zip_runtime, "get_settings", _real_settings)


def _plain_harness(name: str):
    db = SessionLocal()
    try:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=name, method="harness",
                      status="deploying",
                      spec=AgentSpec(name=name, method="harness", system_prompt="x").model_dump())
        db.add(agent)
        db.flush()
        dep, job = create_deployment(db, agent)
        return agent.id, dep.id, job.id
    finally:
        db.close()


def test_a_resumed_ordinary_deploy_uses_the_agents_own_role_not_the_shared_one(monkeypatch):
    """An ordinary agent resumed at `deploy` gets the role provision gives it, not the
    workspace's shared execution role, while per-agent
    roles are on."""
    from tests.test_agent_iam_lifecycle import StubIam

    ids = _plain_harness("plain-resumed")
    iam = StubIam()
    _iam_only(monkeypatch, iam)
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    ctx = _ctx(*ids)
    assert "execution_role_arn" not in ctx.scratch

    STAGES["deploy"](ctx, _agent(ids[0]))

    role_name = agent_iam.role_name_for("plain-resumed", ids[0])
    [create] = control.creates
    assert create["roleArn"].endswith(f"role/{role_name}")
    assert create["roleArn"] != READY_RESOURCES["execution_role_arn"]
    assert list(iam.roles) == [role_name]


def test_a_resumed_ordinary_deploy_keeps_the_shared_role_when_per_agent_roles_are_off(
    monkeypatch,
):
    """The documented escape hatch holds on a resumed job: no IAM call, the
    shared role."""
    ids = _plain_harness("plain-resumed-shared")
    monkeypatch.setattr(zip_runtime, "get_settings",
                        lambda: _settings(per_agent_execution_roles=False))
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    STAGES["deploy"](_ctx(*ids), _agent(ids[0]))  # any AWS client but control would raise
    [create] = control.creates
    assert create["roleArn"] == READY_RESOURCES["execution_role_arn"]
    monkeypatch.setattr(zip_runtime, "get_settings", _real_settings)


def test_a_deploy_with_the_role_in_hand_does_not_provision_again(monkeypatch):
    """In the normal run (provision just ran in this process) the deploy
    stage uses the role it was handed and makes no IAM call."""
    ids = _plain_harness("plain-fresh")
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    own = "arn:aws-cn:iam::111122223333:role/launchpad-agent-plain-fresh-x"
    STAGES["deploy"](_ctx(*ids, execution_role_arn=own), _agent(ids[0]))
    assert control.creates[0]["roleArn"] == own


def test_ordinary_harness_keeps_the_shared_role_when_per_agent_roles_are_off(
    monkeypatch,
):
    """The dedicated-role guard is preset-only; an ordinary agent still falls back to
    the shared workspace role when per-agent roles are globally disabled."""
    db = SessionLocal()
    agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="plain-shared", method="harness",
                  status="deploying",
                  spec=AgentSpec(name="plain-shared", method="harness",
                                 system_prompt="x").model_dump())
    db.add(agent)
    db.flush()
    dep, job = create_deployment(db, agent)
    ids = (agent.id, dep.id, job.id)
    db.close()
    monkeypatch.setattr(zip_runtime, "get_settings",
                        lambda: _settings(per_agent_execution_roles=False))
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    ctx = _ctx(*ids)
    result = STAGES["provision"](ctx, _agent(ids[0]))
    assert ctx.scratch["execution_role_arn"] == READY_RESOURCES["execution_role_arn"]
    assert "shared" in result.detail
    monkeypatch.setattr(zip_runtime, "get_settings", _real_settings)


# ---- durable maintenance claims ------------------------------------------------


def test_two_sessions_repairing_the_same_active_preset_share_one_job(client):
    """Both sessions load the active row before either writes."""
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    before = _job_count()
    s1, s2 = SessionLocal(), SessionLocal()
    try:
        a1, a2 = s1.get(Agent, agent_id), s2.get(Agent, agent_id)
        r1 = service._repair(s1, a1, PRESET, force=True)
        s1.commit()
        r2 = service._repair(s2, a2, PRESET, force=True)
        s2.commit()
    finally:
        s1.close()
        s2.close()
    assert r1.changed is True and r2.changed is False
    assert r1.job.id == r2.job.id  # the loser returns the winner's in-flight job
    assert _job_count() - before == 1
    assert _agent(agent_id).status == "deploying"




def test_status_readiness_and_operation_verdicts_for_installed_presets(client):
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    status = _status(client)
    assert status["can_install"] is False and status["can_repair"] is False
    assert status["can_uninstall"] is False  # deploying
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    status = _status(client)
    assert status["can_repair"] is True and status["can_uninstall"] is True
    # the workspace loses its bucket after the install: repair is refused, uninstall
    # is still offered, and the reason is reported on the installed preset
    _mark_ready(resources={k: v for k, v in READY_RESOURCES.items() if k != "artifacts_bucket"})
    status = _status(client)
    assert status["status"] == "active"
    assert [r["code"] for r in status["requirements"]] == ["missing_artifacts_bucket"]
    assert status["can_repair"] is False and status["can_uninstall"] is True
    assert client.post(INSTALL, json={"force": True}).json()["code"] == (
        "system_agent.workspace_not_ready"
    )


# ---- the release a preset is pinned to --------------------------------------------







def test_preset_status_reports_runtime_version_and_releases(client):
    """The preset entry projects the live runtime version, this build's release (what a
    repair compares against) and the release the stored spec pins."""
    _mark_ready()
    # not installed: this build's template release is projected all the same
    expected = presets.template_release(PRESET)
    before = _status(client)
    assert before["release"] == {"version": expected["version"],
                                 "digest": str(expected["digest"])[:12], "tag": expected["tag"]}
    assert before["version"] is None and before["installed_release"] is None
    assert before["last_job"] is None and before["update_available"] is False

    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    db = SessionLocal()
    db.get(Agent, agent_id).version = "3"
    db.commit()
    db.close()

    st = _status(client)
    assert st["version"] == "3"
    rel = st["release"]
    assert rel["version"] == VER and len(rel["digest"]) == 12
    assert rel["tag"] == f"{VER}-{rel['digest']}"
    assert st["installed_release"] == rel["tag"]  # a fresh install pins this build's release
    assert st["update_available"] is False and st["method"] == "zip_runtime"
    # the projection carries no field of a Harness-type preset
    assert not {"skill_version", "installed_skill_version", "settings", "defaults",
                "editable_fields", "can_configure", "skill_registration",
                "can_register_skill", "model_origin", "allowed_tools", "knowledge_bases",
                "memory"} & set(st)
    # the release is memoised per preset key — the second read hashes nothing
    calls = {"n": 0}
    real = presets.template_release

    def counting(preset):
        calls["n"] += 1
        return real(preset)

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(presets, "template_release", counting)
        assert client.get("/api/system-agents").status_code == 200
        assert service.release_info(PRESET) == rel
    assert calls["n"] == 0


def test_update_available_follows_the_templates_version(client):
    """`update_available` = the installed release was cut from another template VERSION
    (the tags say which release each side is); a digest-only difference is a repair, not
    an update."""
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    env_key = presets.template_release(PRESET)["env_key"]
    db = SessionLocal()
    row = db.get(Agent, agent_id)
    row.spec = {**row.spec, "env": {**row.spec["env"], env_key: f"0.9.0-{'a' * 12}"}}
    db.commit()
    db.close()
    st = _status(client)
    assert st["installed_release"] == f"0.9.0-{'a' * 12}" and st["update_available"] is True
    assert client.get(f"/api/agents/{agent_id}").json()["system"]["version"] == "0.9.0"
    db = SessionLocal()
    row = db.get(Agent, agent_id)
    row.spec = {**row.spec, "env": {**row.spec["env"], env_key: f"{VER}-{'a' * 12}"}}
    db.commit()
    db.close()
    assert _status(client)["update_available"] is False


def _break_release(monkeypatch, message: str) -> None:
    """Make this build unable to render the preset's template — what a host sees
    when a render demands rows the registry has disabled."""
    def broken(preset):
        raise ValueError(message)

    monkeypatch.setattr(presets, "template_release", broken)
    service._RELEASE_INFO.clear()


def _heal_release(monkeypatch, original) -> None:
    """Restore the patched attribute only — never `monkeypatch.undo()`, which would also
    drop the autouse fixtures' patches (no-real-deploy, no AWS)."""
    monkeypatch.setattr(presets, "template_release", original)
    service._RELEASE_INFO.clear()


def test_install_and_repair_refuse_an_unreleasable_template_with_409_not_500(
        client, no_real_deploy, monkeypatch):
    """When the release cannot be rendered against the published catalog,
    `POST …/install {}` is not a 500: the route answers a
    structured `409 system_agent.bundle_invalid` carrying the message, claims and writes
    nothing, and the status read exposes the same message as `release_error`."""
    _mark_ready()
    original = presets.template_release
    reason = f"preset '{KEY}': the template cannot be rendered (missing ['x'])"
    _break_release(monkeypatch, reason)

    # first install: refused before any row or job exists
    refused = client.post(INSTALL, json={})
    assert refused.status_code == 409, refused.text
    body = refused.json()
    assert body["code"] == "system_agent.bundle_invalid"
    assert reason in body["message"] and VER in body["message"]
    assert body["detail"]["preset_key"] == KEY and body["detail"]["version"] == VER
    assert body["detail"] == {"preset_key": KEY, "version": VER, "reason": reason}
    status = _status(client)
    assert status["status"] == "not_installed" and status["agent_id"] is None
    assert status["release"] is None and status["release_error"] == reason
    assert _job_count() == 0

    # a healthy build installs; the preset becomes active
    _heal_release(monkeypatch, original)
    first = client.post(INSTALL, json={})
    assert first.status_code == 202, first.text
    agent_id = first.json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    healthy = _status(client)
    assert healthy["release"]["version"] == VER and healthy["release_error"] is None

    # repair on a build that cannot release: same verdict, the active row is untouched
    _break_release(monkeypatch, reason)
    repair = client.post(INSTALL, json={"force": True})
    assert repair.status_code == 409 and repair.json()["code"] == "system_agent.bundle_invalid"
    after = _status(client)
    assert after["status"] == "active" and after["agent_id"] == agent_id
    assert after["error"] is None and after["last_deploy_failed"] is False
    assert after["release"] is None and after["release_error"] == reason
    assert after["installed_release"] == healthy["installed_release"]
    assert _job_count() == 1


def test_preset_job_is_readable_through_the_preset_route_for_admins(gated, monkeypatch):
    """A preset install job filed under a workspace id the agents API does
    not expose is a 404 on GET /api/jobs/{id}; the preset route resolves it through
    the preset's agent row, lists it as `last_job`, and is administrator-only."""
    admin, member = gated
    _mark_ready()
    body = admin.post(INSTALL, json={}).json()
    job_id, agent_id = body["job_id"], body["agent"]["id"]
    st = _status(admin)
    assert st["last_job"]["id"] == job_id and st["last_job"]["type"] == "deploy_agent"
    assert st["last_job"]["status"] == "queued"

    db = SessionLocal()
    db.get(Job, job_id).workspace_id = "system-workspace"  # an id the agents API does not expose
    db.commit()
    db.close()
    assert admin.get(f"/api/jobs/{job_id}").status_code == 404  # the agents API's view
    res = admin.get(f"/api/system-agents/{KEY}/jobs/{job_id}")
    assert res.status_code == 200, res.text
    assert res.json()["id"] == job_id and res.json()["status"] == "queued"
    assert isinstance(res.json()["events"], list)
    assert member.get(f"/api/system-agents/{KEY}/jobs/{job_id}").status_code == 403
    assert admin.get(f"/api/system-agents/{KEY}/jobs/nope").status_code == 404
    # a key the catalogue does not know is 404, whatever the job
    assert admin.get(f"/api/system-agents/another-preset/jobs/{job_id}").status_code == 404
    # an ordinary agent's job is not readable through the preset route either
    db = SessionLocal()
    other = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="plain-agent", method="harness",
                  status="deploying", spec={})
    db.add(other)
    db.flush()
    _dep, other_job = create_deployment(db, other)
    db.close()
    assert admin.get(f"/api/system-agents/{KEY}/jobs/{other_job.id}").status_code == 404

    # the uninstall job becomes the preset's last job and stays readable after `deleted`
    _set_status(agent_id, "active", RUNTIME_ARN)
    monkeypatch.setattr(system_router, "start_uninstall_async", lambda _jid: None)
    un = admin.delete(f"/api/system-agents/{KEY}").json()
    assert _status(admin)["last_job"]["id"] == un["job_id"]
    _set_status(agent_id, "deleted")
    assert admin.get(f"/api/system-agents/{KEY}/jobs/{un['job_id']}").status_code == 200


# ---------------------------------------------------------------------------
# durable uninstall, atomic pin, immutable publication, KB IAM
# ---------------------------------------------------------------------------

import pathlib  # noqa: E402

from sqlalchemy import update  # noqa: E402

import app.deployer.pipeline as pipeline_module  # noqa: E402
from app.system_agents import uninstall as uninstall_module  # noqa: E402


class _S3:
    """The artifacts bucket as the deploy stages use it: the deployment zip goes up, the
    deploy stage reads nothing back."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}

    def upload_file(self, path, bucket, key):
        with open(path, "rb") as fh:
            self.objects[key] = fh.read()


def _release_pin() -> dict:
    """What an install pins on its job for this build's template release."""
    rel = presets.template_release(PRESET)
    return {"version": rel["version"], "digest": rel["digest"], "files": rel["files"],
            "template": PRESET.template}


def _pinned_preset(monkeypatch, fake: _S3 | None = None, *, spec=None, pin="valid"):
    """A preset row + deployment + job whose pin is valid / missing / malformed / stale.
    An earlier row from the same test is released first (one live key per workspace)."""
    db = SessionLocal()
    for row in db.query(Agent).filter(Agent.system_key == KEY, Agent.status != "deleted"):
        row.status = "deleted"
    db.commit()
    db.close()
    agent_id, dep_id, job_id = _persist_preset(spec=spec)
    db = SessionLocal()
    job = db.get(Job, job_id)
    payload = dict(job.payload)
    if pin == "valid":
        payload["preset_bundle"] = _release_pin()
    elif pin == "missing":
        payload.pop("preset_bundle", None)
    elif pin == "malformed":
        payload["preset_bundle"] = {"version": VER}  # no digest, no files
    elif pin == "stale":
        payload["preset_bundle"] = {**_release_pin(), "digest": "f" * 64}
    elif pin == "other_version":
        payload["preset_bundle"] = {**_release_pin(), "version": "0.9.0"}
    job.payload = payload
    db.commit()
    db.close()
    monkeypatch.setattr(aws_clients, "client", lambda service_, ws, **kw: fake or _S3())
    return _ctx(agent_id, dep_id, job_id), _agent(agent_id)


# ---- atomic release pin --------------------------------------------------


def test_install_pins_the_template_release_in_the_same_commit_as_the_job(client):
    _mark_ready()
    body = client.post(INSTALL, json={}).json()
    db = SessionLocal()
    try:
        job = db.get(Job, body["job_id"])
        pin = job.payload["preset_bundle"]
    finally:
        db.close()
    release = presets.template_release(PRESET)
    assert pin == {"version": VER, "digest": release["digest"], "files": release["files"],
                   "template": "eval_worker"}
    assert pin["files"] and all(len(digest) == 64 for digest in pin["files"].values())
    # the spec names exactly this release, and loads no skill bundle
    spec = body["agent"]["spec"]
    assert spec["env"][release["env_key"]] == release["tag"] == f"{VER}-{pin['digest'][:12]}"
    assert spec["skills"] == []


def test_crash_inside_the_queue_commit_leaves_no_half_queued_install_or_repair(client, monkeypatch):
    """Row, deployment, job and pin are one transaction: a crash in create_deployment
    (the only commit) leaves nothing runnable behind — not a job without a pin."""
    _mark_ready()

    def boom(*_a, **_k):
        raise RuntimeError("simulated crash inside the queue commit")

    tolerant = TestClient(client.app, raise_server_exceptions=False)
    # nested contexts restore ONLY create_deployment — never the autouse AWS/deploy stubs
    with monkeypatch.context() as crash:
        crash.setattr(service, "create_deployment", boom)
        assert tolerant.post(INSTALL, json={}).status_code == 500
    assert _rows(system_key=KEY) == [] and _job_count() == 0
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    with monkeypatch.context() as crash:
        crash.setattr(service, "create_deployment", boom)
        assert tolerant.post(INSTALL, json={"force": True}).status_code == 500
    assert _agent(agent_id).status == "active" and _job_count() == 1  # claim rolled back
    db = SessionLocal()
    try:
        assert all(j.payload.get("preset_bundle") for j in db.query(Job).all())
    finally:
        db.close()


# ---- durable uninstall: exclusive claim, fenced strict teardown -----------------


class _RuntimeControl:
    """Fake bedrock-agentcore-control for the Runtime teardown step. DeleteAgentRuntime
    is accepted; GetAgentRuntime walks a scripted status sequence and finally raises
    ResourceNotFoundException (the only "gone") — the shape `uninstall._teardown_runtime`
    polls."""

    class exceptions:
        class ResourceNotFoundException(Exception):
            pass

    def __init__(self, statuses=("DELETING", None), missing=False):
        self.statuses = list(statuses)  # None ⇒ ResourceNotFound
        self.missing = missing
        self.calls: list[tuple] = []

    def delete_agent_runtime(self, agentRuntimeId):
        self.calls.append(("delete", agentRuntimeId))
        if self.missing:
            raise self.exceptions.ResourceNotFoundException(agentRuntimeId)
        return {}

    def get_agent_runtime(self, agentRuntimeId):
        self.calls.append(("get", agentRuntimeId))
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if status is None:
            raise self.exceptions.ResourceNotFoundException(agentRuntimeId)
        return {"agentRuntimeId": agentRuntimeId, "status": status}


class _Iam:
    """Fake IAM: one tagged per-agent role; delete_role may fail."""

    class _NoSuchEntity(Exception):
        pass

    def __init__(self, roles: dict | None = None, delete_ok=True):
        self.roles = dict(roles or {})  # name → {"Arn", "Tags"}
        self.delete_ok = delete_ok
        self.deleted: list[str] = []

    def get_role(self, RoleName):
        if RoleName not in self.roles:
            raise type("NoSuchEntityException", (Exception,), {})(RoleName)
        return {"Role": {"RoleName": RoleName, **self.roles[RoleName]}}

    def list_role_policies(self, RoleName):
        if RoleName not in self.roles:
            raise type("NoSuchEntityException", (Exception,), {})(RoleName)
        return {"PolicyNames": ["launchpad-caps-x"]}

    def delete_role_policy(self, RoleName, PolicyName):
        return {}

    def delete_role(self, RoleName):
        if not self.delete_ok:
            raise RuntimeError("DeleteConflict: role still attached")
        self.roles.pop(RoleName, None)
        self.deleted.append(RoleName)
        return {}


class _DeniedListIam(_Iam):
    """IAM for a role without `iam:ListRolePolicies`: the listing is
    denied, and DeleteRole answers DeleteConflict while an inline policy remains."""

    def __init__(self, roles, attached: list[str]):
        super().__init__(roles)
        self.attached = list(attached)
        self.policy_deletes: list[str] = []

    def list_role_policies(self, RoleName):
        raise RuntimeError("AccessDenied: iam:ListRolePolicies on resource: role " + RoleName)

    def delete_role_policy(self, RoleName, PolicyName):
        self.policy_deletes.append(PolicyName)
        if PolicyName not in self.attached:
            raise type("NoSuchEntityException", (Exception,), {})(PolicyName)
        self.attached.remove(PolicyName)
        return {}

    def delete_role(self, RoleName):
        if self.attached:
            raise RuntimeError("DeleteConflict: Cannot delete entity, must delete policies first")
        return super().delete_role(RoleName)


def _owned_role(agent_id: str) -> dict:
    name = agent_iam.role_name_for(PRESET.name, agent_id)
    return {name: {"Arn": f"arn:aws-cn:iam::111122223333:role/{name}",
                   "Tags": [{"Key": agent_iam.MANAGED_TAG_KEY, "Value": agent_id}]}}


def _strict_stubs(monkeypatch, control=None, role_ok=True, iam=None, agent_id=None):
    """Low-level teardown stubs: the real worker and real wrappers run; only the AWS
    clients are fakes. The lock directory is a fresh temp dir per test."""
    import tempfile

    control = control or _RuntimeControl()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    monkeypatch.setattr(uninstall_module, "_sleep", lambda _s: None)
    monkeypatch.setattr(uninstall_module, "LOCK_DIR",
                        pathlib.Path(tempfile.mkdtemp(prefix="se038-locks-")))
    iam = iam or _Iam(_owned_role(agent_id) if agent_id else {}, delete_ok=role_ok)

    def client(service_name, ws, **kw):
        if service_name == "iam":
            return iam
        raise AssertionError(f"unexpected AWS client {service_name}")

    monkeypatch.setattr(aws_clients, "client", client)
    monkeypatch.setattr(system_router, "start_uninstall_async", lambda _j: None)
    return control, iam.deleted


def _active_preset(client) -> str:
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    return agent_id


def _job(job_id) -> Job:
    db = SessionLocal()
    try:
        return db.get(Job, job_id)
    finally:
        db.close()


def test_uninstall_claims_identity_and_only_a_verified_teardown_releases_it(client, monkeypatch):
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    res = client.delete(f"/api/system-agents/{KEY}")
    assert res.status_code == 202, res.text
    body = res.json()
    assert body["started"] is True and body["attempt"] == 1
    assert _agent(agent_id).status == "uninstalling"
    status = _status(client)
    assert status["status"] == "uninstalling" and status["operation"]["job_id"] == body["job_id"]
    assert status["can_install"] is False and status["can_repair"] is False
    assert status["can_uninstall"] is False  # a live job owns the teardown
    assert client.post(INSTALL, json={}).json()["code"] == "system_agent.uninstalling"
    assert client.post(INSTALL, json={"force": True}).json()["code"] == "system_agent.uninstalling"
    again = client.delete(f"/api/system-agents/{KEY}").json()
    assert again["job_id"] == body["job_id"] and again["started"] is False
    db = SessionLocal()
    db.add(Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=PRESET.name, method=PRESET.method,
                 status="deploying", spec={}, system_key=KEY))
    from sqlalchemy.exc import IntegrityError as _IE
    with pytest.raises(_IE):
        db.flush()
    db.rollback()
    db.close()

    uninstall_module.execute_uninstall_job(body["job_id"])
    # DeleteAgentRuntime accepted → polled until ResourceNotFound → role deleted
    assert control.calls[0] == ("delete", "h1") and control.calls[-1] == ("get", "h1")
    assert role_calls == [agent_iam.role_name_for(PRESET.name, agent_id)]
    assert _agent(agent_id).status == "deleted"
    job = _job(body["job_id"])
    assert job.status == "succeeded" and job.payload["aws_resource_deleted"] is True
    # the two things a preset owns in AWS, each with the exact resource it removed
    assert {k: v["state"] for k, v in job.payload["progress"].items()} == {
        "runtime": "done", "role": "done"}
    assert job.payload["progress"]["runtime"]["resource_id"] == "h1"
    assert job.payload["progress"]["role"]["resource_id"] == agent_iam.role_name_for(
        PRESET.name, agent_id)
    assert job.payload["teardown"] == {"removed": ["runtime", "role"], "failed": []}
    assert _status(client)["status"] == "not_installed"
    assert client.post(INSTALL, json={}).json()["agent"]["id"] != agent_id


@pytest.mark.parametrize("scenario", ["timeout", "role_false"])
def test_teardown_that_does_not_finish_stays_uninstalling_and_retryable(
    client, monkeypatch, scenario
):
    """An accepted DeleteAgentRuntime is not a deletion, and an
    ignored IAM False is not a cleanup — neither may mark the row deleted."""
    agent_id = _active_preset(client)
    if scenario == "timeout":
        control, _ = _strict_stubs(monkeypatch, _RuntimeControl(["DELETING"]), agent_id=agent_id)
        monkeypatch.setattr(uninstall_module, "RUNTIME_GONE_TIMEOUT_S", 0)
    else:
        control, _ = _strict_stubs(monkeypatch, role_ok=False, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(job_id)
    row = _agent(agent_id)
    assert row.status == "uninstalling" and row.error.startswith("uninstall failed")
    job = _job(job_id)
    assert job.status == "failed"
    progress = job.payload["progress"]
    if scenario == "role_false":
        assert progress["runtime"]["state"] == "done" and progress["role"]["state"] == "failed"
    else:
        assert progress["runtime"]["state"] == "failed" and "role" not in progress
    status = _status(client)
    assert status["status"] == "uninstalling" and status["operation"]["retryable"] is True
    assert status["can_uninstall"] is True and status["can_repair"] is False
    # the failed job says what it did remove and where it stopped
    if scenario == "role_false":
        assert status["operation"]["removed"] == ["runtime"]
        assert status["operation"]["failed"] == ["role"]
    else:
        assert status["operation"]["removed"] == []
        assert status["operation"]["failed"] == ["runtime"]
    assert "skipped" not in status["operation"]
    assert job.payload["teardown"]["failed"] == status["operation"]["failed"]
    assert client.post(INSTALL, json={}).json()["code"] == "system_agent.uninstalling"
    # the retry carries verified steps forward and finishes cleanly
    monkeypatch.setattr(uninstall_module, "RUNTIME_GONE_TIMEOUT_S", 90)
    control2, _ = _strict_stubs(monkeypatch, _RuntimeControl(missing=True), agent_id=agent_id)
    retry = client.delete(f"/api/system-agents/{KEY}").json()
    assert retry["started"] is True and retry["attempt"] == 2
    carried = _job(retry["job_id"]).payload.get("progress", {})
    assert all(v["state"] in ("done", "pinned") for v in carried.values())
    uninstall_module.execute_uninstall_job(retry["job_id"])
    assert _agent(agent_id).status == "deleted" and _job(retry["job_id"]).status == "succeeded"
    if scenario == "role_false":
        assert ("delete", "h1") not in control2.calls  # runtime step carried (same id)


def test_uninstall_survives_a_denied_policy_listing_by_deleting_the_known_names(
    client, monkeypatch
):
    """`iam:ListRolePolicies` denied → DeleteConflict →
    a preset stuck in `uninstalling`, its role (inline policy
    launchpad-caps-…) leaked. The two platform policy names are deterministic, so a
    denied listing falls back to them and the uninstall completes."""
    agent_id = _active_preset(client)
    caps = agent_iam.capability_policy_name(PRESET.name)
    iam = _DeniedListIam(_owned_role(agent_id), attached=[caps])
    _control, role_calls = _strict_stubs(monkeypatch, iam=iam, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(job_id)

    assert caps in iam.policy_deletes
    assert agent_iam.fs_policy_name(PRESET.name) in iam.policy_deletes  # absent → ignored
    assert role_calls == [agent_iam.role_name_for(PRESET.name, agent_id)]
    assert _agent(agent_id).status == "deleted"
    job = _job(job_id)
    assert job.status == "succeeded"
    assert job.payload["teardown"] == {"removed": ["runtime", "role"], "failed": []}
    assert _status(client)["status"] == "not_installed"


def test_simultaneous_uninstall_requests_share_one_owner_job(client, monkeypatch):
    """Both callers finish their latest-job lookup before either
    claims — the optimistic CAS lets exactly one create the job."""
    agent_id = _active_preset(client)
    _strict_stubs(monkeypatch, agent_id=agent_id)
    barrier = threading.Barrier(2)
    original = service.latest_uninstall_job

    def synchronized(db, aid):
        found = original(db, aid)
        barrier.wait(timeout=10)
        return found

    monkeypatch.setattr(service, "latest_uninstall_job", synchronized)
    results, errors = [], []

    def worker():
        try:
            with SessionLocal() as db:
                res = service.uninstall_preset(db, db.get(Workspace, DEFAULT_WORKSPACE_ID),
                                               PRESET)
                results.append((res.job.id, res.started, res.attempt))
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=20)
    assert not errors, errors
    assert len({r[0] for r in results}) == 1 and sorted(r[1] for r in results) == [False, True]
    db = SessionLocal()
    assert db.query(Job).filter(Job.type == service.UNINSTALL_JOB_TYPE).count() == 1
    db.close()
    assert _agent(agent_id).status == "uninstalling"


def test_simultaneous_failed_retries_share_one_new_attempt(client, monkeypatch):
    agent_id = _active_preset(client)
    _strict_stubs(monkeypatch, role_ok=False, agent_id=agent_id)
    first = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(first)
    assert _job(first).status == "failed" and _agent(agent_id).status == "uninstalling"
    barrier = threading.Barrier(2)
    original = service.latest_uninstall_job

    def synchronized(db, aid):
        found = original(db, aid)
        barrier.wait(timeout=10)
        return found

    monkeypatch.setattr(service, "latest_uninstall_job", synchronized)
    results = []

    def worker():
        with SessionLocal() as db:
            res = service.uninstall_preset(db, db.get(Workspace, DEFAULT_WORKSPACE_ID), PRESET)
            results.append((res.job.id, res.started, res.attempt))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=20)
    assert len({r[0] for r in results}) == 1 and {r[2] for r in results} == {2}
    assert sorted(r[1] for r in results) == [False, True]
    db = SessionLocal()
    assert db.query(Job).filter(Job.type == service.UNINSTALL_JOB_TYPE).count() == 2
    db.close()


def test_duplicate_worker_invocations_run_exactly_once(client, monkeypatch):
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(job_id)
    uninstall_module.execute_uninstall_job(job_id)  # terminal → inert
    uninstall_module.execute_uninstall_job(job_id, resume=True)  # terminal → inert
    assert len(role_calls) == 1 and control.calls.count(("delete", "h1")) == 1
    assert _job(job_id).status == "succeeded"
    # a second worker racing on a QUEUED job loses the CAS and does nothing
    agent_id2 = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id2, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h2")
    job2 = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    db = SessionLocal()
    db.get(Job, job2).status = "running"  # the first worker already claimed it
    db.commit()
    db.close()
    control2, role_calls2 = _strict_stubs(monkeypatch, agent_id=agent_id2)
    uninstall_module.execute_uninstall_job(job2)  # non-resume: not ours
    assert _job(job2).status == "running" and _agent(agent_id2).status == "uninstalling"
    assert role_calls2 == []
    uninstall_module.execute_uninstall_job(job2, resume=True)  # startup resume may adopt it
    assert _agent(agent_id2).status == "deleted"


def test_stale_attempt_cannot_finish_after_a_newer_attempt_was_queued(client, monkeypatch):
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    first = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    db = SessionLocal()
    db.get(Job, first).status = "failed"  # attempt 1 "failed" (its worker is still alive)
    db.commit()
    db.close()
    second = client.delete(f"/api/system-agents/{KEY}").json()
    assert second["attempt"] == 2
    uninstall_module.execute_uninstall_job(first, resume=True)  # the stale worker wakes up
    assert control.calls == [] and role_calls == []  # inert: not the owner
    assert _job(first).status == "failed" and _agent(agent_id).status == "uninstalling"
    uninstall_module.execute_uninstall_job(second["job_id"])
    assert _agent(agent_id).status == "deleted"


def test_late_worker_after_reinstall_never_touches_the_replacement(client, monkeypatch):
    """A worker paused mid-run resumes after the preset was torn
    down and reinstalled — it must not touch the new install's resources."""
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]

    # pause the (stale) worker right after it claimed the job, before any cloud step
    real_fence = uninstall_module._fence
    paused = {"n": 0}

    def fence_then_replace(db_, jid):
        paused["n"] += 1
        if paused["n"] == 1:
            # meanwhile another worker completes the same job and the admin reinstalls
            with SessionLocal() as other:
                other.execute(update(Job).where(Job.id == jid).values(status="succeeded"))
                other.execute(update(Agent).where(Agent.id == agent_id).values(status="deleted"))
                other.commit()
            res = client.post(INSTALL, json={})
            assert res.status_code == 202 and res.json()["agent"]["id"] != agent_id
            paused["new"] = res.json()["agent"]["id"]
        return real_fence(db_, jid)

    monkeypatch.setattr(uninstall_module, "_fence", fence_then_replace)
    uninstall_module.execute_uninstall_job(job_id)
    assert control.calls == [] and role_calls == []
    assert _agent(paused["new"]).status == "deploying"  # the replacement is untouched
    assert _job(job_id).status == "succeeded"  # the other worker's result stands


def test_crash_before_and_after_the_cloud_step_resumes_through_pending_jobs(client, monkeypatch):
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    resumed: list[tuple[str, str]] = []
    monkeypatch.setattr(uninstall_module, "start_uninstall_resume",
                        lambda jid: resumed.append(("uninstall", jid)) or threading.Thread())
    monkeypatch.setattr(pipeline_module, "start_deploy_async",
                        lambda jid: resumed.append(("deploy", jid)) or threading.Thread())
    assert job_id in pipeline_module.resume_pending_jobs() and ("uninstall", job_id) in resumed
    assert _status(client)["status"] == "uninstalling"  # a crash never leaks not_installed
    # crash after DeleteAgentRuntime was accepted: the job is left `running`; the resume
    # worker adopts it, finds the runtime already gone and completes idempotently
    db = SessionLocal()
    db.get(Job, job_id).status = "running"
    db.commit()
    db.close()
    _strict_stubs(monkeypatch, _RuntimeControl(missing=True), agent_id=agent_id)
    uninstall_module.execute_uninstall_job(job_id)  # a non-resume worker must not adopt it
    assert _agent(agent_id).status == "uninstalling"
    uninstall_module.execute_uninstall_job(job_id, resume=True)
    assert _agent(agent_id).status == "deleted" and _job(job_id).status == "succeeded"


def test_worker_rejects_wrong_type_wrong_workspace_and_stolen_rows(client, monkeypatch):
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    db = SessionLocal()
    deploy_job = db.query(Job).filter(Job.type == "deploy_agent").first().id
    db.close()
    uninstall_module.execute_uninstall_job(deploy_job)  # wrong type → inert
    assert _job(deploy_job).status == "queued" and control.calls == []
    db = SessionLocal()
    db.get(Job, job_id).workspace_id = "lab-2"  # wrong workspace
    db.commit()
    db.close()
    uninstall_module.execute_uninstall_job(job_id)
    assert _job(job_id).status == "failed" and "workspaces" in _job(job_id).error
    assert control.calls == [] and _agent(agent_id).status == "uninstalling"
    retry = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    _set_status(agent_id, "active")  # someone flipped the row out from under the job
    uninstall_module.execute_uninstall_job(retry)
    assert "no longer uninstalling" in _job(retry).error and control.calls == []
    assert _agent(agent_id).status == "active"


def test_uninstall_waits_for_a_running_deploy_and_repair_waits_for_uninstall(client, monkeypatch):
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    assert client.delete(f"/api/system-agents/{KEY}").json()["code"] == "agent.deploy_in_progress"
    _set_status(agent_id, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h1")
    stale = SessionLocal()
    stale_agent = stale.get(Agent, agent_id)  # loaded while still active
    _strict_stubs(monkeypatch)
    assert client.delete(f"/api/system-agents/{KEY}").status_code == 202
    with pytest.raises(AppError) as exc:  # the stale snapshot cannot steal the claim
        service._repair(stale, stale_agent, PRESET, force=True)
    assert exc.value.code == "system_agent.uninstalling"
    stale.close()
    assert _job_count() == 2  # one deploy job, one uninstall job — nothing else


# ---- release pin at job entry ---------------------------------------------------


def _spec_with(**changes):
    return {**presets.build_spec(PRESET).model_dump(), **changes}


def _other_release_spec():
    spec = presets.build_spec(PRESET).model_dump()
    env_key = presets.template_release(PRESET)["env_key"]
    return {**spec, "env": {**spec["env"], env_key: f"{VER}-{'0' * 12}"}}


@pytest.mark.parametrize("pin,spec,stages_done,expect", [
    ("missing", None, "succeeded", "no valid release pin"),
    ("malformed", None, "skipped", "no valid release pin"),
    ("stale", None, "succeeded", "queued release mismatch"),
    ("other_version", None, "succeeded", "queued release mismatch"),
    # the stored spec names another release of the template
    ("valid", _other_release_spec, "succeeded", "the stored spec pins template release"),
    # a preset's code is its template: a spec that loads a skill bundle is refused
    ("valid", lambda: _spec_with(skills=[f"s3://{BUCKET}/skills/member-skill/"]), "skipped",
     "carries no skill bundle"),
])
def test_resumed_job_fails_closed_at_entry_on_bad_pin_or_wrong_release(
    monkeypatch, pin, spec, stages_done, expect
):
    """The pipeline skips succeeded/skipped stages; the guard runs at job entry and
    requires the job's pin, the stored spec's release tag and this checkout's template to
    be one release — anything else fails before any stage."""
    fake = _S3()
    ctx, agent = _pinned_preset(monkeypatch, fake, pin=pin, spec=spec() if spec else None)
    db = SessionLocal()
    dep = db.get(pipeline_module.Deployment, ctx.deployment_id)
    dep.stages = [{**st, "status": stages_done if st["name"] in ("generate", "package")
                   else "pending"} for st in dep.stages]
    db.commit()
    db.close()
    control = _Control()
    monkeypatch.setattr(zip_runtime, "control_client", lambda _ws: control)
    for name in ("provision", "register"):
        monkeypatch.setitem(STAGES, name, lambda c, a: pytest.fail("a stage ran on a bad pin"))
    pipeline_module.execute_deploy_job(ctx.job_id)  # the real deploy stage is wired
    job = _job(ctx.job_id)
    assert job.status == "failed", job.error
    assert expect in job.error
    assert control.creates == [] and control.updates == []  # no AWS write
    assert _agent(agent.id).status == "failed" and fake.objects == {}


def test_entry_guard_accepts_the_one_release_and_a_pinned_job_runs_every_stage(monkeypatch):
    _mark_ready()
    ctx, agent = _pinned_preset(monkeypatch)
    verdict = service.assert_job_release_pinned(_job(ctx.job_id).payload, agent)
    assert verdict == {"pin": _release_pin()}
    # an agent row whose key the catalogue does not know is refused, not guessed
    stranger = _agent(agent.id)
    stranger.system_key = "another-preset"
    with pytest.raises(RuntimeError, match="unknown system preset key"):
        service.assert_job_release_pinned(_job(ctx.job_id).payload, stranger)
    # the real job entry: guard passes, every stage runs once, the preset is active
    calls: list[str] = []
    for name in ("generate", "package", "provision", "deploy", "register"):
        monkeypatch.setitem(STAGES, name, lambda c, a, n=name: calls.append(n) or
                            pipeline_module.StageResult(detail="stub"))
    pipeline_module.execute_deploy_job(ctx.job_id)
    assert calls == ["generate", "package", "provision", "deploy", "register"]
    assert _job(ctx.job_id).status == "succeeded" and _agent(agent.id).status == "active"


# ---- the preset's own grants -----------------------------------------------------------


def test_ensure_role_applies_the_preset_policy_for_system_rows():
    """A preset's role gets the statements its catalogue entry declares (`extra_iam`) on
    top of the spec-derived policy; the same spec on an ordinary row does not."""
    captured: dict = {}

    class _Iam:
        def create_role(self, **kw):
            return {"Role": {"Arn": f"arn:aws-cn:iam::111122223333:role/{kw['RoleName']}"}}

        def put_role_policy(self, **kw):
            captured[kw["PolicyName"]] = json.loads(kw["PolicyDocument"])

        def delete_role_policy(self, **kw):
            pass

    spec = presets.build_spec(PRESET)
    ctx = agent_iam.role_context(_rt_ctx())
    extra = {s["Sid"] for s in PRESET.extra_iam(ctx, spec)}
    assert extra, "the worker declares its own grants"
    agent = Agent(id="c" * 32, name=PRESET.name, method=PRESET.method, system_key=KEY,
                  spec=spec.model_dump())
    agent_iam.ensure_role(_Iam(), agent, spec, ctx)
    sids = {s["Sid"] for s in captured[f"launchpad-caps-{PRESET.name}"]["Statement"]}
    assert extra <= sids
    captured.clear()
    ordinary = Agent(id="d" * 32, name=PRESET.name, method=PRESET.method, system_key=None,
                     spec=spec.model_dump())
    agent_iam.ensure_role(_Iam(), ordinary, spec, ctx)
    plain = {s["Sid"] for s in captured[f"launchpad-caps-{PRESET.name}"]["Statement"]}
    assert not extra & plain


# ---- exclusive resume, historical role ownership


def test_two_resume_workers_only_one_runs_and_a_live_holder_blocks_adoption(client, monkeypatch):
    agent_id = _active_preset(client)
    control, role_calls = _strict_stubs(monkeypatch, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    db = SessionLocal()
    db.get(Job, job_id).status = "running"  # a crashed predecessor left it running
    db.commit()
    db.close()
    barrier = threading.Barrier(2, timeout=10)
    real_delete = control.delete_agent_runtime

    def slow_delete(agentRuntimeId):
        try:
            barrier.wait()  # hold the winner inside its first cloud step
        except threading.BrokenBarrierError:
            pass
        return real_delete(agentRuntimeId)

    control.delete_agent_runtime = slow_delete
    outcomes: list[str] = []

    def resume_worker():
        uninstall_module.execute_uninstall_job(job_id, resume=True)
        outcomes.append("ran")

    def late_worker():
        try:
            barrier.wait()  # start only once the winner is mid-step
        except threading.BrokenBarrierError:
            pass
        uninstall_module.execute_uninstall_job(job_id, resume=True)  # must be refused by the lock

    threads = [threading.Thread(target=resume_worker), threading.Thread(target=late_worker)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=20)
    assert control.calls.count(("delete", "h1")) == 1 and len(role_calls) == 1
    assert _agent(agent_id).status == "deleted" and _job(job_id).status == "succeeded"
    # an externally held lock (a live worker in another process) blocks adoption …
    agent_id2 = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id2, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h2")
    control2, role_calls2 = _strict_stubs(monkeypatch, agent_id=agent_id2)
    job2 = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    holder = uninstall_module._acquire_lock(agent_id2)
    assert holder is not None
    uninstall_module.execute_uninstall_job(job2, resume=True)
    assert control2.calls == [] and _job(job2).status == "queued"
    # … and its death (lock released) lets the resume proceed
    uninstall_module._release_lock(holder)
    uninstall_module.execute_uninstall_job(job2, resume=True)
    assert _agent(agent_id2).status == "deleted"


def test_role_cleanup_uses_installed_ownership_not_the_current_toggle(client, monkeypatch):
    agent_id = _active_preset(client)
    control, deleted = _strict_stubs(monkeypatch, agent_id=agent_id)
    # the operator flips per-agent roles OFF after the install
    import app.core.config as config_module
    monkeypatch.setattr(config_module, "get_settings",
                        lambda: _settings(per_agent_execution_roles=False))
    monkeypatch.setattr(uninstall_module, "get_settings",
                        lambda: _settings(per_agent_execution_roles=False), raising=False)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(job_id)
    assert deleted == [agent_iam.role_name_for(PRESET.name, agent_id)]
    assert _agent(agent_id).status == "deleted"


def test_role_that_is_not_this_installations_is_never_deleted(client, monkeypatch):
    agent_id = _active_preset(client)
    name = agent_iam.role_name_for(PRESET.name, agent_id)
    foreign = _Iam({name: {"Arn": f"arn:aws-cn:iam::111122223333:role/{name}",
                           "Tags": [{"Key": agent_iam.MANAGED_TAG_KEY, "Value": "someone-else"}]}})
    control, _ = _strict_stubs(monkeypatch, iam=foreign)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(job_id)
    assert foreign.deleted == [] and name in foreign.roles
    assert _job(job_id).status == "failed" and "not this installation's role" in _job(job_id).error
    assert _agent(agent_id).status == "uninstalling"
    # the shared workspace role is refused even if it were tagged
    shared_name = agent_iam.role_name_for(PRESET.name, agent_id)
    shared = _Iam({shared_name: {"Arn": READY_RESOURCES["execution_role_arn"],
                                 "Tags": [{"Key": agent_iam.MANAGED_TAG_KEY, "Value": agent_id}]}})
    _strict_stubs(monkeypatch, iam=shared)
    retry = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(retry)
    assert shared.deleted == [] and "shared workspace role" in _job(retry).error


def test_carried_progress_is_only_trusted_for_the_same_resource_id(client, monkeypatch):
    agent_id = _active_preset(client)
    control, _ = _strict_stubs(monkeypatch, role_ok=False, agent_id=agent_id)
    first = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(first)
    assert _job(first).payload["progress"]["runtime"]["resource_id"] == "h1"
    _set_status(agent_id, "uninstalling",
               "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h9")
    control2, _ = _strict_stubs(monkeypatch, agent_id=agent_id)
    retry = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    assert _job(retry).payload["progress"]["runtime"]["resource_id"] == "h1"  # carried …
    uninstall_module.execute_uninstall_job(retry)
    assert ("delete", "h9") in control2.calls  # … but re-run because the id differs
    assert _agent(agent_id).status == "deleted"


# ---- queued retry behind a retiring predecessor's lock ------------------------


def test_queued_retry_waits_for_the_retiring_predecessor_and_then_runs_once(client, monkeypatch):
    """The failed attempt commits its failure BEFORE it releases the lock; an operator
    can request the retry inside that window. The retry's worker must wait (bounded)
    for the release and then run exactly once — no restart, no manual state."""
    agent_id = _active_preset(client)
    control, deleted = _strict_stubs(monkeypatch, role_ok=False, agent_id=agent_id)
    monkeypatch.setattr(uninstall_module, "_lock_sleep", lambda s: time.sleep(0.01))
    monkeypatch.setattr(uninstall_module, "LOCK_WAIT_S", 10)
    failed_committed = threading.Event()
    release_predecessor = threading.Event()
    real_release = uninstall_module._release_lock

    def retiring_release(fd):
        # the predecessor has already committed its failure; hold the lock until told
        if fd is not None and not release_predecessor.is_set():
            failed_committed.set()
            release_predecessor.wait(timeout=10)
        real_release(fd)

    monkeypatch.setattr(uninstall_module, "_release_lock", retiring_release)
    first = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    predecessor = threading.Thread(target=uninstall_module.execute_uninstall_job, args=(first,))
    predecessor.start()
    assert failed_committed.wait(timeout=10)
    assert _job(first).status == "failed"  # visible failure, lock still held

    # the operator retries inside the window: a distinct queued attempt
    launched: list[str] = []
    monkeypatch.setattr(system_router, "start_uninstall_async", launched.append)
    retry = client.delete(f"/api/system-agents/{KEY}").json()
    assert retry["started"] is True and retry["attempt"] == 2 and launched == [retry["job_id"]]
    good_iam = _Iam(_owned_role(agent_id))
    monkeypatch.setattr(aws_clients, "client",
                        lambda name, ws, **kw: good_iam if name == "iam" else pytest.fail(name))
    worker = threading.Thread(target=uninstall_module.execute_uninstall_job,
                              args=(retry["job_id"],))
    worker.start()
    time.sleep(0.1)
    assert _job(retry["job_id"]).status == "queued"  # waiting behind the retiring lock
    release_predecessor.set()
    predecessor.join(timeout=10)
    worker.join(timeout=15)
    assert _job(retry["job_id"]).status == "succeeded" and _agent(agent_id).status == "deleted"
    assert good_iam.deleted == [agent_iam.role_name_for(PRESET.name, agent_id)]
    assert control.calls.count(("delete", "h1")) == 1  # runtime step carried, not repeated
    db = SessionLocal()
    assert db.query(Job).filter(Job.type == service.UNINSTALL_JOB_TYPE).count() == 2
    db.close()


def test_queued_retry_that_times_out_stays_queued_and_the_next_request_relaunches_it(
    client, monkeypatch
):
    agent_id = _active_preset(client)
    control, _ = _strict_stubs(monkeypatch, agent_id=agent_id)
    monkeypatch.setattr(uninstall_module, "LOCK_WAIT_S", 0)
    monkeypatch.setattr(uninstall_module, "_lock_sleep", lambda s: None)
    launched: list[str] = []
    monkeypatch.setattr(system_router, "start_uninstall_async", launched.append)
    holder = uninstall_module._acquire_lock(agent_id)  # a live predecessor in another process
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    uninstall_module.execute_uninstall_job(job_id)  # bounded wait expires → gives up
    assert _job(job_id).status == "queued" and control.calls == []
    again = client.delete(f"/api/system-agents/{KEY}").json()
    assert again["job_id"] == job_id and again["started"] is False
    assert launched == [job_id, job_id]  # the repeated request relaunches the queued job
    uninstall_module._release_lock(holder)
    uninstall_module.execute_uninstall_job(job_id)
    assert _job(job_id).status == "succeeded" and _agent(agent_id).status == "deleted"
    # a RUNNING job is never relaunched by a repeated request
    agent_id2 = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id2, "active", "arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/h2")
    launched.clear()
    job2 = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    db = SessionLocal()
    db.get(Job, job2).status = "running"
    db.commit()
    db.close()
    assert client.delete(f"/api/system-agents/{KEY}").json()["started"] is False
    assert launched == [job2]


# ---- one live waiter per job -------------------------------------------------


def _hold_predecessor_lock(monkeypatch):
    """A real failed predecessor that holds its flock after committing the failure until
    told to release — the window in which an operator can already retry."""
    failed_committed = threading.Event()
    release = threading.Event()
    real_release = uninstall_module._release_lock

    def retiring_release(fd):
        if fd is not None and not release.is_set():
            failed_committed.set()
            release.wait(timeout=15)
        real_release(fd)

    monkeypatch.setattr(uninstall_module, "_release_lock", retiring_release)
    return failed_committed, release


def _use_real_starter(monkeypatch):
    monkeypatch.setattr(system_router, "start_uninstall_async",
                        uninstall_module.start_uninstall_async)


def test_repeated_deletes_on_a_queued_retry_share_one_waiting_worker(client, monkeypatch):
    agent_id = _active_preset(client)
    control, _ = _strict_stubs(monkeypatch, role_ok=False, agent_id=agent_id)
    monkeypatch.setattr(uninstall_module, "_lock_sleep", lambda s: time.sleep(0.01))
    monkeypatch.setattr(uninstall_module, "LOCK_WAIT_S", 15)
    failed_committed, release = _hold_predecessor_lock(monkeypatch)
    first = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    predecessor = threading.Thread(target=uninstall_module.execute_uninstall_job, args=(first,))
    predecessor.start()
    assert failed_committed.wait(timeout=10) and _job(first).status == "failed"

    _use_real_starter(monkeypatch)  # the REAL route + starter from here on
    good_iam = _Iam(_owned_role(agent_id))
    monkeypatch.setattr(aws_clients, "client",
                        lambda name, ws, **kw: good_iam if name == "iam" else pytest.fail(name))
    # Count the job's own worker threads (named ``uninstall-<job8>`` by _launch),
    # not the whole process: TestClient/AnyIO portal threads come and go around
    # every request, so a bare active_count() delta is flaky.
    def uninstall_workers() -> list[str]:
        return sorted(t.name for t in threading.enumerate()
                      if t.name.startswith("uninstall-") and t.is_alive())

    before = uninstall_workers()
    responses = [client.delete(f"/api/system-agents/{KEY}").json() for _ in range(12)]
    retry_job = responses[0]["job_id"]
    assert responses[0]["started"] is True and retry_job != first
    assert all(r["job_id"] == retry_job and r["started"] is False for r in responses[1:])
    waiter = uninstall_module.live_worker(retry_job)
    assert waiter is not None and waiter.is_alive()
    assert len(uninstall_module._WORKERS) == 1  # exactly one tracked worker for the job
    after = uninstall_workers()
    # one waiting thread for the retry job, not twelve — by identity, with evidence
    assert after.count(f"uninstall-{retry_job[:8]}") == 1, after
    assert len(after) - len(before) <= 1, (before, after)
    assert _job(retry_job).status == "queued"  # still waiting behind the retiring lock
    db = SessionLocal()
    assert db.query(Job).filter(Job.type == service.UNINSTALL_JOB_TYPE).count() == 2
    db.close()

    release.set()
    predecessor.join(timeout=10)
    waiter.join(timeout=20)
    assert _job(retry_job).status == "succeeded" and _agent(agent_id).status == "deleted"
    assert good_iam.deleted == [agent_iam.role_name_for(PRESET.name, agent_id)]
    assert control.calls.count(("delete", "h1")) == 1  # no duplicate cloud effect
    assert uninstall_module.live_worker(retry_job) is None
    assert retry_job not in uninstall_module._WORKERS


def test_expired_waiter_is_cleared_and_the_next_request_wakes_one_fresh_worker(client, monkeypatch):
    agent_id = _active_preset(client)
    control, _ = _strict_stubs(monkeypatch, agent_id=agent_id)
    _use_real_starter(monkeypatch)
    # a controllable clock: the waiter parks in _lock_sleep until the test advances
    # time past the bound, so "expiry" is deterministic rather than a real timeout
    from types import SimpleNamespace

    clock = {"now": 1000.0}
    parked = threading.Event()
    advance = threading.Event()

    def lock_sleep(_s):
        parked.set()
        advance.wait(timeout=10)

    monkeypatch.setattr(uninstall_module, "time",
                        SimpleNamespace(monotonic=lambda: clock["now"], sleep=time.sleep))
    monkeypatch.setattr(uninstall_module, "LOCK_WAIT_S", 15)
    monkeypatch.setattr(uninstall_module, "_lock_sleep", lock_sleep)
    holder = uninstall_module._acquire_lock(agent_id)  # a live holder elsewhere
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    assert parked.wait(timeout=10)
    first_worker = uninstall_module.live_worker(job_id)
    assert first_worker is not None
    clock["now"] += 100  # the bounded wait expires …
    advance.set()
    first_worker.join(timeout=10)  # … and the worker gives up
    assert _job(job_id).status == "queued" and control.calls == []
    assert job_id not in uninstall_module._WORKERS  # registry cleared on exit
    parked.clear()
    advance.clear()

    again = [client.delete(f"/api/system-agents/{KEY}").json() for _ in range(5)]
    assert all(r["job_id"] == job_id and r["started"] is False for r in again)
    assert parked.wait(timeout=10)
    second_worker = uninstall_module.live_worker(job_id)
    assert second_worker is not None and second_worker is not first_worker
    assert len(uninstall_module._WORKERS) == 1  # the five requests coalesced again
    uninstall_module._release_lock(holder)
    advance.set()  # the waiter re-checks the lock and now acquires it
    second_worker.join(timeout=20)
    assert _job(job_id).status == "succeeded" and _agent(agent_id).status == "deleted"
    assert control.calls.count(("delete", "h1")) == 1
    assert job_id not in uninstall_module._WORKERS


def test_start_failure_leaves_no_registry_entry_and_terminal_jobs_stay_inert(client, monkeypatch):
    agent_id = _active_preset(client)
    control, _ = _strict_stubs(monkeypatch, agent_id=agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    real_start = threading.Thread.start
    calls = {"n": 0}

    def failing_start(self):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("can't start new thread")
        return real_start(self)

    monkeypatch.setattr(threading.Thread, "start", failing_start)
    with pytest.raises(RuntimeError, match="start new thread"):
        uninstall_module.start_uninstall_async(job_id)
    assert job_id not in uninstall_module._WORKERS  # no dead placeholder
    worker = uninstall_module.start_uninstall_async(job_id)  # the next attempt launches
    worker.join(timeout=20)
    assert _job(job_id).status == "succeeded" and job_id not in uninstall_module._WORKERS
    # terminal job: both entrypoints run inert and leave the registry clean
    for starter in (uninstall_module.start_uninstall_async,
                    uninstall_module.start_uninstall_resume):
        t = starter(job_id)
        t.join(timeout=10)
    assert control.calls.count(("delete", "h1")) == 1 and job_id not in uninstall_module._WORKERS


def test_concurrent_callers_coalesce_on_one_worker(client, monkeypatch):
    agent_id = _active_preset(client)
    control, _ = _strict_stubs(monkeypatch, agent_id=agent_id)
    monkeypatch.setattr(uninstall_module, "LOCK_WAIT_S", 15)
    monkeypatch.setattr(uninstall_module, "_lock_sleep", lambda s: time.sleep(0.01))
    holder = uninstall_module._acquire_lock(agent_id)
    job_id = client.delete(f"/api/system-agents/{KEY}").json()["job_id"]
    barrier = threading.Barrier(8, timeout=10)
    threads_seen: list[threading.Thread] = []
    seen_lock = threading.Lock()

    def caller():
        barrier.wait()
        t = uninstall_module.start_uninstall_async(job_id)
        with seen_lock:
            threads_seen.append(t)

    callers = [threading.Thread(target=caller) for _ in range(8)]
    for c in callers:
        c.start()
    for c in callers:
        c.join(timeout=10)
    assert len({id(t) for t in threads_seen}) == 1  # every caller got the same worker
    assert len(uninstall_module._WORKERS) == 1
    uninstall_module._release_lock(holder)
    threads_seen[0].join(timeout=20)
    assert _job(job_id).status == "succeeded" and control.calls.count(("delete", "h1")) == 1


# ---------------------------------------------------------------------------
# the spec is the catalogue's: stored leftovers converge, races share one job
# ---------------------------------------------------------------------------

KIMI = "modelgw.kimi-k3"  # another model id of the stand-in catalogue


def _spec_of(agent_id: str) -> dict:
    return dict(_agent(agent_id).spec)


def _rewrite_spec(agent_id: str, **changes) -> None:
    """A stored spec that differs from the catalogue's."""
    db = SessionLocal()
    try:
        agent = db.get(Agent, agent_id)
        spec = dict(agent.spec)
        for key, value in changes.items():
            if value is None:
                spec.pop(key, None)
            else:
                spec[key] = value
        agent.spec = spec
        db.commit()
    finally:
        db.close()


def test_execution_role_authorizes_the_model_provider_key_exchange():
    spec = presets.build_spec(PRESET)
    ctx = agent_iam.role_context(_rt_ctx())
    doc = agent_iam.policy_document(spec, ctx)
    api_key = next(s for s in doc["Statement"] if s["Sid"] == "ModelCredentialApiKey")
    # the grant covers this environment's `launchpad-*-<env>` provider family — the
    # spec names a model, never a credential
    assert ctx.arn("bedrock-agentcore", "token-vault/default/apikeycredentialprovider/"
                  "launchpad-*-t1") in api_key["Resource"]
    # the preset still deploys on its own role, never the shared one
    settings = get_settings()
    with pytest.raises(RuntimeError):
        service.require_dedicated_role(
            Agent(name=PRESET.name, method=PRESET.method, system_key=KEY),
            READY_RESOURCES["execution_role_arn"], _rt_ctx(), settings,
        )


def test_a_stored_spec_that_is_an_administrators_edit_converges(client):
    """A preset row whose stored settings (prompt, loop limits, knowledge bases) are an
    administrator's edit, not the catalogue's. The worker's template never reads them; a
    row that carries such values is simply not this build's spec, so the next bodiless
    repair re-publishes it on the catalogue's — and says nothing changed afterwards."""
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    expected = presets.build_spec(PRESET).model_dump()
    assert _spec_of(agent_id) == expected
    assert client.post(INSTALL, json={}).json()["changed"] is False
    _rewrite_spec(agent_id, system_prompt="edited by an administrator", max_iterations=7,
                  timeout_seconds=123,
                  knowledge_bases=[{"kb_id": "KB123ABC", "name": "kb", "description": ""}])
    repaired = client.post(INSTALL, json={})
    assert repaired.status_code == 202 and repaired.json()["changed"] is True
    assert _spec_of(agent_id) == expected
    _set_status(agent_id, "active")
    assert client.post(INSTALL, json={}).json()["changed"] is False


# ---------------------------------------------------------------------------
# races through the REAL route, separate DB sessions
# ---------------------------------------------------------------------------


def _finish_job(res_json: dict, agent_id: str) -> None:
    """Run the pipeline's own completion for an accepted job (row back to active)."""
    from app.deployer.pipeline import _finish

    db = SessionLocal()
    try:
        _finish(db, res_json["job_id"], res_json["deployment_id"], agent_id, error=None)
    finally:
        db.close()


def _race_two(client, bodies: list[dict], monkeypatch) -> list:
    """Two real requests that both pass the pre-claim checks before either claims:
    a barrier inside ``_release_pin`` holds each until the other arrives.

    Both requests are issued inside ONE ``with client:`` context held by the
    controlling thread. A context-less ``TestClient`` opens a separate AnyIO portal
    (its own event loop) per concurrent call, and FastAPI 0.139's lazily built
    ``IncludedRouter`` route-candidate cache is not safe across two loops racing to
    fill it: one request can be answered 404 before the router matches, leaving the
    other alone at the barrier (``BrokenBarrierError`` after 15 s). One context ⇒
    one loop routes both requests; the handlers still run as separate AnyIO service
    workers with their own SQL sessions, so the claim race itself is unchanged. The
    app has no lifespan handler — entering the context starts nothing (temp DB and
    the AWS/network guards stay in force).
    """
    real = service._release_pin
    barrier = threading.Barrier(2)
    arrivals: list[float] = []

    def together(preset):
        pin = real(preset)
        arrivals.append(time.monotonic())
        barrier.wait(timeout=15)
        return pin

    monkeypatch.setattr(service, "_release_pin", together)
    results: list = [None, None]
    errors: list[str] = [None, None]  # type: ignore[list-item]

    def run(i: int) -> None:
        try:
            results[i] = client.post(INSTALL, json=bodies[i])
        except Exception as exc:  # noqa: BLE001 — surfaced in the assertion below
            errors[i] = f"{type(exc).__name__}: {exc}"

    threads = [threading.Thread(target=run, args=(i,), name=f"race-{i}") for i in range(2)]
    with client:  # one portal / event loop for both concurrent requests
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)
    diagnostics = {
        "bodies": bodies,
        "arrivals_at_barrier": len(arrivals),
        "errors": errors,
        "statuses": [r.status_code if r is not None else None for r in results],
        "responses": [r.text[:300] if r is not None else None for r in results],
    }
    assert not any(errors), diagnostics
    assert all(r is not None for r in results), diagnostics
    assert len(arrivals) == 2, diagnostics  # both really met at the barrier
    return results


def test_two_first_installs_coalesce_on_one_job(client, monkeypatch):
    _mark_ready()
    results = _race_two(client, [{}, {}], monkeypatch)
    assert sorted(r.status_code for r in results) == [202, 202]
    assert {r.json()["job_id"] for r in results} == {results[0].json()["job_id"]}
    assert sorted(r.json()["changed"] for r in results) == [False, True]
    assert sorted(r.json()["created"] for r in results) == [False, True]
    assert len(_rows(system_key=KEY)) == 1 and _job_count() == 1


def test_two_forced_repairs_of_an_active_row_share_one_job(client, monkeypatch):
    """Both requests pass the pre-claim checks before either claims: the compare-and-set
    admits one, the other adopts its job — never two update jobs for one click each."""
    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    results = _race_two(client, [{"force": True}, {"force": True}], monkeypatch)
    assert sorted(r.status_code for r in results) == [202, 202], [r.text for r in results]
    assert {r.json()["job_id"] for r in results} == {results[0].json()["job_id"]}
    assert sorted(r.json()["changed"] for r in results) == [False, True]
    assert _job_count() == 2 and _agent(agent_id).status == "deploying"


# ── preset snapshot catalog version + the Settings warning ──
@pytest.mark.litellm
def test_preset_status_exposes_the_catalog_version_and_the_behind_warning(client):
    from app.models.ledger import Deployment
    from app.schemas.agent import catalog_version
    from app.services import model_registry

    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    db = SessionLocal()
    try:
        current = model_registry.stamp(db)
        st = _status(client)
        # the deploy job is stubbed in this suite (no generate stage ran) → no pin yet, and
        # a row without a pin never raises the banner
        assert st["catalog_version"] == {"installed": None, "current": catalog_version()}
        assert service.catalog_snapshot_warnings(db) == []
        dep = (db.query(Deployment).filter(Deployment.agent_id == agent_id)
               .order_by(Deployment.started_at.desc()).first())
        dep.catalog_version = current  # what the generate stage writes (test_catalog_hint)
        db.commit()
        st = _status(client)
        assert st["catalog_version"] == {"installed": current, "current": catalog_version()}
        assert service.catalog_snapshot_warnings(db) == []
        # a credential registration is audit-only: it must not make the preset look behind
        from datetime import UTC, datetime

        from app.models.model_registry import ModelProvider
        from app.services import model_credential

        sf = db.query(ModelProvider).filter_by(name="litellm").one()
        model_credential.record_registered_key(
            db, sf, version=2, modified_at=datetime(2026, 10, 14, 12, 0, tzinfo=UTC),
            created=False, rotated=True, actor="bootstrap")
        assert model_registry.list_changes(db, limit=1)[0].operation == "provider.credential"
        assert model_registry.stamp(db) == current == catalog_version()
        assert service.catalog_snapshot_warnings(db) == []
        assert _status(client)["catalog_version"] == {"installed": current,
                                                      "current": current}
        # provider / model probe rows (what two admin Probe clicks journal) are
        # audit-only as well — the preset must not look behind after them
        from app.models.model_registry import Model

        kimi = db.query(Model).filter_by(model_id="modelgw.kimi-k3").one()
        model_registry._journal(db, "provider.probe", "admin", sf.id,
                                {"probe": {"state": "never"}}, {"probe": {"state": "ok"}})
        model_registry._journal(db, "model.probe", "admin", kimi.id,
                                {"tools": True}, {"tools": True})
        db.commit()
        assert [c.operation for c in model_registry.list_changes(db, limit=2)] == [
            "model.probe", "provider.probe"]
        assert model_registry.stamp(db) == current == catalog_version()
        assert service.catalog_snapshot_warnings(db) == []
        assert _status(client)["catalog_version"] == {"installed": current,
                                                      "current": current}
        dep.catalog_version = current - 1
        db.commit()
        st = _status(client)
        assert st["catalog_version"]["installed"] == current - 1
        [warning] = service.catalog_snapshot_warnings(db)
        assert warning["code"] == "preset_snapshot_behind"
        assert warning["detail"]["installed"] == current - 1
        assert warning["detail"]["current"] == current and warning["detail"]["preset_key"] == KEY
        assert f"v{current - 1}" in warning["message"] and f"v{current}" in warning["message"]
        # the message names the real console path (there is no "System agents" page)
        assert warning["message"].endswith(
            "open New agent → System presets and repair the snapshot")
        assert "System agents" not in warning["message"]
        # the producer is what `model_registry.warnings` appends (installed by create_app)
        model_registry.add_warning_producer(service.catalog_snapshot_warnings)
        codes = [w["code"] for w in model_registry.warnings(db)]
        assert codes.count("preset_snapshot_behind") == 1
    finally:
        db.close()


def test_status_current_and_catalog_behind_read_one_source_in_a_stale_process(
    client, no_real_deploy
):
    """`catalog_version.current` on the status read and
    the `(installed, current)` of `catalog_behind` (banner, `snapshot_behind`, the repair
    decision) come from ONE source, `service.current_catalog_version` (the ledger stamp).
    The in-process snapshot is not that source: a process whose snapshot lags the ledger (a
    second process wrote; the 30 s refresher not run yet) would answer "current v<N-1>" next
    to `snapshot_behind: true` — model-registry.md §9 says the behind signals never disagree."""
    from app.models.ledger import Deployment
    from app.schemas import model_catalog
    from app.schemas.agent import catalog_version
    from app.services import model_registry

    _mark_ready()
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    db = SessionLocal()
    try:
        current = model_registry.stamp(db)
        dep = (db.query(Deployment).filter(Deployment.agent_id == agent_id)
               .order_by(Deployment.started_at.desc(), Deployment.id.desc()).first())
        dep.catalog_version = current - 1
        db.commit()
        # this process's snapshot lags the ledger by one version (the second-process shape)
        fresh = model_catalog.current()
        model_catalog.publish(model_catalog.Catalog(
            version=current - 1, providers=fresh.providers, models=fresh.models,
            workspace_disabled=fresh.workspace_disabled, revision=fresh.revision - 1))
        assert int(catalog_version()) == current - 1
        st = _status(client)
        assert st["catalog_version"] == {"installed": current - 1, "current": current}
        assert st["snapshot_behind"] is True
        assert service.catalog_behind(db, db.get(Agent, agent_id)) == (current - 1, current)
        assert service.current_catalog_version(db) == current
        [warning] = service.catalog_snapshot_warnings(db)
        assert warning["detail"]["current"] == st["catalog_version"]["current"]
    finally:
        model_registry.refresh(db)
        db.close()


def test_repair_republishes_when_the_pinned_catalog_is_behind_the_stamp(
    client, no_real_deploy
):
    """a bodiless install / repair of an ACTIVE preset whose latest deployment
    pinned an OLDER model catalog than the ledger's is a re-publish (202, job, `changed`),
    not the "already current" no-op — no `force` needed; `snapshot_behind` on the status
    read is the same verdict. An equal or newer pin with an unchanged spec stays a no-op."""
    from app.models.ledger import Deployment
    from app.services import model_registry

    def latest_deployment(agent_id: str) -> Deployment:
        return (db.query(Deployment).filter(Deployment.agent_id == agent_id)
                .order_by(Deployment.started_at.desc(), Deployment.id.desc()).first())

    _mark_ready()
    first = client.post(INSTALL, json={}).json()
    agent_id, first_job = first["agent"]["id"], first["job_id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    db = SessionLocal()
    try:
        current = model_registry.stamp(db)
        # no pin yet (the stubbed job ran no generate stage): never behind, a no-op
        assert _status(client)["snapshot_behind"] is False
        same = client.post(INSTALL, json={})
        assert same.status_code == 200 and same.json()["changed"] is False
        assert same.json()["preset"]["snapshot_behind"] is False and _job_count() == 1

        # pinned at the current stamp → equal → still a no-op
        dep = latest_deployment(agent_id)
        dep.catalog_version = current
        db.commit()
        assert _status(client)["snapshot_behind"] is False
        assert client.post(INSTALL, json={}).status_code == 200 and _job_count() == 1

        # a NEWER pin (another process published) is not behind either
        dep.catalog_version = current + 1
        db.commit()
        assert _status(client)["snapshot_behind"] is False
        assert client.post(INSTALL, json={}).status_code == 200 and _job_count() == 1

        # behind: installed v10, stamp v20
        dep.catalog_version = current - 1
        db.commit()
        st = _status(client)
        assert st["snapshot_behind"] is True and st["status"] == "active"
        assert st["catalog_version"]["installed"] == current - 1
        assert [w["detail"]["agent_id"] for w in service.catalog_snapshot_warnings(db)] == [
            agent_id]
        repaired = client.post(INSTALL, json={})  # the card's "Repair snapshot": no force
        assert repaired.status_code == 202, repaired.text
        body = repaired.json()
        assert body["changed"] is True and body["created"] is False
        assert body["job_id"] not in (None, first_job) and _job_count() == 2
        assert body["job_id"] in no_real_deploy  # the claim winner launched it
        assert body["preset"]["status"] == "deploying"
        job = db.get(Job, body["job_id"])
        reason = f"catalog snapshot behind v{current - 1} < v{current}"
        assert job.payload["mode"] == "update"
        assert job.payload["repair_reason"] == reason and job.payload["note"] == reason
        assert "preset_bundle" in job.payload  # the release pin still rides along
        db.expire_all()
        assert db.get(Agent, agent_id).status == "deploying"
        # repeated clicks while the repair runs coalesce onto the same job
        again = client.post(INSTALL, json={})
        assert again.status_code == 202 and again.json()["job_id"] == body["job_id"]
        assert again.json()["changed"] is False and _job_count() == 2

        # the repair's own deployment carries no pin yet (stubbed job) → the verdict clears
        _set_status(agent_id, "active", RUNTIME_ARN)
        db.expire_all()
        assert latest_deployment(agent_id).id == body["deployment_id"]
        assert _status(client)["snapshot_behind"] is False
        assert service.catalog_snapshot_warnings(db) == []
        settled = client.post(INSTALL, json={})
        assert settled.status_code == 200 and settled.json()["changed"] is False
        assert _job_count() == 2
    finally:
        db.close()


def test_warning_producers_are_fail_soft(client):
    from app.services import model_registry

    def boom(db):
        raise RuntimeError("ledger locked")

    model_registry.add_warning_producer(boom)
    db = SessionLocal()
    try:
        assert isinstance(model_registry.warnings(db), list)  # no raise
    finally:
        db.close()


# ── a canary still naming the preset blocks the uninstall ────────────────────


def test_uninstall_is_409_agent_in_use_while_a_canary_names_the_preset(client):
    """The create path refuses presets as canary arms (`system-managed`), so only a stored row
    can name one — and it must still block: the uninstall would tear down the Runtime the
    canary routes to (the orphan shape of a canary on a deleted agent)."""
    from app.optimization.models import RuntimeCanary

    agent_id = _active_preset(client)
    db = SessionLocal()
    try:
        row = RuntimeCanary(
            name="legacy", workspace_id=DEFAULT_WORKSPACE_ID, status="running", stage="traffic",
            champion_agent_id="someone-else", champion_agent_name="x",
            challenger_agent_id=agent_id, challenger_agent_name="preset",
        )
        db.add(row)
        db.commit()
        canary_id = row.id
    finally:
        db.close()

    res = client.delete(f"/api/system-agents/{KEY}")
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "agent.in_use"
    assert [c["id"] for c in res.json()["detail"]["canaries"]] == [canary_id]
    assert _rows(system_key=KEY)[0].status == "active"  # the claim was never taken
    assert _job_count() == 1  # the install job only — no uninstall job queued

    db = SessionLocal()
    try:
        db.get(RuntimeCanary, canary_id).status = "cleaned"
        db.commit()
    finally:
        db.close()
    assert client.delete(f"/api/system-agents/{KEY}").status_code == 202


# ---------------------------------------------------------------------------
# Presets FOLLOW the model-defaults page
# ---------------------------------------------------------------------------


def _set_role(name: str, model_id: str | None) -> None:
    """Move (or reset) a platform model role the way the console's Model roles tab does."""
    from app.services import model_roles

    db = SessionLocal()
    try:
        if model_id is None:
            model_roles.clear_override(db, name, "ops")
        else:
            model_roles.set_override(db, name, model_id, "ops")
    finally:
        db.close()


def _job_payload(job_id: str) -> dict:
    db = SessionLocal()
    try:
        return dict(db.get(Job, job_id).payload or {})
    finally:
        db.close()


def test_preset_model_follows_the_agent_default_role():
    from app.schemas.agent import agent_default_model_id

    # the suite environment's role value → the resolved model
    assert PRESET.resolved_model_id() == agent_default_model_id() == DEFAULT_MODEL_ID
    assert presets.build_spec(PRESET).model_id == DEFAULT_MODEL_ID
    # the administrator moves the role on the model-defaults page → resolved per call
    _set_role("agent_default", KIMI)
    assert PRESET.resolved_model_id() == KIMI
    assert presets.build_spec(PRESET).model_id == KIMI


def test_install_takes_the_role_model(client):
    _mark_ready()
    _set_role("agent_default", KIMI)
    before = _status(client)
    assert before["model_id"] is None and before["default_changed"] is False
    res = client.post(INSTALL, json={})
    assert res.status_code == 202, res.text
    agent_id = res.json()["agent"]["id"]
    assert _spec_of(agent_id)["model_id"] == KIMI
    _set_status(agent_id, "active", RUNTIME_ARN)
    status = _status(client)
    assert status["model_id"] == KIMI and status["default_changed"] is False


def test_role_change_after_install_flags_default_changed_and_repair_applies_it(client):
    _mark_ready()
    first = client.post(INSTALL, json={}).json()
    agent_id, first_job = first["agent"]["id"], first["job_id"]
    assert _spec_of(agent_id)["model_id"] == DEFAULT_MODEL_ID
    _set_status(agent_id, "active", RUNTIME_ARN)
    # nothing moved: a bodiless repair is a no-op and the card shows no note
    same = client.post(INSTALL, json={})
    assert same.status_code == 200 and same.json()["changed"] is False
    assert _status(client)["default_changed"] is False

    # the administrator moves the agent default on the model-defaults page
    _set_role("agent_default", KIMI)
    status = _status(client)
    assert status["default_changed"] is True
    assert status["model_id"] == DEFAULT_MODEL_ID  # the installed spec, not the role
    assert status["can_repair"] is True and status["snapshot_behind"] is False

    # the "Repair" click: bodiless, the SERVER re-publishes
    repaired = client.post(INSTALL, json={})
    assert repaired.status_code == 202 and repaired.json()["changed"] is True, repaired.text
    assert repaired.json()["job_id"] != first_job and _job_count() == 2
    payload = _job_payload(repaired.json()["job_id"])
    assert payload["mode"] == "update"
    assert payload["repair_reason"] == f"model default changed {DEFAULT_MODEL_ID} -> {KIMI}"
    assert _spec_of(agent_id)["model_id"] == KIMI
    assert repaired.json()["preset"]["default_changed"] is False
    _set_status(agent_id, "active")
    after = _status(client)
    assert (after["model_id"], after["default_changed"]) == (KIMI, False)
    # and the preset stays current until the role moves again
    assert client.post(INSTALL, json={}).status_code == 200
    _set_role("agent_default", None)  # reset: back to the env / yaml value
    assert _status(client)["default_changed"] is True
    assert client.post(INSTALL, json={}).status_code == 202
    assert _spec_of(agent_id)["model_id"] == DEFAULT_MODEL_ID


def test_plan_judges_follow_the_judge_role():
    from app.evaluation.plan import contract as plan
    from app.schemas.agent import judge_default_model_id

    assert plan.default_judge_model() == judge_default_model_id() == DEFAULT_MODEL_ID
    judge_entry = {"kind": "judge", "key": "quality", "title": "Quality judge",
                   "name": "quality_judge",
                   "instructions": "Rate the answer against the rubric."}
    derived_entry = {"kind": "derived", "key": "helpful", "title": "Helpfulness",
                     "name": "helpful", "base_evaluator_id": "Builtin.Helpfulness"}
    judge, derived = plan.JudgeEvaluator(**judge_entry), plan.DerivedEvaluator(**derived_entry)
    assert judge.model_id == derived.model_id == DEFAULT_MODEL_ID
    _set_role("judge", KIMI)  # the model-defaults page, no restart
    assert plan.default_judge_model() == KIMI
    judge, derived = plan.JudgeEvaluator(**judge_entry), plan.DerivedEvaluator(**derived_entry)
    assert judge.model_id == derived.model_id == KIMI
    # an entry naming its own judge keeps it
    explicit = plan.JudgeEvaluator(**judge_entry, model_id=DEFAULT_MODEL_ID)
    assert explicit.model_id == DEFAULT_MODEL_ID


def test_a_process_without_the_role_snapshot_resolves_the_ledger_roles(client):
    """The bootstrap CLI (`make bootstrap` → `install_preset(EVAL_WORKER)`) never calls
    `model_roles.load_overrides`; without the ledger read it would resolve
    `agent_default` to the env value and re-publish the preset on it."""
    from app.services import model_roles

    _mark_ready()
    _set_role("agent_default", KIMI)
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    assert _spec_of(agent_id)["model_id"] == KIMI
    _set_status(agent_id, "active", RUNTIME_ARN)
    model_roles.reset_overrides()  # = a fresh process: snapshot empty, ledger row present
    assert PRESET.resolved_model_id() == DEFAULT_MODEL_ID  # without the ledger read
    db = SessionLocal()
    try:
        row = db.get(Workspace, DEFAULT_WORKSPACE_ID)
        outcome = service.install_preset(db, row, PRESET)
        assert outcome.changed is False and _spec_of(agent_id)["model_id"] == KIMI
        assert _job_count() == 1  # no re-publish
        assert PRESET.resolved_model_id() == KIMI  # the ledger's override is loaded now
        # the status read judges `default_changed` on the ledger's roles too
        model_roles.reset_overrides()
        assert _status(client)["default_changed"] is False
    finally:
        db.close()


def test_a_preset_install_is_refused_while_the_agent_default_role_has_no_model(
        client, unset_model_roles):
    """Models are registered but nobody chose the `agent_default` role: the preset's spec
    has no model to name. The install is refused with the code that names the Model roles
    tab — nothing is deployed on a model that does not exist — and goes through once an
    administrator has chosen one."""
    _mark_ready()
    assert PRESET.resolved_model_id() == ""
    res = client.post(INSTALL, json={})
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "system_agent.not_publishable"
    assert "model.default_unset" in res.text and "Model roles" in res.text
    assert _rows(system_key=KEY) == [] and _job_count() == 0
    # a model cannot be named in the request (the spec is the catalogue's) …
    assert client.post(INSTALL, json={"model_id": KIMI}).status_code == 422
    assert _job_count() == 0
    # … the way out is the Model roles tab
    _set_role("agent_default", KIMI)
    installed = client.post(INSTALL, json={})
    assert installed.status_code == 202, installed.text
    assert _spec_of(installed.json()["agent"]["id"])["model_id"] == KIMI


def test_a_repair_is_refused_too_while_the_role_has_no_model_and_changes_nothing(
        client, unset_model_roles):
    """The same verdict on an installed preset whose role lost its model: the active row
    keeps its spec and no job is queued, forced or not."""
    _mark_ready()
    _set_role("agent_default", KIMI)
    agent_id = client.post(INSTALL, json={}).json()["agent"]["id"]
    _set_status(agent_id, "active", RUNTIME_ARN)
    before = _spec_of(agent_id)
    _set_role("agent_default", None)
    assert PRESET.resolved_model_id() == ""
    for body in ({}, {"force": True}):
        res = client.post(INSTALL, json=body)
        assert res.status_code == 422, res.text
        assert res.json()["code"] == "system_agent.not_publishable"
        assert "model.default_unset" in res.text
    assert _spec_of(agent_id) == before and _agent(agent_id).status == "active"
    assert _job_count() == 1
