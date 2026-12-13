"""Console authorization: one declarative table for every `/api` route.

Why a table instead of per-route `Depends(require_admin)`:

* a reviewer can audit the whole authorization posture in one file rather than by
  grepping 19 routers;
* it is **default-deny** — a route with no entry raises instead of silently
  serving, so a newly added endpoint cannot ship unclassified. `tests/
  test_route_policy.py` enumerates the live routes and fails on drift in both
  directions.

Roles: `ADMIN` requires an administrator identity; `MEMBER` requires only a live
session (the `auth_middleware` 401 already covers that); `PUBLIC` is reachable
without one (health, docs, and the login surface itself). A `perm:<key>` value
requires that member permission (admins implicitly hold all; a member holds a key
when an administrator granted it to them, or when the key is on by default —
`services/users.PERMISSION_DEFAULTS` and the Users console).

What the rows follow:

* **`ADMIN` is user and workspace management, not "state changes".** The rest of the console
  (registry writes, governance, tools) is member-reachable, behind a member
  permission where the next points say so.
* The agent-lifecycle routes (deploy, discovery import, delete, convert and the deploy-flow
  skill helpers) are member-grantable via `perm:agents.*`, revocable per user.
* Creating, editing and deleting memory resources (`/api/memory/resources` writes) is
  member-grantable via `perm:memory.manage` on the same terms — DeleteMemory is
  irreversible — and those routes reach only memories the workspace manages. Adopting an
  existing account memory into management is `ADMIN`.
* `POST /api/registry/records/{record_id}/action` is not `ADMIN` because `submit` is a member
  operation, but its handler gates per action — `approve`, `publish`, `reject` and `disable`
  require an administrator (403 `registry.approval_admin_only`); platform-owned records are
  approved by the `system` actor inside the platform paths, never through this route.
* **A newly approved member is a business user.** Several environments share one AWS
  account, so everything that lets a person create, change or delete something there is
  granted to a person explicitly, not by default:

  * every `perm:*` key except `identity.grant` is OFF until an administrator grants it
    (`services/users.PERMISSION_DEFAULTS`);
  * the member-reachable writes that reach the account or spend its money sit behind an
    existing key — `agents.deploy` (the build surface: registry records and skill
    imports, the browser / code-interpreter sessions, runtime canaries,
    direct tool calls), `identity.manage` (outbound credentials: registering a model
    provider and its key, taking a gateway under management, its rate limits and target
    synchronisation) and `eval.run` (datasets, evaluators, pipelines, online
    configurations, ad-hoc session evaluation, generating an evaluation plan and creating
    its assets).

* **A member's conversation is private, and a read can need a permission.**
  (1) What somebody said to an agent, what it answered and what its tools took and returned
  is read by the person who opened the conversation and by an administrator, in a `shared`
  workspace as in an `isolated` one — the handlers' rule, `services/session_visibility.py`;
  no row of this table opens it. (2) The reads of the observability, evaluation and memory
  pages ask for what their sidebar entries ask for (`OBSERVABILITY_READ`, `EVALUATION_READ`,
  `MEMORY_READ` below — `any_of` rows; the policy decisions for `policy.manage`): a business
  user is refused by the route, not only spared the menu entry. The other GETs stay `MEMBER`:
  configuration a member needs in order to chat or to propose (agents, registry,
  gateways, models), none of it somebody's conversation.

What a member may still write with no permission at all is `BUSINESS_USER_WRITES` below:
talking to an agent, the member's own API keys and sign-out, and POSTs that only read.
A new write route is
either in that set or behind `perm:*` / `ADMIN` —
`tests/test_default_member_permissions.py` fails otherwise.
The table carries a **second dimension**: whether a route
operates inside a workspace (one account/region environment). `WORKSPACE_EXEMPT`
names the hub-global routes; every other entry is workspace-scoped, and
`enforce_route_policy` resolves + authorizes the caller's workspace for it
before the handler runs (`routers/workspaces.resolve_workspace`). Absence from
the exempt set *is* the classification, so a new route cannot ship without one.

Consequences worth knowing before editing this table:

* Data is partitioned per workspace, not per user: within a workspace every
  member still sees and can mutate the same shared agents, records, datasets and
  gateways, but a member only reaches the workspaces an admin granted them
  (`user_workspaces`), and a resource id belonging to another workspace answers
  404. `ADMIN` marks user/workspace management, announcement publication and
  the gateway's consent portal (it passes an operator-named IAM role);
  it does not generically mark "state changes".
* Invoking an agent is deliberately `MEMBER` (`/api/agents/{id}/invoke`): it is the
  same capability the Chat console gives every member, so gating it while Chat stays
  open would protect nothing.

The table is the only route-level admin check: a handler of an
`ADMIN` route does not repeat it with `Depends(require_admin)` or `require_admin(request)` —
`tests/test_route_policy.py::TestAdminRoutesAreTableOnly` fails if a handler repeats it and proves,
per `ADMIN` route, that the table refuses a member before any route dependency or handler body
runs. What handlers still check is what a `(method, path)` row cannot express: per-action
gates inside a `MEMBER` route (registry `ADMIN_ONLY_ACTIONS`), per-field gates
(`model_registry.require_admin_for_credential_fields`, `routers/model_providers.
_require_admin_for_scope`), per-row ownership (`services/ownership.require_creator_or_admin`)
and protected-resource refusals (`refuse_protected_mutation`).

There is deliberately **no** setting that disables this table. A flag that turns
authorization off is the vulnerability; fixing a misclassification means editing
the entry.
"""

from typing import Any

from fastapi import Request

from app.core.errors import AppError
from app.routers.auth import app_path, require_admin, require_identity, require_permission
from app.routers.workspaces import resolve_workspace

ADMIN = "admin"
MEMBER = "member"
PUBLIC = "public"

# Member-grantable permissions (auth.AGENT_PERMISSIONS keys). Off for a new member
# except `identity.grant`; granted and revoked per user in the Users console.
PERM_AGENT_DEPLOY = "perm:agents.deploy"
PERM_AGENT_DELETE = "perm:agents.delete"
PERM_IDENTITY_MANAGE = "perm:identity.manage"
PERM_IDENTITY_GRANT = "perm:identity.grant"
PERM_MEMORY_MANAGE = "perm:memory.manage"
# starting evaluation / insights runs (billable judge calls) is member-grantable
PERM_EVAL_RUN = "perm:eval.run"
# Authoring / publishing Cedar policies and managing policy engines is
# member-grantable; attaching an engine to a gateway (its governance posture) is ADMIN.
PERM_POLICY_MANAGE = "perm:policy.manage"
_PERM_PREFIX = "perm:"
_ANY = "|"


def any_of(*roles: str) -> str:
    """A `perm:` row a member passes holding ANY ONE of the keys (`perm:a|b`)."""
    return _PERM_PREFIX + _ANY.join(role.removeprefix(_PERM_PREFIX) for role in roles)


def permission_keys(role: str) -> tuple[str, ...]:
    """The member permissions a `perm:` row accepts — one key, or the alternatives of an
    `any_of` row; empty for `ADMIN` / `MEMBER` / `PUBLIC`."""
    if not role.startswith(_PERM_PREFIX):
        return ()
    return tuple(role.removeprefix(_PERM_PREFIX).split(_ANY))


# READS behind a permission: a page the sidebar hides from a member without its permission
# is not answered by its API either. What
# these pages read is other people's activity — telemetry, evaluation data, memory — so
# the routes ask for what the sidebar entry asks for (`frontend/src/v2/nav.ts`
# `permissions`, any one of them; `tests/consistency` holds the two together). Holding the
# permission opens the route, not another member's conversation: that stays its opener's
# and an administrator's (`services/session_visibility.py`).
OBSERVABILITY_READ = any_of(PERM_AGENT_DEPLOY, PERM_EVAL_RUN)
EVALUATION_READ = any_of(PERM_EVAL_RUN, PERM_AGENT_DEPLOY)
MEMORY_READ = any_of(PERM_MEMORY_MANAGE, PERM_AGENT_DEPLOY)

# The write routes (anything but GET) a member reaches WITHOUT holding any permission:
# what a business user does. Using an agent, the member's own keys and session, and
# requests that are POST only because they carry a body but change nothing. Everything
# else that writes is
# `perm:*` or `ADMIN`.
BUSINESS_USER_WRITES: frozenset[tuple[str, str]] = frozenset(
    {
        # use an agent
        ("POST", "/api/agents/{agent_id}/invoke"),
        ("POST", "/api/chat/{agent_id}"),
        ("POST", "/api/chat/{agent_id}/sessions/{session_id}/stop"),
        # stop generating — ends the turn the member themselves sent
        ("POST", "/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop"),
        # the member's own session
        ("POST", "/api/auth/logout"),
        # the member's own `/v1` access credentials: asking for one and confirming a
        # program's pairing (both go on to the identity provider, where the person enters
        # the password again — `routers/api_access.py`), collecting, declining, deleting
        ("POST", "/api/auth/api-credentials"),
        ("POST", "/api/auth/api-credentials/collect"),
        ("DELETE", "/api/auth/api-credentials"),
        ("DELETE", "/api/auth/api-credentials/{credential_id}"),
        ("POST", "/api/auth/pairings/{user_code}/approve"),
        ("POST", "/api/auth/pairings/{user_code}/deny"),
        # … and binding the member's own account to a sender of a chat channel: the same
        # confirmation, on its own page (`routers/channels.py`)
        ("POST", "/api/auth/channel-bindings/{code}/approve"),
        ("POST", "/api/auth/channel-bindings/{code}/deny"),
        # a data domain's grant to a login name: sent to the data service as the member,
        # with the member's own token — the data service decides it, as it decides the
        # grant the data pages send themselves (`services/login_grants.py`)
        ("POST", "/api/data-grants/{namespace_id}/by-login"),
        # reads that take a body
        ("POST", "/api/policy-engines/{engine_id}/format"),
        ("POST", "/api/policy-engines/{engine_id}/simulate"),
        ("POST", "/api/policy-engines/{engine_id}/validate"),
    }
)

API_PREFIX = "/api"

# (HTTP method, route.path_format) -> required role
ROUTE_POLICY: dict[tuple[str, str], str] = {
    # ---- health, docs, and the login surface (reachable without a session) ----
    ("GET", "/api/health"): PUBLIC,
    ("GET", "/api/docs"): PUBLIC,
    ("GET", "/api/openapi.json"): PUBLIC,
    ("GET", "/api/auth/status"): PUBLIC,
    ("POST", "/api/auth/login"): PUBLIC,
    ("POST", "/api/auth/logout"): MEMBER,
    # unified sign-in: the two browser legs run before any session exists, and the
    # back-channel logout is the provider's call, authenticated by its signed token
    ("GET", "/api/auth/oidc/login"): PUBLIC,
    ("GET", "/api/auth/oidc/callback"): PUBLIC,
    ("POST", "/api/auth/oidc/backchannel-logout"): PUBLIC,
    # somebody without an account, sent on to the provider's own registration page
    ("GET", "/api/auth/oidc/apply"): PUBLIC,
    # a person's `/v1` access credentials (`routers/api_access.py`): the member's own —
    # the handlers refuse the built-in administrator, who is nobody at the provider, and
    # add owner-or-admin on a single credential
    ("GET", "/api/auth/api-credentials"): MEMBER,
    ("POST", "/api/auth/api-credentials"): MEMBER,
    ("POST", "/api/auth/api-credentials/collect"): MEMBER,
    ("DELETE", "/api/auth/api-credentials"): MEMBER,
    ("DELETE", "/api/auth/api-credentials/{credential_id}"): MEMBER,
    ("GET", "/api/auth/pairings/{user_code}"): MEMBER,
    ("POST", "/api/auth/pairings/{user_code}/approve"): MEMBER,
    ("POST", "/api/auth/pairings/{user_code}/deny"): MEMBER,
    # binding the member's own account to a sender of a chat channel (`routers/channels.py`)
    ("GET", "/api/auth/channel-bindings/{code}"): MEMBER,
    ("POST", "/api/auth/channel-bindings/{code}/approve"): MEMBER,
    ("POST", "/api/auth/channel-bindings/{code}/deny"): MEMBER,
    ("GET", "/api/auth/channel-bindings/{code}/number"): MEMBER,
    # nginx's question before it forwards a data-pages request to COA's entry (an
    # `auth_request` subrequest; 404 for anything else — services/data_pages.py). Any
    # signed-in account may be asked about; the route itself refuses the built-in admin.
    ("GET", "/api/coa/authorize"): MEMBER,
    # a data domain's grant to a login name, for a Permissions page that cannot read the
    # console's accounts: the data service decides it with the caller's own token
    # (services/login_grants.py: counted per account, refuses the built-in admin)
    ("POST", "/api/data-grants/{namespace_id}/by-login"): MEMBER,
    # ---- agents: lifecycle changes are member-grantable permissions (off until
    # granted, revocable per user); reads and invoke are plain member ----
    ("GET", "/api/agents"): MEMBER,
    ("POST", "/api/agents"): PERM_AGENT_DEPLOY,
    # is a name free? asked by the create form while the name is typed. It says what
    # the create's 409 would (a hidden agent's name is taken too), so it is for the people
    # the Agents entry is listed for, not for every member
    ("GET", "/api/agents/name-check"): any_of(PERM_AGENT_DEPLOY, PERM_AGENT_DELETE),
    # BYOC artifact staging is one half of a deploy, so it carries deploy perms
    ("POST", "/api/agents/uploads"): PERM_AGENT_DEPLOY,
    ("GET", "/api/agents/uploads/{upload_id}"): MEMBER,
    ("GET", "/api/agents/{agent_id}"): MEMBER,
    ("GET", "/api/agents/{agent_id}/identity"): MEMBER,
    ("GET", "/api/agents/{agent_id}/versions"): MEMBER,  # read-only AWS view
    ("GET", "/api/agents/{agent_id}/trace-status"): MEMBER,  # read-only logs
    ("DELETE", "/api/agents/{agent_id}"): PERM_AGENT_DELETE,
    ("POST", "/api/agents/{agent_id}/redeploy"): PERM_AGENT_DEPLOY,
    ("POST", "/api/agents/{agent_id}/invoke"): MEMBER,  # parity with Chat
    # spec snapshots (upstream #277, reads only in CN): ledger reads
    ("GET", "/api/agents/{agent_id}/snapshots"): MEMBER,
    ("GET", "/api/agents/{agent_id}/snapshots/diff"): MEMBER,
    ("GET", "/api/agents/{agent_id}/snapshots/{seq}"): MEMBER,
    ("GET", "/api/jobs/{job_id}"): MEMBER,
    # ---- system-managed presets: status is a ledger read; install/repair and
    # uninstall create or delete billable AWS resources on an operator's explicit
    # request and are the ONLY mutation paths for a preset (the agent routes above
    # refuse rows that carry Agent.system_key, whatever perm:* the caller holds) ----
    ("GET", "/api/system-agents"): MEMBER,
    ("POST", "/api/system-agents/{preset_key}/install"): ADMIN,
    # the preset's own job log (install/repair/uninstall) — names AWS resources
    ("GET", "/api/system-agents/{preset_key}/jobs/{job_id}"): ADMIN,
    ("DELETE", "/api/system-agents/{preset_key}"): ADMIN,
    # ---- the "generate an evaluation plan" wizard (evaluation centre): generating a plan
    # for an Agent, editing the reviewed plan, creating the dataset and evaluators from it,
    # retry, cleanup and discarding all ask for `eval.run` — the permission of the centre's
    # other writes; its reads ask for what every evaluation read asks for. A source is
    # additionally its creator's and administrators' (`evaluation/plan/access.py`):
    # everyone else gets 404, whatever they hold. ----
    ("GET", "/api/eval/plan-sources"): EVALUATION_READ,
    ("POST", "/api/eval/plan-sources"): PERM_EVAL_RUN,
    ("GET", "/api/eval/plan-sources/{source_id}"): EVALUATION_READ,
    ("POST", "/api/eval/plan-sources/{source_id}/generate"): PERM_EVAL_RUN,
    ("DELETE", "/api/eval/plan-sources/{source_id}"): PERM_EVAL_RUN,
    ("GET", "/api/eval/plan-sources/{source_id}/plan"): EVALUATION_READ,
    ("POST", "/api/eval/plan-sources/{source_id}/plan/prepare"): PERM_EVAL_RUN,
    ("PUT", "/api/eval/plan-sources/{source_id}/plan"): PERM_EVAL_RUN,
    ("POST", "/api/eval/plan-sources/{source_id}/plan/materialize"): PERM_EVAL_RUN,
    ("GET", "/api/eval/plan-sources/{source_id}/plan/operations/{operation_id}"): EVALUATION_READ,
    ("POST", "/api/eval/plan-sources/{source_id}/plan/operations/{operation_id}/retry"):
        PERM_EVAL_RUN,
    ("DELETE", "/api/eval/plan-sources/{source_id}/plan/operations/{operation_id}/assets"):
        PERM_EVAL_RUN,
    # ---- credential minting ----
    # ---- chat: the member-facing invoke surface ----
    ("POST", "/api/chat/{agent_id}"): MEMBER,
    ("GET", "/api/chat/{agent_id}/history"): MEMBER,
    ("GET", "/api/chat/{agent_id}/memory"): MEMBER,
    ("GET", "/api/chat/{agent_id}/sessions"): MEMBER,
    ("POST", "/api/chat/{agent_id}/sessions/{session_id}/stop"): MEMBER,
    # reattach to a console turn (same member parity as the turn)
    ("GET", "/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stream"): MEMBER,
    # stop generating — the turn's sender only (the handler's rule, like the reattach)
    ("POST", "/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop"): MEMBER,
    # ---- registry skill sources become deployable code; the two staging
    # helpers ride the deploy permission because the create wizard needs them ----
    ("POST", "/api/agent-skills/import"): PERM_AGENT_DEPLOY,
    ("GET", "/api/registry/records"): MEMBER,
    ("POST", "/api/registry/records"): PERM_AGENT_DEPLOY,
    ("GET", "/api/registry/records/search"): MEMBER,
    # consumer view of the workspace registry: the APPROVED records
    ("GET", "/api/registry/records/discoverable"): MEMBER,
    # per-status counts: the sidebar pending badge + the list's status tabs
    ("GET", "/api/registry/records/counts"): MEMBER,
    ("GET", "/api/registry/records/{record_id}"): MEMBER,
    # a data-plane read (GetAgentCard) of the agent's own runtime; no ARN from the client
    ("GET", "/api/registry/records/{record_id}/live-agent-card"): MEMBER,
    ("PUT", "/api/registry/records/{record_id}"): PERM_AGENT_DEPLOY,
    ("DELETE", "/api/registry/records/{record_id}"): PERM_AGENT_DEPLOY,
    # MEMBER for submit; approve/publish/reject/disable are admin-only inside the handler
    # (403 registry.approval_admin_only)
    ("POST", "/api/registry/records/{record_id}/action"): PERM_AGENT_DEPLOY,
    ("POST", "/api/registry/records/{record_id}/reimport"): PERM_AGENT_DEPLOY,
    ("GET", "/api/registry/skills/capabilities"): MEMBER,
    # installs software on the server host
    ("POST", "/api/registry/skills/capabilities/git-install"): PERM_AGENT_DEPLOY,
    ("POST", "/api/registry/skills/import"): PERM_AGENT_DEPLOY,
    # fetches remote content (SSRF-guarded); staging-only, needed by deploy
    ("POST", "/api/registry/skills/inspect"): PERM_AGENT_DEPLOY,
    ("POST", "/api/registry/sync-defaults"): PERM_AGENT_DEPLOY,
    # the selective gateway → MCP record import; same capability as
    # sync-defaults / registering an MCP server (parity with POST /api/registry/records)
    ("GET", "/api/registry/import-gateway/preview"): MEMBER,
    ("POST", "/api/registry/import-gateway"): PERM_AGENT_DEPLOY,
    ("GET", "/api/registry/attachables"): MEMBER,
    # ---- identity: Connections (credential providers) and gateway targets
    # bound to one. Reads are plain member; creating/deleting a vault entry or a
    # target is the member-grantable identity.manage permission ----
    ("GET", "/api/identity/connections"): MEMBER,
    ("GET", "/api/identity/connections/templates"): MEMBER,
    ("GET", "/api/identity/connections/oidc-sources"): MEMBER,
    ("GET", "/api/identity/connections/{kind}/{name}"): MEMBER,
    ("POST", "/api/identity/connections/oauth2"): PERM_IDENTITY_MANAGE,
    ("POST", "/api/identity/connections/api-key"): PERM_IDENTITY_MANAGE,
    ("DELETE", "/api/identity/connections/{kind}/{name}"): PERM_IDENTITY_MANAGE,
    ("GET", "/api/identity/gateway-targets"): MEMBER,
    ("POST", "/api/identity/gateway-targets"): PERM_IDENTITY_MANAGE,
    ("DELETE", "/api/identity/gateway-targets/{target_id}"): PERM_IDENTITY_MANAGE,
    # as_user (3LO): binding a consent into the vault or revoking one is the
    # member-grantable identity.grant permission; reading one's OWN grants
    # (the router scopes every query to the caller) is plain member
    ("POST", "/api/identity/oauth/complete"): PERM_IDENTITY_GRANT,
    ("GET", "/api/identity/grants"): MEMBER,
    ("GET", "/api/identity/grants/{connection}/status"): MEMBER,
    ("DELETE", "/api/identity/grants/{connection}"): PERM_IDENTITY_GRANT,
    # the gateway's Consent Portal is workspace infrastructure
    ("GET", "/api/identity/consent-portal"): MEMBER,
    # gateway-wide singleton whose create passes an operator-named IAM role to
    # AgentCore: an administrator decision, not member-grantable
    ("POST", "/api/identity/consent-portal"): ADMIN,
    ("DELETE", "/api/identity/consent-portal"): ADMIN,
    # ---- tools + demos: /tools/call can mutate external systems through a
    # gateway target, and the demos open billable cloud sessions ----
    ("GET", "/api/tools"): MEMBER,
    ("POST", "/api/tools/call"): PERM_AGENT_DEPLOY,
    ("POST", "/api/demos/code-interpreter"): PERM_AGENT_DEPLOY,
    ("GET", "/api/demos/browser/options"): MEMBER,
    ("POST", "/api/demos/browser"): PERM_AGENT_DEPLOY,  # takes a caller-supplied URL
    ("DELETE", "/api/demos/browser/{session_id}"): PERM_AGENT_DEPLOY,
    # ---- governance (Gateway lifecycle, rate limits, target sync; Cedar Policy
    # does not exist in the CN build) ----
    ("GET", "/api/governance/gateways"): MEMBER,
    ("GET", "/api/governance/gateways/{gateway_id}"): MEMBER,
    # adopting a gateway of the account into the environment (and releasing it) decides
    # what every member may then list, limit and give to an agent: an administrator's
    ("POST", "/api/governance/gateways/{gateway_id}/manage"): ADMIN,
    ("DELETE", "/api/governance/gateways/{gateway_id}/manage"): ADMIN,
    ("GET", "/api/governance/gateways/{gateway_id}/rate-limits"): MEMBER,
    ("POST", "/api/governance/gateways/{gateway_id}/rate-limits"): PERM_IDENTITY_MANAGE,
    (
        "PUT",
        "/api/governance/gateways/{gateway_id}/rate-limits/{rate_limit_id}",
    ): PERM_IDENTITY_MANAGE,
    (
        "DELETE",
        "/api/governance/gateways/{gateway_id}/rate-limits/{rate_limit_id}",
    ): PERM_IDENTITY_MANAGE,
    (
        "POST",
        "/api/governance/gateways/{gateway_id}/targets/{target_id}/synchronize",
    ): PERM_IDENTITY_MANAGE,
    # ---- CN evaluation / optimization: runs invoke agents and start judge jobs ----
    ("GET", "/api/eval/datasets"): EVALUATION_READ,
    ("POST", "/api/eval/datasets"): PERM_EVAL_RUN,
    ("POST", "/api/eval/datasets/upload"): PERM_EVAL_RUN,
    ("GET", "/api/eval/datasets/cloud"): EVALUATION_READ,
    ("GET", "/api/eval/datasets/cloud/{cloud_id}"): EVALUATION_READ,
    ("DELETE", "/api/eval/datasets/cloud/{cloud_id}"): PERM_EVAL_RUN,
    ("POST", "/api/eval/datasets/cloud/{cloud_id}/publish-version"): PERM_EVAL_RUN,
    ("DELETE", "/api/eval/datasets/cloud/{cloud_id}/versions/{version}"): PERM_EVAL_RUN,
    ("PUT", "/api/eval/datasets/{dataset_id}"): PERM_EVAL_RUN,
    ("DELETE", "/api/eval/datasets/{dataset_id}"): PERM_EVAL_RUN,
    ("POST", "/api/eval/datasets/{dataset_id}/sync-to-aws"): PERM_EVAL_RUN,
    ("POST", "/api/eval/datasets/{dataset_id}/publish-version"): PERM_EVAL_RUN,
    # console V2 data processing: observed sessions → local datasets (reads + ledger writes)
    ("POST", "/api/eval/datasets/from-sessions"): PERM_EVAL_RUN,
    ("GET", "/api/eval/pipelines"): EVALUATION_READ,
    ("POST", "/api/eval/pipelines"): PERM_EVAL_RUN,
    ("GET", "/api/eval/pipelines/{pipeline_id}"): EVALUATION_READ,
    ("PUT", "/api/eval/pipelines/{pipeline_id}"): PERM_EVAL_RUN,
    ("DELETE", "/api/eval/pipelines/{pipeline_id}"): PERM_EVAL_RUN,
    ("POST", "/api/eval/pipelines/{pipeline_id}/run"): PERM_EVAL_RUN,
    ("GET", "/api/eval/agents/{agent_id}/log-streams"): EVALUATION_READ,
    ("GET", "/api/eval/log-sessions"): EVALUATION_READ,
    # the log-source pickers list the ACCOUNT's log groups and every service name in its
    # spans — other environments' among them; a log source is an administrator's to
    # evaluate (`run.log_source_admin_only`), and so are its pickers
    ("GET", "/api/eval/log-groups"): ADMIN,
    ("GET", "/api/eval/log-services"): ADMIN,
    ("GET", "/api/eval/evaluators"): EVALUATION_READ,
    ("POST", "/api/eval/evaluators"): PERM_EVAL_RUN,
    ("GET", "/api/eval/evaluators/{evaluator_id}"): EVALUATION_READ,
    ("PUT", "/api/eval/evaluators/{evaluator_id}"): PERM_EVAL_RUN,
    ("DELETE", "/api/eval/evaluators/{evaluator_id}"): PERM_EVAL_RUN,
    ("GET", "/api/eval/queue"): EVALUATION_READ,
    ("GET", "/api/eval/runs"): EVALUATION_READ,
    # what the caller is told before starting a replay (it is sent as them): a read
    ("GET", "/api/eval/replay-identity"): EVALUATION_READ,
    ("POST", "/api/eval/runs"): PERM_EVAL_RUN,
    # agent scorecards + two-run compare: ledger reads (compare adds the two runs'
    # results reads, as `/results` does) — upstream #289
    ("GET", "/api/eval/scorecard"): EVALUATION_READ,
    ("GET", "/api/eval/runs/compare"): EVALUATION_READ,
    ("GET", "/api/eval/runs/{run_id}"): EVALUATION_READ,
    ("GET", "/api/eval/runs/{run_id}/results"): EVALUATION_READ,
    ("POST", "/api/eval/runs/{run_id}/stop"): PERM_EVAL_RUN,
    ("POST", "/api/eval/runs/{run_id}/recheck"): PERM_EVAL_RUN,
    # starts a new run of the same scope — the same grant as POST /runs (upstream #289)
    ("POST", "/api/eval/runs/{run_id}/rerun"): PERM_EVAL_RUN,
    ("GET", "/api/eval/runs/{run_id}/recommendation-inputs"): EVALUATION_READ,
    ("GET", "/api/eval/runs/{run_id}/recommendations"): EVALUATION_READ,
    # starts a recommendation job (judge / reflection calls) — same revocable grant as a run
    ("POST", "/api/eval/runs/{run_id}/recommendations"): PERM_EVAL_RUN,
    # re-publishes the agent (a new version) — the same grant as a redeploy
    ("POST", "/api/eval/runs/{run_id}/recommendations/{rec_id}/accept"): PERM_AGENT_DEPLOY,
    ("POST", "/api/eval/runs/{run_id}/recommendations/{rec_id}/revise"): PERM_AGENT_DEPLOY,
    ("DELETE", "/api/eval/runs/{run_id}"): PERM_EVAL_RUN,
    # online evaluation configs: create/resume start judge calls on live traffic, the
    # same cost class as starting a run; list/detail/results are reads
    ("GET", "/api/eval/online"): EVALUATION_READ,
    # Online evaluation samples an agent's traffic — everybody's conversations — so
    # starting one is an administrator's (a member's evaluation
    # covers the conversations that member opened). Creating, editing, resuming and running
    # a report are ADMIN; pausing or deleting a configuration one created stays with its
    # creator (the handler's creator-or-admin check), since it only ever reads less.
    ("POST", "/api/eval/online"): ADMIN,
    ("GET", "/api/eval/online/{config_id}"): EVALUATION_READ,
    ("PATCH", "/api/eval/online/{config_id}"): ADMIN,
    ("POST", "/api/eval/online/{config_id}/pause"): PERM_EVAL_RUN,
    ("POST", "/api/eval/online/{config_id}/resume"): ADMIN,
    ("DELETE", "/api/eval/online/{config_id}"): PERM_EVAL_RUN,
    ("GET", "/api/eval/online/{config_id}/results"): EVALUATION_READ,
    ("GET", "/api/eval/online/{config_id}/reports"): EVALUATION_READ,
    ("POST", "/api/eval/online/{config_id}/reports"): ADMIN,
    ("GET", "/api/eval/online/{config_id}/reports/{batch_id}"): EVALUATION_READ,
    # the recommendation providers a picker may offer (no AWS call)
    ("GET", "/api/eval/recommendation-providers"): EVALUATION_READ,
    # canaries provision real AgentCore runtime versions + endpoints
    ("GET", "/api/runtime-canaries"): MEMBER,
    ("POST", "/api/runtime-canaries"): PERM_AGENT_DEPLOY,
    ("GET", "/api/runtime-canaries/{canary_id}"): MEMBER,
    ("POST", "/api/runtime-canaries/{canary_id}/action"): PERM_AGENT_DEPLOY,
    # ---- end CN evaluation / optimization ----
    # ---- self-hosted Policy, Global model (/api/policy-engines, mounted only with the
    # `policy` feature; contract docs/cn/interfaces/policy-engines.md). Engine / policy writes
    # are member-grantable (perm:policy.manage); a gateway attachment changes the gateway's
    # governance posture and is an administrator's. ----
    ("GET", "/api/policy-engines"): MEMBER,
    ("POST", "/api/policy-engines"): PERM_POLICY_MANAGE,
    ("GET", "/api/policy-engines/{engine_id}"): MEMBER,
    ("PUT", "/api/policy-engines/{engine_id}"): PERM_POLICY_MANAGE,
    ("DELETE", "/api/policy-engines/{engine_id}"): PERM_POLICY_MANAGE,
    ("GET", "/api/policy-engines/{engine_id}/status"): MEMBER,
    ("GET", "/api/policy-engines/{engine_id}/entities"): MEMBER,
    ("GET", "/api/policy-engines/{engine_id}/changes"): MEMBER,
    # who called which tool and what the engine answered: other people's activity
    ("GET", "/api/policy-engines/{engine_id}/decisions"): PERM_POLICY_MANAGE,
    ("POST", "/api/policy-engines/{engine_id}/validate"): MEMBER,  # pure evaluation
    ("POST", "/api/policy-engines/{engine_id}/format"): MEMBER,
    # dry-run; `record: true` additionally requires perm:policy.manage in the handler
    ("POST", "/api/policy-engines/{engine_id}/simulate"): MEMBER,
    ("GET", "/api/policy-engines/{engine_id}/policies"): MEMBER,
    ("POST", "/api/policy-engines/{engine_id}/policies"): PERM_POLICY_MANAGE,
    ("GET", "/api/policy-engines/{engine_id}/policies/{policy_id}"): MEMBER,
    ("GET", "/api/policy-engines/{engine_id}/policies/{policy_id}/versions"): MEMBER,
    ("PUT", "/api/policy-engines/{engine_id}/policies/{policy_id}"): PERM_POLICY_MANAGE,
    ("POST", "/api/policy-engines/{engine_id}/policies/{policy_id}/publish"): PERM_POLICY_MANAGE,
    ("PUT", "/api/policy-engines/{engine_id}/policies/{policy_id}/enforcement-mode"):
        PERM_POLICY_MANAGE,
    ("POST", "/api/policy-engines/{engine_id}/policies/{policy_id}/retire"): PERM_POLICY_MANAGE,
    ("DELETE", "/api/policy-engines/{engine_id}/policies/{policy_id}"): PERM_POLICY_MANAGE,
    # Gateway.policyEngineConfiguration: which engine decides a gateway's calls, in which mode
    ("GET", "/api/governance/gateways/{gateway_id}/policy-engine"): MEMBER,
    ("PUT", "/api/governance/gateways/{gateway_id}/policy-engine"): ADMIN,
    ("DELETE", "/api/governance/gateways/{gateway_id}/policy-engine"): ADMIN,
    # ---- end self-hosted Policy ----
    # ---- read-only consoles ----
    ("GET", "/api/overview"): MEMBER,
    ("GET", "/api/overview/online-quality"): MEMBER,
    ("GET", "/api/capabilities"): MEMBER,
    # ---- hub-global notices: members read published snapshots only ----
    ("GET", "/api/announcements"): MEMBER,
    ("GET", "/api/announcements/manage"): ADMIN,
    ("GET", "/api/announcements/{announcement_id}"): ADMIN,
    ("POST", "/api/announcements"): ADMIN,
    ("PUT", "/api/announcements/{announcement_id}"): ADMIN,
    ("POST", "/api/announcements/{announcement_id}/publish"): ADMIN,
    ("POST", "/api/announcements/{announcement_id}/unpublish"): ADMIN,
    ("DELETE", "/api/announcements/{announcement_id}"): ADMIN,
    # ---- hub-global videos: only published snapshots reach members ----
    ("GET", "/api/videos"): MEMBER,
    ("GET", "/api/videos/manage"): ADMIN,
    ("GET", "/api/videos/manage/{video_id}"): ADMIN,
    ("POST", "/api/videos/manage"): ADMIN,
    ("PUT", "/api/videos/manage/{video_id}"): ADMIN,
    ("POST", "/api/videos/manage/{video_id}/publish"): ADMIN,
    ("POST", "/api/videos/manage/{video_id}/unpublish"): ADMIN,
    ("DELETE", "/api/videos/manage/{video_id}"): ADMIN,
    ("GET", "/api/memory/overview"): MEMORY_READ,
    ("GET", "/api/memory/actors"): MEMORY_READ,
    ("GET", "/api/memory/events"): MEMORY_READ,
    ("GET", "/api/memory/extraction-jobs"): MEMORY_READ,
    ("GET", "/api/memory/namespaces"): MEMORY_READ,
    ("GET", "/api/memory/records"): MEMORY_READ,
    ("POST", "/api/memory/records/search"): MEMORY_READ,  # a search, not a mutation
    # irreversible. It asks for what READING the page asks for — the handler
    # decides whose record it is (an administrator any, a member their own memory), so a
    # member removes what an agent learnt about them without holding `memory.manage`
    ("DELETE", "/api/memory/records/{record_id}"): MEMORY_READ,
    ("GET", "/api/memory/sessions"): MEMORY_READ,
    ("GET", "/api/memory/resources"): MEMORY_READ,
    # creates a memory store (self-hosted), registered as managed
    ("POST", "/api/memory/resources"): PERM_MEMORY_MANAGE,
    ("GET", "/api/memory/resources/{memory_id}"): MEMORY_READ,  # managed memories only
    # description / event expiry; managed memories only
    ("PUT", "/api/memory/resources/{memory_id}"): PERM_MEMORY_MANAGE,
    # irreversible (every event and record goes); managed memories only
    ("DELETE", "/api/memory/resources/{memory_id}"): PERM_MEMORY_MANAGE,
    # brings a memory the platform did not create under workspace management
    ("POST", "/api/memory/resources/{memory_id}/adopt"): ADMIN,
    ("GET", "/api/observability/dashboard"): OBSERVABILITY_READ,
    ("GET", "/api/observability/sessions"): OBSERVABILITY_READ,
    ("GET", "/api/observability/sessions/{session_id}"): OBSERVABILITY_READ,
    ("GET", "/api/observability/sessions/{session_id}/transcript"): OBSERVABILITY_READ,
    # a read; POST for the per-session start times (upstream #287) — the handler adds
    # the chat-session ownership rule like the transcript route
    ("POST", "/api/observability/session-previews"): OBSERVABILITY_READ,
    ("POST", "/api/observability/sessions/{session_id}/evaluate"): PERM_EVAL_RUN,  # SCORE NOW
    ("GET", "/api/observability/traces"): OBSERVABILITY_READ,
    ("GET", "/api/observability/traces/{trace_id}"): OBSERVABILITY_READ,
    # Chat Inspector trace rail: the caller's OWN conversation (the handler's ownership rule,
    # both visibility modes), on the Chat page every member has — no permission asked
    ("GET", "/api/traces/{session_id}"): MEMBER,
    # ---- console account management ----
    ("GET", "/api/users"): ADMIN,
    ("GET", "/api/users/stats"): ADMIN,
    # the account's groups at the identity provider (read from its directory, nothing kept)
    ("GET", "/api/users/{user_id}/groups"): ADMIN,
    ("PATCH", "/api/users/{user_id}"): ADMIN,
    ("DELETE", "/api/users/{user_id}"): ADMIN,
    # applications for an account, made at the identity provider and decided here
    ("GET", "/api/users/applications"): ADMIN,
    ("POST", "/api/users/applications/{application_id}/approve"): ADMIN,
    ("POST", "/api/users/applications/{application_id}/reject"): ADMIN,
    ("POST", "/api/users/applications/reject"): ADMIN,
    # ---- workspace administration (hub-global, see WORKSPACE_EXEMPT) ----
    ("GET", "/api/workspaces"): MEMBER,  # returns only the caller's workspaces
    ("POST", "/api/workspaces"): ADMIN,
    # The hub's own account/role, for a spoke stack's parameters.
    ("GET", "/api/workspaces/hub-identity"): ADMIN,
    # Probes an AssumeRole before anything is recorded; writes nothing.
    ("POST", "/api/workspaces/preflight"): ADMIN,
    ("PATCH", "/api/workspaces/{workspace_id}"): ADMIN,
    ("DELETE", "/api/workspaces/{workspace_id}"): ADMIN,
    ("POST", "/api/workspaces/{workspace_id}/purge"): ADMIN,
    ("POST", "/api/workspaces/{workspace_id}/bootstrap"): ADMIN,
    ("GET", "/api/workspaces/{workspace_id}/bootstrap"): ADMIN,
    ("GET", "/api/workspaces/{workspace_id}/grants"): ADMIN,
    # Bulk grant/revoke from the workspace's side (per-user replacement stays on
    # PATCH /api/users/{id}); both write only `user_workspaces`.
    ("PUT", "/api/workspaces/{workspace_id}/grants"): ADMIN,
    # Shared vs isolated member resource visibility (services/visibility.py).
    ("GET", "/api/workspaces/{workspace_id}/settings/visibility"): ADMIN,
    ("PUT", "/api/workspaces/{workspace_id}/settings/visibility"): ADMIN,
    # ---- model registry: the journal and the per-workspace flag matrix are hub-global and
    # an administrator's; there is no member-grantable `models.manage` permission. ----
    # Model providers are OWNER-BOUND resources —
    # every signed-in member may register their own (`scope: personal`) and read / change /
    # delete it, its models, key and probes; the handler adds the visibility 404 and the
    # creator-or-admin 403 (`model_registry.require_provider_mutable`), and only an
    # administrator may set `scope: workspace` (share) or touch another member's row. The
    # journal and the per-workspace flag matrix stay an administrator's.
    ("GET", "/api/settings/model-providers"): MEMBER,
    ("POST", "/api/settings/model-providers"): PERM_IDENTITY_MANAGE,
    ("GET", "/api/settings/model-providers/changes"): ADMIN,
    ("PUT", "/api/settings/model-providers/workspaces/{workspace_id}/models"): ADMIN,
    ("GET", "/api/settings/model-providers/{provider_id}"): MEMBER,
    ("PUT", "/api/settings/model-providers/{provider_id}"): PERM_IDENTITY_MANAGE,
    ("DELETE", "/api/settings/model-providers/{provider_id}"): PERM_IDENTITY_MANAGE,
    ("POST", "/api/settings/model-providers/{provider_id}/credential"): PERM_IDENTITY_MANAGE,
    ("POST", "/api/settings/model-providers/{provider_id}/probe"): PERM_IDENTITY_MANAGE,
    ("POST", "/api/settings/model-providers/{provider_id}/models"): PERM_IDENTITY_MANAGE,
    ("PUT", "/api/settings/model-providers/{provider_id}/models/{model_ref}"): PERM_IDENTITY_MANAGE,
    (
        "DELETE",
        "/api/settings/model-providers/{provider_id}/models/{model_ref}",
    ): PERM_IDENTITY_MANAGE,
    (
        "POST",
        "/api/settings/model-providers/{provider_id}/models/{model_ref}/probe",
    ): PERM_IDENTITY_MANAGE,
    # ---- model roles (services/model_roles.py): hub-global.
    # The effective model per role is every picker's pre-selection (any signed-in role);
    # an override changes a platform default for every workspace and member at once. ----
    ("GET", "/api/model-defaults"): MEMBER,
    ("PUT", "/api/settings/model-roles/{role}"): ADMIN,
    ("DELETE", "/api/settings/model-roles/{role}"): ADMIN,
}

# Hub-global route prefixes: nothing under them operates inside a workspace.
HUB_GLOBAL_PREFIXES = (
    "/api/auth", "/api/users", "/api/workspaces", "/api/announcements", "/api/videos",
    "/api/settings",  # the model registry is hub-global (per-workspace flags are rows)
    "/api/model-defaults",  # the model roles are one hub-global ledger table
    # the data pages: COA's own data domains, not a Launchpad workspace, decide what a
    # person sees there (docs/cn/interfaces/deploy.md §11.0)
    "/api/coa",
    # … and a data domain's grant by login name, which the data service decides
    "/api/data-grants",
)


def is_hub_global(path_format: str) -> bool:
    """Whether a path sits under a hub-global prefix.

    Matched on path segments, not raw string prefixes: a bare `startswith` would
    also swallow a future `/api/userspace` and silently exempt it from the
    workspace boundary, which is the one direction that fails open.
    """
    return any(
        path_format == prefix or path_format.startswith(f"{prefix}/")
        for prefix in HUB_GLOBAL_PREFIXES
    )

# The routes that are NOT workspace-scoped. Listed rather than derived so the
# posture is auditable entry by entry; `tests/test_route_policy.py` asserts the
# set against the rule "PUBLIC (no identity to resolve a workspace for) or
# hub-global prefix" in both directions, so it can neither rot nor grow quietly.
WORKSPACE_EXEMPT: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/health"),
        ("GET", "/api/docs"),
        ("GET", "/api/openapi.json"),
        ("GET", "/api/auth/status"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/logout"),
        ("GET", "/api/auth/oidc/login"),
        ("GET", "/api/auth/oidc/callback"),
        ("POST", "/api/auth/oidc/backchannel-logout"),
        ("GET", "/api/auth/oidc/apply"),
        # a credential names its environment in the request body; the handler checks the
        # account's grant to it (`api_access.require_workspace_access`)
        ("GET", "/api/auth/api-credentials"),
        ("POST", "/api/auth/api-credentials"),
        ("POST", "/api/auth/api-credentials/collect"),
        ("DELETE", "/api/auth/api-credentials"),
        ("DELETE", "/api/auth/api-credentials/{credential_id}"),
        ("GET", "/api/auth/pairings/{user_code}"),
        ("POST", "/api/auth/pairings/{user_code}/approve"),
        ("POST", "/api/auth/pairings/{user_code}/deny"),
        ("GET", "/api/auth/channel-bindings/{code}"),
        ("POST", "/api/auth/channel-bindings/{code}/approve"),
        ("POST", "/api/auth/channel-bindings/{code}/deny"),
        ("GET", "/api/auth/channel-bindings/{code}/number"),
        ("GET", "/api/coa/authorize"),
        ("POST", "/api/data-grants/{namespace_id}/by-login"),
        ("GET", "/api/announcements"),
        ("GET", "/api/announcements/manage"),
        ("GET", "/api/announcements/{announcement_id}"),
        ("POST", "/api/announcements"),
        ("PUT", "/api/announcements/{announcement_id}"),
        ("POST", "/api/announcements/{announcement_id}/publish"),
        ("POST", "/api/announcements/{announcement_id}/unpublish"),
        ("DELETE", "/api/announcements/{announcement_id}"),
        ("GET", "/api/videos"),
        ("GET", "/api/videos/manage"),
        ("GET", "/api/videos/manage/{video_id}"),
        ("POST", "/api/videos/manage"),
        ("PUT", "/api/videos/manage/{video_id}"),
        ("POST", "/api/videos/manage/{video_id}/publish"),
        ("POST", "/api/videos/manage/{video_id}/unpublish"),
        ("DELETE", "/api/videos/manage/{video_id}"),
        ("GET", "/api/users"),
        ("GET", "/api/users/stats"),
        ("GET", "/api/users/{user_id}/groups"),
        ("PATCH", "/api/users/{user_id}"),
        ("DELETE", "/api/users/{user_id}"),
        ("GET", "/api/users/applications"),
        ("POST", "/api/users/applications/{application_id}/approve"),
        ("POST", "/api/users/applications/{application_id}/reject"),
        ("POST", "/api/users/applications/reject"),
        ("GET", "/api/workspaces"),
        ("POST", "/api/workspaces"),
        ("GET", "/api/workspaces/hub-identity"),
        # Tests credentials for a workspace that does not exist yet, so there is
        # no workspace to resolve — the candidate comes from the body.
        ("POST", "/api/workspaces/preflight"),
        ("PATCH", "/api/workspaces/{workspace_id}"),
        ("DELETE", "/api/workspaces/{workspace_id}"),
        # Deletes the target's own scoped rows; the target is the path parameter,
        # and the caller's own selection is irrelevant to it.
        ("POST", "/api/workspaces/{workspace_id}/purge"),
        # Operates ON a workspace that is not usable yet; the target is the path
        # parameter, not the caller's X-Workspace header.
        ("POST", "/api/workspaces/{workspace_id}/bootstrap"),
        ("GET", "/api/workspaces/{workspace_id}/bootstrap"),
        ("GET", "/api/workspaces/{workspace_id}/grants"),
        ("PUT", "/api/workspaces/{workspace_id}/grants"),
        # The target is the path parameter, like grants.
        ("GET", "/api/workspaces/{workspace_id}/settings/visibility"),
        ("PUT", "/api/workspaces/{workspace_id}/settings/visibility"),
        # the model registry is one hub-global table; the per-workspace enable flags
        # name their workspace in the path, never through the caller's selection.
        ("GET", "/api/settings/model-providers"),
        ("POST", "/api/settings/model-providers"),
        ("GET", "/api/settings/model-providers/changes"),
        ("PUT", "/api/settings/model-providers/workspaces/{workspace_id}/models"),
        ("GET", "/api/settings/model-providers/{provider_id}"),
        ("PUT", "/api/settings/model-providers/{provider_id}"),
        ("DELETE", "/api/settings/model-providers/{provider_id}"),
        ("POST", "/api/settings/model-providers/{provider_id}/credential"),
        ("POST", "/api/settings/model-providers/{provider_id}/probe"),
        ("POST", "/api/settings/model-providers/{provider_id}/models"),
        ("PUT", "/api/settings/model-providers/{provider_id}/models/{model_ref}"),
        ("DELETE", "/api/settings/model-providers/{provider_id}/models/{model_ref}"),
        ("POST", "/api/settings/model-providers/{provider_id}/models/{model_ref}/probe"),
        # model roles — one hub-global ledger table, no workspace to resolve
        ("GET", "/api/model-defaults"),
        ("PUT", "/api/settings/model-roles/{role}"),
        ("DELETE", "/api/settings/model-roles/{role}"),
    }
)

# Prefixes whose rows follow the general rule of the module docstring rather than a
# decision made route by route. Nothing reads this list: it marks what to
# re-examine if per-user data partitioning tightens the posture.
UNREVIEWED_PREFIXES = (
    "/api/observability/",
)


def required_role(method: str, path_format: str) -> str | None:
    """The role a route demands, or None when it is not in the table."""
    # Starlette answers HEAD from the GET handler; authorize it the same way.
    lookup = "GET" if method == "HEAD" else method
    return ROUTE_POLICY.get((lookup, path_format))


def is_workspace_scoped(method: str, path_format: str) -> bool:
    """Whether this route operates inside one workspace environment."""
    lookup = "GET" if method == "HEAD" else method
    return (lookup, path_format) not in WORKSPACE_EXEMPT


def enforce_route_policy(request: Request) -> None:
    """App-level dependency enforcing ROUTE_POLICY.

    A dependency rather than middleware because `scope["route"]` is only set once
    the router has matched, so this sees the exact `path_format` instead of
    re-implementing path matching.
    """
    # This is the only route-level guard, so the /api test keys on
    # the MATCHED route's path format (what the table is keyed on). The raw `url.path`
    # carries any ASGI `root_path` that routing strips, which would skip enforcement for
    # every route. `app_path` (url.path minus root_path) is the fallback when no route is set.
    route: Any = request.scope.get("route")
    path_format = getattr(route, "path_format", None) or app_path(request)
    if path_format != API_PREFIX and not path_format.startswith(f"{API_PREFIX}/"):
        return  # /v1 carries its own credential; static and redirects are open
    if request.method == "OPTIONS":
        return  # CORS preflight never reaches a handler
    role = required_role(request.method, path_format)
    if role is None:
        # Default-deny: refuse rather than serve an unclassified route.
        raise AppError(
            "auth.route_unclassified",
            f"{request.method} {path_format} is missing from ROUTE_POLICY "
            "(app/core/route_policy.py) — classify it before serving it.",
            status_code=500,
        )
    if role == ADMIN:
        require_admin(request)
    elif role.startswith(_PERM_PREFIX):
        keys = permission_keys(role)
        if len(keys) == 1:
            require_permission(request, keys[0])
        else:
            identity = require_identity(request)
            if not any(identity.can(key) for key in keys):
                raise AppError(
                    "auth.permission_required",
                    "This action requires one of the permissions "
                    + ", ".join(f"'{key}'" for key in keys),
                    {"permission": keys[0], "any_of": list(keys)},
                    status_code=403,
                )
    if is_workspace_scoped(request.method, path_format):
        # Resolved here rather than per handler: enforcement must not depend on a
        # router remembering to declare the dependency. Handlers read the result
        # back through `require_workspace`.
        resolve_workspace(request)
