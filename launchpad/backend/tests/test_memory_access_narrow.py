"""The operator's step on an environment upgraded from a release that granted every agent
the whole memory store: list what narrowing changes, then change it — agents already
deployed are not deployed again.

The roles here carry the policy release 1.0.11 wrote (`fixtures/agent_role_policy_1_0_11.json`,
that release's own builder), and the index's read-write mapping names the agent wildcard
that release mapped. `plan` is read-only; `apply` writes the agent's index role and sender
entry first, then the narrowed policy, and takes the agent roles out of the mapping last —
and only when every agent has its own role on the index.
"""

from __future__ import annotations

import copy
import importlib.util
import io
import json
import os
import subprocess
from pathlib import Path

import pytest

from app.core.db import SessionLocal
from app.models.ledger import Agent
from app.services import agent_iam, memory_access
from app.services import memory_bootstrap as mb
from app.services import opensearch_http as core
from tests.conftest import set_default_resources
from tests.model_fixtures import GW_GLM
from tests.test_agent_iam_lifecycle import StubIam
from tests.test_memory_agent_scope import allowed

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "agent_role_policy_1_0_11.json").read_text())
BUCKET = "launchpad-artifacts-100000000001-cn-northwest-1-t1"
DOMAIN = "arn:aws-cn:es:cn-northwest-1:100000000001:domain/lp-memory-cn-northwest-1-t1"
# the shared execution role's name begins like an agent role's (the stack names it so)
SHARED = "arn:aws:iam::100000000001:role/launchpad-agent-execution-role-us-west-2-t1"
EXTRACTOR = "arn:aws:iam::100000000001:role/launchpad-memory-extractor-us-west-2-t1"
RESOURCES = {
    "artifacts_bucket": BUCKET, "memory_id": "launchpad_memory-default",
    "memory_bucket": BUCKET, "memory_prefix": "memory",
    "memory_os_endpoint": "search-lp.example", "memory_os_domain_arn": DOMAIN,
    "memory_queue_url": "https://sqs.example/q", "execution_role_arn": SHARED,
    "memory_extractor_role_arn": EXTRACTOR,
}
A = "a1b2c3d4e5f60718293a4b5c6d7e8f90"
B = "0c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5"
C = "9f8e7d6c5b4a43210fedcba987654321"
MAPPING = f"/_plugins/_security/api/rolesmapping/{mb.security_role()}"


def _spec(name: str, memory: bool = True) -> dict:
    return {"name": name, "method": "zip_runtime", "system_prompt": "p", "model_id": GW_GLM,
            "memory": {"short_term": memory, "long_term": memory}}


@pytest.fixture
def env(client, memory_access_world, monkeypatch):
    """Three agents as release 1.0.11 left them: two with memory (a template agent and an
    own-code one), one without; the wildcard in the read-write mapping."""
    set_default_resources(RESOURCES)
    iam = StubIam()
    monkeypatch.setattr(memory_access, "_iam", lambda _ws: iam)
    db = SessionLocal()
    for agent_id, name, kind in ((A, "alpha", "template"), (B, "beta", "own_code"),
                                 (C, "gamma", "no_memory")):
        db.add(Agent(id=agent_id, name=name, method="zip_runtime", status="active",
                     workspace_id="default", spec=_spec(name, kind != "no_memory")))
        role = agent_iam.role_name_for(name, agent_id)
        iam.roles[role] = {"trust": "{}", "policies": {
            agent_iam.capability_policy_name(name): copy.deepcopy(FIXTURE["documents"][kind])}}
    db.commit()
    api = memory_access_world.opensearch
    workspace = memory_access.contexts(db)["default"]
    pattern = workspace.arn("iam", agent_iam.agent_role_pattern(), region="")
    shared = workspace.arn("iam", SHARED.rsplit(":", 1)[1], region="")
    assert mb.agent_role_entries([shared], pattern) == [shared]   # it does match the wildcard
    resources = {**RESOURCES, "execution_role_arn": shared}
    set_default_resources(resources)
    api.security[MAPPING] = {"users": [shared, EXTRACTOR, pattern]}

    class Env:
        pass

    e = Env()
    e.db, e.iam, e.api, e.s3, e.pattern = db, iam, api, memory_access_world.s3, pattern
    e.shared, e.arn = shared, lambda role: workspace.arn("iam", f"role/{role}", region="")
    e.role_id = memory_access_world.role_id
    e.policy = lambda name, agent_id: iam.roles[agent_iam.role_name_for(name, agent_id)][
        "policies"][agent_iam.capability_policy_name(name)]
    yield e
    db.close()


def _other_event(agent_id: str) -> str:
    return (f"arn:aws-cn:s3:::{BUCKET}/memory/launchpad_memory-default/"
            f"{agent_id}__alice/session_s/events/e.json")


def test_the_list_says_what_would_change_and_changes_nothing(env):
    before_roles = copy.deepcopy(env.iam.roles)
    before_security = copy.deepcopy(env.api.security)
    plan = memory_access.plan(env.db)
    assert [row.name for row in plan.agents] == ["alpha", "beta"]     # gamma has no memory grant
    for row in plan.agents:
        assert row.narrow_policy and row.make_index_role and row.register_sender
        assert [s["Sid"] for s in row.before] == [
            "MemorySnapshotObjects", "MemorySnapshotList", "MemoryExtractionQueue", "MemorySearch"]
        assert [s["Sid"] for s in row.after] == [
            "MemorySnapshotObjects", "MemorySnapshotList", "MemoryExtractionQueue",
            "MemorySearch", "MemoryRecordRead"]
        assert row.after[0]["Resource"][0].endswith(f"/{row.agent_id}__*")
    assert plan.mapped_agent_roles == [env.pattern] and plan.pending
    assert env.iam.roles == before_roles and env.api.security == before_security
    assert env.api.writes == [] and env.s3.objects == {}
    assert not [c for c in env.iam.calls if c.startswith(("put_", "create_", "delete_", "update_"))]


def test_applying_narrows_every_role_in_place(env):
    # before: alpha's role reads beta's events and writes the index
    assert allowed(env.policy("alpha", A), "s3:GetObject", _other_event(B))
    assert allowed(env.policy("alpha", A), "es:ESHttpPut", f"{DOMAIN}/launchpad-t1-memory/_doc/x")
    lines: list[str] = []
    result = memory_access.apply(env.db, lines.append)
    assert not result.pending and result.failures == []
    for name, agent_id, other in (("alpha", A, B), ("beta", B, A)):
        doc = env.policy(name, agent_id)
        assert not allowed(doc, "s3:GetObject", _other_event(other))
        assert allowed(doc, "s3:GetObject", _other_event(agent_id))
        assert not allowed(doc, "es:ESHttpPut", f"{DOMAIN}/launchpad-t1-memory/_doc/x")
        assert allowed(doc, "es:ESHttpPost", f"{DOMAIN}/launchpad-t1-memory/_search")
        role_arn = env.arn(agent_iam.role_name_for(name, agent_id))
        assert mb.agent_access_state(env.api, agent_id, role_arn)
        entry = json.loads(env.s3.objects[(BUCKET, memory_access.sender_key(
            env.role_id(agent_iam.role_name_for(name, agent_id))))]["Body"])
        assert entry["agent_id"] == agent_id
    # the role of the agent without memory was not touched
    assert env.policy("gamma", C) == FIXTURE["documents"]["no_memory"]
    # the wildcard is gone; the shared role (whose name begins alike) and the function stay
    assert env.api.security[MAPPING]["users"] == [env.shared, EXTRACTOR]
    # and a second run finds nothing and writes nothing
    writes, puts = list(env.api.writes), [c for c in env.iam.calls if c.startswith("put_")]
    again = memory_access.apply(env.db)
    assert not again.pending and env.api.writes == writes
    assert [c for c in env.iam.calls if c.startswith("put_")] == puts
    assert not memory_access.plan(env.db).pending


def test_what_cannot_be_changed_is_listed_and_the_others_go_on(env, monkeypatch):
    real_put = env.iam.put_role_policy

    def put(RoleName, PolicyName, PolicyDocument):
        if "alpha" in RoleName:
            raise type("AccessDenied", (Exception,), {
                "response": {"Error": {"Code": "AccessDenied"}}})()
        return real_put(RoleName=RoleName, PolicyName=PolicyName, PolicyDocument=PolicyDocument)

    monkeypatch.setattr(env.iam, "put_role_policy", put)
    result = memory_access.apply(env.db)
    by_name = {row.name: row for row in result.agents}
    assert by_name["alpha"].narrow_policy and by_name["alpha"].failed == {
        "role policy": "AccessDenied"}
    assert not by_name["beta"].pending and by_name["beta"].failed == {}
    assert result.failures == ["alpha: role policy: AccessDenied"]
    # both have their index roles, so the wildcard still leaves the mapping
    assert env.api.security[MAPPING]["users"] == [env.shared, EXTRACTOR]


def test_the_wildcard_stays_while_an_agent_has_no_index_role_of_its_own(env, monkeypatch):
    """Taking the wildcard away first would leave that agent recalling nothing."""
    real = env.api.request

    def request(method, path, body=None, params=None):
        if method == "PUT" and path.endswith(f"roles/launchpad_memory_agent_t1_{B}"):
            raise core.OpenSearchError(503, "busy")
        return real(method, path, body, params)

    monkeypatch.setattr(env.api, "request", request)
    result = memory_access.apply(env.db)
    assert env.pattern in env.api.security[MAPPING]["users"]
    assert result.mapped_agent_roles == [env.pattern]
    assert "beta: index role: HTTP 503" in result.failures
    assert any("no index role yet for beta" in line for line in result.failures)
    # alpha is narrowed all the same
    assert not allowed(env.policy("alpha", A), "s3:GetObject", _other_event(B))


def test_an_index_role_no_agent_holds_any_more_is_found_by_its_name_and_removed(env):
    """Every agent's role and mapping on the index carry the agent's id in their name, so
    they can be taken away without the agent: one whose agent was deleted while the index
    could not be reached, one whose agent turned memory off — and, when agents stop reading
    the index altogether, all of them."""
    memory_access.apply(env.db)
    gone = "f" * 32
    mb.ensure_agent_access(env.api, gone, "arn:aws:iam::1:role/launchpad-agent-gone-ffffffff-t1")
    mb.ensure_agent_access(env.api, C, "arn:aws:iam::1:role/launchpad-agent-gamma-9f8e7d6c-t1")
    assert mb.agent_access_ids(env.api) == sorted([A, B, C, gone])
    plan = memory_access.plan(env.db)
    assert plan.stale_index_roles == sorted([C, gone]) and plan.pending   # gamma has no grant
    writes = list(env.api.writes)
    assert memory_access.plan(env.db).stale_index_roles == sorted([C, gone])
    assert env.api.writes == writes                                       # the list reads only
    after = memory_access.apply(env.db)
    assert after.stale_index_roles == [] and not after.pending and after.failures == []
    assert mb.agent_access_ids(env.api) == sorted([A, B])
    # a mapping left without its role is found too
    name = f"/_plugins/_security/api/rolesmapping/launchpad_memory_agent_t1_{gone}"
    env.api.security[name] = {"users": ["arn:aws:iam::1:role/x"]}
    assert memory_access.plan(env.db).stale_index_roles == [gone]


def test_the_bootstrap_registers_the_senders_and_narrows_nothing(env):
    before = copy.deepcopy(env.iam.roles)
    counts = memory_access.register_senders(env.db)
    assert counts == {"registered": 2, "unchanged": 0, "failed": 0}
    assert sorted(key for (_b, key) in env.s3.objects) == sorted(
        memory_access.sender_key(env.role_id(agent_iam.role_name_for(name, agent_id)))
        for name, agent_id in (("alpha", A), ("beta", B)))
    assert env.iam.roles == before and env.api.writes == []
    assert env.pattern in env.api.security[MAPPING]["users"]
    assert memory_access.register_senders(env.db) == {
        "registered": 0, "unchanged": 2, "failed": 0}


def test_the_entry_names_the_registrys_providers_whatever_this_process_has_published(env):
    """The bootstrap and the operator's command are processes of their own: neither has to
    have published the model catalog. An entry written from an empty snapshot would list no
    provider, and the function would then drop every extraction message of the agent."""
    from app.schemas import model_catalog
    from tests.conftest import REAL_EMPTY_CATALOG
    from tests.model_fixtures import MODELGW_BASE_URL, MODELGW_CREDENTIAL

    memory_access.register_senders(env.db)
    model_catalog.publish(REAL_EMPTY_CATALOG)            # a process that published nothing
    assert not model_catalog.current().providers
    assert memory_access.sender_entry(A, env.db)["providers"] == [
        {"credential_provider": MODELGW_CREDENTIAL, "base_url": MODELGW_BASE_URL}]
    assert memory_access.sender_entry(A)["providers"] == memory_access.sender_entry(
        A, env.db)["providers"]
    # and the list after the bootstrap finds the senders registered, as they are
    assert not [row.name for row in memory_access.plan(env.db).agents if row.register_sender]
    assert memory_access.register_senders(env.db) == {
        "registered": 0, "unchanged": 2, "failed": 0}


def test_an_agent_that_was_never_deployed_has_nothing_to_register(env):
    db = env.db
    db.add(Agent(id="1" * 32, name="draft", method="zip_runtime", status="failed",
                 workspace_id="default", spec=_spec("draft")))
    db.commit()
    assert memory_access.register_senders(db)["failed"] == 0
    assert [row.name for row in memory_access.plan(db).agents] == ["alpha", "beta"]


def test_an_agent_that_cannot_be_read_is_not_changed_and_keeps_the_wildcard(env, monkeypatch):
    """What `plan` could not read of an agent is not known to be in place: nothing of that
    agent is written, and the agent roles stay in the read-write mapping — without its own
    role on the index it would recall nothing once they are gone."""
    real = env.api.request

    def request(method, path, body=None, params=None):
        if method == "GET" and path.endswith(f"roles/launchpad_memory_agent_t1_{B}"):
            raise core.OpenSearchError(503, "busy")
        return real(method, path, body, params)

    monkeypatch.setattr(env.api, "request", request)
    before = copy.deepcopy(env.policy("beta", B))
    result = memory_access.apply(env.db)
    by_name = {row.name: row for row in result.agents}
    assert by_name["beta"].unreadable == "index role or sender entry (HTTP 503)"
    assert env.policy("beta", B) == before                          # not narrowed blind
    assert not [key for (_b, key) in env.s3.objects
                if key == memory_access.sender_key(env.role_id(
                    agent_iam.role_name_for("beta", B)))]
    assert env.pattern in env.api.security[MAPPING]["users"]        # the wildcard stays
    assert "no index role yet for beta" in result.mapping_failed
    assert "beta: not read: index role or sender entry (HTTP 503)" in result.failures
    # alpha was done all the same
    assert not allowed(env.policy("alpha", A), "s3:GetObject", _other_event(B))


# ── agents this step cannot narrow: their runtime does not use a role of its own ─────


def _deployed(env, *names):
    for row in env.db.query(Agent).filter(Agent.name.in_(names)).all():
        row.resource_id = f"{row.name}-rt"
    env.db.commit()


def test_an_agent_whose_runtime_uses_the_shared_role_is_listed(env, memory_access_world):
    """The shared execution role keeps the whole store and the read-write role, and the
    extraction function acts on no message it sends. An agent on it is not narrowed by
    anything here: it is listed, with why — never passed over."""
    _deployed(env, "alpha", "beta", "gamma")
    memory_access_world.runtime_roles[B] = env.shared
    memory_access_world.runtime_roles[C] = env.shared         # no memory: not this step's
    plan = memory_access.plan(env.db)
    assert [(row.name, row.why) for row in plan.not_covered] == [("beta", "shared_role")]
    assert plan.not_covered[0].agent_id == B and plan.not_covered[0].workspace_id == "default"
    result = memory_access.apply(env.db)
    assert [(row.name, row.why) for row in result.not_covered] == [("beta", "shared_role")]
    assert result.failures == []                               # nothing failed: it is a state


@pytest.mark.parametrize("memory", [
    {"short_term": True, "long_term": False},      # its events and sessions lie in the bucket
    {"short_term": False, "long_term": True},
])
def test_either_kind_of_memory_makes_an_agent_on_the_shared_role_one_to_list(
        env, memory_access_world, memory):
    """Short-term memory alone is the bucket too: on the shared role that agent reaches
    every agent's events. It is listed whichever kind of memory it has on."""
    row = env.db.query(Agent).filter(Agent.name == "alpha").one()
    row.spec = {**row.spec, "memory": memory}
    env.db.commit()
    _deployed(env, "alpha")
    memory_access_world.runtime_roles[A] = env.shared
    assert [(r.name, r.why) for r in memory_access.plan(env.db).not_covered] == [
        ("alpha", "shared_role")]
    out = io.StringIO()
    assert _script().narrow(apply=False, out=out) == 1
    assert f"agent alpha ({A}) · workspace default: its runtime uses the shared" in out.getvalue()


def test_a_runtime_on_some_other_role_is_listed_by_that_roles_name(env, memory_access_world):
    _deployed(env, "alpha")
    memory_access_world.runtime_roles[A] = env.arn("somebody-elses-role")
    (row,) = memory_access.plan(env.db).not_covered
    assert (row.name, row.why, row.detail) == ("alpha", "other_role", "somebody-elses-role")
    # the command: under the heading, by the role's name, and not a pass
    out = io.StringIO()
    assert _script().narrow(apply=False, out=out) == 1
    text = out.getvalue()
    assert "NOT NARROWED — agents with memory on whose runtime does not use a role of its own:" \
        in text
    assert f"agent alpha ({A}) · workspace default: its runtime uses the role " \
           "somebody-elses-role, not the agent's own" in text
    assert "1 agent(s) with memory on are not narrowed" in text and "What to do:" in text


def test_a_runtime_whose_role_cannot_be_read_is_a_failure_not_a_pass(env, memory_access_world):
    _deployed(env, "alpha", "beta")
    memory_access_world.runtime_roles[B] = RuntimeError("no answer")
    plan = memory_access.plan(env.db)
    assert [(row.name, row.why, row.detail) for row in plan.not_covered] == [
        ("beta", "not_read", "RuntimeError")]
    assert "beta: the role its runtime uses was not read: RuntimeError" in plan.failures
    # the command: the heading stands over a row that could only not be read, too
    out = io.StringIO()
    assert _script().narrow(apply=False, out=out) == 1
    text = out.getvalue()
    assert "NOT NARROWED — agents with memory on whose runtime does not use a role of its own:" \
        in text
    assert f"agent beta ({B}) · workspace default: the role its runtime uses was NOT READ " \
           "(RuntimeError)" in text
    assert "0 agent(s) with memory on are not narrowed" in text
    assert "of 1 more the runtime's role was not read" in text
    assert "outside the console reads so until the agent is deleted in the console" in text
    assert "nothing to change" not in text


def test_an_agent_without_a_runtime_is_not_asked_about(env, monkeypatch):
    asked: list[str] = []
    real = memory_access._runtime_role  # noqa: SLF001

    def runtime_role(workspace, agent):
        asked.append(agent.name)
        return real(workspace, agent)

    monkeypatch.setattr(memory_access, "_runtime_role", runtime_role)
    _deployed(env, "alpha")
    assert memory_access.plan(env.db).not_covered == []
    assert asked == ["alpha"]                 # beta was never deployed, gamma has no memory


# ── the command an operator runs ───────────────────────────────────────────────────


def _script():
    path = Path(__file__).resolve().parents[1] / "scripts" / "agent_memory.py"
    spec = importlib.util.spec_from_file_location("agent_memory_script", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_command_lists_first_and_exits_1_while_something_is_left(env):
    script = _script()
    out = io.StringIO()
    assert script.narrow(apply=False, out=out) == 1
    text = out.getvalue()
    role = agent_iam.role_name_for("alpha", A)
    assert f"agent alpha ({A}) · workspace default · role {role}: to change" in text
    assert "role policy, memory statements now:" in text and "will be:" in text
    assert f"/memory/launchpad_memory-default/{A}__*" in text
    assert env.pattern in text and "nothing was changed (give --apply)" in text
    assert "gamma" not in text
    assert env.api.writes == [] and env.s3.objects == {}

    out = io.StringIO()
    assert script.narrow(apply=True, out=out) == 0
    assert "nothing to change:" in out.getvalue()
    out = io.StringIO()
    assert script.narrow(apply=False, out=out) == 0
    assert "as it should be" in out.getvalue()


def test_the_command_says_what_failed_and_exits_1(env, monkeypatch):
    monkeypatch.setattr(env.iam, "put_role_policy", lambda **_k: (_ for _ in ()).throw(
        RuntimeError("no")))
    script = _script()
    out = io.StringIO()
    assert script.narrow(apply=True, out=out) == 1
    text = out.getvalue()
    assert "FAILED role policy: RuntimeError" in text
    assert "2 could not be done or read:" in text and "2 agent role(s) left after this run" in text


def test_the_command_does_not_pass_while_an_agents_runtime_is_on_the_shared_role(
        env, memory_access_world):
    _deployed(env, "alpha", "beta")
    memory_access_world.runtime_roles[B] = env.shared
    script = _script()
    assert script.narrow(apply=True, out=io.StringIO()) == 1
    out = io.StringIO()
    assert script.narrow(apply=False, out=out) == 1          # nothing left to change, and yet
    text = out.getvalue()
    assert "NOT NARROWED" in text
    assert f"agent beta ({B}) · workspace default: its runtime uses the shared execution role" \
        in text
    assert "long-term memory is not written any more" in text
    assert "re-publish" in text and "LAUNCHPAD_PER_AGENT_EXECUTION_ROLES" in text
    assert "1 agent(s) with memory on are not narrowed" in text
    assert "nothing to change" not in text


def test_the_command_never_passes_while_per_agent_roles_are_turned_off(
        env, memory_access_world, monkeypatch):
    """With the switch off no agent has a role of its own: there is nothing to list as
    'to change', and that must not read as 'all narrowed'."""
    from types import SimpleNamespace

    monkeypatch.setattr(memory_access, "get_settings",
                        lambda: SimpleNamespace(per_agent_execution_roles=False))
    env.iam.roles.clear()                                    # nobody has an own role
    env.api.security[MAPPING] = {"users": [env.shared, EXTRACTOR]}
    _deployed(env, "alpha", "beta")
    for agent_id in (A, B):
        memory_access_world.runtime_roles[agent_id] = env.shared
    script = _script()
    for apply in (False, True):
        out = io.StringIO()
        assert script.narrow(apply=apply, out=out) == 1
        text = out.getvalue()
        assert "per-agent execution roles are turned OFF" in text
        assert f"agent alpha ({A})" in text and f"agent beta ({B})" in text
        assert "2 agent(s) with memory on are not narrowed" in text
        assert "this command does not pass until they are on" in text
        assert "nothing to change" not in text
    # and with no agent at all the switch alone keeps the step from passing — and the
    # text does not speak of "the agents above" when it listed none
    env.db.query(Agent).delete()
    env.db.commit()
    out = io.StringIO()
    assert script.narrow(apply=False, out=out) == 1
    text = out.getvalue()
    assert "per-agent execution roles are turned OFF" in text
    assert "No agent with memory on runs on the shared role now" in text
    assert "What to do:" in text and "this command does not pass until they are on" in text
    assert "For the agents above" not in text and "NOT NARROWED" not in text
    assert "not narrowed" not in text and "nothing to change" not in text


def test_the_command_exits_1_when_something_could_not_be_read_and_nothing_else_is_left(
        env, monkeypatch):
    """A list that could not read the index's mapping knows of no agent role in it: that is
    not 'names no agent role', and not a pass."""
    script = _script()
    assert script.narrow(apply=True, out=io.StringIO()) == 0
    real = env.api.request

    def request(method, path, body=None, params=None):
        if method == "GET" and "/rolesmapping" in path:
            raise core.OpenSearchError(503, "busy")
        return real(method, path, body, params)

    monkeypatch.setattr(env.api, "request", request)
    out = io.StringIO()
    assert script.narrow(apply=False, out=out) == 1
    text = out.getvalue()
    assert "NOT READ" in text and "could not be done or read" in text
    assert "nothing to change" not in text


def test_the_all_clear_says_what_it_covers_and_what_it_does_not(env):
    script = _script()
    out = io.StringIO()
    assert script.narrow(apply=True, out=out) == 0
    text = out.getvalue()
    assert "nothing to change" in text
    assert "writes nothing on the memory index" in text
    # reading is confined by the index's own engine, which this command does not measure
    assert "does not say what a search can learn" in text
    assert "reaches its own memory only" not in text


WRAPPER = Path(__file__).resolve().parents[2] / "scripts" / "agent-memory.sh"


@pytest.mark.parametrize("arguments,said", [
    ([], "sudo scripts/agent-memory.sh narrow"),                    # the usage text
    (["purge"], "unknown command: purge"),
    (["narrow", "--force"], "narrow takes --apply and nothing else"),
    (["narrow", "--apply", "x"], "narrow takes --apply and nothing else"),
    (["unowned", "--apply"], "unowned takes no argument"),
    (["forget"], "forget needs --user-name <name>"),
    (["forget", "--apply"], "forget needs --user-name <name>"),
    (["forget", "--user-name", "x", "--yes"], "forget takes --user-name <name> and --apply"),
])
def test_the_host_wrapper_refuses_what_is_not_one_of_its_commands(arguments, said, tmp_path):
    done = subprocess.run(["bash", str(WRAPPER), *arguments], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"],
                               "LAUNCHPAD_ENV_FILE": str(tmp_path / "absent")})
    assert done.returncode != 0 and said in done.stdout + done.stderr


@pytest.mark.parametrize("arguments", [
    ["narrow"], ["narrow", "--apply"], ["unowned"],
    ["forget", "--user-name", "carol"], ["forget", "--user-name", "carol", "--apply"],
])
def test_the_host_wrapper_hands_its_commands_to_the_script_with_the_hosts_environment(
        arguments, tmp_path):
    """Run for real against a stand-in `uv` that records what it was started with: the
    arguments unchanged, in backend/, with the environment file's variables."""
    env_file = tmp_path / "env"
    env_file.write_text("LAUNCHPAD_ENV_NAME=t9\nLAUNCHPAD_REGION=cn-northwest-1\n")
    seen = tmp_path / "seen"
    uv = tmp_path / "uv"
    uv.write_text(f'#!/bin/sh\necho "$PWD|$LAUNCHPAD_ENV_NAME|$*" > {seen}\n')
    uv.chmod(0o755)
    done = subprocess.run(
        ["bash", str(WRAPPER), *arguments], capture_output=True, text=True,
        env={"PATH": os.environ["PATH"], "LAUNCHPAD_ENV_FILE": str(env_file), "UV": str(uv),
             "LAUNCHPAD_OWNER_HOME": str(tmp_path)})
    assert done.returncode == 0, done.stderr
    cwd, env_name, command = seen.read_text().strip().split("|")
    assert cwd == str(WRAPPER.parents[1] / "backend") and env_name == "t9"
    assert command == "run --frozen python scripts/agent_memory.py " + " ".join(arguments)


def test_the_host_wrapper_needs_the_hosts_environment_file(tmp_path):
    done = subprocess.run(["bash", str(WRAPPER), "narrow"], capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"],
                               "LAUNCHPAD_ENV_FILE": str(tmp_path / "absent")})
    assert done.returncode == 1 and "is not readable" in done.stderr
