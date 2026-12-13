"""Hub + workspace bootstrap of the self-hosted Memory substrate.

Reads the environment's ``launchpad-memory-<env>`` CDK stack outputs into the resource
keys the memory backend (and the runtime library,
`docs/cn/interfaces/memory-runtime.md`) expect, and prepares the environment's own
OpenSearch domain (stack `launchpad-memory-domain-<env>`): the two fixed indices
(`naming.memory_index()` / `jobs_index()`, i.e. `launchpad-<env>-memory` / `-jobs`) plus
the FGAC security role `launchpad_memory_rw_<env>`, whose index permissions are limited to
`naming.index_patterns()`, and its role mapping.
Every OpenSearch write is idempotent — a PUT only happens when the current GET differs
from the desired body — so a second bootstrap pass reports everything `reused`.
"""

import json
from collections.abc import Callable, Mapping
from fnmatch import fnmatchcase
from typing import Any

from botocore.exceptions import ClientError

from app.core import naming, paging
from app.core.naming import resource_name
from app.services import embedding_backend, opensearch_ensure
from app.services import opensearch_http as core
from app.services.memory_backend import SCOPE_SEP

# Base name; `memory_stack_name()` applies `Settings.env_name`: the per-environment
# stack (SQS, extractor Lambda, IAM; re-exports the shared domain's outputs).
MEMORY_STACK_NAME = "launchpad-memory"
# Base name; `memory_domain_stack_name()` applies `Settings.env_name`: the environment's own domain.
MEMORY_DOMAIN_STACK_NAME = "launchpad-memory-domain"
MEMORY_RESOURCE_KEYS = (
    "memory_id",
    "memory_bucket",
    "memory_prefix",
    "memory_os_endpoint",
    "memory_os_domain_arn",
    "memory_os_domain_name",
    "memory_queue_url",
    "memory_queue_arn",
    "memory_extractor_role_arn",
    "memory_admin_role_arn",
    "memory_index",
)


def memory_stack_name() -> str:
    return resource_name(MEMORY_STACK_NAME)


def memory_domain_stack_name() -> str:
    """`launchpad-memory-domain-<env>`: the environment's own OpenSearch domain stack."""
    return resource_name(MEMORY_DOMAIN_STACK_NAME)


def security_role() -> str:
    return naming.security_role_name()


def _role_path() -> str:
    return f"/_plugins/_security/api/roles/{security_role()}"


def _mapping_path() -> str:
    return f"/_plugins/_security/api/rolesmapping/{security_role()}"


def memory_resources(outputs: Mapping[str, str], *, bucket: str, store_id: str) -> dict[str, Any]:
    """Every `MEMORY_RESOURCE_KEYS` entry derived from the per-environment memory stack's
    `CfnOutput`s (which re-export the shared domain's endpoint/ARN/admin role), plus
    a cleared `memory_unavailable_reason`."""
    return {
        "memory_id": store_id,
        "memory_bucket": bucket,
        "memory_prefix": "memory",
        "memory_os_endpoint": outputs["MemoryDomainEndpoint"],
        "memory_os_domain_arn": outputs["MemoryDomainArn"],
        "memory_os_domain_name": outputs.get("MemoryDomainName", ""),
        "memory_queue_url": outputs["MemoryQueueUrl"],
        "memory_queue_arn": outputs["MemoryQueueArn"],
        "memory_extractor_role_arn": outputs.get("MemoryExtractorRoleArn", ""),
        "memory_admin_role_arn": outputs.get("MemoryAdminRoleArn", ""),
        "memory_index": naming.memory_index(),
        "memory_unavailable_reason": "",
    }


def unavailable(reason: str) -> dict[str, str]:
    return {"memory_unavailable_reason": reason}


# ── the memory admin role and the one policy statement that grants it ──
# The shared domain's FGAC master is the stack-owned role `launchpad-memory-admin-<region>`
# (infra/stacks/memory_domain_stack.py::admin_role_name — mirrored here, test-enforced);
# the host's ops role may assume it only through the `MemoryAdminAssume` statement of
# infra/ec2/launchpad-cn-ec2.yaml. On a host whose EC2 stack lacks the
# statement STS answers a plain AccessDenied on sts:AssumeRole — which is not IAM
# propagation and not an OpenSearch failure, so it is named as what it is.
MEMORY_ADMIN_ASSUME_SID = "MemoryAdminAssume"
MEMORY_ADMIN_ROLE_PREFIX = "launchpad-memory-admin-"


def memory_admin_role_name(region: str) -> str:
    return resource_name(f"{MEMORY_ADMIN_ROLE_PREFIX}{region}")


def assume_denied_reason(role_arn: str, *, caller_arn: str = "") -> str:
    """Operator-facing text for an AccessDenied on sts:AssumeRole of the memory admin
    role: the role, who was refused, the policy statement that is missing and where it
    is added. Never carries the STS message body. A caller that is not an IAM role (an
    off-host operator, a user) has no EC2 stack to update — the fix there is a grant on
    the caller's own policy."""
    if caller_arn and caller_role_name(caller_arn) is None:
        role = role_arn.rsplit("/", 1)[-1] if role_arn else memory_admin_role_name("<region>")
        return (
            f"cannot assume the memory admin role {role_arn or role} (AccessDenied on "
            f"sts:AssumeRole) — the caller {caller_arn} is not a host role: grant "
            f"sts:AssumeRole on role/{role} to {caller_arn} (deploy.md §8.3)"
        )
    who = f"the caller {caller_arn}" if caller_arn else "this host's ops role"
    role = role_arn.rsplit("/", 1)[-1] if role_arn else memory_admin_role_name("<region>")
    return (
        f"cannot assume the memory admin role {role_arn or role} "
        f"(AccessDenied on sts:AssumeRole) — {who} lacks the `{MEMORY_ADMIN_ASSUME_SID}` "
        f"statement (sts:AssumeRole on role/{role} — this environment's, by name; "
        "infra/ec2/launchpad-cn-ec2.yaml); a host stack whose role has no such statement is "
        "updated to the current template before `--with-cdk` (deploy.md §8.3)"
    )


# ── the --with-cdk precondition ─────────────────────────────────────────────────
# A `cdk deploy` that creates or replaces the domain takes ~16 min and ends in a bootstrap
# memory stage that can only degrade when the ops role cannot assume the admin role. The check
# runs BEFORE the deploy (scripts/bootstrap.py, scripts/host-update.sh --with-cdk) and
# fails fast with the same reason. Two shapes, because the admin role is created by the
# domain stack itself: when the stack exists the role is assumed once for real; when it
# does not exist yet (the environment's first deploy) the caller role's
# inline policies are inspected for the `MemoryAdminAssume` statement — the ops role has
# iam:ListRolePolicies/GetRolePolicy on role/launchpad-* (EC2 template). Anything the
# check cannot decide (a user, not a role; no IAM read permission; an STS error that is
# not a denial) is `unknown`: the callers warn and continue, never block on a guess.
PRECHECK_OK = "ok"
PRECHECK_DENIED = "denied"
PRECHECK_UNKNOWN = "unknown"
_STS_DENIED_CODES = frozenset({"AccessDenied", "AccessDeniedException"})
_ASSUME_ROLE_ACTIONS = frozenset({"sts:AssumeRole", "sts:*", "*"})


def caller_role_name(caller_arn: str) -> str | None:
    """`…:role/<name>` or `…:assumed-role/<name>/<session>` → `<name>`; None otherwise
    (an IAM user, root, or an empty ARN)."""
    resource = caller_arn.rsplit(":", 1)[-1] if caller_arn else ""
    parts = resource.split("/")
    if len(parts) >= 2 and parts[0] in ("role", "assumed-role") and parts[1]:
        return parts[1]
    return None


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def statement_grants_memory_admin_assume(statement: Mapping[str, Any]) -> bool:
    """True when one IAM statement is the `MemoryAdminAssume` grant: the Sid itself, or an
    Allow of sts:AssumeRole whose resource is this environment's admin role by name
    (`role/launchpad-memory-admin-<region>-<env>`, what the EC2 template grants) or covers
    it by a wildcard (an operator's wider grant)."""
    if statement.get("Sid") == MEMORY_ADMIN_ASSUME_SID:
        return True
    if statement.get("Effect") != "Allow":
        return False
    actions = {str(a) for a in _as_list(statement.get("Action"))}
    if not actions & _ASSUME_ROLE_ACTIONS:
        return False
    for resource in _as_list(statement.get("Resource")):
        text = str(resource)
        if text == "*" or text.endswith(f"role/{MEMORY_ADMIN_ROLE_PREFIX}*") or text.endswith(
            "role/launchpad-*"
        ):
            return True
        name = text.rsplit("role/", 1)[-1]
        if name.startswith(MEMORY_ADMIN_ROLE_PREFIX) and name.endswith(
            f"-{naming.current_env_name()}"
        ):
            return True
    return False


def _inline_statements(iam: Any, role_name: str) -> list[Mapping[str, Any]]:
    names: list[str] = []
    for page in paging.pages(iam.list_role_policies, {"RoleName": role_name},
                             send="Marker", read="Marker", more="IsTruncated"):
        names.extend(page.get("PolicyNames", []))
    statements: list[Mapping[str, Any]] = []
    for name in names:
        document = iam.get_role_policy(RoleName=role_name, PolicyName=name).get(
            "PolicyDocument"
        ) or {}
        statements.extend(
            stmt for stmt in _as_list(document.get("Statement")) if isinstance(stmt, Mapping)
        )
    return statements


def check_memory_admin_assume(
    sts: Any,
    iam: Any,
    *,
    admin_role_arn: str,
    caller_arn: str,
    domain_exists: bool,
) -> tuple[str, str]:
    """``(status, detail)`` — `ok` / `denied` / `unknown` (see the block comment above).
    `denied` carries `assume_denied_reason(...)`, the text the bootstrap memory stage
    would otherwise print 16 minutes later."""
    if domain_exists:
        try:
            sts.assume_role(
                RoleArn=admin_role_arn,
                RoleSessionName="launchpad-memory-admin-precheck",
                DurationSeconds=900,
            )
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code") or "Unknown")
            if code in _STS_DENIED_CODES:
                return PRECHECK_DENIED, assume_denied_reason(admin_role_arn, caller_arn=caller_arn)
            return PRECHECK_UNKNOWN, (
                f"sts:AssumeRole on {admin_role_arn} failed with {code} (not a denial) — "
                "the precondition cannot be decided"
            )
        return PRECHECK_OK, f"assumed {admin_role_arn}"
    role_name = caller_role_name(caller_arn)
    if role_name is None:
        return PRECHECK_UNKNOWN, (
            f"{memory_domain_stack_name()} is not deployed yet and the caller "
            f"{caller_arn or '<unknown>'} is not an IAM role — its policies are not inspected; "
            "an off-host operator needs sts:AssumeRole on "
            f"role/{memory_admin_role_name('<region>')}"
        )
    try:
        statements = _inline_statements(iam, role_name)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code") or "Unknown")
        return PRECHECK_UNKNOWN, (
            f"{memory_domain_stack_name()} is not deployed yet and the inline policies of "
            f"{role_name} could not be read ({code}) — the precondition cannot be decided"
        )
    if any(statement_grants_memory_admin_assume(stmt) for stmt in statements):
        return PRECHECK_OK, (
            f"{role_name} carries the `{MEMORY_ADMIN_ASSUME_SID}` grant "
            f"({memory_domain_stack_name()} not deployed yet — checked by policy, not by assuming)"
        )
    return PRECHECK_DENIED, assume_denied_reason(admin_role_arn, caller_arn=caller_arn)


# Which shared memory a workspace resource map carries, if any. The
# proposal contract and the console both ask this one
# predicate instead of testing the Global build's `memory_arn` — which the CN
# self-hosted substrate never writes.
MEMORY_KIND_SELFHOSTED = "selfhosted"
MEMORY_KIND_AGENTCORE = "agentcore"


def shared_memory_kind(resources: Mapping[str, Any] | None) -> str | None:
    """``"selfhosted"`` when the CN substrate is configured — the same two keys the
    deployer (`deployer/environment.py`) and `memory_selfhosted.has_substrate` bind on
    (`memory_os_endpoint` + `memory_id`; `memory_index` always rides along but is not
    what gates a deploy) and no `memory_unavailable_reason` left by a failed bootstrap;
    ``"agentcore"`` when the Global build's `memory_arn` is present; else ``None``.

    Accepts either the workspace's raw resource map or a proposal catalog's compact
    ``resources`` snapshot: the latter carries the kind already resolved under
    ``memory_kind`` (it has no substrate keys), so an explicit value wins."""
    r = resources or {}
    explicit = r.get("memory_kind")
    if explicit in (MEMORY_KIND_SELFHOSTED, MEMORY_KIND_AGENTCORE):
        return explicit
    if (
        r.get("memory_os_endpoint")
        and r.get("memory_id")
        and not r.get("memory_unavailable_reason")
    ):
        return MEMORY_KIND_SELFHOSTED
    if r.get("memory_arn"):
        return MEMORY_KIND_AGENTCORE
    return None


def workspace_has_shared_memory(resources: Mapping[str, Any] | None) -> bool:
    """True when a proposal / spec may bind ``memory: workspace`` here."""
    return shared_memory_kind(resources) is not None


def security_role_body() -> dict[str, Any]:
    """FGAC security role granted this environment's principals: full
    access to this environment's indices only (`naming.index_patterns()`: the
    domain is shared, so `launchpad-*` would expose every other environment's data),
    plus cluster monitoring/snapshot ops."""
    return {
        "cluster_permissions": ["cluster_composite_ops", "cluster_monitor"],
        "index_permissions": [
            {"index_patterns": naming.index_patterns(), "allowed_actions": ["indices_all"]}
        ],
        "tenant_permissions": [],
    }


def role_mapping_body(exec_role_arn: str, extractor_role_arn: str) -> dict[str, list[str]]:
    """Who holds the read-write role: the shared execution role and the extraction
    function. No agent role is mapped to it, by pattern or by name — an agent has a
    security role of its own (`agent_security_role_body`)."""
    return {"users": [exec_role_arn, extractor_role_arn]}


# ── one agent's access to the memory index ──────────────────────────────────────
# What the runtime library does there is a search and a read by id (`memory_runtime.py.tmpl`
# `OpenSearchMemoryStore`); the records are written by the extraction function. So an
# agent's role is mapped to a security role of its own that allows those two actions on the
# memory index, with document-level security on `actor_id` (which
# `memory_backend.scoped_actor` begins with the agent's id). That takes every write away.
# Which documents a search can learn of is then the ENGINE's to enforce: the library's own
# queries get the agent's records only; what else a search can learn depends on the engine
# (`docs/cn/interfaces/memory-backend.md`, "What stays possible").
AGENT_INDEX_ACTIONS = ("indices:data/read/search", "indices:data/read/get")


def agent_actor_prefix(agent_id: str) -> str:
    return f"{agent_id}{SCOPE_SEP}"


def agent_security_role_body(agent_id: str) -> dict[str, Any]:
    dls = {"bool": {"filter": [{"prefix": {"actor_id": agent_actor_prefix(agent_id)}}]}}
    return {
        "cluster_permissions": [],
        "index_permissions": [{
            "index_patterns": [naming.memory_index()],
            "dls": json.dumps(dls, separators=(",", ":"), sort_keys=True),
            "allowed_actions": list(AGENT_INDEX_ACTIONS),
        }],
        "tenant_permissions": [],
    }


def agent_role_mapping_body(role_arn: str) -> dict[str, list[str]]:
    return {"users": [role_arn]}


def _agent_paths(agent_id: str) -> tuple[str, str]:
    name = naming.agent_security_role_name(agent_id)
    return (f"/_plugins/_security/api/roles/{name}",
            f"/_plugins/_security/api/rolesmapping/{name}")


def _agent_security_get(os_http: Any, path: str) -> dict[str, Any] | None:
    try:
        return os_http.request("GET", path).get(path.rsplit("/", 1)[-1])
    except core.OpenSearchError as exc:
        if exc.status == 404:
            return None
        raise


def _agent_role_matches(desired: dict[str, Any], live: dict[str, Any] | None) -> bool:
    """Equality of what decides: the cluster permissions and, per index entry, the
    patterns, the actions AND the document-level query (compared as JSON, a live GET may
    reformat it). A role that drifted wider in any of them is written again."""
    if not live or set(live.get("cluster_permissions") or []):
        return False

    def entries(body: dict[str, Any]) -> set[tuple[frozenset[str], frozenset[str], str]]:
        out = set()
        for entry in body.get("index_permissions") or []:
            try:
                dls = json.dumps(json.loads(entry.get("dls") or "null"), sort_keys=True)
            except ValueError:
                dls = str(entry.get("dls"))
            out.add((frozenset(entry.get("index_patterns") or []),
                     frozenset(entry.get("allowed_actions") or []), dls))
        return out

    return entries(desired) == entries(live)


def agent_access_state(os_http: Any, agent_id: str, role_arn: str) -> bool:
    """True when the agent's security role and its mapping are what `ensure_agent_access`
    writes. Read-only."""
    role_path, mapping_path = _agent_paths(agent_id)
    if not _agent_role_matches(agent_security_role_body(agent_id),
                               _agent_security_get(os_http, role_path)):
        return False
    mapping = _agent_security_get(os_http, mapping_path) or {}
    return (list(mapping.get("users") or []) == [role_arn]
            and not mapping.get("backend_roles") and not mapping.get("hosts")
            and not mapping.get("and_backend_roles"))


def ensure_agent_access(os_http: Any, agent_id: str, role_arn: str) -> bool:
    """The agent's security role and its mapping to the agent's execution role, and to
    nobody else. Idempotent; True when something was written."""
    if agent_access_state(os_http, agent_id, role_arn):
        return False
    role_path, mapping_path = _agent_paths(agent_id)
    os_http.request("PUT", role_path, agent_security_role_body(agent_id))
    os_http.request("PUT", mapping_path, agent_role_mapping_body(role_arn))
    return True


def remove_agent_access(os_http: Any, agent_id: str) -> bool:
    """Delete the agent's mapping and security role; an absent one is fine. True when
    something was there."""
    removed = False
    role_path, mapping_path = _agent_paths(agent_id)
    for path in (mapping_path, role_path):
        try:
            os_http.request("DELETE", path)
            removed = True
        except core.OpenSearchError as exc:
            if exc.status != 404:
                raise
    return removed


# What a role mapping is written with. A live GET answers more (`reserved`, `hidden`), and
# a PUT that hands those back is refused with 400 by the security API.
_MAPPING_KEYS = ("users", "backend_roles", "hosts", "and_backend_roles", "description")


def agent_access_ids(os_http: Any) -> list[str]:
    """The agent ids that have a security role or a mapping of their own on the index,
    read off the security API by the name every one of them carries
    (`naming.agent_security_role_name`). What makes them removable without knowing the
    agents: an agent that is gone, or all of them once agents stop reading the index."""
    prefix = naming.agent_security_role_name("x")[:-1]
    names: set[str] = set()
    for kind in ("roles", "rolesmapping"):
        listed = os_http.request("GET", f"/_plugins/_security/api/{kind}")
        names.update(name for name in listed if str(name).startswith(prefix))
    return sorted(name[len(prefix):] for name in names)


def agent_role_entries(
    users: list[str], agent_role_pattern: str, keep: tuple[str, ...] = ()
) -> list[str]:
    """The entries of the read-write mapping that are agent roles of this environment:
    the wildcard a release before this one mapped (`agent_iam.agent_role_pattern`) and any
    role ARN it matches — except `keep`, the roles the substrate itself maps (the shared
    execution role's name also begins `launchpad-agent-`). Nothing else is one."""
    return [user for user in users if user not in keep
            and (user == agent_role_pattern or fnmatchcase(user, agent_role_pattern))]


def unmap_agent_roles(
    os_http: Any, agent_role_pattern: str, keep: tuple[str, ...] = ()
) -> list[str]:
    """Take this environment's agent roles out of the read-write mapping; every other
    entry stays. Returns what was removed (nothing: no write)."""
    live = _security_get(os_http, _mapping_path()) or {}
    users = list(live.get("users") or [])
    gone = agent_role_entries(users, agent_role_pattern, keep)
    if gone:
        kept = [user for user in users if user not in gone]
        body = {key: value for key, value in live.items()
                if key in _MAPPING_KEYS and key != "users" and value}
        os_http.request("PUT", _mapping_path(), {**body, "users": kept})
    return gone


def _security_get(os_http: Any, path: str) -> dict[str, Any] | None:
    try:
        return os_http.request("GET", path).get(security_role())
    except core.OpenSearchError as exc:
        if exc.status == 404:
            return None
        raise


def _is_covered(desired: dict[str, Any], live: dict[str, Any]) -> bool:
    """True when every entry `desired` wants is already present in `live`.

    Used for the role mapping only: another workspace of the environment maps its own
    execution role through the same call, so the live mapping is allowed to carry *more*
    than the two base entries without counting as a mismatch — the fixed
    `security_role_body` still needs exact equality, since a permissions body silently
    drifting wider would be a privilege escalation. What may NOT stay there is an agent
    role: an environment upgraded from a release that mapped them has them taken out by
    `unmap_agent_roles` (`scripts/narrow_agent_memory_access.py`, an operator's step).
    """
    for key, value in desired.items():
        live_value = live.get(key)
        if isinstance(value, list):
            if not isinstance(live_value, list) or not set(value) <= set(live_value):
                return False
        elif live_value != value:
            return False
    return True


def _normalized_permission_entries(
    entries: list[dict[str, Any]], pattern_key: str
) -> frozenset[tuple[frozenset[str], frozenset[str]]]:
    """Reduce a security-role permissions list (`index_permissions`/
    `tenant_permissions`) to its two meaningful fields, order-independent and
    hashable — the live GET response adds server-normalized keys (`dls`, `fls`,
    `masked_fields`) to each entry that are not a real permissions change."""
    return frozenset(
        (frozenset(entry.get(pattern_key) or []), frozenset(entry.get("allowed_actions") or []))
        for entry in entries
    )


def _security_role_matches(desired: dict[str, Any], live: dict[str, Any]) -> bool:
    """Normalized equality for the FGAC security role (the `superset=False` branch
    of `_ensure_security`). A live `GET _plugins/_security/api/roles/<role>` is not
    byte-identical to the PUT body even when nothing changed: OpenSearch adds
    `reserved`/`hidden`/`static` at the top level and `dls`/`fls`/`masked_fields` to
    every `index_permissions` entry, and may reorder lists. None of that is a
    permissions change, so: only `desired`'s own keys are ever compared (extra
    top-level keys on `live` are ignored outright); `cluster_permissions` compares
    as a set; `index_permissions` entries compare by `index_patterns` +
    `allowed_actions` only, order-independent. A real drift — a missing/extra
    action or pattern — still fails the comparison and triggers a PUT.
    """
    for key, value in desired.items():
        live_value = live.get(key)
        if key == "cluster_permissions":
            if set(value or []) != set(live_value or []):
                return False
        elif key == "index_permissions":
            if _normalized_permission_entries(
                value or [], "index_patterns"
            ) != _normalized_permission_entries(live_value or [], "index_patterns"):
                return False
        elif live_value != value:
            return False
    return True


def _unioned(desired: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
    """`live` extended with whatever `desired` list entries it is missing, as a body the
    security API takes: the keys a mapping is written with, never the ones it only reads
    back, and no empty list the server filled in.

    The role-mapping PUT body is always this union, never `desired` alone, so a
    re-run can never *drop* an entry another workspace's pass added.
    """
    merged = {key: value for key, value in live.items() if key in _MAPPING_KEYS and value}
    for key, value in desired.items():
        if isinstance(value, list):
            current = list(merged.get(key) or [])
            merged[key] = current + [item for item in value if item not in current]
        else:
            merged[key] = value
    return merged


def _ensure_security(
    os_http: Any,
    label: str,
    path: str,
    body: dict[str, Any],
    created: list[str],
    reused: list[str],
    *,
    superset: bool = False,
) -> None:
    """PUT-if-differs, idempotent either way: `superset=False` (the FGAC role)
    requires normalized equality — ignoring the server-added keys a live GET
    echoes back (see `_security_role_matches`) — `superset=True` (the role
    mapping) only requires `live` to already cover every entry `body` wants, and
    PUTs the union of the two rather than `body` alone when it does not (see
    `_is_covered`/`_unioned`)."""
    live = _security_get(os_http, path)
    if superset:
        if live and _is_covered(body, live):
            reused.append(f"{label} {security_role()}")
            return
        os_http.request("PUT", path, _unioned(body, live or {}))
        created.append(f"{label} {security_role()}")
        return
    if live and _security_role_matches(body, live):
        reused.append(f"{label} {security_role()}")
        return
    os_http.request("PUT", path, body)
    created.append(f"{label} {security_role()}")


def fixed_indices() -> tuple[tuple[str, dict[str, Any]], ...]:
    """This environment's two fixed indices with their bodies."""
    return (
        # the memory index's k-NN dimension follows the registry's active embedding row
        (naming.memory_index(), embedding_backend.vector_index_body(core.memory_index_body())),
        (naming.jobs_index(), core.jobs_index_body()),
    )


def ensure_memory_substrate(
    os_http: Any,
    *,
    exec_role_arn: str,
    extractor_role_arn: str,
    log: Callable[[str], None] = lambda _m: None,
) -> dict[str, list[str]]:
    """Idempotent: the two fixed indices, the FGAC security role and its role
    mapping. A PUT only happens when the GET differs from the desired
    body, so a second pass over an already-provisioned domain creates nothing."""
    created: list[str] = []
    reused: list[str] = []
    for name, body in fixed_indices():
        # race-safe — a concurrent creator's index counts as reused when its live
        # mapping is compatible; an incompatible one fails the stage with the conflicts.
        made = opensearch_ensure.ensure_index(os_http, name, body)
        (created if made else reused).append(f"index {name}")
        if not made and name == naming.memory_index():
            # a pre-v2 memory index gains the additive record fields
            # (superseded_by, updated_at, confidence, …) in place — idempotent, no reindex.
            added = opensearch_ensure.ensure_mapping(
                os_http, name, core.MEMORY_RECORD_V2_PROPERTIES
            )
            (created if added else reused).append(
                f"mapping {name} v2 fields" + (f" +{','.join(added)}" if added else "")
            )
    _ensure_security(os_http, "security role", _role_path(), security_role_body(), created, reused)
    _ensure_security(
        os_http,
        "role mapping",
        _mapping_path(),
        role_mapping_body(exec_role_arn, extractor_role_arn),
        created,
        reused,
        superset=True,
    )
    for line in created:
        log(f"{line} created")
    return {"created": created, "reused": reused}


PROBE_HEALTHY_STATUSES = ("green", "yellow")


def probe_memory_substrate(os_http: Any) -> tuple[bool, str]:
    """Cheap post-failure health probe: ``(healthy, detail)``.

    Healthy ⇔ `_cluster/health` answers ``green`` or ``yellow`` AND every fixed index
    exists AND the FGAC security role GET answers with the role present AND the FGAC
    role mapping GET answers with the mapping present — i.e. everything
    `ensure_memory_substrate` provisions. The bootstrap memory stage runs it only after
    `ensure_memory_substrate` raised, to tell a transient failure of one idempotent step
    on an already-provisioned domain (clear `memory_unavailable_reason`) from a
    substrate that is really unusable (record the reason). Never raises: any error is
    reported as unhealthy with the exception type only (no response body)."""
    try:
        status = str(os_http.request("GET", "/_cluster/health").get("status") or "").lower()
        if status not in PROBE_HEALTHY_STATUSES:
            return False, f"cluster status {status or 'unknown'}"
        missing = [name for name, _body in fixed_indices() if not os_http.index_exists(name)]
        if missing:
            return False, f"cluster {status}; missing indices: {', '.join(missing)}"
        if _security_get(os_http, _role_path()) is None:
            return False, f"cluster {status}; security role {security_role()} absent"
        if _security_get(os_http, _mapping_path()) is None:
            return False, f"cluster {status}; role mapping {security_role()} absent"
    except Exception as exc:  # noqa: BLE001 — a probe reports, it never raises
        return False, f"probe failed ({type(exc).__name__})"
    return (
        True,
        f"cluster {status}; {len(fixed_indices())} indices present; "
        f"security role and role mapping {security_role()} present",
    )
