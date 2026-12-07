# Interface: policy backend (implemented by `CedarEngine` on cedarpy)

This file is the contract of the hub's side of the policy module: the `PolicyEngine`
Protocol, the Cedar schema operators write against, the store (ledger and S3), the
compiled-set cache, what a deploy renders, the decision audit and the operation of the
gateway interceptor. The model itself (engines, policies, gateway attachments and their
routes) is in [policy-engines.md](policy-engines.md). The wire contracts between the hub,
the interceptor and the engine are in
[policy-principal-contracts.md](policy-principal-contracts.md).

Policies decide **Gateway tool calls**, per `tools/call` and for `tools/list` visibility,
at the gateway. The hub does not gate an invoke, does not narrow an agent's tools at deploy
time and renders no guard into a runtime.

**Implemented** by `backend/app/services/policy_cedar.py::CedarEngine` on
**`cedarpy==4.12.1`** (Apache-2.0; embeds Cedar 4.12; pinned in `backend/pyproject.toml`),
registered in `app/main.py::create_app` when `"policy"` is in `Settings.features`. Storage:
the SQLite tables of `app/models/policy.py` plus an immutable S3 copy of every published
version under the artifacts bucket prefix `policy/`.

## Where it lives

| piece | module |
|---|---|
| Protocol and slot (`set_backend` / `backend_or_none` / `get_backend` → 503 `feature.unavailable {"feature":"policy"}`) and the shared types (`AuthzRequest`, `AuthzDecision`, `EntityRef`, `ValidationReport`) | `backend/app/services/policy_backend.py` |
| cedarpy engine and the compiled-set cache, one set per policy engine | `backend/app/services/policy_cedar.py` |
| ledger CRUD, versions, publish (S3 copy), journal, decision rows | `backend/app/services/policy_store.py` |
| policy engines, gateway attachments, capability and overview helpers | `backend/app/services/policy_engines.py` |
| Cedar entities, `Principal`, request contexts | `backend/app/services/policy_entities.py` |
| the evaluator the simulator uses, and the gateway bundle writer | `backend/app/services/policy_bundle.py` |
| what a deploy renders, the gateway denial frame | `backend/app/services/policy_enforcement.py` |
| schema and baseline templates (data files) | `backend/app/policy/` |
| request and response shapes | `backend/app/schemas/policy.py` |
| HTTP surface | `backend/app/routers/policy_engines.py` (`/api/policy-engines`, `/api/governance/gateways/{gid}/policy-engine`) |
| tests | `backend/tests/test_policy_engine.py`, `test_policy_store.py`, `test_policies_api.py`, `test_policy_engines_api.py`, `test_policies_contract.py` (+ `tests/policy_fakes.py`: `FakeEngine`, `FakeS3`) |

## `PolicyEngine` Protocol (`app/services/policy_backend.py`)

```python
class PolicyEngine(Protocol):
    """Cedar evaluation only. The store (ledger + S3), enforcement and audit are plain
    modules; this is the one seam a test replaces with a FakeEngine."""

    def validate(self, statement: str, schema: str) -> ValidationReport:
        """Parse + schema-validate one statement set → {ok, errors[{line,col,msg}], warnings[]}."""

    def format(self, statement: str) -> str:
        """Canonical Cedar formatting (editor FORMAT button). Raises ValueError on a
        statement that does not parse."""

    def compile(self, statement: str) -> Any:
        """Parse once into an opaque handle authorize / authorize_batch accept in place of
        `policies`. Raises ValueError on a parse error."""

    def authorize(self, request: AuthzRequest, policies: Any, entities: list[dict]) -> AuthzDecision:
        """One decision: {decision: allow|deny|no_decision, reasons[policy_ids], errors[]}."""

    def authorize_batch(self, requests: list[AuthzRequest], policies: Any, entities: list[dict]) -> list[AuthzDecision]:
        """Simulator matrix — N decisions, same order as requests."""

    def policy_ids(self, statement: str) -> list[str]:
        """Stable ids for each policy in a statement set (`@id("…")` annotation if present,
        else `policy<n>`). Raises ValueError on a parse error."""
```

cedarpy re-parses policy text on every call (about 0.9 ms for 50 policies as text against
0.1 ms with a parsed `PolicySet` handle), so the cache keeps handles from `compile()` and
the hot path never passes text. `CedarEngine` also offers a non-Protocol
`annotate(statement, stamp)` that re-renders the statement with `@id("<stamp>")` (one
policy) or `@id("<stamp>#<k>")` (several) on every policy, replacing author-supplied ids.
`policy_cedar.annotate()` uses it when present and leaves the text alone for a `FakeEngine`.

Decision values: `allow` | `deny` | `no_decision`. **`no_decision` is an engine failure,
never a permit.** A parse error, an entity attribute the schema does not declare, a missing
required context attribute or an undeclared principal type all yield it, with the engine's
message in `errors`. Callers fail closed on it (the simulator's outcome is `NO_DECISION`).

`reasons` are the determining policies as the hub's ids: the compiled set stamps every
policy `@id("<policy_id>:v<n>[#k]")`, and cedarpy's `id_annotations_by_reason` maps its
positional `policy<n>` back to those stamps. Unannotated text (the validation of an unsaved
statement) reports `policy<n>`.

## Cedar schema (`backend/app/policy/schema.cedarschema.json`, namespace `Launchpad`)

```text
entity Role;                                   // Role::"admin" | Role::"member"
entity User in [Role]        { username: String, role: String, user_id?: String };
entity System;                                 // System::"hub" — internal callers
entity Workspace;
entity Agent in [Workspace]  { name: String, method: String, owner?: String, system: Bool };
entity Gateway in [Workspace]{ gateway_id: String };
entity Tool in [Gateway, Agent] { name: String, tool: String, target: String };
action call_tool appliesTo { principal: [User, System, Agent], resource: [Tool],
                             context: { channel: String, agent_id: String } };
action list_tool appliesTo { principal: [Agent], resource: [Tool], context: { agent_id: String } };
```

Two deliberate choices:

- **`Tool.name`** is the full `<target>___<tool>` id, so `resource.name like
  "hr-database___*"` mirrors the `LAUNCHPAD_GATEWAY_TOOLS` fnmatch patterns. `tool` and
  `target` are the two halves (`create_payout` and `hr-database`).
- **`call_tool.context.input` is absent from this schema.** cedarpy 4.12.1 is built without
  partial validation and rejects an open record. A rule that reads `context.input` is
  validated and decided by the engine's compiler against the gateway's tool schemas
  instead (policy-engines.md, `validate`), which is where input rules work.

Entity ids operators write in rules: `User::"<username>"`, `Agent::"<agent id>"`,
`Tool::"<target>___<tool>"`, `System::"hub"`. There is no action for invoking an agent: a
statement that names `Launchpad::Action::"invoke"` is 422 `policy.invalid_statement` with
`detail.reason = "invoke_retired"`. `request_context(action, **values)` filters a context
to the declared attributes (an undeclared one would be `no_decision`) and defaults required
strings to `""`.

`AgentSpec.policy_ids` (at most 20) is validated on `POST /api/agents` and on re-publish
against the workspace's policies (422 `policy.unknown_policy {policy_ids[]}`). It selects
nothing: every ACTIVE policy of the engine attached to the gateway decides.

Baseline templates (`backend/app/policy/templates/*.cedar`, served in the `templates` of
`GET /api/policy-engines/{id}/entities`):

- `permit_workspace_agents_call_tools` permits every agent of the workspace
  (`__WORKSPACE_ID__`). It is the agent's stage, Stage A. Publish it first.
- `permit_users_call_tools` permits members, administrators and
  `principal is Launchpad::System`: three permits, the user's stage, Stage BT.
- `permit_agent_declared_tools` takes `__AGENT_ID__` and `__TOOL_PATTERN__`.
- `forbid_tool_for_members` takes `__TOOL_ID__` and has `unless { principal in Role::"admin" }`.

A call passes only when a Stage A permit and a Stage BT permit both apply and no forbid
matches. The compiler adds no permit of its own, so an engine needs both baselines (or
narrower permits) before its gateway is switched to `ENFORCE`. All four templates validate
as shipped, and the console builders emit the first two byte-equal to the files' canonical
form (`tests/test_policy_templates.py` pins this).

What the two tool placeholders take when a template is filled by hand instead of by the
editor:

- `__TOOL_ID__` is one concrete tool, `<target>___<tool>`. A catalog row marked
  `pattern: true` (`<target>___*`, an agent attached the whole target without naming
  tools) is not a tool: as a `Tool` literal it becomes an action the gateway does not
  have, and validation answers ``unrecognized action `AgentCore::Action::"<target>___*"` ``.
  The editor writes such a row as `resource.name like "<target>___*"`, in both templates.
- `__TOOL_PATTERN__`: while policies are installed on the engine
  (`policy_gateway_interceptor`), two forms have an equivalent in the gateway's
  vocabulary: an exact tool name, and `<target>___*` (the whole target). Any other glob
  (`*`, `<target>*`, `<target>___get*`) is left as written, and validation answers the
  warning `a tool pattern has no exact action-group equivalent; edit it` together with
  the compiler's ``attribute `name` on entity type `AgentCore::Gateway` not found``.
- A statement that names a tool or a target validates only against tools the engine's
  gateways list at that moment. A name none of them has is `unrecognized action …`, for
  every template.

## Store (`app/services/policy_store.py`, tables in `app/models/policy.py`)

| table | role |
|---|---|
| `policy_engines` | the engine resource and its install state (policy-engines.md, Ledger) |
| `policies` | identity: `id` `pol_<hex12>`, `workspace_id`, `engine_id`, `name` (unique per engine, `^[A-Za-z][A-Za-z0-9_]{0,47}$`), `description`, `enforcement_mode` `active\|log_only`, `status` `draft\|active\|retired`, `active_version`, `draft_version`, `created_by`, timestamps |
| `policy_versions` | immutable statements: `(policy_id, version)` unique, `statement` (at most 50 000 chars), `schema_digest`, `validation` (the `ValidationReport.as_dict()` at save), `authored_by`, and `published_at` / `published_by` / `s3_key` set once |
| `policy_engine_attachments` | one engine and one mode per gateway |
| `policy_changes` | journal: `policy_engine.create\|update\|delete`, `policy.create\|update\|publish\|retire\|delete\|enforcement_mode`, `gateway.attach\|detach`, `engine.install`, `gateway.bundle`, `bundle.apply` (one row per deploy that stamped an agent), each with `before` / `requested` / `after` / `error` and `status` `succeeded\|failed` |
| `policy_decisions` | audit rows: `source` `gateway\|runtime\|simulate`, `channel`, `principal_{kind,id,label}`, `action`, `resource_{kind,id}`, `agent_id`, `session_id`, `request_id`, `gateway_id`, `engine_id`, `decision` `allow\|deny\|would_deny\|error`, `mode`, `policy_ids`, `policy_versions`, `bundle_version`, `reason`, `latency_ms`. A `gateway` row adds `stage`, `session_psid`, `event_seq`, `store_epoch`, `input_keys`, `token_channel`, `replay_job` and `ingested_at` (the hub's ingest time; `created_at` is the interceptor's decision time, and the view adds `ingest_lag_ms`). |

The tables are in `core.db.WORKSPACE_SCOPED_TABLES`, and `app.models.policy` is in
`MODEL_MODULES`.

Lifecycle (`policy_store`):

- `create_policy` makes a validated draft **v1** (`policy.invalid_statement` 422 with the
  report in `detail`; `policy.name_taken` 409). **A new policy starts
  `enforcement_mode = log_only`.** Its first publish installs it as a shadow: the engine
  records what it would decide and the console shows the would-be denials. The operator
  promotes it with `PUT …/policies/{pid}/enforcement-mode {active}`. Under an `ENFORCE`
  attachment, an installed set whose permits are all `log_only` denies every call, so
  promote the baselines before switching a gateway to `ENFORCE`.
- `update_policy(statement=…)` makes a new **draft** version. An ACTIVE version stays live
  until the draft is published. A description edit creates no version.
- `publish_policy(version=None)` publishes the draft, or re-activates the last published
  version of a retired row. The S3 copy `policy/policies/<policy_id>/v<n>.cedar` is written
  **before** the ledger commits, with `put_object(…, IfNoneMatch="*")`. `PreconditionFailed`
  (the key is already there) is treated as done. Any other S3 error is 502
  `policy.s3_copy_failed` with a `failed` journal row, and the policy stays as it was. A
  workspace without `artifacts_bucket` is 409 `workspace.not_ready`. `policy.no_draft` 409
  when nothing is publishable, `policy.version_not_found` 404. The engine's set is
  installed before the commit (policy-engines.md, Engine install).
- `retire_policy` (`policy.not_active` 409). There is no guard on the last ACTIVE policy.
- `delete_policy` removes a draft or a retired policy with its versions (`policy.active`
  409). The S3 copies stay as the immutable record.

## Compiled-set cache (`app/services/policy_cedar.py`)

`compiled_set(db, engine_id, mode) -> CompiledSet` holds one set per policy engine:
`version_stamp = sha256(sorted (policy_id, active_version))[:32] + "+" + mode`, built
lazily from the ACTIVE rows, each statement stamped `@id("<policy_id>:v<n>")`.
`CompiledSet.subset()` returns the `CompiledSubset` (`text`, parsed `handle`,
`policy_versions`) over the engine's ACTIVE policies and caches it per stamp.

`policy_store` calls `policy_cedar.invalidate(engine_id)` after a publish, a retire, a
delete and an enforcement-mode change. A **30 s TTL** (`STAMP_TTL_SECONDS`) re-stamps from
the ledger with one cheap query, so a second hub process converges. A set that no longer
parses is kept as raw text, and every decision over it is `no_decision` (fail closed,
logged at ERROR). Drafts and pinned versions (`include_drafts` / `policy_version` in the
simulator) compile uncached.

## Decision flow on the hub (`app/services/policy_bundle.py`)

The hub decides for the simulator only. Calls at the gateway are decided by the
interceptor and the engine.

```text
caller ─► Principal (user | agent | system::"hub") + Agent row (+ tool ids)
          ─► effective_subset(db, engine, mode, include_drafts?, pinned?)       cache / ad hoc
          ─► build_entities(principal, agent, tools, gateway)                   per request
          ─► engine.authorize(AuthzRequest, subset.handle, entities)
          ─► Evaluation{outcome ALLOW|DENY|NO_DECISION, determining ["pol_x:v3#0"],
                        determining_policy_ids ["pol_x"], policy_versions {pol_x: 3},
                        mode, source_set active|draft|pinned, latency_ms, reason}
```

`evaluate(...)` makes one decision and `call_tool_request(principal, tool_id, agent_id,
channel)` builds its request. When the engine holds the hub's current set
(`engine_decides`), an ACTIVE-set decision goes to the engine instead of cedarpy, and an
unreachable engine or a set mismatch is reported to the caller, never a permit. A cedarpy
decision whose set holds a Dogwood statement is an evaluation error
(`policy_evaluation_error`): cedarpy never compiles Dogwood text.

## What a deploy renders (`app/services/policy_enforcement.py`)

Every declared Gateway tool pattern reaches the runtime in `LAUNCHPAD_GATEWAY_TOOLS`, and
the execution role always carries `AgentCoreGatewayInvoke`. The one thing policy adds to a
deploy is the **principal carrier**: the module the platform's templates use to put the
turn's signed principal token into the `_meta` of each gateway request.

`stage_policy(ctx, agent, spec) -> DeployPolicy` is computed once per deploy job and
logged. `principal_carrier_for` answers whether the version renders the carrier: the
platform switch is on, the spec declares Gateway tools, the agent is not a system preset,
and the template is one the platform renders. `DeployPolicy = {active, mode, declared[],
carrier, interceptor_decides, reason}`, and its `summary()` is the job-log line.

`mark_applied` records the live version on `Agent.policy_applied = {mode, applied_at,
job_id, carrier?, interceptor_decides?, carrier_read?}` and journals one `bundle.apply`
row. `carrier` is read off the package the live version runs, by every publisher: the
deploy stage and the canary's promote and rollback alike
(`deployer/version_build.stamp_live`). It is never taken from what a job decided.

`AgentInfo.policy_stale` is derived on read and has one meaning: the carrier a deploy
would render now differs from the one the live version renders. Publishing or retiring a
policy never makes an agent stale, because policies apply at call time. `policy_carrier`
(`true | false | null`) shows what the live version renders. An agent whose live version
has no carrier is refused `principal_missing` at an `ENFORCE` gateway until it is
re-published.

System presets (`Agent.system_key`) never render the carrier and are exempt from policy.
An evaluation replay is not exempt: it is decided as the person who started it
(policy-principal-contracts.md, amendment 16).

**The gateway's denial in the stream.** A denial reaches the hub as the agent's tool
result text (`Tool execution failed: Tool Execution Denied: Tool call not allowed due to
policy enforcement [Policy evaluation denied due to pol_a, pol_b]`). `services/invoke.py`
derives a `policy_denied` frame from every `tool_result` frame that carries the signature
(`policy_denials.gateway_denial_from_tool_result`), right after the `tool_result`. The
frame holds `tool`, `reason` (the raw text), `policy_id`, `policy_ids[]`, `policy_name`,
`policy_names{id: name}`, `source: gateway`, and `gateway_id` / `engine_id` of the deciding
gateway. The deciding gateway is the tool's own: the agent's Gateway ToolRef whose `name`
is the tool's target or whose `config.tools` lists the name, else the agent's single
Gateway ToolRef, else the workspace gateway. The sync entrance adds the same objects to
`result.policy_denied`, so `/v1` sees them. The hub writes no decision row for it: the
ingested gateway row is the audit record. A frame a runtime emitted for the same tool
suppresses the derived one.

In the console the deny card lists every named policy. A gateway ALLOW that a `log_only`
policy would have denied carries the interceptor's note `log_only policy would deny` in
`reason`, and `decision_view` adds `log_only_would: true`. The Decisions tab marks those
rows and returns them for `decision=would_deny` beside the real `would_deny` rows. A deny
card opened from a Decisions row names the row's principal, never the viewer.

## Decision audit (`app/services/policy_audit.py`)

`policy_store.record_decision` writes the `policy_decisions` row, the **system of
record**, and then calls `policy_audit.publish_row(row)`, which mirrors the decision to
the CloudWatch Logs group `/launchpad/policy/decisions-<env>` (`naming.resource_name`),
stream `hub-<hostname>-<yyyymmdd>`.

- **It never blocks a request.** `publish_row` enqueues onto a bounded queue
  (`Settings.policy_audit_queue_max`, default 5000). A daemon thread ships batches of at
  most `policy_audit_batch_size` (100) events or every `policy_audit_flush_s` (1.0 s),
  whichever comes first, with `put_log_events` through the decision's workspace context,
  so a spoke workspace ships into its own account's group.
- **It fails soft.** A full queue drops the event (counted, WARN). A failed put is a WARN
  rate-limited to one per code per 60 s. Nothing raises into a decision. The ledger row
  exists either way.
- **It carries no secret.** The event is exactly `policy_audit.EVENT_FIELDS`: principal id
  and label, resource id, decision, policy ids and versions, latency, request id. Prompts,
  tool arguments, keys and bodies never enter a decision row
  (`tests/test_policy_audit.py`).

```json
{"schema": "launchpad.policy.decision/1", "decision_id": "dec_…", "request_id": "…",
 "ts": "2026-10-14T02:30:00+00:00", "env": "t1", "workspace_id": "default",
 "source": "gateway|runtime|simulate", "channel": "chat|v1|system|runtime",
 "principal": {"kind": "user|agent|system", "id": "…", "label": "…"},
 "action": "call_tool|list_tool", "resource": {"kind": "tool", "id": "…"},
 "agent_id": "…", "session_id": "…", "decision": "allow|deny|would_deny|error",
 "mode": "LOG_ONLY|ENFORCE", "policy_ids": ["pol_…"], "policy_versions": {"pol_…": 3},
 "bundle_version": null, "reason": "… (at most 2000 chars)", "latency_ms": 1.25}
```

History is read back as it was written. A stored row may carry a `source`,
a `mode` or a principal kind that nothing writes, and the Decisions page lists it
as stored.

The sink is installed by `app/main.py` with the `policy` feature when
`Settings.policy_audit_enabled` is true. The hermetic suite replaces the client factory
(`tests/conftest.py::hermetic_policy_audit`). `runtime_channel` in the answer of
`GET /api/policy-engines/{id}/decisions` is the channel's state: `unknown` before the
first ship, `ready` once a batch landed (or the bootstrap stage ensured the group in this
process), `missing` when CloudWatch answered `ResourceNotFoundException`, always with
`log_group`.

**Gateway rows.** `policy_audit.GatewayDecisionIngester` polls the interceptor's log group
`/aws/lambda/launchpad-policy-interceptor-<env>` with FilterLogEvents every 20 s and
writes `policy_decisions` rows with `source=gateway`. It re-reads a five-minute overlap, and
decision ids dedupe. A `policy_denied` frame that a runtime's own code put in its stream,
and that is not the gateway's, is recorded with `source=runtime`
(`policy_enforcement.record_runtime_decision`).

**Bootstrap `policy` stage** (hub `services/bootstrap.py::ensure_policy_decisions` and
spoke `workspace_bootstrap._stage_policy`, after `observability`): registers the Cedar
engine in the CLI process, creates the log group (idempotent) and puts the retention
policy from `Settings.log_group_retention_days` (`0` leaves it unbounded), and records
`resources.policy_log_group` (with `policy_log_group_unavailable_reason` on failure). It
degrades on any AWS error: decisions stay in the ledger. The spoke workspace role carries
Sid `PolicyDecisionsLog` (`logs:CreateLogStream`, `logs:PutLogEvents` on
`log-group:/launchpad/policy/decisions*`). `scripts/teardown.py` lists the group as a
`policy-log-group` target.

**Pruning.** Every `Settings.policy_decisions_prune_every` (500; `0` disables) committed
`record_decision` calls also run `prune_decisions`, so retention
(`policy_decisions_keep_days`, 30) does not depend on someone opening the Decisions tab.

## Settings (`core/config.py`)

- `features` includes `policy` by default. `LAUNCHPAD_FEATURES` without it hides the
  router and skips `set_backend`.
- `policy_gateway_interceptor: bool = False` is the platform kill switch: off, rendered
  templates and API responses are the same as without the module.
- `policy_engine_endpoints` and `policy_hub_role_arn` say where the engine's shards
  listen and which role the hub's own gateway calls use. Both are empty by default, and
  no bundle is written while they are.
- `policy_principal_kms_key_id` names the KMS key that signs principal tokens.
- `policy_decisions_keep_days: int = 30` and `policy_decisions_prune_every: int = 500`.
- `policy_audit_enabled: bool = True`, `policy_audit_batch_size: int = 100`,
  `policy_audit_flush_s: float = 1.0`, `policy_audit_queue_max: int = 5000`.

## S3 layout (artifacts bucket, prefix `policy/`)

- `policy/policies/<policy_id>/v<n>.cedar`: published statements.
- `policy/gateway/<gateway_id>/v<n>.json` and the mutable `current.json` pointer: the
  gateway interceptor's bundle.
- `policy/gateway/<gateway_id>/engine-key`: the engine HMAC key.
- `policy/gateway/<gateway_id>/seal-keys/<kid>`: the gateway's seal keys.

Objects are written through `workspace.client("s3")` only. Versioned keys are never
rewritten (`IfNoneMatch="*"`). Nothing reads the ledger from a runtime.

## Gateway interceptor — operations

The decision order is in policy-principal-contracts.md. Everything is inert until
`Settings.policy_gateway_interceptor` is on and the interceptor is attached to a gateway.
The gateway's attachment (engine and mode) then governs it.

| Piece | Where |
|---|---|
| Lambda source (self-contained, zipped as is) | `backend/app/policy/interceptor/` (`handler.handler`, entry `main.handler`) |
| Bundle writer and `current.json` pointer | `policy_bundle.build_gateway_bundle` / `write_gateway_bundle` / `gateway_role_map` |
| Install consistency | `policy_engine_control.install_all` installs under a process-wide lock and rolls back the shards that accepted (`force: true`) when a later shard refuses. The reconcile re-syncs disagreeing shards with `force`. The gateway ingester schedules a reconcile on `temporal_set_mismatch` rows. The interceptor fails closed on set drift in `ENFORCE`. |
| Action ids in the bundle (`governed_actions`, `temporal_referenced_actions`) | entity form `AgentCore::Action::"<tool>"`, the same string as `interceptor.core.action_entity(name)`. The hub converts the compiler's bare names once, in `policy_engine_sync.gateway_actions`, when `engine_state` is written. |
| Create the Lambda, its role, the engine key and the gateway's invoke grant | bootstrap stage `policy-interceptor` (`services/policy_interceptor.py`; only with the kill switch on; degrades with `policy_interceptor_unavailable_reason`) |
| Network | two private subnets of the environment's VPC, given to the host stack by id (`PrivateSubnetIds`), and the host stack's interceptor security group (`infra/ec2/launchpad-cn-ec2.yaml`); the back end reads both from its settings `policy_interceptor_subnet_ids` / `policy_interceptor_security_group_id`, never by tag (`docs/cn/interfaces/deploy.md` §8.12) |
| Attach and detach | `scripts/attach-interceptor.sh`, which runs `backend/scripts/attach_policy_interceptor.py` (dry run by default) and checks the result |
| Decision rows | `policy_audit.GatewayDecisionIngester` (above) |

**Order to enable on a host.** The deployment tool's `up` and `upgrade` run these steps.
By hand:

1. The host stack has the interceptor's security group and names its two subnets (every
   host stack does: outputs `PolicySubnetIds`, `PolicyInterceptorSecurityGroupId`), and the
   host's settings hold both (`deploy.md` §8.12).
2. Set `LAUNCHPAD_POLICY_GATEWAY_INTERCEPTOR=true` in `/etc/launchpad/env`, then run the
   bootstrap. The `policy-interceptor` stage creates the function and never attaches it.
   The resource map gains `policy_interceptor_function_arn`.
3. The engine units on the host read the same engine key object.
4. The gateway must be off `exceptionLevel: DEBUG`
   (`backend/scripts/repair_gateway_exception_level.py`). The attach refuses otherwise.
5. Run `scripts/attach-interceptor.sh`. The attach reads the gateway back and fails if any
   field other than `interceptorConfigurations` changed.
6. Attach an engine in `LOG_ONLY` first, read its Decisions for a day, then switch the
   attachment to `ENFORCE`.

**Break-glass.** Switch the gateway's attachment to `LOG_ONLY` (administrator,
journalled). The interceptor then passes every call and records `would_deny` / `error`
rows. The change is picked up within the bundle TTL (30 s). Detaching the engine makes the
gateway unguarded.

**Removal order.** Detach first, then delete the Lambda and its role. Never the reverse:
the gateway must never point at a missing function.

**Health.** `policy_decisions` rows with `source=gateway` arrive within 60 s. The
interceptor's diagnostics (`launchpad.policy.interceptor`: `bundle_unavailable`,
`respond_failed`, `list_filter_failed`, `list_filter_skipped`, `internal_error`) should be
absent. `list_filter_skipped` means more than 1024 governed actions: `tools/list` stays
unfiltered and calls are still decided. A deny with `reason_code: engine_unavailable`
means the engine is down or over its time budget. `bundle_unavailable` means the Lambda
could not read `policy/gateway/<gw>/current.json` since its cold start.

**Engine key readers.** The artifacts bucket policy (CDK `launchpad-base`, statement
`EngineKeyReadersOnly`) denies `s3:GetObject*` on `policy/gateway/*/engine-key` to every
principal except the interceptor's role and this environment's hub role. It is an explicit
Deny, so the bucket-wide reads (BYOC CodeBuild, workspace source objects) never reach it.

**Known limitations.**

- `decision_id` is `codec.decision_id(jti, jsonrpc id, "final")`. One token reused across
  MCP reconnects with a repeated JSON-RPC id yields the same id, and the ingester keeps
  the first row. The gateway's REQUEST_ID is not added, because a gateway retry may carry
  a new one, and the id exists to dedupe retries.
- The interceptor security group's egress is TCP 443 to the S3 prefix list of the region
  (the host template's `S3PrefixListId` parameter) and the engine's two ports on the host,
  nothing else. The private subnets it runs in are the environment's and usually route to
  the Internet, so this group is what keeps the effective reach at S3 and the engine. No
  endpoint policy narrows which objects: that is the function role's own policy
  (`policy/gateway/*` of the artifacts bucket).

## Tests (hermetic, in `make verify`)

- `test_policy_engine.py`: real cedarpy. Allow, deny and default-deny, a parse error as
  `no_decision`, schema errors, format, `@id` ids, `annotate`, batch equals singles, the
  context filter, entity shapes, and 50 policies × 100 requests under one second.
- `test_policy_store.py`: CRUD, versioning, the S3 copy with `IfNoneMatch` on a `FakeS3`,
  an S3 failure as 502 with a failed journal row, the retire and delete guards, workspace
  isolation, the cache (hit, invalidation, TTL re-stamp), drafts and pinned versions, a
  broken ACTIVE set as `NO_DECISION`, decision rows and pruning.
- `test_policies_api.py`, `test_policy_engines_api.py`, `test_policies_contract.py`: the
  HTTP surface and its pinned key sets.
- `test_policy_audit.py`: the event fields, batching, per-workspace clients, a missing
  group, rate-limited warnings, the bounded queue, the prune cadence.
- `test_policy_templates.py`: every template validates with its placeholders substituted
  and formats round-trip.
- `test_policy_deploy_context.py` and `tests/optimization/test_canary_policy_parity.py`:
  what a deploy and a canary candidate render, the stale flag and the `bundle.apply`
  journal row.
- `tests/policy_principal/`: the token, the interceptor, the bundle and the engine.
