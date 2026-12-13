"""Hub + workspace memory substrate bootstrap: resource mapping and the idempotent
OpenSearch FGAC provisioning (ensure_memory_substrate). An agent's own security role on
the index: `tests/test_memory_agent_scope.py`."""

from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from app.services import memory_bootstrap as mb
from app.services import opensearch_http as core
from tests.memory_fakes import FakeOpenSearch

INFRA = Path(__file__).parents[2] / "infra"

OUTPUTS = {
    "MemoryDomainEndpoint": "search-lp-memory-abc.cn-northwest-1.es.example",
    "MemoryDomainArn": "arn:aws-cn:es:cn-northwest-1:111:domain/lp-memory-cn-northwest-1",
    "MemoryDomainName": "lp-memory-cn-northwest-1",
    "MemoryQueueUrl": "https://sqs.cn-northwest-1.example/111/launchpad-memory-extract-cn-northwest-1",
    "MemoryQueueArn": "arn:aws-cn:sqs:cn-northwest-1:111:launchpad-memory-extract-cn-northwest-1",
    "MemoryExtractorRoleArn": "arn:aws-cn:iam::111:role/launchpad-memory-extractor-cn-northwest-1",
    "MemoryExtractorFunctionName": "launchpad-memory-extractor-cn-northwest-1",
    "MemoryAdminRoleArn": "arn:aws-cn:iam::111:role/launchpad-memory-admin-cn-northwest-1",
}


def test_memory_resources_map_every_output_and_clear_the_reason():
    res = mb.memory_resources(OUTPUTS, bucket="bkt", store_id="launchpad_memory-default")
    assert set(res) == set(mb.MEMORY_RESOURCE_KEYS) | {"memory_unavailable_reason"}
    assert res["memory_id"] == "launchpad_memory-default" and res["memory_bucket"] == "bkt"
    assert res["memory_prefix"] == "memory"
    assert res["memory_os_endpoint"] == OUTPUTS["MemoryDomainEndpoint"]
    assert res["memory_index"] == "launchpad-t1-memory"
    assert res["memory_admin_role_arn"] == OUTPUTS["MemoryAdminRoleArn"]
    assert res["memory_unavailable_reason"] == ""
    assert (
        mb.memory_resources({**OUTPUTS, "MemoryAdminRoleArn": ""}, bucket="b", store_id="s")[
            "memory_admin_role_arn"
        ]
        == ""
    )


def _server_normalized_role(body: dict) -> dict:
    """What a *live* OpenSearch security plugin actually hands back on
    `GET _plugins/_security/api/roles/<role>` — never byte-identical to the PUT
    body even when nothing changed. It adds `reserved`/`hidden`/`static` at the
    role's top level and `dls`/`fls`/`masked_fields` to every `index_permissions`
    entry, and is free to reorder lists. A fake that just echoes the PUT body back
    verbatim hides exactly the difference `_security_role_matches`
    exists to tolerate — simulating it here keeps the
    `test_ensure_memory_substrate_creates_then_reuses` reuse/PUT-count assertions
    honest."""
    out = dict(body)
    out.setdefault("reserved", False)
    out.setdefault("hidden", False)
    out.setdefault("static", False)
    out["index_permissions"] = [
        {**entry, "dls": "", "fls": [], "masked_fields": []}
        for entry in reversed(out.get("index_permissions") or [])
    ]
    out["cluster_permissions"] = list(reversed(out.get("cluster_permissions") or []))
    return out


class SecOS(FakeOpenSearch):
    """FakeOpenSearch + the two security-plugin endpoints (GET 404 → PUT), answering the
    way the real plugin does. The roles endpoint's GET is server-normalized
    (`_server_normalized_role`); the rolesmapping endpoint's GET adds `reserved`, `hidden`
    and the empty `hosts` / `backend_roles` / `and_backend_roles` lists beside `users`; and
    a PUT that hands one of the read-only keys back is refused with 400 — a stand-in that
    echoed a mapping as it was written let a PUT of the read-back mapping pass that every
    real domain refuses."""

    READ_ONLY = ("reserved", "hidden", "static")

    def __init__(self):
        super().__init__()
        self.security: dict[str, dict] = {}

    def request(self, method, path, body=None, params=None):
        self.requests.append((method, path, body))
        if path.startswith("/_plugins/_security/api/"):
            if method == "GET":
                if path in self.security:
                    live = self.security[path]
                    if "/api/roles/" in path:
                        live = _server_normalized_role(live)
                    else:
                        live = {"hosts": [], "users": [], "backend_roles": [],
                                "and_backend_roles": [], "reserved": False, "hidden": False,
                                **live}
                    return {path.rsplit("/", 1)[-1]: live}
                raise core.OpenSearchError(404, "not found")
            if any(key in (body or {}) for key in self.READ_ONLY):
                raise core.OpenSearchError(400, "Invalid configuration")
            self.security[path] = body
            return {"status": "CREATED"}
        return self.mapping_request(method, path, body) or {}


def test_ensure_memory_substrate_creates_then_reuses():
    os_ = SecOS()
    log = []
    kw = dict(
        exec_role_arn="arn:aws-cn:iam::111:role/exec",
        extractor_role_arn="arn:aws-cn:iam::111:role/extractor",
        log=log.append,
    )
    out = mb.ensure_memory_substrate(os_, **kw)
    assert out["created"] == [
        "index launchpad-t1-memory",
        "index launchpad-t1-jobs",
        "security role launchpad_memory_rw_t1",
        "role mapping launchpad_memory_rw_t1",
    ]
    assert out["reused"] == []
    role = os_.security["/_plugins/_security/api/roles/launchpad_memory_rw_t1"]
    # exactly this environment's prefix — never `launchpad-*`, which would also match
    # the unprefixed indices
    assert role["index_permissions"][0]["index_patterns"] == ["launchpad-t1-*"]
    assert "indices_all" in role["index_permissions"][0]["allowed_actions"]
    assert set(role["cluster_permissions"]) == {"cluster_composite_ops", "cluster_monitor"}
    assert os_.security["/_plugins/_security/api/rolesmapping/launchpad_memory_rw_t1"] == {
        # the shared role and the extraction function: no agent role, by pattern or by name
        "users": [
            "arn:aws-cn:iam::111:role/exec",
            "arn:aws-cn:iam::111:role/extractor",
        ]
    }
    again = mb.ensure_memory_substrate(os_, **kw)
    # the reused memory index also reports its v2 mapping check (nothing to add)
    assert again["created"] == [] and len(again["reused"]) == 5
    assert "mapping launchpad-t1-memory v2 fields" in again["reused"]
    assert len([r for r in os_.requests if r[0] == "PUT"]) == 2  # no second PUT


OTHER_WORKSPACE = "arn:aws-cn:iam::111:role/launchpad-exec-second-workspace"
MAPPING = "/_plugins/_security/api/rolesmapping/launchpad_memory_rw_t1"


def test_ensure_memory_substrate_preserves_what_another_workspace_mapped():
    """Another workspace of the environment maps its own execution role through the same
    call; that entry must survive this workspace's next pass — the mapping is a superset
    check, not exact equality, so it is reported `reused` with zero PUTs."""
    os_ = SecOS()
    kw = dict(exec_role_arn="e", extractor_role_arn="x", log=lambda m: None)
    mb.ensure_memory_substrate(os_, **kw)
    os_.security[MAPPING]["users"].append(OTHER_WORKSPACE)
    puts_before = len([r for r in os_.requests if r[0] == "PUT"])

    out = mb.ensure_memory_substrate(os_, **kw)

    assert OTHER_WORKSPACE in os_.security[MAPPING]["users"]
    assert "role mapping launchpad_memory_rw_t1" in out["reused"]
    assert "role mapping launchpad_memory_rw_t1" not in out["created"]
    assert len([r for r in os_.requests if r[0] == "PUT"]) == puts_before


def test_ensure_memory_substrate_unions_a_missing_entry_without_dropping_live_ones():
    """A live mapping that drifted to miss one desired entry (e.g. the extractor
    role) is repaired by PUTting the union of what is live and what is desired —
    never by overwriting with just the desired two, which would drop what another
    workspace's pass had added."""
    os_ = SecOS()
    kw = dict(exec_role_arn="e", extractor_role_arn="x", log=lambda m: None)
    mb.ensure_memory_substrate(os_, **kw)
    os_.security[MAPPING]["users"] = ["e", OTHER_WORKSPACE]

    out = mb.ensure_memory_substrate(os_, **kw)

    assert set(os_.security[MAPPING]["users"]) == {"e", "x", OTHER_WORKSPACE}
    assert "role mapping launchpad_memory_rw_t1" in out["created"]


def test_a_mapping_that_misses_an_entry_is_written_without_the_keys_the_server_added():
    """A live `GET …/rolesmapping/<role>` comes back with `reserved`, `hidden` and the
    empty `hosts` / `backend_roles` lists beside `users`, and a PUT that carries `reserved`
    or `hidden` is refused with 400 (`SecurityApi` answers like OpenSearch 2.19 was read to
    answer). The union that repairs a mapping is written from the live one: it must not
    hand those keys back — or the first mapping that needs a repair (another workspace's
    execution role, an entry somebody took out) fails the memory stage for good."""
    from tests.memory_fakes import SecurityApi

    api = SecurityApi()
    kw = dict(exec_role_arn="e", extractor_role_arn="x", log=lambda m: None)
    mb.ensure_memory_substrate(api, **kw)
    api.security[MAPPING] = {"users": ["e", OTHER_WORKSPACE], "backend_roles": ["ops"]}
    assert set(api.request("GET", MAPPING)[MAPPING.rsplit("/", 1)[-1]]) >= {"reserved", "hidden"}

    out = mb.ensure_memory_substrate(api, **kw)

    assert api.security[MAPPING] == {"users": ["e", OTHER_WORKSPACE, "x"],
                                     "backend_roles": ["ops"]}
    assert "role mapping launchpad_memory_rw_t1" in out["created"]
    # a second workspace of the environment maps its own role the same way
    mb.ensure_memory_substrate(api, exec_role_arn="second", extractor_role_arn="x",
                               log=lambda m: None)
    assert api.security[MAPPING]["users"] == ["e", OTHER_WORKSPACE, "x", "second"]


def test_security_role_matches_a_server_normalized_and_reordered_live_body():
    """`_security_role_matches`: the server-added keys
    (`dls`/`fls`/`masked_fields` per `index_permissions` entry, `reserved`/
    `hidden`/`static` at the role's top level) and reordered lists must NOT count
    as drift — only a real change (a missing allowed action) should."""
    desired = mb.security_role_body()
    live_same = _server_normalized_role(desired)
    assert mb._security_role_matches(desired, live_same)

    live_narrower = _server_normalized_role({
        **desired,
        "index_permissions": [
            {"index_patterns": ["launchpad-*"], "allowed_actions": ["read"]},
        ],
    })
    assert not mb._security_role_matches(desired, live_narrower)


def test_ensure_memory_substrate_second_pass_is_all_reused_with_zero_puts():
    """A bootstrap run against a *live* OpenSearch (whose GET
    normalizes the role document, simulated by `SecOS`/`_server_normalized_role`)
    must report everything `reused` on the second pass and issue zero PUTs — a
    byte-for-byte comparison would PUT the security role on every re-run."""
    os_ = SecOS()
    kw = dict(exec_role_arn="e", extractor_role_arn="x", log=lambda m: None)
    mb.ensure_memory_substrate(os_, **kw)
    puts_before = len([r for r in os_.requests if r[0] == "PUT"])

    out = mb.ensure_memory_substrate(os_, **kw)

    assert out["created"] == []
    assert set(out["reused"]) == {
        "index launchpad-t1-memory", "index launchpad-t1-jobs",
        "mapping launchpad-t1-memory v2 fields",  # present → no PUT
        "security role launchpad_memory_rw_t1", "role mapping launchpad_memory_rw_t1",
    }
    assert len([r for r in os_.requests if r[0] == "PUT"]) == puts_before


def test_shared_memory_kind_counts_the_cn_substrate_and_the_global_arn():
    """The one predicate the proposal contract and the console ask instead of
    testing the Global build's `memory_arn`."""
    cn = mb.memory_resources(OUTPUTS, bucket="bkt", store_id="launchpad_memory-default")
    assert mb.shared_memory_kind(cn) == mb.MEMORY_KIND_SELFHOSTED == "selfhosted"
    assert mb.workspace_has_shared_memory(cn) is True
    # a failed bootstrap leaves only (or additionally) a reason → nothing to bind
    assert mb.shared_memory_kind(mb.unavailable("launchpad-memory-t1 stack not found")) is None
    assert mb.workspace_has_shared_memory({**cn, "memory_unavailable_reason": "x"}) is False
    # the deployer binds on endpoint + store id: either missing means no memory
    assert mb.workspace_has_shared_memory({**cn, "memory_os_endpoint": ""}) is False
    assert mb.workspace_has_shared_memory({**cn, "memory_id": None}) is False
    # the Global build's AgentCore Memory
    arn = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:111:memory/launchpad_memory-x"
    assert mb.shared_memory_kind({"memory_arn": arn}) == mb.MEMORY_KIND_AGENTCORE
    assert mb.workspace_has_shared_memory({"memory_arn": arn}) is True
    # a proposal catalog's compact snapshot carries the resolved kind (no substrate keys)
    snapshot = {"memory_arn": None, "memory_id": "s", "memory_kind": "selfhosted"}
    assert mb.shared_memory_kind(snapshot) == "selfhosted"
    assert mb.shared_memory_kind({**snapshot, "memory_id": None, "memory_kind": None}) is None
    # nothing configured
    for empty in ({}, None, {"execution_role_arn": "arn:aws-cn:iam::111:role/x"}):
        assert mb.shared_memory_kind(empty) is None
        assert mb.workspace_has_shared_memory(empty) is False


def test_memory_admin_role_name_and_statement_mirror_the_infra_sources():
    """the reason the bootstrap memory stage prints names the role the CDK
    domain stack creates and the Sid the EC2 template grants — both are mirrored
    literals here, so a rename on either side fails this test."""
    assert mb.memory_admin_role_name("cn-northwest-1") == (
        "launchpad-memory-admin-cn-northwest-1-t1")
    stack = (INFRA / "stacks" / "memory_domain_stack.py").read_text()
    assert 'f"launchpad-memory-admin-{region}"' in stack
    template = (INFRA / "ec2" / "launchpad-cn-ec2.yaml").read_text()
    assert f"Sid: {mb.MEMORY_ADMIN_ASSUME_SID}" in template
    # this environment's role, by name: the prefix alone would let a host assume another
    # environment's administrator (the role trusts the whole account)
    assert f"role/{mb.MEMORY_ADMIN_ROLE_PREFIX}${{AWS::Region}}-${{EnvName}}\"" in template
    assert f"role/{mb.MEMORY_ADMIN_ROLE_PREFIX}*" not in "\n".join(
        line.split("#", 1)[0] for line in template.splitlines())
    reason = mb.assume_denied_reason(
        "arn:aws-cn:iam::111:role/launchpad-memory-admin-cn-northwest-1",
        caller_arn="arn:aws-cn:iam::111:role/launchpad-cn-ops-cn-northwest-1-t1",
    )
    assert reason.startswith("cannot assume the memory admin role arn:aws-cn:iam::111:role/")
    assert "the caller arn:aws-cn:iam::111:role/launchpad-cn-ops-cn-northwest-1-t1 lacks" in reason
    assert "`MemoryAdminAssume`" in reason and "launchpad-cn-ec2.yaml" in reason
    assert reason.endswith("launchpad-cn-ec2.yaml); a host stack whose role has no such "
                           "statement is updated to the current template before `--with-cdk` "
                           "(deploy.md §8.3)")
    assert "sts:AssumeRole on role/launchpad-memory-admin-cn-northwest-1 — this" in reason
    assert "memory-admin-*" not in reason
    assert "this host's ops role lacks" in mb.assume_denied_reason("arn:x")
    assert "role/launchpad-memory-admin-<region>-t1 " in mb.assume_denied_reason("")


# ── the --with-cdk precondition ──────────────────────────────────

ADMIN_ARN = "arn:aws-cn:iam::111:role/launchpad-memory-admin-cn-northwest-1"
OPS_ROLE = "launchpad-cn-ops-cn-northwest-1-t1"
OPS_CALLER = f"arn:aws-cn:sts::111:assumed-role/{OPS_ROLE}/i-0abc"
MEMORY_ADMIN_STATEMENT = {
    "Sid": "MemoryAdminAssume", "Effect": "Allow", "Action": "sts:AssumeRole",
    "Resource": ["arn:aws-cn:iam::111:role/launchpad-memory-admin-*"],
}


class _Sts:
    def __init__(self, error_code: str | None = None):
        self.error_code = error_code
        self.calls: list[dict] = []

    def assume_role(self, **kwargs):
        self.calls.append(kwargs)
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code, "Message": "m"}}, "AssumeRole")
        return {"Credentials": {"AccessKeyId": "AKIA-test", "SecretAccessKey": "x",
                                "SessionToken": "t"}}


class _Iam:
    """Inline policies of one role; `error_code` makes every read fail."""

    def __init__(self, policies: dict[str, list[dict]] | None = None,
                 error_code: str | None = None):
        self.policies = policies or {}
        self.error_code = error_code
        self.roles_read: list[str] = []

    def _fail(self, op):
        if self.error_code:
            raise ClientError({"Error": {"Code": self.error_code, "Message": "m"}}, op)

    def list_role_policies(self, RoleName, Marker=None):
        self._fail("ListRolePolicies")
        self.roles_read.append(RoleName)
        names = sorted(self.policies)
        if Marker is None and len(names) > 1:   # exercise the pagination branch
            return {"PolicyNames": names[:1], "IsTruncated": True, "Marker": "m1"}
        return {"PolicyNames": names if Marker is None else names[1:], "IsTruncated": False}

    def get_role_policy(self, RoleName, PolicyName):
        self._fail("GetRolePolicy")
        return {"RoleName": RoleName, "PolicyName": PolicyName,
                "PolicyDocument": {"Version": "2012-10-17",
                                   "Statement": self.policies[PolicyName]}}


def _check(sts, iam, *, domain_exists, caller=OPS_CALLER):
    return mb.check_memory_admin_assume(
        sts, iam, admin_role_arn=ADMIN_ARN, caller_arn=caller, domain_exists=domain_exists
    )


def test_precheck_assumes_the_admin_role_once_when_the_domain_stack_exists():
    sts, iam = _Sts(), _Iam()
    assert _check(sts, iam, domain_exists=True) == (mb.PRECHECK_OK, f"assumed {ADMIN_ARN}")
    assert len(sts.calls) == 1
    assert sts.calls[0] == {"RoleArn": ADMIN_ARN, "DurationSeconds": 900,
                            "RoleSessionName": "launchpad-memory-admin-precheck"}
    assert iam.roles_read == []   # the real assumption is the proof; no policy read


@pytest.mark.parametrize("code", ["AccessDenied", "AccessDeniedException"])
def test_precheck_denied_assumption_carries_the_memory_stage_reason(code):
    status, detail = _check(_Sts(code), _Iam(), domain_exists=True)
    assert status == mb.PRECHECK_DENIED
    assert detail == mb.assume_denied_reason(ADMIN_ARN, caller_arn=OPS_CALLER)
    assert "`MemoryAdminAssume`" in detail and OPS_CALLER in detail


def test_precheck_other_sts_errors_are_undecided_not_denials():
    status, detail = _check(_Sts("RegionDisabledException"), _Iam(), domain_exists=True)
    assert status == mb.PRECHECK_UNKNOWN
    assert "RegionDisabledException (not a denial)" in detail


def test_precheck_before_the_domain_stack_is_deployed_reads_the_callers_inline_policies():
    """The admin role is created by the domain stack, so before that stack is deployed it
    cannot be assumed: the ops role's inline policies are inspected for the statement
    (two policies → the ListRolePolicies pagination branch is exercised)."""
    sts = _Sts("AccessDenied")   # would be refused — and must not even be asked
    iam = _Iam({"ops-base": [{"Sid": "Ssm", "Effect": "Allow", "Action": "ssm:GetParameter",
                              "Resource": "*"}],
                "ops-memory": [MEMORY_ADMIN_STATEMENT]})
    status, detail = _check(sts, iam, domain_exists=False)
    assert status == mb.PRECHECK_OK
    assert detail.startswith(f"{OPS_ROLE} carries the `MemoryAdminAssume` grant")
    assert "launchpad-memory-domain-t1 not deployed yet" in detail
    assert sts.calls == [] and iam.roles_read == [OPS_ROLE, OPS_ROLE]


def test_precheck_before_the_domain_stack_is_deployed_denies_an_ops_role_without_the_admin_assume():
    """An ops role without the grant — cdk-* assume,
    IAM on launchpad-* roles, but no sts:AssumeRole on the memory admin role."""
    iam = _Iam({"ops": [
        {"Sid": "CdkAssume", "Effect": "Allow", "Action": "sts:AssumeRole",
         "Resource": "arn:aws-cn:iam::111:role/cdk-*"},
        {"Effect": "Allow", "Action": ["iam:GetRole", "iam:PutRolePolicy"],
         "Resource": "arn:aws-cn:iam::111:role/launchpad-*"},
        {"Effect": "Deny", "Action": "sts:AssumeRole",
         "Resource": "arn:aws-cn:iam::111:role/launchpad-memory-admin-*"},
    ]})
    status, detail = _check(_Sts(), iam, domain_exists=False)
    assert status == mb.PRECHECK_DENIED
    assert detail == mb.assume_denied_reason(ADMIN_ARN, caller_arn=OPS_CALLER)


@pytest.mark.parametrize("statement", [
    MEMORY_ADMIN_STATEMENT,
    {"Effect": "Allow", "Action": ["sts:AssumeRole"],
     "Resource": "arn:aws-cn:iam::111:role/launchpad-memory-admin-*"},   # no Sid
    {"Effect": "Allow", "Action": "sts:AssumeRole",                       # by name, no Sid
     "Resource": "arn:aws-cn:iam::111:role/launchpad-memory-admin-cn-northwest-1-t1"},
    {"Effect": "Allow", "Action": "sts:*", "Resource": "*"},               # broad admin
    {"Effect": "Allow", "Action": "sts:AssumeRole",
     "Resource": "arn:aws-cn:iam::111:role/launchpad-*"},                   # wider prefix
])
def test_statement_shapes_that_grant_the_assumption(statement):
    assert mb.statement_grants_memory_admin_assume(statement)


@pytest.mark.parametrize("statement", [
    {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": "arn:aws-cn:iam::111:role/cdk-*"},
    {"Effect": "Allow", "Action": "sts:AssumeRole",                # another environment's
     "Resource": "arn:aws-cn:iam::111:role/launchpad-memory-admin-cn-northwest-1-zz"},
    {"Effect": "Allow", "Action": "sts:GetCallerIdentity", "Resource": "*"},
    {"Effect": "Deny", "Action": "sts:AssumeRole", "Resource": "*"},
    {"Sid": "Other"},
])
def test_statement_shapes_that_do_not_grant_the_assumption(statement):
    assert not mb.statement_grants_memory_admin_assume(statement)


def test_precheck_is_undecided_for_a_user_caller_or_unreadable_policies():
    user = "arn:aws-cn:iam::111:user/operator"
    status, detail = _check(_Sts(), _Iam(), domain_exists=False, caller=user)
    assert status == mb.PRECHECK_UNKNOWN and "is not an IAM role" in detail and user in detail
    status, detail = _check(_Sts(), _Iam(error_code="AccessDenied"), domain_exists=False)
    assert status == mb.PRECHECK_UNKNOWN
    assert f"inline policies of {OPS_ROLE} could not be read (AccessDenied)" in detail


@pytest.mark.parametrize("arn, name", [
    (OPS_CALLER, OPS_ROLE),
    ("arn:aws-cn:iam::111:role/launchpad-cn-ops-cn-northwest-1", "launchpad-cn-ops-cn-northwest-1"),
    ("arn:aws-cn:iam::111:user/operator", None),
    ("arn:aws-cn:iam::111:root", None),
    ("", None),
])
def test_caller_role_name(arn, name):
    assert mb.caller_role_name(arn) == name


# ── a non-host caller gets a grant, not a stack ──


def test_assume_denied_reason_for_a_host_role_points_at_the_ec2_stack():
    reason = mb.assume_denied_reason(ADMIN_ARN, caller_arn=OPS_CALLER)
    assert f"the caller {OPS_CALLER} lacks the `MemoryAdminAssume` statement" in reason
    assert ("a host stack whose role has no such statement is updated to the current "
            "template") in reason
    assert "grant sts:AssumeRole" not in reason


def test_assume_denied_reason_for_a_non_host_caller_asks_for_a_grant():
    """An off-host operator (IAM user, root) has no EC2 stack whose template carries its
    policy — "update the EC2 stack" does not apply; the reason names the grant instead."""
    user = "arn:aws-cn:iam::111:user/operator"
    role = ADMIN_ARN.rsplit("/", 1)[-1]
    reason = mb.assume_denied_reason(ADMIN_ARN, caller_arn=user)
    assert reason == (
        f"cannot assume the memory admin role {ADMIN_ARN} (AccessDenied on sts:AssumeRole) — "
        f"the caller {user} is not a host role: grant sts:AssumeRole on role/{role} to {user} "
        "(deploy.md §8.3)"
    )
    assert "EC2 stack" not in reason
    # root is not a role either
    assert "grant sts:AssumeRole" in mb.assume_denied_reason(
        ADMIN_ARN, caller_arn="arn:aws-cn:iam::111:root"
    )
    # no caller known → the host wording (the stage's default)
    assert "this host's ops role" in mb.assume_denied_reason(ADMIN_ARN)


def test_precheck_denied_for_a_user_caller_carries_the_grant_wording():
    user = "arn:aws-cn:iam::111:user/operator"
    status, detail = _check(_Sts(error_code="AccessDenied"), _Iam(), domain_exists=True,
                            caller=user)
    assert status == mb.PRECHECK_DENIED
    assert detail == mb.assume_denied_reason(ADMIN_ARN, caller_arn=user)
    assert "grant sts:AssumeRole" in detail and "EC2 stack" not in detail
