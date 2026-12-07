"""An administrator's 运行监控 is this environment's, not the cloud account's.

The spans log is the account's: every environment there writes into it. A member's lists,
dashboard and by-id reads are attributed to the agents of this workspace
(`services/observability_access.py`). An environment's console is not the place to read
another environment's telemetry, whoever asks.

So an administrator is not asked WHOSE a conversation is, but is asked whether it is this
environment's — its service must be an agent the workspace's ledger records (deleted ones
included), the same record that decides for a member. The dashboard follows
because it is computed from the lists; the dataset entrances and the log-source pickers
follow the same rule. Only the open console (sign-in off, a local operator who holds the
account's own credentials) stays unrestricted.
"""

from datetime import UTC, datetime

import pytest

import app.evaluation.pipeline_routers as pipeline_routers
from app.core.db import SessionLocal
from app.evaluation.models import EvalPipeline
from app.services import observability as obs
from tests import test_conversation_privacy as cp
from tests.test_conversation_privacy import (
    EXTERNAL,
    FOREIGN_SERVICE,
    FOREIGN_SID,
    SERVICE,
    SID,
    _foreign_provenance,
    _from_sessions,
    _lists,
    _transcript,
)

app, admin, world, mode = cp.app, cp.admin, cp.world, cp.mode
FOREIGN_TRACE = "f" * 32


@pytest.fixture
def account(world, monkeypatch):
    """The account's spans log also holds another environment's session and trace."""
    foreign = {"trace_id": FOREIGN_TRACE, "service": FOREIGN_SERVICE, "agent": FOREIGN_SERVICE,
               "session_id": FOREIGN_SID, "status": "ok"}
    sessions = [*obs.list_sessions()["sessions"], dict(foreign)]
    traces = [*obs.list_traces()["traces"], dict(foreign)]
    monkeypatch.setattr(obs, "list_sessions",
                        lambda *a, **k: {"sessions": [dict(r) for r in sessions]})
    monkeypatch.setattr(obs, "list_traces",
                        lambda *a, **k: {"traces": [dict(r) for r in traces]})
    trace_of = obs.get_trace

    def get_trace(trace_id, *args, **kwargs):
        if trace_id == FOREIGN_TRACE:
            return {"meta": {"trace_id": trace_id, "service": FOREIGN_SERVICE,
                             "session_id": FOREIGN_SID, "session_ids": [FOREIGN_SID]},
                    "spans": [{"span_id": "s1", "name": "their turn"}], "tree": []}
        return trace_of(trace_id, *args, **kwargs)

    monkeypatch.setattr(obs, "get_trace", get_trace)
    _foreign_provenance(monkeypatch, world)
    answer = obs.run_insights_queries

    def insights(queries, *args, **kwargs):
        out = answer(queries, *args, **kwargs)
        for key, query in queries.items():
            if FOREIGN_TRACE in query:
                out[key] = [{"service": FOREIGN_SERVICE, "record_count": "1",
                             "attributed_count": "1", "service_count": "1"}]
        return out

    monkeypatch.setattr(obs, "run_insights_queries", insights)
    return world


@pytest.mark.parametrize("who", ["carol", "admin"])
def test_an_administrator_lists_this_environments_sessions_and_traces(account, mode, who):
    client = getattr(account, who)
    listed = _lists(client)
    assert FOREIGN_SID not in listed["sessions"] | listed["traces"], listed
    # every conversation of the environment is still theirs to read, whoever opened it
    assert {SID, cp.BEA_SID, cp.V1_SID, EXTERNAL} <= listed["sessions"]


@pytest.mark.parametrize("who", ["carol", "admin"])
def test_another_environments_session_is_not_found_by_id_for_an_administrator(
    account, mode, who
):
    client = getattr(account, who)
    for path in (f"/api/observability/sessions/{FOREIGN_SID}",
                 f"/api/observability/sessions/{FOREIGN_SID}/transcript",
                 f"/api/observability/traces/{FOREIGN_TRACE}"):
        response = client.get(path)
        assert response.status_code == 404, (path, response.status_code, response.text)
    previews = client.post("/api/observability/session-previews",
                           json={"sessions": [{"session_id": FOREIGN_SID}]})
    assert previews.json()["previews"] == [
        obs.transcript_preview(FOREIGN_SID, {"available": False, "reason": "not_found"})]
    scored = client.post(f"/api/observability/sessions/{FOREIGN_SID}/evaluate",
                         json={"evaluator_ids": ["Builtin.Helpfulness"]})
    assert scored.status_code == 404, scored.text
    # … and the environment's own are opened
    assert client.get(f"/api/observability/sessions/{SID}").status_code == 200
    assert client.get(f"/api/observability/traces/{cp.TRACE}").status_code == 200


def test_the_dashboard_counts_no_other_environments_trace_for_an_administrator(account, mode):
    listed = _lists(account.carol)
    body = account.carol.get("/api/observability/dashboard?force=true")
    assert body.status_code == 200, body.text
    assert body.json()["tiles"]["traces"]["total"] == len(listed["traces"])
    assert FOREIGN_SERVICE not in body.text


def test_an_administrator_gathers_no_other_environments_session(account, mode, monkeypatch):
    read: list[str] = []

    def detail(session_id, *_a):
        read.append(session_id)
        return {"session_id": session_id, "summary": {"agent": "legacy-agent"},
                "transcript": _transcript(session_id)}

    monkeypatch.setattr(pipeline_routers, "_read_session_detail", detail)
    refused = _from_sessions(account.carol, "from-elsewhere", FOREIGN_SID)
    assert refused.status_code == 422, refused.text
    assert read == []
    gathered = _from_sessions(account.carol, "from-here", SID, EXTERNAL)
    assert gathered.status_code == 201 and gathered.json()["added"] == 2, gathered.text
    # a pipeline run scans the environment's sessions
    monkeypatch.setattr(pipeline_routers, "_spawn", lambda fn: fn())
    created = account.carol.post("/api/eval/pipelines", json={
        "name": "pipe-carol-scope", "source": {"range": "24h", "max_sessions": 20},
        "output": {"dataset_name": "pipe-carol-scope-out"}})
    assert account.carol.post(
        f"/api/eval/pipelines/{created.json()['id']}/run").status_code == 202
    db = SessionLocal()
    try:
        run = dict(db.get(EvalPipeline, created.json()["id"]).last_run)
    finally:
        db.close()
    assert (run["error"], run["scanned"]) == (None, 5), run
    assert FOREIGN_SID not in read


def test_the_log_source_pickers_name_this_environments_services_and_groups(
    account, monkeypatch
):
    resource_id = "legacy_agent-abcdefghij"
    ours = f"/aws/bedrock-agentcore/runtimes/{resource_id}-DEFAULT"

    def log_groups(_logs, pattern=None):
        return {"log_groups": [{"name": name, "created_at": None, "retention_days": None,
                                "stored_bytes": 1}
                               for name in (ours, "aws/spans", "/aws/another-environment/app")],
                "truncated": False}

    monkeypatch.setattr(pipeline_routers.log_streams, "list_log_groups", log_groups)
    monkeypatch.setattr(pipeline_routers.log_streams, "services_from_rows",
                        lambda rows, resolve, scopes: [
                            {"service_name": name, "agent": resolve(name) and resolve(name).name}
                            for name in (SERVICE, FOREIGN_SERVICE)])
    monkeypatch.setattr(pipeline_routers.WorkspaceContext, "client",
                        lambda self, name: object(), raising=False)
    groups = account.carol.get("/api/eval/log-groups")
    assert groups.status_code == 200, groups.text
    assert [g["name"] for g in groups.json()["log_groups"]] == [ours, "aws/spans"]
    services = account.carol.get("/api/eval/log-services")
    assert services.status_code == 200, services.text
    assert [s["service_name"] for s in services.json()["services"]] == [SERVICE]
    refused = account.carol.get(
        f"/api/eval/log-sessions?service_name={FOREIGN_SERVICE}&log_group=aws/spans")
    assert refused.status_code == 404, refused.text
    foreign_group = account.carol.get(
        f"/api/eval/log-sessions?service_name={SERVICE}&log_group=/aws/another-environment/app")
    assert foreign_group.status_code == 404, foreign_group.text


def test_an_evaluation_over_another_environments_logs_is_not_started(account):
    source = {"service_name": FOREIGN_SERVICE,
              "log_group_names": ["/aws/another-environment/app"]}
    run = account.carol.post("/api/eval/runs", json={
        "log_source": source, "evaluators": ["Builtin.Helpfulness"], "lookback_hours": 1})
    assert run.status_code == 422, run.text
    assert run.json()["code"] == "run.log_source_not_in_environment"
    online = account.carol.post("/api/eval/online", json={
        "log_source": source, "evaluators": ["Builtin.Helpfulness"]})
    assert online.status_code == 422, online.text
    assert online.json()["code"] == "online_eval.log_source_not_in_environment"


# ── the rest of the administrator's scope ───────────────────────────────────


def test_an_administrators_run_names_no_other_environments_session(account):
    """A run over NAMED sessions hands the worker their ids, and the worker reads the
    account's spans log by id: an administrator's ids are asked where they come from."""
    body = {"agent_id": account.agent, "session_ids": [FOREIGN_SID],
            "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0}
    refused = account.carol.post("/api/eval/runs", json=body)
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "run.sessions_not_in_environment"
    assert refused.json()["detail"]["session_ids"] == [FOREIGN_SID]
    # the environment's own conversations are not refused for that reason
    own = account.carol.post("/api/eval/runs", json={**body, "session_ids": [SID, EXTERNAL]})
    assert own.json().get("code") != "run.sessions_not_in_environment", own.text


def test_a_service_that_only_ends_like_one_of_ours_is_not_ours(account):
    from app.evaluation import log_sources

    db = SessionLocal()
    try:
        sources = log_sources.EnvironmentSources(db, "default")
        assert sources.service(SERVICE) and sources.service("legacy_agent")
        assert not sources.service("x_legacy_agent.DEFAULT")
        assert not sources.service(FOREIGN_SERVICE) and not sources.service(None)
    finally:
        db.close()
    refused = account.carol.get(
        "/api/eval/log-sessions?service_name=x_legacy_agent.DEFAULT&log_group=aws/spans")
    assert refused.status_code == 404, refused.text
    # … and the service picker queries no other log group of the account
    groups = account.carol.get("/api/eval/log-services?log_group=/aws/another-environment/app")
    assert groups.status_code == 404, groups.text


def test_a_standing_online_evaluation_over_another_environments_logs_stops(account):
    """A stored configuration over another environment's logs is not resumed, and the
    scheduler reads nothing for it — the configuration is marked failed with the reason."""
    from app.core.config import get_settings
    from app.evaluation import online_scheduler
    from app.evaluation.models import OnlineEvalConfig
    from app.services.workspace import context_for_workspace
    from tests.test_visibility import _add

    _add(OnlineEvalConfig(agent_id="", agent_name="", config_id="oc-foreign",
                          config_arn="arn:oc-foreign", name="over-their-logs",
                          service_name=FOREIGN_SERVICE,
                          log_group="/aws/another-environment/app",
                          log_groups=["/aws/another-environment/app"],
                          execution_status="DISABLED", created_by=None))
    resumed = account.carol.post("/api/eval/online/oc-foreign/resume")
    assert resumed.status_code == 422, resumed.text
    assert resumed.json()["code"] == "online_eval.log_source_not_in_environment"
    asked: list[object] = []
    db = SessionLocal()
    try:
        row = db.query(OnlineEvalConfig).filter(OnlineEvalConfig.config_id == "oc-foreign").one()
        report = online_scheduler.TickReport()
        online_scheduler._scan(
            db, row, context_for_workspace("default"), datetime.now(UTC), get_settings(),
            lambda *a, **k: asked.append(a) or {"scan": []}, report)
        assert asked == [] and report.failed_configs == ["oc-foreign"]
        db.refresh(row)
        assert row.status == "FAILED" and "not this environment" in (row.failure_reason or "")
    finally:
        db.close()
