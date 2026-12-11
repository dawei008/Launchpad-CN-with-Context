# Interface: per-user principal, Gateway interceptor and Dogwood engine

This file is the **normative contract** between the hub, the gateway interceptor and the
engine. The machine-readable form is `backend/app/policy/contracts/*.schema.json` (JSON
Schema 2020-12), the reference wire code is `backend/app/policy/contracts/codec.py`,
fixtures are `backend/tests/fixtures/policy_principal/` (public / synthetic only) and fakes
are `backend/tests/policy_principal/fakes.py`. A change to any of them is a contract change:
bump the schema `$id` version.

It extends the Policy module (`policy-backend.md`, `policy-engines.md`): policy engines are
resources, policies belong to an engine, an engine is attached to one or many gateways with
a mode `LOG_ONLY | ENFORCE`, and the interceptor on a gateway decides the tool calls
through it. The platform flag `Settings.policy_gateway_interceptor` (with
`policy_engine_endpoints` and `policy_hub_role_arn`) is environment configuration: it says
that the self-hosted engine is deployed here. With the flag off, rendered templates and API
responses are byte-identical to a build without the module.

**Section names are anchors.** The sections are named I1 to I9 and Amendment 1 to 18. Code,
tests and other documents cite them by those names, so a section keeps its name and number
whatever it holds. Each section states the rule as it is.

| Part | Builds |
|---|---|
| contracts | this file, schemas, codec, fixtures, fakes, the flag |
| hub + console | token mint (I1), carrier injection (I2), policy store / publish wiring, all console UI |
| gateway | interceptor Lambda (consumes I1-I4, emits I7/I8), bundle writer (I3), network, audit ingest |
| engine | engine service (I4/I5), compiler, simulator backend |

## I1 — principal token

Compact JWS, ES256 (KMS `ECC_NIST_P256`, `ECDSA_SHA_256`; verified in cn-northwest-1).
Header exactly `{"alg":"ES256","kid":"<kms key id>","typ":"lp-principal+jws"}`. Claims
(`principal_token_claims.schema.json`):

| Claim | Meaning |
|---|---|
| `iss` = `launchpad-hub`, `v` = 1 | issuer / contract version |
| `ws`, `env` | workspace id, the environment's name (`naming.current_env_name()`) |
| `agt`, `aud[]` | invoked agent; audience = `agt` + its declared A2A peers (`agt ∈ aud`) |
| `sid` | the Runtime session id of this turn |
| `psid` | policy session id (`codec.psid_for(ws, sid, tsv, gen)`, `[A-Za-z0-9-]{1,128}`) |
| `tsv` | the temporal-set version of the engine attached to the agent's gateway when the token was minted (`0` when the gateway is unguarded) |
| `engine_versions`, `generation` | optional: the temporal-set version per engine of the gateways the turn may reach, and the session generation (amendment 12) |
| `jti`, `iat`, `exp` | nonce; `exp − iat ≤ 900` s (platform templates), `≤ 300` s for BYOC |
| `ch` | `chat` \| `console` \| `v1` \| `eval` \| `canary` \| `system` |
| `p` | `{kind: user\|system, id, label?, role? (users only: admin\|member), user_id?, attrs?}` |
| `coa` | optional, on a person's token only: the sealed data-service token, or the reason there is none (amendment 18) |

A `/v1` call is its account's `user` principal (amendment 13). A `system` principal
carries no role and no parent, and the only one the hub signs is `System::"hub"`. Every
replay the platform runs (an evaluation run's scenarios, a canary's traffic, an
optimiser's rollouts) carries the person who started it, a user principal on `ch = eval |
canary` (amendment 16).
An admin continuing a member's chat is the principal (sender), not the session owner.

**Verifier** (`codec.verify_token`): checks in this order and fails with the first code —
`malformed` → `bad_header` → `unknown_kid` → `bad_signature` → `unsupported_version` /
`bad_claims` → `not_yet_valid` → `expired` → `ttl_too_long` → `wrong_workspace` → `wrong_env` →
`agent_not_in_audience`. Skew ±60 s. `agent_id` passed to the verifier is the **calling agent
resolved from `awsPrincipalArn`** (the plain role ARN `…:role/<name>`, mapped through the
bundle `role_map`), never a claim. The token is never logged, never put into model input,
memory or a span by the hub, the carrier or the function; what AgentCore's own application
logs record where an operator has them delivered is in amendment 19.

**Renewal.** A turn may run longer than its token (a Harness turn up to an
hour). While the turn's Runtime call is open the hub hands the runtime a renewed token before
the carried one expires (`services/turn_credentials.py`; the user's COA token rides sealed
inside this token and is traded again at each renewal — amendment 19; delivery in
`coa-delegation.md` §2). A renewed token is the SAME token with a later
window — `principal_token.renewed_claims`: every claim as it was (`ws`, `agt`, `aud`, `sid`,
`psid`, `tsv`, `engine_versions`, `generation`, `ch`, `p`), a new `jti`, a new `iat` / `exp`
of the same length (never more than `MAX_TTL_S`), and the optional claim **`sst`** = the
`iat` of the turn's FIRST token. The interceptor sends `sst` (when present, else `iat`) as
the engine's `session_started_at`, so `history_lost` is decided for the turn's real start;
`tsv` is the turn's, so a temporal publish since still answers `session_invalidated`. The
verifier refuses an `sst` later than `iat` (`bad_claims`). Before signing again the hub
checks the principal is still what the token says: a user account that is not active (or
expired, or whose role changed), and any principal kind the hub does not issue, get no renewal
(`principal_mint.renew_for_turn`) and the turn's token lapses. Renewed for runtimes whose entrypoint is the platform's own (Harness, plain
`zip_runtime`); BYOC (300 s), converted bundles and A2A agents are not.

## I2 — carrier

`tools/call` and `tools/list` carry `params._meta["launchpad/principal"] = <token>`. The gateway
runs with `passRequestHeaders = false` (`_meta` arrives; headers would also expose the
caller's SigV4 `Authorization` / `X-Amz-Security-Token`). The transport additionally sends
AgentCore Policy's `x-amzn-bedrock-agentcore-policy-session-id: <psid>` (informational). The interceptor deletes `_meta["launchpad/principal"]` in `transformedGatewayRequest`.

The keys `_meta["coa/user-token"]` and `_meta["coa/caller-ref"]` belong to `tools/call`
requests of the data target. Where the interceptor is attached it writes both itself and
discards what a runtime sent (amendment 18). On every other request it strips them. It
never verifies that token: the data service does. See `coa-delegation.md`.

## I3 — interceptor bundle

`gateway_bundle.schema.json`, schema `launchpad.policy.gateway/3`. One bundle describes one
gateway. The hub writes it (`policy_bundle.write_gateway_bundle`, immutable) to
`s3://<artifacts>/policy/gateway/<gateway_id>/v<n>.json` and then moves the pointer
`current.json` forward. Amendment 11 §11.3 has the shape and the rules of `attachment`.

The bundle holds no secret: the engine HMAC key is the separate object
`engine.key_s3_key`, readable by the interceptor role and the hub role only. It holds the
gateway's `attachment` (the engine, the mode, the set versions, the governed and
temporal-referenced actions), the `role_map`, `pubkeys` (base64 SPKI, from KMS
`GetPublicKey`), the engine endpoints and shard count, the seal key ids (`seal.keys`,
amendment 18) and `empty_set_decision`, which is the constant `"deny"`.

**Action ids in the bundle are entity-formatted.** `governed_actions` and
`temporal_referenced_actions` carry `AgentCore::Action::"<target>___<tool>"`, exactly
`interceptor.core.action_entity(name)`, never the compiler's bare tool name (amendment 6).
The schema's item `pattern` and the Lambda's `parse_bundle` refuse a bare tool name, and
the hub builds every bundle through that parser, so a bare state cannot be published.

The Lambda's parser also reads the two earlier schemas, `/1` and `/2`, which carried one
block per workspace. The hub writes `/3` only.

## Vocabulary and event facts (contract amendment 1)

Verified on `dogwood-local-engine 1.1.1` / `dogwood-language 1.1.0`
(`policy-engine/crates/lp-dogwood/tests/demo_policies.rs`):

* **One namespace, `AgentCore`.** The MCP schema generator accepts exactly one namespace, so the
  whole tool-call vocabulary uses `AgentCore`: `AgentCore::Action::"<target>___<tool>"` (every tool action is `in
  AgentCore::Action::"CallTool"`), `AgentCore::Gateway::"<arn>"`, `AgentCore::IamEntity::"<role
  arn>"` (parent `AgentCore::Agent::"<id>"`, parent `AgentCore::Workspace::"<ws>"`),
  `AgentCore::User::"<username>"` (parent `AgentCore::Role::"admin"|"member"`; attrs
  `username`, `role` required, `user_id` optional),
  `AgentCore::System::"hub"`.
  Entities must conform to the schema (missing required attrs ⇒ fail-closed deny).
* **Tool names with `-`** (targets like `hr-database`) cannot become generated type names: the
  generator runs on an alias (`-` → `_`) and the **action ids are restored**, so policies and
  requests always use the real `hr-database___create_payout`.
* **Context of every tool action** = `input` (typed from `inputSchema`), `output?` (from
  `outputSchema`), `system: {now_epoch_s, local_hour, local_weekday}` (Longs — the 1.1 request
  value has no `datetime`; Global's `context.system.now` is therefore not available) and
  `launchpad: {agent_id, channel, sessionId}`. This is the **Dogwood-side** context the policies read; the engine
  builds it from the I4 wire request — `launchpad.agent_id` ← `agent.agent_id`,
  `launchpad.channel` ← `context.channel`, `launchpad.sessionId` ← the top-level `session`
  (the `codec.session_key` hash, which already binds ws + psid + principal), `system.*` ← the
  engine clock. Callers never send a `launchpad` block, a raw psid or time. A JSON Schema `number` is a `decimal` (equality-only in temporal
  comparisons; ordering in stateless Cedar via `.lessThan` etc.), an `integer` a `Long`. How a
  JSON number is given its declared type, and what happens to one that cannot be: Amendment 14.
* **Sessions are native pins**, not a compiler rewrite: the event schema pins `callerPrincipal =
  principal` and `sessionId = context.launchpad.sessionId` on request / response / error, which
  is Global's (session id, identity) binding. `sessionId` = the token `psid`.
* **Events**: `Event::builder_for(&["AgentCore", "Action"], "<tool>", kind)`; the request context
  and the logged fields are separate bags (inputs go to both); decisions name their determining
  policies via the `@id` annotation (`<policy_id>:v<n>`).

## Contract amendment 2 (engine service)

* `POST /v1/decide` takes optional `tsv` (the token's `tsv`) and `session_started_at` (the
  token's `iat`). The engine answers 409 `session_invalidated` when `tsv` is older than the
  workspace's temporal-set version and 409 `history_lost` when a recorded call's session
  started before the shard's store epoch. The interceptor sends both.
* `POST /v1/respond` **requires** `principal`, `agent` and `resource` (the same objects as on
  the decide call): the response event is pinned to the same (session, principal) as its request.
  A response for an action no temporal policy references is acknowledged without writing
  (`event_seq: 0`).
* `record: true` is required for a temporal-governed action (400 otherwise) and must go to the
  session's owner shard (400 `session belongs to shard <n>` otherwise).
* `POST /v1/list-filter` is conservative: it hides a tool only when **Stage A** (the agent itself)
  is denied; per-user, input- and history-dependent rules are decided at call time.
* Control sockets are per shard: `/run/launchpad-policy-engine/control-<shard>.sock`; the hub
  installs on every shard. The engine's own audit lines go to the local JSONL
  `/var/lib/launchpad-policy-engine/audit/shard-<shard>.jsonl` on the hub host.
* Each `install.policies[]` item is exactly **one** statement **without** `@id` (the engine stamps
  `@id("<id>:v<version>")`); `stage` ∈ `a|bt`, temporal statements only in `bt`, `kind` must match
  the statement. A publish changes only the policies whose stamp changed: unchanged policies keep
  their history (the store is updated by diff, never re-installed).

## Contract amendment 3 (interceptor items)

* **Interceptor check order** for a `tools/call`. The first rule that decides wins, and
  each refusal answers I8 with the reason shown. Before the order, the bundle itself: a
  cold function that never loaded one denies `bundle_unavailable`.
  0. A call of the data target is a person's, with that person's token, or it is not sent
     (amendments 17 and 18). This step holds in every state of the gateway.
  1. The calling agent is resolved from `awsPrincipalArn` through `role_map`. The hub role
     needs a token and takes its workspace from it. A caller that is in neither is refused
     `unknown_caller` where an attachment governs the tool.
  2. The gateway's `attachment`. `null` passes the call with the token stripped and writes
     no row: the gateway is unguarded.
  3. An exempt caller (`role_map[*].exempt`, the system presets) is allowed with a
     `system_exempt` row and no engine call.
  4. The principal token. An invalid one is `principal_invalid:<verifier code>`. A verified
     `System::"hub"` principal is allowed with a `system_exempt` row and no engine call,
     and any other system principal is refused `principal_invalid` (amendment 16). A call
     without a token is `principal_missing`, unless the caller is a system agent, which
     then acts as its own `AgentCore::IamEntity`.
  5. The installed set. `active_count == 0` denies `empty_set`. A tool that is neither
     governed nor temporal-referenced in the set is denied with reason code `policy`: the
     lists are the gateway's `tools/list` at the last install, so a target added after it
     is denied until a publish, a retire or a mode change installs the set again.
  6. The attached engine has at least one temporal policy and the token has no valid
     `psid`: `-32602 policy_session_required`.
  7. The engine decide.
  Under a `LOG_ONLY` attachment every refusal of steps 1 to 7 becomes a pass with a
  `would_deny` row (a policy decision) or an `error` row (a failure).
* **Set handshake**: `POST /v1/decide` may carry `context.expect = {policy_set_version,
  temporal_set_version}` from the caller's bundle. The engine answers 409 `set_mismatch`
  with `have` = its installed `policy_set_version` when they differ, and the interceptor
  then denies `temporal_set_mismatch` under `ENFORCE`.
* **Time** is the engine's: `context.system.{now_epoch_s, local_hour, local_weekday}` are
  filled from the engine shard's clock. The interceptor never sends them.
* **Shared S3 objects** (artifacts bucket):
  * `policy/gateway/<gateway_id>/current.json` is the bundle pointer
    (`gateway_bundle_pointer.schema.json`). It names the immutable
    `policy/gateway/<gateway_id>/v<n>.json`.
  * `policy/gateway/<gateway_id>/engine-key` is the engine HMAC key, exactly **32 raw
    bytes**, created once by the interceptor bootstrap stage (`IfNoneMatch`). The engine
    host installs the same object byte for byte as
    `/etc/launchpad-policy-engine/engine-key` (0640 root:lp-policy). The HMAC uses the raw
    bytes (no hex, no trimming) on both sides.
* **Engine audit lines** carry `ws`. Each shard writes them to its local JSONL on the hub
  host. The hub ingests the interceptor's lines only (I7), which are the decision record.

## Contract amendment 4 — there is no invoke decision

Invoking an agent is not a policy decision. The hub sends no `invoke` item to the engine,
the engine's schema declares no `invoke` action, and a statement that names one does not
validate. Chat, `/v1`, evaluation and canary turns run under sign-in, workspace grants and
the ownership rules.

## Contract amendment 6 — the bundle's action ids

* **The entity form is canonical** for `governed_actions` and `temporal_referenced_actions`
  in I3: `AgentCore::Action::"<tool name>"` with Cedar string escaping, byte-identical to
  `interceptor.core.action_entity` / `principal_entities.ref("Action", name)`. The
  interceptor compares a call's action with the lists by string, so a bare tool name in a
  bundle would govern nothing.
* **The hub converts at the one place it composes the lists**:
  `policy_engine_sync.gateway_actions()`, when `engine_state` is written after an install.
  The bundle copies the lists verbatim. The function refuses an already-formatted id (no
  double conversion) and an empty name.
* **A stored state whose items are not entity ids is repaired**: it makes the engine's set
  stale (`policy_engine_sync.engine_state_is_stale`), and the reconcile installs the set
  again and rewrites the bundle. A refused re-install is logged and retried on the next
  pass, and the previous set stays live.
* **The engine install message (I5) keeps bare names** in `actions` /
  `temporal_referenced_actions` and in the install items' statements.
* The other string-compared pieces are consistent on both sides: `role_map` keys are IAM
  role names (`agent_iam.role_name_for` and `core.role_name(arn)`), `hub_role` is a role
  name, and policy ids are never compared by the interceptor (the engine answers them in
  `determining` and the interceptor records them).
* Tests: `tests/policy_principal/test_governed_actions_roundtrip.py` runs a real compile on
  a live local engine through `engine_state`, the bundle and the Lambda's `parse_bundle`.

## Contract amendment 7 — the bundle writer

* **Forward only.** A bundle version is written once (`v<n>` with `IfNoneMatch`), and
  `current.json` moves only forward. Bundle versions and pending flags are tracked per
  gateway.
* **A failed write is retried.** A write failure never undoes an install: the journal
  records `gateway.bundle` failed, `engine_state.bundle_pending` stays true, and the next
  publish, the startup reconcile or the periodic one writes it again.
* **Drift is rewritten.** The reconciler (at startup and every 300 s) composes the bundle
  of each candidate gateway and compares it with the one in S3 (`same_content`:
  `content_digest` = sha256 of the canonical body without `version` and `issued_at`). It
  writes on drift, at most one drift rewrite per pass, through the same writer. An
  unchanged state writes nothing.
* **Lambda S3 client:** `boto3.client("s3", config=Config(connect_timeout=0.5,
  read_timeout=1.5, retries={"max_attempts": 1}))` (`handler.s3_client_config`). A stalled
  read becomes a refresh failure in about 2 s, inside the 5 s function timeout. The bundle
  source keeps serving the last bundle until `max_stale`, then denies `bundle_stale` (fail
  closed).
* Tests: `tests/policy_principal/test_bundle_swr.py` (the client config, a stalled read),
  `test_gateway_publish.py` (the writer and the reconciler).

## Contract amendment 8 — install version CAS, partial installs, set drift, restart replays

* **I5 `install` is a version CAS.** `install.force` (default `false`). Without it the engine
  refuses a `policy_set_version` that is not NEWER than the installed one for the workspace —
  same `<prefix>-<n>` family with `n` not greater, or the identical string — with
  `ok: false, errors: ["policy_set_version ps-7 is not newer than the installed ps-7 (force: true
  to re-install or roll back)"]`; nothing changes on the shard. Another prefix family is newer
  (the hub's `ps-1` replaces a hand-installed `ps-manual-1`). `force: true` installs regardless: the
  hub sends it only to roll a shard back after a partial install and to re-sync shards that
  disagree (`policy_engine_sync.reconcile_workspace`, shard-disagreement path).
* **A partial `install_all` is rolled back.** The hub installs one set at a time per process
  (`policy_engine_control._INSTALL_LOCK`); when a shard refuses or cannot be reached, the shards
  that already accepted are re-installed with the previous set (`force: true`, from the last
  install every shard accepted in this process) BEFORE the publish fails with 409
  `policy.engine_install_failed`, so the shards never stay on different sets. A rollback the
  engine refuses or a hub that restarted in between (no previous set known) is logged; the
  reconcile's shard-disagreement check then re-syncs with `force`.
* **Gateway `temporal_set_mismatch` rows drive a reconcile.** `policy_audit.ingest_gateway_events`
  asks `policy_engine_decide.schedule_reconcile(ws)` (one per workspace per minute) for every
  new `source: gateway` row whose `reason` is `temporal_set_mismatch`, so the Lambda's 409
  path heals the engine like the hub's own decide path does.
* **Set drift fails closed in `ENFORCE`.** When the engine's answer carries a
  `policy_set_version` other than the bundle's, the interceptor treats it exactly like a 409
  `set_mismatch`: forced bundle refresh + deny `temporal_set_mismatch` in `ENFORCE`;
  `LOG_ONLY` keeps the note (`engine set ps-99 ≠ bundle ps-17`) and lets the call through.
* **Restart replays.** The nonce cache is per process; for the first `SKEW_S + NONCE_TTL_S`
  (360 s) after start the engine also refuses a request whose `X-LP-Ts` is older than the process
  start minus 2 s (`auth::START_GRACE_S`), so a signed request captured before a restart cannot be
  replayed after it; a live caller's timestamp is never older than "now". Residual: a replay whose
  timestamp falls inside those 2 s before the start.

## Contract amendment 9 — Gateway tool calls only

Policies decide **Gateway tool calls only**, as AgentCore Policy does, with no extension:

* **Nothing attached ⇒ allow.** A gateway without an attachment decides nothing.
* **Attached + installed set ⇒ Cedar default-deny.** A call passes only when a Stage A
  permit (the agent) and a Stage BT permit (the user or system principal) apply and no
  forbid matches. An installed empty set denies.
* **No invoke policy** (amendment 4), **no deploy-time narrowing, no runtime guard.** A
  deploy renders every declared tool. What a deploy adds is the principal carrier
  (amendment 11 §11.5).
* **New policies start `log_only`**: `create_policy` sets `enforcement_mode = log_only`,
  the first publish installs a shadow, and `PUT …/policies/{pid}/enforcement-mode {active}`
  promotes it. Rollout order: publish, promote, then switch the gateway's attachment to
  `ENFORCE`.
* **Baseline templates**: `permit_workspace_agents_call_tools`
  (`permit(principal in Launchpad::Workspace::"__WORKSPACE_ID__", action == call_tool, resource)`,
  Stage A) and `permit_users_call_tools` (member, admin and `principal is Launchpad::System`,
  Stage BT).
* **How the two baselines compose on the engine.** `permit(principal in
  Launchpad::Workspace::"<ws>", …)` matches the agent chain (`IamEntity in Agent in
  Workspace`) at Stage A only. A `User` has the `Role` parent and no `Workspace` parent, so
  the Workspace permit does not match users at Stage BT. Stage BT is plain Cedar
  default-deny: a user or System principal without a covering permit is denied there, so
  `permit_users_call_tools` (or a narrower permit) is required for any user traffic. The
  engine reports `has_user_permit` per installed set, and the compiler warns
  `no_user_permit` when a set has none. An agent that calls without a token on such a set
  is refused `principal_missing` by the interceptor before the engine is asked.
* **Audit.** `policy_decisions` rows come from the gateway (`source: gateway`) and the
  simulator. The hub writes no row for an invoke.

## Contract amendment 10 — system agents are exempt from policy

**Who is exempt.** System presets (`Agent.system_key`: the evaluation worker's own
Runtime) and the hub's own `System::"hub"` principal. Not exempt: a user's ordinary agent
on a chat, console or `/v1` turn, and every replay the platform runs. A replay is decided
as the person who started it (amendment 16).

**Interceptor.**
1. An exempt caller (`role_map[*].exempt`) passes before the token step with an `allow`
   row, `reason: system_exempt`, and no engine call. The exemption is unconditional: there
   is no setting for it (hub `policy_enforcement.is_exempt` = `bool(Agent.system_key)`).
2. Right after the principal token is verified, a `System::"hub"` principal gets the same
   `allow` row (row principal `{kind: system, id: hub}`, `session_psid` = the token's psid)
   and passes, with no `/v1/decide`, no session requirement and no temporal recording. An
   invalid System token is `principal_invalid`: the exemption needs a verified token. Any
   other verified system principal is refused (amendment 16).
3. `role_map[*].exempt: bool` is required in the bundle. The hub writer
   `policy_bundle.gateway_role_map` sets `exempt = bool(Agent.system_key)`. A non-boolean
   value is `bundle_invalid`, and the last good bundle stays in force.
4. RESPONSE under a `System::"hub"` token: no `/v1/respond`, and `tools/list` is returned
   unfiltered.
5. The row shape is the ordinary I7 `launchpad.policy.decision` line (`policy_ids: []`,
   `stage: final`, argument names only).

Tests: `tests/policy_principal/test_interceptor.py` (a hub token on a governed agent with a
forbid is allowed with a `system_exempt` row and no engine call; a member on the same tool
is still denied; an invalid System token is `principal_invalid`; response and list; a
non-boolean `exempt` is `bundle_invalid`), `test_gateway_attach.py` (the composed role_map
carries `exempt` and round-trips through the Lambda parser).

## Contract amendment 11 — policy engines and gateway attachments

The policy module's **model, names, console entry points and decision semantics match
AgentCore Policy**: the policy engine is its own resource, policies belong to an engine, an
engine is attached to one or many gateways, and the interceptor on a gateway decides the
tool calls through that gateway. The China partition has no managed Policy service, so the
engine is self-hosted (Dogwood). `policy-engines.md` is the API contract of the same
model.

### 11.1 Model

* **PolicyEngine** (`policy_engines`: `id` = `pe_<12 hex>`, `workspace_id`, `name`
  `^[A-Za-z][A-Za-z0-9_]{0,47}$` unique per workspace, `description`, `status active |
  deleting | deleted`, `created_by`, `created_by_name`, timestamps). A workspace may hold
  many engines. A forced delete archives the engine as `deleted`: its policies are retired,
  versions, decisions and the journal stay readable by id, the live name is released, and
  mutations answer 404.
* **Policy** belongs to exactly one engine (`policies.engine_id`). Policy names are unique
  within an engine. `enforcement_mode active | log_only` is AgentCore Policy's
  `enforcementMode ACTIVE | LOG_ONLY`; `status` is `draft | active | retired`. A new policy
  starts `log_only` (amendment 9).
* **Attachment** (`policy_engine_attachments`: `gateway_id` PK, `engine_id`, `mode`,
  `attached_by`, `attached_at`, `updated_at`) is AgentCore Policy's
  `Gateway.policyEngineConfiguration = {policyEngineArn, mode}`. A gateway carries at most
  one attachment: one engine and one mode, `mode ∈ {LOG_ONLY, ENFORCE}` (the per-policy
  `log_only` keeps the hub's lowercase spelling). One engine may be attached to many
  gateways. The table is distinct from `policy_gateway_attachments`, which records whether
  the interceptor Lambda is attached to the gateway as last verified by
  `gateway_bootstrap.set_interceptor`. The first says which engine and which mode, the
  second says whether the Lambda is on the gateway.
* **Routes** (reads need a session, engine and policy writes need `policy.manage`,
  attachments need an administrator): `GET/POST /api/policy-engines`, `GET/PUT/DELETE
  /api/policy-engines/{eid}` (`DELETE` → 409 `policy_engine.attached` while any attachment
  exists; 409 `policy_engine.has_policies` unless `?force=true`, which retires them); the
  per-policy routes under `/api/policy-engines/{eid}/policies[/{pid}…]`; `validate`,
  `format`, `simulate {gateway_id, …}` and `entities` under the engine; `GET
  /api/policy-engines/{eid}/decisions?gateway_id=`, `GET …/changes`. Attachment: `GET / PUT
  / DELETE /api/governance/gateways/{gid}/policy-engine` (`PUT {engine_id, mode}` → 200,
  idempotent — changing the engine or the mode rewrites that gateway's bundle; 409
  `gateway.policy_engine_busy` while a previous attach or detach is in flight; 422
  `gateway.policy_engine_mode_invalid`; `DELETE` → 200 — the bundle is rewritten with
  `attachment: null` and the interceptor is detached from that gateway; the decisions
  history is kept). A gateway that has the data target keeps its interceptor on a detach
  (amendment 18).
* **Foreign gateways.** 409 `gateway.policy_engine_foreign` has two meanings, and the
  console words both as "managed by another environment". The gateway's interceptor names
  a Lambda other than this host's interceptor (another environment in the same account;
  `GET …/policy-engine` shows `foreign: true` and `foreign_lambda`), or the gateway is
  already held by another workspace's engine on this host. Nothing is written in either
  case, and a foreign interceptor is never detached or replaced.
* **Journal.** `policy_changes.operation` includes `policy_engine.create | update |
  delete` and `gateway.attach | gateway.detach` (`requested {gateway_id, engine_id, mode}`,
  `after` = the attachment or `null`).

### 11.2 Engine install — one Dogwood set per engine

* **The engine holds one set per ENGINE, keyed by the engine id.** The I5 `install.ws` and
  the I4 `decide.ws` / `respond.ws` / `list-filter.ws` fields carry the **engine id**
  (`pe_…`). `codec.session_key(<engine id>, psid, kind, id)` likewise. A psid embeds the
  workspace and the Runtime session, so two gateways on one engine never share a session.
* `policy_set_version` of an engine's set is `ps-<n>` (`n` = `policy_engines`' install
  sequence), the `<prefix>-<n>` family the install CAS of amendment 8 compares. A
  hand-installed `ps-manual-1` is another family and is replaced. `temporal_set_version` moves
  per engine, only when the temporal items change. A token's `tsv` claim is the attached
  engine's version for the agent's gateway at mint time, `0` when the gateway is unguarded.
* **A publish, retire or enforcement-mode change of a policy re-installs its ENGINE's set on
  every shard before the change commits (CAS, partial-install rollback, 409
  `policy.engine_install_failed`, amendment 8) and then rewrites the bundle of EVERY gateway
  the engine is attached to**; one engine on two gateways therefore yields two bundle writes
  that name the same set. An engine attached nowhere is installed too (the simulator decides
  on it); its bundles do not exist.
* The engine install is gated on no workspace switch. The engine deployment itself
  (`Settings.policy_engine_endpoints`, `policy_hub_role_arn`, `policy_gateway_interceptor`)
  is the only precondition, and it is environment configuration.

### 11.3 The bundle — `launchpad.policy.gateway/3`, one attachment per gateway

```
{schema: "launchpad.policy.gateway/3", gateway_id, gateway_arn, version, issued_at, env, hub_role,
 pubkeys, role_map{<role>: {agent_id, ws, method, system, byoc, exempt}}, engine{endpoints, shards, key_s3_key},
 seal?: {keys[]}, empty_set_decision: "deny",
 attachment: null | {engine_id, mode: "LOG_ONLY" | "ENFORCE", policy_set_version, temporal_set_version,
                     active_count, temporal_count, governed_actions[], temporal_referenced_actions[]}}
```

* **The bundle describes ONE gateway and carries at most one attachment**; the set facts
  (`policy_set_version`, counts, the entity-formatted action lists of amendment 6) live
  INSIDE `attachment`, so `attachment: null` carries no set facts at all. `role_map[*].exempt`
  is required. `empty_set_decision` is the constant `"deny"`, and the Lambda refuses a
  bundle with any other value as `bundle_invalid`.
* **Detach ⇒ the bundle is rewritten with `attachment: null` AND the interceptor is detached
  from that gateway** (`gateway_bootstrap.set_interceptor(attach=False)`,
  `policy_gateway_state.record_detach`), except on a gateway that has the data target
  (amendment 18). Attach ⇒ the bundle is written first, then the Lambda is attached (first
  attach) — the interceptor never runs a gateway whose bundle it cannot read. The writer and
  the reconciler follow amendment 7.

### 11.4 What the interceptor reads and decides

* **The interceptor reads `attachment` only.** `attachment: null` ⇒ every call through the
  gateway passes with the token stripped and no row — the gateway is **unguarded**.
* With an attachment, the mode governs every caller through that gateway. The caller's
  workspace (`role_map[*].ws`) names the row's `ws` and nothing else: **`ENFORCE` refuses a
  `deny` with the I8 error; `LOG_ONLY` records `would_deny` and passes.** Rows carry `mode`
  as `LOG_ONLY` or `ENFORCE`, `gateway_id` (NOT NULL on `source: gateway` rows, filled from
  the bundle's gateway) and `engine_id`; the I7 line carries `gateway_id` and `engine_id`,
  and the console view adds `gateway_name` and `log_only_would`.
* The steps for a `tools/call` are the check order of amendment 3. Set drift
  (`temporal_set_mismatch`) and `engine_unavailable` fail closed in `ENFORCE`, and are a
  note and a pass in `LOG_ONLY` (amendments 7 and 8).
* `tools/list` is filtered in `ENFORCE` only, and is left unfiltered on any failure.
* **System exemption** (amendment 10): `role_map[*].exempt` callers and a verified
  `System::"hub"` principal pass with a `system_exempt` row and no engine call on every
  gateway, whatever the attachment's mode.

### 11.5 Carrier and deploy

The principal carrier renders on **every** deploy of an agent that declares Gateway tools
under a platform template (`principal_carrier_for`: Gateway tools, not an exempt preset,
the platform flag on). `policy_applied` records `carrier` as read off the live version's
package. An agent whose live version was deployed without the carrier is
`principal_missing` at an `ENFORCE` gateway until it is redeployed. The agent view's
`policy_stale` says so: it is true when the next deploy would render a carrier state other
than the live version's.

### 11.6 A ledger that holds policies without an engine

`policy_engines.migrate` runs at startup, per workspace, and is idempotent. It acts on a
workspace whose ledger still holds policies that name no engine: the workspace gets
`default_policy_engine`, its policies join it, and a gateway that was governed is attached
to that engine in the matching mode. A policy that was restricted to named agents gets a
new version with `when { ["<agent id>", …].contains(context.launchpad.agent_id) }`
appended to every statement (`policy_scope_migration.py`, journal `policy.scope_baked`);
the earlier versions stay. The pass writes one `policy_engine.migrated` journal row per
workspace. While a workspace still has such policies, no publish path overwrites its
gateway bundle.

### 11.7 Tests and graph

`tests/policy_principal/test_engine_attachments.py` (hermetic): one engine attached to two
gateways with different modes composes two bundles that name the same set and differ only
in `gateway_id` / `gateway_arn` / `attachment.mode`; the interceptor over gateway A
(ENFORCE) refuses what the interceptor over gateway B (LOG_ONLY) passes with a
`would_deny` row, both rows carrying their own `gateway_id`; a detach leaves
`attachment: null`, the Lambda detached and the interceptor passing without a row. The
lifecycle graph (`tests/graph/graphs/policy_principal.yaml`, testing.md §6.7) walks the
same model: engine create → policy publish → attach A (ENFORCE) → attach B (LOG_ONLY) → a
decision per gateway → ingest → detach A → A unguarded. Every edge cites a sentence of
this amendment.

## I9 — eval / canary tokens

**The file is the credential of one replay job and its
token names the job's INITIATOR.** Schema `launchpad.policy.eval-tokens/3`, the spec marker
`replay_identity`, the worker's refusal and the hub's `ended` state are specified in amendment 16.

## I4 — engine data plane

HTTP/1.1 JSON over TCP on the hub host's private IP; one port per shard (`7443`, `7444`). Every
request except `GET /healthz` carries `X-LP-Ts` (unix seconds), `X-LP-Nonce` (uuid) and
`X-LP-Sig = hex(HMAC-SHA256(key, METHOD\nPATH\nTS\nNONCE\nsha256hex(body)))`
(`codec.engine_signature`); ±60 s skew, nonce replay rejected for 5 min, failure = 401
`unauthorized`. Routes (schemas `engine_*.schema.json`):

* `POST /v1/decide` — stage A (agent, stateless, no history) and stage BT (token principal or the
  agent, recorded when `record`) in one call; `decision = allow` iff both allow. `session` is
  `codec.session_key(ws, psid, kind, id)`; the owner shard is `codec.shard_for(session, shards)`.
  A call whose action is temporal-referenced goes to the owner shard with `record: true`; any
  other call may go to any shard with `record: false`.
* `POST /v1/respond` — the `response` / `error` event after the call (RESPONSE interceptor;
  it also runs after a REQUEST short-circuit). `output` is parsed from `result.content[].text`
  JSON (Lambda targets return no `structuredContent`).
* `POST /v1/list-filter` — `tools/list` filtering, read-only.
* `GET /healthz` — readiness after recovery, store epoch, per-workspace set versions.

Errors (`engine_error.schema.json`): 409 `session_invalidated` (temporal set changed) /
`history_lost` (new store epoch) / `set_mismatch` (`have` = engine's version), 400
`bad_request`, 401 `unauthorized`, 503 `unavailable`. Client timeouts: 100 ms stateless + one
50 ms retry on the other shard; 1500 ms owner-shard.

## I5 — engine control plane

JSON lines on the shard's `/run/launchpad-policy-engine/control-<shard>.sock` (0660
lp-policy:lp-policy in the 0750 runtime directory; the hub user is the only member of group
`lp-policy`, so only the hub can connect):
`install{ws, policy_set_version, temporal_set_version, policies[{id, version, mode, stage, kind,
text}], schema, event_schema}` → `{ok, errors[]}`; `authorize_stateless{ws, requests[]}` →
`{ok, decisions[]}` (never records; the simulator uses it); `status{}` →
`{ok, shards[]}`. A failed install leaves the previous set live and is reported (journal
`engine.install` failed, publish answers 409 `policy.engine_install_failed`).

## I7 — audit lines

CloudWatch JSON lines ingested by `services/policy_audit.py` into
`policy_decisions` (columns `stage`, `session_psid`, `event_seq`, `store_epoch`,
`input_keys`; `source: gateway`), idempotent on `decision_id = codec.decision_id(jti,
jsonrpc_id, stage)`. `launchpad.policy.decision` (interceptor) and `launchpad.policy.engine`
(engine — our own audit; the engine's log is pruned; `untyped_fields` on an event recorded
without some of its fields, Amendment 14). Argument **names** only, never values;
never a token or header. **Ingest stamp.** A `gateway` row's `created_at` is the
line's own `ts` (the decision time); the hub's ingest additionally stamps `ingested_at` (UTC, the
hub's clock, set by `ingest_gateway_events` only — a line is never believed for it) so the
ingest lag (rows are expected within 60 s) is auditable after the fact. The audit view of a
`gateway` row adds `ingested_at` and `ingest_lag_ms`. The timeline order is `created_at`
descending.

## I8 — JSON-RPC shapes the interceptor returns

Deny: `{"code": -32002, "message": "Tool Execution Denied: Tool call not allowed due to policy
enforcement [<reason>]", "data": {decision_id, policy_id, stage, reason_code}}` — the message is
Global's exact text (`contracts.deny_message`), so `policy_denials.parse_tool_denial` and the
console `PolicyDenyCard` read it unchanged. Session required: `-32602
"policy_session_required"`. Conflict: `-32002 "ConflictException: the policy session was
invalidated by a policy change; start a new session"`. The interceptor **never raises** (a
raised error reaches the caller with the stack trace under `exceptionLevel=DEBUG`).

## Runtime deny frame (console deny card for gateway denials)

The model sees the gateway denial as a tool error, and the agent package renders no policy
frame of its own. The denial reaches the hub only as the text of the agent's `tool_result`
frame. The hub derives the `policy_denied` frame from a tool result that carries the I8 deny
text (`services/policy_denials.gateway_denial_from_tool_result`, called by
`services/invoke.py` right after the `tool_result` frame; `runtime_policy_denied_frame.schema.json`,
`source: "gateway"`), so Chat renders the deny card. A result without that text yields no frame.
`record_runtime_decision` writes **no** row for `source: "gateway"` (the gateway line is the
system of record) and only forwards the frame.

## Behaviour when the engine is unreachable

* **Tool calls** (the interceptor, the only enforcement point): an unreachable engine is a
  `deny` with `reason_code: engine_unavailable` for governed tools under `ENFORCE` (fail
  closed, one gateway row). Under `LOG_ONLY` the call is allowed and an `error` row is
  recorded. The hub answers the invoke 200 and the agent reports the tool error
  (`tests/policy_principal/test_interceptor*.py`).
* **The hub** asks the engine in two places. The simulator (`policy_bundle.evaluate` → I5
  `authorize_stateless` when `engine_decides`) reports an unreachable engine or a 409
  `set_mismatch` to the caller, never a permit, and schedules one background reconcile.
  The install and bundle path (`policy_engine_sync`, amendment 8) fails the publish and
  keeps the previous set. Nothing in the hub asks the engine on an invoke or a deploy: a
  deploy renders every declared tool and never fails on engine health.

## Interceptor implementation notes (`backend/app/policy/interceptor/`)

Normative for the interceptor are amendment 1 (vocabulary), 2 (request fields) and 3 (check
order, set handshake, time, shared S3 objects) above; this section only records how the interceptor
implements them and the details those amendments leave to the interceptor. Tests:
`backend/tests/policy_principal/test_interceptor*.py` (the `_real_engine` file drives the engine's
binary — the per-worktree release build `make verify` produces, or `LP_ENGINE_BIN` /
`LP_ENGINE_ASSETS`; it skips while no binary exists).

* **Packaging.** Self-contained (stdlib + `cryptography`; `boto3` only inside `handler.py`),
  zipped as is by the `policy-interceptor` bootstrap stage (entry `main.handler`); `codec.py` is
  a verbatim copy of the contract codec and a test pins the bytes and the shared constants.
* **Bundle source (stale-while-revalidate, bounded staleness).** A bundle confirmed
  less than `LAUNCHPAD_POLICY_BUNDLE_TTL_S` (30 s) ago is served as is. Past the TTL the cached
  bundle is still served and ONE background refresh reads `current.json` (and, when it moved
  forward, the new `v<n>.json`), at most one attempt per TTL, so no request ever waits on S3 for
  a TTL refresh. Past `LAUNCHPAD_POLICY_BUNDLE_MAX_STALE_S` (120 s, i.e. refreshes kept failing)
  the request refreshes synchronously and, if the bundle is still that old, denies
  `interceptor_error` (`reason_code: bundle_stale`). A policy change therefore takes effect
  within TTL + one refresh in normal operation and within `MAX_STALE` at worst. The refresh after
  a 409 `set_mismatch` and the cold-start load stay synchronous; a cold Lambda that never loaded
  one denies `bundle_unavailable`; a failed refresh keeps the last good bundle (until
  `MAX_STALE`); a pointer behind the loaded version is never followed unless forced. A
  client-context `GATEWAY_ARN` that is not the bundle's denies `gateway_mismatch`.
  **Keeping the refresh off the decision path.** A Lambda freezes the container the moment
  the handler returns: a background refresh thread spawned at the end of a REQUEST makes no
  progress between invocations, and a 2 ms invocation cannot finish an S3 round trip. Two
  measures follow. (1) The RESPONSE invocation that follows every REQUEST calls
  `BundleSource.settle()` — it joins the in-flight thread (or runs the due refresh on a thread)
  for at most `SETTLE_BUDGET_S` (2 s), off the decision path, so the bundle is fresh for the
  next REQUEST and the request path never fetches while traffic flows; an attempt in flight for
  longer than a TTL counts as frozen and a new one may start; (2) the cold load fetches the
  bundle and the engine key in parallel (one round trip less) and the Lambda's INIT phase
  pre-loads the bundle (`handler.preload()` at import), so the first request's duration does
  not carry the client build and the reads. **Residual (by design):** a container that saw no
  RESPONSE invocation for longer than `MAX_STALE` — idle for > 120 s, or whose last REQUEST was
  denied (a short-circuit never reaches the RESPONSE slot) — pays ONE synchronous pointer read on
  its next REQUEST and fails closed (`bundle_stale`) if that read fails; `settle` is never called on
  the REQUEST path, so the decision latency carries no refresh while traffic flows; the operator may raise `LAUNCHPAD_POLICY_BUNDLE_MAX_STALE_S` (staleness bound vs
  one round trip after an idle gap). Provisioned concurrency removes only the cold-start
  load: a thread frozen between invocations is a Lambda property that provisioned
  environments share.
* **Unknown caller.** An unknown caller is denied only when an `ENFORCE` attachment governs
  the tool. Under a `LOG_ONLY` one it passes with a `would_deny` row, and otherwise it passes
  without a row. Every such row has `reason: unknown_caller` and `ws: unknown` (ingested
  into the default workspace).
* **Token steps.** A missing token on a non-system agent is `principal_missing`, and an
  invalid one `principal_invalid:<verifier code>` (stage `bt`). A token-less system agent is
  its own `AgentCore::IamEntity`. With a temporal policy in the attached engine it has no
  psid and gets `policy_session_required`.
* **`LOG_ONLY`** turns every deny of the check order into a pass with a `would_deny`
  (policy) or `error` (engine failure / conflict) row. Any internal exception: `tools/call`
  is denied `interceptor_error` (and passed where the gateway was already known to be
  `LOG_ONLY` or unguarded; amendment 18 has the rule for the data target); other methods
  pass; RESPONSE passes the gateway response through.
* **Engine failures** other than the 409s (unreachable, over the 100 / 50 / 1500 ms budget,
  5xx, 400, 401) deny `engine_<code>`; `set_mismatch` denies `temporal_set_mismatch`.
* **RESPONSE.** `tools/call` on a temporal-referenced tool with a valid token submits
  `/v1/respond` with the decide call's `principal` / `agent` / `resource`: `kind = error` for a
  JSON-RPC error carrying no `reason_code` or `reason_code: policy` (our own non-policy
  refusals were never recorded and submit nothing) or `result.isError`, else `response` with
  `output` = the first `content[].text` parsed as a JSON object (else `{ok: true}`). A failed
  submit is a diagnostics line; the response is never changed. `tools/list` in `ENFORCE` with a
  valid token is filtered through `/v1/list-filter` over its governed actions and left
  unfiltered on any failure, or (one WARN line) when there are more than 1024 governed actions.
  An engine `errors[0] = policy_evaluation_error` is a decided deny with that reason, followed
  by every other error the engine gave (`policy_evaluation_error: <error>; <error>` — Amendment
  15; `reason_code: policy_evaluation_error`, never retried; its RESPONSE still submits the
  `error` event).
* **Lines.** One I7 `launchpad.policy.decision` line (stage `final`) per decided call;
  `decision_id = codec.decision_id(jti, jsonrpc id, "final")`, or `req:<gateway REQUEST_ID>` in
  place of the `jti` for a token-less call. Non-decision diagnostics use the key
  `launchpad.policy.interceptor` with a fixed vocabulary (`bundle_unavailable`,
  `respond_failed`, `list_filter_failed`, `list_filter_skipped` (WARN: more governed actions
  than the engine's 1024-action list-filter limit — the list stays unfiltered; calls are still
  decided), `internal_error` + exception class, and `bundle_refresh`
  `{mode: sync | background | settle, outcome: loaded | unchanged | behind | failed, ms, version,
  error}` emitted by `BundleSource` after every refresh attempt: `mode` is the path that ran it
  (`sync` = on a REQUEST: cold load, past MAX_STALE or a forced refresh after `set_mismatch`;
  `background` = the thread a REQUEST spawned past the TTL; `settle` = started by the RESPONSE
  invocation), `outcome` whether a new version was loaded, the pointer was unchanged, behind the
  loaded version, or the attempt failed (`error` = the code), `ms` the attempt's duration — so a
  latency measurement tells which path paid an S3 round trip) and are not ingested. No line carries a token, header or argument value (a test fails on a JWS).

## Hub runtime sessions (`backend/app/services/principal_mint.py`)

The runtime holds the turn's token per process (one microVM per Runtime session), so with the
carrier on (`Settings.policy_gateway_interceptor` on, agent not an exempt preset) two
principals must never share a Runtime session. What follows from it:

* **Per-principal runtime sessions.** The Runtime session of a turn is
  `lpp-` + 60 hex of sha256(workspace, agent, caller session id, principal) — stable for one
  principal in one conversation, different for every other principal. The caller (Chat,
  console invoke, `/v1`, the A2A branch) keeps its own session id in requests, responses and the
  chat ledger; each derived id is recorded in `policy_runtime_sessions` under the caller's
  session. Consequence: an administrator continuing a member's conversation gets their
  **own agent context** (short-term memory, tool state,
  idle timer) — the conversation's history in the console stays one thread, the agent's working
  context is split per principal. One in-flight turn per derived session (`409
  policy.session_busy`).
* **Principal identity.** A console user is keyed by `users.id`; the built-in config admin (no
  `users` row) by its username — so renaming a registered user keeps its runtime sessions, and a
  config admin whose username changes starts fresh ones. A person calling through `/v1` is
  keyed like their console session (the same `users.id`).
* **Reserved prefix.** A caller-supplied session id starting with `lpp-` (any case) is `422
  chat.session_id_reserved` on every entrance, with the platform switch on or off.
* **Fail closed.** If the derived-session record cannot be read or written the turn is `503
  policy.session_unavailable` — never a fallback to the shared caller id.
* **Signer failure circuits.** A failed KEY resolution (DescribeKey:
  the one hub key) is remembered hub-wide for 60 s — no path mints and no KMS call is made. A
  failed KMS **Sign** is remembered for 60 s per **(caller path, workspace)**: the interactive
  path (chat / console / `/v1` / A2A turns and the hub's own Gateway calls, `PATH_TURN`) and the
  eval / canary bulk minter (`PATH_EVAL`) each have their own window per workspace, so one
  member's failing eval replay never makes a chat turn token-less and one workspace's failure
  never touches another's (`principal_mint._circuit_check(path, ws)` / `_trip`; `circuit_open`
  reads it). A token-less turn is only ever the consequence of ITS OWN path's failure.
* **Readers follow the conversation** (`services/runtime_sessions.py`, one helper
  `runtime_sessions_for(db, ws, caller_sid, viewer)`). Ending a chat session stops every derived
  session of it; the Chat trace rail and the observability session detail read their spans; the
  observability session list shows them under their conversation (one row, additive
  `runtime_session_ids`) and the trace list maps each trace's session to the conversation
  (additive `runtime_session_id`); the chat memory rail sums their events and records; the
  memory session list names each derived session's conversation (`conversation_session_id`, its
  ledger entry); a passive evaluation over chat session ids reads the derived sessions (the
  caller id only when console messages predate the first derived session by more than 5 s —
  clock-skew slack, since the user message is saved just before the turn records its derived
  session; the cutoff is anchored to the first derived session's `created_at`). Under workspace
  isolation the derived ids are hidden exactly when their conversation or agent is
  (`HiddenAgents.session_ids`, `session_visibility.hidden_session_ids`). Deleting an agent
  forgets its records.
* **Switch toggles.** Turning the carrier ON mid-conversation moves the next turn into the
  derived session (the earlier turns' runtime context stays under the caller id); turning it OFF
  moves turns back to the caller id (the derived sessions idle out; their records remain for the
  readers). While the switch is off, a turn runs in the caller's own session id.

## Hub decisions on the engine (`backend/app/services/policy_engine_decide.py`)

* **One routing predicate.** `policy_engine_sync.engine_decides(db, engine)` is true when
  the platform switch `policy_gateway_interceptor` is on, the engine has accepted a set
  from this hub (`policy_set_seq > 0`), and that set is the hub's current ACTIVE set
  (`engine_state.set_digest` equals `policy_engine_sync.active_digest`; the digest is
  written only by a successful install). Otherwise cedarpy decides.
* **Reconcile.** `policy_engine_sync.reconcile_engine(db, engine)` re-installs the hub's
  ACTIVE set when the stored digest is stale, or when a shard reports another set version
  than `ps-<policy_set_seq>` (an install whose ledger commit failed afterwards). A 409
  `set_mismatch` fails the decision closed and schedules one background reconcile per
  engine per minute.
* **Where it applies.** `policy_bundle.evaluate` hands the simulator's ACTIVE-set
  `call_tool` decision to the engine. Drafts, pinned versions and agent-less requests stay
  on cedarpy. The items are I4 decide items sent through I5 `authorize_stateless` to the
  first shard that answers. A stale hub (409 `set_mismatch`) or no answering shard raises
  `EngineControlError`, never a permit. An evaluation error is the engine's fail-closed
  deny (`errors[0] = "policy_evaluation_error"`), not `no_decision`.
* **cedarpy fail-closed guard.** Off the engine route, a cedarpy decision whose applicable
  set (ACTIVE, drafts or a pinned version) holds a `dialect='dogwood'` row is an
  evaluation error: the simulator answers DENY with `errors[0] =
  "policy_evaluation_error"` and the dogwood stamps as determining. The row is never
  skipped and the answer is never an allow, even when the text happens to parse as Cedar.
  cedarpy never compiles dogwood text (`test_dogwood_cedarpy_guard.py`).
* **Simulator.** `POST /api/policy-engines/{id}/simulate` (policy-engines.md) answers
  `{engine: true, stage_a, stage_bt, final, log_only_would, determining[], errors[],
  trace[], source_set, policy_versions, warnings[]}` from the engine's `replay`, which
  includes temporal rules over `history`, on the ACTIVE, draft or pinned set. Without
  engine routing it answers 409 `policy.engine_not_routed`. Bounds: `input` and each
  history `input` / `output` at most 16 KB of JSON, `history` at most 50 events (422), and
  30 engine simulations per user per minute (429 `policy.simulate_rate_limited`).
  `action: list_tool` answers visibility (`final` = `stage_a`, `list_filter: true`), as the
  interceptor's `tools/list` filter decides it.
* **Tests.** `test_engine_decide.py` covers the items, fail-over, a stale set and
  simulate. `test_engine_parity.py` checks cedarpy against an engine set installed through
  the real install path. `test_engine_routing.py` covers the predicate, cedarpy never being
  asked when routed, fail-closed when the engine is down, the simulate route and the flag
  off.

## Engine publish and the gateway bundle (`policy_engine_sync.py`, `policy_gateway_publish.py`)

* **Engine install (I5).** A publish or a retire compiles the engine's ACTIVE set with the
  Dogwood compiler (`dogwood_compiler`). A stored Cedar row (dialect `cedar`) is rewritten
  with `rewrite_stored_statement` for the engine's copy only; the stored text never changes. The set is
  installed on every shard before the change commits. A set that does not compile is `422
  policy.invalid_statement`. An engine that refuses, cannot be reached or has no binary is
  `409 policy.engine_install_failed`, and the change is rolled back (journal
  `engine.install` failed; the previous set stays live). On success the set is
  `ps-<n+1>`.
  Rewrite notes: a Cedar `principal is Launchpad::Agent` (any agent) becomes `principal is
  AgentCore::IamEntity`, the engine's Stage-A principal type (the agent chain is
  `IamEntity → Agent → Workspace`; `is AgentCore::Agent` would never apply to a tool call
  and the validator rejects it). `in Launchpad::Agent::"<id>"` keeps the `Agent` parent and
  `in Launchpad::Workspace::"<ws>"` the `Workspace` parent. The simulator (`replay`)
  installs the set under the real workspace id, so workspace-named rules decide in the
  simulator as at the gateway.
* **Gate.** Only while `Settings.policy_gateway_interceptor` is on.
* **Gateway bundle (I3).** After a successful install, and after an attach, a mode change
  or a detach, the hub composes the gateway's bundle and writes it with the interceptor
  package's forward-only writer (amendment 7). Inputs: `Settings.policy_engine_endpoints`
  (`<ip>:<port>` per shard) and `Settings.policy_hub_role_arn` (the bundle's `hub_role` is
  its role name). Both are empty by default, and then no bundle is written: the operator
  sets them per environment.

## Console and its API (`routers/policy_engines.py`, `frontend/src/v2/pages/policy/*`)

Everything here is invisible while `Settings.policy_gateway_interceptor` is off. The
routes and fields are listed in `policy-engines.md` §Routes. The policy page is an entry of
the Agents centre's sidebar, after the gateway page (`pages/governance/*`), which shows the
gateway's attachment.

* **Deny card.** One kind, the Gateway tool denial (`policy_denied` frame,
  `lib/policy-deny.ts`). When a tool call is denied, the console shows the card in its own
  language, naming the denying policy (its name, else its id) and the engine stage: Stage A
  (`stage.a`), Stage BT (`stage.bt`) or final. The raw English engine text ("Tool
  Execution Denied: … [Policy evaluation denied due to …]") is collapsed under a details
  toggle (`frontend/src/v2/pages/chat/PolicyDenyCard.tsx`). The facts come from the I8
  `data` where the frame carries them, else from the hub: the `policy_denied` SSE frame
  (`source`, `stage`, `policy_name`, and `gateway_id` / `engine_id` of the deciding
  gateway), the `policy` history row and a Decisions row.
* **Decisions.** The source filter offers `gateway` and `simulate`. Rows of a source that
  nothing writes any more stay readable and render greyed. Gateway rows add the stage, the
  short policy session id, the event sequence and the argument names (`input_keys`, never
  values). Clicking a row opens its detail and, for a `deny` / `would_deny`, the same deny
  card Chat shows.
* **Policies and the editor.** The template picker lists
  `permit_workspace_agents_call_tools` (Stage A; the console substitutes the workspace
  id), `permit_users_call_tools` (Stage BT), `permit_agent_declared_tools`,
  `forbid_tool_for_members` and custom. The first-run hint says to publish the workspace
  Stage-A permit first, then the users permit. The builders emit the canonical form of the
  server templates (`governance-prefill.test.ts`).
* **Per-policy enforcement.** `PUT …/policies/{pid}/enforcement-mode {active | log_only}`
  is the editor's "log only on the policy engine" toggle. An ACTIVE policy is re-installed
  at once, a refusal rolls it back, and the change is journalled
  `policy.enforcement_mode`.
* **Engine health.** `GET /api/policy-engines/{id}/status` reads I5 `status` per shard and
  shows this engine's set (`in_sync` = the hub's last `ps-<n>`). An absent engine is
  `ready: false` per shard, never a 5xx.
* **Dogwood statements.** `dialect: dogwood` on validate, create and update compiles on
  the engine's compiler with the ACTIVE set and is accepted only while engine routing is
  on.
* **Simulator.** `call_tool` only. The console sends the calling agent, the tool input, the
  request time in the display zone and history rows as minutes before the request, and
  renders Stage A, Stage BT, final, determining and the trace. On 409
  `policy.engine_not_routed` it shows the reason.

## Amendment 12 — engine ids, set versions, per-gateway keys and bundle versions, and who may write

The install `ws` is the engine id, set versions are `ps-<n>`, and each gateway has its own
key object and bundle version. Policy names are unique within an engine. A forced engine
deletion retires its policies and retains read-only version and audit history under an
archived owner.

Engine and policy writes need the `policy.manage` permission (granted per user; off for a
new member). Gateway attachment mutations need an administrator. Graph refusal paths use a
member whose `policy.manage` permission was explicitly revoked.

The I1 claims schema carries optional `engine_versions: {engine_id: tsv}` and, required
with it, `generation`. The signed token wire `v` is 1. For a `/3` bundle, REQUEST and
RESPONSE choose the epoch with the trusted bundle attachment's engine id, derive
`psid_for(claims.ws, claims.sid, epoch, generation)`, and then use the usual
identity-bound session key. A token with no entry for the target engine requires a new
turn (`session_invalidated`). Minted maps contain only declared gateways and audience
peers, not unrelated engines. Compact epochs avoid repeated psids, and the 4096-character
wire limit is enforced before a token is returned.

Regression coverage includes live and cached attachment recovery, foreign and cross-region
refusal without writes, per-target endpoint normalization, multiple generated gateway
clients with independent teardown, target-engine session selection, maximum audience token
size, and archived policy history with name reuse.

## Amendment 13 — the principals are a user and a system principal (contract version 2)

A program calls `/v1` with a person's access credential and is that person: the **user**
principal that a console session of the same account is, on channel `v1`. There is no
API-key principal.

* I1: the token's principal kinds are `user` and `system` (`contracts.PRINCIPAL_KINDS`,
  both copies of `codec.py`). A token that claims any other kind is `bad_claims`. The wire
  `v` is 1.
* I4 and the engine: neither the hub's Cedar schema (`schema.cedarschema.json`) nor the
  engine's template (`lp-dogwood/assets/launchpad-template.cedarschema`) has an `ApiKey`
  entity type. A statement that names `Launchpad::ApiKey` or `AgentCore::ApiKey` does not
  validate and does not compile.
* I7: an audit line's `principal.kind` is `user | system | agent | unknown`. **History is
  read as written**: the ingester and the Decisions page take the kind as a string, so a
  `policy_decisions` row or a log line that says `api_key` is listed and shown unchanged.
* The baseline `permit_users_call_tools` is three permits (member, admin, System), and the
  console's prefill builds the same three.
* `contracts.CONTRACT_VERSION` is 2. The hub stamps it on every set it installs
  (`engine_state.contract`).

**A ledger or an engine that still holds the type.**

*A set stamped with an older contract is installed again, once.* A set whose
`engine_state.contract` is absent or older makes `policy_gateway_publish.reconcile` (at
startup and every 300 s) install it again past the CAS (`force`), which compiles it with
the current template, bumps `ps-<n>` and writes the attached gateways' bundles in the
same pass. Until that succeeds the stored set keeps deciding. A failure is logged and
tried again on the next pass. Nothing is installed while `policy_gateway_interceptor`
is off or no set was ever installed. The hub compiles with the engine binary installed
on its host, so the re-install also waits (one warning per pass, nothing installed,
nothing stamped) while that binary is older than `contracts.ENGINE_MIN_VERSION`
(`0.2.0`) or does not answer (`policy_engine_sync.compiler_of_contract`).

Tests: `tests/test_policy_has_no_api_key_principal.py` (the vocabulary, the refusal,
history), `tests/policy_principal/test_gateway_publish.py` (the re-install),
`tests/policy_principal/test_dogwood_compiler.py` (the type does not compile).

## Amendment 14 — a number that cannot be given its declared type

JSON has one number type and Cedar has two, so the engine gives every number of `input` /
`output` the type the action schema declares before a policy reads it
(`policy-engine/crates/lp-dogwood/src/values.rs`):

* **The declared type is followed at every depth.** The engine reads the installed action
  schema: a place declared `Long` (JSON Schema `integer`) holds a `Long`, one declared
  `decimal` (`number`) a `decimal`, through type aliases (a `$ref`), the elements of a
  `Set<…>` and the fields of an object argument (which the generator declares as an entity
  type with a shape). Cedar's `decimal` has four fraction digits (a number with more:
  Amendment 15). Only where the schema declares no number
  type — an argument the tool does not declare, a free-form object — is a number read by its
  writing: an integer is a `Long`, anything else a `decimal`. (An argument declared
  `anyOf` / nullable is read as the member it belongs to: Amendment 15 §1.)
* **An integer in a float's writing is that integer.** `500000.0` and `5e5` where a `Long` is
  declared are the `Long` 500000. This holds below 2^53; from there on a float no longer tells
  neighbouring integers apart, and such a value is written as an integer or has no `Long`
  form. The engine reads a number as the double its text names (`serde_json`
  `float_roundtrip`): that is the number the interceptor, which parsed the caller's text into
  the same double, forwards to the tool.
* **A number that cannot be given its type is never passed over in silence.** A fraction or a
  value beyond i64 where a `Long` is declared, a value beyond ±922337203685477 where a
  `decimal` is called for (or, with no declared number type, a number neither can hold): the
  argument that holds it has no Cedar form. A set or an object with such a number inside has
  none either — short of an element or a field it would be another value — so an argument is
  in the event as it was sent or not at all.
  * `POST /v1/decide` (and `authorize_stateless`, the simulator's `replay`) makes no decision
    on such a call when an installed statement reads the argument (Amendment 15 §8; an
    argument nothing reads is left out and the call decided): `decision: deny`, both stages `deny`, `determining: []` and
    `errors = ["policy_evaluation_error", "<field>: <why>", …]` (at most eight fields, then a
    count; the path — the argument and the fields the schema declares below it, never a key
    of the caller's from inside a free-form object — and a fixed phrase, never the value). No
    policy is evaluated for the
    answer. The interceptor reports the decided deny it reports for a policy that failed to
    evaluate (`reason_code: policy_evaluation_error`; `would_deny` and a pass under a
    `LOG_ONLY` gateway).
  * **History keeps the call.** Where the action is recorded, the request event is written
    (`event_seq` is set) like any other denied request, and `POST /v1/respond` records the
    `response` / `error` event — each without the arguments that have no Cedar form. A rule
    that forbids because something happened still sees that it happened; a predicate on the
    missing field itself cannot match that event (nothing equals a value Cedar cannot hold),
    and an aggregate over that field does not count it.
  * The engine's audit line of such an event carries `untyped_fields`: the arguments it was
    recorded without, by name (`input.cents`, `output.fee` — as `input_keys` names arguments,
    never a key from inside one; at most eight, then a count; absent when there are none;
    `audit_engine_line.schema.json`).
* JSON `null` alone means "not provided": the key is absent (a `null` among the elements of
  an array: Amendment 15).
* **Events recorded by an engine older than `0.2.0`** keep the types it gave them: a `$ref`
  integer and the elements of a `Set<Long>` are decimals there. A temporal predicate that
  compares such a field of such an event with a later call does not match it. The
  difference ends with the rule's window.
* **Which engine.** This is in the engine from version `0.2.0` on, and nothing here holds until such an artifact is installed on the host: the
  hub's code and the interceptor do not carry it. After installing, check the installed
  binary (the installer restarts every shard on it):
  `/opt/launchpad-policy-engine/bin/launchpad-policy-engine version` prints its `"engine"`
  version — `0.3.0` with Amendment 15 (§10). The artifact's file name carries the same number
  (`launchpad-policy-engine-<version>-aarch64.tar.gz`), so it never replaces an earlier one
  in the artifacts bucket.

Why a key is never just left out: the validator refuses a policy that reads an optional field
without `has`, so every cap on an optional number is written
`context.input has cents && context.input.cents > 100000`. With the key gone the guard is
false and the cap lets through exactly the call it was written for; leaving a key out fails
closed only for a required field. Typing matters the same way: were the elements of a
`Set<Long>` handed to Cedar as decimals, `.contains(13)` would never match, and were a number
inside an object argument or behind a `$ref` typed by its writing,
`context.input.memo.account == 13` would not match `13.0`. Tests:
`policy-engine/crates/lp-dogwood/tests/typed_values.rs` (the engine, history included),
`backend/tests/policy_principal/test_interceptor_real_engine.py` (through the interceptor)
and `test_engine_service.py` (the audit line).

## Amendment 15 — the event holds what the schema declares, or there is no decision

Amendment 14 covers a number that cannot be given its declared type. The same root has
other faces: a value handed to Cedar under another type than the schema declares makes `==`
and `.contains()` not match (only an ordering fails closed), a call without arguments needs a
`context.input` all the same, and an answer the engine cannot read must not take the call out
of history. A policy is validated against the action schema, and the engine holds every event
to it. It refuses a call for a value it cannot hold to the schema only where an installed rule
reads the argument (§8).

**1. A value under another JSON type is read as the tool reads it, or refused.** Where the
schema declares a `Long`, a `decimal`, a `Bool` or a `Set<…>` of them, what the caller wrote is
given that type by the rules of pydantic's lax mode — the validation a tool built on it
applies to its own arguments, so the policy decides on the value the tool acts on:

| declared | reads | as |
|---|---|---|
| `Long` | an integer within i64; a float with no fraction (below 2^53); a string of an optional sign, digits and an optional `.0…`, ASCII whitespace around it; `true` / `false` | the integer; 1 / 0 |
| `decimal` | a number; a string of a number (sign, digits, fraction, exponent), ASCII whitespace around it; `true` / `false` | the decimal; 1.0 / 0.0 |
| `Bool` | `true` / `false`; the numbers 1 / 0; the strings `"true"` `"1"` / `"false"` `"0"`, written exactly so | the Bool |
| `String` | a string | itself |
| a string `enum` | one of its values | the enum entity the generator declared |
| `Set<T>` (`T` one of the above, or a set) | an array with no `null` in it | its elements, each read as `T` |

Anything else has no Cedar form of the declared type — `"thirteen"` where a `Long` is
declared, `13` where a `String` is, `"maybe"` for a `Bool`, a value outside its enum, a scalar
where a set is, a `null` among the elements of such a set (the set short of it would be
another set) — and, where a rule reads the argument (§8), the call is the evaluation error of
Amendment 14 (`input.cents: not a Long (a whole number within i64)`). The engine never reads a value pydantic refuses and never
reads it as another value; it is stricter where Cedar has no room (a number beyond its ranges)
and where a tool that is not built on pydantic would read something else: whitespace that is
not ASCII, an underscore among digits (`"1_000"` is 1000 to pydantic and 1 to
`parseInt`), and a word for a flag. pydantic reads `"yes"`, `"on"`, `"t"`, `"y"` as `true` and
`"no"`, `"off"`, `"f"`, `"n"` as `false`, in any casing; a tool that looks at the string itself
takes `"no"` — a string that is not empty — for set, or `"yes"` for something that is not
`"true"`. The engine cannot know which tool it decides for, so a `Bool` is `true`, `false`,
1, 0 or the text of one of those four, in that exact writing (`"True"` is not), and any other
word has no Cedar form. `policy-engine/crates/lp-dogwood/tests/lax_coercion.json` holds the table (scalars,
a list, an enum): the engine's unit test reads its `engine` column,
`backend/tests/policy_principal/test_lax_coercion.py` holds its `lax` column to the installed
pydantic.

What this does not reach — a value there keeps its JSON type (and a `null` in an
array there is "not provided"): an argument the tool
does not declare and a free-form object or array (no rule can read into them); and an
argument declared `date-time`,
`ipaddr` or `duration`, for which the engine can build no Cedar value — an ordering on it is
an evaluation error, **an `==` does not match**.

**A record is an object, and a field declared with several types is read as the member it
belongs to.** An object argument written as a string, a number or an array is `not an
object`. An `anyOf` / nullable field (pydantic's `Optional[bool]`) is a record of
`typeChoice<n>` in the generated schema, one per member, and a rule on its value reads
`….typeChoice0`. A bare value handed over as it was written would never satisfy such a rule.
So the value goes
under a member when it is certain to be that member's, and is read there as that member's
type is read everywhere else (`null` is "not provided", as everywhere):

* one member besides `null` — that one: an `Optional[T]` is read as a `T`, and a value that
  does not fit is unfit as it is for a `T` (`"seven"` for an `Optional[int]`: `not a Long …`).
  When `T` is a type the engine cannot build (`date-time`, a free-form object) the value keeps
  its JSON type, as for a plain argument of that type;
* else the ONE member that could take the value at all.

"Could take" is asked generously. The Cedar schema holds types and nothing else: a member may
demand a `pattern`, a `format`, a `minimum`, an integer `enum`, and the tool's validation
hands a value such a member refuses to the NEXT member that reads it — `"13"` where a
lower-case word or an integer is declared is the integer 13. So between a `String` and a
`Long` a string with a digit in it is nobody's for certain, between a `Long` and a `decimal`
an integer is not, beside a `Bool` a number is not, and beside a member the engine cannot
type nothing is. Then the value has no Cedar form (`not certainly one of the types it is
declared with (anyOf)`): a rule on one member is never answered "not this member" for a
value the tool takes for it. So is an object written as `{"typeChoice0": …}`.

One case is not closed: a `String` member is taken to read strings only, and the Cedar schema
does not say when the tool reads that string member from a NUMBER as well — a `format: time`
(pydantic reads `0` as midnight), or a tool configured to coerce numbers to strings. Beside a
`Bool` or a number member the engine then puts `0` under that member while the tool takes it
for the string one. Closing it without the member's `format` would make every number unfit
where a string or an integer is declared; it needs the format carried into the installed
schema.

`policy-engine/crates/lp-dogwood/tests/union_choice.json` records what the installed pydantic
makes of 40 shapes × 39 values (members with a pattern, a minimum, an integer enum, a uuid, a
date-time and a free-form object among them; `test_lax_coercion.py` keeps it true to
pydantic); the engine's unit test checks row by row that the engine never puts a value under
another member than pydantic, nor as another value.

**2. A string enum is its enum entity.** The generator declares
`{"type": "string", "enum": ["wire", "cash"]}` as an enum entity type, so the only comparison
the validator accepts is `context.input.kind == AgentCore::<tool>_Input_kind::"wire"`. The
engine hands over that entity (a `String` would never equal it), in sets
and inside object arguments too.

**3. `context.input` is always there.** A call that gives no argument (or only `null`s) has an
empty `input` record: `context.input has cents` answers "not there" instead of failing to
evaluate. Without the empty record, such a call would be denied by any `has`-guarded rule, and
a Stage-A rule of that shape would hide the tool from `tools/list` (`/v1/list-filter` asks with
no arguments). A rule that
reads a required argument the call does not give still does not evaluate.

**4. A decimal is never rounded.** A number whose shortest text — what the tool is sent — has
more than four fraction digits has no `decimal` form: `1000.00004` is not the `1000.0` that
passes `greaterThan(decimal("1000.0"))`. This holds where no number type is declared too (a
float there is a `decimal`). Like every value with no Cedar form it refuses the call only in
an argument a rule reads (§8): a cap is not passed by writing more digits, and a tool that
takes coordinates (`31.230416`) nobody wrote a rule on is called all the same.

**5. Every error reaches the caller and the log, and none carries a value.** `errors[1:]` are
`<field>: <why>` lines (Amendment 14) and, for a policy that failed to evaluate, its kind
without Cedar's text: `a policy did not evaluate: integer overflow` /
`…: the event has no attribute \`to\`` / `…: type error: expected datetime, got string` / `a
policy did not evaluate` — Cedar's own messages quote the operands of an overflow and entity
ids. Each kind is listed once. The interceptor puts them all in the reason of the deny:
`[policy_evaluation_error: input.cents: not a Long (a whole number within i64); input.amount: …]`
in the JSON-RPC message and in the decision line's `reason` (within its 2000 characters, on
one printable line, a bracket written as a parenthesis so the `[reason]` reads whole).
`reason_code` stays `policy_evaluation_error`. A path names what the schema declares; beyond
that only an argument of the call (as `input_keys` does) and an attribute the hub wrote — never
a key from inside a free-form object, nor a key of an answer the tool does not declare
(`output` alone). The name of an undeclared argument is the caller's text and is read by
programs (the console finds the denying policy in the reason): it is written with
`A-Z a-z 0-9 _ -` only, any other character as `?` (a `.` too: it separates the fields of a
path). The unfit elements of one set are said once per reason.

**6. What the wire cannot carry is sent as a value Cedar cannot hold** (`interceptor/core.py`
`carried` / `fit`). The engine reads strict JSON, at most 128 levels deep, in at most 1 MiB;
a caller's arguments and a tool's answer are bound by none of that, and the Lambda's parser
reads `NaN` and `Infinity`. An event the engine refuses is a call missing from history, and a
rule that forbids because something happened would stop seeing it. So the interceptor sends
every event: a non-finite number, an integer beyond a double, a string that is not Unicode
text, an array or object more than 64 levels below an argument, and — while the request is
over the body limit — the largest arguments (the tool's answer before the call's own) are
each sent as `1.7976931348623157e308`, the largest double. No Cedar type holds that number
and the engine knows what it stands for, so by Amendment 14 the argument that contains it has
no Cedar form: where a rule reads the argument (§8) a decision is the evaluation error that
names it (`input.text: not carried (not a value JSON can hold, too large or too deeply
nested)`), and a recorded event is written without it, its audit line naming it in
`untyped_fields`. A tool's
text Python's parser cannot read for its nesting is read with the over-deep parts replaced
the same way. A decision is never made on fewer arguments than the call gave: when the names
of the arguments alone exceed the limit the request is sent as it is and the engine's refusal
fails closed; only an event of history then goes without its last arguments, and
the interceptor writes a `respond_reduced` diagnostics line with their number and tells the
engine so (the marker under no name, §9). An argument
whose name is not Unicode text is sent, without its value, under the name written with `?`
in the place of what is not text — and so is an argument of the call that already has that
name.
`engine_client` encodes strict JSON only.

**7. A tool property cannot take the name of a built-in type.** The generator names the type
of a string `enum` (or an object) that several tools share after the property alone, and Cedar
resolves a type name to an entity type first: a property called `Long`, `String`, `Bool`,
`Boolean`, `decimal`, `datetime`, `duration`, `ipaddr`, `Unknown` or `Null` would redefine
that type for every tool of the gateway. `schema::action_schema` refuses such a manifest by
name (a publish fails with the generator's error); a property of one tool alone is named after
the tool and shadows nothing.

**8. A value with no Cedar form refuses the call only where a rule reads the argument.** The property all of the above protects is that a rule decides on what
the tool acts on. An argument no installed statement reads cannot change any rule's answer, so
a value in it that has no Cedar form — of whatever kind: digits, type, enum, a scalar for a
set, not carried — is not an error: the argument is left out of the event and the call is
decided on the rest. In an argument a statement reads it is the evaluation error.
The same rule for every kind: the engine is not the tool's validator, and a refusal that
protects no rule only breaks calls (a `number` with five decimals, a number for a string id).

* **Reads.** A statement reads argument `a` of a tool when it refers to it in any way:
  `context.input.a`, `context.input["a"]`, `context.input has a`, `context has input.a`, a
  field inside it (`context.input.a.b`), its elements (`context.input.a.contains(…)`), or
  `input.a` in a temporal predicate. (`context has input` alone asks whether there is an input
  and reads no argument.) The engine reads this off the text it is given AND off Dogwood's
  rendering of it — what the hub installs is the compiler's rendering, in which that `has` is
  written `context has "input".a` — and a `has` path that starts at `input` and goes on in any
  way that is not a plain name reads every argument. The unit is the argument: a rule that reads `memo.account` reads `memo`,
  and a value with no Cedar form anywhere inside `memo` is the error.
* **Per tool.** A statement's reads count for the tools its action scope covers — the tool, a
  list of tools, `target:<t>` (the tools named `<t>___…`), every tool for `CallTool`, `Mcp` or
  an unconstrained scope — and for every action it names: a temporal predicate reads the
  fields of the events of the action it names. A rule on one tool's `amount` says nothing of
  another tool's.
* **Not certain is read.** A statement that uses `context` or `context.input` as a whole
  (`context.input == …`), names an argument or an action with an escape in the text the
  engine is given (the compiler's rendering has none), does anything else
  with `input` than the forms above, or does not parse, reads every argument (of the tools it
  covers; of every tool when it is not known what it covers).
* **ACTIVE decides.** Only the reads of ACTIVE statements refuse a call. An argument that only
  LOG_ONLY statements read is left out as well, and since what those would have said is not
  known the answer carries `log_only_would: "deny"`, as for a LOG_ONLY statement that failed
  to evaluate, and says why in `errors` — `log_only: <field>: <why>`, a note beside the
  decision (like `authorize_stateless`'s), which the interceptor writes into the row's reason
  (`log_only policy would deny (<field>: <why>)`). An attribute of the principal (written by the hub) with no Cedar form is always
  the error.
* **History and audit do not depend on reads.** A recorded event is written without every argument
  that has no Cedar form, read or not, and its audit line names them in `untyped_fields` (at
  most eight, then a count);
  `errors` names only those an ACTIVE rule reads. An event recorded while no statement read an
  argument stays without it if a statement that does is published later.
* **Where.** The engine works it out from the statements of the installed set when the set is
  installed and when a shard starts (`policy-engine/crates/lp-dogwood/src/reads.rs`); nothing
  is added to the install message, the bundle or the decide request. Publishing a rule that
  reads an argument is what turns the refusal on for it.

**9. A tool's answer is held to the same rule.** An answer is
recorded without a field whose value has no Cedar form (Amendment 14: the tool has run, the
call is history), and a statement that looks back at that field — `…::response{
output.classified: true }` — would read "the answer did not say so": after `"classified":
"enabled"` the rule that forbids sending what was classified lets the mail out. The answer
cannot be refused, so the calls that statement decides are:

* **The mark.** When `POST /v1/respond` leaves a field of `output` out and some installed
  statement reads that field of that tool's answers, the shard remembers it for the session:
  which tool, which field, why, when (`policy-engine/crates/lp-dogwood/src/unread.rs`; a file
  beside the temporal store, written before the event is recorded, kept across a restart; a
  file that does not read is not served). The mark is as old as its event — the store's stamp
  of it, which is later than the clock when the clock stepped back. An answer of which fields went missing on the way — the interceptor had to
  leave fields out to send the event at all, or could read no JSON object from the tool's
  result (plain text, an array, text around the object, JSON that does not parse, no text) —
  is sent with the marker under the empty name (`"": 1.7976931348623157e308`) and marks every
  field of it: which fields it had is not known.
* **The refusal.** A decision that records — the only kind a temporal statement takes part
  in — asks, for each mark of its session, whether an ACTIVE statement that decides THIS
  call names that tool and reads that field, as far back as that statement looks. If one
  does, the decision is the evaluation error of §8: `decision: deny`, both stages `deny`,
  `determining: []`, `errors = ["policy_evaluation_error", "earlier <tool> output.<field>:
  <why>"]` (`earlier <tool> output: not carried …` for a shortened answer). Nobody knows what
  the statement would have said, in either direction: a `forbid … when` would have fired or
  not, a `forbid … unless` likewise.
* **For as long as the statement looks back.** A statement looks back no further than the sum
  of its windows (`within <n><s|m|h|d>`; a window inside a window starts from a moment already
  in the past), read off Dogwood's rendering; a window written in a way the engine does not
  read is "for ever". After that the unread answer is as gone as a readable one. A later
  readable answer does not clear the mark: what the unread one said is still not known.
* **Reads, per predicate.** A temporal predicate — `…Action::"<tool>"::response{ … }` and
  the blocks that follow it — reads the fields it names of THAT tool's answers:
  `output.<f>` and `output["f"]` name a field; anything else done with `output`, a string
  that says `output` and any string written with an escape read every field. The
  statement's own scope says which calls it decides; the tool it decides, and any other
  action it mentions, is not thereby one whose answers it reads (a mail tool answering
  "Sent." refuses nothing for a rule about what a reader said). `output` read outside a
  predicate the engine recognises is read of every action the statement names (§8 "Not
  certain is read").
* **LOG_ONLY, and nobody.** A mark only LOG_ONLY statements read refuses nothing:
  `log_only_would: "deny"` and the note `log_only: earlier <tool> output.<field>: <why>`. A
  field no statement reads is left out and remembered nowhere.
* An output field the tool's schema does not declare cannot be named by a statement and is
  never marked (unless a statement reads every field).
* The signal is in band on purpose: an answer's event names no wire level and gains no
  field, so an engine older than `0.3.0` records it as an ordinary event (§10).

Where a statement reads the field, this rule takes the place of Amendment 14's "a predicate
on the missing field itself cannot match that event".

**10. No engine decides on what it does not read.** The marker of §6 means something only to
an engine that knows it. Three engine versions exist. `0.1.0` takes
`1.7976931348623157e308` for a number outside the decimal range and drops the argument
without a word, so a call whose body it would refuse to read goes through once the marker
is sent to it. `0.2.0` (Amendments 13, 14 and 15 §1–§8) reads the marker. `0.3.0` is the
engine of §9 and of this section. Two things keep an interceptor from an engine older than
it was written for:

* **Wire level, for decisions.** `POST /v1/decide` takes `wire`: the lowest level the request
  needs (absent: 1). The interceptor sends `wire: 2` with every decision that holds the
  marker anywhere in its arguments — its own, or the same number written by the caller. An
  engine answers a request above its own level
  (`policy-engine/crates/lp-dogwood/src/wire.rs` `WIRE`, 2) with 400 `bad_request`; the
  `0.1.0` and `0.2.0` engines refuse the field itself, their request bodies being closed to
  unknown fields. Either way the decision fails closed (`engine_bad_request`). A decision
  without the marker names no level
  and any engine serves it: an upgrade that left the engine behind is not an outage.
* **Not for answers.** `POST /v1/respond` takes no `wire` and no new field. An event recorded
  by `0.1.0` short of the field it drops is still the call in history — which that engine's
  own release never had — and nothing is decided on it that a readable field would not
  decide; `0.2.0` records it as it always did. Refusing the event would be the looser
  outcome. (On a `0.1.0` engine left behind, an answer with a readable `limit: 7` beside a
  field JSON cannot carry is in history, so a rule that permits because that limit was set
  is satisfied. The limit was set.)
* **Deployment.** `scripts/host-update.sh`
  compares the version the installed engine reports with the one the target commit is written
  for, before the checkout moves: an older engine stops the update unless the artifact of that
  version is named (`--engine-artifact <s3-uri|file> --engine-sha256 <hex>`), and the artifact
  is installed (step 9a) before the bootstrap republishes the interceptor
  (`docs/cn/interfaces/deploy.md` §8.1); an EARLIER engine — a rollback that names its
  artifact — is installed after the bootstrap (10a), once the earlier interceptor is
  published. The installer replaces the binary before it restarts the shards, so when it
  fails the update puts the previous binary back: the file never reports a version the
  shards were not restarted on. (When the installer finishes and the binary is not the
  version asked for, the file stays — it is what the shards run — and the update stops.) The
  `policy-interceptor` bootstrap stage itself refuses, before any call, to publish over an
  installed engine older than `0.3.0` (`services/policy_interceptor.MIN_ENGINE_VERSION`; the
  hub's own floor for compiling a set, `contracts.ENGINE_MIN_VERSION`, is about the
  vocabulary of Amendment 13 and stays `0.2.0`); a host with no engine yet (a first
  deployment installs it after the bootstrap) is published to, and
  `scripts/install_policy_host.sh` then stops unless the engine it installed is the one the
  release is written for. After installing:
  `/opt/launchpad-policy-engine/bin/launchpad-policy-engine version` prints
  `"engine": "0.3.0"`.

**Events an older engine recorded** keep what it gave them: an enum is a string
there, a flag written `"true"` a string, a decimal with more than four fraction digits its
rounding. A temporal predicate that compares such a field of an earlier event with a call made
after the upgrade does not match it; the difference ends with the rule's window. Answers an
earlier engine recorded left no mark (§9). The engine artifact is installed first and the
interceptor published after it (§10): a `0.3.0` engine serves an earlier
interceptor — which neither sends the marker nor forwards the errors — and never the other
way round. A rollback of the code keeps the newer engine unless its own artifact is named.

Tests: `policy-engine/crates/lp-dogwood/tests/typed_values.rs` and the `values.rs` /
`reads.rs` / `unread.rs` unit tests; `backend/tests/policy_principal/test_interceptor.py` (the
wire, the reason, the wire level against a stand-in for an engine from before it),
`test_interceptor_real_engine.py` (through the interceptor into the real engine, the taint
rule over every kind of answer, an answer the rule cannot read; against real `0.1.0` and
`0.2.0` engines where `LP_OLD_ENGINE_BIN` names them), `test_engine_service.py` (`tools/list`
filtering), `test_lax_coercion.py`, `test_interceptor_stage.py` (the publishing floor),
`backend/tests/test_host_update_real_run.py` (the engine step of an update).

## Amendment 16 — a replay the platform runs is its initiator's

**The rule.** When the platform replays a conversation, the agent's tool calls and data
queries are judged as the person who started the replay. System presets
(`role_map[*].exempt`, the evaluation worker's own Runtime) and the hub's own
`System::"hub"` principal are exempt (amendment 10). A replay is not.

**Why.** A member holding `eval.run` writes the questions of a dataset. Were a replay
exempt, that member could have any agent they see call a tool the policies forbid them, and
read data they were never granted, then read the answers in the evaluation's results.

**Which replays.** Everything the evaluation worker sends to a tested agent's Runtime through
`strands_eval/jobs_batch._invoke`: an evaluation run replaying a dataset (persona scenarios
included), a round of runtime-canary traffic, the rollouts of an `optimize` recommendation job.

**The initiator** is the caller of the request that starts the replay, read from that
caller's session on the server (`eval_tokens.Initiator.of_request`): `POST /api/eval/runs` and
`/runs/{id}/rerun`, `POST /api/runtime-canaries/{id}/action` with `traffic` (the canary's
creator or an administrator — whoever pressed it, not the creator), `POST
/api/eval/runs/{id}/recommendations`. No request field, dataset item or job field names one:
an unknown body key is ignored, a session's own `launchpad_meta.principal` / `.coa` is dropped
by the worker, and the token file is found by the job's id, never by a key in the spec.

**I1 token of a replay.** `p` = the initiator, exactly the claim of that person's own turn
(`{kind: user, id: <username>, role, user_id?}`; the built-in administrator has no
`user_id`); `ch` = `eval` (runs, optimiser rollouts) | `canary` (canary traffic); `sid` = the
job id — one policy session per job, of that person; `agt` / `aud`, `tsv`,
`engine_versions`, `generation` as for any turn (`principal_mint.claims_for_agent`, the one
place a turn's claims are put together); TTL as I1. Re-issued with `renewed_claims` (every
claim as it was, `sst` = the first `iat`). `principal_token.SYSTEM_PRINCIPALS` = `{hub}`: the
hub cannot sign `System::"eval"` / `"canary"`.

**Interceptor.** A replay's call is a user's call: verified, decided by the engine with
`context.channel` = `eval` | `canary`, `tools/list` filtered. A verified system principal
other than `hub` is refused `principal_invalid` (reason `principal_invalid:system_principal_retired`,
no engine call; `would_deny` + pass under LOG_ONLY, as every refusal). I7 has two optional
fields: `channel` (the verified token's `ch`, null without a token) and `replay_job` (the
token's `sid` on the `eval` / `canary` channel, else null); the ledger keeps them as
`policy_decisions.token_channel` / `replay_job` and the decision view returns both.

**I9 v3 — the job's credential.** `s3://<artifacts>/evaluations/<job_id>/tokens.json`, same
key, readers and bucket Deny:

```
{schema: "launchpad.policy.eval-tokens/3", job_id, written_at,
 token?: <the I1 token above>,
 ended?: {code, message}}
```

The file is in one of two states: it holds `token`, or it holds `ended` and no token. The
initiator's COA access token is never in this file: where the agent reaches COA, that token
is sealed inside the principal token (amendment 18). The job spec carries
`replay_identity: {principal: bool, coa: bool}` (what its turns must carry). `principal` is true while the hub mints tokens for the agent
(`principal_mint.carrier_on`: the interceptor on and the agent not an exempt preset) — with no
engine governing the Gateway nobody's turn carries one; `coa` is `false`: the worker carries
nothing to COA itself (amendment 18).

* **`eval_tokens.prepare`** (before dispatch) checks the initiator, issues the token, writes
  the file and the `eval_token_files` row (`version` 3, the claim set, `needs_coa` — never a
  token). It raises `ReplayRefused` (409) and nothing is dispatched when: nobody is named
  (`evaluation.replay_initiator_unknown`); the account is gone, disabled, expired, has another
  role or user name than the token would say, or — a member — is no longer granted the
  workspace (`evaluation.replay_initiator_inactive`); the token cannot be signed
  (`evaluation.replay_credential_unavailable`); no COA token of that person can be had
  (`evaluation.replay_coa_*`, see `coa-delegation.md`). `eval_tokens.require_sendable` asks
  what can be told without a signature or the identity provider when the request arrives.
* **`eval_tokens.tick`** (the job's watcher: the run poller every 15 s, the canary traffic
  loop at its own poll, the optimiser job's keeper thread `recommendations.keep_credential`
  every 20 s) asks on EVERY poll whether the job may still be sent as its initiator
  (`eval_tokens.standing`, one ledger read) and re-issues the token once the file is `refresh_s` old. The credential ENDS — the
  file becomes `{…, ended: {code, message}}`, the row records `ended`, nothing is issued
  again — when: the initiator may not act any more (the conditions of `prepare`, AND they no
  longer hold the permission the replay was started with: `eval.run` for a run and an
  optimisation, `agents.deploy` for a canary's traffic); their last sign-in is over and the
  job needs COA; or the tested agent was redeployed under the job and now needs what the
  job was not issued — it gained a tool of the COA target, or its Gateway got a policy
  engine (`evaluation.replay_target_changed`: those turns would name nobody; COA refuses
  them one by one, the job is told once). A job that needs no token is watched the same way:
  its row is kept, and its file exists only once ended. A signature or a provider that
  cannot be had right now leaves the old file for the next poll.
* **How long a replay goes on after its initiator may not act: one watcher poll, plus the
  turn already in flight** (whose tool calls the token it started with covers until it
  expires — at most 15 minutes, 5 for a BYOC target). The worker reads the file before
  EVERY turn, so the first turn after the file says `ended` is not sent. A read that fails
  (the bucket did not answer) keeps the last read's word for at most 30 s
  (`CONFIRM_GRACE_S`); after that the turn is refused `evaluation.replay_credential_unconfirmed`.
* **What a replay the hub cut short is called.** The watcher remembers the code it ended a running job's credential with
  (`eval_tokens.ended`, read right after `tick` — the row goes with the job). When the job
  is over and a scenario was in fact not sent for that code, the evaluation run is `failed`
  with `<code>: the replay stopped before it finished — …` as its `error` (`error_code`
  `app_error`, `error_params.code` the code; `evaluation.service.replay_cut_short`), and a
  canary's round of traffic fails its action with the same text
  (`traffic.ReplayJobFailed`, the attempt recorded with what did go out). The scores of what
  had been replayed are kept, and `session_failures` still lists every unsent scenario.
  A credential that ended after the last turn had gone
  out cut nothing short, and a scenario the worker could not send for a reason of its own
  (`replay_credential_unavailable`, `…_unconfirmed`) is one errored scenario of a run that
  went on. An optimisation's job fails on the first rollout that is
  not sent, and the recommendation is `FAILED` with the code.
* **Signing out does not stop a replay that needs no COA token**: the principal token is
  the hub's own signature and does not depend on a sign-in. Such a replay runs to the end of
  its job — the run's wait (`eval_batch_wait_s`, 2 hours by default, 8 at most) — unless the
  initiator is disabled, expires, changes role, leaves the workspace or loses the
  permission. A replay of an agent that reads data through COA ends when the sign-in does.
* **`discard`** at the terminal state, on stop, in the watcher's `finally`: every version of
  the object and the row.
* **The worker** (`strands_eval/principal_tokens.py`, release 1.2.0) puts the parts into
  `payload.launchpad` of every turn exactly as the hub's invoke chain does for a person's turn
  (`principal`; `coa` with `caller.sessionId` = the replayed session, `caller.turn` =
  `replay:<job id>:<nonce>`, `caller.entry` = `replay`). It reads the file before every turn
  (one object read, beside the cancel marker read at the same moment). A part the job needs
  and the file does not hold — no file, another job's file, a `/2` file, a token whose
  `p.kind` is not `user`, an expired part — or an `ended` credential (for a job that needs
  no part too) REFUSES the turn: it is not sent
  (`ReplayIdentityError`; the invocation line carries `failure: identity`, `error_kind:
  identity`, the code and the reason; no retry). There is no token-less turn.
* **Executors.** `executor.require_replay_identity` (both executors, before a job leaves the
  hub): a job that sends turns carries a well-formed `replay_identity` and no `principal_tokens`
  — 500 `evaluation.replay_identity_unstated` otherwise. `RuntimeExecutor.submit` hands no
  replay to a worker older than 1.2.0 (503 `evaluation.worker_outdated`).

**`runtimeUserId`** of a replay = `<agent id>__<initiator's user name>`
(`eval_tokens.runtime_user_id`) — the shape of a `/v1` call and of the console's test invoke.
Not Chat's bare user name: the third-party authorisations a person completed in Chat are bound
to that one, and a replay nobody watches does not spend them. The memory partition is
unchanged (one per replayed session, `replay_partition`).

**What a refusal looks like to the initiator.** At the request: 409 with the code. At
dispatch: the run fails with `<code>: <message>`; a canary's action row and a recommendation
row carry the same text. Mid-job: each unsent scenario is an errored session, `scenario <id>
was not sent: <code>: <message>`, kind `not_sent` in `session_failures`; when every scenario
is unsent the run fails with the first of them.

**Known differences from a person's own conversation.** (1) One policy session per job: a
temporal rule (`formerly …`) sees the calls of all the job's scenarios as one conversation of
the initiator — never more than that person could do in one conversation, but not what each
scenario would meet alone. (2) No mid-turn renewal: a single replayed turn that outlives the
token it started with (15 minutes, less what had passed) loses its later tool calls to
`principal_invalid:expired`. (3) An agent called over A2A by the tested agent still reaches
COA without a user (`agent_to_agent`), as in a person's conversation — and COA
refuses that call (amendment 17). (4) The channel: a replay's token says `eval` or `canary`,
a conversation's `chat` — a policy written for one channel (`context.launchpad.channel`)
does not reach the others; a rule about the PERSON (a role, a user) decides both alike. (5) Which scenarios share a policy session follows how a run is split into
jobs, and that follows the number of evaluators and the budget, not the dataset: under a
temporal rule the same dataset with another set of evaluators can decide differently.
The Evaluation pages do not warn about temporal rules on the gateway; this is a known limit.
(6) "A BYOC agent that reads data through COA is refused" (the table of
`evaluation.replay_coa_unsupported`) cannot happen: a BYOC spec declares no tool, so the
refusal never applies to one. What keeps a BYOC agent from COA is that its role has no
Gateway permission (`agent_iam`); the row is kept for a method that would one day render
Gateway tools.

**A job whose credential has another format.** At startup the hub cancels the job of every
credential row that is not of the current row version and deletes its file
(`eval_tokens.sweep_on_startup`). It fails a run that is still `invoking` such a job with
`evaluation.replay_interrupted_by_upgrade` instead of re-attaching to it
(`service.resume_interrupted_runs`), and resumes a run whose turns were all sent (`waiting` /
`evaluating`). The hub hands no replay to an evaluation worker older than 1.2.0.

**Tests.** `tests/policy_principal/test_eval_tokens.py` (issuance, refusals, re-issue, ended,
sweep, the worker's refusals, the executors), `test_replay_entrances.py` (the three entrances,
forged body / dataset fields, the keeper, the upgrade), `test_interceptor.py` (retired system
tokens refused, a replay decided as its initiator, the line's `channel` / `replay_job`),
`test_interceptor_real_engine.py` (the member's replay denied by the policy, the
administrator's passed), `tests/coa_delegation/test_replay.py` (the COA half).

## Amendment 17 — a call of the COA target is a person's, with that person's token

**The rule.** A data query that does not carry the person's own token is refused. The main
enforcement is COA's: its MCP service refuses a `tools/call` without `coa/user-token`,
whatever its service principal was granted. The interceptor is the second place, and this
section also says what the hub does with it.

**The interceptor's guarantee (REQUEST, `tools/call`, step 0 — before every pass).** A call
whose tool belongs to the COA target (`<LAUNCHPAD_COA_GATEWAY_TARGET>___…`) is forwarded only
when all three hold; otherwise it is denied, `stage` `bt`:

| The call | Answer | `reason_code` | Decision line `reason` |
|---|---|---|---|
| the caller is a role of the bundle's `role_map` (or the hub role with its token), the principal token verifies and names a person (`p.kind` ≠ `system`), and `_meta` holds the key `coa/user-token` | goes on to the check order of amendment 3 (no attachment → passed; attachment → the engine decides it as that person) | — | — |
| no principal token (a peer reached over A2A, code without the carrier), or a caller the bundle does not know | denied | `coa_identity_required` | `coa_identity_required:no_principal` |
| the token does not verify (signature, expiry, another agent's audience, not a string) | denied | `principal_invalid` | `principal_invalid:<code>` |
| a verified SYSTEM principal — `System::"hub"` (the hub calling for nobody) or any other — with or without a user token | denied | `coa_identity_required` | `coa_identity_required:system_principal` |
| a verified person, no `coa/user-token` key | denied | `coa_identity_required` | `coa_identity_required:no_user_token` |

* It holds **in every state of the gateway**: no policy engine attached (`attachment: null`),
  `LOG_ONLY` (never softened to `would_deny` — the mode softens a policy decision, and this is
  not one), `ENFORCE`, an empty set, an exempt caller (a system preset passes every policy
  without a token; that is not an identity at COA). A JSON-RPC batch that contains a COA call
  is denied `batch_unsupported` whatever the attachment. A failure inside the function before
  the rule was applied denies the call (`interceptor_error`), also under `LOG_ONLY`; past the
  rule a COA call keeps the gateway's mode like any other.
* The interceptor checks that the key is THERE; what it holds is COA's to verify (this
  function never reads the token). The sentence the caller reads is fixed text chosen by
  the `noUserReason` the hub wrote into `coa/caller-ref` — built-in administrator, a runtime
  that cannot carry a person's identity, an identity provider that could not be reached —
  and nothing the caller wrote is repeated. The decision line is written with the gateway's
  id, `mode` `ENFORCE`, the engine id when one is attached, the principal the token named and
  — on a replay channel — `replay_job`.
* **Every other tool is decided by the check order of amendment 3.** The rule adds nothing
  to a call of another target.
* **Where it does not apply.** On a gateway without an interceptor the refusal is COA's
  alone, with the same result for the caller. No target named in the function's environment:
  no rule (and both COA keys are stripped from every call).

**System principals that reach COA: none.** The hub's own Gateway client has one `tools/call`
caller, the console's "try a tool" (`routers/tools.py`), which carries the signed-in person;
the asset catalogue sync and the engine sync read `tools/list` only. A replay is its
initiator's (amendment 16). So nothing the product runs for nobody reads data through
COA, and a grant to the service principal in a data domain has no effect.

**Who reads no data** (the data service's side of it:
`coa/docs/cn/interfaces/mcp-service-identity.md` §3a): a turn started by the built-in administrator, a
peer agent reached over A2A, converted bundles and BYOC agents, everybody while the identity
provider cannot be reached, and a deployment whose identity provider is not Keycloak. On a
gateway without the interceptor the platform's plain `zip_runtime` agents read none either
(amendment 18).

**Tests.** `tests/coa_delegation/test_interceptor_identity.py` (every row above in the three
gateway states; the batch; the two failure cases; other tools unchanged),
`tests/policy_principal/test_interceptor_real_engine.py::
test_a_call_of_the_coa_target_is_a_persons_before_the_engine_is_asked` (a replay token issued
by the hub's own path, the real verification, the REAL engine: refused before the engine
without the user token, decided by the engine with it), COA's
`packages/mcp-server/tests/unit/test_end_user_identity.py::TestNoToken`.

## Amendment 18 — the gateway puts the person's COA token on the call

**The rule.** Where a gateway's interceptor is attached, a person's COA token travels
**sealed inside the principal token**. The interceptor alone opens it and writes it onto the
call, and the runtime never holds it. A runtime needs nothing but the principal carrier, so
the platform's plain `zip_runtime` template reads data as the person without a line of its
own. `coa/docs/cn/interfaces/mcp-service-identity.md` §3a describes what COA does with
the token it is handed.

**The claim.** The principal token (claims schema `/4`) may carry one more claim, `coa`,
written by the hub and only for a PERSON's token:

| Shape | Meaning |
|---|---|
| `{"sub", "k", "v", "ref"?}` | `v` = the person's COA access token, sealed; `k` = the id of the gateway's seal key it was sealed with; `sub` = the person's subject at the identity provider as the hub's ledger holds it; `ref` = what COA is shown of the call (`sessionId`, `turn`, `entry` — display fields) |
| `{"why": <reason>}` | the hub had no token to seal: `builtin_admin`, `unsupported_runtime`, `token_unavailable`, `provider_unsupported`, `token_too_large`, `seal_unavailable` |

Sealing is AES-256-GCM (`policy/contracts/codec.seal_token` / `open_token`; the copy shipped
into the Lambda is byte-identical) over the token packed to bytes — its three base64 parts
decoded, header and claims compressed — with a 12-byte random nonce, and additional data
`jti`, `ws`, `agt`, `sub` and `k` of the token it is in: a sealed value copied into another
principal token, beside another subject or under another key id does not open. A renewed
principal token (`renewed_claims`) carries no `coa`; the hub trades a fresh COA token and
seals it again for the new `jti`. With a 2048-bit RS256 token of a person in 2 / 10
/ 20 / 40 groups the whole principal token is 2,301 / 2,381 / 2,482 / 2,664 characters
(limit `MAX_TOKEN_CHARS` 4096, 6144 since amendment 20); one that would not fit is **not** carried another way — the
claim says `token_too_large` and the call is refused with that reason.

**The seal key.** One or two 32-byte objects per gateway under the bundle prefix
(`policy/gateway/<gateway>/seal-keys/<kid>`), never rewritten; the bucket policy keeps every
reader out but the interceptor's role and the hub's role (as for the engine key). The bundle
names the ids the function may open with (`seal.keys`), and the function loads them with the
bundle. Schedule (`services/coa_seal.py`): a new key every 7 days where the bundle is written,
or by `scripts/rotate_coa_seal_key.py`; the hub seals with a new key once it is 180 s old
(every container holds it — the bundle's TTL is 30 s); the key before it is deleted 1200 s
after that (a sealed token lives 15 minutes). **The hub seals only with a key the gateway's
live bundle names** (`coa_seal.published_kids`: it reads the pointer and the bundle, not the
bucket's listing, before it chooses), so a key that exists but was never published — its
bundle write failed, or no bundle was written on that pass — is never sealed with, whatever
its age; such a key is also taken back where the pass that made it can tell. In turn the
function reads the pointer once, the ordinary way, when a verified token names a key its
container does not hold (a container frozen since before the key was published), and only
then refuses. That read follows a pointer that moved forward and never one
that moved backwards; a key it did not bring is remembered as not held for the bundle's 30
seconds — refused without another read — and a sealed value that fails to open for any other
reason reads nothing. No KMS: the function's security group lets HTTPS out to S3 only, so it cannot
call KMS (`coa-delegation.md` §7 says what that leaves open and how it is changed later).

**The interceptor (REQUEST, `tools/call` of the COA target, step 0).** Amendment 17's table
with the third condition replaced:

| The call | Answer | Decision line `reason` |
|---|---|---|
| a verified person's token whose `coa.v` opens with a key the bundle names | `coa/user-token` = the opened token and `coa/caller-ref` = `{agentId: the verified caller, userSub: coa.sub, …coa.ref}` are WRITTEN by the function; whatever the caller sent under the two keys is discarded; then the check order of amendment 3 | — |
| a verified person's token with `coa.why`, or without `coa` | denied, the sentence chosen by `why` | `coa_identity_required:no_user_token` |
| a verified person's token presented by an agent OTHER than the one it was signed for (`agt`) — a declared A2A peer is in the token's audience, so the token verifies for it | denied; nothing is opened and nothing written ("an agent called by another agent does not read data for that agent's user") | `coa_identity_required:no_user_token` |
| `coa.v` does not open (a key the bundle does not name, another binding, altered bytes) | denied | `coa_identity_required:sealed_token_unreadable` |
| no principal token / a system principal / an invalid token | as in amendment 17 | unchanged |

The sealed token is redeemed by ONE agent: the caller the function identified from IAM must
be the token's `agt` — for the hub's role too, whose own call carries a token signed for
`hub`. A token names no second agent that may redeem it, so a peer reads no data for the
caller's user.
`coa/caller-ref.agentId` is that IAM-identified caller, never what a runtime wrote.

On every other call both COA keys are stripped. The function holds no per-person
state between calls, and never logs the token, the sealed value or a key.

**When the function itself fails** (one rule for a single call and a batch): a call of the
COA target is never sent; another target's call is sent on only where nothing is enforced —
`LOG_ONLY`, or no engine attached (`attachment: null`), with one `internal_error` line — and
denied under `ENFORCE` and while the gateway's state is unknown (no bundle read yet).

**The hub chooses the path per gateway** (`coa_seal.for_workspace`): sealed where the hub's
ledger says the gateway's interceptor is verified attached (`policy_gateway_state`, written
after the read-back of `UpdateGateway`); elsewhere no token is sent at all (amendment 19 —
until 1.0.10 a Harness runtime was handed the token itself there). The hub seals for the platform's own
entrypoints — a Harness (both templates) and a `zip_runtime` agent without a code bundle and
not A2A; converted bundles, BYOC and A2A agents get `why: unsupported_runtime`. A turn's renewal and the console's own "try a tool" call are sealed the same way.

**The data target's name is reserved**: the function knows the COA target by
the name in its environment and the hub by `coa_gateway_target`; the console's create and
delete of a gateway target refuse that name (409 `identity.target_reserved`), and where the
hub looks at a gateway's data target a target of that name counts only when it is an
MCP-server target called as the gateway's role at an AgentCore Runtime of this account and
region (`coa_gateway_identity.target_problem`).

**The interceptor is attached by a command and stays** (`coa-delegation.md` §6): the hub never
attaches it on its own; `scripts/attach_policy_interceptor.py` does the whole step, with or
without a policy engine; detaching an engine leaves the function on a gateway that has the
COA target (`policy_engines.interceptor_stays`) with `attachment: null` in the bundle; a
finished deploy writes the gateway's bundle so that the new agent's role is known at once.

**A replay** (amendment 16) carries its initiator's token the same way. The job's credential
file (`evaluations/<job>/tokens.json`) holds the principal token and nothing else in any
state — never a COA token in the clear; the worker's marker says `coa: false`; every re-issue
trades a fresh token and seals it for the newly signed token; `coa/caller-ref` says `entry:
replay` and `turn: replay:<job>`. A replay of an agent that reaches COA is refused where the
gateway has no interceptor (409 `evaluation.replay_coa_interceptor_missing`, before the
provider is asked) and where the token cannot be sealed (`evaluation.replay_coa_unavailable`)
— never sent to be denied call by call. A credential row of another row version ends its
replay at startup (amendment 16).

**Tests.** `tests/policy_principal/test_coa_seal_codec.py` and `test_coa_seal_keys.py` (the codec and
the key schedule), `tests/coa_delegation/test_interceptor_identity.py` (every row above in
the three gateway states), `test_sealed_turn.py` (the hub's side: a turn, a renewal, the
console's call, every `why`), `test_replay.py`, `tests/policy_principal/
test_interceptor_failure_rule.py`, `test_coa_interceptor_attach.py` (the attach step, the
detach rule, the deploy-time bundle, the rotation) and, with the real verification and the
REAL engine, `test_interceptor_real_engine.py::
test_a_replays_sealed_token_is_opened_by_the_interceptor_and_decided_by_the_engine`.

## Amendment 19 — the sealed path is the only path

Since 1.0.10. Amendment 18 left one case in which a runtime held a person's COA token in
the clear: a Harness on a gateway without its interceptor. That case is removed, with
everything that served it.

**What is gone.** The hub no longer puts a token into `payload["launchpad"]["coa"]` or into
a `_meta` it writes; a renewal no longer has a `coa` entry (`renew = {turn, principal}`); the
runtime's carrier no longer holds a user token or knows the key `coa/user-token`; the
evaluation worker reads ONE credential out of a job's file (a `coa` entry in it is not
looked at, and a job whose marker says `coa: true` is not sent — worker 1.3.0).
`coa_delegation.Delegation` cannot be built holding a token without a gateway to seal it
for, so no later change can hand one on by accident.

**A gateway without its interceptor reads no data, and says why.** The hub asks the
provider for nothing. The reason is the word `interceptor_missing`, stated in both places a
reader could find it:

| Where | What |
|---|---|
| the principal token | `coa: {why: "interceptor_missing"}` (a person's token only) — read by an interceptor that is in the request path although the hub's ledger does not know it: it refuses the call with that reason |
| `payload["launchpad"]["coa"]` of the Runtime request | `{tools, gateway, caller}` with `caller.noUserReason: "interceptor_missing"` — never a `token`. The carrier writes `caller` as `coa/caller-ref` onto the calls of the data target at that gateway; COA refuses them (`coa.identity.no_user`) and names the reason |

The word is one of `_COA_STATED` (the reasons the interceptor repeats from a claim) and has
its sentence in `COA_REASON_SENTENCES`, in COA's `_NO_USER_HINTS` (the same sentence) and in
the console (`v2.chat.dataIdentity.reason.interceptor_missing`). It comes before the reasons
about the caller: the built-in administrator and a runtime that could not be served are told
`interceptor_missing` on such a gateway — what an administrator can change first.
`GET …/gateways/{id}/policy-engine` says `data_identity.path: "sealed" | "none"`.

**The principal token is taken out of the request payload.** It holds the sealed token and,
for its lifetime, lets the agent's role read data as the person, so it is treated like the
token it holds. The carrier removes `payload["launchpad"]["principal"]` (and a renewal's
`renew`) from the payload object when the turn starts: the entrypoint, the memory hooks and
anything in the runtime that logs or traces the payload never see it. It stays where it
must: in the request body AgentCore delivers, and in the carrier's per-turn state. What
bounds it there is I1 and amendment 18: only the agent it was signed for redeems the sealed
token, it lasts 15 minutes (5 for BYOC), and the sealed value opens only with the gateway's
seal key.

**What AgentCore itself records.** "Never logged" is a statement about this product's code.
AgentCore keeps no record of a request's content by default, and does where an operator has
its `APPLICATION_LOGS` delivered: for an agent's runtime the request payload, with the
principal token in it; for the gateway the request it sent on, with the person's COA token
the function wrote (measured); for the data service's runtime that same request. The last
two are read, refused at the attach and shown to an administrator
(`coa-delegation.md` §7, "What AgentCore records of the call the token is on"); a delivery
on an agent's runtime is not looked for.

**An environment that upgrades.** Nothing changes where the interceptor is attached, and no
agent is redeployed: a carrier deployed earlier is sent no token and writes none; it leaves
the principal token in the payload object, as before, until the agent's next deploy. Where
it is not attached nobody reads data after the upgrade, so the upgrade list asks the operator
at its start gate to confirm that the read-only check passed, and to attach first where it
does not (`integration/deploy/upgrades/1.0.10.json`; a confirmation by a person, not a check
the upgrade command runs).
The evaluation worker is published again once.

**Tests.** `tests/coa_delegation/test_guard.py` (on a gateway with its interceptor: neither
token, nor the sealed value, in a log record, a ledger row, an answer, a stream event or a
trace field of the Runtime request; the static guard over the functions that handle them,
which fails on a name no function carries), `test_interceptor_output.py` (the interceptor's
lines and answers on every path, a policy's stop after the token was opened included), `test_carrier.py` and `test_renewal.py` (the runtime's
side), `test_turn.py` and `test_sealed_turn.py` (no interceptor: nothing traded, the reason
in both places; the ledger and the gateway disagreeing), `tests/policy_principal/
test_eval_tokens.py` (the worker's one credential, and nothing of it in the worker's log or
in another field of the request it sends).

## Amendment 20 — the person's COA token is encrypted for the data service before it is sealed

Since 1.0.11. The data service's side is `coa/docs/cn/interfaces/mcp-service-identity.md` §3a
("A token sealed for this runtime"); the operations are `coa-delegation.md` §7.

**Why.** Amendments 18 and 19 keep the token out of the runtime. They do not keep it out of
what records a request after the interceptor wrote it: where an operator has AgentCore
deliver the gateway's `APPLICATION_LOGS`, or the data service runtime's, each data call's
request is in the log with the person's token in the clear (measured on the 1.0.10
candidate). 1.0.10 recognises that state and refuses to attach. This amendment makes what
is recorded there unusable.

**What changes.** Where the attach step recorded the data service's KMS key for a gateway
(`policy_gateway_attachments.data_key_arn`), the hub encrypts the token under that key and
seals the result — the *envelope* — where it sealed the token (`services/coa_data_seal.py`,
called from the one place a token is sealed, `coa_seal.sealed_claim`: a turn, a renewal, a
replay's credential and the console's own tool call all pass it):

```
coa.v  =  seal( lpe1 . b64url(json(context)) . b64url(KMS CiphertextBlob) )
context = { lp:use: coa-user-token/1, lp:agt: <agt>, lp:sub: <digest of coa.sub>,
            lp:jti: <jti>, lp:exp: <exp> }          — the KMS encryption context
plaintext = the token as `codec.packed_token` packs it, at most 4096 bytes
```

The claim's shape is unchanged (`{sub, k, v, ref}`), the gateway layer is unchanged (same
key, same binding), and **the interceptor's decision code is unchanged**: it opens its layer
and writes what it finds under `coa/user-token`. What it finds is the envelope, which only
the data service's runtime role can have KMS decrypt. The envelope is three canonical
base64url segments, so the gateway layer's packer stores the ciphertext as bytes.

**The rules the hub keeps** (each has a test, below):

| Rule | Why |
|---|---|
| The key is named by its ARN — the one the attach step recorded — and KMS's answer must name that key (`KeyId`); otherwise nothing is sealed | An alias can be pointed at another key by somebody who could not touch this one; the hub never resolves one |
| KMS not answering, refusing, timing out, answering for another key or without a ciphertext: nothing is sealed, the claim is `{why: seal_unavailable}` and the interceptor refuses the data call with that reason. A token that packs to more than KMS takes is `token_too_large` | "The token cannot be sealed" is a refusal, never the clear token sealed instead |
| A key recorded for a gateway stays: attaching again without the option, detaching and attaching leave it. Only `--forget-data-key --apply` clears it, and that is journalled (`coa.data_key.forgotten`) | A gateway that sealed for the data service once does not quietly go back |
| `--forget-data-key` is refused while AgentCore delivers the application logs of the gateway or of the data service's runtime, as attaching is, and when that state cannot be read — unless the operator says they looked (`--application-logs-checked`, which counts only where the state could not be read and is journalled); the check compares the recorded key with the one it is given (`--coa-user-token-key`, the ARN the data service's stack names) | Going back to a clear token must not put it into a record; a hub that encrypts under another key than the data service's reads nothing, and that is found by the check, not by a person's question |
| The key is the environment's: while ANY gateway of the hub has one recorded, a gateway without a key gets nothing sealed (`seal_unavailable`; the hub's log says `data_key_missing`) and the check reports it, asked to require the key or not. `--forget-data-key --apply` forgets the key on every row that holds one | The ledger also says "attached" when a policy engine is attached to a gateway in the console, which records no key: a gateway made anew and attached that way would have had the clear token sealed for it until the attach step ran |
| The attach step probes the key before it changes anything (one `kms:Encrypt` of random bytes, for the real use, under a context whose expiry is 0) and records it BEFORE the ledger says attached | The first token sealed for the gateway is already encrypted for the data service; a key this host cannot use stops the step |
| Nothing logs the token, the bytes handed to KMS, the ciphertext or the envelope; a failure is a line with the key's last characters and KMS's error code | The request of a KMS call holds the plaintext |

**The host's permission.** The key is the data service's (COA's MCP stack). Its policy gives
decryption to the data service's runtime role and lets the account's IAM policies give
`kms:Encrypt` to this host's role alone; the host template's statement
`EncryptUserTokensForTheDataService` is the other half: `kms:Encrypt` only, only with
`lp:use` in the context, only on a key that carries `alias/launchpad-coa-user-token-<env>`.
The alias bounds the statement and nothing else — the back end names the ARN. The role has
no other KMS action: it cannot decrypt what it encrypted, make a data key or a grant, or
move the alias (`infra/tests/test_host_role_escalation.py`).

**The principal token is larger, and so is its limit.** KMS's ciphertext is 214 bytes
longer than its plaintext (measured), which in the token is about 600 characters. Under the
old limit that would have refused people in fewer groups than before, so `MAX_TOKEN_CHARS`
is 6144 since this amendment (both copies of the codec — the interceptor verifies with the
same constant and is published before the hub that mints with it — and `maxLength` of the
job credential's schema; the evaluation worker does not read the schema, so it is not
published again for this). The limit is still a limit: a person in more groups than fit is
refused, `token_too_large`. Measured with the real codec, groups of 15 characters, a
console turn with the smallest other claims a turn has:

| | groups that fit |
|---|---|
| before (no envelope, 4096) | 85 |
| the envelope under the old limit | 55 |
| since this amendment (the envelope, 6144) | 155 |

A real turn's other claims are longer and all three numbers smaller by the same amount (the
first was estimated at about 50 on a deployed environment); their order is what the test
pins. Sealing a token too large in the clear, or dropping some of its groups, is not done:
the first puts it back into the logs, the second changes what the data service authorises by.

**Which form the data service takes** is its own switch (`userTokenForm` of the service
identity's control item, written by an operator: absent or `either` — a clear token is
still verified; anything else — sealed only). The hub does not read it. During an upgrade
the data service takes both; the upgrade's finish gate switches it to sealed only, and from
then on a hub that seals the clear token (an older release, a forgotten key) reads no data
and is told so.

**Who is stopped, and who is not.** With a key recorded, whoever reads the gateway's or the
data service runtime's application log, whoever holds the gateway's seal key and a
principal token (the interceptor's role, a reader of the key prefix, a job's credential
file plus the key), and whoever can change nothing but an agent's code, holds an envelope:
it does not decrypt for them, and it does not reach the data service from them — a runtime
may call the data service through the gateway only, the interceptor discards the keys a
runtime writes, and where the interceptor fails (times out, raises, is throttled, cannot
take the request, answers out of shape) the gateway refuses the call (measured on a
deployed gateway for both kinds of target; AgentCore's documentation does not promise it,
so it is measured again before every release).

**Not stopped: replay.** It takes both of these.

1. A request that reaches the data service as the gateway's role without this product's
   interceptor in between:

   | Operation | Needs |
   |---|---|
   | take the interceptor off the gateway, or change the gateway's target | `UpdateGateway` / `UpdateGatewayTarget` on this gateway |
   | another gateway without an interceptor, with the same gateway role, its target the data service's runtime | `CreateGateway` and `iam:PassRole` on the gateway role (the runtime's resource policy knows the role, not the gateway) |
   | change the interceptor function's code or configuration | `lambda:UpdateFunctionCode` / `UpdateFunctionConfiguration` on it |
   | change the gateway bundle (`policy/gateway/…` in the artifacts bucket): another public key for principal tokens, another seal key | write access to that prefix |
   | change the data service runtime's resource policy | `bedrock-agentcore:PutResourcePolicy` |
   | change the gateway role's trust policy | IAM write access |

2. A live envelope: an application-log delivery of the gateway or of the data service's
   runtime, read; or the gateway's seal key and a principal token; or an interceptor
   changed to keep what passes it.

In this product those are an account administrator, the console host's role and whoever
can run a command on the host, and the deployment identity (it runs commands on the host).
Such a caller is taken for the person for the envelope's lifetime — at most 900 seconds
from the mint, and 60 seconds after the person signed out or was disabled — with any tool
and any arguments, any number of times. Another person, a later time or a rewritten expiry
is refused. **Another agent is not a barrier for this caller**: `coa/caller-ref.agentId` is
theirs to write, and copying the original passes; `lp:agt` keeps an audit line from naming
another agent than the hub sealed for, and catches an interceptor that took one agent for
another. Before this amendment the same callers held the clear token, which replays the
same way and is also good elsewhere. The owner accepted this window (2026-12-10) on three
conditions: this table, the gateway's refusal on a failing interceptor measured before every
release, and the check after the attach still comparing the function's code and
configuration.

**An account administrator can still come by a clear token**, each way on CloudTrail:
rewrite the key's policy (`kms:PutKeyPolicy`); change the trust policy of the data service's
runtime role; or run code as that role without changing either — a runtime created with it
(`iam:PassRole`) or the data service's runtime given another image (`UpdateAgentRuntime`).
A fourth way goes through the hub instead: have it encrypt under a key of the
administrator's own — move this environment's alias onto that key (`kms:UpdateAlias`; the
host role's statement is bounded by the alias, not by the key) and record the key for the
gateway (the attach step's `--coa-user-token-key`, journalled as `coa.data_key.recorded`,
or the ledger row itself). It cannot be done quietly: the data service names its own key
and refuses every such envelope (`user_token_sealed_invalid`), so from that moment nobody
reads data through the gateway.
Every decryption is on CloudTrail as well, with the context: which principal token, which agent.

**What is not changed.** Amendments 17–19 hold as they are: no token, no call; a gateway
without its interceptor reads no data (the envelope is inside the gateway's seal and nothing
else opens that); what a runtime writes under the two keys is discarded; a sealed value
opens only inside the principal token it was made for; only `agt` redeems. The principal
token in an agent runtime's request payload is what it was — a credential only the agent's
own role can redeem, with the person's name, role and session readable in its claims — and
now holds no clear token for anybody who opens its seal. The attach step's refusal of a
gateway whose application logs are delivered is not changed either: that log also holds
each call's whole response, the data that was read.

**An environment that upgrades.** The data service is updated first and takes both forms.
The host stack is updated in place once (the statement above). The host's update publishes
the interceptor with the new limit before the back end. The attach step is given the key's
ARN and records it — from that moment the hub seals envelopes, without a restart. No agent
is redeployed and the evaluation worker is not published again. The finish gate switches
the data service to sealed only. Taking either side back: the data service first to
`either`, then the hub; or the hub first told to forget the key, then the data service
(`coa-delegation.md` §7).

**Tests.** `tests/coa_delegation/test_data_seal.py` (the envelope opened the data service's
way; every way KMS does not do it; an answer for another key; the key that stays; the
probe; which keys may be recorded; the limit in both codecs and the schema; the groups
that fit), `test_data_seal_leaks.py` and `test_guard.py` (the token, the bytes handed to
KMS in every spelling, the ciphertext and the envelope in no log record, ledger row,
answer or other field of the Runtime request; the static guard lists
`services/coa_data_seal.py`), `tests/policy_principal/test_data_key_attach.py` (the attach
step, the check, the command that forgets), `tests/test_attach_interceptor_script.py` (the
host wrapper), `infra/tests/test_host_role_escalation.py` (the host's one KMS statement).
End to end with both products' code, a real Keycloak and a key service on loopback:
`tests/e2e/oidc-local/delegation.py`.

