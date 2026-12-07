"""A model role nobody chose follows the `agent_default` role.

An environment installed by the guide has one chat model registered and two roles chosen
(`agent_default`, `embedding`). Every feature that reads another chat role — the evaluation
judge, the failure detector, the persona actor, the prompt optimiser, memory extraction —
would find it empty if it read the role's own field: a run created with an empty judge, a
plan whose judges fail their checks, long-term memory that extracts nothing. The rule is one
function,
`model_roles.value`; this file holds it and the entrances to it:

* the four cases of a run's judge (role chosen or not × judge named or not), under the
  guide's environment and under one with no role at all;
* what else reads a role: the online configuration, the canary, score now, a re-run, the
  plan generation, the extraction model of a deployed agent;
* the last resort — not even `agent_default` chosen: each entrance refuses before it does
  anything, naming the role (`model.default_unset`).
"""

from types import SimpleNamespace

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.evaluation import judge_budget
from app.evaluation.models import EvalDataset, EvalRun, OnlineEvalConfig
from app.services import embedding_backend, model_roles
from tests.evaluation.test_runs_flow import make_agent, stub_environment, wait_terminal
from tests.model_fixtures import GW_GLM, GW_KIMI

UNSET = "model.default_unset"
FOLLOWERS = ("judge", "failure_detection", "actor", "prompt_opt", "memory_extract")


def _target(db):
    agent = make_agent(db)
    dataset = EvalDataset(workspace_id=DEFAULT_WORKSPACE_ID, name="mini",
                          items=[{"prompt": "2+2?"}])
    db.add(dataset)
    db.commit()
    return agent.id, dataset.id


def _body(agent_id, dataset_id, **extra):
    return {"agent_id": agent_id, "dataset_id": dataset_id,
            "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0, **extra}


def _run_count() -> int:
    with SessionLocal() as db:
        return db.query(EvalRun).count()


def _set_role(name: str, model_id: str | None) -> None:
    with SessionLocal() as db:
        if model_id is None:
            model_roles.clear_override(db, name, "ops")
        else:
            model_roles.set_override(db, name, model_id, "ops")


def _refused(res, role="judge"):
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["code"] == UNSET
    # the answer names the role and the tab where it is chosen
    assert model_roles.LABELS[role] in body["message"] and "Model roles" in body["message"]
    assert body["detail"]["role"] == role
    return body


# ── the rule ──────────────────────────────────────────────────────────────────────


def test_a_role_nobody_chose_uses_the_agent_default_model(guide_model_roles):
    for name in FOLLOWERS:
        assert model_roles.own(name) == ""
        assert model_roles.value(name) == model_roles.resolve(name) == GW_GLM, name
        assert model_roles.follows(name) == "agent_default"
    # an empty judge fallback means "no retry", and stays that
    assert model_roles.value("judge_fallback") == ""
    assert model_roles.follows("judge_fallback") is None
    assert model_roles.follows("agent_default") is None and model_roles.follows("embedding") is None
    # the followers move with the role they follow …
    _set_role("agent_default", GW_KIMI)
    assert [model_roles.value(name) for name in FOLLOWERS] == [GW_KIMI] * len(FOLLOWERS)
    # … until one is chosen for itself, and again once that choice is reset
    _set_role("judge", GW_GLM)
    assert model_roles.value("judge") == GW_GLM and model_roles.follows("judge") is None
    assert model_roles.value("actor") == GW_KIMI
    _set_role("judge", None)
    assert model_roles.value("judge") == GW_KIMI and model_roles.follows("judge") == "agent_default"


def test_the_roles_view_says_which_roles_follow(client, guide_model_roles):
    rows = {r["role"]: r for r in client.get("/api/model-defaults").json()["roles"]}
    assert rows["agent_default"]["model_id"] == GW_GLM and rows["agent_default"]["follows"] is None
    for name in FOLLOWERS:
        assert rows[name]["model_id"] == GW_GLM and rows[name]["follows"] == "agent_default", name
        assert rows[name]["default"] == "" and rows[name]["overridden_by"] is None
    assert rows["judge_fallback"]["model_id"] == "" and rows["judge_fallback"]["follows"] is None
    assert rows["embedding"]["follows"] is None


def test_no_reader_of_a_role_spells_the_rule_out_itself():
    """Every read of a role's Settings field goes through `model_roles`: a reader that reads
    the field itself gets "" for a role that follows, and the feature fails in its job."""
    import re
    from pathlib import Path

    app_dir = Path(model_roles.__file__).resolve().parents[1]
    fields = [r.field for r in model_roles.ROLES]
    pattern = re.compile(r"(?:\bsettings|\))\.(" + "|".join(fields) + r")\b")
    allowed = {"services/model_roles.py", "core/config.py"}
    found = sorted(
        f"{path.relative_to(app_dir)}:{number}"
        for path in app_dir.rglob("*.py") if str(path.relative_to(app_dir)) not in allowed
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line) and not line.lstrip().startswith("#")
    )
    assert found == []


@pytest.mark.committed_judge_calibrations
def test_a_followed_judge_is_nobodys_choice_and_still_says_whether_it_was_measured(
        client, guide_model_roles):
    """The 409 of the judge role is for a judge an administrator names. Following asks
    nothing and journals no acceptance — and the row still carries the calibration of the
    model in effect."""
    put = client.put("/api/settings/model-roles/agent_default", json={"model_id": GW_KIMI})
    assert put.status_code == 200, put.text  # no acceptance asked for the judge that follows
    judge = next(r for r in client.get("/api/model-defaults").json()["roles"]
                 if r["role"] == "judge")
    assert judge["follows"] == "agent_default" and judge["model_id"] == GW_KIMI
    assert judge["calibration"]["model_id"] == GW_KIMI
    if judge["calibration"]["state"] == "uncalibrated":
        named = client.put("/api/settings/model-roles/judge", json={"model_id": GW_KIMI})
        assert named.status_code == 409 and named.json()["code"] == "model_role.judge_uncalibrated"


# ── a run's judge: role chosen or not × judge named or not ────────────────────────


@pytest.mark.parametrize("named", [None, GW_KIMI])
def test_judge_role_chosen(client, monkeypatch, named):
    with SessionLocal() as db:
        agent_id, dataset_id = _target(db)
    stub_environment(monkeypatch)
    extra = {"judge_model_id": named} if named else {}
    res = client.post("/api/eval/runs", json=_body(agent_id, dataset_id, **extra))
    assert res.status_code == 201, res.text
    assert res.json()["judge_model_id"] == (named or GW_GLM)
    assert wait_terminal(client, res.json()["id"])["status"] == "completed"


@pytest.mark.parametrize("named", [None, GW_KIMI])
def test_judge_role_not_chosen_in_the_guides_environment(
        client, monkeypatch, guide_model_roles, named):
    """No judge role: a named judge is used, and without one the run is judged by the
    `agent_default` model — created and completed, not refused."""
    with SessionLocal() as db:
        agent_id, dataset_id = _target(db)
    env, _ = stub_environment(monkeypatch)
    extra = {"judge_model_id": named} if named else {}
    res = client.post("/api/eval/runs", json=_body(agent_id, dataset_id, **extra))
    assert res.status_code == 201, res.text
    assert res.json()["judge_model_id"] == (named or GW_GLM)
    assert res.json()["judge_inference"]["model_id"] == (named or GW_GLM)
    assert wait_terminal(client, res.json()["id"])["status"] == "completed"
    (job,) = env.submitted
    assert job.spec["judge_model_id"] == (named or GW_GLM)


def test_no_role_at_all_and_a_judge_named_runs_on_the_named_model(
        client, monkeypatch, unset_model_roles):
    with SessionLocal() as db:
        agent_id, dataset_id = _target(db)
    stub_environment(monkeypatch)
    res = client.post("/api/eval/runs", json=_body(agent_id, dataset_id, judge_model_id=GW_GLM))
    assert res.status_code == 201, res.text
    assert res.json()["judge_model_id"] == GW_GLM
    assert wait_terminal(client, res.json()["id"])["status"] == "completed"


def test_no_role_at_all_and_no_judge_named_is_refused_before_any_run_exists(
        client, monkeypatch, unset_model_roles):
    with SessionLocal() as db:
        agent_id, dataset_id = _target(db)
    env, calls = stub_environment(monkeypatch)
    body = _refused(client.post("/api/eval/runs", json=_body(agent_id, dataset_id)))
    assert "judge_model_id" in body["message"] and body["detail"]["follows"] == "agent_default"
    assert _run_count() == 0 and env.submitted == [] and calls["n"] == 0


@pytest.mark.empty_registry
def test_a_fresh_environment_without_any_model_says_to_register_one(
        client, monkeypatch, unset_model_roles):
    with SessionLocal() as db:
        agent_id, dataset_id = _target(db)
    stub_environment(monkeypatch)
    res = client.post("/api/eval/runs", json=_body(agent_id, dataset_id))
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "model.none_registered"
    assert "Model Providers" in res.json()["message"]
    assert _run_count() == 0


# ── what else scores with the role ────────────────────────────────────────────────


def test_the_guides_environment_evaluates_everywhere(client, monkeypatch, guide_model_roles):
    """The other entrances of the evaluation centre on the role that follows: an online
    configuration pins the model, an analysis and its failure detector get it, a persona
    re-run gets its actor, a recommendation its optimiser."""
    with SessionLocal() as db:
        agent_id, _ = _target(db)
    stub_environment(monkeypatch)
    monkeypatch.setattr("app.evaluation.online._log_group_exists", lambda *a, **k: True)
    online = client.post("/api/eval/online", json={
        "agent_id": agent_id, "mode": "scores", "evaluators": ["Builtin.Helpfulness"],
        "sampling_percentage": 10, "enable_on_create": False})
    assert online.status_code == 201, online.text
    assert online.json()["judge_model_id"] == GW_GLM
    assert judge_budget.judge_inference()["model_id"] == GW_GLM
    assert judge_budget.failure_detection_inference()["model_id"] == GW_GLM
    from app.evaluation.plan import contract
    from app.optimization.providers import registry

    assert contract.default_judge_model() == GW_GLM  # the judges a generated plan drafts
    assert registry.default_model_id() == GW_GLM


def test_insights_need_the_judge_too(client, monkeypatch, unset_model_roles):
    with SessionLocal() as db:
        agent_id, _ = _target(db)
    stub_environment(monkeypatch)
    res = client.post("/api/eval/runs", json={
        "agent_id": agent_id, "mode": "insights", "evaluators": [],
        "session_ids": ["s" * 40], "wait_seconds": 0})
    _refused(res)
    assert _run_count() == 0


def test_a_run_whose_evaluators_call_no_judge_of_the_run_is_not_refused(unset_model_roles):
    """Trajectory matchers, code evaluators and a custom judge with its own model do not
    read the run's judge: the rule asks for one only when something will use it."""
    own = [{"id": "Builtin.TrajectoryExactOrderMatch"},
           {"id": "ev_code", "definition": "code", "lambda_arn": "x"},
           {"id": "ev_judge", "definition": "judge", "model_id": GW_KIMI}]
    assert judge_budget.reads_run_judge(own) is False
    judge_budget.require_run_judge(None, needed=judge_budget.reads_run_judge(own))
    assert judge_budget.reads_run_judge([*own, {"id": "Builtin.Helpfulness"}]) is True
    with pytest.raises(AppError) as exc:
        judge_budget.require_run_judge(None, needed=True)
    assert exc.value.code == UNSET and exc.value.status_code == 422


def test_a_rerun_of_a_run_without_a_recorded_judge_is_refused_the_same_way(
        client, monkeypatch, unset_model_roles):
    """`POST /runs/{id}/rerun` judges with the source's model; a source that recorded none
    (created while no role had a model) falls back to the role like a new run."""
    with SessionLocal() as db:
        agent_id, dataset_id = _target(db)
    stub_environment(monkeypatch)
    created = client.post("/api/eval/runs", json=_body(agent_id, dataset_id, judge_model_id=GW_GLM))
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    assert wait_terminal(client, run_id)["status"] == "completed"
    with SessionLocal() as db:
        db.get(EvalRun, run_id).judge_model_id = ""
        db.commit()
    _refused(client.post(f"/api/eval/runs/{run_id}/rerun", json={}))
    assert _run_count() == 1


def test_an_online_configuration_is_refused_while_no_role_has_a_model(
        client, monkeypatch, unset_model_roles):
    """An online configuration pins the judge when it is created; with no model to pin it
    would sample conversations it cannot score."""
    with SessionLocal() as db:
        agent_id, _ = _target(db)
    stub_environment(monkeypatch)
    monkeypatch.setattr("app.evaluation.online._log_group_exists", lambda *a, **k: True)
    res = client.post("/api/eval/online", json={
        "agent_id": agent_id, "mode": "scores", "evaluators": ["Builtin.Helpfulness"],
        "sampling_percentage": 10, "enable_on_create": True})
    _refused(res)
    with SessionLocal() as db:
        assert db.query(OnlineEvalConfig).count() == 0


def test_a_runtime_canary_is_refused_while_no_role_has_a_model(unset_model_roles):
    """Each arm's online configuration pins the role's model: the canary's create asks
    where it validates its evaluators, before any row or endpoint."""
    from app.optimization.canary_routers import _validate_evaluators

    req = SimpleNamespace(online_evaluators=["Builtin.Helpfulness"], primary_evaluator=None)
    with SessionLocal() as db, pytest.raises(AppError) as exc:
        _validate_evaluators(req, db, SimpleNamespace(id=DEFAULT_WORKSPACE_ID))
    assert exc.value.code == UNSET and exc.value.status_code == 422


def test_a_canary_round_is_refused_before_any_session_is_assigned(unset_model_roles):
    from app.optimization import traffic

    ws = SimpleNamespace(resources={"artifacts_bucket": "b"})
    with SessionLocal() as db, pytest.raises(AppError) as exc:
        traffic.plan(ws, {"id": "a", "resource_id": "rt-1"}, [("s1", "hello")],
                     SimpleNamespace(), evaluators=["Builtin.Helpfulness"], db=db)
    assert exc.value.code == UNSET


def test_scoring_one_session_now_is_refused_once_not_per_evaluator(unset_model_roles):
    from app.services import observability

    with pytest.raises(AppError) as exc:
        observability.evaluate_session(
            "s" * 40, "24h", ["Builtin.Helpfulness"],
            SimpleNamespace(id=DEFAULT_WORKSPACE_ID))
    assert exc.value.code == UNSET


# ── the plan generation ───────────────────────────────────────────────────────────


def test_a_plan_generation_is_refused_up_front_while_no_role_has_a_model(
        client, unset_model_roles):
    """The plan is written by the `agent_default` model and its judges take the `judge`
    role: with neither, the generation is refused before it starts (it could only fail its
    own checks)."""
    with SessionLocal() as db:
        agent_id, _ = _target(db)
    res = client.post("/api/eval/plan-sources", json={
        "agent_id": agent_id, "should_do": "answer arithmetic questions briefly",
        "must_not": "invent facts"})
    _refused(res, role="agent_default")
    assert client.get("/api/eval/plan-sources").json().get("sources", []) == []


# ── long-term memory ──────────────────────────────────────────────────────────────


def test_the_extraction_model_of_the_guides_environment_is_the_agent_default(guide_model_roles):
    """What a deployed agent's environment and the hub's own extraction messages carry."""
    block = embedding_backend.extract_model_block()
    assert block is not None and block["model_id"] == GW_GLM


def test_long_term_memory_is_refused_at_publish_while_no_model_can_extract(unset_model_roles):
    from app.schemas.agent import AgentSpec
    from app.services import method_validation

    def spec(long_term: bool) -> AgentSpec:
        return AgentSpec(name="mem-agent", method="zip_runtime", model_id=GW_GLM,
                         system_prompt="x", memory={"short_term": True, "long_term": long_term})

    assert embedding_backend.extract_model_block() is None
    ws = SimpleNamespace(id=DEFAULT_WORKSPACE_ID, resources={})
    with SessionLocal() as db:
        method_validation.require_known_references(db, ws, spec(False))
        with pytest.raises(AppError) as exc:
            method_validation.require_known_references(db, ws, spec(True))
    assert exc.value.code == UNSET and exc.value.detail["role"] == "memory_extract"
    assert "Memory extraction" in exc.value.message
