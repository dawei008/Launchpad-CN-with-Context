"""An evaluation is read by the person who started it, the owner of the evaluated agent and
an administrator — in both visibility modes, on every entrance.

The rule is per person, the rule of 运行监控, not "shared inside the environment": a
member does not open another member's run by its id, a canary and an online configuration
do not follow workspace visibility, and the workbench's evaluation figures count the runs
the caller may open.

One table says who reads what (`READERS`); every entrance is asked as every person:

* a reader is answered;
* anybody else is answered exactly as for an id that does not exist — same status, same
  code, same words — and no list, count or summary carries the row.

The judge's text and a replay's transcript keep their own, narrower rule
(`evaluation/privacy.py`, `services/session_visibility.py`: the person whose conversation
or replay it is, and an administrator) — the agent's owner reads the scores of a run
somebody else started on their agent, not what the replay returned to that person.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.core.db import SessionLocal
from app.evaluation import privacy
from app.evaluation.models import EvalRecommendation, EvalResult, EvalRun
from tests import accounts
from tests import test_visibility as tv
from tests.test_conversation_privacy import _person
from tests.test_visibility import (
    _active_agent,
    _add,
    _canary,
    _dataset,
    _isolate,
    _online_config,
)

app, admin = tv.app, tv.admin

PEOPLE = ("ada", "eva", "bob", "carol", "admin")
ADMINS = {"carol", "admin"}
MISSING = "0" * 12  # an id of the kinds' own shape that names nothing
JUDGED = "the judge wrote: the answer quoted the customer's balance"
SESSION = "sess-replayed-by-its-starter-000000000001"

# who reads each row: its starter, the owner of the agent it is on, an administrator
READERS: dict[str, set[str]] = {
    # runs — ada created `ada-agent`; nobody is recorded for `shared-agent`
    "eva_on_adas": {"eva", "ada"} | ADMINS,
    "carol_on_adas": {"ada"} | ADMINS,
    "nobody_on_adas": {"ada"} | ADMINS,      # the built-in administrator's
    "eva_on_shared": {"eva"} | ADMINS,
    "carol_on_shared": set(ADMINS),
    # canaries
    "canary_carol_on_adas": {"ada"} | ADMINS,
    "canary_eva_on_shared": {"eva"} | ADMINS,
    # online configurations (the arm follows its canary)
    "online_carol_on_adas": {"ada"} | ADMINS,
    "online_eva_on_shared": {"eva"} | ADMINS,
    "online_arm_of_carols_canary": {"ada"} | ADMINS,
}
RUNS = [key for key in READERS if "_on_" in key and not key.startswith(("canary", "online"))]
CANARIES = [key for key in READERS if key.startswith("canary")]
ONLINE = [key for key in READERS if key.startswith("online")]


def _run(created_by: str | None, agent: str, agent_name: str, **cols: Any) -> str:
    cols.setdefault("status", "completed")
    run_id = _add(EvalRun(
        agent_id=agent, agent_name=agent_name, mode="evaluators", name="nightly",
        evaluators=["Builtin.Helpfulness"], session_ids=[SESSION], batch_eval_id="batch-1",
        dataset_name="logs:1", scores=[{"evaluator_id": "Builtin.Helpfulness", "score": 0.5}],
        created_by=created_by, created_by_name="somebody" if created_by else None, **cols))
    _add(EvalResult(id=f"{run_id}-0", source="run", run_id=run_id, session_id=SESSION,
                    evaluator_id="Builtin.Helpfulness", level="SESSION", score=0.5,
                    label="Somewhat helpful", explanation=JUDGED))
    _add(EvalRecommendation(id=f"rec{run_id}"[:16], run_id=run_id, kind="system_prompt",
                            recommendation_id="r-1", name="rec", status="COMPLETED",
                            system_prompt="Help users.",
                            result={"system_prompt": "Help users, briefly."}))
    return run_id


@pytest.fixture
def world(app, admin, monkeypatch):
    import app.routers.overview as overview_mod

    monkeypatch.setattr(overview_mod, "_traces_active", lambda _ws: False)
    overview_mod._cache.clear()
    ada_id, ada = _person(app, "ada", permissions=accounts.BUILDER)
    eva_id, eva = _person(app, "eva", permissions=accounts.BUILDER)
    bob_id, bob = _person(app, "bob", permissions=accounts.BUILDER)
    carol_id, carol = _person(app, "carol", role="admin")
    adas, shared = _active_agent("ada-agent", ada_id), _active_agent("shared-agent", None)
    ids = {
        "eva_on_adas": _run(eva_id, adas, "ada-agent"),
        "carol_on_adas": _run(carol_id, adas, "ada-agent"),
        "nobody_on_adas": _run(None, adas, "ada-agent"),
        "eva_on_shared": _run(eva_id, shared, "shared-agent"),
        "carol_on_shared": _run(carol_id, shared, "shared-agent"),
        "canary_carol_on_adas": _canary(carol_id, champion_agent_id=adas,
                                        challenger_agent_id=adas),
        "canary_eva_on_shared": _canary(eva_id, champion_agent_id=shared,
                                        challenger_agent_id=shared),
    }
    ids["online_carol_on_adas"] = _online_config(
        "oe-carol-on-adas-1111111111", "oe_carol_on_adas", carol_id, agent_id=adas)
    ids["online_eva_on_shared"] = _online_config(
        "oe-eva-on-shared-2222222222", "oe_eva_on_shared", eva_id, agent_id=shared)
    tag = ids["canary_carol_on_adas"][:8]
    ids["online_arm_of_carols_canary"] = _online_config(
        f"can_{tag}_arm-3333333333", f"can_{tag}_arm", None, agent_id=adas)
    for key in ONLINE:  # each configuration scored one session in the last day
        _add(EvalResult(id=f"online-{key}"[:32], source="online", config_id=ids[key],
                        session_id=SESSION, evaluator_id="Builtin.Helpfulness",
                        level="SESSION", score=1.0, label="Helpful", explanation=JUDGED))
    clients = {"ada": ada, "eva": eva, "bob": bob, "carol": carol, "admin": admin}
    yield SimpleNamespace(ids=ids, clients=clients, adas=adas, shared=shared,
                          ada_id=ada_id, eva_id=eva_id, bob_id=bob_id, carol_id=carol_id)
    overview_mod._cache.clear()


@pytest.fixture(params=["shared", "isolated"])
def mode(request, world) -> str:
    if request.param == "isolated":
        _isolate()
    return request.param


def _readable(world, who: str, keys: list[str]) -> set[str]:
    return {world.ids[key] for key in keys if who in READERS[key]}


def _answer(response, *ids: str) -> tuple[int, Any, str]:
    """What a caller can tell from an answer, with the ids it was asked about taken out."""
    try:
        body = response.json()
    except ValueError:
        return response.status_code, None, response.text
    text = str(body.get("message"))
    for row_id in ids:
        text = text.replace(row_id, "<id>")
    detail = str(body.get("detail"))
    for row_id in ids:
        detail = detail.replace(row_id, "<id>")
    return response.status_code, body.get("code"), f"{text} | {detail}"


def _call(client, method: str, path: str, body: Any = None):
    return client.request(method, path, **({"json": body} if body is not None else {}))


# ── runs: by id ──────────────────────────────────────────────────────────────────────

REC = {"kinds": ["system_prompt"], "input_source": "manual", "system_prompt": "Help."}

# every route that takes a run id: (method, path with {id} / {rec}, body)
RUN_READS = [
    ("GET", "/api/eval/runs/{id}", None),
    ("GET", "/api/eval/runs/{id}/results", None),
    ("GET", "/api/eval/runs/{id}/recommendation-inputs", None),
    ("GET", "/api/eval/runs/{id}/recommendations", None),
]
RUN_WRITES = [
    ("POST", "/api/eval/runs/{id}/stop", None),
    ("POST", "/api/eval/runs/{id}/recheck", None),
    ("POST", "/api/eval/runs/{id}/rerun", {}),
    ("POST", "/api/eval/runs/{id}/recommendations", REC),
    ("POST", "/api/eval/runs/{id}/recommendations/{rec}/accept", {}),
    ("POST", "/api/eval/runs/{id}/recommendations/{rec}/revise",
     {"system_prompt": "x", "expected_version": "1"}),
    ("DELETE", "/api/eval/runs/{id}", None),
]


def _path(template: str, run_id: str) -> str:
    return template.format(id=run_id, rec=f"rec{run_id}"[:16])


@pytest.mark.parametrize("who", PEOPLE)
@pytest.mark.parametrize("key", RUNS)
def test_a_run_is_opened_by_its_starter_the_agents_owner_and_an_administrator(
        world, mode, who, key):
    client, run_id = world.clients[who], world.ids[key]
    if who in READERS[key]:
        for method, template, body in RUN_READS:
            response = _call(client, method, _path(template, run_id), body)
            assert response.status_code == 200, (template, response.text)
        return
    for method, template, body in RUN_READS + RUN_WRITES:
        refused = _call(client, method, _path(template, run_id), body)
        missing = _call(client, method, _path(template, MISSING), body)
        assert refused.status_code == 404, (template, refused.text)
        assert _answer(refused, run_id, f"rec{run_id}"[:16]) == _answer(
            missing, MISSING, f"rec{MISSING}"[:16]), template
        assert JUDGED not in refused.text and "0.5" not in refused.text
    with SessionLocal() as db:
        assert db.get(EvalRun, run_id) is not None, "a refused DELETE removed nothing"


@pytest.mark.parametrize("who", PEOPLE)
def test_a_comparison_needs_both_runs_to_be_the_callers_to_read(world, mode, who):
    client = world.clients[who]
    mine = sorted(_readable(world, who, RUNS))
    theirs = sorted(set(world.ids[k] for k in RUNS) - set(mine))
    if len(mine) >= 2:
        both = client.get(f"/api/eval/runs/compare?a={mine[0]}&b={mine[1]}")
        assert both.status_code == 200, both.text
    for other in theirs:
        anchor = mine[0] if mine else MISSING
        for a, b in ((anchor, other), (other, anchor)):
            refused = client.get(f"/api/eval/runs/compare?a={a}&b={b}")
            missing = client.get(
                f"/api/eval/runs/compare?a={MISSING if a == other else a}"
                f"&b={MISSING if b == other else b}")
            assert refused.status_code == 404, refused.text
            assert _answer(refused, other) == _answer(missing, MISSING)


@pytest.mark.parametrize("who", PEOPLE)
def test_the_replay_notice_reads_another_persons_run_like_a_missing_one(world, mode, who):
    client = world.clients[who]
    for key in RUNS:
        if who in READERS[key]:
            continue
        agent = world.adas if "adas" in key else world.shared
        base = f"/api/eval/replay-identity?agent_id={agent}&run_id="
        asked, missing = client.get(base + world.ids[key]), client.get(base + MISSING)
        assert asked.status_code == missing.status_code
        if asked.status_code == 200:
            assert asked.json() == missing.json()


# ── runs: the lists and the numbers ──────────────────────────────────────────────────


def _listed(client, path: str, key: str, field: str = "id") -> set[str]:
    response = client.get(path)
    assert response.status_code == 200, response.text
    return {row[field] for row in response.json()[key]}


@pytest.mark.parametrize("who", PEOPLE)
def test_the_run_list_holds_what_the_caller_may_open(world, mode, who):
    client = world.clients[who]
    readable = _readable(world, who, RUNS)
    page = client.get("/api/eval/runs?scope=all").json()
    assert {run["id"] for run in page["runs"]} == readable
    assert page["total"] == len(readable), "the count is the caller's too"
    started = {world.ids[k] for k in RUNS if k.startswith(who)}
    default = _listed(client, "/api/eval/runs", "runs")
    assert default == (readable if who in ADMINS else started)
    for agent in (world.adas, world.shared):
        listed = _listed(client, f"/api/eval/runs?scope=all&agent_id={agent}", "runs")
        assert listed <= readable


@pytest.mark.parametrize("who", PEOPLE)
def test_the_scorecard_counts_what_the_caller_may_open(world, mode, who):
    client = world.clients[who]
    readable = _readable(world, who, RUNS)
    if mode == "isolated" and who == "eva":
        # her own run on ada's agent: workspace isolation hides the agent from her, and a
        # scorecard is an agent's page (the run itself she still opens by id)
        readable -= {world.ids["eva_on_adas"]}
    assert _listed(client, "/api/eval/scorecard?scope=all", "runs") == readable
    for agent in (world.adas, world.shared):
        card = client.get(f"/api/eval/scorecard?scope=all&agent_id={agent}")
        assert card.status_code == 200, card.text
        assert {run["id"] for run in card.json()["runs"]} <= readable


@pytest.mark.parametrize("who", PEOPLE)
def test_the_queue_names_the_runs_the_caller_may_open(world, mode, who, monkeypatch):
    from app.evaluation import routers as eval_routers

    every = [world.ids[key] for key in RUNS]
    monkeypatch.setattr(eval_routers.run_queue, "state", lambda: {
        "running": every[:2], "queued": every[2:], "max_concurrent": 2})
    state = world.clients[who].get("/api/eval/queue").json()
    assert set(state["running"]) | set(state["queued"]) == _readable(world, who, RUNS)


@pytest.mark.parametrize("who", PEOPLE)
def test_the_workbench_figures_are_the_callers_and_say_so(world, mode, who):
    """`GET /api/overview`: a member's pass rate and run count are over the runs they may
    open; an administrator's are the environment's; `eval_scope` says which."""
    body = world.clients[who].get("/api/overview").json()
    readable = _readable(world, who, RUNS)
    assert body["eval_runs"] == len(readable)
    assert body["eval_scope"] == ("environment" if who in ADMINS else "own")
    assert body["services"]["evaluation"] is bool(readable)
    detail = body["service_detail"]["evaluation"]
    assert (detail or {}).get("runs", 0) == len(readable)
    assert body["eval_pass_rate"] == (0.5 if readable else None)


@pytest.mark.parametrize("who", PEOPLE)
def test_the_online_quality_tile_is_the_callers_and_says_so(world, mode, who):
    """`GET /api/overview/online-quality` counts the configurations the caller may open,
    and one member's cached tile is never served to another."""
    for _ in range(2):  # the second answer comes from the cache
        tile = world.clients[who].get("/api/overview/online-quality").json()
        own = [k for k in ONLINE if who in READERS[k] and "arm" not in k]
        assert tile["configs"] == len(own), tile
        assert tile["scores"] == len(own), tile
        assert tile["scope"] == ("environment" if who in ADMINS else "own")


def test_one_members_cached_tile_is_not_another_members(world, mode):
    first = world.clients["ada"].get("/api/overview/online-quality").json()
    assert first["configs"] == 1 and first["cached"] is False
    other = world.clients["bob"].get("/api/overview/online-quality").json()
    assert other["configs"] == 0 and other["cached"] is False


# ── canaries ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", PEOPLE)
@pytest.mark.parametrize("key", CANARIES)
def test_a_canary_is_opened_by_its_starter_the_agents_owner_and_an_administrator(
        world, mode, who, key):
    client, canary = world.clients[who], world.ids[key]
    path = f"/api/runtime-canaries/{canary}"
    if who in READERS[key]:
        assert client.get(path).status_code == 200
        return
    for method, suffix, body in (("GET", "", None),
                                 ("POST", "/action", {"action": "verdict"}),
                                 ("POST", "/action", {"action": "cleanup"})):
        refused = _call(client, method, path + suffix, body)
        missing = _call(client, method, f"/api/runtime-canaries/{MISSING}{suffix}", body)
        assert refused.status_code == 404, refused.text
        assert _answer(refused, canary) == _answer(missing, MISSING)


@pytest.mark.parametrize("who", PEOPLE)
def test_the_canary_list_holds_what_the_caller_may_open(world, mode, who):
    client = world.clients[who]
    readable = _readable(world, who, CANARIES)
    assert _listed(client, "/api/runtime-canaries?scope=all", "canaries") == readable
    assert _listed(client, "/api/runtime-canaries", "canaries") == readable


# ── online evaluation ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", PEOPLE)
@pytest.mark.parametrize("key", ONLINE)
def test_an_online_configuration_is_opened_by_its_starter_the_agents_owner_and_an_administrator(
        world, mode, who, key):
    client, config = world.clients[who], world.ids[key]
    base = f"/api/eval/online/{config}"
    if who in READERS[key]:
        for suffix in ("", "/results", "/reports"):
            assert client.get(base + suffix).status_code == 200, suffix
        assert len(client.get(f"{base}/results").json()["recent"]) == 1
        return
    for method, suffix in (("GET", ""), ("GET", "/results"), ("GET", "/reports"),
                           ("GET", "/reports/batch-1"), ("POST", "/pause"), ("DELETE", "")):
        refused = _call(client, method, base + suffix)
        missing = _call(client, method, f"/api/eval/online/{MISSING}{suffix}")
        assert refused.status_code == 404, (suffix, refused.text)
        assert _answer(refused, config) == _answer(missing, MISSING), suffix
        assert JUDGED not in refused.text


@pytest.mark.parametrize("who", PEOPLE)
def test_the_online_list_holds_what_the_caller_may_open(world, mode, who):
    client = world.clients[who]
    readable = _readable(world, who, ONLINE)
    page = client.get("/api/eval/online?scope=all").json()
    assert {c["config_id"] for c in page["configs"]} == readable
    assert page["total"] == len(readable)
    started = {world.ids[k] for k in ONLINE if k.startswith(f"online_{who}")}
    default = _listed(client, "/api/eval/online", "configs", "config_id")
    assert default == (readable if who in ADMINS else started)


@pytest.mark.parametrize("who", PEOPLE)
def test_the_reports_of_a_configuration_are_the_runs_the_caller_may_open(world, mode, who):
    """A report is an insights run on the configuration's agent: its reader is the
    configuration's (the starter, the agent's owner, an administrator)."""
    config = world.ids["online_carol_on_adas"]
    _add(EvalRun(agent_id=world.adas, agent_name="ada-agent", mode="insights",
                 status="completed", dataset_name=f"online:{config}",
                 batch_eval_id="batch-carol", created_by=world.carol_id))
    client = world.clients[who]
    listed = client.get(f"/api/eval/online/{config}/reports")
    detail = client.get(f"/api/eval/online/{config}/reports/batch-carol")
    if who in READERS["online_carol_on_adas"]:
        assert [r["batch_id"] for r in listed.json()["reports"]] == ["batch-carol"]
        assert detail.status_code == 200, detail.text
    else:
        assert listed.status_code == 404 and detail.status_code == 404


# ── what names a row somewhere else ──────────────────────────────────────────────────


def test_an_in_use_refusal_does_not_name_a_run_the_caller_may_not_open(world, mode):
    """Deleting a dataset an active run still replays is refused with the rows that hold
    it. The refusal stays; a row the caller may not open is counted, not named."""
    dataset = _dataset(world.bob_id, name="bobs-questions")
    held = _run(world.eva_id, world.adas, "ada-agent", status="evaluating",
                dataset_id=dataset)
    refused = world.clients["bob"].delete(f"/api/eval/datasets/{dataset}")
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "dataset.in_use"
    assert held not in refused.text and "nightly" not in refused.text
    referrers = refused.json()["detail"]["referrers"]
    assert [(r["kind"], r["id"], r["name"], r.get("hidden")) for r in referrers] == [
        ("run", None, None, True)]
    named = world.clients["carol"].delete(f"/api/eval/datasets/{dataset}")
    assert named.status_code == 409 and held in named.text


# ── what is shown to a reader who is not the starter ─────────────────────────────────


def test_the_agents_owner_reads_the_scores_not_what_the_replay_returned(world, mode):
    """The run is the owner's to open; what the judge wrote about a replay somebody else
    started is that person's and an administrator's (it ran with THEIR rights)."""
    from app.services import replay_sessions

    run_id = world.ids["eva_on_adas"]
    with SessionLocal() as db:
        replay_sessions.record(
            db, workspace_id="default", agent_id=world.adas, job_id=run_id,
            owner_kind="eval_run", owner_id=run_id, created_by=world.eva_id,
            created_by_name="eva", session_ids=[SESSION])
        db.commit()

    def row(who: str) -> dict[str, Any]:
        body = world.clients[who].get(f"/api/eval/runs/{run_id}/results").json()
        return body["sessions"][0]["results"][0]

    owner = row("ada")
    assert (owner["score"], owner["label"]) == (0.5, "Somewhat helpful")
    assert owner["explanation"] is None and owner["withheld"] == privacy.WITHHELD
    for who in ("eva", "carol", "admin"):
        assert row(who)["explanation"] == JUDGED


# ── 运行监控: what an evaluation left on a session ───────────────────────────────────


def _provenance(monkeypatch, service: str) -> None:
    """The spans log says the session's records all come from `service`."""
    from app.services import observability as obs

    monkeypatch.setattr(obs, "run_insights_queries", lambda queries, *a, **k: {
        key: [{"record_count": 2, "attributed_count": 2, "service_count": 1,
               "service": service}] for key in queries})


def test_a_sessions_online_scores_are_the_configurations_the_caller_may_open(
        world, mode, monkeypatch):
    """The session page of 运行监控 carries what online evaluation scored of the session.
    The session is its opener's; the configuration that scored it is its starter's, the
    agent's owner's and an administrator's — an opener who is none of those is shown no
    score, no judge text and no configuration name."""
    from app.evaluation import online
    from app.models.ledger import ChatSession
    from app.services import observability as obs
    from tests.conftest import ws_ctx

    on_shared = _online_config("oe-carol-on-shared-4444444444", "oe_carol_on_shared",
                               world.carol_id, agent_id=world.shared)
    sessions = {"ada": ("sess-ada-with-her-own-agent-0000000001", world.adas, world.ada_id,
                        world.ids["online_carol_on_adas"]),
                "eva": ("sess-eva-with-the-shared-agent-00000001", world.shared, world.eva_id,
                        on_shared)}
    for who, (sid, agent, user_id, config) in sessions.items():
        _add(ChatSession(agent_id=agent, session_id=sid, actor_id=who, created_by=user_id,
                         created_by_name=who, turns=1))
        _add(EvalResult(id=f"scored-{who}", source="online", config_id=config,
                        session_id=sid, evaluator_id="Builtin.Helpfulness", level="SESSION",
                        score=0.25, label="Not helpful", explanation=JUDGED))

    def stored(session_id, range_key, db, workspace, **_kw):
        return {"session_id": session_id, "range": range_key, "summary": {}, "traces": [],
                "online_scores": online.session_online_scores(db, ws_ctx(), session_id, 24)}

    monkeypatch.setattr(obs, "get_session", stored)

    def scores(who: str, opener: str) -> dict[str, Any]:
        sid, agent, _user, _config = sessions[opener]
        _provenance(monkeypatch, "ada_agent" if agent == world.adas else "shared_agent")
        response = world.clients[who].get(f"/api/observability/sessions/{sid}")
        assert response.status_code == 200, response.text
        return response.json()["online_scores"]

    # ada opened a conversation with her own agent: the configuration on it is hers to read
    owner = scores("ada", "ada")
    assert [block["config_name"] for block in owner["configs"]] == ["oe_carol_on_adas"]
    assert owner["configs"][0]["records"][0]["explanation"] == JUDGED
    # eva opened one with an agent that is not hers; an administrator's configuration
    # scored it
    opener = scores("eva", "eva")
    assert opener["configs"] == [] and opener["total"] == 0
    assert JUDGED not in str(opener) and "oe_carol_on_shared" not in str(opener)
    assert opener["configs_exist"] is True  # she has one of her own (`online_eva_on_shared`)
    for who in ("carol", "admin"):
        for opened_by in ("ada", "eva"):
            assert scores(who, opened_by)["total"] == 1


def test_a_replays_transcript_is_read_through_a_run_the_caller_may_open(
        world, mode, monkeypatch):
    """A replayed session is read through the run that replayed it. A replay without a
    recorded initiator (the ledger holds no row for the run's replay sessions) is still
    read by the rule of the run — not by everybody who can see the agent."""
    from app.services import memory_backend
    from app.services import observability as obs

    sid = "replayed-before-the-ledger-recorded-it-01"
    run_id = _add(EvalRun(agent_id=world.shared, agent_name="shared-agent",
                          dataset_id="ds0000000001", status="completed", session_ids=[sid],
                          scenario_map={sid: {"scenario_id": "s1"}},
                          created_by=world.eva_id))
    monkeypatch.setattr(memory_backend, "_backend", None)
    monkeypatch.setattr(obs, "_eval_content_log_group", lambda ag, ws: f"/logs/{ag.id}")
    monkeypatch.setattr(obs, "eval_turns_from_content_logs", lambda *a, **k: [
        {"role": "USER", "text": "q", "at": "t"}, {"role": "ASSISTANT", "text": "a", "at": "t"}])
    _provenance(monkeypatch, "shared_agent")
    url = f"/api/observability/sessions/{sid}/transcript"
    for who in ("eva", "carol", "admin"):
        body = world.clients[who].get(url).json()["transcript"]
        assert (body["available"], body["source"], body["run_id"]) == (True, "eval", run_id)
    for who in ("ada", "bob"):
        refused = world.clients[who].get(url)
        assert refused.status_code == 404, refused.text
        assert refused.json()["code"] == "observability.session_not_found"


# ── what the agent's own pages say ───────────────────────────────────────────────────


def test_an_agent_in_use_refusal_does_not_name_an_evaluation_the_caller_may_not_open(
        world, mode):
    """Deleting an agent is refused while a run on it is active or a canary is running, and
    the refusal lists them. A discovered runtime has no creator and is detached by any
    member holding `agents.delete` — who is then told only what they may read."""
    from app.models.ledger import Agent

    found = _add(Agent(
        name="found-agent", method="discovered_runtime", status="active", created_by=None,
        arn=tv.ARN.format(rid="found_agent-abcdefghij"), resource_id="found_agent-abcdefghij",
        spec={"name": "found-agent", "method": "discovered_runtime", "protocol": "http"}))
    run = _run(world.eva_id, found, "found-agent", status="queued")
    canary = _canary(world.eva_id, champion_agent_id=found, challenger_agent_id=found,
                     status="running")
    refused = world.clients["bob"].delete(f"/api/agents/{found}")
    assert refused.status_code == 409 and refused.json()["code"] == "agent.in_use"
    assert run not in refused.text and canary not in refused.text
    assert "nightly" not in refused.text
    detail = refused.json()["detail"]
    assert detail["runs"] == [{"id": None, "name": None, "status": "queued", "hidden": True}]
    assert detail["canaries"] == [
        {"id": None, "name": None, "status": "running", "stage": None, "hidden": True}]
    for who in ("eva", "carol", "admin"):  # the starter and the administrators are told
        named = world.clients[who].delete(f"/api/agents/{found}")
        assert named.status_code == 409, named.text
        assert named.json()["detail"]["runs"][0]["id"] == run
        assert named.json()["detail"]["canaries"][0]["id"] == canary


def test_an_agents_version_history_tells_only_a_reader_about_its_canaries(
        world, mode, monkeypatch):
    """A canary's promote and rollback write a version of the agent, and its endpoints are
    the agent's. Whoever sees the agent reads its versions; that one of them came from a
    canary, how the canary ended and that one is running are the canary's — its starter's
    here ada's as the agent's creator, and an administrator's."""
    from app.models.ledger import SpecSnapshot
    from app.routers import agents as agents_router

    _add(SpecSnapshot(agent_id=world.adas, seq=7, spec={"name": "ada-agent"}, aws_version="7",
                      created_by=world.carol_id, created_by_name="carol",
                      note="canary rolled back"))
    _add(SpecSnapshot(agent_id=world.adas, seq=8, spec={"name": "ada-agent"}, aws_version="8",
                      created_by=world.ada_id, created_by_name="ada", note="redeploy"))
    monkeypatch.setattr(agents_router, "control_client", lambda _ws=None: object())
    monkeypatch.setattr(agents_router, "list_agent_versions", lambda control, agent: {
        "kind": "runtime", "resource_id": agent.resource_id, "versions": [],
        "endpoints": [{"name": "DEFAULT"}, {"name": "stable"}, {"name": "treatment"}],
        "latest_version": "8", "ledger_version": "8",
        "canary_endpoints": ["stable", "treatment"]})
    base = f"/api/agents/{world.adas}"
    for who in PEOPLE:
        client = world.clients[who]
        reads = who == "ada" or who in ADMINS
        listed = client.get(f"{base}/snapshots")
        if mode == "isolated" and not reads:  # the agent itself is hidden from them
            assert listed.status_code == 404
            continue
        notes = {snap["seq"]: snap["note"] for snap in listed.json()["snapshots"]}
        assert notes[8] == "redeploy"
        assert notes[7] == ("canary rolled back" if reads else None), who
        assert ("canary" in listed.text) is reads, who
        one = client.get(f"{base}/snapshots/7").json()
        assert one["note"] == ("canary rolled back" if reads else None)
        diff = client.get(f"{base}/snapshots/diff?from_seq=7&to_seq=8")
        assert ("canary" in diff.text) is reads, who
        versions = client.get(f"{base}/versions").json()
        assert versions["canary_endpoints"] == (["stable", "treatment"] if reads else [])
        assert [e["name"] for e in versions["endpoints"]] == (
            ["DEFAULT", "stable", "treatment"] if reads else ["DEFAULT"])
    if mode == "shared":
        # eva started a run on ada's agent: its scorecard carries the agent's timeline
        card = world.clients["eva"].get(
            f"/api/eval/scorecard?scope=all&agent_id={world.adas}")
        assert card.status_code == 200 and "canary" not in card.text, card.text
        hers = world.clients["ada"].get(
            f"/api/eval/scorecard?scope=all&agent_id={world.adas}")
        assert "canary rolled back" in hers.text
        # … and so does the comparison of two runs of hers across those versions
        runs = [_run(world.eva_id, world.adas, "ada-agent", agent_snapshot_seq=seq)
                for seq in (6, 8)]
        _add(SpecSnapshot(agent_id=world.adas, seq=6, spec={"name": "ada-agent"},
                          aws_version="6", created_by=world.ada_id, created_by_name="ada"))
        url = f"/api/eval/runs/compare?a={runs[0]}&b={runs[1]}"
        mine = world.clients["eva"].get(url)
        assert mine.status_code == 200, mine.text
        assert [s["seq"] for s in mine.json()["config"]["between"]] == [7, 8]
        assert "canary" not in mine.text
        assert "canary rolled back" in world.clients["ada"].get(url).text


def test_an_account_acting_without_a_console_session_is_a_member_to_this_rule(world):
    """`visibility.viewer_for_account` (what `/v1` builds for a person's access
    credential): `/v1` has no evaluation route, and a route added there must not read
    everybody's evaluations because a shared workspace filters nothing else."""
    from app.evaluation import eval_access
    from app.models.ledger import Workspace
    from app.services import visibility

    with SessionLocal() as db:
        workspace = db.get(Workspace, "default")
        member = visibility.viewer_for_account(db, workspace, world.bob_id)
        assert member.member and not member.filters  # shared: nothing else is filtered
        assert not eval_access.reads(member, db, "default", world.eva_id, world.adas)
        owner = visibility.viewer_for_account(db, workspace, world.ada_id)
        assert eval_access.reads(owner, db, "default", world.eva_id, world.adas)
        administrator = visibility.viewer_for_account(db, workspace, world.carol_id)
        assert not administrator.member
        assert eval_access.reads(administrator, db, "default", world.eva_id, world.shared)
