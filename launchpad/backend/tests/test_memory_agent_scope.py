"""What an agent's execution role may do with memory is held to its own actors.

An agent's process holds its role, and own code does with it whatever the role may. Until
this rule the role could read, write and delete the whole store in S3 and was mapped, by a
wildcard, to the memory index's read-write role: one member's own-code agent read and
changed what every other agent remembered about every other person.

Three parts, each asked the way the service that enforces it decides:

- the role's policy, by a small IAM evaluation (action and resource globs, the one
  `s3:prefix` condition) of the document `agent_iam.policy_document` writes;
- the role's security role on the index, against a security API that answers like
  OpenSearch 2.19 does (`tests/memory_fakes.SecurityApi`) — what a real engine does with
  that role no stand-in can say, and it is not asked in this file;
- an environment upgraded from a release that granted more: the role policies exactly as
  release 1.0.11 wrote them (`fixtures/agent_role_policy_1_0_11.json`, made by that
  release's own builder) narrowed in place by the operator's step.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest

from app.core import naming
from app.models.ledger import Agent
from app.schemas.agent import AgentSpec
from app.services import agent_iam
from app.services import memory_bootstrap as mb
from app.services import opensearch_http as core
from app.services.agent_iam import RoleContext
from tests.conftest import ws_ctx
from tests.memory_fakes import SecurityApi
from tests.model_fixtures import GW_GLM

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "agent_role_policy_1_0_11.json").read_text())

ME = "a1b2c3d4e5f60718293a4b5c6d7e8f90"       # this agent
OTHER = "0c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5"    # another agent of the environment
BUCKET = "launchpad-artifacts-100000000001-cn-northwest-1-t1"
STORE = "launchpad_memory-default"
CTX = RoleContext(
    account_id="100000000001", region="cn-northwest-1", artifacts_bucket=BUCKET,
    ecr_repo_arn="arn:aws-cn:ecr:cn-northwest-1:100000000001:repository/launchpad-agents-t1",
    partition="aws-cn", dns_suffix="amazonaws.com.cn",
)
MEM_CTX = dataclasses.replace(
    CTX, memory_store_id=STORE, memory_bucket=BUCKET,
    memory_queue_arn=CTX.arn("sqs", "launchpad-memory-extract-cn-northwest-1-t1"),
    memory_domain_arn=CTX.arn("es", "domain/lp-memory-cn-northwest-1-t1"),
)
DOMAIN = MEM_CTX.memory_domain_arn
INDEX = "launchpad-t1-memory"


def _spec(**over) -> AgentSpec:
    base = {"name": "probe", "method": "zip_runtime", "system_prompt": "p", "model_id": GW_GLM,
            "memory": {"short_term": True, "long_term": True}}
    return AgentSpec(**{**base, **over})


# ── a small IAM evaluation: Allow statements, IAM's globs, the one condition used here ──


def _glob(pattern: str, value: str, *, fold: bool = False) -> bool:
    regex = "".join(".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in pattern)
    return re.fullmatch(regex, value, re.IGNORECASE if fold else 0) is not None


def allowed(document: dict, action: str, resource: str, *, s3_prefix: str | None = None) -> bool:
    """Would an identity policy of only this document allow the call? (No statement here
    denies; a `Condition` other than StringLike on `s3:prefix` is not modelled.)"""
    for statement in document["Statement"]:
        assert statement["Effect"] == "Allow"
        actions = statement["Action"] if isinstance(statement["Action"], list) else [
            statement["Action"]]
        resources = statement["Resource"] if isinstance(statement["Resource"], list) else [
            statement["Resource"]]
        if not any(_glob(a, action, fold=True) for a in actions):
            continue
        if not any(_glob(r, resource) for r in resources):
            continue
        condition = statement.get("Condition")
        if condition:
            assert set(condition) == {"StringLike"} and set(condition["StringLike"]) == {
                "s3:prefix"}, condition
            if s3_prefix is None or not any(
                    _glob(p, s3_prefix) for p in condition["StringLike"]["s3:prefix"]):
                continue
        return True
    return False


def _object(key: str) -> str:
    return f"arn:aws-cn:s3:::{BUCKET}/{key}"


def _doc(**over) -> dict:
    return agent_iam.policy_document(_spec(**over), MEM_CTX, agent_id=ME)


OBJECT_ACTIONS = ("s3:GetObject", "s3:PutObject", "s3:DeleteObject")


class TestTheRolesPolicy:
    def test_the_agents_own_actors_are_read_written_and_deleted(self):
        doc = _doc()
        for key in (
            f"memory/{STORE}/{ME}__alice/session_s1/session.json",
            f"memory/{STORE}/{ME}__alice/session_s1/events/20261213T000000000000Z_ab12cd34.json",
            f"memory/{STORE}/{ME}__replay-run1-s1/session_s1/agents/agent_x/messages/message_0.json",
            f"memory/{STORE}/{ME}__a2a__ctx-1/session_s1/session.json",
        ):
            for action in OBJECT_ACTIONS:
                assert allowed(doc, action, _object(key)), (action, key)

    @pytest.mark.parametrize("key", [
        f"memory/{STORE}/{OTHER}__alice/session_s1/events/20261213T000000000000Z_ab12cd34.json",
        f"memory/{STORE}/{OTHER}__alice/session_s1/session.json",
        f"memory/{STORE}/default/session_s1/session.json",          # an actor of no agent
        f"memory/{STORE}/{ME}x__alice/session_s1/session.json",     # an id that begins alike
        f"memory/{STORE}/{ME}/session_s1/session.json",             # the bare id is no actor
        f"memory/launchpad_memory-other/{ME}__alice/session_s1/session.json",  # another store
        "memory-senders/AROAEXAMPLE.json",                          # who may ask for extraction
        f"memory/{STORE}/",
    ])
    def test_nothing_else_in_the_bucket_is(self, key):
        doc = _doc()
        for action in OBJECT_ACTIONS:
            assert not allowed(doc, action, _object(key)), (action, key)

    def test_listing_is_of_the_agents_own_actors(self):
        doc = _doc()
        bucket = f"arn:aws-cn:s3:::{BUCKET}"
        # what the runtime library lists: one session's key, one session's messages
        for prefix in (f"memory/{STORE}/{ME}__alice/session_s1/session.json",
                       f"memory/{STORE}/{ME}__alice/session_s1/agents/agent_x/messages/",
                       f"memory/{STORE}/{ME}__"):
            assert allowed(doc, "s3:ListBucket", bucket, s3_prefix=prefix), prefix
        for prefix in (f"memory/{STORE}/", f"memory/{STORE}/{OTHER}__", "memory/", "",
                       f"memory/{STORE}/{OTHER}__alice/session_s1/events/"):
            assert not allowed(doc, "s3:ListBucket", bucket, s3_prefix=prefix), prefix
        assert not allowed(doc, "s3:ListBucket", bucket)  # a listing without a prefix

    def test_the_index_is_searched_and_read_by_id_never_written(self):
        doc = _doc()
        # the two calls of the runtime library (`OpenSearchHttp.search`, `get_doc`)
        assert allowed(doc, "es:ESHttpPost", f"{DOMAIN}/{INDEX}/_search")
        assert allowed(doc, "es:ESHttpGet", f"{DOMAIN}/{INDEX}/_doc/abc123")
        for action, path in (
            ("es:ESHttpPut", f"{INDEX}/_doc/abc123"),            # index a record
            ("es:ESHttpPost", f"{INDEX}/_doc/abc123"),
            ("es:ESHttpPost", f"{INDEX}/_update/abc123"),        # change one
            ("es:ESHttpPost", f"{INDEX}/_delete_by_query"),      # delete without the DELETE verb
            ("es:ESHttpPost", f"{INDEX}/_bulk"),
            ("es:ESHttpDelete", f"{INDEX}/_doc/abc123"),
            ("es:ESHttpPut", f"{INDEX}/_mapping"),
            ("es:ESHttpPost", "launchpad-t1-jobs/_search"),      # the extraction jobs
            ("es:ESHttpGet", "launchpad-t1-jobs/_doc/ex1"),
            ("es:ESHttpPost", "_search"),
            ("es:ESHttpPost", "_bulk"),
            ("es:ESHttpGet", "_plugins/_security/api/roles"),
        ):
            assert not allowed(doc, action, f"{DOMAIN}/{path}"), (action, path)

    def test_a_pinned_store_is_scoped_the_same_way(self):
        doc = _doc(memory={"short_term": True, "long_term": True,
                           "memory_id": "team_notes-abcd1234"})
        assert allowed(doc, "s3:GetObject",
                       _object(f"memory/team_notes-abcd1234/{ME}__alice/session_s/session.json"))
        assert not allowed(doc, "s3:GetObject",
                           _object(f"memory/team_notes-abcd1234/{OTHER}__alice/session_s/x"))
        assert not allowed(doc, "s3:GetObject",
                           _object(f"memory/{STORE}/{ME}__alice/session_s/session.json"))

    def test_own_code_gets_the_same_grant_as_a_template(self):
        own = _doc(method="byoc", byoc={"artifact_kind": "code_zip", "upload_id": "u1"})
        mine = {s["Sid"]: s for s in own["Statement"] if s["Sid"].startswith("Memory")}
        template = {s["Sid"]: s for s in _doc()["Statement"] if s["Sid"].startswith("Memory")}
        assert mine == template and mine

    @pytest.mark.parametrize("agent_id", ["", "*", "abc*", "a?c", "a/b", "${aws:username}"])
    def test_a_memory_grant_is_refused_without_one_agents_id(self, agent_id):
        with pytest.raises(ValueError):
            agent_iam.policy_document(_spec(), MEM_CTX, agent_id=agent_id)

    def test_an_agent_without_memory_needs_no_id_and_gets_no_grant(self):
        doc = agent_iam.policy_document(
            _spec(memory={"short_term": False, "long_term": False}), MEM_CTX)
        assert not [s for s in doc["Statement"] if s["Sid"].startswith("Memory")]

    def test_the_role_that_is_made_carries_the_agents_id(self):
        from tests.test_agent_iam_lifecycle import StubIam

        agent = Agent(id=ME, name="probe", method="zip_runtime",
                      spec=_spec().model_dump(mode="json"))
        iam = StubIam()
        agent_iam.ensure_role(iam, agent, _spec(), MEM_CTX)
        role = agent_iam.role_name_for("probe", ME)
        written = iam.roles[role]["policies"][agent_iam.capability_policy_name("probe")]
        assert written == _doc()


# ── the agent's security role on the memory index ──────────────────────────────────


ROLE_ARN = f"arn:aws-cn:iam::100000000001:role/{agent_iam.role_name_for('probe', ME, 't1')}"


def _security(api: SecurityApi, kind: str, agent_id: str = ME) -> dict | None:
    name = naming.agent_security_role_name(agent_id)
    return api.security.get(f"/_plugins/_security/api/{kind}/{name}")


class TestTheIndexRole:
    def test_it_reads_this_agents_documents_and_writes_nothing(self):
        body = mb.agent_security_role_body(ME)
        (entry,) = body["index_permissions"]
        assert entry["index_patterns"] == [INDEX]                     # not the jobs index
        assert set(entry["allowed_actions"]) == {
            "indices:data/read/search", "indices:data/read/get"}
        assert json.loads(entry["dls"]) == {
            "bool": {"filter": [{"prefix": {"actor_id": f"{ME}__"}}]}}
        assert body["cluster_permissions"] == [] and body["tenant_permissions"] == []
        # `actor_id` is a keyword in the index the product creates: a prefix query on it is
        # an exact-prefix match, not an analysed one
        assert core.memory_index_body()["mappings"]["properties"]["actor_id"] == {
            "type": "keyword"}

    def test_it_is_mapped_to_the_agents_role_and_to_nobody_else(self, memory_access_world):
        api = memory_access_world.opensearch
        assert mb.ensure_agent_access(api, ME, ROLE_ARN) is True
        assert _security(api, "roles") == mb.agent_security_role_body(ME)
        assert _security(api, "rolesmapping") == {"users": [ROLE_ARN]}
        assert mb.agent_access_state(api, ME, ROLE_ARN) is True
        writes = list(api.writes)
        assert mb.ensure_agent_access(api, ME, ROLE_ARN) is False   # a second pass: no write
        assert api.writes == writes

    @pytest.mark.parametrize("drift", [
        lambda role, mapping: role["index_permissions"][0]["allowed_actions"].append(
            "indices:data/write/index"),
        lambda role, mapping: role["index_permissions"][0].update(dls=""),
        lambda role, mapping: role["index_permissions"][0].update(
            dls=json.dumps({"bool": {"filter": [{"prefix": {"actor_id": ""}}]}})),
        lambda role, mapping: role["index_permissions"][0]["index_patterns"].append(
            "launchpad-t1-*"),
        lambda role, mapping: role["cluster_permissions"].append("cluster_all"),
        lambda role, mapping: mapping["users"].append(
            "arn:aws-cn:iam::100000000001:role/launchpad-agent-*-t1"),
        lambda role, mapping: mapping.update(backend_roles=["all_access"]),
        lambda role, mapping: mapping.update(and_backend_roles=["all_access"]),
        lambda role, mapping: mapping.update(hosts=["*"]),
    ])
    def test_a_role_or_mapping_that_is_wider_is_written_again(self, memory_access_world, drift):
        api = memory_access_world.opensearch
        mb.ensure_agent_access(api, ME, ROLE_ARN)
        drift(_security(api, "roles"), _security(api, "rolesmapping"))
        assert mb.agent_access_state(api, ME, ROLE_ARN) is False
        assert mb.ensure_agent_access(api, ME, ROLE_ARN) is True
        assert _security(api, "roles") == mb.agent_security_role_body(ME)
        assert _security(api, "rolesmapping") == {"users": [ROLE_ARN]}

    def test_removing_it_takes_both_away_and_an_absent_one_is_fine(self, memory_access_world):
        api = memory_access_world.opensearch
        mb.ensure_agent_access(api, ME, ROLE_ARN)
        mb.ensure_agent_access(api, OTHER, ROLE_ARN.replace("probe", "other"))
        assert mb.remove_agent_access(api, ME) is True
        assert _security(api, "roles") is None and _security(api, "rolesmapping") is None
        assert _security(api, "roles", OTHER) is not None                # the other agent's stays
        assert mb.remove_agent_access(api, ME) is False

    def test_no_agent_role_is_mapped_to_the_read_write_role(self):
        api = SecurityApi()
        mb.ensure_memory_substrate(api, exec_role_arn="arn:aws-cn:iam::1:role/exec",
                                   extractor_role_arn="arn:aws-cn:iam::1:role/extractor")
        mapping = api.security[f"/_plugins/_security/api/rolesmapping/{mb.security_role()}"]
        assert mapping == {"users": ["arn:aws-cn:iam::1:role/exec",
                                     "arn:aws-cn:iam::1:role/extractor"]}

    @pytest.mark.parametrize("agent_id", ["", "a b", "a/b", "../x", "a_b", "x__y"])
    def test_a_role_is_named_after_an_id_only(self, agent_id):
        with pytest.raises(ValueError):
            naming.agent_security_role_name(agent_id)


# ── deploy and delete ──────────────────────────────────────────────────────────────

RESOURCES = {
    "artifacts_bucket": BUCKET, "memory_id": STORE, "memory_bucket": BUCKET,
    "memory_prefix": "memory", "memory_os_endpoint": "search-lp.example",
    "memory_os_domain_arn": DOMAIN, "memory_queue_arn": MEM_CTX.memory_queue_arn,
    "memory_queue_url": "https://sqs.example/q",
}


class _Settings:
    per_agent_execution_roles = True


def _agent(spec: AgentSpec, agent_id: str = ME) -> Agent:
    return Agent(id=agent_id, name=spec.name, method=spec.method,
                 spec=spec.model_dump(mode="json"), workspace_id="default")


class TestDeployAndDelete:
    def _provision(self, spec, world, agent_id=ME):
        from tests.test_agent_iam_lifecycle import StubIam

        iam = StubIam()
        workspace = ws_ctx(RESOURCES, account_id="100000000001", region="cn-northwest-1",
                           id="default")
        arn, _detail = agent_iam.provision_execution_role(
            _agent(spec, agent_id), spec, _Settings(), workspace, iam=iam)
        return iam, workspace, arn

    def test_a_deploy_with_memory_makes_the_index_role_and_registers_the_sender(
            self, memory_access_world):
        world = memory_access_world
        _iam, _workspace, arn = self._provision(_spec(), world)
        assert _security(world.opensearch, "rolesmapping") == {"users": [arn]}
        assert _security(world.opensearch, "roles") == mb.agent_security_role_body(ME)
        role_id = world.role_id(agent_iam.role_name_for("probe", ME))
        entry = json.loads(world.s3.objects[(BUCKET, f"memory-senders/{role_id}.json")]["Body"])
        assert entry["agent_id"] == ME
        # the pairs a message's model blocks are held to: what the registry holds
        from tests.model_fixtures import MODELGW_BASE_URL, MODELGW_CREDENTIAL
        assert {"credential_provider": MODELGW_CREDENTIAL,
                "base_url": MODELGW_BASE_URL} in entry["providers"]

    def test_a_deploy_without_memory_asks_nothing_of_the_index(self, memory_access_world):
        world = memory_access_world
        self._provision(_spec(memory={"short_term": False, "long_term": False}), world)
        assert world.opensearch.requests == [] and world.s3.objects == {}

    def test_a_failed_index_role_fails_the_stage(self, memory_access_world, monkeypatch):
        def refuse(*_a, **_k):
            raise core.OpenSearchError(503, "busy")

        monkeypatch.setattr(memory_access_world.opensearch, "request", refuse)
        with pytest.raises(core.OpenSearchError):
            self._provision(_spec(), memory_access_world)

    def test_deleting_the_role_takes_the_index_role_and_the_sender_entry(
            self, memory_access_world):
        world = memory_access_world
        iam, workspace, _arn = self._provision(_spec(), world)
        other_iam, _ws, other_arn = self._provision(_spec(name="other"), world, OTHER)
        agent = _agent(_spec())
        assert agent_iam.delete_execution_role_outcome(
            agent, _Settings(), workspace, iam=iam) == agent_iam.ROLE_DELETED
        assert _security(world.opensearch, "roles") is None
        assert _security(world.opensearch, "rolesmapping") is None
        assert [key for (_b, key) in world.s3.objects] == [
            f"memory-senders/{world.role_id(agent_iam.role_name_for('other', OTHER))}.json"]
        assert _security(world.opensearch, "rolesmapping", OTHER) == {"users": [other_arn]}

    def test_the_entry_goes_while_the_role_still_answers_for_its_id(
            self, memory_access_world, monkeypatch):
        """The sender entry is named by the role's ID, which only IAM knows and only while
        the role exists: taken away after the role, the entry would stay behind."""
        from app.services import memory_access

        world = memory_access_world
        iam, workspace, _arn = self._provision(_spec(), world)

        def role_id(client, name):          # IAM's answer: none for a role that is gone
            client.get_role(RoleName=name)
            return world.role_id(name)

        monkeypatch.setattr(memory_access, "_role_id", role_id)
        lines: list[str] = []
        assert agent_iam.delete_execution_role_outcome(
            _agent(_spec()), _Settings(), workspace, lines.append, iam=iam,
        ) == agent_iam.ROLE_DELETED
        assert world.s3.objects == {}
        assert _security(world.opensearch, "roles") is None
        assert not [line for line in lines if "not removed" in line]

    def test_a_delete_goes_on_when_the_index_cannot_be_reached(
            self, memory_access_world, monkeypatch):
        world = memory_access_world
        iam, workspace, _arn = self._provision(_spec(), world)

        def refuse(*_a, **_k):
            raise core.OpenSearchError(503, "busy")

        monkeypatch.setattr(world.opensearch, "request", refuse)
        lines: list[str] = []
        assert agent_iam.delete_execution_role_outcome(
            _agent(_spec()), _Settings(), workspace, lines.append, iam=iam,
        ) == agent_iam.ROLE_DELETED
        assert any("security role was not removed (HTTP 503)" in line for line in lines)


# ── an environment upgraded from a release that granted the whole store ────────────


def _memory(document: dict) -> list[dict]:
    return [s for s in document["Statement"] if s["Sid"].startswith("Memory")]


class TestNarrowingWhatAnEarlierReleaseWrote:
    @pytest.mark.parametrize("kind,over", [
        ("template", {}),
        ("own_code", {"method": "byoc", "byoc": {"artifact_kind": "code_zip", "upload_id": "u1"}}),
        ("pinned_store", {"memory": {"short_term": True, "long_term": True,
                                     "memory_id": "team_notes-abcd1234"}}),
    ])
    def test_the_old_grant_becomes_exactly_what_a_deploy_writes_now(self, kind, over):
        old = FIXTURE["documents"][kind]
        # the release's document is the hole: the other agent's event is readable with it
        other_event = _object(
            f"memory/{old_store(old)}/{OTHER}__alice/session_s1/events/e.json")
        assert allowed(old, "s3:GetObject", other_event)
        assert allowed(old, "es:ESHttpPut", f"{DOMAIN}/{INDEX}/_doc/abc")
        narrowed = agent_iam.narrowed_memory_statements(old, ME)
        assert not allowed(narrowed, "s3:GetObject", other_event)
        assert not allowed(narrowed, "es:ESHttpPut", f"{DOMAIN}/{INDEX}/_doc/abc")
        assert _memory(narrowed) == _memory(_doc(**over))
        # nothing else of the role moved, and a second pass changes nothing
        assert [s for s in narrowed["Statement"] if not s["Sid"].startswith("Memory")] == [
            s for s in old["Statement"] if not s["Sid"].startswith("Memory")]
        assert agent_iam.narrowed_memory_statements(narrowed, ME) == narrowed
        assert narrowed["Version"] == old["Version"]

    def test_a_role_without_a_memory_grant_is_left_as_it_is(self):
        old = FIXTURE["documents"]["no_memory"]
        assert agent_iam.narrowed_memory_statements(old, ME) == old

    def test_the_agent_roles_leave_the_read_write_mapping_and_nothing_else_does(self):
        api = SecurityApi()
        # the shared execution role's name begins like an agent role's: it is not one
        shared = ("arn:aws-cn:iam::100000000001:role/"
                  "launchpad-agent-execution-role-cn-northwest-1-t1")
        extractor = ("arn:aws-cn:iam::100000000001:role/"
                     "launchpad-memory-extractor-cn-northwest-1-t1")
        other_env = "arn:aws-cn:iam::100000000001:role/launchpad-agent-x-12345678-t2"
        pattern = "arn:aws-cn:iam::100000000001:role/launchpad-agent-*-t1"
        users = [shared, extractor, pattern, ROLE_ARN, other_env]
        path = f"/_plugins/_security/api/rolesmapping/{mb.security_role()}"
        api.security[path] = {"users": list(users), "backend_roles": ["ops"]}
        keep = (shared, extractor)
        assert mb.unmap_agent_roles(api, pattern, keep) == [pattern, ROLE_ARN]
        assert api.security[path] == {
            "users": [shared, extractor, other_env], "backend_roles": ["ops"]}
        writes = list(api.writes)
        assert mb.unmap_agent_roles(api, pattern, keep) == [] and api.writes == writes
        # and the memory stage's own pass leaves it that way
        mb.ensure_memory_substrate(api, exec_role_arn=shared, extractor_role_arn=extractor)
        assert api.security[path]["users"] == [shared, extractor, other_env]


def old_store(document: dict) -> str:
    (statement,) = [s for s in document["Statement"] if s["Sid"] == "MemorySnapshotObjects"]
    return statement["Resource"][0].split("/memory/")[1].split("/")[0]
