"""A replay the platform starts keeps the tested agent's memory in a partition of its own.

With one fixed ``actor_id`` for every replayed turn — an evaluation run's dataset, a persona
scenario, a canary's traffic, an optimiser's rollouts — the runtime template would take
that name as the memory partition as is, and every agent, every evaluation and every job in
an environment would read and write ONE partition: a replayed agent with long-term memory
would recall what earlier replays of any agent had filed, and deleting an agent (a purge by
``<agent id>__``) would never reach it.

The rule (``services/strands_eval/replay_partition.py``): one partition per replayed
session, ``<agent id>__replay-<job tag>-<session id>``, derived by the worker, deleted by
the hub with the job. The sections:

1. the rule itself (shape, prefixes, never a user name);
2. every replay path the worker has sends it — and nothing else can;
3. the consequences, on the real runtime memory library (``replay_world.ReplayWorld``);
4. what a replay left goes with the job and with the agent;
5. the hub side: jobs say which agent, the executors refuse one that does not, an older
   worker is handed no replay;
6. structural guards — a new replay path that forgets the rule turns one of them red.
"""

from __future__ import annotations

import ast
import json
import re
import types
from pathlib import Path

import pytest

from app.core.db import DEFAULT_WORKSPACE_ID, SessionLocal
from app.core.errors import AppError
from app.deployer import teardown
from app.evaluation import executor as eval_executor
from app.evaluation import recommendations, runtime_executor
from app.evaluation import service as svc
from app.evaluation.jobs import JobSpec
from app.evaluation.models import EvalRun
from app.models.ledger import Agent, SpecSnapshot
from app.optimization import traffic
from app.routers import memory as memory_router
from app.services import (
    aws_clients,
    memory_backend,
    memory_selfhosted,
    replay_memory,
    s3_sweep,
    users,
)
from app.services.agentcore import runtime as rt
from app.services.strands_eval import jobs_batch, replay_partition, runtime_invoke, simulator
from app.services.strands_eval.sink import MemoryStore
from app.system_agents.presets import EVAL_WORKER, EVAL_WORKER_KEY
from app.templates import eval_worker
from tests.conftest import ws_ctx
from tests.evaluation.replay_as import OPERATOR
from tests.evaluation.replay_world import BUCKET, STORE, SUBSTRATE, ReplayWorld, arn
from tests.evaluation.test_runs_flow import make_agent, stub_environment

APP = Path(__file__).resolve().parents[2] / "app"
AGENT_A, AGENT_B = "a" * 32, "b" * 32
JOB_1, JOB_2 = "run-one", "run-two"
SID = [f"{n:064x}" for n in range(1, 9)]
WS = ws_ctx(dict(SUBSTRATE), id=DEFAULT_WORKSPACE_ID)


# ═══ 1. the rule ═════════════════════════════════════════════════════════════════════
def test_a_replayed_session_has_its_own_partition_under_the_agents_and_the_jobs_prefix():
    actor = replay_partition.replay_actor(AGENT_A, JOB_1, SID[0])
    assert actor == f"{AGENT_A}__replay-{replay_partition.run_tag(JOB_1)}-{SID[0]}"
    # under the agent's prefix: the purge that goes with the agent covers it
    assert replay_partition.SCOPE_SEP == memory_backend.SCOPE_SEP
    assert actor.startswith(memory_backend.scoped_actor(AGENT_A, ""))
    assert memory_backend.decode_actor(actor)["agent_id"] == AGENT_A
    # under the job's prefix: the purge that goes with the job covers it
    assert actor.startswith(replay_partition.replay_scope(AGENT_A, JOB_1))
    assert replay_partition.replay_scope(AGENT_A, JOB_1).startswith(
        replay_partition.agent_replay_prefix(AGENT_A))
    assert replay_partition.is_replay_actor(actor) and memory_backend.is_replay_actor(actor)


def test_another_session_another_job_another_agent_is_another_partition():
    base = replay_partition.replay_actor(AGENT_A, JOB_1, SID[0])
    others = {
        replay_partition.replay_actor(AGENT_A, JOB_1, SID[1]),
        replay_partition.replay_actor(AGENT_A, JOB_2, SID[0]),
        replay_partition.replay_actor(AGENT_B, JOB_1, SID[0]),
    }
    assert base not in others and len(others) == 3


def test_no_jobs_prefix_is_the_beginning_of_another_jobs():
    """A run's shards are ``<run>-s<i>``; a prefix built from the id itself would make the
    run's purge reach its shards' (and ``tr1`` reach ``tr10``). The tag is a fixed-length
    digest followed by a separator."""
    ids = ["run", "run-s0", "run-s1", "run-s10", "tr1", "tr10", "provider-gepa_lite-1"]
    scopes = [replay_partition.replay_scope(AGENT_A, job_id) for job_id in ids]
    assert len(set(scopes)) == len(ids)
    assert len({len(scope) for scope in scopes}) == 1
    for one in scopes:
        assert [other for other in scopes if other.startswith(one)] == [one]
    assert all(re.fullmatch(r"[0-9a-f]{16}", replay_partition.run_tag(j)) for j in ids)


def test_a_replay_partition_is_never_a_persons():
    """The memory pages show a member the partition whose human part is their user name.
    A user name is at most 32 characters; the human part of a replay partition is at least
    57 — pinned here from both sides, so widening either rule fails."""
    shortest = replay_partition.replay_actor("a", "j", "s" * replay_partition.MIN_SESSION_CHARS)
    human = memory_backend.decode_actor(shortest)["human_actor"]
    assert len(human) == 57
    longest_name = "u" * 32
    assert users._USERNAME_RE.fullmatch(longest_name)
    assert not users._USERNAME_RE.fullmatch(longest_name + "u")
    assert not users._USERNAME_RE.fullmatch(human)
    # ... and a person's partition is never read as a replay's
    for name in ("ada", "replay-ada", "replay-0123456789abcdef-x", longest_name):
        assert not replay_partition.is_replay_actor(memory_backend.scoped_actor(AGENT_A, name))
    # ... nor is anything under a person's partition (the agent part holds no separator)
    nested = f"{AGENT_A}__ada__replay-{'0' * 16}-{'s' * 40}"
    assert not replay_partition.is_replay_actor(nested)
    assert not replay_partition.is_replay_actor(f"a___replay-{'0' * 16}-{'s' * 40}")
    # a member — whatever their name — is not shown one; an administrator sees it
    nothing_hidden = types.SimpleNamespace(hides_actor=lambda _actor: False)
    for name in ("ada", human[:32], "replay-0123456789abcdef"):
        assert memory_router._Hidden(nothing_hidden, name).hides_actor(shortest)
    assert not memory_router._Hidden(nothing_hidden, None).hides_actor(shortest)


@pytest.mark.parametrize("provider_name,console_name", [
    ("replay-0123456789abcdef-ab", "0123456789abcdef-ab"),
    ("replay-0123456789abcdef-", "0123456789abcdef-"),
    ("Replay-bob", "bob"), ("REPLAY-replay-bob", "bob"), ("replay-", "user-user"),
    ("replay-x", "x-user"), ("replayer", "replayer"), ("my-replay-1", "my-replay-1"),
])
def test_no_console_account_is_named_like_the_beginning_of_a_replay_partition(
        client, provider_name, console_name):
    """The console never hands out a user name that begins with
    `replay-` (the mark is the rule's own). The identity provider's application form is the
    other product's; a name it lets through is fitted here like any name that does not fit."""
    from app.core.config import get_settings

    assert users.RESERVED_USERNAME_LEADS == (replay_partition.REPLAY_MARK,) == ("replay-",)
    db = SessionLocal()
    try:
        name = users.derive_username(db, provider_name, "person@example.test", get_settings())
    finally:
        db.close()
    assert name == console_name and users._USERNAME_RE.fullmatch(name)
    assert not memory_backend.scoped_actor(AGENT_A, name).startswith(
        replay_partition.agent_replay_prefix(AGENT_A))


@pytest.mark.parametrize("agent_id,job_id,session_id", [
    ("", JOB_1, SID[0]), (None, JOB_1, SID[0]), ("a__b", JOB_1, SID[0]),
    ("a/b", JOB_1, SID[0]), ("a..b", JOB_1, SID[0]), ("a_", JOB_1, SID[0]),
    (AGENT_A, "", SID[0]), (AGENT_A, None, SID[0]),
    (AGENT_A, JOB_1, "short"), (AGENT_A, JOB_1, "s" * 32), (AGENT_A, JOB_1, "s" * 40 + "/x"),
    (AGENT_A, JOB_1, None),
])
def test_a_replay_that_cannot_be_given_a_partition_is_refused(agent_id, job_id, session_id):
    with pytest.raises(replay_partition.ReplayPartitionError):
        replay_partition.replay_actor(agent_id, job_id, session_id)


# ═══ 2. every replay path of the worker ══════════════════════════════════════════════
def _sink(job_id: str = JOB_1):
    job = JobSpec(job_id=job_id, job_type="batch_eval", workspace={}, sink={}, spec={})
    return types.SimpleNamespace(job=job, cancelled=lambda: False, tokens=lambda: None)


def _env(data_client, **kwargs) -> jobs_batch.WorkerEnv:
    return jobs_batch.WorkerEnv(logs_client=None, data_client=data_client,
                                judge_factory=lambda *_a, **_k: None, sleep=lambda _s: None,
                                **kwargs)


def _target(agent_id: str | None = AGENT_A) -> dict:
    target = {"runtime_arn": arn(agent_id or "nobody"), "protocol": "http",
              "runtime_user_id": "default"}
    if agent_id is not None:
        target["agent_id"] = agent_id
    return target


def _replay(world, agent_id, job_id, session_id, *prompts) -> dict:
    spec = {"target": _target(agent_id), "replay": True}
    session = {"session_id": session_id, "scenario_id": "s", "prompts": list(prompts)}
    record = jobs_batch._replay_session(_env(world), spec, session, _sink(job_id))
    assert record["status"] == "ok", record
    return record


@pytest.fixture
def world(tmp_path, monkeypatch):
    return ReplayWorld(tmp_path, monkeypatch)


def test_a_dataset_scenario_is_sent_to_its_sessions_partition(world):
    _replay(world, AGENT_A, JOB_1, SID[0], "first turn", "second turn")
    _replay(world, AGENT_A, JOB_1, SID[1], "another scenario")
    assert world.actors() == [
        replay_partition.replay_actor(AGENT_A, JOB_1, SID[0]),
        replay_partition.replay_actor(AGENT_A, JOB_1, SID[0]),  # one conversation, one partition
        replay_partition.replay_actor(AGENT_A, JOB_1, SID[1]),
    ]
    assert "launchpad-eval" not in world.actors() and "default" not in world.actors()


def test_a_persona_scenario_is_sent_to_its_sessions_partition(world, monkeypatch):
    monkeypatch.setattr(simulator, "build_actor", lambda *_a, **_k: object())

    def drive(_actor, invoke):
        invoke("persona turn 1", None)
        invoke("persona turn 2", None)

    monkeypatch.setattr(simulator, "drive", drive)
    env = _env(world)
    spec = {"target": _target(AGENT_A), "replay": True}
    session = {"session_id": SID[2], "scenario_id": "p", "actor_profile": {"goal": "g"},
               "input": "hello", "max_turns": 2}
    record = jobs_batch._replay_session(env, spec, session, _sink(JOB_1))
    assert record["status"] == "ok" and record["simulated"] is True
    assert world.actors() == [replay_partition.replay_actor(AGENT_A, JOB_1, SID[2])] * 2


def test_a_canarys_traffic_is_sent_to_its_sessions_partitions(world):
    """Canary traffic is filed under its sessions' replay partitions: ``target.actor_id`` is
    a key the worker does not read."""
    from tests.optimization.test_traffic import _owner

    agent = {"id": AGENT_A, "name": "agent", "arn": arn(AGENT_A), "resource_id": "r-1"}
    job, _assigned = traffic.plan(ws_ctx({"artifacts_bucket": "artifacts"}), agent,
                                  [("scn-1", "hello"), ("scn-2", ["turn a", "turn b"])],
                                  _owner(), evaluators=["Builtin.Helpfulness"],
                                  initiator=OPERATOR)
    assert job.spec["target"]["agent_id"] == AGENT_A
    assert "actor_id" not in job.spec["target"]
    replay_partition.require_target(job.spec)
    for session in job.spec["sessions"]:
        jobs_batch._replay_session(_env(world), job.spec, session, _sink(job.job_id))
    sessions = [s["session_id"] for s in job.spec["sessions"]]
    assert world.actors() == [
        replay_partition.replay_actor(AGENT_A, job.job_id, sessions[0]),
        replay_partition.replay_actor(AGENT_A, job.job_id, sessions[1]),
        replay_partition.replay_actor(AGENT_A, job.job_id, sessions[1]),
    ]


def test_an_optimisers_rollouts_are_sent_to_their_sessions_partitions(world):
    spec = {"target": {"runtime_arn": arn(AGENT_A), "agent_id": AGENT_A, "resource_id": "r"},
            "log_groups": ["/aws/bedrock-agentcore/runtimes/r-DEFAULT"]}
    invoke, _score = jobs_batch.optimize_bindings(
        _env(world), _sink("provider-harness_optimizer-1"), spec,
        job_id="provider-harness_optimizer-1")
    rollouts = [f"opt-0123abcd-{n:032x}" for n in (1, 2)]
    for session_id in rollouts:
        invoke("rollout", session_id=session_id, bundle_ref="b:1", baggage=None,
               launchpad_meta={"bundle": "b:1"})
    assert world.actors() == [
        replay_partition.replay_actor(AGENT_A, "provider-harness_optimizer-1", sid)
        for sid in rollouts
    ]


def test_a_target_that_does_not_say_which_agent_is_never_invoked(world):
    """No fallback: not a fixed actor, not the template's ``default``."""
    spec = {"target": _target(None), "replay": True}
    session = {"session_id": SID[0], "scenario_id": "s", "prompts": ["hello"]}
    record = jobs_batch._replay_session(_env(world), spec, session, _sink(JOB_1))
    assert record["status"] == "failed" and record["turns_replayed"] == 0
    assert record["code"] == "ReplayPartitionError" and "target.agent_id" in record["error"]
    assert record["attempts"] == 1  # not a transient upstream error: no retry
    assert world.calls == []


def test_a_replay_of_an_a2a_agent_fails_and_files_nothing():
    """The worker sends the HTTP body whatever `target.protocol` says.
    The body below is what the pinned Strands A2A server (1.47.0) answers to it — HTTP 200,
    a JSON-RPC error, no turn started. The worker reads it as a failure, not as an empty
    answer; the scenario is failed without a retry and nothing reaches a partition."""
    answer = json.dumps({"error": {
        "code": -32600, "message": "Request payload validation error",
        "data": [{"type": "missing", "loc": ["method"], "msg": "Field required"}]},
        "jsonrpc": "2.0"}).encode()
    sent: list[dict] = []

    class A2AServer:
        def invoke_agent_runtime(self, **params):
            sent.append(params)
            return {"response": types.SimpleNamespace(read=lambda: answer),
                    "contentType": "application/json"}

    spec = {"target": {**_target(AGENT_A), "protocol": "a2a"}, "replay": True}
    session = {"session_id": SID[0], "scenario_id": "s", "prompts": ["hello"]}
    record = jobs_batch._replay_session(_env(A2AServer()), spec, session, _sink(JOB_1))
    assert record["status"] == "failed" and record["turns_replayed"] == 0
    assert "-32600" in record["error"] and record["attempts"] == 1 and len(sent) == 1


def test_nothing_in_a_job_can_name_the_partition(world):
    """A job is the hub's own request to the worker; no key in it is read as the actor."""
    spec = {"target": {**_target(AGENT_A), "actor_id": "launchpad-eval"}, "replay": True,
            "actor_id": "somebody"}
    session = {"session_id": SID[0], "scenario_id": "s", "prompts": ["hello"],
               "actor_id": f"{AGENT_A}__ada"}
    jobs_batch._replay_session(_env(world), spec, session, _sink(JOB_1))
    assert world.actors() == [replay_partition.replay_actor(AGENT_A, JOB_1, SID[0])]
    # ... and the hub refuses to dispatch a job that tries
    with pytest.raises(replay_partition.ReplayPartitionError, match="target.actor_id"):
        replay_partition.require_target(spec)


def test_the_workers_request_always_states_the_partition(world):
    with pytest.raises(TypeError):
        runtime_invoke.invoke_text(world, arn(AGENT_A), "hello", session_id=SID[0])  # type: ignore[call-arg]
    for empty in ("", "  ", None):
        with pytest.raises(ValueError, match="actor_id"):
            runtime_invoke.invoke_text(world, arn(AGENT_A), "hello", session_id=SID[0],
                                       actor_id=empty)  # type: ignore[arg-type]
    assert world.calls == []


def test_the_hubs_request_always_states_the_partition():
    """The three entrances' requests leave through ``runtime._invoke_payload``; an empty
    actor is refused there, never sent for the template to fill in ``default``."""
    for empty in ("", "  ", None):
        with pytest.raises(ValueError, match="actor_id"):
            rt._invoke_payload("hello", empty)  # type: ignore[arg-type]
    assert json.loads(rt._invoke_payload("hello", f"{AGENT_A}__ada"))["actor_id"] == (
        f"{AGENT_A}__ada")


# ═══ 3. the consequences ═════════════════════════════════════════════════════════════
SECRET = "my badge number is 7731"
ASK = "what is my badge number"


def _last_answer(world) -> str:
    call = world.calls[-1]
    hook_events = [key for key in world.objects(call["actor_id"]) if "/events/" in key]
    body = json.loads(world.s3.get_object(Bucket=BUCKET, Key=hook_events[-1])["Body"].read())
    return body["payload"][1]["conversational"]["content"]["text"]


def test_the_world_shows_what_one_shared_partition_did(world):
    """Positive control — the consequence, with ONE fixed actor for every replay: what one
    agent's replay filed is recalled in another agent's replay."""
    for agent_id, session_id, prompt in ((AGENT_A, SID[0], SECRET), (AGENT_B, SID[1], ASK)):
        runtime_invoke.invoke_text(world, arn(agent_id), prompt, session_id=session_id,
                                   actor_id="launchpad-eval")
        world.extract()
    assert "7731" in _last_answer(world)


def test_two_agents_two_evaluations_recall_nothing_of_each_other(world):
    _replay(world, AGENT_A, JOB_1, SID[0], SECRET)
    assert world.extract() == 1
    # another agent, another evaluation
    _replay(world, AGENT_B, JOB_2, SID[1], ASK)
    assert "7731" not in _last_answer(world) and "known: []" in _last_answer(world)
    # the same agent in another evaluation
    _replay(world, AGENT_A, JOB_2, SID[2], ASK)
    assert "known: []" in _last_answer(world)
    # the same agent, the same evaluation, another scenario
    _replay(world, AGENT_A, JOB_1, SID[3], ASK)
    assert "known: []" in _last_answer(world)
    # every one of them answered as an agent that met this user for the first time
    assert len(set(world.actors())) == 4


def test_a_replay_and_a_persons_conversation_recall_nothing_of_each_other(world):
    ada = memory_backend.scoped_actor(AGENT_A, "ada")
    # ada told the agent something; a replay of the same agent does not recall it
    runtime_invoke.invoke_text(world, arn(AGENT_A), SECRET, session_id=SID[0], actor_id=ada)
    world.extract()
    _replay(world, AGENT_A, JOB_1, SID[1], ASK)
    assert "known: []" in _last_answer(world)
    # a replay told the agent something; ada's next conversation does not recall it
    _replay(world, AGENT_A, JOB_1, SID[2], "my locker code is 4242")
    world.extract()
    runtime_invoke.invoke_text(world, arn(AGENT_A), "what is my locker code",
                               session_id=SID[3], actor_id=ada)
    assert "4242" not in _last_answer(world)
    # ... while her own memory still works, as before
    assert "7731" in _last_answer(world)


def test_inside_one_replayed_session_the_agent_still_remembers(world):
    """What an evaluation measures does not change: a multi-turn scenario runs in one
    partition — one snapshot, the turn events in order, and what the extractor filed from
    an earlier turn is recalled in a later one (the agent's memory is exercised exactly as
    with a person it has not met before)."""
    actor = replay_partition.replay_actor(AGENT_A, JOB_1, SID[0])
    _replay(world, AGENT_A, JOB_1, SID[0], SECRET)
    world.extract()
    _replay(world, AGENT_A, JOB_1, SID[0], ASK)
    assert "7731" in _last_answer(world)
    keys = world.objects(actor)
    assert len([k for k in keys if "/events/" in k]) == 2
    assert [k for k in keys if k.endswith("/session.json")] == [
        f"memory/{STORE}/{actor}/session_{SID[0]}/session.json"]
    assert world.objects() == keys  # nothing was written anywhere else


# ═══ 4. what a replay left goes with the job, and with the agent ═════════════════════
def _funnel(monkeypatch, world) -> None:
    def client(service, ctx, cache_token=None, **cfg):
        assert service == "s3", f"the purge asked for an unexpected client: {service}"
        return world.s3

    monkeypatch.setattr(aws_clients, "client", client)
    monkeypatch.setattr(aws_clients, "opensearch_http", lambda *_a, **_k: world.os)


@pytest.fixture
def settle(monkeypatch):
    """The later passes of a purge, captured instead of timed."""
    later: list[tuple[float, object]] = []
    monkeypatch.setattr(replay_memory, "SETTLE_DELAYS_S", (120.0, 600.0))
    monkeypatch.setattr(replay_memory, "_later", lambda delay, fn: later.append((delay, fn)))
    return later


def _fill(world) -> dict[str, str]:
    """Two jobs on agent A, one on agent B, and ada's own conversation with agent A."""
    ada = memory_backend.scoped_actor(AGENT_A, "ada")
    _replay(world, AGENT_A, JOB_1, SID[0], "job one, scenario one")
    _replay(world, AGENT_A, JOB_1, SID[1], "job one, scenario two")
    _replay(world, AGENT_A, JOB_2, SID[2], "job two")
    _replay(world, AGENT_B, JOB_1, SID[3], "the other agent")
    runtime_invoke.invoke_text(world, arn(AGENT_A), "ada's own", session_id=SID[4], actor_id=ada)
    assert world.extract() == 5
    return {"ada": ada, "a1": replay_partition.replay_scope(AGENT_A, JOB_1),
            "a2": replay_partition.replay_scope(AGENT_A, JOB_2),
            "b1": replay_partition.replay_scope(AGENT_B, JOB_1)}


def test_the_jobs_purge_removes_what_its_sessions_left_and_nothing_else(world, monkeypatch,
                                                                       settle):
    scopes = _fill(world)
    _funnel(monkeypatch, world)
    before = {name: (world.objects(prefix), world.records(prefix), world.job_rows(prefix))
              for name, prefix in scopes.items()}
    assert all(objects and records and rows for objects, records, rows in before.values())

    done = replay_memory.purge_jobs(WS, AGENT_A, [JOB_1])

    assert done == {"objects": 4, "objects_failed": 0, "records": 2, "extraction_jobs": 2}
    assert (world.objects(scopes["a1"]), world.records(scopes["a1"]),
            world.job_rows(scopes["a1"])) == ([], [], 0)
    for kept in ("a2", "b1", "ada"):
        assert (world.objects(scopes[kept]), world.records(scopes[kept]),
                world.job_rows(scopes[kept])) == before[kept]
    # again: nothing left to delete, nothing else touched (idempotent)
    assert replay_memory.purge_jobs(WS, AGENT_A, [JOB_1]) == {
        "objects": 0, "objects_failed": 0, "records": 0, "extraction_jobs": 0}
    assert world.records(scopes["ada"]) == before["ada"][1]


def test_a_turn_that_lands_after_the_purge_is_removed_by_a_later_pass(world, monkeypatch,
                                                                     settle):
    """A stopped job's last turn can still be answered by the Runtime, and a queued
    extraction can still run, after the hub let go of the job."""
    _funnel(monkeypatch, world)
    _replay(world, AGENT_A, JOB_1, SID[0], "before the stop")
    replay_memory.purge_jobs(WS, AGENT_A, [JOB_1])
    assert [delay for delay, _fn in settle] == [120.0, 600.0]
    # a queued extraction whose turn event the purge deleted files nothing
    assert world.extract() == 0
    # a turn the Runtime was still answering, and its extraction
    _replay(world, AGENT_A, JOB_1, SID[0], "after the stop")
    assert world.extract() == 1
    scope = replay_partition.replay_scope(AGENT_A, JOB_1)
    assert world.objects(scope) and world.records(scope)
    settle[0][1]()
    assert (world.objects(scope), world.records(scope), world.job_rows(scope)) == ([], [], 0)


def test_the_purge_takes_a_replay_scope_and_nothing_else(world, monkeypatch, settle):
    scopes = _fill(world)
    _funnel(monkeypatch, world)
    for not_a_scope in (scopes["ada"], f"{AGENT_A}__", f"{AGENT_A}__replay-", "", "launchpad-eval",
                        f"{AGENT_A}__ada__replay-{'0' * 16}-",
                        f"{AGENT_A}__replay-{'0' * 15}-", scopes["a1"][:-1]):
        with pytest.raises(ValueError, match="not a replay scope"):
            replay_memory.purge_scope(WS, not_a_scope)
    assert len(world.records()) == 5
    # the agent's own pinned store is the one that is purged
    assert replay_memory.purge_scope(WS, scopes["a1"], "another-store") == {
        "objects": 0, "objects_failed": 0, "records": 0, "extraction_jobs": 0, "left": 0}
    assert len(world.records()) == 5


def test_the_prefix_only_finds_partitions_each_is_deleted_by_its_own_name(world, monkeypatch,
                                                                         settle, caplog):
    """A user name may begin like a job's prefix (`replay-<16 hex>-` and up to
    eight more characters fit the user-name rule), so a person's partition can lie UNDER
    it. Such a name is never a replay partition; the purge leaves it — account or not —
    and says so."""
    _funnel(monkeypatch, world)
    scope = replay_partition.replay_scope(AGENT_A, JOB_1)
    tag = replay_partition.run_tag(JOB_1)
    people = [memory_backend.scoped_actor(AGENT_A, f"replay-{tag}-{rest}")
              for rest in ("", "ab", "12345678")]
    assert all(person.startswith(scope) and users._USERNAME_RE.fullmatch(
        memory_backend.decode_actor(person)["human_actor"]) for person in people)
    for n, person in enumerate(people):
        runtime_invoke.invoke_text(world, arn(AGENT_A), f"person {n}", session_id=SID[4 + n],
                                   actor_id=person)
    _replay(world, AGENT_A, JOB_1, SID[0], "a replayed scenario")
    assert world.extract() == 4

    def held(person: str) -> tuple:
        """What is filed under exactly this partition (one of the names IS the prefix)."""
        from tests.evaluation.replay_world import INDEX, JOBS_INDEX

        return (world.objects(person + "/"),
                sorted(d["text"] for d in world.os.indices[INDEX].values()
                       if d.get("actor_id") == person),
                sum(1 for d in world.os.indices[JOBS_INDEX].values()
                    if d.get("actor_id") == person))

    before = {person: held(person) for person in people}
    assert all(objects and records and rows for objects, records, rows in before.values())
    world.os.requests.clear()

    with caplog.at_level("WARNING"):
        done = replay_memory.purge_scope(WS, scope)

    assert done == {"objects": 2, "objects_failed": 0, "records": 1, "extraction_jobs": 1,
                    "left": 3}
    replayed = replay_partition.replay_actor(AGENT_A, JOB_1, SID[0])
    assert (world.objects(replayed), world.records(replayed), world.job_rows(replayed)) == (
        [], [], 0)
    assert {person: held(person) for person in people} == before
    # every delete names its partitions exactly, and gives way to a concurrent writer
    deletes = [r for r in world.os.requests if r["path"].endswith("/_delete_by_query")]
    assert len(deletes) == 2
    for request in deletes:
        assert request["params"] == {"refresh": "true", "conflicts": "proceed"}
        filters = request["body"]["query"]["bool"]["filter"]
        assert {"terms": {"actor_id": [replayed]}} in filters
        assert not [f for f in filters if "prefix" in f]
    assert replay_memory.purge_jobs(WS, AGENT_A, [JOB_1]) == {
        "objects": 0, "objects_failed": 0, "records": 0, "extraction_jobs": 0}
    assert "3 partition(s) under the job's prefix are not replay partitions" in caplog.text


def test_a_pass_stops_at_the_first_job_that_cannot_be_purged(world, monkeypatch, settle,
                                                             caplog):
    """A store that does not answer costs the run's thread about twenty seconds
    per job; the jobs after the first failure are left to the later passes."""
    _funnel(monkeypatch, world)
    jobs = ["run-x-s0", "run-x-s1", "run-x-s2"]
    for job_id, session_id in zip(jobs, SID, strict=False):
        _replay(world, AGENT_A, job_id, session_id, f"in {job_id}")
    tried: list[str] = []
    real = replay_memory.purge_scope

    def flaky(workspace, scope, store_id=None):
        tried.append(scope)
        if scope == replay_partition.replay_scope(AGENT_A, "run-x-s1") and len(tried) == 2:
            raise RuntimeError("search domain unreachable")
        return real(workspace, scope, store_id)

    monkeypatch.setattr(replay_memory, "purge_scope", flaky)
    with caplog.at_level("WARNING"):
        first = replay_memory.purge_jobs(WS, AGENT_A, jobs)
    assert tried == [replay_partition.replay_scope(AGENT_A, j) for j in jobs[:2]]
    assert first == {"objects": 2, "objects_failed": 0, "records": 0, "extraction_jobs": 0}
    assert "1 later job(s) of this pass not tried" in caplog.text
    # the later pass takes what was left
    settle[0][1]()
    for job_id in jobs:
        assert world.objects(replay_partition.replay_scope(AGENT_A, job_id)) == []


def test_each_pass_walks_the_jobs_from_another_end():
    jobs = ["a", "b", "c", "d", "e"]
    assert [replay_memory._pass_order(jobs, n) for n in range(4)] == [
        ["a", "b", "c", "d", "e"], ["e", "d", "c", "b", "a"], ["c", "d", "e", "a", "b"],
        ["a", "b", "c", "d", "e"]]
    assert replay_memory._pass_order(["only"], 2) == ["only"]
    assert replay_memory._pass_order(jobs, 1) is not jobs


@pytest.mark.parametrize("stuck,passes_needed", [({"run-x-s1"}, 2), ({"run-x-s1", "run-x-s3"}, 3)])
def test_a_job_that_never_purges_does_not_keep_the_others_from_being_tried(
        world, monkeypatch, settle, stuck, passes_needed):
    """A pass stops at the first job that fails. Passes that all started at the same end
    would leave the jobs behind one that fails every time untried in all three."""
    _funnel(monkeypatch, world)
    jobs = [f"run-x-s{n}" for n in range(5)]
    for job_id, session_id in zip(jobs, SID, strict=False):
        _replay(world, AGENT_A, job_id, session_id, f"in {job_id}")
    stuck_scopes = {replay_partition.replay_scope(AGENT_A, job_id) for job_id in stuck}
    real = replay_memory.purge_scope

    def flaky(workspace, scope, store_id=None):
        if scope in stuck_scopes:
            raise RuntimeError("this job's purge fails every time")
        return real(workspace, scope, store_id)

    monkeypatch.setattr(replay_memory, "purge_scope", flaky)

    def left() -> set[str]:
        return {job_id for job_id in jobs
                if world.objects(replay_partition.replay_scope(AGENT_A, job_id))}

    replay_memory.purge_jobs(WS, AGENT_A, jobs)
    assert left() == set(jobs) - {"run-x-s0"}          # the first pass stopped at s1
    assert [delay for delay, _fn in settle] == [120.0, 600.0]
    for number, (_delay, again) in enumerate(settle, start=2):
        again()
        assert (left() == stuck) == (number >= passes_needed), (number, left())
    assert left() == stuck


def test_the_purge_never_fails_the_job_it_follows(world, monkeypatch, settle, caplog):
    assert replay_memory.purge_jobs(WS, None, [JOB_1]) is None
    assert replay_memory.purge_jobs(WS, AGENT_A, []) is None
    assert replay_memory.purge_jobs(ws_ctx({}), AGENT_A, [JOB_1]) is None  # no memory substrate
    assert replay_memory.purge_jobs(WS, "a__b", [JOB_1]) is None  # not an agent id
    assert settle == []

    def boom(*_a, **_k):
        raise RuntimeError("search domain unreachable")

    monkeypatch.setattr(aws_clients, "opensearch_http", boom)
    monkeypatch.setattr(s3_sweep, "delete_prefix", boom)
    with caplog.at_level("WARNING"):
        assert replay_memory.purge_jobs(WS, AGENT_A, [JOB_1]) == {
            "objects": 0, "objects_failed": 0, "records": 0, "extraction_jobs": 0}
    assert "not purged" in caplog.text


def test_deleting_the_agent_removes_what_its_replays_left(world, monkeypatch):
    """The purge that goes with an agent is by ``<agent id>__``, and a replay partition is
    under it. No replay purge has run here — the agent's own covers it."""
    scopes = _fill(world)
    _funnel(monkeypatch, world)
    agent = Agent(id=AGENT_A, name="a", method="zip_runtime", spec={})
    sub = memory_selfhosted.substrate_for(WS)
    assert s3_sweep.delete_prefix(world.s3, sub.bucket,
                                  teardown.snapshot_prefix(agent, sub)).complete
    assert memory_selfhosted.purge_agent_records(WS, AGENT_A) == 4  # 3 replays + ada's
    assert world.objects(f"{AGENT_A}__") == [] and world.records(f"{AGENT_A}__") == []
    assert world.records() == world.records(scopes["b1"]) != []  # the other agent's stay


# ═══ 5. the hub ══════════════════════════════════════════════════════════════════════
def _queued_run(agent, **cols) -> str:
    db = SessionLocal()
    try:
        run = EvalRun(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
                      agent_name=agent.name, mode="evaluators",
                      evaluators=["Builtin.Correctness"],
                      **{"status": "queued", **cols})
        db.add(run)
        db.commit()
        return run.id
    finally:
        db.close()


def _plan(run_id: str, agent, workspace, *, items) -> svc.RunPlan:
    return svc.plan_run(
        run_id, workspace=workspace, agent_arn=agent.arn, agent_id=agent.id, protocol="http",
        service_name="svc.DEFAULT", log_group="/lg", log_groups=["aws/spans", "/lg"],
        items=items, evaluators=["Builtin.Correctness"], mode="evaluators",
        wait_seconds=0, existing_session_ids=None, time_range=None, insights=None,
        actor_model_id=None, initiator=OPERATOR,
    )


@pytest.fixture
def purged(monkeypatch):
    seen: list[tuple[str | None, list[str]]] = []
    monkeypatch.setattr(replay_memory, "purge_jobs",
                        lambda ws, agent_id, job_ids: seen.append((agent_id, list(job_ids))))
    return seen


def test_an_evaluation_runs_job_names_its_agent_and_its_memory_goes_when_it_ends(
        client, monkeypatch, purged):
    db = SessionLocal()
    agent = make_agent(db, name="replayed-agent")
    db.close()
    run_id = _queued_run(agent)
    env, calls = stub_environment(monkeypatch)
    workspace = ws_ctx(id=DEFAULT_WORKSPACE_ID)
    plan = _plan(run_id, agent, workspace, items=[{"prompt": "one"}, {"prompt": "two"}])

    svc.execute_run(run_id, workspace=workspace, plan=plan)

    (job,) = env.submitted
    assert job.spec["target"]["agent_id"] == agent.id
    assert "actor_id" not in job.spec["target"] and "actor_id" not in job.spec
    assert all("actor_id" not in session for session in job.spec["sessions"])
    assert replay_partition.sends_turns(job.job_type, job.spec)
    assert purged == [(agent.id, [job.job_id])]
    assert calls["n"] == 2


def test_a_run_that_fails_or_is_stopped_still_purges(client, monkeypatch, purged):
    db = SessionLocal()
    agent = make_agent(db, name="failing-agent")
    db.close()
    run_id = _queued_run(agent)
    stub_environment(monkeypatch, invoke_errors=[RuntimeError("boom")] * 9)
    workspace = ws_ctx(id=DEFAULT_WORKSPACE_ID)
    svc.execute_run(run_id, workspace=workspace,
                    plan=_plan(run_id, agent, workspace, items=[{"prompt": "one"}]))
    assert purged == [(agent.id, [run_id])]


def test_a_run_that_replayed_nothing_purges_nothing(purged):
    plan = svc.RunPlan(run_id="r", job_type="batch_eval", target={}, sessions=[],
                       replay=False, wait={}, agent_id=AGENT_A)
    tracked = [svc._Tracked(job=JobSpec(job_id="r", job_type="batch_eval", workspace={},
                                        sink={}, spec={}), sessions=[])]
    svc._purge_replay_memory("r", WS, tracked, plan)
    svc._purge_replay_memory("r", WS, [], None)
    assert purged == [(None, ["r"])]


def test_a_resumed_run_purges_by_what_its_row_says(client, purged):
    db = SessionLocal()
    agent = make_agent(db, name="resumed-agent")
    db.close()
    replayed = _queued_run(agent, scenario_map={SID[0]: {"scenario_id": "s"}})
    passive = _queued_run(agent)

    def tracked(run_id):
        return [svc._Tracked(job=JobSpec(job_id=f"{run_id}-s{i}", job_type="batch_eval",
                                         workspace={}, sink={}, spec={}), sessions=[])
                for i in (0, 1)]

    svc._purge_replay_memory(replayed, WS, tracked(replayed), None)
    svc._purge_replay_memory(passive, WS, tracked(passive), None)
    assert purged == [(agent.id, [f"{replayed}-s0", f"{replayed}-s1"]),
                      (None, [f"{passive}-s0", f"{passive}-s1"])]


def test_a_run_whose_watcher_was_reattached_purges_when_it_ends(client, monkeypatch, purged):
    """`reconcile_run`: the poller died with the process, the worker kept replaying."""
    from tests.evaluation.fakes import FakeExecutor

    db = SessionLocal()
    agent = make_agent(db, name="reattached-agent")
    db.close()
    run_id = _queued_run(agent, scenario_map={SID[0]: {"scenario_id": "s"}},
                         status="invoking")
    fake = FakeExecutor()
    fake.complete(run_id, [])
    clock = {"t": 0.0}
    monkeypatch.setattr(svc, "select_executor", lambda settings, job_type: fake)
    monkeypatch.setattr(svc, "POLL_INTERVAL_S", 0.02)
    monkeypatch.setattr(svc, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(svc, "_now", lambda: clock["t"])
    svc.reconcile_run(run_id, mode="evaluators", batch_id=run_id,
                      workspace=ws_ctx(id=DEFAULT_WORKSPACE_ID))
    assert purged == [(agent.id, [run_id])]


def test_a_canarys_traffic_purges_when_its_job_ends(monkeypatch, purged):
    from tests.evaluation.fakes import FakeExecutor
    from tests.optimization.test_traffic import AGENT_META, _owner

    monkeypatch.setattr(traffic, "_sleep", lambda *_a, **_k: None)
    owner = _owner()
    workspace = ws_ctx({"artifacts_bucket": "artifacts"})
    job, assigned = traffic.plan(workspace, AGENT_META, [("s1", "p1")], owner,
                                 evaluators=["Builtin.Helpfulness"], initiator=OPERATOR)
    executor = FakeExecutor()
    executor.complete(job.job_id, [])
    traffic.run(workspace, owner, job, assigned, executor=executor)
    assert purged == [(AGENT_META["id"], [job.job_id])]
    # ... and when the job fails or the watcher gives up
    purged.clear()
    job2, assigned2 = traffic.plan(workspace, AGENT_META, [("s1", "p1")], owner,
                                   evaluators=["Builtin.Helpfulness"], initiator=OPERATOR)

    class Refusing(FakeExecutor):
        def submit(self, ws, job):
            raise AppError("evaluation.worker_missing", "no worker", status_code=503)

    with pytest.raises(AppError):
        traffic.run(workspace, owner, job2, assigned2, executor=Refusing())
    assert purged == [(AGENT_META["id"], [job2.job_id])]


def test_an_optimisers_rollout_memory_goes_when_its_job_ends(monkeypatch, purged):
    run = types.SimpleNamespace(agent_id=AGENT_A)
    row = types.SimpleNamespace(recommendation_id="provider-harness_optimizer-abc")
    recommendations._purge_rollout_memory(WS, run, row)
    assert purged == [(AGENT_A, ["provider-harness_optimizer-abc"])]
    # a provider job that invokes nothing has nothing to purge
    recommendations._purge_rollout_memory(
        WS, run, types.SimpleNamespace(recommendation_id="provider-gepa_lite-abc"))
    assert len(purged) == 1


@pytest.mark.parametrize("ends", ["done", "lost"])
def test_refreshing_an_optimise_job_that_ended_purges_its_rollouts(monkeypatch, purged, ends):
    """`refresh` is where a provider job's terminal state is seen — its result arrived, or
    the job is gone (the server restarted while it ran)."""
    row = types.SimpleNamespace(id="rec-1", status="RUNNING", error=None, result=None,
                                recommendation_id="provider-harness_optimizer-abc")
    run = types.SimpleNamespace(agent_id=AGENT_A)
    done = types.SimpleNamespace(state="COMPLETED", summary={}, error=None)
    fake = types.SimpleNamespace(done=lambda ws, job_id: done if ends == "done" else None,
                                 status=lambda ws, job_id: None)

    def apply_done(row, done, **_kw):
        row.status = "COMPLETED"

    monkeypatch.setattr(recommendations, "_apply_done", apply_done)
    db = types.SimpleNamespace(commit=lambda: None)
    recommendations.refresh(db, row, run, WS, executor=fake)
    assert row.status == ("COMPLETED" if ends == "done" else "FAILED")
    assert purged == [(AGENT_A, ["provider-harness_optimizer-abc"])]
    # a row that already ended is not looked at again
    recommendations.refresh(db, row, run, WS, executor=fake)
    assert len(purged) == 1


def test_the_optimise_job_names_its_agent(client):
    db = SessionLocal()
    try:
        agent = make_agent(db, name="optimised-agent")
        run = EvalRun(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=agent.id,
                      agent_name=agent.name, mode="evaluators", status="completed",
                      evaluators=["Builtin.Correctness"])
        db.add(run)
        db.commit()
        extras = recommendations.optimize_extras(
            db, run, agent, ws_ctx({"artifacts_bucket": "artifacts"}),
            "provider-harness_optimizer-abc", "Builtin.Correctness")
    finally:
        db.close()
    assert extras["target"]["agent_id"] == agent.id and "actor_id" not in extras["target"]
    replay_partition.require_target(extras)


def _job(target: dict | None, *, job_type: str = "batch_eval", **spec) -> JobSpec:
    sessions = spec.pop("sessions", [{"session_id": SID[0], "prompts": ["hello"]}])
    # a job the hub dispatches states whose turns it sends (here: none of the two parts)
    body = {"sessions": sessions, "replay_identity": {"principal": False, "coa": False},
            **spec}
    if target is not None:
        body["target"] = target
    return JobSpec(job_id="job-x", job_type=job_type, workspace={},
                   sink={"bucket": "artifacts", "prefix": "p"}, spec=body)


UNSCOPED = [
    {"runtime_arn": arn(AGENT_A)},                                   # no agent
    {"runtime_arn": arn(AGENT_A), "agent_id": ""},
    {"runtime_arn": arn(AGENT_A), "agent_id": "a__b"},
    {"runtime_arn": arn(AGENT_A), "agent_id": AGENT_A, "actor_id": "launchpad-eval"},
    {"agent_id": AGENT_A, "actor_id": f"{AGENT_A}__ada"},            # names a partition
]


@pytest.mark.parametrize("target", UNSCOPED)
def test_both_executors_refuse_a_job_whose_target_is_not_scoped(target):
    """Before anything is dispatched: the in-process runner is not started, the worker is
    not invoked."""
    started: list[str] = []
    inprocess = eval_executor.InProcessExecutor(
        MemoryStore(), runner=lambda job, sink: started.append(job.job_id))
    with pytest.raises(AppError) as refused:
        inprocess.submit(WS, _job(target))
    assert refused.value.code == "evaluation.replay_target_unscoped"
    assert started == []

    data = types.SimpleNamespace(calls=[])
    data.invoke_agent_runtime = lambda **kw: data.calls.append(kw)
    runtime = runtime_executor.RuntimeExecutor(
        data_client_factory=lambda _ws: data, s3_client_factory=lambda _ws: None,
        worker_resolver=lambda _ws: "arn:worker", worker_release=lambda _ws: "9.9.9-x")
    with pytest.raises(AppError) as refused:
        runtime.submit(ws_ctx({"artifacts_bucket": "artifacts"}), _job(target))
    assert refused.value.code == "evaluation.replay_target_unscoped"
    assert data.calls == []


def test_a_job_without_a_target_runtime_is_not_asked_for_an_agent():
    for target in (None, {}, {"runtime_arn": ""}, {"runtime_arn": "", "protocol": "http"}):
        replay_partition.require_target(_job(target).spec)
        assert not replay_partition.sends_turns("batch_eval", _job(target).spec)


def test_which_jobs_send_turns():
    scoped = {"runtime_arn": arn(AGENT_A), "agent_id": AGENT_A}
    sends = replay_partition.sends_turns
    assert sends("batch_eval", _job(scoped).spec)
    assert sends("batch_eval", _job(scoped, replay=True).spec)
    assert sends("insights", _job(scoped, job_type="insights").spec)
    assert sends("optimize", _job(scoped, job_type="optimize", dataset_prompts=[{}]).spec)
    # scoring what is already there invokes nothing
    assert not sends("batch_eval", _job(scoped, replay=False).spec)
    assert not sends("batch_eval", _job(
        scoped, sessions=[{"session_id": SID[0], "replay": False, "prompts": []}]).spec)
    assert not sends("online_eval", _job(scoped, job_type="online_eval").spec)
    assert not sends("recommend", _job(scoped, job_type="recommend").spec)
    assert not sends("optimize", _job(scoped, job_type="optimize").spec)


class _Data:
    def __init__(self):
        self.calls: list[dict] = []

    def invoke_agent_runtime(self, **kwargs):
        self.calls.append(kwargs)
        body = json.dumps({"state": "ACCEPTED", "job_id": "job-x"}).encode()
        return {"response": types.SimpleNamespace(read=lambda: body),
                "contentType": "application/json"}


class _Store:
    def put_object(self, **_kw):
        return {}


def _runtime(release) -> tuple[runtime_executor.RuntimeExecutor, _Data]:
    data = _Data()
    return runtime_executor.RuntimeExecutor(
        data_client_factory=lambda _ws: data, s3_client_factory=lambda _ws: _Store(),
        worker_resolver=lambda _ws: "arn:worker", worker_release=lambda _ws: release), data


@pytest.mark.parametrize("release", [None, "", "1.0.0-0123456789ab", "0.9.0-x", "garbage",
                                     "1.1.0-0123456789ab"])
def test_a_worker_older_than_the_rule_is_handed_no_replay(release, monkeypatch):
    """Such a worker ignores ``target.agent_id`` and sends its one fixed actor. Between an
    update of the console and the worker's own republish — or after a republish that
    failed — it is still the one serving."""
    monkeypatch.setattr(runtime_executor.job_descriptors, "attach", lambda job: None)
    scoped = {"runtime_arn": arn(AGENT_A), "agent_id": AGENT_A}
    executor, data = _runtime(release)
    workspace = ws_ctx({"artifacts_bucket": "artifacts"})
    with pytest.raises(AppError) as refused:
        executor.submit(workspace, _job(scoped))
    assert refused.value.code == "evaluation.worker_outdated"
    assert refused.value.status_code == 503 and data.calls == []
    # scoring existing sessions invokes no agent: it is not held back
    assert executor.submit(workspace, _job(scoped, replay=False)) == "job-x"
    assert len(data.calls) == 1


def test_a_worker_of_this_release_is_handed_the_replay(monkeypatch):
    monkeypatch.setattr(runtime_executor.job_descriptors, "attach", lambda job: None)
    assert eval_worker.EVAL_WORKER_VERSION == "1.2.0"
    assert replay_partition.worker_derives_partition(eval_worker.release_tag())
    executor, data = _runtime(eval_worker.release_tag())
    job = _job({"runtime_arn": arn(AGENT_A), "agent_id": AGENT_A})
    assert executor.submit(ws_ctx({"artifacts_bucket": "artifacts"}), job) == "job-x"
    sent = json.loads(data.calls[0]["payload"])
    assert sent["spec"]["target"]["agent_id"] == AGENT_A


def test_the_serving_release_is_the_deployed_snapshots_not_the_rows(client):
    """A repair writes the new release on the preset row when it claims it; one that then
    fails leaves the previous worker serving. The newest snapshot that reached AWS is what
    runs."""
    workspace = ws_ctx(id=DEFAULT_WORKSPACE_ID)
    assert runtime_executor.serving_worker_release(workspace) is None  # no preset
    old = {"env": {eval_worker.RELEASE_ENV: "1.0.0-aaaaaaaaaaaa"}}
    new = {"env": {eval_worker.RELEASE_ENV: eval_worker.release_tag()}}
    db = SessionLocal()
    try:
        row = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name=EVAL_WORKER.name,
                    method="zip_runtime", status="active", arn="arn:worker",
                    system_key=EVAL_WORKER_KEY, spec=new)
        db.add(row)
        db.flush()
        assert runtime_executor.serving_worker_release(workspace) is None  # nothing deployed
        db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=row.id, seq=1,
                            spec=old, aws_version="1"))
        db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=row.id, seq=2,
                            spec=new, aws_version=None))  # the failed repair
        db.commit()
        assert runtime_executor.serving_worker_release(workspace) == "1.0.0-aaaaaaaaaaaa"
        assert not replay_partition.worker_derives_partition(
            runtime_executor.serving_worker_release(workspace))
        db.add(SpecSnapshot(workspace_id=DEFAULT_WORKSPACE_ID, agent_id=row.id, seq=3,
                            spec=new, aws_version="2"))
        db.commit()
        assert runtime_executor.serving_worker_release(workspace) == eval_worker.release_tag()
    finally:
        db.query(SpecSnapshot).delete()
        db.query(Agent).filter(Agent.system_key == EVAL_WORKER_KEY).delete()
        db.commit()
        db.close()


def test_an_installed_workers_release_is_told_once_its_deploy_reached_aws(client, monkeypatch):
    """The gate above reads what a real install leaves: the release rides in the preset's
    spec, the publish snapshots it, and a deploy that succeeds stamps the snapshot — until
    then the new worker is not the one serving."""
    import app.routers.system_agents as system_router
    from app.models.ledger import Deployment
    from app.services import snapshots
    from tests.test_system_agents import INSTALL, _mark_ready

    monkeypatch.setattr(system_router, "start_deploy_async", lambda job_id: None)
    _mark_ready()
    body = client.post(INSTALL, json={})
    assert body.status_code in (200, 202), body.text
    workspace = ws_ctx(id=DEFAULT_WORKSPACE_ID)
    assert runtime_executor.serving_worker_release(workspace) is None  # still deploying
    db = SessionLocal()
    try:
        row = db.query(Agent).filter(Agent.system_key == EVAL_WORKER_KEY).one()
        deployment = db.query(Deployment).filter(Deployment.agent_id == row.id).one()
        row.version, row.status = "1", "active"
        snapshots.stamp_deployed(db, deployment.id, row)  # what the pipeline's finish does
        db.commit()
    finally:
        db.close()
    assert runtime_executor.serving_worker_release(workspace) == eval_worker.release_tag()
    assert replay_partition.worker_derives_partition(
        runtime_executor.serving_worker_release(workspace))


def test_the_worker_zip_ships_the_rule():
    manifest = eval_worker.library_manifest()
    shipped = manifest[f"{eval_worker.LIBRARY_PACKAGE}/replay_partition.py"]
    assert shipped == APP / "services" / "strands_eval" / "replay_partition.py"
    source = shipped.read_text(encoding="utf-8")
    assert not [line for line in source.splitlines()
                if line.startswith(("from app", "import app"))]


def test_a_sessions_turns_are_not_looked_up_in_replay_partitions():
    """`observability` finds an unledgered session's turns by trying the agent's actors one
    after another; a run's replay partitions (one per session) are not among them."""
    source = (APP / "services" / "observability.py").read_text(encoding="utf-8")
    assert "and not memory_backend.is_replay_actor(item.get(\"actor_id\"))" in source


# ═══ 6. structural guards ════════════════════════════════════════════════════════════
def _calls(path: Path, name: str) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [node for node in ast.walk(tree) if isinstance(node, ast.Call) and (
        (isinstance(node.func, ast.Attribute) and node.func.attr == name)
        or (isinstance(node.func, ast.Name) and node.func.id == name))]


def _sources() -> list[Path]:
    return sorted(p for p in APP.rglob("*.py") if "__pycache__" not in p.parts)


# Where the product calls InvokeAgentRuntime, and what each call is. A new file here is a
# new way to reach a Runtime: say which partition its turns use before adding it.
INVOKERS = {
    "services/agentcore/runtime.py": "the invoke chain's transport — the three entrances "
                                     "(actor = scoped_actor(agent, the caller))",
    "services/strands_eval/runtime_invoke.py": "the worker's replay (actor = replay_actor)",
    "evaluation/runtime_executor.py": "the hub hands a JobSpec to the evaluation worker "
                                      "(the worker keeps no memory)",
    "templates/a2a_tools.py.tmpl": "a deployed agent asks a peer (the peer's per-context "
                                   "actor, `<peer>__a2a__<context>`)",
}


def test_every_place_that_invokes_a_runtime_is_known():
    found = set()
    for path in [*_sources(), *sorted(APP.rglob("*.tmpl"))]:
        text = path.read_text(encoding="utf-8")
        if re.search(r"\.invoke_agent_runtime\(", text):
            found.add(path.relative_to(APP).as_posix())
    assert found == set(INVOKERS)


def test_the_workers_one_invoke_derives_the_partition_and_has_one_caller():
    """`runtime_invoke.invoke_text` is called from `jobs_batch._invoke` and nowhere else,
    with `actor_id=replay_partition.target_actor(target, job_id, session_id)`; every caller
    of `_invoke` says which job it is."""
    callers = {path.relative_to(APP).as_posix(): calls for path in _sources()
               if (calls := _calls(path, "invoke_text"))}
    assert list(callers) == ["services/strands_eval/jobs_batch.py"]
    (call,) = callers["services/strands_eval/jobs_batch.py"]
    actor = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}["actor_id"]
    assert actor == "replay_partition.target_actor(target, job_id, session_id)"
    replays = _calls(APP / "services" / "strands_eval" / "jobs_batch.py", "_invoke")
    assert len(replays) == 3  # predefined turns, the persona loop, the optimiser's rollouts
    assert all("job_id" in {kw.arg for kw in call.keywords} for call in replays)
    # the three paths' other library modules never reach the data plane themselves
    for name in ("jobs_optimize.py", "simulator.py", "jobs_online.py", "jobs_recommend.py",
                 "insights.py", "engine_core.py"):
        text = (APP / "services" / "strands_eval" / name).read_text(encoding="utf-8")
        assert "invoke_agent_runtime" not in text and "invoke_text(" not in text


def test_no_fixed_replay_actor_is_left_in_the_product():
    """The two names of the shared replay partitions. One stays as the `runtimeUserId` of
    the worker's OWN Runtime — an identity, not a partition — and both in the one module that
    removes what is filed under them. Canary traffic has no `runtimeUserId` every round
    shares: it is its initiator's (`eval_tokens.runtime_user_id`)."""
    allowed = {
        "templates/eval_worker/__init__.py",        # RUNTIME_USER_ID (the worker's own)
        "services/replay_memory_retired.py",        # removes the shared replay partitions
    }
    literal = re.compile(r"""["']launchpad-(?:eval|experiment-traffic)["']""")
    found = {path.relative_to(APP).as_posix() for path in _sources()
             if literal.search(path.read_text(encoding="utf-8"))}
    assert found <= allowed
    traffic_source = (APP / "optimization" / "traffic.py").read_text(encoding="utf-8")
    assert '"actor_id"' not in traffic_source
    for package in ("evaluation", "optimization"):
        for path in sorted((APP / package).rglob("*.py")):
            assert '"actor_id":' not in path.read_text(encoding="utf-8"), path


# The hub functions that send a turn to a Runtime; each takes the turn's partition.
TURN_SENDERS = ("invoke_agent_text", "invoke_agent_events", "chat_stream",
                "invoke_runtime_text", "stream_runtime_events", "send_turn_update",
                "invoke_a2a_text")


def _derives_from_scoped_actor(tree: ast.AST) -> set[str]:
    """Names a function assigns from a `scoped_actor(...)` call."""
    return {
        target.id
        for node in ast.walk(tree) if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Call)
        and ast.unparse(node.value.func).split(".")[-1] == "scoped_actor"
        for target in node.targets if isinstance(target, ast.Name)
    }


def _partition_problem(call: ast.Call, function: ast.AST | None) -> str | None:
    """Why this call does not state a partition the platform derived, or None.

    Accepted — and nothing else: `actor_id=scoped_actor(...)`; `actor_id=<name>` where the
    enclosing function assigned the name from `scoped_actor(...)` or received it as its own
    parameter (the chain handing the caller's value down); `actor_id=kwargs["actor_id"]`;
    `**kwargs` where the SAME function built `kwargs` with `"actor_id": <its parameter>`.
    A literal (`actor_id="default"`), a request field (`req.actor_id`), any other
    expression, or no `actor_id` at all is a problem."""
    params = set()
    if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
        args = function.args
        params = {a.arg for a in [*args.posonlyargs, *args.args, *args.kwonlyargs]}
    derived = _derives_from_scoped_actor(function) if function is not None else set()
    stated = [kw for kw in call.keywords if kw.arg == "actor_id"]
    if stated:
        value = stated[0].value
        if isinstance(value, ast.Call) and ast.unparse(value.func).split(".")[-1] == (
                "scoped_actor"):
            return None
        if isinstance(value, ast.Name) and value.id in params | derived:
            return None
        if ast.unparse(value) in ('kwargs["actor_id"]', "kwargs['actor_id']"):
            return None
        return f"actor_id={ast.unparse(value)} is not a partition the platform derived"
    forwarded = [kw for kw in call.keywords if kw.arg is None and isinstance(kw.value, ast.Name)]
    for kw in forwarded:
        for node in ast.walk(function) if function is not None else ():
            if (isinstance(node, ast.Assign | ast.AnnAssign)
                    and isinstance(node.value, ast.Dict)
                    and kw.value.id in {ast.unparse(t) for t in (
                        node.targets if isinstance(node, ast.Assign) else [node.target])}):
                entries = {ast.unparse(k): v for k, v in zip(
                    node.value.keys, node.value.values, strict=True) if k is not None}
                given = entries.get("'actor_id'")
                if isinstance(given, ast.Name) and given.id in params | derived:
                    return None
    return "no actor_id"


def _turn_calls(source: str) -> list[tuple[ast.Call, ast.AST | None]]:
    """Every call of a turn sender in ``source`` with the function it is made in."""
    tree = ast.parse(source)
    found = []

    def visit(node: ast.AST, function: ast.AST | None) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            function = node if function is None else function  # the outermost def
        if isinstance(node, ast.Call):
            name = node.func.attr if isinstance(node.func, ast.Attribute) else (
                node.func.id if isinstance(node.func, ast.Name) else None)
            if name in TURN_SENDERS:
                found.append((node, function))
        for child in ast.iter_child_nodes(node):
            visit(child, function)

    visit(tree, None)
    return found


def test_every_product_call_that_sends_a_turn_states_a_partition_the_platform_derived():
    """No product call of the chain relies on a default (there is none), and none passes a
    literal or a request field: the partition is always
    `scoped_actor(...)` or the value the chain was handed. So the runtime template's own
    fallback (`default` / `default-user`) is never what a platform request is filed under.

    What this guards: a forgotten `actor_id`, a constant, an expression that is not derived
    from `scoped_actor` in the same function. What it does not: whether `scoped_actor` was
    given the right agent and the right person — that is the behaviour
    `tests/api_access/test_turn_is_the_callers.py` tests."""
    problems: list[str] = []
    seen = 0
    for path in _sources():
        for call, function in _turn_calls(path.read_text(encoding="utf-8")):
            seen += 1
            problem = _partition_problem(call, function)
            if problem:
                problems.append(f"{path.relative_to(APP).as_posix()}:{call.lineno} {problem}")
    assert seen >= 8 and problems == []
    chain = (APP / "services" / "invoke.py").read_text(encoding="utf-8")
    assert 'kwargs.get("actor_id") or "default"' not in chain


def test_no_function_that_sends_a_turn_has_a_default_partition():
    """The chain has no default actor — `default` is the very partition the runtime
    template falls back to. A call that forgets the actor is a TypeError, and `scoped_actor`
    needs its person."""
    import inspect

    from app.services import chat as chat_service
    from app.services import invoke as invoke_service

    senders = [invoke_service.invoke_agent_text, invoke_service.invoke_agent_events,
               chat_service.chat_stream, rt.invoke_runtime_text, rt.stream_runtime_events,
               rt.send_turn_update]
    for function in senders:
        parameter = inspect.signature(function).parameters["actor_id"]
        assert parameter.default is inspect.Parameter.empty, function.__name__
        assert parameter.kind is inspect.Parameter.KEYWORD_ONLY, function.__name__
    agent = types.SimpleNamespace(id="a", status="active", workspace_id=None)
    with pytest.raises(TypeError, match="actor_id"):
        invoke_service.invoke_agent_text(agent, "hi")  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="actor_id"):
        list(chat_service.chat_stream(agent, "hi"))  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="actor_id"):
        rt.invoke_runtime_text(None, "arn", "hi")  # type: ignore[call-arg]
    person = inspect.signature(memory_backend.scoped_actor).parameters["base_actor"]
    assert person.default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        memory_backend.scoped_actor("a")  # type: ignore[call-arg]


@pytest.mark.parametrize("call,problem", [
    ('invoke_agent_text(agent, prompt, actor_id="default")', "not a partition"),
    ('invoke_agent_text(agent, prompt, actor_id=req.actor_id)', "not a partition"),
    ('invoke_agent_text(agent, prompt, actor_id=body["actor_id"])', "not a partition"),
    ('invoke_agent_text(agent, prompt, actor_id=f"{agent.id}__{name}")', "not a partition"),
    ('invoke_agent_text(agent, prompt, actor_id=other)', "not a partition"),
    ("invoke_agent_text(agent, prompt)", "no actor_id"),
    ("rt.invoke_runtime_text(client, arn, prompt, **kwargs)", "no actor_id"),
    ("rt.invoke_runtime_text(client, arn, prompt, **options)", "no actor_id"),
    ('chat_stream(agent, prompt, actor_id=scoped_actor(agent.id, user))', None),
    ("chat_stream(agent, prompt, actor_id=mem)", None),
    ("chat_stream(agent, prompt, actor_id=actor_id)", None),
    ("rt.invoke_runtime_text(client, arn, prompt, **built)", None),
    ('rt.send_turn_update(client, arn, sid, meta, actor_id=kwargs["actor_id"])', None),
])
def test_the_guard_tells_a_wrong_partition_from_a_derived_one(call, problem):
    """The guard itself: not everything spelled `actor_id=` passes it."""
    source = (
        "def entrance(agent, prompt, actor_id, req, body, name, other_arg):\n"
        "    mem = memory_backend.scoped_actor(agent.id, name)\n"
        "    other = something_else(agent)\n"
        "    kwargs = {'session_id': sid}\n"
        "    options = {'actor_id': 'default'}\n"
        "    built: dict = {'session_id': sid, 'actor_id': actor_id}\n"
        f"    return {call}\n"
    )
    ((node, function),) = _turn_calls(source)
    got = _partition_problem(node, function)
    assert (got is None) if problem is None else (got is not None and problem in got), got


def test_every_executor_asks_the_same_question_before_a_job_leaves():
    """`require_replay_target` first thing in each `submit(ws, job)`."""
    submits = []
    for path in sorted((APP / "evaluation").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
            for fn in (n for n in cls.body if isinstance(n, ast.FunctionDef)):
                args = [a.arg for a in fn.args.args]
                if fn.name == "submit" and args[:3] == ["self", "ws", "job"] and fn.body and not (
                        len(fn.body) == 1 and isinstance(fn.body[0], ast.Expr)):
                    submits.append((cls.name, ast.unparse(fn)))
    assert sorted(name for name, _ in submits) == ["InProcessExecutor", "RuntimeExecutor"]
    for name, body in submits:
        assert "require_replay_target(job)" in body, name
