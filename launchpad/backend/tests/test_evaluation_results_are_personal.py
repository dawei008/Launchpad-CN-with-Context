"""评估中心 lists a member their own entries by default, and offers only agents they can use.

The overview, the task list and the 灰度 list do not show a new member other people's
entries, and the agent pickers do not offer other members' agents or the platform's own
evaluation program — as 运行监控 lists a member their own sessions only.

This file is about the lists and the pickers, on the server. Who may OPEN an evaluation
by its id is a rule of its own (users-and-ownership §7.6: its starter, the evaluated
agent's creator, an administrator — `tests/test_evaluation_is_per_person.py`).

* the run list, the scorecard, the online-evaluation list and the 灰度 list show a member
  what THEY started by default (`scope=mine`; a canary also when it is on an agent they
  created). `scope=all` lists what they may open by id — by §7.6 that adds only the
  evaluations on an agent they created;
* an evaluation is not started on a platform preset (422 `run.system_agent`);
* a canary is started by the agent's creator or an administrator (403 `agent.forbidden`)
  — it changes what the agent serves, so holding `agents.deploy` and seeing the agent
  is not enough.
"""

from types import SimpleNamespace

import pytest

from app.evaluation.models import EvalRun
from tests import accounts
from tests import test_visibility as tv
from tests.test_conversation_privacy import _person
from tests.test_visibility import _active_agent, _add, _canary, _isolate, _online_config

app, admin = tv.app, tv.admin


def _run(created_by: str | None, agent: str) -> str:
    return _add(EvalRun(agent_id=agent, agent_name="ada-agent", status="completed",
                        mode="evaluators", created_by=created_by))


@pytest.fixture
def world(app, admin):
    ada_id, ada = _person(app, "ada", permissions=accounts.BUILDER)
    eva_id, eva = _person(app, "eva", permissions=accounts.BUILDER)
    carol_id, carol = _person(app, "carol", role="admin")
    agent = _active_agent("ada-agent", ada_id)
    runs = SimpleNamespace(
        ada=_run(ada_id, agent), eva=_run(eva_id, agent), carol=_run(carol_id, agent),
        nobody=_run(None, agent),  # the built-in administrator's
    )
    canaries = SimpleNamespace(
        ada=_canary(ada_id, champion_agent_id=agent, challenger_agent_id=agent),
        # carol (an administrator) started one on ada's agent, and one on nobody's agent
        on_adas=_canary(carol_id, champion_agent_id=agent, challenger_agent_id=agent),
        elsewhere=_canary(carol_id),
    )
    _online_config("oc-carol", "sampled-by-carol", carol_id, agent_id=agent)
    return SimpleNamespace(ada=ada, eva=eva, carol=carol, admin=admin, runs=runs,
                           canaries=canaries, agent=agent)


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


def _runs(client) -> set[str]:
    response = client.get("/api/eval/runs")
    assert response.status_code == 200, response.text
    assert response.json()["total"] == len(response.json()["runs"])
    return {run["id"] for run in response.json()["runs"]}


def _canaries(client) -> set[str]:
    response = client.get("/api/runtime-canaries")
    assert response.status_code == 200, response.text
    return {row["id"] for row in response.json()["canaries"]}


def test_a_member_lists_the_runs_they_started(world, mode):
    assert _runs(world.ada) == {world.runs.ada}
    assert _runs(world.eva) == {world.runs.eva}
    everything = {world.runs.ada, world.runs.eva, world.runs.carol, world.runs.nobody}
    for client in (world.carol, world.admin):
        assert _runs(client) == everything


def test_scope_all_lists_what_the_member_may_open_and_nothing_more(world, mode):
    listed = {run["id"] for run in world.eva.get("/api/eval/runs?scope=all").json()["runs"]}
    everything = (world.runs.ada, world.runs.eva, world.runs.carol, world.runs.nobody)
    openable = {run for run in everything
                if world.eva.get(f"/api/eval/runs/{run}").status_code == 200}
    assert listed == openable == {world.runs.eva}
    # ada created the agent: every run on it is hers to open, whoever started it
    hers = {run["id"] for run in world.ada.get("/api/eval/runs?scope=all").json()["runs"]}
    assert hers == set(everything)


def test_the_scorecard_counts_the_callers_own_runs_by_default(world, mode):
    def scored(client, query: str = "") -> set[str]:
        response = client.get(f"/api/eval/scorecard{query}")
        assert response.status_code == 200, response.text
        return {run["id"] for run in response.json()["runs"]}

    assert scored(world.eva) <= {world.runs.eva}
    assert not scored(world.ada) & {world.runs.eva, world.runs.carol, world.runs.nobody}
    assert world.runs.carol in scored(world.carol)
    assert scored(world.eva) <= scored(world.eva, "?scope=all")


def test_the_online_evaluation_list_is_the_callers_own_by_default(world, mode):
    for client in (world.ada, world.eva):
        mine = client.get("/api/eval/online")
        assert mine.status_code == 200, mine.text
        assert mine.json() == {"configs": [], "total": 0}
    # `scope=all`: the configuration samples ada's agent, so it is hers to open — not eva's
    everything = world.ada.get("/api/eval/online?scope=all")
    assert everything.status_code == 200 and "sampled-by-carol" in everything.text
    assert world.eva.get("/api/eval/online?scope=all").json() == {"configs": [], "total": 0}
    listed = world.carol.get("/api/eval/online")
    assert listed.status_code == 200 and "sampled-by-carol" in listed.text, listed.text


def test_a_members_canary_list_is_their_own_by_default(world, mode):
    """Their own: the canaries they started and the ones on an agent they created — which
    is also everything they may open by id (§7.6), so `scope=all` adds nothing."""
    c = world.canaries
    assert _canaries(world.ada) == {c.ada, c.on_adas}
    assert _canaries(world.eva) == set()
    for client in (world.carol, world.admin):
        assert _canaries(client) == {c.ada, c.on_adas, c.elsewhere}
    everything = world.eva.get("/api/runtime-canaries?scope=all")
    assert everything.status_code == 200, everything.text
    listed = {row["id"] for row in everything.json()["canaries"]}
    openable = {cid for cid in (c.ada, c.on_adas, c.elsewhere)
                if world.eva.get(f"/api/runtime-canaries/{cid}").status_code == 200}
    assert listed == openable == set()


# ── what the pickers of 评估中心 offer is what the server accepts ─────────────────────


def test_a_canary_is_started_by_the_agents_creator_or_an_administrator(world, mode):
    """A canary publishes a candidate version of the agent and routes its traffic: it
    changes what the agent serves. Holding `agents.deploy` and seeing an agent is not enough
    to start one on it — not on another member's."""
    body = {"agent_id": world.agent, "candidate": {"system_prompt": "be brief"}}
    refused = world.eva.post("/api/runtime-canaries", json=body)
    if mode == "isolated":  # ada's agent is not eva's to see: the route's own miss
        assert refused.status_code == 400, refused.text
        assert refused.json()["code"] == "canary.agent_not_active"
    else:
        assert refused.status_code == 403, refused.text
        assert refused.json()["code"] == "agent.forbidden"
    assert _canaries(world.carol) == {world.canaries.ada, world.canaries.on_adas,
                                      world.canaries.elsewhere}, "nothing was created"


def test_the_platforms_own_evaluation_program_is_not_evaluated(world, mode):
    from app.models.ledger import Agent
    from tests.test_visibility import SessionLocal

    db = SessionLocal()
    try:
        preset = Agent(workspace_id="default", name="launchpad-eval-worker", method="zip_runtime",
                       status="active", system_key="eval-worker", resource_id="w-abcdefghij",
                       arn="arn:aws-cn:bedrock-agentcore:cn-northwest-1:1:runtime/w-abcdefghij")
        db.add(preset)
        db.commit()
        preset_id = preset.id
    finally:
        db.close()
    for client in (world.ada, world.carol):
        response = client.post("/api/eval/runs", json={
            "agent_id": preset_id, "evaluators": ["Builtin.Helpfulness"], "lookback_hours": 1})
        assert response.status_code == 422, response.text
        assert response.json()["code"] == "run.system_agent", response.text
