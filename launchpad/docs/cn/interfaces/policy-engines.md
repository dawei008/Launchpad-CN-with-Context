# Interface: policy engines

Contract of the policy module. **The model, the naming, the console entry points and the decision semantics are those of AgentCore Policy:** a policy engine is an independent resource, policies belong to an engine, an engine is attached to one or more gateways, and the interceptor on a gateway decides the tool calls that pass through it. The China partition has no managed Policy service, so the engine is self-hosted (Dogwood, `docs/cn/interfaces/policy-engine.md`).

Owners: backend `routers/policy_engines.py`, `services/policy_engines.py`, `policy_store.py`, `policy_engine_sync.py`, `policy_gateway_publish.py`, `policy_bundle.py`, the interceptor `app/policy/interceptor/`; console `frontend/src/v2/pages/policy/*` (engines, policies, attachments, decisions, audit, simulation; the gateway page under `pages/governance/*` shows the attachment card).

## Model

| AgentCore Policy | This build |
|---|---|
| `PolicyEngine` (name, description), many per account | `policy_engines` row, many per workspace; the Dogwood set key is the engine id |
| `Policy` belongs to one engine (`policyEngineId`), `enforcementMode: ACTIVE \| LOG_ONLY` | `policies.engine_id`; `enforcement_mode: active \| log_only` (lowercase stored states, as every other state in the API) |
| `Gateway.policyEngineConfiguration = {engine arn, mode LOG_ONLY \| ENFORCE}`: one engine per gateway, one engine on many gateways | `policy_engine_attachments(gateway_id PK, engine_id, mode LOG_ONLY \| ENFORCE)`, with the same spelling of the attachment mode |
| Decisions on `tools/call` (+ `tools/list`, `initialize`) through the gateway | the same |
| Principals `AgentCore::OAuthUser` / `AgentCore::IamEntity`, resource `AgentCore::Gateway::"arn"`, action `AgentCore::Action::"<target>___<tool>"` | the same on the engine; the hub's signed user token stands for the OAuth user, so decisions are per user |

There is no workspace-level policy mode, no agent scope on a policy and no permit the compiler adds on its own. A statement is compiled as written.

Decision semantics: only gateway tool calls are decided. System presets and the hub's own `System::"hub"` principal are exempt. **An attached engine with no matching permit denies** (`empty_set_decision: deny`). An unreachable engine fails closed in `ENFORCE` and is an `error` row plus a pass in `LOG_ONLY`. **A gateway without an attachment is unguarded:** nothing is decided and nothing is recorded.

## Ledger (`app/models/policy.py`)

- `policy_engines(id "pe_<12hex>", workspace_id, name ^[A-Za-z][A-Za-z0-9_]{0,47}$ unique per workspace, description, status active|deleting|deleted, created_by, created_by_name, created_at, updated_at, policy_set_seq, temporal_set_version, temporal_digest, engine_state)`. The last four are the Dogwood install state: `ps-<policy_set_seq>` is the installed set version, and `engine_state` holds the last successful install's facts (`policy_set_version`, counts, `governed_actions` / `temporal_referenced_actions` in entity form, `set_digest`, `bundle_pending`, `bundle_version`, `contract`).
- `policies.engine_id` (indexed). Policy names are unique per engine. `enforcement_mode` is `active | log_only` and `status` is `draft | active | retired`. The columns `scope` and `agent_ids` exist and nothing reads or writes them.
- `policy_engine_attachments(gateway_id PK, engine_id, mode LOG_ONLY|ENFORCE, attached_by, attached_at, updated_at)`, keyed by gateway (the engine carries the workspace). It is distinct from `policy_gateway_attachments`, which records whether the interceptor Lambda is verified attached on AWS and is written only by the attach / detach read-back.
- `policy_decisions.gateway_id` and `engine_id` are set on every gateway row the ingest writes and on every simulator row. `policy_changes.engine_id` likewise.

## Routes

Console `/api`. In `ROUTE_POLICY`, reads are MEMBER, engine and policy writes need `perm:policy.manage`, and gateway attachments are ADMIN. Every route answers 503 `feature.unavailable` until the Cedar engine is registered, and 404 without the `policy` feature.

| method path | body → response |
|---|---|
| GET `/api/policy-engines` | `{engines: [engine]}` |
| POST `/api/policy-engines` 201 | `{name, description?}` → `engine`; 409 `policy_engine.name_taken`; 422 (pydantic pattern) / `policy_engine.invalid_name` |
| GET `/api/policy-engines/{id}/entities` | pickers and templates: `{users, agents, tools, roles, system, gateways[{gateway_id, gateway_arn, attachment}], templates}` (the workspace gateway and its attachment view) |
| GET / PUT / DELETE `/api/policy-engines/{id}` | PUT `{description}`; DELETE → `{deleted, id}`; 409 `policy_engine.attached {gateway_ids}` while any gateway is attached; 409 `policy_engine.has_policies {policy_ids}` unless `?force=true` (retires its policies and archives the engine; policy / version, decision and journal reads remain available by id, live names are released, mutations return 404) |
| GET `/api/policy-engines/{id}/status` | `{available, healthy, shards[{shard, ready, store_epoch, policy_set_version, in_sync, error?}], engine}`: this engine's set on each Dogwood shard; `available: false` while the platform switch is off |
| GET `/api/policy-engines/{id}/changes?limit` | `{changes: [change]}` (journal rows of the engine) |
| GET `/api/policy-engines/{id}/decisions?gateway_id&source&decision&agent_id&principal&since&limit` | `{decisions: [decision], runtime_channel}`: rows whose `engine_id` is this engine (its gateways' decisions and its simulations) |
| POST `/api/policy-engines/{id}/validate` | `{statement, policy_id?}` → validation report. With engine routing enabled, both dialects use the install rewrite and compiler against Gateway `tools/list` and the other ACTIVE policies; `policy_id` replaces that policy in preflight. Without routing, Cedar checks only the Launchpad schema, and Dogwood returns 409 `policy.engine_not_routed`. |
| POST `/api/policy-engines/{id}/format` | `{statement}` → `{statement}` |
| POST `/api/policy-engines/{id}/simulate` | `{gateway_id, principal{kind user\|agent\|system, id, role?}, tool, agent_id?, input?, at?, history[]?, record?}` → the engine simulator's answer (both stages, replay trace and `gateway_id`). The selected gateway supplies the resource ARN and the reported attachment mode (`log_only` when unattached); `record: true` needs `perm:policy.manage`. |
| GET `/api/policy-engines/{id}/policies?status` | `{policies: [policy], engine}` |
| POST `/api/policy-engines/{id}/policies` 201 | `{name, statement, description?, enforcement_mode?, prefill?}` → `policy` (draft v1; `enforcement_mode` defaults to `log_only`) |
| GET `…/policies/{pid}` / GET `…/policies/{pid}/versions` | `policy` + `versions[]` / `{versions[]}`. A policy is addressed under its own engine (404 `policy.not_found` elsewhere). |
| PUT `…/policies/{pid}` | `{statement?, description?}` → `policy` (a new statement is a new draft version) |
| POST `…/policies/{pid}/publish` | `{version?, reason?}` → `policy`. The engine's set is installed before the commit (409 `policy.engine_install_failed` rolls back, 422 `policy.invalid_statement` when the set does not compile), and every attached gateway's bundle is written after it. |
| PUT `…/policies/{pid}/enforcement-mode` | `{enforcement_mode: active \| log_only}` → `policy` (an ACTIVE policy is re-installed at once) |
| POST `…/policies/{pid}/retire` | `{reason?}` → `policy`. There is no guard on the last ACTIVE policy: an ENFORCE gateway whose engine holds none then denies every call. |
| DELETE `…/policies/{pid}` | → `{deleted, id}` (drafts and retired only, 409 `policy.active`) |
| GET `/api/governance/gateways/{gid}/policy-engine` | `{gateway_id, attached, engine_id, engine_name, mode, attached_by, attached_at, interceptor{attached, interceptor_arn, attached_at, bundle_version, bundle_pending}}`. This single-gateway read also carries `data_identity{target, has_target, target_problem, interceptor_attached, path sealed \| carried, sealed_for_data_service, needs_attach}`: which way a person's data-service token travels on the gateway. `needs_attach` means the gateway has the data target and no interceptor. `has_target: null` means its targets could not be listed. `target_problem` means a target carries the data target's name and is not the data service; then `has_target` is false and the page tells an administrator. On a gateway that has the data target it also carries `application_logs{state on \| off \| unknown, resources, destination_types}`: whether AgentCore delivers application logs for the gateway or the data service's runtime — a delivery records every data call's request with the asking person's token in it. `unknown` means the delivery configuration could not be read; it is never reported as `off` (`coa-delegation.md` §7). |
| PUT `/api/governance/gateways/{gid}/policy-engine` (ADMIN) | `{engine_id, mode LOG_ONLY \| ENFORCE}` → the GET view. Idempotent. A change of engine or mode rewrites that gateway's bundle. 404 `policy_engine.not_found` (another workspace's engine included); 409 `gateway.policy_engine_foreign`; 409 `gateway.policy_engine_busy` while an attach or detach of that gateway is in flight; 422 `gateway.policy_engine_mode_invalid`. |
| DELETE `/api/governance/gateways/{gid}/policy-engine` (ADMIN) | → `{gateway_id, detached, attached: false, …}`. The bundle is rewritten with `attachment: null` and the interceptor is detached from that gateway. Where the gateway has the data target the function stays (it is what puts a person's token on a data call) and decides nothing. Decision history is kept. Idempotent (`detached: false` when nothing was attached). 409 `gateway.policy_engine_foreign` as for PUT. |

`409 gateway.policy_engine_foreign` has two meanings, and the console words both as "managed by another environment": the gateway's interceptor names another host's Lambda (`GET` shows `foreign: true` and `foreign_lambda`), or the gateway is already held by another workspace's engine on this host.

`engine` = `{id, name, description, status, workspace_id, policy_count, active_policies, attachments[{gateway_id, gateway_name, engine_id, engine_name, mode, attached_by, attached_at, updated_at}], policy_set_version ("ps-<n>" | null), temporal_set_version, temporal_count, has_user_permit, warnings, bundle_pending, engine_decides, last_install{status, trigger, policy_set_version, error, operator, at} | null, created_by, created_by_name, created_at, updated_at}`.

`policy` = `{id, engine_id, name, description, status, enforcement_mode, kind, active_version, draft_version, statement, validation, policy_ids, published_at, s3_key, created_by, created_at, updated_at}` (+ `versions[]` on GET by id).

`decision` = `{id, request_id, source, channel, gateway_id, gateway_name, engine_id, principal_kind, principal_id, principal_label, principal, action, resource_kind, resource_id, resource, agent_id, session_id, decision, mode, policy_ids, policy_versions, bundle_version, reason, latency_ms, created_at}`. A `gateway` row adds `stage`, `session_psid`, `event_seq`, `store_epoch`, `input_keys`, `ingested_at`, `ingest_lag_ms`, `token_channel`, `replay_job` and `log_only_would`.

`change` = `{id, engine_id, policy_id, version, operation, operator, status, before, requested, after, override_reason, error, created_at}`.

`backend/tests/test_policies_contract.py` pins the exact key sets.

Validation reports carry `scope: launchpad_schema | gateway_active_set`. The editor labels basic validation separately from publish preflight. Preflight is a read-only snapshot: publishing recompiles against the then-current tools and ACTIVE set before any shard install. Compiler diagnostics are returned in `errors`, rendered in the editor, and retained in a failed install's audit message. A compile failure leaves the active version, the set counters and all shard sets unchanged.

The Cedar rewriting uses Cedar's JSON EST through `CedarEngine`, not source-text substitution. Tool equality, exact-name and target-prefix tests become action tests **at the same expression position**; `&&`, `||`, nesting, `when` and `unless` retain their structure and polarity. A Tool constraint in the resource scope becomes an additional `when` condition (implicit AND). Unsupported patterns fail schema compilation rather than widening authorization.

The flat simulation body is the console contract. `input` defaults to `{}` and is limited to 16 KiB of JSON; `history` defaults to `[]` and allows at most 50 events (`{tool, kind?: request|response|error, input?, output?, at}`), each with bounded JSON. It always uses the engine replay path and its per-user rate limit; a disabled engine returns 409 `policy.engine_not_routed`. Operator clients may also send the nested shape `{principal, action, resource, gateway_id?, context?, include_drafts?, policy_version?, record?, engine?{tool?, agent_id?, input?, at?, history[]?}}`. In that shape an omitted gateway defaults to the workspace gateway and an omitted `engine` selects the Cedar-only simulator. Mixing flat fields with nested fields returns 422 before either format is selected, so invalid replay input cannot silently fall back to the Cedar-only path.

Capabilities: `GET /api/capabilities.policy = {engines: <n>, attached_gateways: <n>}`. `GET /api/overview.services.policy` is true iff the Cedar engine is registered and one of the workspace's engines is attached to a gateway with at least one ACTIVE policy; `service_detail.policy = "<n> engine(s) · <m> gateway(s)"`.

The attachment table includes live gateways from the engine's region and from other ready workspaces visible to the caller in the same account. Each read pins its workspace header; the console selection and the regional governance API are not changed by it. Cross-region rows show the disabled attachment indicator and do not issue attachment or detail requests in the engine's region. A failed regional read is surfaced instead of silently omitting that region.

## Engine install (`services/policy_engine_sync.py`)

One Dogwood set per engine: the `ws` field of the install / decide / respond / list-filter messages carries the **engine id** (`pe_<hex>`), and set versions are `ps-<n>` per engine (the Rust install CAS parses `<prefix>-<n>` and would treat another form as always newer). Every publish, retire or enforcement-mode change of an engine compiles its ACTIVE set against the union of `tools/list` of the gateways the engine is attached to, and installs it on every shard before the ledger commits. An engine attached nowhere compiles against its workspace gateway, so an engine installs and simulates before it is attached. The temporal-set version advances only when the temporal items change. New principal tokens carry compact `engine_versions` for declared gateway targets (including the A2A audience) and a session `generation`; the interceptor selects its trusted attachment's engine id and derives a workspace-bound psid with that engine's version.

`engine_decides(db, engine)` is true when the platform switch is on, a set was accepted, and its digest is the current set's. Everything here is inert while `Settings.policy_gateway_interceptor`, the platform kill switch, is off.

Schema reads for validation and installation use the live Gateway `tools/list`, without a cached-schema fallback. Each Gateway read has at most three attempts (20-second HTTP inactivity timeout per attempt, 0.25 / 0.5-second backoff); only HTTP 429 / 5xx and timeout or network failures are retried. Authorization, RPC and malformed-schema failures are not retried. This is an inactivity timeout, not a total publish deadline. A failed read returns JSON 409 `policy.compiler_unavailable` (validation) or `policy.engine_install_failed` (installation), with `source: tools_list`, an error category, the attempt count and the upstream HTTP status when available. Response bodies, URLs and credentials are excluded. Installation fails before changing any shard; the prior active versions and set versions remain intact and a failed publish is journalled. Publishing, shard installation and `tools/call` are never retried by this read policy.

## Bundle (per gateway, schema `launchpad.policy.gateway/3`, `app/policy/contracts/gateway_bundle.schema.json`)

```
{schema, gateway_id, gateway_arn, version, issued_at, env, hub_role, pubkeys, role_map[*].exempt,
 empty_set_decision: "deny",
 attachment: {engine_id, mode LOG_ONLY|ENFORCE, active_count, temporal_count,
              policy_set_version "ps-<n>"|"unpublished", temporal_set_version,
              governed_actions[entity form], temporal_referenced_actions[entity form]} | null,
 engine: {endpoints, shards, key_s3_key},
 seal?: {keys[]}}
```

`seal.keys` names the gateway's seal keys the interceptor may open a person's data-service token with (policy-principal-contracts.md, amendment 18).

The Lambda reads `attachment.mode` (`LOG_ONLY` records, `ENFORCE` denies) and the installed set version; a missing engine set fails closed. `attachment: null` passes everything: the gateway is unguarded.

The bundle is written after every successful install (every gateway attached to the engine), after an attach, a mode change or a detach (that gateway), and by the reconciler (at startup and every 300 s) when a live bundle no longer says what the hub would compose. The reconciler's candidates are the attached gateways, every gateway whose interceptor was ever verified attached, and every workspace gateway. A write failure keeps the install and the engine's `bundle_pending` until the reconciler succeeds.

The interceptor Lambda serves several gateways. It picks its bundle by the invocation's gateway (`GATEWAY_ARN` in the Lambda client context; `LAUNCHPAD_POLICY_GATEWAY_ID` is the default), its role reads `policy/gateway/*` of the bucket, and the attach of a second gateway copies the engine HMAC key under that gateway's prefix. Every decision line carries `gateway_id` and `engine_id`.

## A ledger that holds policies without an engine

`policy_engines.migrate` runs at startup, per workspace, and is idempotent. It acts only on a workspace whose ledger still holds policies that name no engine. Such a workspace gets one engine, `default_policy_engine`, and its policies join it. A policy that was restricted to named agents gets a new version with that restriction written out as a Cedar condition, and the earlier versions stay. If the workspace's gateway was governed, the gateway is attached to that engine in the matching mode. The pass writes one `policy_engine.migrated` journal row. While a workspace still has such policies, no publish path overwrites its gateway bundle. The `policy_settings` table is read by this pass only.

## Attachment recovery and multi-gateway sessions

Every mutation reads the real Gateway first. Cross-region targets return 422, and a foreign Lambda returns 409 before any write. GET exposes `foreign`, `foreign_lambda`, `bundle_bucket` and `bundle_prefix`. Attach grants the target IAM role invocation of this host's Lambda, verifies or copies this host's engine key, publishes the per-gateway bundle and attaches the interceptor. Failures are journalled and returned as errors, and the same PUT or DELETE retries incomplete work. A fresh AWS observation repairs stale verified ledger state. Bundle versions and pending flags are tracked per gateway. Membership changes recompile all attached gateway schemas and publish the resulting set to all attachments.

Generated and Harness runtimes group declared tools by their validated gateway. Caller-supplied URLs are overwritten by authoritative gateway facts. New tokens include only referenced engine epochs, so changing an unrelated engine leaves the current engine's session unchanged.

Engine detail and status expose `has_user_permit` and `warnings: ["no_user_permit"]` when the installed set has no permit for users. The console displays this diagnostic before operators enable enforcement. It does not synthesize a permit.

The engine set key (`ws = pe_<id>`) is separate from the calling agent's workspace. `agent.workspace_id` comes from the verified bundle caller or the hub's Agent row and is shared by REQUEST, RESPONSE, list-filter and simulation. The engine uses it for the Agent → Workspace entity parent. The simulator uses the selected gateway resource for both current and historical events.

## Implementation notes

1. **Compile schema source** is the union of the attached gateways' `tools/list`, falling back to the engine's workspace gateway.
2. **Multi-gateway Lambda.** The Lambda code and the `policy-interceptor` bootstrap stage (IAM) change together: the Lambda picks the bundle per invocation gateway, the role reads `policy/gateway/*`, and the engine key is copied per gateway prefix.
3. `policy_decisions.gateway_id` is nullable at the DDL. The writers enforce it.
4. `Settings.policy_gateway_interceptor` is the platform kill switch. There is no workspace-level switch.
5. Operator scripts and some tests address a workspace's default engine: `policy_store.settings_row(db, ws)` returns it, `policy_engine_sync.install_workspace` / `reconcile_workspace` act on it, and a workspace id is accepted where a `PolicyEngine` is expected (the default engine, created on first use).
