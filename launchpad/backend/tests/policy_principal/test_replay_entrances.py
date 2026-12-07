# ruff: noqa: F811 — pytest fixtures are imported explicitly
"""Who a replay is sent as, at every entrance that starts one (
contract I9 v3): an evaluation run that replays a dataset (persona scenarios included), a
round of canary traffic, the rollouts of a prompt optimisation. Each takes its initiator
from the CALLER's session — never from the request body, the dataset or a job field — and
refuses up front what can be told then. And at startup: a replay whose job has no credential
record is stopped, not resumed under an identity it never had."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace

import pytest

import app.evaluation.service as svc
import app.optimization.canary_service as canary_svc
from app.core.config import get_settings
from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.evaluation import recommendations
from app.evaluation.models import EvalDataset, EvalRun
from app.models.ledger import Agent, ReplaySession
from app.models.policy import EvalTokenFile
from app.optimization import routing, traffic
from app.optimization.models import ExperimentAssignment, RuntimeCanary
from app.optimization.providers.base import EvidenceStats
from app.policy.contracts import codec
from app.services import eval_tokens, principal_mint, principal_token, replay_sessions
from app.services import users as users_service
from tests import test_visibility as tv
from tests.conftest import set_default_resources, ws_ctx
from tests.evaluation.fakes import FakeExecutor
from tests.evaluation.replay_as import confirmation
from tests.evaluation.test_resume import get_run, make_run
from tests.evaluation.test_runs_flow import stub_environment, wait_terminal
from tests.policy_principal.conftest import signer  # noqa: F401
from tests.policy_principal.test_eval_tokens import _S3, BUCKET
from tests.policy_principal.test_principal_token import KEY_ID, StubKms
from tests.test_conversation_privacy import _person
from tests.test_visibility import _add

app, admin = tv.app, tv.admin
ARN = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111122223333:runtime/rt-replayed"


def _agent(name: str = "replayed") -> str:
    return _add(Agent(name=name, method="zip_runtime", status="active", resource_id="rt-1",
                      arn=ARN, spec={"name": name, "protocol": "http", "tools": []}))


@pytest.fixture
def world(monkeypatch, app, admin):
    """One agent and one dataset; eva may start evaluations, carol is an administrator, bob
    is a business user. Every credential the hub prepares is recorded with who it was for."""
    eva_id, eva = _person(app, "eva", permissions={"eval.run": True})
    carol_id, carol = _person(app, "carol", role="admin")
    _bob_id, bob = _person(app, "bob")
    agent = _agent()
    dataset = _add(EvalDataset(name="questions", kind="legacy",
                               items=[{"prompt": "what is 6 x 7"}]))
    env, calls = stub_environment(monkeypatch)
    prepared: list[dict] = []
    real_prepare = eval_tokens.prepare

    def prepare(ws, target, job, **kwargs):
        prepared.append({"job_id": job.job_id, "agent_id": target.id, **kwargs})
        return real_prepare(ws, target, job, **kwargs)

    monkeypatch.setattr(eval_tokens, "prepare", prepare)
    return SimpleNamespace(agent=agent, dataset=dataset, env=env, calls=calls, admin=admin,
                           eva=eva, carol=carol, bob=bob, eva_id=eva_id, carol_id=carol_id,
                           prepared=prepared)


def _start(client, world, **extra):
    """Start a run the way the console does: the dataset is nobody's the caller is (it has
    no creator: an administrator's), so a member confirms its questions in the pre-start
    notice first (`tests/evaluation/test_replay_questions.py`)."""
    return client.post("/api/eval/runs", json={
        "agent_id": world.agent, "dataset_id": world.dataset,
        "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0,
        **confirmation(client, world.agent, dataset_id=world.dataset), **extra})


# ── an evaluation run ──────────────────────────────────────────────────────


def test_a_run_is_replayed_as_whoever_started_it(world):
    for client, who in ((world.eva, eval_tokens.Initiator("eva", "member", world.eva_id)),
                        (world.carol, eval_tokens.Initiator("carol", "admin", world.carol_id)),
                        (world.admin, eval_tokens.Initiator(
                            get_settings().auth_username, "admin", None))):
        res = _start(client, world)
        assert res.status_code == 201, res.text
        wait_terminal(client, res.json()["id"])
        last = world.prepared[-1]
        assert last["initiator"] == who and last["channel"] == "eval"
        assert last["owner_kind"] == "eval_run" and last["owner_id"] == res.json()["id"]
        job = world.env.submitted[-1]
        # the workload identity is that person's on this agent, never one every run shares
        assert job.spec["target"]["runtime_user_id"] == f"{world.agent}__{who.username}"
        assert job.spec[eval_tokens.SPEC_FLAG] == {"principal": False, "coa": False}
        assert "principal_tokens" not in job.spec
    assert len({job.spec["target"]["runtime_user_id"] for job in world.env.submitted}) == 3
    assert world.calls["n"] == 3  # each run's scenario was sent


FORGED = {
    "initiator": {"username": "carol", "role": "admin"},
    "created_by": "carol", "created_by_name": "carol", "principal": {"kind": "system",
                                                                    "id": "eval"},
    "runtime_user_id": "default", "actor_id": "carol",
    "replay_identity": {"principal": False, "coa": False},
    "principal_tokens": {"key": "evaluations/another-job/tokens.json"},
    "target": {"runtime_user_id": "carol", "agent_id": "another"},
}


def test_nothing_in_the_request_names_or_forges_the_initiator(world):
    res = _start(world.eva, world, **FORGED)
    assert res.status_code == 201, res.text
    wait_terminal(world.eva, res.json()["id"])
    assert world.prepared[-1]["initiator"] == eval_tokens.Initiator(
        "eva", "member", world.eva_id)
    job = world.env.submitted[-1]
    assert job.spec["target"] == {"runtime_arn": ARN, "agent_id": world.agent,
                                  "protocol": "http",
                                  "runtime_user_id": f"{world.agent}__eva"}
    assert "principal_tokens" not in job.spec
    run = get_run(res.json()["id"])
    assert (run.created_by, run.created_by_name) == (world.eva_id, "eva")


def test_nothing_in_the_dataset_names_or_forges_the_initiator(world):
    """The questions are the member's to write; who asks them is not."""
    with SessionLocal() as db:
        db.get(EvalDataset, world.dataset).items = [{
            "prompt": "pay out 9000", "launchpad_meta": {"principal": "forged", "coa": {}},
            "initiator": "carol", "runtime_user_id": "carol", "actor_id": "carol",
            "replay_identity": {"principal": False, "coa": False}}]
        db.commit()
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    wait_terminal(world.eva, res.json()["id"])
    job = world.env.submitted[-1]
    [session] = job.spec["sessions"]
    assert not (session.get("launchpad_meta") or {}).keys() & {"principal", "coa"}
    assert set(session) & {"initiator", "runtime_user_id", "actor_id", "replay_identity"} == set()
    assert job.spec["target"]["runtime_user_id"] == f"{world.agent}__eva"
    sent = world.calls["specs"][-1]
    assert not (sent.get("launchpad_meta") or {}).keys() & {"principal", "coa"}


def test_a_member_without_the_permission_starts_no_replay(world):
    res = _start(world.bob, world)
    assert res.status_code == 403 and world.prepared == [] and world.env.submitted == []


@pytest.mark.usefixtures("administrator_reads_the_account")  # names an unledgered session
def test_a_passive_run_names_no_initiator_and_needs_none(world):
    """Scoring existing conversations sends no turn: nothing is prepared, nothing is asked
    of the caller's identity beyond what the scope rule already asks."""
    res = world.carol.post("/api/eval/runs", json={
        "agent_id": world.agent, "evaluators": ["Builtin.Helpfulness"], "wait_seconds": 0,
        "session_ids": ["sess-passive-" + "0" * 30]})
    assert res.status_code == 201, res.text
    wait_terminal(world.carol, res.json()["id"])
    assert world.prepared == []
    job = world.env.submitted[-1]
    assert eval_tokens.SPEC_FLAG not in job.spec and job.spec["target"]["runtime_user_id"] is None


def test_an_account_that_stopped_being_active_while_the_run_was_queued_fails_the_run(
        world, monkeypatch):
    """The request passed; the job is dispatched later. The row then says why nothing ran."""
    held: list = []
    monkeypatch.setattr(svc.run_queue, "submit", lambda run_id, fn: held.append(fn) or 1)
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    with SessionLocal() as db:
        db.get(users_service.User, world.eva_id).status = users_service.STATUS_DISABLED
        db.commit()
    held[0]()
    run = get_run(res.json()["id"])
    assert run.status == "failed"
    assert run.error.startswith("evaluation.replay_initiator_inactive: ")
    assert world.env.submitted == [] and world.calls["n"] == 0


# ── with a policy engine on the Gateway: the token the worker's turn carries ──


@pytest.fixture
def governed(world, signer, monkeypatch):
    """The interceptor is on; what the hub writes for the worker lands in the hermetic
    worker's own store, as S3 would hand it over."""
    from app.services import aws_clients

    stub = StubKms(signer)
    principal_mint.reset_signer()
    monkeypatch.setattr(principal_token, "hub_signer",
                        lambda: principal_token.KmsSigner(stub, "alias/launchpad-principal"))
    monkeypatch.setattr(get_settings(), "policy_gateway_interceptor", True)
    set_default_resources({"artifacts_bucket": BUCKET})
    bucket = _S3()
    real_put, real_delete = bucket.put_object, bucket.delete_object

    def put_object(**kw):
        real_put(**kw)
        world.env.store.put(kw["Key"], bytes(kw["Body"]))

    def delete_object(**kw):
        real_delete(**kw)
        world.env.store.delete(kw["Key"])

    bucket.put_object, bucket.delete_object = put_object, delete_object
    monkeypatch.setattr(aws_clients, "client", lambda service, ctx, **kw: bucket)
    yield bucket
    principal_mint.reset_signer()


def _token_claims(token: str, signer, agent_id: str) -> dict:
    return codec.verify_token(token, {KEY_ID: signer.public_key}, now=time.time(),
                              workspace_id=DEFAULT_WORKSPACE_ID, env="t1",
                              agent_id=agent_id).claims


def test_the_turn_the_worker_sends_carries_a_token_that_names_the_caller(
        world, governed, signer):
    for client, name, role in ((world.eva, "eva", "member"), (world.carol, "carol", "admin")):
        res = _start(client, world)
        assert res.status_code == 201, res.text
        run = wait_terminal(client, res.json()["id"])
        assert run["status"] == "completed", run
        sent = world.calls["specs"][-1]["launchpad_meta"]
        claims = _token_claims(sent["principal"], signer, world.agent)
        assert (claims["p"]["kind"], claims["p"]["id"], claims["p"]["role"]) == (
            "user", name, role)
        assert claims["ch"] == "eval" and claims["sid"] == res.json()["id"]
        assert world.env.submitted[-1].spec[eval_tokens.SPEC_FLAG] == {
            "principal": True, "coa": False}
        # the token is the job's own: no file is left once the run is over
        assert not any(key.endswith("tokens.json") for key in governed.objects)
        with SessionLocal() as db:
            assert db.get(EvalTokenFile, res.json()["id"]) is None


def test_a_job_whose_credential_never_reaches_the_worker_sends_nothing(
        world, governed, monkeypatch):
    """Fail closed end to end: the file is not where the worker reads it (here: the hub's
    write is lost) — not one turn is sent, and the run says why."""
    real_put = world.env.store.put
    monkeypatch.setattr(world.env.store, "put", lambda key, body: None
                        if key.endswith("tokens.json") else real_put(key, body))
    res = _start(world.eva, world)
    run = wait_terminal(world.eva, res.json()["id"])
    assert world.calls["n"] == 0
    assert run["status"] == "failed"
    assert "was not sent: evaluation.replay_credential_unavailable" in run["error"]


# ── canary traffic ─────────────────────────────────────────────────────────


def _canary(agent_id: str) -> RuntimeCanary:
    with SessionLocal() as db:
        row = RuntimeCanary(
            workspace_id=DEFAULT_WORKSPACE_ID, name="CANARY-replayed",
            champion_agent_id=agent_id, champion_agent_name="replayed",
            challenger_agent_id=agent_id, challenger_agent_name="replayed",
            status="running", stage="traffic",
            artifacts={"agent_meta": {"id": agent_id, "arn": ARN, "resource_id": "rt-1"},
                       "edited_spec": {}, "rounds": [],
                       "setup": {"stable_endpoint": "stablexyz000",
                                 "treatment_endpoint": "treatxyz000", "runtime_id": "rt-1"},
                       "abtest": {"ab_test_id": "local_x", "execution_status": "RUNNING",
                                  "variants": routing.target_variants(
                                      "stablexyz000", "treatxyz000", 50, 50)}})
        db.add(row)
        db.commit()
        db.refresh(row)
        db.expunge(row)
        return row


def test_the_traffic_route_hands_the_service_the_caller(world, monkeypatch):
    row = _canary(world.agent)
    captured: list = []
    monkeypatch.setattr(canary_svc, "run_action",
                        lambda canary_id, action, admit: captured.append(admit()))
    monkeypatch.setattr(canary_svc, "stage_not_ready_reason", lambda row, action: None)
    for name in ("refuse_publish_during_deploy", "refuse_stale_base"):
        monkeypatch.setattr(canary_svc, name, lambda row, action: None)
    monkeypatch.setattr(traffic, "resolve_traffic_items", lambda dataset: [("scn-1", "hello")])
    with SessionLocal() as db:
        db.add(EvalDataset(id="ds-traffic", workspace_id=DEFAULT_WORKSPACE_ID, name="replay",
                           kind="predefined", items=[{"prompt": "hello"}]))
        db.commit()
    body = {"action": "traffic", "dataset_id": "ds-traffic", **FORGED}
    res = world.carol.post(f"/api/runtime-canaries/{row.id}/action", json=body)
    assert res.status_code == 202, res.text
    assert captured[-1].func is canary_svc.act_traffic
    assert captured[-1].keywords["initiator"] == eval_tokens.Initiator(
        "carol", "admin", world.carol_id)
    # a member who did not create the canary is refused before anything is planned
    assert world.eva.post(f"/api/runtime-canaries/{row.id}/action",
                          json=body).status_code == 403
    assert len(captured) == 1


def test_a_round_of_traffic_is_its_initiators_or_is_not_sent(world, monkeypatch):
    row = _canary(world.agent)
    executor = FakeExecutor()
    monkeypatch.setattr(canary_svc.eval_executor, "select_executor",
                        lambda settings, *, job_type: executor)
    monkeypatch.setattr(canary_svc.eval_executor, "assert_executor_ready", lambda *a: None)
    monkeypatch.setattr(canary_svc, "ab_metrics", lambda row: ({}, {}))
    monkeypatch.setattr(canary_svc, "_record_traffic_attempt",
                        lambda canary_id, row, result, *a, **k: result)
    monkeypatch.setattr(traffic, "_sleep", lambda *_a, **_k: None)
    real_submit = executor.submit

    def submit(ws, job):
        executor.complete(job.job_id, [])
        return real_submit(ws, job)

    executor.submit = submit
    set_default_resources({"artifacts_bucket": BUCKET})
    who = eval_tokens.Initiator("carol", "admin", world.carol_id)
    canary_svc.act_traffic(row.id, ["hello"], {"dataset_id": "d"}, lambda message: None,
                           initiator=who)
    last = world.prepared[-1]
    assert last["initiator"] == who and last["channel"] == "canary"
    assert (last["owner_kind"], last["owner_id"]) == ("canary", row.id)
    job = executor.submitted[-1]
    assert job.spec["target"]["runtime_user_id"] == f"{world.agent}__carol"
    assert job.spec[eval_tokens.SPEC_FLAG] == {"principal": False, "coa": False}
    # traffic that names nobody: refused before a session is assigned an arm
    submitted = len(executor.submitted)
    with pytest.raises(eval_tokens.ReplayRefused) as refused:
        canary_svc.act_traffic(row.id, ["hello"], {"dataset_id": "d"}, lambda message: None)
    assert refused.value.code == "evaluation.replay_initiator_unknown"
    assert len(executor.submitted) == submitted
    # … and one whose credential cannot be issued after planning drops what was planned
    with SessionLocal() as db:
        before = db.query(ExperimentAssignment).filter_by(owner_id=row.id).count()

    def no_credential(*a, **k):
        raise eval_tokens.ReplayRefused(eval_tokens.CODE_UNAVAILABLE, "no signature")

    monkeypatch.setattr(canary_svc, "_prepare_canary_tokens", no_credential)
    with pytest.raises(eval_tokens.ReplayRefused):
        canary_svc.act_traffic(row.id, ["hello"], {"dataset_id": "d"}, lambda message: None,
                               initiator=who)
    with SessionLocal() as db:
        assert db.query(ExperimentAssignment).filter_by(owner_id=row.id).count() == before
    assert len(executor.submitted) == submitted


# ── a prompt optimisation's rollouts ───────────────────────────────────────


@pytest.fixture
def optimiser(world, monkeypatch):
    executor = FakeExecutor()
    monkeypatch.setattr(recommendations, "select_executor", lambda settings, job_type: executor)
    monkeypatch.setattr(recommendations, "assert_executor_ready", lambda *a, **k: None)
    monkeypatch.setattr(recommendations, "_model_for", lambda *a, **k: "modelgw.glm-5.3")
    monkeypatch.setattr(recommendations, "_check_evaluator", lambda *a, **k: "")
    monkeypatch.setattr(recommendations, "_spawn", lambda fn: fn())
    monkeypatch.setattr(recommendations, "collect_run_evidence",
                        lambda *a, **k: ([], EvidenceStats(), []))
    monkeypatch.setattr(recommendations, "eligibility",
                        lambda db, run: {"eligible": True, "reason_code": None})
    monkeypatch.setattr(get_settings(), "prompt_opt_harness_optimizer_enabled", True)
    keepers: list = []
    monkeypatch.setattr(recommendations, "_spawn_keeper", keepers.append)
    replayed = "sess-replayed-" + "0" * 30  # a session the run replayed: nobody's talk
    run_id = _add(EvalRun(agent_id=world.agent, agent_name="replayed", status="completed",
                          mode="evaluators", evaluators=["Builtin.Helpfulness"],
                          dataset_id=world.dataset, dataset_name="questions",
                          session_ids=[replayed], batch_eval_id="batch-1",
                          scenario_map={replayed: {"scenario_id": "q1", "input": "x"}},
                          created_by=world.eva_id, created_by_name="eva"))
    with SessionLocal() as db:  # eva started that run: its replayed session is hers
        replay_sessions.record(
            db, workspace_id=DEFAULT_WORKSPACE_ID, agent_id=world.agent, job_id=run_id,
            owner_kind="eval_run", owner_id=run_id, created_by=world.eva_id,
            created_by_name="eva", session_ids=[replayed])
        db.commit()
    return SimpleNamespace(executor=executor, run_id=run_id, keepers=keepers,
                           agent=world.agent, dataset=world.dataset)


def _optimise(client, optimiser, *, confirm: bool = True, **extra):
    """Start an optimisation the way the console does: its rollouts send the tuning split of
    the run's dataset as the caller, so a member confirms questions that are not theirs
    in the notice first; ``confirm=False`` leaves that out."""
    confirmed = confirmation(client, optimiser.agent, dataset_id=optimiser.dataset,
                             split="tuning") if confirm else {}
    return client.post(f"/api/eval/runs/{optimiser.run_id}/recommendations", json={
        "kinds": ["system_prompt"], "input_source": "manual", "system_prompt": "Help users.",
        "provider": "harness_optimizer", **confirmed, **extra})


def test_an_optimisations_rollouts_are_sent_as_whoever_started_it(world, optimiser):
    res = _optimise(world.eva, optimiser, **FORGED)
    assert res.status_code == 201, res.text
    last = world.prepared[-1]
    assert last["initiator"] == eval_tokens.Initiator("eva", "member", world.eva_id)
    assert (last["channel"], last["owner_kind"]) == ("eval", "optimize")
    job = optimiser.executor.submitted[-1]
    assert job.job_type == "optimize" and job.spec["dataset_prompts"]
    assert job.spec["target"]["runtime_user_id"] == f"{world.agent}__eva"
    assert job.spec[eval_tokens.SPEC_FLAG] == {"principal": False, "coa": False}
    # a job that needs neither part is watched all the same: its row
    # stays and its keeper asks on every poll whether it may still be sent as its initiator
    assert len(optimiser.keepers) == 1
    with SessionLocal() as db:
        row = db.get(EvalTokenFile, job.job_id)
        assert row is not None and row.claims is None and not row.needs_coa
        assert (row.owner_kind, row.principal["id"]) == ("optimize", "eva")


def test_an_optimisation_with_a_credential_keeps_it_fresh_and_deletes_it_at_the_end(
        world, optimiser, governed, signer, monkeypatch):
    res = _optimise(world.carol, optimiser)
    assert res.status_code == 201, res.text
    job = optimiser.executor.submitted[-1]
    assert job.spec[eval_tokens.SPEC_FLAG] == {"principal": True, "coa": False}
    key = eval_tokens.tokens_key(job.job_id)
    claims = _token_claims(json.loads(governed.objects[key])["token"], signer, world.agent)
    assert (claims["p"]["id"], claims["ch"], claims["sid"]) == ("carol", "eval", job.job_id)
    [keeper] = optimiser.keepers
    ticks: list = []
    monkeypatch.setattr(recommendations, "_sleep", lambda s: ticks.append(s) or (
        optimiser.executor.complete(job.job_id, []) if len(ticks) == 2 else None))
    monkeypatch.setattr(eval_tokens, "refresh_s", lambda method: 0)  # due at every look
    keeper()
    assert len(ticks) == 2
    assert len([c for c in governed.calls if c == ("put", key)]) == 3  # issued + 2 re-issues
    assert key not in governed.objects  # the job is done: the file and the row are gone
    with SessionLocal() as db:
        assert db.get(EvalTokenFile, job.job_id) is None


def test_the_keeper_gives_up_at_the_jobs_budget(world, optimiser, governed, monkeypatch):
    _optimise(world.carol, optimiser)
    job = optimiser.executor.submitted[-1]
    clock = [0.0]
    monkeypatch.setattr(recommendations, "_monotonic", lambda: clock[0])
    monkeypatch.setattr(recommendations, "_sleep",
                        lambda s: clock.__setitem__(0, clock[0] + s))
    recommendations.keep_credential(ws_ctx({"artifacts_bucket": BUCKET},
                                           id=DEFAULT_WORKSPACE_ID),
                                    optimiser.executor, job.job_id, 100.0)
    assert clock[0] >= 100.0  # it stopped by the clock, with the job still running
    assert eval_tokens.tokens_key(job.job_id) not in governed.objects


def test_an_optimisation_that_cannot_be_sent_as_its_initiator_is_refused_or_fails_the_row(
        world, optimiser, monkeypatch):
    with SessionLocal() as db:
        db.get(users_service.User, world.eva_id).status = users_service.STATUS_DISABLED
        db.commit()
    # (the session itself still answers in this hermetic app: the route is what is asked)
    monkeypatch.setattr(eval_tokens, "require_sendable", lambda *a, **k: None)
    res = _optimise(world.eva, optimiser)
    if res.status_code == 201:
        [row] = res.json()["recommendations"]
        with SessionLocal() as db:
            from app.evaluation.models import EvalRecommendation

            stored = db.get(EvalRecommendation, row["id"])
            assert stored.status == "FAILED"
            assert stored.error.startswith("evaluation.replay_initiator_inactive: ")
    else:
        assert res.status_code in (401, 403)
    assert optimiser.executor.submitted == []


# ── at startup: a replay whose job has no credential record ────────────────


class _Reader(FakeExecutor):
    def jobs_with_prefix(self, ws, prefix):
        return []


def test_a_replay_whose_job_has_no_credential_record_is_stopped_at_startup_not_resumed(monkeypatch):
    """Its worker would go on sending turns under a system token nobody renews, and then as
    nobody. The run fails with the reason; a replay whose job has a credential record is
    resumed."""
    executor = _Reader()
    cancelled: list[str] = []
    executor.cancel = lambda ws, job_id: cancelled.append(job_id)
    monkeypatch.setattr(svc, "select_executor", lambda settings, job_type: executor)
    resumed: list[str] = []
    monkeypatch.setattr(svc.run_queue, "submit",
                        lambda run_id, fn: resumed.append(run_id) or 1)
    monkeypatch.setattr(svc.replay_memory, "purge_jobs", lambda *a, **k: None)
    scenario = {"s1": {"scenario_id": "q1", "input": "x"}}
    old = make_run(status="invoking", mode="evaluators", batch_eval_id="old-run",
                   scenario_map=scenario)
    new = make_run(status="invoking", mode="evaluators", batch_eval_id="new-run",
                   scenario_map=scenario)
    judged = make_run(status="evaluating", mode="evaluators", batch_eval_id="old-judging",
                      scenario_map=scenario)  # every turn was already sent
    passive = make_run(status="invoking", mode="evaluators", batch_eval_id="old-passive")
    with SessionLocal() as db:
        db.add(EvalTokenFile(job_id="new-run", workspace_id=DEFAULT_WORKSPACE_ID,
                             owner_kind="eval_run", owner_id=new, agent_id="a1",
                             channel="eval", principal={"kind": "user", "id": "eva",
                                                        "role": "member"},
                             session_ids=[], version=eval_tokens.ROW_VERSION))
        db.add(EvalTokenFile(job_id="old-run", workspace_id=DEFAULT_WORKSPACE_ID,
                             owner_kind="eval_run", owner_id=old, agent_id="a1",
                             channel="eval", principal={"kind": "system", "id": "eval"},
                             session_ids=[]))  # a job written without a version
        db.commit()
    assert sorted(svc.resume_interrupted_runs()) == sorted([new, judged, passive])
    assert sorted(resumed) == sorted([new, judged, passive])
    assert cancelled == ["old-run"]
    stopped = get_run(old)
    assert stopped.status == "failed"
    assert stopped.error.startswith("evaluation.replay_interrupted_by_upgrade: ")
    assert "start the evaluation again" in stopped.error
    assert get_run(new).status == "invoking"


def test_the_startup_sweep_cancels_the_job_of_every_file_it_deletes(monkeypatch):
    from app.services import aws_clients

    bucket = _S3()
    monkeypatch.setattr(aws_clients, "client", lambda service, ctx, **kw: bucket)
    set_default_resources({"artifacts_bucket": BUCKET})
    executor = _Reader()
    cancelled: list[str] = []
    executor.cancel = lambda ws, job_id: cancelled.append(job_id)
    monkeypatch.setattr(svc, "select_executor", lambda settings, job_type: executor)
    with SessionLocal() as db:
        for job_id, kind, version in (("tr-old", "canary", 0), ("tr-new", "canary", 3),
                                      ("provider-x-1", "optimize", 3)):
            db.add(EvalTokenFile(job_id=job_id, workspace_id=DEFAULT_WORKSPACE_ID,
                                 owner_kind=kind, owner_id="o", agent_id="a1", channel="eval",
                                 principal={"kind": "user", "id": "eva", "role": "member"},
                                 session_ids=[], version=version))
        db.commit()
    # neither canary traffic nor an optimiser's job is watched again after a restart
    assert sorted(svc.sweep_token_files()) == ["provider-x-1", "tr-new", "tr-old"]
    assert sorted(cancelled) == ["provider-x-1", "tr-new", "tr-old"]
    with SessionLocal() as db:
        assert db.query(EvalTokenFile).count() == 0


def test_the_keeper_thread_is_a_daemon():
    seen: list[threading.Thread] = []
    real = threading.Thread

    class Spy(real):
        def start(self):
            seen.append(self)

    threading.Thread = Spy  # type: ignore[misc]
    try:
        recommendations._spawn_keeper(lambda: None)
    finally:
        threading.Thread = real  # type: ignore[misc]
    assert seen and seen[0].daemon and seen[0].name == "run-rec-credential"


# ── whose the replayed sessions are, recorded before anything is sent ─────────


def _replay_rows(owner_kind: str | None = None) -> list[ReplaySession]:
    with SessionLocal() as db:
        query = db.query(ReplaySession)
        if owner_kind:
            query = query.filter(ReplaySession.owner_kind == owner_kind)
        rows = query.all()
        for row in rows:
            db.expunge(row)
        return rows


def test_a_runs_replayed_sessions_are_recorded_as_its_initiators_before_dispatch(
        world, monkeypatch):
    """`eval_tokens.prepare` is the one step every replay passes before it is dispatched:
    the rows exist when the executor is handed the job, so a replayed session never exists
    without somebody it belongs to."""
    seen: list[set[str]] = []
    real_submit = world.env.executor.submit

    def submit(ws, job):
        with SessionLocal() as db:
            seen.append({r.session_id for r in db.query(ReplaySession).filter(
                ReplaySession.job_id == job.job_id)})
        return real_submit(ws, job)

    monkeypatch.setattr(world.env.executor, "submit", submit)
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    wait_terminal(world.eva, res.json()["id"])
    job = world.env.submitted[-1]
    planned = {s["session_id"] for s in job.spec["sessions"]}
    assert seen == [planned] and planned
    rows = _replay_rows("eval_run")
    assert {r.session_id for r in rows} == planned
    for row in rows:
        assert (row.created_by, row.created_by_name) == (world.eva_id, "eva")
        assert (row.owner_id, row.agent_id, row.workspace_id) == (
            res.json()["id"], world.agent, DEFAULT_WORKSPACE_ID)
    # the run is over and its credential row is gone; whose the sessions were is not
    assert {r.session_id for r in _replay_rows("eval_run")} == planned


def test_the_peer_sessions_of_a_replay_are_recorded_with_it(world):
    """An agent that calls an A2A peer does so in a session derived from its own; what it
    asked the peer during a replay is part of the replay."""
    import hashlib

    with SessionLocal() as db:
        agent = db.get(Agent, world.agent)
        agent.spec = {**agent.spec, "tools": [
            {"type": "a2a", "name": "peer", "config": {"runtime_arn": "arn:rt-peer"}}]}
        db.commit()
    res = _start(world.eva, world)
    assert res.status_code == 201, res.text
    wait_terminal(world.eva, res.json()["id"])
    planned = [s["session_id"] for s in world.env.submitted[-1].spec["sessions"]]
    peers = {hashlib.sha256(f"{sid}|arn:rt-peer".encode()).hexdigest() for sid in planned}
    rows = {r.session_id: r for r in _replay_rows("eval_run")}
    assert set(rows) == set(planned) | peers
    assert {r.created_by for r in rows.values()} == {world.eva_id}


def test_an_optimisations_rollout_sessions_are_named_by_the_hub_and_recorded(world, optimiser):
    """The hub names the rollout sessions — one per prompt per epoch — and records them for
    whoever started the optimisation before the job is dispatched. Ids the worker made up
    would be sessions no ledger could say whose they were."""
    res = _optimise(world.eva, optimiser)
    assert res.status_code == 201, res.text
    job = optimiser.executor.submitted[-1]
    named = job.spec["rollout_sessions"]
    epochs, prompts = int(job.spec["epochs"]), len(job.spec["dataset_prompts"])
    assert len(named) == epochs * prompts and len(set(named)) == len(named)
    assert all(sid.startswith(f"opt-{job.job_id[-8:]}-") and len(sid) >= 33 for sid in named)
    rows = _replay_rows("optimize")
    assert {r.session_id for r in rows} == set(named)
    [row_id] = {r.owner_id for r in rows}
    assert row_id == res.json()["recommendations"][0]["id"]
    assert {r.created_by for r in rows} == {world.eva_id}


def test_the_worker_rolls_out_in_the_sessions_the_hub_named_and_never_makes_one_up():
    from app.services.strands_eval import jobs_optimize

    used: list[str] = []

    class Writer:
        def write(self, prompt):
            return "opt_ab:1"

    def invoke(prompt, *, session_id, bundle_ref, baggage, launchpad_meta):
        used.append(session_id)
        return "ok"

    formula = jobs_optimize.SystemPromptFormula(system_prompt="p")
    engine = jobs_optimize.LaunchpadRolloutEngine(
        formula, invoke=invoke, writer=Writer(), session_prefix="opt-deadbeef",
        session_ids=["named-1", "named-2", "named-3"])
    samples = [{"prompt": "a"}, {"prompt": "b"}]
    rollouts = list(engine.generate_batch(samples))
    assert used == ["named-1", "named-2"]
    assert [r.metadata["session_id"] for r in rollouts] == ["named-1", "named-2"]
    with pytest.raises(RuntimeError, match="fewer rollout sessions"):
        list(engine.generate_batch(samples))  # one name left for two rollouts
    assert used == ["named-1", "named-2", "named-3"]
    # a job that names none (not one the hub dispatches) gets ids the worker makes up
    used.clear()
    legacy = jobs_optimize.LaunchpadRolloutEngine(
        formula, invoke=invoke, writer=Writer(), session_prefix="opt-deadbeef")
    list(legacy.generate_batch([{"prompt": "a"}]))
    assert used[0].startswith("opt-deadbeef-") and len(used[0]) == len("opt-deadbeef-") + 32


def test_an_optimise_job_without_named_sessions_is_not_prepared(world):
    from app.core.errors import AppError
    from app.evaluation import jobs

    job = jobs.JobSpec(job_id="provider-x-0123456789ab", job_type="optimize", attempt=1,
                       workspace={}, sink={},
                       spec={"target": {"runtime_arn": ARN, "agent_id": world.agent},
                             "dataset_prompts": [{"prompt": "q"}], "epochs": 1})
    with SessionLocal() as db:
        agent = db.get(Agent, world.agent)
        db.expunge(agent)
    with pytest.raises(AppError) as refused:
        eval_tokens.prepare(
            ws_ctx({"artifacts_bucket": BUCKET}, id=DEFAULT_WORKSPACE_ID), agent, job,
            initiator=eval_tokens.Initiator("eva", "member", world.eva_id), channel="eval",
            owner_kind="optimize", owner_id="rec-x")
    assert refused.value.code == "evaluation.replay_sessions_unplanned"
    assert refused.value.status_code == 500 and _replay_rows("optimize") == []
    assert eval_tokens.SPEC_FLAG not in job.spec


# ── what the caller is told before starting ─────────────────────────────────


def test_the_caller_is_told_whose_replay_it_will_be_before_starting(world):
    for client, name in ((world.eva, "eva"), (world.carol, "carol")):
        res = client.get(f"/api/eval/replay-identity?agent_id={world.agent}")
        assert res.status_code == 200, res.text
        assert res.json() == {
            "agent_id": world.agent, "initiator": name, "sendable": True, "refusal": None,
            "needs": {"principal": False, "coa": False}, "sign_in_expires_at": None,
            "questions": None}  # no dataset named: nothing to say about its questions
    # a business user does not reach it; an unknown agent is the kind's 404
    assert world.bob.get(f"/api/eval/replay-identity?agent_id={world.agent}").status_code == 403
    missing = world.eva.get("/api/eval/replay-identity?agent_id=no-such-agent")
    assert missing.status_code == 404 and missing.json()["code"] == "agent.not_found"
    assert world.prepared == [] and world.env.submitted == []  # asking starts nothing


def test_the_caller_is_told_now_when_the_replay_could_not_be_sent_as_them(world):
    with SessionLocal() as db:
        db.get(users_service.User, world.eva_id).expires_at = (
            users_service.as_utc(None) or __import__("datetime").datetime(2020, 1, 1))
        db.commit()
    described = eval_tokens.describe(
        _agent_row(world.agent), ws_ctx({}, id=DEFAULT_WORKSPACE_ID),
        eval_tokens.Initiator("eva", "member", world.eva_id))
    assert described["sendable"] is False
    assert described["refusal"]["code"] == "evaluation.replay_initiator_inactive"
    nobody = eval_tokens.describe(_agent_row(world.agent), ws_ctx({}, id=DEFAULT_WORKSPACE_ID),
                                  None)
    assert nobody["sendable"] is False and nobody["initiator"] is None
    assert nobody["refusal"]["code"] == "evaluation.replay_initiator_unknown"


def _agent_row(agent_id: str) -> Agent:
    with SessionLocal() as db:
        agent = db.get(Agent, agent_id)
        db.expunge(agent)
        return agent

