# Users and ownership — who created what

The contract between the console accounts (`users`) and the resources they create. It has
two layers. Every user-managed resource records its creator (§1–§6: upstream #261 in the
#263 column shape, plus the CN extras of §4; upstream #259's `/v1` API key does not exist
here, §3). Workspace-level visibility (`resource_visibility` = `shared` | `isolated`, §7)
is built on exactly these columns. Nothing in §1–§6 filters by creator except the member
rules listed under "CN extras".

## 1. Columns

Every stamped table carries the same two nullable columns:

| column | type | meaning |
|---|---|---|
| `created_by` | `VARCHAR(32)`, indexed, **not a FK** | the creating console principal's `users.id` — the ownership key. NULL for the config admin and the auth-disabled operator (no `users` row), for system presets, discovered runtimes, bootstrap / seeded resources, and for a row whose creator could not be resolved. A deleted account leaves its id behind on purpose: the dangling id is how a key knows its creator is gone. |
| `created_by_name` | `VARCHAR(64)` | the username at creation, display only. NULL only when nothing is known (a row without a creator, system paths). |

Stamped tables (`core/db._CREATOR_COLUMN_DDL` is the authoritative list):

| table | stamping point | NULL creator when |
|---|---|---|
| `agents` | `POST /api/agents` (caller) | system presets (`system_key`), discovered runtimes (`method=discovered_runtime`), an owner that resolved to no account. No Harness convert route exists in the CN build. |
| `chat_sessions` (CN extra) | the first turn of a session: Chat console and the console's test invoke → the signed-in account; `/v1` invoke / invoke-stream → the account of the access credential | a row written without a creator |
| `managed_memories`, `memory_stores` | `POST /api/memory/resources` (both rows); `POST …/{id}/adopt` records the adopter's **name only** (`created_by` NULL — the memory pre-existed) | bootstrap / default store (no row), seeded |
| `identity_providers` | `POST /api/identity/connections/{oauth2,api-key}` | system providers (no row), a row whose stored creator was `""` |
| `eval_datasets` | `POST /api/eval/datasets`, `…/upload`, `…/from-sessions` (sync and 202 job — the job payload carries the caller), a pipeline run's output dataset (the run starter, not the pipeline's creator), the evaluation-assets materializer (the plan's approver) | appends leave the target's creator alone |
| `eval_runs` | `POST /api/eval/runs`, `POST /api/eval/online/{id}/reports` | scheduler-started runs |
| `eval_pipelines` | `POST /api/eval/pipelines` | — |
| `online_eval_configs` | `POST /api/eval/online` | canary-owned configs |
| `eval_evaluators` | `POST /api/eval/evaluators` (judge / derived / code), the evaluation-assets materializer (approver) | builtins are not rows |
| `runtime_canaries` | `POST /api/runtime-canaries` | — |
| `resource_creators` (side table) | `creators.record / lookup / forget` for kinds without a ledger row | **no kind registered in the CN build** (evaluators are ledger-backed here); kept with upstream's API so an AWS-only kind plugs in unchanged. Workspace-scoped; purged with the workspace. |

`services/creators.py` is the one helper: `Creator.of(identity)` / `Creator.of_request(request)`
→ `(user_id, name)`; `stamp(row, creator)`; `fields(row)` → `{created_by, created_by_name}` for
every response; `Creator.owns(row)` (a `users.id` match — a principal without a row owns nothing
by id); `reject_client_creator(payload)` → 422 `validation.creator_not_settable` (dict-body
routes only — a pydantic request model such as `AgentSpecRequest` refuses the key itself as
422 `validation.invalid_request` with the same sentence in `detail[].msg`).

**Never client-settable.** `AgentSpecRequest` refuses a posted
`created_by` / `created_by_name` with 422; open request models (datasets, pipelines, …) ignore
the keys. Either way the server-derived creator wins.

## 2. Migration (`core/db._migrate_creator_columns`, additive, idempotent)

* Adds `created_by` + `created_by_name` (+ `ix_<table>_created_by`) to every table above where
  missing; the `resource_creators` unique index comes with it.
* **Atomic per table**: the ADD COLUMN(s), the re-point and — for `agents` —
  the owner copy + `DROP COLUMN owner` run in one transaction, and the re-point is data-driven
  (rows whose `created_by` has a value while `created_by_name` is empty), so a half-migrated ledger is
  finished on the next start, never skipped; the agents copy is gated on the `owner` column
  still existing, and a row that has both columns is never overwritten.
* **A creator column that holds a user name** is re-pointed once, in four tables
  (managed_memories, memory_stores, identity_providers, model_providers), guarded on
  `created_by_name` being absent: username → `created_by_name` (`""` → NULL); `created_by` ←
  the `users.id` whose `username_key` matches case-insensitively, NULL when no account has that
  name (config admin, deleted account); adopted managed memories get `created_by = NULL`.
* **An `agents.owner` column** is copied the same way (`river`, `system` and
  `aws-discovery` record no creator) and then dropped (`ALTER TABLE agents DROP COLUMN owner`).
* A second startup, or a ledger that already has `created_by_name`, changes nothing; a ledger
  without a `users` table records names only. Tests: `tests/test_creator_migration.py`
  and the generic round trip in `tests/test_ledger_migration.py`.

## 3. `/v1` API keys — none

There is no `/v1` API key (upstream #259 binds one to its creator): a program calls `/v1` as a
person, with that person's access credential (`docs/cn/interfaces/api-access.md`).

* `X-Api-Key` is not read, and there is no API-key route, service, model, Chat inspector
  panel or policy-simulator principal. `/v1` answers `401 auth.missing_token` /
  `auth.invalid_token`.
* What holds in place of "a key lives only while its creator may hold it": a credential is its
  account's and is checked on every use (account active and not expired, the session epoch,
  the grant to its environment, 7 days, 3 idle days); whatever ends the account's sessions
  ends its credentials, and an ended credential is deleted, never disabled
  (`api-access.md` §2, §7).

## 4. CN extras

| extra | rule | code |
|---|---|---|
| `/v1` access credentials | a person lists and revokes only their own (an administrator may ask for everyone's with `?everyone=true` and revoke any) | another person's credential → 404 `api_access.not_found` (never 403) |
| Chat sessions (list and every by-id route) | `GET /api/chat/{id}/sessions` shows a member their own sessions: `created_by` = their `users.id`, or — a row without a creator — `created_by IS NULL AND actor_id = username`; administrators every session. Chat sessions are personal **in both visibility modes**: `…/history`, `…/memory?session_id=`, `…/sessions/{sid}/stop`, `…/sessions/{sid}/turns/{n}/stream` and a `POST /api/chat/{id}` naming an existing `session_id` all resolve the row through the one helper `routers/chat._session_for` → `session_visibility.require_own`; a session with no row yet is open. The same rule decides who may continue a conversation through `/v1 …/invoke[-stream]` and the console's test invoke (§7 "Entrances that send a turn") | hidden session → 404 `chat.session_not_found` (the same envelope an unknown id gets; the reattach 409 `turn_not_yours` is reachable only on a readable session) |
| Conversation content | What was said to an agent, what it answered, a tool's input and output — anything a session id or a trace id resolves to — is read by the member who opened the conversation and by an administrator, **in both visibility modes**: the observability session / transcript / trace details, previews and on-demand scoring, the Chat page's trace rail, and the Memory page's per-user reads all ask the chat-session predicate (`session_visibility.hidden_session_ids`). Lists do not carry another member's conversation. See §7.1 | 404 `observability.session_not_found` / `observability.trace_not_found` / `chat.session_not_found` / `memory.actor_not_found` (never 403) |
| Memory record delete | `DELETE /api/memory/records/{id}` is admin, or the member **whose own memory it is** — an actor `<agent>__<their username>`, whoever created the agent. Another person's actor reads as missing before the ownership check; an unscoped actor is an administrator's | 403 `memory.record_forbidden`; another person's actor 404 `memory.actor_not_found` |
| Agent redeploy / delete | creator-or-admin (`require_agent_creator`); discovered runtimes detach for any `agents.delete` holder; presets keep `refuse_system_mutation`. **NULL creator → administrator-only**: an agent whose creator is unknown (config-admin-created, an owner that resolved to no account) can be re-published or deleted by administrators only — a **CN deviation** from upstream #263, where a NULL creator means "platform resource, open to everyone"; here a NULL creator is an administrator's for every kind (§8) | 403 `agent.forbidden` `{agent_id, created_by, created_by_name}` |
| Approval grants | `PATCH /api/users/{id}` accepts `workspace_ids` (the same full replacement as `workspaces`; both at once → 422) so `{status: "active", workspace_ids}` approves and grants in one call; the console's approve dialog sends it. The body is `extra="forbid"`: an unknown / mistyped key (`expire_at`) is 422 `validation.invalid_request` for the whole patch instead of being silently dropped; the 4xx matrix (422 schema · 400 `users.invalid_status` / `invalid_role` / `invalid_permissions` / `invalid_workspaces`, `auth.weak_password` · 404 `users.not_found`) is pinned by `tests/test_users_patch_validation.py` | 400 `users.invalid_workspaces` for unknown ids |

The Cedar `Agent.owner` attribute (`policy-backend.md`) carries
`created_by_name` (the username).

## 5. UI

V2 console: a **Creator** column where a list has room (agents, memory resources,
pipelines, experiments) or a sub-line under the created/updated cell
(datasets, canaries, online configs, tasks), plus a row in every detail summary
(`v2.common.creator`, `creatorLabel()` in `v2/format.ts` — "—" when unknown).

## 6. What workspace visibility builds on

* The `created_by` column + index on every table in §1 and the `resource_creators` side table.
* `Creator.of(identity)` / `Creator.owns(row)` for the viewer; `creators.fields()` on every
  response (the UI renders it).
* The two member rules in §4 are the only creator filters outside workspace visibility: the
  `shared` default keeps them, and `isolated` extends the same predicate shape (`own | NULL
  creator | current admin's`) to the other kinds.
* Tests: `tests/test_resource_creators.py`, `tests/test_chat_session_visibility.py`,
  `tests/test_creator_migration.py`, `tests/test_users_approval_grants.py`,
  `tests/test_agent_ownership.py`, `tests/test_memory_record_delete.py`.

## 7. Workspace visibility (upstream #262 / #263)

**The setting.** `Workspace.settings["resource_visibility"]` = `shared` (default; absent or
unknown reads as shared) | `isolated`. `GET`/`PUT /api/workspaces/{id}/settings/visibility`
(ADMIN, `WORKSPACE_EXEMPT`); `set_mode` reassigns the JSON so the policy keys in the same column
survive. Re-read with the workspace row on every request — no cache, no data migration.

**The rule (verbatim from upstream).** A member in an isolated workspace sees a row whose
`created_by` is NULL, their own `users.id`, or the id of a user whose *current* role is
`admin`. Admins (and the config admin, `user_id` None) see everything. A dangling creator id
(deleted account) matches none of the three → admin-only. A hidden id answers the kind's
existing not-found on every route; the one refusal that addresses a NAME, not an id — the
agent create's duplicate-name `409 agent.name_exists` — is unavoidable for a hidden holder
(the name invariant is workspace-wide, agents.md §4.4) and masks the id instead:
`detail.agent_id: null`.

**The helper.** `services/visibility.py`: `Viewer(user_id, filters)` with `Viewer.ALL`,
`Viewer.of_request` (cached on `request.state.viewer`; `filters` is True only for a non-admin
in an isolated workspace), `require_viewer` (FastAPI dependency),
`viewer_for_account` (what a `/v1` access credential sees: its account's CURRENT visibility,
`routers/public_api.Caller.viewer`), `sees(viewer, db, created_by)` ≡ `clause(viewer, column)`,
`require_seen`, `hidden_aws_ids` (the `resource_creators` side table, empty in CN) and the CN
`hidden_ledger_ids` (a kind's own `created_by` column — managed memories).
`services/agent_access.py`: `agent_in` (workspace + visibility; deleted reads missing unless
`include_deleted`), `agent_clause`, `agent_visible` / `require_agent_visible`,
`hidden_agent_ids` / `hidden_agent_names`, `HiddenAgents` (actors `<agent>__<human>`,
namespaces, span `service` via the observability resolver, ledger session ids, registry record
ids, `mentions(payload)`), `check_pins` (memory pins; redeploy
checks only pins ADDED vs the stored spec). `check_pins` also covers skill bundles attached
without a Registry record (`hidden_skill_paths`: an `agent-skills/<id>/<name>/` path that an
agent hidden from the caller carries and no agent the caller sees does — such a bundle has no
row of its own, its path lives in the specs of the agents it was attached to; a Registry
skill record's bundle is shared for read and never hidden).

**Choke points (each takes `viewer: Viewer = Viewer.ALL`; only routers pass the request's).**
`evaluation/routers._dataset_in` / `_run_in` / `_visible_evaluator` / `_require_cloud_visible`
(a cloud copy follows its local rows: hidden only when every row is hidden),
`pipeline_routers._pipeline_in` / `_check_output`, `online.get_config` / `list_configs` /
`_visible_row` (a canary-owned arm follows its OWNER's creator) / reports /
results / `online_quality`, `canary_routers._canary_in` / `_eligible_agent` /
`_visible_dataset`,
`memory_ownership.require_managed` / `hidden_ids`, `agent_names.claim_agent_name` (the 409 names the holder only when
visible). Internal callers (deploy pipeline, resume, workers, purge, presets, the pipeline run
thread, the deploy-job catalog re-validation) keep the default.

**Agents (upstream #263).** Every `/api/agents/{id}*`, `/api/chat/{id}*`, `/api/jobs/{id}`
(deploy job payload `agent_id`), `/v1` route, `live-agent-card`,
`/api/eval/agents/{id}/log-streams`, eval run / online config / canary create,
observability (`HiddenAgents`, incl. the
CN trace rail `GET /api/traces/{session_id}`), memory console actors, local-registry A2A
records (`HiddenAgents.record_ids`), Connection `referenced_by`, memory used-by, the
policy editor's agent picker, the overview tiles. Cross-module mutations (recommendation
accept / inputs, canary actions other than `verdict` / `cleanup`) require the
agent — for a canary BOTH arms — visible.

**CN decisions.** The member rules of §4 (own `/v1` access credentials, own chat sessions) hold in both
modes and are not widened; `isolated` adds the agent layer on top. Policies and
`policy_entities` stay shared (governance; `enforce` stays explainable). The local registry's
MCP / skill records, gateways and Connections stay shared for READ (a record's content
mutations are creator-or-admin — §8). The visibility 404 is evaluated
before `policy.denied` (403). No convert / inbound-auth routes exist in CN.

**UI.** V2 workspace detail: `VisibilityCard` (Segmented shared / isolated, discard / save,
hint per mode) + a summary row and list tag (`VisibilityTag`); agents discovery
`already-managed` reason.

**Tests.** `tests/test_visibility.py` (from upstream #262, CN fakes for the memory / cloud-store
backends), `tests/test_agent_visibility.py` (from upstream #263, minus convert / inbound-auth),
`tests/test_visibility_cn.py` (policy ordering, canary arms, route policy, overview assets).

**By-id surfaces.** Chat sessions are personal in BOTH modes: every by-id chat route (`GET
…/history`, `GET …/memory?session_id=`, `POST …/sessions/{sid}/stop`, `GET
…/sessions/{sid}/turns/{n}/stream`, and `POST /api/chat/{agent}` with an existing `session_id`)
resolves the row through `routers/chat._session_for` → `session_visibility.require_own` (own
session, or any as an administrator) and answers another member's session `404
chat.session_not_found` under `shared` as under `isolated` — a session open under
`shared` would let a member end an administrator's live session, read its memory rail and
append turns into it. The reattach `409 chat.turn_not_yours {author}` is reachable only on a
session the caller may read, when that turn was sent by a different account (an administrator's
turn in a member's session, or the reverse); another member's session is 404 before any turn is
looked at. The observability surfaces follow the same predicate **in both modes**
(§7.1):
`own_clause` / `may_list` / `hidden_session_ids`, the one definition the chat list uses too,
gates `GET /api/traces/{sid}` and the observability session / trace details, and the
observability `traces` / `sessions` lists drop the rows (`observability.session_not_found` /
`observability.trace_not_found`). A session with no ledger row has an unknown owner and stays
open to whoever holds the id — the row-less residual, precisely: sessions the hub never saw (direct AWS callers, eval replays) have no row, so stop / reattach answer 404, history is empty, the memory rail reads only the caller's OWN actor partition, and a `POST` continues the AWS runtime state only for a holder of a ≥33-character, class-checked id. Matrix: `tests/test_chat_session_ownership.py` (route ×
role × mode), `tests/test_permission_matrix.py` (`chat_sessions.update` = 404 for another
member in both modes).

**Entrances that send a turn.** The rule above is
asked on every entrance that sends a turn — the console's chat route, `/v1 …/invoke`,
`…/invoke-stream` and the console's test invoke (`POST /api/agents/{id}/invoke`) — and no
entrance takes the memory partition from the request body. Both are the caller's own,
on every entrance:

* **Whose conversation.** `services.invoke.own_session` — the predicate of this section by the
  caller's facts (`session_visibility.opened_by`: the account behind the console session or
  the access credential) — is asked by each entrance before anything else about the session,
  by `chat_stream` before its `meta` event (the event that makes a recorder write), and first
  of all inside `invoke_agent_text` / `invoke_agent_events`, the one chain every entrance ends
  in. Another person's conversation is `404 chat.session_not_found` in both modes, before the
  agent's status (api.md "Refusal precedence") and any runtime call; nothing is written. A
  turn that names no person (an internal caller) is not asked.
* **Whose memory.** Neither body takes `actor_id` (an unknown key is 422, as on the chat
  route). The bare actor of a turn is `chat_ledger.turn_actor`: the actor of the conversation
  it continues, else the sender's username; the partition is its scoped form
  (`<agent>__<actor>`). So a person's `/v1` turns, test invokes and Chat conversations with
  one agent share that person's partition, two people never share one, and a conversation
  never spans two (an administrator's turn in a member's conversation runs under the
  member's, as on the Chat page).
* **Every entrance records the conversation.** A conversation nobody recorded would have
  no owner to ask about. The test invoke's turns
  are ledgered as a `/v1` turn is (`source: console`, the sender as creator), so the
  conversation is its opener's from its first turn and is listed on their Chat page. What
  is left of the row-less residual above is a session the hub never saw (a direct AWS
  caller, an evaluation replay): its first turn through any entrance makes it the sender's,
  in the sender's own partition.

Tests: `tests/api_access/test_turn_is_the_callers.py`.

**Replays the platform starts.** A fourth kind of turn reaches an agent's
Runtime without passing an entrance, and names no person: the evaluation worker replaying a
dataset — an evaluation run's scenarios (a persona scenario's turns included), the traffic
of a runtime canary, the rollouts of a prompt optimisation. All of them are sent by one
function of the worker (`strands_eval/jobs_batch._invoke`). The runtime template
files a turn's memory under the actor as is: under one fixed actor, every replay of every agent
with long-term memory would read and write ONE partition — a replayed agent would recall what
earlier replays of any agent had filed (a dataset can be made from members' conversations), an
evaluation's outcome would depend on the replays before it, and the purge that goes with an
agent (`<agent id>__`) would never reach it. The rule, in one place
(`services/strands_eval/replay_partition.py`, shipped into the worker):

* **One partition per replayed session**: `<agent id>__replay-<16 hex of the job
  id>-<runtime session id>` (`replay_actor`). A replayed session is a conversation with
  somebody the agent has not met: it recalls nothing of another session, another run,
  another agent or a person, and nothing it files is found by anybody else. Inside the
  session the agent keeps what it always keeps (the snapshot, the turn events, what the
  extractor files from its earlier turns), so an evaluation still exercises the agent's
  memory — what it does not measure is what other replays left behind.
* **Nothing in a job names a partition.** The hub states which agent the target is
  (`target.agent_id`); the worker derives the rest. A job that names a Runtime without the
  agent, or carries `target.actor_id`, is refused by both executors before it is dispatched
  (`evaluation.replay_target_unscoped`) and by the worker before the first turn — never
  sent to a shared partition or left to the template's own fallback (`default` /
  `default-user`), which no platform request reaches: the worker's and the hub's request
  builders refuse an empty actor.
* **It goes with the job, and with the agent.** When a job's watcher lets go of it
  (finished, failed, stopped, resumed; an evaluation run, a canary's traffic, an optimise
  job) the hub deletes what the job's replay partitions hold — S3 first, so a queued
  extraction finds its turn event gone and files nothing, then the long-term records and
  the extraction-job rows — and again 2 and 10 minutes later for a turn that was still
  being answered (`services/replay_memory.py`; fail-soft, in-process: a restart in between
  leaves such a late write under the agent's prefix until the agent is deleted; a job that
  cannot be purged ends the pass, the jobs after it wait for the next one, which walks them
  from another end). The job's
  prefix only FINDS the partitions; each is deleted by its own name, and only if the name
  is a replay partition. Deleting the agent covers its replay partitions like every other
  one.
* **Never a person's — neither equal to one nor under one.** The human part of a replay
  partition is at least 57 characters; a user name is at most 32, so no account can be
  named like one and the memory pages show it to no member as their own (an administrator
  sees it while it exists). A user name could still BEGIN like a job's prefix
  (`replay-<16 hex>-` plus up to eight characters fits the user-name rule), which would
  put that person's own partition under it. Two things keep the purge off such a person:
  the console never hands out a user name that begins with `replay-`
  (`users.derive_username`, `RESERVED_USERNAME_LEADS`; the identity provider's application
  form is the other product's and is not changed — a name it lets through is fitted here),
  and the purge deletes by exact partition name, so a partition under the prefix that is
  not a replay partition is left and reported, whether an account of that name exists or
  not.
* **An older worker is handed no replay.** A worker older than 1.1.0 ignores
  `target.agent_id`; the runtime executor refuses to send it a job that replays (`503
  evaluation.worker_outdated`) until the republished worker is serving — read from the
  newest snapshot that reached AWS, not from the preset row. Scoring existing sessions is
  not held back.
* **The shared replay partitions.** The partitions named exactly `launchpad-eval` and
  `launchpad-experiment-traffic` in every workspace and managed store
  (`services/replay_memory_retired.py`): turn events and session snapshots, long-term
  records, extraction-job rows. Every bootstrap LISTS what they hold — counts, partition
  names and S3 prefixes, no content; one line when they are empty — and deletes nothing.
  They are deleted only by the one bootstrap run whose environment carries
  `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete`, exactly (anything else lists; it is not a
  setting), after the operator has seen the list; that run prints the list, then what it
  deleted. A name an account carries is never deleted — a member is shown the unscoped
  partition that IS their user name. Repeatable.

Known limits, none of which lets anybody read another's memory: (a) the purge looks in
the store the agent's spec pins NOW; a replay against a version that pinned another store
(a canary's candidate, a redeploy mid-job) leaves its partitions in that store until
somebody deletes the store — one partition per session, recalled by nobody; the agent
teardown has the same limit. (b) A replayed agent's A2A calls leave, in each PEER, one
`<peer id>__a2a__<context>` partition per replayed session, which stays until the peer is
deleted — as for every other caller of a peer. (c) An agent whose protocol is A2A cannot
be replayed: the worker sends the HTTP body, the A2A server answers a JSON-RPC
`-32600` error without starting a turn, and the scenario fails with that error; nothing is
filed anywhere. (d) BYOC code decides its own partition (architecture.md, BYOC).

A replayed session has no ledger row, so the row-less residual above applies to its
id. `runtimeUserId` is not part of this — it selects the workload token, not a
memory partition. (It is the replay's initiator's on the agent,
`<agent id>__<user name>`, and the replay's tool calls and COA reads are that person's:
`policy-principal-contracts.md` amendment 16.) Tests:
`tests/evaluation/test_replay_partition.py`, `tests/test_retired_replay_partitions.py`.

`GET /api/policy-engines/{engine_id}/entities` is MEMBER and lists the visible agents: policy
authoring needs them and ids are not secrets.

### 7.1 A member's conversation is private in both modes

Workspace sharing decides who sees an agent, a dataset, a run; it does not decide who reads
what somebody said to an agent.

**The rule.** One predicate (`services/session_visibility.py`), asked in both modes: a ledger
chat session — opened at the console or through `/v1` (the account of the access credential) — and the runtime
sessions derived from it are read by their opener and by an administrator. A row without a
creator (a conversation the built-in administrator opened — it has no account — or a row
written without one) is its first actor's and an administrator's.

| surface | another member's conversation |
|---|---|
| `GET /api/observability/sessions/{sid}`, `…/transcript`, `POST …/{sid}/evaluate` | 404 `observability.session_not_found`, before any telemetry query |
| `GET /api/observability/traces/{trace_id}` | 404 `observability.trace_not_found` (a trace id does not name its conversation: the trace is read on the server and refused for the conversation it belongs to — nothing of it is answered) |
| `GET /api/observability/sessions`, `…/traces` (and `?session=`) | the rows are absent |
| `POST /api/observability/session-previews` | the row reads `available: false, reason: "not_found"` |
| `GET /api/traces/{sid}` (Chat page) | 404 `chat.session_not_found` |
| `GET /api/memory/actors`, `/extraction-jobs`; every memory route keyed by an actor or namespace | another person's actor is absent / 404 `memory.actor_not_found` (memory-backend.md) |
| `POST /api/eval/datasets/from-sessions`, `POST /api/eval/pipelines/{id}/run` | skipped as `not_found`, never read: a dataset item IS the conversation |
| `GET /api/eval/agents/{id}/log-streams`, `GET /api/eval/log-sessions` (the task wizard's session pickers; `q` quotes the matching log line) | the rows are absent, in every workspace's ledger — the second one reads any log group the caller names |

**Reads behind a permission.** The reads of three pages are behind what
their sidebar entries ask for (`core/route_policy.py`, `any_of` rows — a member passes holding
any one): observability `agents.deploy | eval.run` (the six GETs and the previews), evaluation
`eval.run | agents.deploy` (every `GET /api/eval/**`), memory `memory.manage | agents.deploy`
(every `GET /api/memory/**` and the record search), and the policy decisions `policy.manage`.
A business user is answered 403 `auth.permission_required` (`detail.any_of`). Holding the
permission opens the route, never another member's conversation. `GET /api/traces/{sid}`
stays `MEMBER`: the Chat page reads the caller's own conversation with it.

**What the people who build and evaluate read, and what they do not.**

* they read: the dashboard's aggregates; their own conversations in full; runtime sessions no
  person opened at the console (an external caller of the runtime) under the telemetry
  rules of `services/observability_access.py`; the replays THEY started (§7.3 — an
  evaluation run's replayed scenarios do not "follow the run": a replay
  is its initiator's); evaluation runs, datasets and online-evaluation results (scores —
  and the judges' explanations about their own conversations and replays);
* they do not read: the session and trace details, transcript, previews and on-demand scoring of
  conversations other members opened — spans included, there is no content-free view of
  them; other people's memory on the Memory page, and deleting it; turning another member's
  conversation into a dataset (from the trajectory list or a pipeline) — an administrator
  does that, and the dataset is then shared like any other.
* §7.2: a member's evaluation covers the member's own conversations,
  and the judge's text about anybody else's is not shown to a member.

**Not filtered.** The evaluation worker, online evaluation and the job threads call the
services (`Viewer.ALL`, no guard); `/v1` has no read route; the built-in administrator is an
administrator. Matrix: `tests/test_conversation_privacy.py` ({shared, isolated} × opener,
another business user, `agents.deploy`, `eval.run`, administrator account, built-in
administrator); `tests/test_default_member_permissions.py` and
`tests/consistency/test_surface_consistency.py` hold the route table and the sidebar together.

### 7.2 An evaluation covers the conversations of whoever starts it

A member holding `eval.run` has the evaluators judge the
conversations THEY opened; judging everybody's is an administrator's to start. The
evaluation worker, the online scheduler and the job threads read unfiltered — the
scope is fixed one layer up, where the hub decides which sessions a worker is handed, by
the identity of whoever started the work.

**Who is asked.** For a request, a snapshot of the caller
(`session_visibility.reader_of_request`: account id, human actor, administrator or not).
For work that outlives its request — an online configuration scanned every tick, an
evaluation-plan generation — the creator's identity WHEN IT RUNS
(`reader_of_creator`): no recorded creator is an administrator's; an administrator
reads everything; a member reads their own; an account that is gone, disabled or expired
reads nothing. A caller that names nobody (`reader=None`) is a member nobody is.

**What a member's evaluation may read** — one allowlist,
`session_visibility.evaluable_session_ids`: the ledger conversations the reader opened (the
own-session predicate of §4, console and `/v1`), the runtime sessions derived from them, and
the sessions of the replays THAT READER started (§7.3 — otherwise every replayed
session would be "nobody's conversation" and anybody's to judge). Another member's conversation
or replay, the built-in administrator's, a session no ledger row claims and an id that does
not exist are dropped alike — the answer does not tell which it was.

| entrance | a member | an administrator |
|---|---|---|
| `POST /api/eval/runs` with `session_ids` (and the re-run of one) | the named sessions that are theirs; none → 409 `run.no_own_sessions` | all named |
| `POST /api/eval/runs` with `lookback_hours` | their own conversations with the agent in the window, from the chat ledger (the telemetry is not asked); none → 409 `run.no_own_sessions` | the telemetry's sessions in the window |
| `POST /api/eval/runs` with `log_source` | 403 `run.log_source_admin_only` (a log source holds no ledger conversation) | allowed |
| a dataset replay | not narrowed: it reads no conversation | — |
| online evaluation: `POST /api/eval/online`, `PATCH`, `…/resume`, `POST …/reports` | 403 `auth.forbidden` (`ADMIN` in the route table); `…/pause` and `DELETE` are creator-or-admin | allowed |
| the online scheduler (`online_scheduler._scan`, `_dispatch`) | a configuration a member created samples that member's own conversations; a queued sample that is outside the creator's scope when it is dispatched is settled unread | everybody's |
| `POST /api/eval/runs/{id}/recommendations` | evidence = the run's sessions that are theirs (`result.scope.left_out` names the others); none → 409 `recommendation.no_own_sessions` | all |
| `POST /api/observability/sessions/{sid}/evaluate` (SCORE NOW) | it scores the ONE session the caller is reading, so the read rule of §7.1 decides (their own conversation, or a session no ledger row claims that the telemetry rules let them read); another member's is 404 | any |
| the evaluation-plan wizard's seed conversations, the task wizard's session pickers | the same allowlist | all |

The run row records what was allowed: `session_scope {mode: own | all, requested,
evaluated}`. `evaluation.service.plan_run` — where the worker's sessions are resolved —
applies the allowlist itself, whatever the route in front of it did. A runtime canary's arms
(`online.owner_of(name) == "experiment"`) are not an evaluation somebody asked for: they
keep scoring the traffic the canary routes, whoever created the canary.

**What a member reads of an evaluation that covered other members' conversations**
(`evaluation/privacy.py`; one an administrator started, a canary's arm, a run that records
no `session_scope`). Who may open the evaluation at all is §7.6 — its starter, the evaluated
agent's creator, an administrator; this is what such a reader is then shown. The reader's
denylist of §7.1 decides — a session the member may read on the observability pages keeps
its text here:

| read | stays | withheld (`withheld: "other_members_conversation"`) |
|---|---|---|
| `GET /api/eval/runs/{id}/results`, the cases of `/runs/compare` | every row's score and label, the session ids | `explanation`, `error_message`, the extraction check's answer excerpts |
| a run payload's `insights`, `GET /api/eval/online/{id}/reports/{batch}` | a cluster's name, count and percentage, the session ids | the `description`, `subCategories` and `fix_recommendation` of a cluster that includes such a session; that session's own lines |
| `GET /api/eval/online/{id}/results` | the per-evaluator aggregates and series; a recent row's score and label | the row's `explanation` and `error` |
| `GET /api/eval/runs/{id}/recommendations` | status, provider, scope | the recommended text (`result`, `final_prompt`); accepting or revising it is 403 `recommendation.withheld` |

An administrator reads everything; so does the member whose conversation it is. Datasets
follow §7.1: making one from other people's conversations is an administrator's, and the
dataset is then shared. Tests: `tests/test_evaluation_scope.py`.

**Masked references in run payloads.** A visible run may
NAME rows the viewer cannot see — an administrator's run on member A's dataset or agent
is visible to member B (admin creator) and must not carry `dataset_name` / `agent_name` while
B's own reads of those rows answer 404. Every run payload (`GET /api/eval/runs`, `GET
/api/eval/runs/{id}`, create / stop / recheck responses) goes through
`evaluation/routers._runs_out(db, ws, viewer, runs)` — the one choke point, never a per-route
mask: a referenced local dataset hidden by `hidden_ledger_ids`, a cloud store hidden by
`_hidden_cloud_ids` (a `cloud:` run) or an agent in `agent_access.hidden_agent_ids` keeps its
**id**, has its **name nulled** and is flagged in the additive `hidden: {agent: bool, dataset:
bool}` (every key always present; all false for admins, the creator, a shared workspace and a
viewer who sees the rows). The V2 task list / detail render `v2.common.hiddenRef`
(已隐藏（对你不可见）) for a flagged reference (`tasks.ts: sourceLabel / agentLabel`) and never
the literal null. Evaluator ids are opaque (`cust_…`) and carry no name. The run response is
`additionalProperties: true` in the eval OpenAPI slice, so the field does not change the
committed snapshot (`tests/contract/openapi_eval_snapshot.json`); the key set is pinned in
`tests/contract/test_eval_response_shapes.RUN_OUT`. Tests: `tests/test_visibility.py::
test_isolated_run_masks_the_names_of_rows_the_viewer_cannot_see`,
`frontend/src/v2/pages/tasks/TaskDetail.test.tsx`.

Observability boundary: in both workspace visibility modes,
members must first establish current-workspace provenance for trace/session records.
An unknown external runtime is not a creator-NULL local resource. Lists and all by-id
readers (including transcript, preview and scoring) reject unassignable records; the
existing owner/private-session rules still apply to attributable records. Exact runtime
service aliases are used for access, not the looser display-name resolver. Administrators
retain account/region-wide diagnostics. This is an application access boundary, not
physical log isolation by environment; dashboard aggregates remain account/region-wide.

### 7.3 A replay is read like a conversation of the person who started it

This goes with the rule that a replay ACTS as its initiator
(`policy-principal-contracts.md` amendment 16): the tested agent calls the tools that
person may call and reads the data COA grants that person, so what the replay said and
what came back — the agent's answers, every tool's input and output, what a judge wrote
about them — holds what THAT person may see. It is read by the initiator and by an
administrator, in a `shared` workspace as in an `isolated` one. Were a
replayed session "nobody's conversation" that followed the run's visibility, a member
could write a dataset, have somebody with more rights replay it, and read the answers.

**The ledger.** `replay_sessions` (`models/ledger.ReplaySession`,
`services/replay_sessions.py`): one row per Runtime session a replay sends turns in —
`session_id`, workspace, agent, job, `owner_kind` (`eval_run` | `canary` | `optimize`) and
`owner_id`, and the initiator (`created_by` = `users.id`, `created_by_name`). Written in
ONE place, `eval_tokens.prepare` — the step every replay job passes before it is
dispatched — so a replayed session never exists without its row: a run's planned
scenarios (persona scenarios included), a round of canary traffic, and an optimiser's
rollouts, whose session ids the hub names in the job (`spec.rollout_sessions`,
`epochs` × prompts: ids a worker made up would be in no ledger, and nothing could say whose
they were; a job that names none is not prepared — 500 `evaluation.replay_sessions_unplanned`
— and the worker raises rather than make one up when a named list runs out). With each of
them, the sessions the tested agent's declared A2A peers run in when it calls them
(`replay_sessions.peer_session_ids`: the generated code's own derivation,
`sha256("<session>|<peer runtime ARN>")`; peers of peers are not known to the hub). A recorded
session keeps its first initiator (`record` never re-assigns). `created_by` NULL — the
built-in administrator's replay, one whose creator is unknown — is
an administrator's, never "everybody's". Rows stay until the workspace is purged.

**One predicate.** `session_visibility.others_session_ids` — the denylist §7.1
asks everywhere — is "the conversations the caller did not open AND the sessions of
the replays the caller did not start"; `evaluable_session_ids` / `evaluable_universe` —
the allowlist of §7.2 — keep only the caller's OWN replays. A replay row wins over a
ledger conversation of the same id. Nothing else decides who reads a replay, so every
surface that asks the predicate is covered:

| Surface | Route / reader | For anybody but the initiator and an administrator |
|---|---|---|
| Observability: traces list, sessions list | `GET /api/observability/traces`, `/sessions` | the row is absent |
| Observability: one session, its transcript | `GET /api/observability/sessions/{id}`, `…/transcript` | 404 `observability.session_not_found` |
| Observability: one trace | `GET /api/observability/traces/{id}` | 404 `observability.trace_not_found` (a payload that names the session) |
| Observability: previews | `POST /api/observability/session-previews` | `available: false, reason: not_found` |
| Observability: score now | `POST /api/observability/sessions/{id}/evaluate` | 404, before any read |
| Chat page: trace rail and every by-id chat route | `GET /api/traces/{session}`, `routers/chat._session_for` | 404 `chat.session_not_found` |
| Sending a turn under the id (Chat, console test invoke, `/v1`) | `invoke.own_session` → `session_visibility.replay_guard` | 404 `chat.session_not_found`, nothing sent or recorded |
| Memory page: events by session | `GET /api/memory/events` | 404 `memory.actor_not_found` |
| Memory page: the replay's own partition (`<agent>__replay-…`) | every memory read | administrators only — not even the initiator (it is deleted with the job) |
| Evaluation: a run's results (judge explanation, error text, extraction excerpts) | `GET /api/eval/runs/{id}/results`, `/runs/compare` — `evaluation/privacy.py` | text withheld (`withheld: "other_members_conversation"`); scores, labels, counts stay |
| Evaluation: insights of a run | every run payload's `insights` | a cluster that includes such a session loses its text |
| Evaluation: recommendations | `GET …/recommendations`, accept / revise | withheld, 403 `recommendation.withheld` — also for a recommendation an OPTIMISER somebody else started wrote, whatever its evidence sessions (`privacy.Reader.owners`) |
| Evaluation: starting a recommendation from a run | `POST …/recommendations` | the replay is left out of the evidence; nothing of the caller's own → 409 `recommendation.no_own_sessions` |
| Evaluation: a passive run over named sessions or a window, online evaluation, the plan wizard's seeds | `evaluable_session_ids` | the session is dropped; nothing of the caller's own → 409 `run.no_own_sessions` |
| Evaluation: the session pickers (a row may quote a log line) | `GET /api/eval/agents/{id}/log-streams`, sessions picker — `_may_pick` | not offered, not quoted |
| Datasets from sessions, pipeline runs | `POST /api/eval/datasets/from-sessions`, pipelines | skipped as `not_found`, never read |
| Export | none in the backend: the console exports what the routes above answered | — |
| `/v1` | no read route | — |

Not covered, on purpose: the DATASET (its questions and expected answers stay shared as
the workspace shares them); a run's scores, labels, counts and its row (`session_ids`,
`scenario_map` with the dataset's input preview, `session_failures` — worker error text,
no content); a canary's metrics and verdict; the policy decisions page (argument names
only). Internal readers (the evaluation worker, job threads) are not filtered, as in §7.1.

**A replay without a recorded initiator.** At startup `replay_sessions.backfill` records,
once, every evaluation run's replayed scenarios (`eval_runs.scenario_map`) for the run's
creator and every canary's traffic sessions (its arm assignments that are no chat
conversation) for the canary's creator — who pressed "send traffic" is not in the ledger;
it was the creator or an administrator. A failure is logged as an error and tried again
at the next start; until it succeeds those replays are sessions no ledger row claims
(§7.5). **Known limit:** an
optimiser's rollouts whose sessions the hub did not name cannot be recorded — their
session ids were made up by the worker and are in no ledger (only in the job's
artefacts) — so they stay "a session no ledger row
claims" (§7 telemetry rules). They ran without any principal token.

**What the caller is told first.** `GET /api/eval/replay-identity?agent_id=`
(`EVALUATION_READ`) answers, before anything is started: the replay is sent as the caller
(`initiator`), whether it can be (`sendable` / `refusal {code, message}`), which parts its
turns carry (`needs {principal, coa}`) and — for an agent that reads data through COA —
`sign_in_expires_at`, when the caller's latest usable sign-in ends: the replay stops
sending then, or when they sign out. The console shows it where a replay is started (the
task wizard, the plan's next steps, the rerun dialog, canary traffic, an optimiser
recommendation): `frontend/src/v2/ReplayIdentityNotice.tsx`.

Tests: `tests/test_replay_privacy.py` (the matrix), `tests/test_evaluation_scope.py`,
`tests/policy_principal/test_replay_entrances.py`, `tests/test_observability_access.py`,
`tests/test_agent_visibility.py::test_replay_session_transcript_is_its_initiators`.

### 7.4 Whose questions a replay sends

A dataset is shared; a replay is sent as whoever starts it. So the questions may be one
person's and the rights they run with another's: a member writes a dataset (or changes it
after a first run), an administrator presses "evaluate again", and the agent calls tools and
reads data as the administrator on the member's words. §7.3 keeps the member from READING
what such a replay said; it does nothing about a tool call that already did something.

* **Who wrote the items as they are now** is recorded on the dataset only when it is known
  for ALL of them: `changed_by` / `changed_by_name` with the `revision` they hold for
  (`evaluation/replay_questions.write_items`, the one way an existing row's items are
  replaced or appended to). A row nobody changed since it was created is its creator's.
  Everything else is of an UNKNOWN writer, and everybody confirms it, an administrator too
  — when in doubt the items are "not the caller's", never "an administrator's":
  * a write by somebody who was not the writer of the items as they were, and that KEEPS
    any of them — an append, an edit of one row, a rebinding to another agent — leaves the
    dataset with more than one writer (a kept item is compared by what a replay of it sends:
    its prompts, a persona's profile and opening input). Replacing every item makes them
    the replacer's;
  * items gathered from conversations (`POST /api/eval/datasets/from-sessions`, its job, a
    pipeline run) are the gatherer's only when that person opened every conversation that
    was read, or started the replay it is a session of
    (`pipeline_routers._said_by`, positive identification). An administrator may gather
    anybody's conversations; what was said in them is not the administrator's own, and the
    dataset is created with its items marked unknown (`replay_questions.mark_unknown`) —
    the row's `created_by` still says who may manage it (§8);
  * a cloud dataset's items are its ledger row's writer's only while a row synced to that
    cloud id exists AND holds exactly the content to be replayed
    (`replay_questions.cloud_row`): a copy whose row was deleted, an older published
    version, a draft the row has moved on from, a dataset made outside the console —
    unknown;
  * a row whose `revision` moved on without a stamp (a writer that names nobody) — unknown.

  One case without a `users` row stays an administrator's: a row that exists, was never
  written again and has no creator (the built-in administrator's, a row written without
  one), as every row without a creator is. A dataset an approved evaluation plan
  materialized is the approver's: the approval names the plan's revision and content hash,
  which is a confirmation of exactly that content.
* **The rule** (`replay_questions.of`): the questions are the caller's own when the caller
  is that one known writer (any administrator, for the row without a creator above).
  Otherwise they need the caller's confirmation — unless the caller already started a run
  that replayed exactly this content (`eval_runs.dataset_fingerprint`, the fingerprint of
  what is sent: the split and every item; 16 hex characters of a SHA-256, compared whole).
* **The confirmation is in the request, for the content**: `confirm_questions` = that
  fingerprint, on `POST /api/eval/runs`, `POST /api/eval/runs/{id}/rerun`, the canary's
  `traffic` action and an optimiser's recommendation (`provider: harness_optimizer`; its
  rollouts send the tuning split). Without it: 409
  `evaluation.replay_questions_unconfirmed`, `detail.questions = {dataset_id, fingerprint,
  count, author, author_known, mine, needs_confirmation}`, nothing dispatched. A fingerprint
  of other content — the dataset before somebody's edit — is no confirmation.
* **The console says it in the pre-start notice** (one notice, not a second prompt):
  `GET /api/eval/replay-identity?agent_id=…` takes `dataset_id` | `cloud_dataset_id`
  (+ `dataset_version`) + `split`, or `run_id` for a re-run, and answers the same
  `questions` block; the notice names the writer, says the questions will be sent as the
  caller and carries the tick box whose state the page sends as `confirm_questions`.
* Not covered: a persona scenario's persona is an item of the dataset and is covered with
  it; the PROMPT of the tested agent and the evaluators are not "questions" and are not
  asked about; neither is a canary's candidate prompt (its creator's) when an
  administrator sends traffic for a member's canary. A dataset whose items carry no
  writer stamp has no record of how they came to be: at its first revision it is its
  creator's, also when that creator gathered it from other people's conversations. An
  optimiser's rollouts
  confirm the tuning split as the request read it and the job reads the dataset again when
  it starts (a write in between is sent unconfirmed; runs and canary traffic send exactly
  what the request read). Tests: `tests/evaluation/test_replay_questions.py`,
  `tests/evaluation/test_replay_question_writers.py`,
  `tests/optimization/test_canary_replay_questions.py`,
  `frontend/src/v2/ReplayIdentityNotice.test.tsx`.

### 7.5 The environment is not the account, and what was found is its starter's

The rules of this section hold in BOTH visibility modes and none is about
`resource_visibility`.

**A conversation stays its opener's when its agent is deleted.** With the principal carrier
on, a conversation's turns run in a derived runtime session (`lpp-…`) and the spans carry
that id; `policy_runtime_sessions` says which conversation it belongs to. Without those
rows the predicate of §7.1 could not name the sessions while the
(soft-deleted) agent row still vouched for the telemetry. So:

* `routers/agents.mark_agent_deleted` keeps the rows — a deleted agent's sessions are read
  by exactly the people who read them before;
* `session_visibility.OthersSessions` (what `others_session_ids` answers a member with)
  carries one rule no finite set can: a derived runtime session the ledger does not give
  the caller is somebody else's. Such an id exists only because the hub ran a person's
  turn, so "no record" is never "nobody's". Every reader of the predicate inherits it. An
  environment whose records were already deleted keeps those sessions for administrators.

**A call the ledger gives nobody is its agent's owner's.** A request to the
runtime that no conversation of the console made has an ordinary session id and no ledger row.
The rule above covers the ids the hub derives; for every other call "whoever may
see the agent" is not an answer — in a shared workspace that is everybody, a deleted agent's
row included. ONE rule decides every reading of an agent's telemetry
(`services/observability_access.py`, `CallRule.reads`):

| The call | Read by |
|---|---|
| The ledger gives it somebody: a conversation, the runtime sessions derived from it, the sessions its A2A peers ran in, a replay | That person and an administrator (§7.1, §7.3) |
| The ledger gives it nobody: an external caller's session, a request that carries no session (a read of the agent's card, a health check) | The creator of the agent that served it and an administrator. An agent without a creator (a preset, a discovered runtime, the built-in administrator's) is an administrator's |
| … and that agent is deleted | An administrator only |
| A derived id (`lpp-…`) without a record | An administrator only: its owner is unknown, not absent. No path of the product leaves such an id on a living agent (the record is written before the turn is sent and never deleted) |

The owner is the creator (`agent_access.is_creator`), which is narrower than seeing the
agent; the spans carry a service name, and where two agent rows answer to one name (a
deleted agent's name taken again) a member reads an unowned call only when every one of
them is alive and theirs. The session list, the trace list, the dashboard computed from
them, a session / its transcript / a trace by id, the previews, on-demand scoring, the
documents a content reader is handed (`records_guard`) and both entrances that turn
sessions into a dataset ask the rule — what a list does not carry an id answers with the
route's 404, exactly as for an id that does not exist, and no figure counts. The same holds
for the one figure outside 运行监控 that counts conversations: `GET /api/overview`'s
`active_sessions` is over the conversations the caller opened (`sessions_scope: own`), an
administrator's over the environment's (`environment`). Tests: `tests/test_unowned_calls.py`.

**What feeds the rule, and the readers beside 运行监控.** The rule is only as good as what
the ledger can be made to say, and as the readers that ask it. Each row is a test in
`tests/test_unowned_calls_feeds_and_readers.py`:

| What must not happen | The rule |
|---|---|
| A member opens a conversation under the id of a call nobody owned, and the row makes every record under that id "the caller's own conversation" | A conversation's row gives its opener the calls made under the id FROM the conversation on (`CallRule.given`; the hub writes the row before it sends, `CLAIM_SLACK_SECONDS` allows for the clocks): a row, a trace or a telemetry document stamped before it is not theirs — absent from the lists, the route's 404 by id, `chat.session_not_found` on the Chat page's trace rail. The evaluation allowlist asks on the agent that is evaluated (`evaluable_session_ids(agent_id=)`) |
| An id that names somebody's conversation on one agent is opened again on another — the ledger is per (agent, id), the predicates ask by id — which makes the first conversation "the caller's own" to the evaluation entrances and "somebody else's" to its opener | `session_visibility.namesake_guard`, asked by `invoke.own_session` and the chat routes: 404 `chat.session_not_found`, nothing sent, nothing recorded, for an administrator too. A person's own id on a second agent stays theirs to use. An id that is also somebody else's conversation on another agent is never on the allowlist |
| A buffered entrance deletes a conversation's row when its first turn fails — after the turn may have reached the runtime, and with the derived session's record left behind | The row stays (no turn counted, no message: no conversation list shows it). A derived-session record whose conversation has no row names nobody (`TelemetryAccess.ledger_sessions`), and a folded list row is refused when a runtime session it absorbed is somebody else's |
| The judge's text about a call nobody owns is read by whoever can open the run or the online configuration | `privacy.Reader.on(agent)`: the agent's creator while the agent lives, and an administrator; anybody else reads the text about their own sessions only |
| `GET /api/agents/{id}/trace-status` names the agent's newest conversation to whoever sees the agent | `traces.session_id` is null unless the caller opened that conversation or is an administrator; `arriving` — a fact about the agent — stays |
| A pipeline's `last_run` (scanned, matched, added, the skipped ids) is every member's to read | Its starter's and an administrator's; anybody else reads `{at, error, dataset_id, hidden: true}` |
| The log-stream picker lists the streams that name no session (one per runtime session of a Harness runtime, with its first and last event) | A member is listed the rows of their own sessions; `truncated` is told to an administrator |
| A from-sessions job's `payload.denied` tells another person's conversation from an id that does not exist | Every id the caller may not read is recorded alike |
| The dashboard's `scope.truncated` moves with other people's calls | A member is told when their OWN rows fill a window; the page states the windows' sizes to everybody. An administrator is told when the environment's rows do |
| A member named `river` — the fixed actor of the open console — owns its creator-less conversations | The name is not handed out (`users.OPEN_CONSOLE_ACTOR`) |

Two things stay open: a dataset an administrator gathered from sessions is the workspace's,
what was said included — gathering is the administrator's act of sharing it (§7.2). And a
session the ledger gives nobody is continued by whoever holds its id (§4): with the
principal carrier off, a member who opens a conversation under such an id on the SAME
agent joins that runtime session, and an evaluation they then start over the conversation
reads the session from its beginning. Such an id is listed to nobody
but the agent's creator and an administrator; with the carrier on the conversation runs in
its own derived sessions and nothing of the earlier call is read.

**The cloud account is not the environment.** The account is shared with other environments
and other tools; a route that answers "what is in the account" answers about other
people's resources.

| Surface | Rule |
|---|---|
| Gateways (`/api/governance/gateways/**`, the Registry import, a policy engine's attachment, an agent's gateway tools) | A gateway is the environment's when its bootstrap recorded it or a `managed_gateways` row names it — written when an ADMINISTRATOR adopts it (`services/gateway_ownership.py`; `POST …/{id}/manage` is `ADMIN`). No tag of the cloud resource is read or written. Any other gateway is absent from a member's list and 404 by id on every route, unread; an administrator is sent the rest apart (`unmanaged_gateways`) and may open one to decide. The environment's own gateway is always managed |
| Memory resources | `memory_ownership`; the list sends an unmanaged memory to administrators only, and the overview names managed memories the caller may see |
| 运行监控 dashboard | Computed from the rows the caller's session and trace lists show (`observability.dashboard_rows` / `dashboard_of`): what the lists hide, the dashboard does not count. The spans log is the account's |
| Dataset from sessions, pipeline runs | A member gathers what the observability page would show them (`pipeline_routers._telemetry`): a session no ledger row claims must be proven to come from one of this workspace's agents the caller may see — and, being nobody's, from an agent the caller made (the rule above) |
| Log-source pickers (`/api/eval/log-groups`, `/log-services`) | `ADMIN`: they list the account's log groups and service names |
| Browser demo options | The account's custom browsers and profiles are listed for, and usable by, an administrator only: the platform records none as its own |
| Connections (`oidc-sources`, by-name read) | This environment's providers only (`identity_providers._listed_here`) |

**评估中心 lists a member their own entries by default.** §7.2 and §7.3 decide what a member
READS of an evaluation — the content and the judge's text are its starter's and an
administrator's; scores, labels and counts of a run the member may open are shown, and
who may open one by its id is §7.6. The run
list, the scorecard, the online-evaluation list and the canary list take `scope`: `mine`
(the default — what the caller started, `visibility.mine`; a canary also when it is on an
agent they created) or `all` (everything they may open by id — by §7.6 that adds only
what is on an agent they created). An
administrator is listed everything either way. Two entrances are narrower than their
permission alone: an evaluation is not started on a platform preset (422 `run.system_agent`),
and a canary — it re-publishes the agent and routes its traffic — is started by the
agent's creator or an administrator (403 `agent.forbidden`, asked before the agent's
state), not by every member holding `agents.deploy`. Datasets and evaluators stay the
workspace's.

**An administrator's telemetry is the environment's too.** An administrator is not asked
WHOSE a conversation is, but is asked whether it is this environment's: the spans log is
the account's, and their session and trace lists, their dashboard, every by-id read and
both dataset entrances read it. `TelemetryAccess` asks an administrator
the provenance question it asks a member — the service must be an agent the workspace's
ledger records, deleted ones included — and skips only the ownership one; the dashboard
follows because it is computed from the lists. A log source (the pickers, a run, an
online configuration) is the environment's or it is not read here
(`evaluation/log_sources.py`: a service that is an agent of the workspace, log groups that
are the spans log or that agent's runtime groups; 422 `run.log_source_not_in_environment`
/ `online_eval.log_source_not_in_environment`). Only the open console (sign-in off, a
local operator holding the account's own credentials) is unrestricted
(`TelemetryAccess(everything=True)`). Tests: `tests/test_administrator_scope.py`.

**The same question for the session of an A2A peer.**
The session an agent's A2A peer runs in while serving a conversation
(`sha256("<runtime session>|<peer ARN>")`) is read like that conversation
(`session_visibility._peer_sessions`); a run or an online configuration over a CloudWatch
log source is an administrator's to read as it is to start; the trajectory picker quotes
no log line a session does not claim; the two synchronous invoke entrances ledger the
conversation as its sender's BEFORE the turn is sent (`chat_ledger.claim_session`).

Tests: `tests/test_isolation_unrecorded_sessions.py`, `tests/test_deleted_agent_sessions.py`, `tests/test_environment_gateways.py`,
`tests/test_environment_memory_resources.py`,
`tests/test_account_listings.py`, `tests/test_evaluation_results_are_personal.py`, and the
dataset entrances in `tests/test_conversation_privacy.py`.

### 7.6 An evaluation is read by its starter, the agent's owner and an administrator

An evaluation is per person — the rule of 运行监控 — and not shared inside the
environment.

**The rule** — one module, `evaluation/eval_access.py` (`reads` for a row, `clause` for a
query), in BOTH visibility modes:

* the person who started it (`created_by`; a row without one — the built-in
  administrator's, one whose starter was not recorded — is an administrator's);
* the creator of the agent it is on (`Agent.created_by`; a deleted agent's evaluations
  stay its creator's to read);
* an administrator. The open console (sign-in off) and internal callers (workers, the
  schedulers, purge — `Viewer.ALL`) are not asked.

Anybody else is answered the kind's not-found — the same status, code and words as for an
id that does not exist — and no list, count or summary carries the row.

| Entrance | Rule |
|---|---|
| `GET /api/eval/runs/{id}`, `…/results`, `…/recommendation-inputs`, `…/recommendations` (GET, POST, `…/accept`, `…/revise`), `…/stop`, `…/recheck`, `…/rerun`, `DELETE`, `GET /api/eval/runs/compare` (both sides), `GET /api/eval/replay-identity?run_id=` | `_run_in` → `eval_access`; 404 `run.not_found` |
| `GET /api/eval/runs`, `GET /api/eval/scorecard` | `scope=mine` (default): started by the caller; `scope=all`: the rule (adds the runs on an agent the caller created); `total` counts the same rows |
| `GET /api/eval/queue` | names the runs the caller may read; the depth and the cap are global numbers |
| `GET /api/runtime-canaries`, `GET …/{id}`, `POST …/{id}/action` (the verdict, the traffic detail, every action) | `_canary_in` → `eval_access` (starter, the champion / challenger agent's creator, administrator); the list is the same set whatever `scope` says |
| `GET /api/eval/online`, `GET …/{id}`, `…/results`, `…/reports`, `…/reports/{batch}`, `…/pause`, `DELETE` | `online.config_visible` → `eval_access` (creator, the sampled agent's creator, administrator); an arm of a canary is read like its canary; a report is an insights run and is read like a run |
| `GET /api/overview` (`eval_runs`, `eval_pass_rate`, `services.evaluation`, `service_detail.evaluation`) | over the runs the caller may read; additive `eval_scope`: `own` \| `environment` |
| `GET /api/overview/online-quality` | over the configurations the caller may read, cached per member; additive `scope`: `own` \| `environment` |
| 409 `dataset.in_use` / `evaluator.in_use` (`detail.referrers`) | a referrer the caller may not read blocks and counts, and is not named: `{kind, id: null, name: null, status, hidden: true}` (`references.for_viewer`) |
| `GET /api/observability/sessions/{id}` (`online_scores`) | the blocks of the configurations the caller may read (`online.session_scores_for`); `configs_exist` counts the same |
| `GET /api/observability/sessions/{id}/transcript` of a replayed session | the run's rule (`eval_access`), then §7.3 |
| 409 `agent.in_use` on `DELETE /api/agents/{id}` (`detail.canaries`, `detail.runs`) | an unreadable row refuses and counts, and is not named: `{id: null, name: null, status, hidden: true}` (`canary_references.refuse_agent_in_use(viewer=)`), also for a member detaching a discovered runtime (it has no creator and is any `agents.delete` holder's to detach) |
| `GET /api/agents/{id}/snapshots`, `…/snapshots/{seq}`, `…/snapshots/diff`, the `versions` of a scorecard's agent | the note is for whoever reads the agent's evaluations as a whole — its creator, an administrator (`eval_access.reads_agent`); anybody else reads the version with `note: null`, like any other publish |
| `GET /api/agents/{id}/versions` | listed for the agent's creator and an administrator; anybody else gets the agent's own endpoints and `canary_endpoints: []` |

Outside this rule, and why: the evaluation-plan wizard's generations are their
starter's and an administrator's (`plan/access.py`); datasets, evaluators and pipelines are
workspace resources (§7, workspace visibility), and a dataset made from sessions is
gathered by the session predicate (§7.1); `dataset.version_pinned` says how many
runs replayed a version and names none; `/v1` has no evaluation route (and the viewer it
builds for an access credential, `visibility.viewer_for_account`, is a member to this rule
in a shared workspace too). Known limits, none of which answers by id: a refusal keeps
the `status` of an unreadable referrer and the totals; the queue's `locked` flag and a
run's own `queue_position` say that other runs exist; a canary's id travels as baggage on
the turns it routes and may show in the span attributes of the session's opener; a policy
decision made during a replay records its channel (`eval` / `canary`) for holders of
`policy.manage`. Acting on a run (stop, recheck, rerun, delete, recommendations) asks only
the read rule, so the agent's creator may do it to a run somebody else started on their
agent.

**What the agent's owner reads of a run somebody else started.** The run, its scores,
labels, counts and status — and not the text: §7.2 and §7.3 hold. A replay
runs with the rights of the person who started it, so what the agent answered and what a
judge wrote about it are that person's and an administrator's; the owner reads
`explanation: null`, `withheld: "other_members_conversation"` and gets the route's 404
for the replay's transcript. An administrator reads everything.

**Summaries say what they cover.** A count or a mean over evaluations is computed over the
rows the caller may read and says so in its payload (`eval_scope` / `scope`: `own` — what
the caller started and what is on an agent they created — or `environment`, for an
administrator). The workbench and 评估总览 print that scope next to the figures; 评估总览
is built from `scope=all` lists.

Tests: `tests/test_evaluation_is_per_person.py` (every entrance as the starter, the
agent's owner, a bystander, an administrator by role and the built-in administrator, in
both modes; a refusal is compared with the answer for an id that does not exist).

## 8. Mutation ownership

Visibility (§7) decides who may *see* a row; this section decides who may *change or destroy*
one. If only agent redeploy / delete were
creator-or-admin and every other mutation plain `MEMBER`, an intern could `complete` the
administrator's canary or rename / delete any dataset or evaluator. So all of them are creator-or-admin.

**The rule (one helper).** `services/ownership.py`: `may_mutate(row, identity)` /
`require_creator_or_admin(row, identity, code, *, message, detail)` — an administrator may act
on every row; the member whose account created it (`created_by` == their `users.id`) may act
on it; anyone else answers **403 `<kind>.forbidden`** with `{created_by, created_by_name,
<kind>_id, action}` before any side effect. **NULL creator → administrator-only** (the CN rule
of §4, extended verbatim: a row nobody is recorded to have created is an administrator's).
`routers/agents.require_agent_creator` wraps the same helper and only adds its two
exemptions (discovered runtimes detach for any `agents.delete` holder; presets keep
`refuse_system_mutation`). Reads, invoke and chat stay shared. The gate runs **after the
kind's visibility lookup** (a hidden row still answers the kind's 404, so it stays
indistinguishable from a missing one) and **before any stage / status / in-use check** (a
forbidden caller learns nothing about the row's state). For a run, a canary and an online
configuration "visibility" is §7.6: they are read by their
starter, the evaluated agent's creator and an administrator, so the one member who can meet
this 403 is the agent's creator acting on an evaluation somebody else started — everybody
else is answered the 404, for `verdict` too.

| route | gated actions | not gated (why) | code |
|---|---|---|---|
| `POST /api/runtime-canaries/{id}/action` | `setup`, `traffic`, `advance`, `complete`, `rollback`, `cleanup` — every action that mints a version, drives traffic, changes the production routing or destroys resources | `verdict` (scores sessions both arms already collected; changes no version, route, weight or resource) | `canary.forbidden {canary_id, action}` |
| `PUT` / `DELETE /api/eval/datasets/{id}`, `POST …/sync-to-aws`, `POST …/publish-version` | edit, delete, sync (rewrites the row's `cloud` blob and the shared cloud draft), publish (adds a version, rewrites the blob) | every read | `dataset.forbidden {dataset_id, action}` |
| Cloud store: `DELETE /api/eval/datasets/cloud/{id}`, `DELETE …/versions/{v}`, `POST …/cloud/{id}/publish-version` | the store records no creator; its owner is **derived from the local rows that point at it** (several creators may sync into one store) and each mutation rewrites every pointing row's `cloud` blob — so the caller must be allowed to mutate **every** pointing row (the first they may not names itself); 403 before the in-use / pinned 409 | a store no local row points at (made outside the console) has no derivable owner and is open to every member who sees it; the NULL-creator rule is about stamped rows and the store is not one | `dataset.forbidden {cloud_id, dataset_id, action}` |
| `PUT` / `DELETE /api/eval/evaluators/{id}` | edit, delete (custom rows only — managed ids keep `evaluator.builtin_immutable`) | every read | `evaluator.forbidden {evaluator_id, action}` |
| `PATCH` / `DELETE /api/eval/online/{id}`, `POST …/pause`, `POST …/resume` | edit, delete, pause, resume of an online evaluation config. `online_eval.read_only` (a canary's arm is its canary's) is checked first — except pause / resume of an arm whose owning run is terminal (a canary `completed` / `rolled_back` / `cleaned`; a stored experiment row `promoted` / `cleaned` / `failed`): that gate is creator-or-admin against the OWNING RUN's creator, since an arm config records none, 403 `online_config.forbidden {config_id, action, owner_run}`; an arm whose run is running or cannot be resolved stays read-only. The gate runs after the visibility 404 and before any change; a config without a creator is an administrator's | every read; `POST …/reports` (an insights run the caller owns, over the sessions the config sampled); create | `online_config.forbidden {config_id, action}` |
| `PUT` / `DELETE /api/registry/records/{id}`, `POST …/reimport` | edit (`edit` / `replace`), reimport, delete of a local MCP / skill record — the gate runs after the visibility 404 and before every type / status check. Records are stamped on `POST /api/registry/records` and `POST /api/registry/skills/import` through `registry_backend.current_creator` (a `ContextVar`, like `current_actor`; the ledger backend stamps the new row); the A2A record a deploy registers is its agent's creator's (the register stage sets the same variable from `agents.created_by`, and an A2A record without a creator whose agent has one is stamped at startup, `core/db._migrate_a2a_record_creators` — NULL when the agent records no creator); gateway imports and `sync-defaults` keep NULL = an administrator's | every read in BOTH modes (§7: records stay shared, so the other member reads 200 and is refused 403, never 404); `POST …/action` — the review workflow, not creator-gated: any member submits; approve / publish / reject / disable are an administrator's (`403 registry.approval_admin_only {action}`) | `registry.forbidden {record_id, action}` |

**Order against the other 403s.** The creator-or-admin gate answers BEFORE a
route's own capability gates: on `DELETE /api/eval/datasets/{id}?force=true` a member who is not
the creator gets `403 dataset.forbidden` (this gate), and only the creator's own `force` reaches
evaluation-engine.md §22's `403 auth.forbidden` (the flag is an administrator override). Both
refuse and write nothing; the order is ownership first, capability second.

**The console learns the key.** `GET /api/auth/status` and `POST /api/auth/login` carry
`user_id` (`users.id`; `null` for the row-less config admin and before authentication) so the
V2 console can mirror the rule (`frontend/src/v2/ownership.ts`: `mayMutate(row, isAdmin,
userId)` / `useMayMutate()`): the canary detail disables every non-`verdict` action with a
creator-only hint and an `Alert` naming the creator; dataset and evaluator
lists / details hide edit / delete the same way; the Registry list / detail hide 编辑 / 删除 /
重新导入 and the detail shows the creator row + the same `Alert`; the Agent list hides
编辑 / 删除 and the Agent detail disables them with the creator-only hint + the `Alert`
(`useAgentPermissions.creatorOnly` — a discovered runtime stays detachable for any
`agents.delete` holder, as the server allows). An open console (auth disabled) is the
operator's and shows everything. The server decides; the UI only stops members from running
into the 403. Copy: `apiErrors.{canary,dataset,evaluator}.forbidden`,
`v2.common.creatorOnly`, `v2.common.creatorOnlyActions` (en / zh-CN).

**Tests.** `tests/test_mutation_ownership.py` (every gated path: creator ok, other member
403, admin ok, NULL creator → member 403 / admin ok, hidden row 404 first, ownership before
stage checks, `verdict` stays open, the
`user_id` payload, sync / publish-version, the derived cloud-store rule, the registry paths:
PUT / DELETE / reimport creator ok · other member 403 · admin ok · NULL creator → member 403 /
admin ok · reads open in both modes · register stamps the caller · lifecycle stays open),
`frontend/src/v2/ownership.test.ts`, `frontend/src/v2/pages/registry/RecordList.test.tsx`. Referential delete guards are specified in `evaluation-engine.md` §22 and tested by
`tests/test_referential_delete_guards.py`.

**Referential guards on the agent itself.** The same `*.in_use`
family protects the Agent row: `DELETE /api/agents/{id}` while a `running` Runtime canary names
the agent → `409 agent.in_use {canaries}` (no force for anyone; settle the canary — `cleanup`,
`rollback` or `complete` — then delete). `completed` / `rolled_back` / `cleaned` canaries never
block. The guard runs after the creator-or-admin gate and the `agent.deploy_in_progress` check,
before any AWS call.
Contract and tests: `agents.md` §1.1.

## 9. Sign-in, sessions and account-management guards

**The provider sits behind an interface.** Signing in is standard OpenID Connect
(`services/oidc.py`); the few things providers do differently — the scopes a sign-in asks
for, whether `auth_time` is required, how the console obtains an audience-bound token of the
signed-in user (data pages, an Agent's call to COA), and the directory check — are one
adapter chosen by `LAUNCHPAD_OIDC_PROVIDER` (`services/identity_provider.py`): `keycloak`
(the default, the provider this product deploys; everything below describes it) or
`generic` (any other standard provider: sign-in, approval, sign-out, and the logout
notification where its metadata says it sends one). With `generic` the data pages answer
`503 data_pages.not_supported` and show one sentence, an Agent's call to COA carries no user
token (`noUserReason: provider_unsupported`), nobody is asked about a person's standing, and
`auth_time` is not checked; the first sign-in logs the adapter and each missing capability
with what follows. Nothing is compensated for.

**Two ways in, one session.** Everyone signs in at the shared identity provider (Keycloak,
OpenID Connect); the built-in administrator signs in with its local password. Either way the
console issues its OWN session cookie and everything after the sign-in — `resolve_identity`,
the route policy, ownership — reads the `users` row per request. There are
no local accounts, no registration in the console and no local passwords other than the
built-in administrator's. Somebody
without an account applies for one at the identity provider, on the provider's own page; the
console only sends them there and lets an administrator decide the application (§9.7).

**What the provider is asked, and what it is not.** The provider answers one question — who
is this — and only at sign-in. Role, the member permissions, status, validity (`expires_at`)
and workspace grants stay in the console's ledger and are re-read on every guarded request, so
a demotion, a disable or an expiry takes effect at once. The provider's groups and roles are
ignored, with one exception: the provider's group for the console's administrators (§9.8).
A member of its `Admin` group (COA's platform administrator) is an ordinary member here.

### 9.1 Unified sign-in (OpenID Connect)

Relying party: `backend/app/services/oidc.py`; routes: `backend/app/routers/auth.py`. The
backend is the relying party and **no token ever reaches the browser**.

| Route | Policy | What it does |
|---|---|---|
| `GET /api/auth/oidc/login?next=<path>` | PUBLIC | Asks the provider's discovery document (unless it answered within the last 5 s — so an outage is told on the console's own page, and a burst of anonymous requests is not a burst of outbound calls), creates `state`, `nonce` and a PKCE verifier, stores them in a transaction cookie of their own (named after a digest of `state`, below) and answers `302` to the authorization endpoint: `response_type=code`, `scope=openid email profile` (and the scope named by `Settings.coa_console_scope`, `coa-console` by default, while the provider's discovery document lists it: the data pages need it), `code_challenge_method=S256`, `max_age={auth_session_ttl_seconds}`, `redirect_uri={public_base_url}/api/auth/oidc/callback`. |
| `GET /api/auth/oidc/callback?code&state` | PUBLIC | Reads the one transaction cookie named after the `state` it brings and checks that `state` against the transaction in it (constant time) **before anything else**: a request without a transaction of its `state` — whatever else it carries, `error=` included — is `auth.oidc_state_mismatch` and leaves every transaction cookie alone, so another site cannot abort a sign-in in flight. Then: `error=` → `auth.oidc_denied`; otherwise exchanges the code at the token endpoint with the client secret and the PKCE verifier, validates the ID token, maps the identity to a `users` row (9.2), issues the session cookie and answers `302` to `next`. Every refusal is `302 /?auth_error=<code>`; every outcome past the `state` check clears that transaction's cookie and no other, so a replayed callback URL finds no transaction and the other sign-ins in flight in the browser still finish. |
| `POST /api/auth/oidc/backchannel-logout` | PUBLIC | OIDC Back-Channel Logout 1.0, called by the provider (form field `logout_token`). A valid token ends EVERY console session of that account (9.4) and has the account looked up in the provider's directory (9.4, "Disabling a person at the provider"); `200 {"ok": true}` also when the identity has no account; `400 auth.oidc_invalid_token` otherwise. |
| `POST /api/auth/logout` | MEMBER | Ends every session of the caller's account server-side (9.4) and clears the cookies; answers `{"ok": true, "logout_url": <provider end-session URL> \| null}`. The console navigates to `logout_url` when it is set (9.4). |
| `POST /api/auth/login` | PUBLIC | The built-in administrator only (9.3). |
| `GET /api/auth/status` | PUBLIC | `{auth_required, authenticated, sso_login_url, apply_url, session_ended, username, user_id, role, email, account_expires_at, permissions}`. `sso_login_url` is `/api/auth/oidc/login` while a provider is configured, else `null`; the browser NAVIGATES there, it is not a fetch target. `session_ended` is why the session this browser still carries is not accepted any more — `auth.account_disabled`, `auth.account_expired`, `auth.account_removed`, `auth.session_ended` (signed out somewhere else, ended by the provider or by a change to the account) — and `null` for a request without a cookie this console signed. The same code is `detail.reason` of the `401 auth.required` every guarded route answers such a request. It is told only to the holder of that cookie, who was signed in as that account: nothing here answers a question about a login name. The sign-in page shows it first, before the person presses anything. |

All three provider routes answer `404 auth.oidc_disabled` while no provider is configured.

**Opening the console goes straight to the provider's sign-in.** The console that reads
`authenticated: false` on its first status read, with `sso_login_url` set, replaces its own
address by `sso_login_url?next=<the page asked for>` (`location.replace`, so "back" from the
provider does not land on a page that sends the browser there again). The provider's page has
the login name and the password and, at the bundled provider while its registration page is
open, its own "申请账户" link (Keycloak shows it while the realm allows registration; closing
the page removes it at once). At the bundled provider the page is laid out like the console's
own sign-in page: the product's introduction on the left, in the console's words, and the card
on the right (`coa/docs/cn/interfaces/idp.md`, the login theme). The password is typed there
only; the console never sees it
(`frontend/src/auth/AuthGate.tsx`, `goesStraightToProvider`). The console shows its own
sign-in page (one button to the same address, "apply" while `apply_url` is set) instead,
when it has something to say first:

| Why the console stays | What its page says |
|---|---|
| `session_ended` is set | why the session ended (disabled, expired, removed, ended elsewhere) |
| the address carries `auth_error` (a refused sign-in came back) | the refusal, or "waiting for approval" for `auth.account_pending`; for `auth.oidc_unavailable` and `auth.oidc_misconfigured` also a link to the built-in administrator's form (9.3) |
| the address carries `auth=local` | the built-in administrator's form (9.3) |
| the person just signed out (9.4) | "你已退出登录。" |
| no provider is configured (`sso_login_url: null`) | the built-in administrator's form, as the only way in |

Only the first read decides: a session that ends under an open page shows the console's
page and never leaves for the provider by itself, so a page whose requests keep being
refused cannot bounce between the two. And the console has a brake of its own: a browser
that went to the provider by itself 6 times within a minute (all its tabs, counted in
`localStorage`) stops on the console's page and says so, with the button to go on by hand
(`autoStartAllowed`). `GET /api/auth/status` is answered with `Cache-Control: no-store`. A provider that does not answer is not a loop
either: `GET /api/auth/oidc/login` asks its discovery document first and answers
`302 /?auth_error=auth.oidc_unavailable`, which the console shows. The generic adapter
(`LAUNCHPAD_OIDC_PROVIDER=generic`) goes the same way to that provider's own page, which
has no "apply" of the console's.

**Client registration the backend expects** (the realm's maintainer creates it; the local
end-to-end environment's `tests/e2e/oidc-local/realm.py` is a working example): client id
`launchpad-web`; **confidential** (client secret, sent as `client_secret` in the token
request body) **and** PKCE S256 required; Authorization Code flow only; exactly one redirect
URI `{public_base_url}/api/auth/oidc/callback`; post-logout redirect URI
`{public_base_url}/`; back-channel logout URL
`{public_base_url}/api/auth/oidc/backchannel-logout` with the session id in the logout token;
one optional client scope, `coa-console`, where the data pages are used (it adds the
audience COA's entry accepts), and no other.

**ID token validation.** RS256 only (never the token's own choice: `none` and HS256 are
refused), signed by a `use=sig` RSA key of the provider's JWKS; `iss` equal to `oidc_issuer`
character for character; `aud` contains the client id; `azp`, when present, is the client id
and is required when there are several audiences; `exp`, `iat` (30 s leeway); a non-empty
string `sub`; `nonce` equal to the transaction's; a numeric `auth_time` no older than
`auth_session_ttl_seconds` (+30 s) — the provider's own session lasts for weeks, so without
`max_age` / `auth_time` the 8-hour limit would bound the cookie but not "back in without the
password". Logout token: the same signature / `iss` /
`aud` checks, `iat` no older than 5 minutes, a `jti`, the
`http://schemas.openid.net/event/backchannel-logout` event, a `sub` or a `sid`, and no
`nonce`.

**`next`.** A same-origin console path, at most 1024 characters, not under `/api` or `/v1`,
without a backslash or a control character; anything else (`//host`, an absolute URL, …)
becomes `/`.

**Cookies of the sign-in** (both `HttpOnly`, `SameSite=Lax`, `Secure` — always, a provider is
configured —,
`Path=/api/auth`): `launchpad_oidc_tx_<the first 24 hex digits of sha256(state)>` — one per
sign-in in flight, so that tabs opened at once without a session each finish their own (at
most 8 and 4,096 bytes of the Cookie header together: a start beyond either drops the oldest,
`auth.OIDC_TX_MOST` / `OIDC_TX_BYTES_MOST`, half of the 8 KB header line nginx takes by default;
a `next` longer than 256 characters is not carried and that sign-in lands on `/`) — the transaction,
Fernet-encrypted under a key derived from the session secret
(`sha256("agentcore-launchpad-oidc-tx:" + secret)`), valid 10 minutes, single use; `launchpad_oidc_session` — an opaque random handle whose SHA-256 keys an
`oidc_sessions` row (the ID token for the provider's logout and the provider's `sid`), valid
as long as the session.

**Trust.** Discovery, the token endpoint and the JWKS are fetched over HTTPS only (an
`http://` endpoint in the discovery document is `auth.oidc_misconfigured`). `oidc_ca_bundle`
is the PEM of the CA that signed the provider's certificate — the CA the two products share —
and is trusted for these calls only, never process-wide. Python 3.13 verifies with
`VERIFY_X509_STRICT`: the CA and the server certificate must carry the subject / authority
key identifier extensions, and the certificate must name the address in the issuer URL (an IP
address goes in the subject alternative names).

**Caches** (in process; every bound is a constant in `services/oidc.py`). The discovery
document: used for 1 hour; past that, while the provider cannot be reached, until it is
**2 hours** old (sign-out and the back-channel endpoint keep working through a short outage);
the start of a sign-in reuses an answer for 5 seconds only. The JWKS: used for 5 minutes;
past that, while the provider cannot be reached, until it is **1 hour** old — a signing key
the provider withdrew stops verifying tokens within the hour, outage or not; refetched for an
unknown `kid` at most once per 30 s. **A failed fetch is remembered for 10 seconds** per
address and answered from memory: the two routes that make the backend call the provider
need no session, each attempt can hold a worker thread for the 10-second HTTP timeout, and a
provider that is down must cost one outbound call per 10 s, not one per request.

**Refusal codes** (`/?auth_error=<code>`; console copy in `frontend/src/auth/AuthGate.tsx`):

| Code | Meaning |
|---|---|
| `auth.account_pending` | The identity has a `pending` row — the normal result of a first sign-in; shown as information |
| `auth.account_disabled` / `auth.account_expired` | The row says so |
| `auth.oidc_unavailable` | The provider cannot be reached, its certificate is not trusted, or it (or the entry in front of it) answers a 5xx |
| `auth.oidc_no_email` | The ID token carries no usable e-mail address |
| `auth.oidc_identity_conflict` | The e-mail address already belongs to another identity's account, or no user name is free |
| `auth.oidc_denied` | The provider answered `error=…` (the user cancelled, …) |
| `auth.oidc_state_mismatch` | No / expired / foreign transaction, or `state` does not match |
| `auth.oidc_exchange_failed` | The provider refused with a 4xx (wrong client secret, spent code, …) |
| `auth.oidc_invalid_token` | The ID token failed validation |
| `auth.oidc_misconfigured` | The discovery document's issuer or endpoints are unusable |

**Settings** (`LAUNCHPAD_` env / `launchpad.yaml`): `oidc_issuer` (exact `iss`, `https://`,
no trailing slash; empty = no provider, only the built-in administrator can sign in),
`oidc_client_id` (default `launchpad-web`), `oidc_client_secret`, `oidc_ca_bundle`. A set
issuer without a client secret, without `auth_password`, with a non-`https` `public_base_url`
or with a missing CA file stops the process at start (`Settings` validation).

### 9.2 Accounts

`users` rows are keyed to the identity by (`idp_issuer`, `idp_subject`) — the token's `iss`
and `sub`, unique together — and never by e-mail or user name, which can change or be reused
at the provider. `users.id` is the console's own id, the one every `created_by` holds.
There is no password column.

**First sign-in waits for an administrator.** An identity seen for the first time gets a
`pending` member row (no validity window, no workspace) and is refused with
`auth.account_pending`; nothing at the provider gains console access by itself. An
administrator approves it in the Users console — `PATCH /api/users/{id} {"status": "active",
"workspace_ids": [...]}` — which starts the validity window (`auth_account_valid_days`,
default 90, unless the same patch sets the expiry: the approval
dialog shows that number and sends what the administrator left or typed as `extend_days`) and
grants the workspaces. Rejecting is
`{"status": "disabled"}`. Accounts are never created through `/api/users`. A new installation
has no administrator row: the built-in administrator approves and promotes the first one.

**User name.** Fixed at creation (resources display their creator by it): the provider's
`preferred_username` when it fits the console's rule (3-32 of `[A-Za-z0-9._-]`); otherwise —
the realm may use the e-mail address as user name — the part before `@` with the characters
the rule refuses dropped, at most 28 characters, `-user` appended when shorter than 3, and
numbered `-2`, `-3`, … until free. The built-in administrator's name is never handed out.

**E-mail.** Required (`auth.oidc_no_email`), lower-cased, at most 160 characters. It follows
the provider on every sign-in; an address that already belongs to another account is never
adopted (first sign-in: `auth.oidc_identity_conflict`; later: the old address is kept and the
journal says so).

**Users API.** `GET /api/users`, `GET /api/users/stats`, `GET /api/users/{id}/groups`
(the account's groups at the provider, read from its directory: §9.7, "An account's page"),
`PATCH /api/users/{id}`
(`status`, `role`, `extend_days`, `expires_at`, `permissions`, `workspaces` /
`workspace_ids`; unknown keys are 422 — there is no `password` and no `unlock`),
`DELETE /api/users/{id}`; all ADMIN. The payload carries neither the provider's identifiers
nor any credential or lockout field.

**Deleting an account deletes it on both sides, or not at all.** `DELETE /api/users/{id}`
goes in this order, so that no failure leaves half of it:

1. what the console itself refuses — a self-delete, the last administrator row — is refused
   first, with nothing changed;
2. the account at the provider is deleted through the identity stack's applications
   function (`delete-approved-account`, 9.7 "Which function"): the function deletes what an
   approval let in and nobody changed since. A refusal there is
   `409 users.identity_kept` (`detail.reason` is the function's sentence: an account an
   operator opened, an administrator by the provider's group, the first administrator), a
   function older than the action `409 users.identity_function_outdated` — each with
   nothing changed on either side; the administrator disables the account instead, or an
   operator deletes it at the provider first. A function that did not finish — it could
   not be reached, it reported an error, its answer does not say what became of the
   account — is `503 users.delete_unfinished`: the console account is kept, and
   the answer does not say that nothing was changed (below);
3. only then the console account goes (grants, sessions, kept tokens, `/v1` credentials).

**What agents remember about the person goes with the account, last.** An agent's memory
of a person is filed under the person's user name (`<agent id>__<user name>`), and the name
can be applied for again: the next account of that name would be recalled the last
person's preferences and would read those records, on the Memory page, as its own. After
step 3 the route removes the events, snapshots and long-term records of every such actor
(`services/person_memory.purge`, by exact actor) and answers `memory: {actors, objects,
records, failed}`; what could not be removed is in `failed` and the account stays deleted —
`scripts/agent-memory.sh unowned` lists it afterwards. Disabling an account removes
nothing. Contract: [memory-backend.md](memory-backend.md), "A person's memory goes with
the account". The key is still the user name, not the account: that is not changed here.

**The person's grants in the data service go with the account, first.** The data
service grants a person access by the address their token carries, the address of an
account without a mailbox is made from its login name, and a deleted account's login name
can be applied for again: whoever was approved under it next would hold the roles of
the person before. Step 2 covers it — inside the provider's
function, not in the console:

- before it deletes the account, the function has the data service take back every grant
  made to the account's address and to its id — platform roles, roles on a data domain,
  grants narrowed to tables or columns (`coa/idp/init/grants.py`; the data service removes
  each one the way its own `DELETE` routes do). Grants first, account second: a step that
  fails leaves an account without grants, which deleting again finishes — never grants
  without an account. Because the grants go first, a function that did not finish may
  have taken some or all of them back: `503 users.delete_unfinished` keeps the console
  account and says exactly that — grants may be gone, delete again to finish, or check
  the account's roles in the data service if it is to stay. The same answer while the
  data service's stacks are older than the identity stack (an upgrade in progress: the
  function that takes grants back is not there yet, so no account is deleted);
- **the only owner of a data domain is not deleted.** While the person is the only holder
  of `namespace-owner` on a data domain — another owner grant counts only when it names
  somebody: a person who has an account, or a group somebody else is in — the function
  deletes nothing and names the domains:
  `409 users.sole_data_owner`, `detail.namespaces` (ids, at most 50) and `detail.total`,
  nothing changed on either side. The domain is given another owner, or deleted, in the
  data service first (a platform administrator of the data service can do either);
- an account that is already gone at the provider (`absent`) has what was left under its
  id — and under the address its login name had, unless another account holds that address
  now — taken back all the same;
- the console says `"grants": "revoke"` on the action. The key changes nothing in the
  function, which takes the grants back whoever asks; an identity function older than
  the console refuses a key it does not know, so the console never has an account deleted
  by a function that would leave the grants: `409 users.identity_function_outdated`,
  nothing changed;
- `unmanaged`: nothing is asked and no grant is touched. The person keeps their identity
  at that provider, and with it the address the grants name.

An approval is the other half (`POST /api/users/applications/{id}/approve`, 9.7): before
the function gives the applicant the address of the login name, it has the data service
take back whatever is still granted to that address — left by an account deleted
in the provider's own console, or granted ahead of time to nobody. The new account
holds what its approval gives it. The same key, the same refusal of an older function
(`409 applications.function_outdated`, nobody approved); a failure to take them back
leaves an application: `503 applications.data_grants_unavailable` — the provider answered,
what could not be asked is the data service (it is being updated, or cannot be reached), and
the page says that, not that the unified sign-in is down. It is what an approval reads for
the minutes of an upgrade between the identity stack's update and the data service's.

The console reads and writes no grant for any of this, with anybody's token: who may end
an account is decided where the account is ended, and the administrator who decides needs
no role in the data service.

The answer is `{"ok": true, "identity": "deleted" | "absent" | "unmanaged"}`, with
`"data_grants_revoked": <n>` when the function said how many grants it took back (absent
for `unmanaged` and where the function has no data service to ask); an approval's answer
carries the same key. The provider
deleted it; the provider held no such account any more (an operator had deleted it — the
row is removed); or this provider's accounts are not the console's to delete (the `generic`
adapter, no applications function, an account of another issuer) — then only the console
account went and the person can sign in again as a new pending account.
`GET /api/users/stats` carries `deletes_identity`, and the Users page says before the
administrator confirms which of the two will happen, and afterwards what did.

**Member permissions: a newly approved account is a business user.** Several
environments may share one AWS account, so everything that lets a person create, change or
delete something there — or spend its money — is granted to that person by name.
`services/users.PERMISSION_DEFAULTS` is the one table:

| Key | Default | What it opens (`core/route_policy.py`) |
|---|---|---|
| `agents.deploy` | off | create / redeploy an agent, uploads, skill staging and imports, materializing an evaluation-assets plan; also the rest of the build surface: registry records and skill imports, browser / code-interpreter sessions, runtime canaries, direct tool calls |
| `agents.delete` | off | delete an agent (still creator-or-admin) |
| `agents.convert` | off | nothing: no route requires it and the console shows no chip for it. It is a key of the table, so a stored value stays and a `PATCH` may name it |
| `eval.run` | off | start, stop, rerun and delete evaluation runs and online evaluation; also datasets, evaluators, pipelines, online configurations and ad-hoc session evaluation |
| `identity.manage` | off | Connections and gateway targets; also registering a model provider, its key and its models, and taking a gateway under management, its rate limits and target synchronisation |
| `identity.grant` | **on** | consent to a tool acting as oneself, and withdraw it |
| `memory.manage` | off | create / edit / delete memory resources, delete a memory record |
| `policy.manage` | off | policy engines and policies (attaching an engine to a gateway stays ADMIN) |

* `users.permissions` stores the administrator's explicit choices (`{key: bool}`). A key
  that is absent, or a `null` column, means the key's default — never "granted". An
  administrator holds every key by role, whatever is stored. A stored key the table does
  not have opens nothing, is not
  listed, and leaves the column at the next change of that account's permissions; naming
  it in a `PATCH` is `400 users.invalid_permissions` like any unknown key.
* `PATCH /api/users/{id}` with `permissions: {key: bool, …}` sets exactly the keys it names
  and leaves the others as they are (the console toggles one key per call: a map that
  replaced the stored one would give one permission back when another is taken away).
  `permissions: null` forgets every choice. The approval may carry it:
  `{status: "active", workspace_ids, permissions}` — the dialog offers the keys that are off
  by default, none ticked.
* What a member may write with no permission at all is `route_policy.BUSINESS_USER_WRITES`:
  invoke and chat, drafting and editing an evaluation-assets plan (materializing it is
  `agents.deploy`), the member's own `/v1` access credentials and sign-out, and POSTs that only read. A
  write route is on that list or behind `perm:*` / ADMIN;
  `tests/test_default_member_permissions.py` walks the whole table.
* A member row whose stored map holds denials only keeps them and is a business user
  otherwise: an absent key is never a grant.

### 9.3 The built-in administrator

Config-driven (`auth_username` / `auth_password`), no `users` row, no identity at the
provider. **Its name is `local-admin`** (`core/config.BUILTIN_ADMIN_USERNAME`): the default,
what the host's env file says, and the only name a `run_mode=prod` process starts with
(`main._assert_production_admin_has_its_name`). It is not `admin` on purpose — the identity
provider's first administrator is called `admin`, signs in through unified sign-in like
everyone else and gets the console account `admin`; were the built-in account named `admin`,
that person would become `admin-2` (the built-in name is the one name `derive_username` never hands
out). `admin` is not an alias: the local form refuses it like any other name. It is the way
in while the provider is down and the account that approves the first users — the
provider's `admin` included, who waits for approval like everyone. `POST /api/auth/login` accepts it and nothing else: any other name is the same
`401 auth.invalid_credentials` as a wrong password, and the route never reads the `users`
table. Its sign-out has no `logout_url`. Its form opens at `/?auth=local` (any console
address with that parameter), and the console does not go on to the provider there. Nothing
on the way in an ordinary person sees names it: the console links to it only after a sign-in
came back with `auth.oidc_unavailable` or `auth.oidc_misconfigured` (9.1).

**The password is a generated secret — enforced.** The sign-in is reachable from the internet
(the NLB) and the user name is known. In `run_mode=prod` the process **refuses to start**
(`main._assert_production_is_authenticated`, a `RuntimeError` that never contains the
password) unless `core.config.admin_password_problem` finds nothing: at least 20 characters,
at least 8 different ones, at least two kinds (lower case / upper case / digits / other), and
not containing the administrator's user name. Refusing to start — rather than refusing the
sign-in — is deliberate: the mistake surfaces at deployment, not on the day the break-glass
account is needed. First boot stops even earlier on a password shorter than 20 characters
(`infra/ec2/bootstrap-host.sh`). Generate it (`openssl rand -base64 30`); dev mode keeps
whatever it is given.

**No per-name lock.** It is the break-glass credential: a lock on the name would let anyone
on the internet keep the operator out from everywhere.

**Per-source-IP window — checked BEFORE the password.** Failed sign-ins per transport peer in
a sliding window: `auth_login_ip_limit` (20) per `auth_login_ip_window_seconds` (300); `0`
disables it. Once a source has that many failures inside the window, **every** further attempt
from it — the correct password included — answers 429 `auth.rate_limited` + `Retry-After`
without comparing anything, until the oldest failure leaves the window; refused attempts are
not counted, so the wait never grows, and successful sign-ins never count. A source gets at
most 20 guesses per 5 minutes whatever it sends. **What a source is:** uvicorn binds
`127.0.0.1:8000` behind nginx; the systemd unit runs it with `--proxy-headers
--forwarded-allow-ips=127.0.0.1` and nginx sends `X-Forwarded-For`
(`infra/ec2/nginx-site.sh`), so on the host's own address (the EIP, open to `AllowedCidr`
only) `request.client.host` is the real client; behind the NLB (client-IP preservation OFF)
it is the NLB's private address, shared by every caller. **Consequence, accepted:** anyone on
the internet can keep the NLB's bucket tripped and so keep the built-in administrator from
signing in *through the NLB*. The operator's way in is then the host's own address, where
they are their own source; everyone else signs in at the provider and is not affected. An
nginx `limit_req` on this route would add nothing: behind the NLB nginx sees the
same shared address, so it could only repeat this window. In-process state
(`services/login_guard.py`): one uvicorn worker, a restart clears it; the maps are capped at
10 000 keys. Brute-force protection of everyone else's password is the provider's. The `/v1`
window keeps the after-the-failure shape (below): a credential is 256 random bits and a
valid one is never refused.

**Aged-out failures are forgotten permanently.** A failed attempt counts until
`auth_login_ip_window_seconds` after its recorded wall-clock timestamp, and the first read of
the window after that moment drops it for good (`SlidingWindow._trim` is a destructive head
trim of an arrival-ordered deque). A backwards clock step — an NTP correction — therefore
does **not** revive failures that had already aged out. The same holds for the `/v1` window.

**`/v1` credentials.** `require_caller` counts every 401 it raises (missing header, unknown,
revoked or ended credential) per source IP: `auth_api_credential_ip_limit` (20) per
`auth_api_credential_ip_window_seconds` (300) → one WARNING in the journal when the window fills.
It refuses nobody: an invalid credential is always a 401 (behind the NLB the source is
everybody, and a program whose credential ended must be told so). Valid calls have their own
limit, per person (`api-access.md` §4).

**Envelope.** Every 429: `{code: auth.rate_limited, message, detail: {retry_after}}` plus the
`Retry-After` response header.

**Journal.** Logger `launchpad.auth` (→ journald under systemd): one `WARNING` per window trip
(`login rate limit` / `/v1 credential rate limit`) and one when a session secret is generated;
logger `launchpad.oidc`: one `INFO` per first sign-in and per refused sign-in (its code), one
`WARNING` per provider call that failed (the address without its query, the provider's error
name) and per rejected token (the exception type). Never a password, a client secret, a PKCE
verifier, an authorization code or a token.

### 9.4 Sessions

**Session cookie.** `launchpad_session`: `HttpOnly`, `SameSite=Lax`, `Secure` when
`run_mode=prod`, when a provider is configured (`oidc_issuer`) or with `auth_cookie_secure` —
so only a provider-less dev console ever sends it in the clear —, **`Path=/api`**. (The name
carries no `__Secure-` prefix: with `Secure` forced the prefix would add only
protection against a cookie planted from a plain-http origin of the same host, which the
console does not serve.) A cookie is scoped by host and path
but not by port, so with `/` it would also travel to whatever else answers on the host — the
identity provider on another port of the same address, or under `/idp` of the same origin.
Lifetime `auth_session_ttl_seconds`: default and maximum **28800 (8 hours)**. It is an
**absolute** lifetime — the signed expiry is never refreshed on activity, so there is no idle
timeout: a session ends at issue + TTL, at the account's `expires_at`, when the account is
disabled / deleted (resolved per request), or when its epoch moves (below). Signing in again
is one click without a password only while the password was last entered at the provider
less than `auth_session_ttl_seconds` ago (`max_age`, checked again on the returned
`auth_time`); after that the provider asks for it.

**The sign-in's refresh token.** The callback keeps the provider's refresh token in
`oidc_sessions.refresh_token`, encrypted with a key derived from the session secret; it never
reaches the browser, a log or an API answer, and goes with the row (sign-out, ended sessions,
a deleted account, expiry). It is what a turn trades for the short-lived access token an
Agent's call to COA carries for the user — `docs/cn/interfaces/coa-delegation.md`. A refresh
the provider refuses for every sign-in of the account ends the account's console sessions.

**Revoked when the console forgets it.** Whenever such a row goes — sign-out, ended
sessions (a disabled account, the provider's logout notification), a deleted account, and
the sign-in's or the account's time running out (a pass every five minutes, and every
sign-in, forget what has lapsed) — the console also revokes the kept refresh token at the
provider (`services/token_revocation.py`): the standard revocation request (RFC 7009) to
the `revocation_endpoint` of the provider's metadata, as the console's own confidential
client. It is sent after the ledger's transaction committed, on a worker thread, with a
3-second timeout; it never delays or fails what ended the session, and a rolled-back change
revokes nothing. The tokens to revoke are written to the ledger
(`pending_revocations`, still encrypted) in the same transaction that forgets the sign-in, so
nothing is lost: a provider that cannot be asked is asked again by the pass every five minutes
(nothing is sent to it during the next 30 seconds) until it answers or the token is older
than any refresh token can be there (8 days — a WARNING then), and a process that stops right
after the commit leaves the rows for the next start. **When** a token is sent:
the tokens of one provider session (`sid`) are revoked when the console's last record of
that session goes — a `/v1` access credential shares the provider session of the browser
that confirmed it, and revoking any token of a session ends all of them at the provider —
and until then a forgotten record's token is held in that queue
(`docs/cn/interfaces/api-access.md` §7 has the table of every path). A provider whose
metadata names no (https) revocation endpoint lacks the capability `token_revocation`: nothing is sent, the log says so
once, and the token stays valid at the provider until it expires there.

**Session epoch.** The v3 cookie payload is `3:subject:user_id:epoch:expiry` and
`resolve_identity` refuses a cookie whose epoch is not the row's current
`users.session_epoch` (→ `401 auth.required`). `services/users.end_sessions` bumps it — and
deletes the account's `oidc_sessions` rows — when (a) the account signs out, (b) the provider
reports the identity's session ended (back-channel logout), (c) an administrator disables the
account, or (d) the provider's directory says the person may not sign in any more; the old
cookies stay dead when the account is enabled again. The built-in admin has no row, so its
epoch is `admin_session_epoch()` = the first 16 hex chars of
`sha256("agentcore-launchpad-admin-epoch:" + password + ":" + generation)`, where the
generation is a counter in the file `admin_session_generation` next to the session secret
(0600, survives a restart) that the administrator's sign-out increments — rotating
`LAUNCHPAD_AUTH_PASSWORD` or signing out ends every admin session.

**Sign-out.** `POST /api/auth/logout` ends the sessions **server-side** — the account's epoch
(or the administrator's generation) moves, so a copy of the cookie value is dead at once and
not merely forgotten by this browser; the cookie being stateless, that is every session of
the account, on every device —, clears the session cookie and the handle cookie, deletes the
`oidc_sessions` rows and answers the provider's end-session URL with `id_token_hint` (so the
provider does not show a confirmation page), `client_id` and
`post_logout_redirect_uri={public_base_url}/`. The console navigates there: without it the
provider's session would survive and the next "sign in" would be silent. `logout_url` is
`null` for the built-in administrator, for a session whose kept ID token is gone, and when the
provider's endpoints cannot be learned (never cached and unreachable) — the local sign-out
stands either way. Before it navigates the console leaves a mark in the tab
(`sessionStorage`, read once): the console the provider sends the browser back to then says
"你已退出登录。" with its sign-in button, and does not go straight on to the provider. That
holds also when the provider's session survived (an end-session call that failed): nothing
signs the person in again until somebody presses the button. The next time the console is
opened it goes to the provider's sign-in again, which asks for the password.

**The provider ending a session.** A sign-out in another application of the realm, or an
operator's "sign out all sessions", reaches the console as a back-channel logout token and
ends every console session of that account — not only the one that started from that provider
session: the console cannot tell them apart from the cookie alone, and ending too many costs
one click. The provider must be able to reach
`{public_base_url}/api/auth/oidc/backchannel-logout` and trust the console's certificate (the
shared CA in the provider's truststore).

**Disabling a person at the provider stops their console account and `/v1` access credentials**
(`services/idp_directory.py`). One operator action — the identity stack's `disable-user` —
is enough. The console asks the provider's directory whether the person may still sign in:
the identity stack's read-only function (`oidc_directory_function`, `<prefix>-<env>-idp-directory`,
action `get-user` by e-mail), invoked through the AWS API with the host's role. The host may
invoke that function only: it refuses every action but `get-user`, so the host cannot add,
disable or delete anybody at the provider. It asks (a) after every
back-channel logout of an account — `disable-user` disables and then ends the person's
provider sessions, which is what notifies the console — on a thread of its own, and (b) for
every account that is not disabled, every `oidc_directory_check_seconds` (default 900, 60 to
86400). A person who is disabled there, or no longer exists there, gets
`users.disable_for_provider`: status `disabled`, sessions ended, every `/v1` access
credential of theirs deleted, one transaction; the last-admin guard does not apply (the built-in administrator
remains). **Delay:** seconds when the person had a provider session to end; otherwise at
most `oidc_directory_check_seconds` (15 minutes by default) — also the bound when the
notification is lost. **Not undone automatically:** enabling the person again at the
provider changes nothing here; an administrator re-enables the account in Users, and the
`/v1` access credentials it had are gone for good (the person pairs again). **When the directory cannot be asked** (call
refused, function failed, malformed answer) nothing changes and the journal says so
(`directory: standing of an account not learned`): failing closed would let an outage of
that function sign everyone out. **Known limits:** the lookup is by e-mail — an address
changed at the provider by its administrator reads as "no longer exists" until the person
signs in again (accounts are disabled, never deleted, so nothing is lost); an account deleted
and opened again under the same address is told apart only once the directory reports the
account's id (`id` in the answer is compared with `idp_subject` when present; the identity
stack's `get-user` sends it). With `oidc_directory_function` empty none of this happens and
disabling at the provider leaves the console account and its credentials alone — `deploy_cn.py`
therefore requires the function's name.

**Session secret.** `routers/auth.session_secret()`: `LAUNCHPAD_SESSION_SECRET` when set;
otherwise `session_secret_file` (default `data/session_secret`, created with `O_EXCL` 0600 and
64 hex chars on first use; an empty file is regenerated; cached per path,
`reset_session_secret_cache()` for tests / rotation). `_signing_key =
sha256("agentcore-launchpad-session:" + secret)` — the admin username / password are not part
of it, so a leaked password cannot forge a cookie offline. Rotation on demand: set a new env
value, or delete the file and restart → every session is signed out once, and every sign-in
in flight starts over (the transaction cookie's key derives from the same secret).

### 9.5 Account-management guards

**Last-admin / self-delete guards.** `services/users.active_admin_ids(db)` = `role=admin`,
`status=active`, not expired. `apply_patch` refuses, before any mutation, a patch that would
take an active admin row out of that set — `role=member`, `status` ∈ {pending, disabled}
(invalid values keep their 400), a past `expires_at` — when no OTHER active admin row remains
(409 `users.last_admin {user_id, username}`); self-demotion is the same rule (allowed while
another active admin exists, resolved per request so the demoted session loses `/api/users`
at once). `delete_user(..., actor_user_id=)` refuses the caller's own row (409
`users.self_delete`; the config admin has `user_id=None`, so it never fires for it) and the
last active admin row (409 `users.last_admin`). **The config-driven admin does not count:**
it is a break-glass credential, and account management must never depend on it —
at least one real administrator row must remain; zero rows is a legal *starting* state, and
once one exists it is pinned until a second one is promoted.

### 9.6 Settings and tests

**Settings**: `oidc_issuer`, `oidc_client_id`, `oidc_client_secret`, `oidc_ca_bundle`,
`oidc_directory_function`, `oidc_directory_check_seconds`, `oidc_applications_function`,
`oidc_admin_group`, `oidc_groups_claim`, `auth_account_valid_days`, `auth_session_ttl_seconds`, `auth_login_ip_limit`,
`auth_login_ip_window_seconds`, `auth_api_credential_ip_limit`, `auth_api_credential_ip_window_seconds`,
`session_secret`, `session_secret_file`, `auth_username`, `auth_password`,
`auth_cookie_secure`, `public_base_url`, `coa_gateway_target`.

**Tests.** `tests/test_oidc_login.py` (the routes against a fake provider,
`tests/oidc_fakes.py`), `tests/test_oidc_rp.py` (TLS trust against a real HTTPS server with a
private CA, caches, settings), `tests/test_idp_directory.py` (the provider's directory),
`tests/test_auth.py`, `tests/test_login_protection.py`,
`tests/test_users_api.py`, `tests/test_users_patch_validation.py`,
`tests/test_users_approval_grants.py`, `tests/test_admin_guards.py`,
`tests/test_session_secret.py`;
`frontend/src/auth/AuthGate.test.tsx`. The rest of the suite gets its accounts from
`tests/accounts.py`, which calls the service functions the callback calls once the provider
has vouched for an identity. `tests/e2e/oidc-local/` walks the whole flow in a real browser
against a throwaway Keycloak (not part of `make verify`; needs docker). The hermetic suite
resets the peer windows around every test (`conftest.reset_login_guard`) because every
TestClient shares the `testclient` peer.

### 9.7 Applying for an account

Somebody without an account applies on **the identity provider's own registration page**:
a login name, a password (twice) and a contact address. The console never sees any of it.
What that creates is an account at the provider that **cannot sign in anywhere** — not here,
not at COA — until an administrator approves it: the provider's sign-in flow refuses it for
every client, it has no e-mail address (every verifier of COA and this console refuse a
token without one) and it is in no group (`coa/docs/cn/interfaces/idp.md` §8a). So while an
application waits the applicant has no console account, no session and no token; the
console keeps nothing about them.

| Route | Who | What |
|---|---|---|
| `GET /api/auth/oidc/apply` | PUBLIC | `302` to the provider's authorization endpoint: the sign-in request (code + PKCE, a transaction cookie) plus `prompt=create`, which makes the provider show its registration page. Nothing is typed or posted here. `404 applications.not_supported` when accounts are not applied for through this console |
| `GET /api/users/applications` | ADMIN | `?offset=&limit=&q=` → `{items: [{id, username, contact_email, applied_at, source, approvable, problem}], total, offset, limit, unclassified: [login name], unclassified_total, groups, registration: {open, reason}}` — one page of the applications that wait at the provider, by login name (`limit` at most 100, default 50; `q` keeps the login names that contain it), and in `total` how many wait in all; the groups an approval may add; whether the provider's page is open. Nothing limits how many people apply, so the provider pages and counts them itself and a page costs the same however many wait; an approval or a rejection asks the provider for the one application it names, never for the list. `unclassified` (at most 20 names) are accounts at the provider that cannot sign in and are **not** applications — an approval that stopped half-way, an account whose approval mark is missing. The page names them in a notice; approving or rejecting one answers `404 applications.not_found` here and is refused by the provider's function besides. Only an operator can act on them |
| `POST /api/users/applications/{id}/approve` | ADMIN | body `{groups?, workspace_ids?, extend_days?, expires_at?, permissions?}` (unknown keys 422). Answers the new console account, as `PATCH /api/users/{id}` does |
| `POST /api/users/applications/{id}/reject` | ADMIN | `{ok, rejected}`: the application is deleted at the provider; the login name is free again and nothing remembers the rejection |
| `POST /api/users/applications/reject` | ADMIN | body `{applications: [{id, username}]}`, 1 to 100: the ones selected on a page, rejected in one call. The provider checks each as it checks one rejection and keeps the ones it may not delete: `{rejected, not_found, refused}` (`refused` with `why`). How an administrator clears a flood of applications |

`GET /api/auth/status` carries `apply_url` (`/api/auth/oidc/apply`, or null): the console's
own sign-in page (9.1: shown when the console has something to say first) shows "apply for an
account" under the sign-in button only while it is set. The page a person usually sees is the
provider's sign-in page, whose own "申请账户" link Keycloak shows while the realm allows
registration. It is null
when applications are not supported, **and when the provider last said that its page is
closed** — the bundled provider lists `prompt=create` in its metadata only while the page is
open (an operator closes it; the number of waiting applications does not). The status route is
public and asks nobody: it reads the metadata this process last fetched. That is fetched at
the start of a sign-in and, where applications are supported, by a pass of the hub process
that asks the provider at start and every 60 seconds after
(`idp_applications.OfferWatch`) — somebody who only wants to apply starts no sign-in, so the
sign-in page follows the provider's page within a minute either way. A provider that cannot
be asked changes nothing: the sign-in page opens and shows what the provider last
said; before the process has heard from the provider the offer stands and the provider's own
page says if it is closed.

**Approving is one decision with two halves** (`services/idp_applications.py`), in this
order: (1) the provider lets the account sign in — it gets an address of its own
(`<login name>@platform.invalid`, as an account an operator opens without a mailbox) and
joins the groups the administrator left ticked; (2) the console account is created for that
identity (`iss` + the application's id, which is the token's `sub`) and approved with the
dialog's choices, through the same `apply_patch` as any approval: a business user unless a
permission was ticked, valid for `auth_account_valid_days` unless another length was given.
The person signs in once and is in. Before the first half the console checks its own side —
an account of another identity under that address (an earlier account of the same login
name) is `409 applications.console_conflict`, and nothing was decided. If the second half
fails after the first, nothing is lost: the person's first sign-in creates the usual
`pending` account.

**What an applicant typed is text from the Internet.** The login name and the contact
address are passed on as bounded, printable text and rendered as text. **The contact address
is never the account's e-mail**: nobody verified it, and COA grants access by e-mail. The
approval dialog says so, and reminds the administrator to confirm who the applicant is
through a channel on which they recognise them. An application whose login name is reserved
or outside the rule (the provider's entry refuses those on the form; one that got past it is
listed with `approvable: false`) can only be rejected.

**"Create data domains" is COA's role, ticked here.** Both approval dialogs (an
application, a pending account) and the account's page carry one chip under "Data service":
COA's platform role `namespace-creator`, whose holder creates data domains and owns the
ones created, sees and changes nobody else's, and administers nothing of the platform
(`coa/packages/control-plane/docs/authz-access-matrix.md`, "The namespace creator"). It is
not a console permission and no column, route or ledger row of the console knows it: the
page asks COA (`GET /grants?principal=User::<the account's e-mail>`) and writes to COA
(`POST /grants`, `DELETE /grants/{id}`) through the data pages' request function, as the
administrator who is signed in. So only somebody who is a platform administrator of the
data service can tick it; for anybody else the chip is off and disabled with the reason
(not such an administrator; the built-in administrator, who has no identity there), and it
is absent where the deployment has no data pages. In an approval the grant is made after
the approval went through, to the e-mail of the account the approval returned (never the
contact address); a grant that fails leaves the approval standing and is said as such. The
limit a grant made here allows is COA's default (5); the data service's members page
(below: the platform roles as a whole) changes it.

**An account's page shows what the account reaches in the data service (users and roles
are one place in the console).** Under "Roles in the
data service" (`frontend/src/v2/pages/users/DataAccess.tsx`, `dataAccess.ts`) an
administrator reads the account's platform roles and its role on each data domain — a role
granted to the account and a role granted to a group the account is in, with the group
named — and grants or revokes a role. The same rule as the chip above holds for all of it:
nothing is kept by the console, every read and write is COA's own API through the data
pages' request function as the administrator who is signed in, and COA decides. So what is
listed is what that administrator may read there — every data domain for a holder of
`platform-admin` or `platform-viewer`, their own data domains otherwise (the page says how
many were read, and names a data domain whose grants COA did not show) — and a control for
what they may not change is off with the reason: platform roles are a platform
administrator's, a role on a data domain is that domain's owner's or maintainer's as well.
COA has no listing of another person's grants, so the page reads `GET /grants?principal=`
for the account and for each of its groups, and `GET /namespaces/{id}/grants` for each data
domain listed (at most 200), and keeps the rows whose principal is the account's or one of
its groups' (compared the way COA keys a principal; a grant made to the account's
provider id instead of its address, which no page makes, is not found: the browser is not
handed that id). A role granted here names the role only (`POST /namespaces/{id}/grants` with
no table, column or metric restriction); narrowing stays on the data domain's own
Permissions page, to which every row links, and revoking a narrowed grant says that the
restriction goes with it. A role a group gives is not revoked for one member.

The account's groups come from the identity provider, which the console does not keep:
`GET /api/users/{id}/groups` (`ADMIN`) asks the provider's directory (`idp_directory.lookup`,
the read the periodic check makes) and answers `{known, groups}` — the bare names of the
groups, as a token's `groups` claim lists them and COA's `Group::<name>` principals name
them. `known: false` (no directory with this provider, the call failed, the account is not
there, or another identity holds its address there today) carries an empty list, and the page then says that only roles granted to the account
itself are listed. The route writes nothing.

**Everybody reads their own under "My access"** (`/v2/my-access`, `pages/MyAccess.tsx`): the
account and its validity, which member permissions are on — each with what it lets a member
do and the pages it lists, read off the navigation table — and the caller's roles in the
data service, which is COA's own profile page shown inside this one
(`frontend/src/coa-shell/embeds.tsx`). The page writes nothing and asks the data service
nothing for somebody it lists no data for. COA's members page (every holder of a platform
role, groups included, to grant and to revoke) is `?view=platform-roles` of the Users page,
and of "My access" for a holder of a platform role there who is not an administrator of the
console; the data-semantics centre lists neither page, and `/profile` and
`/identity` redirect.

**Errors.** `404 applications.not_supported` (no applications function, or another
provider's adapter), `503 applications.unavailable` (the function could not be asked — the
Users page shows a notice above the account list and the rest of the page works),
`503 applications.data_grants_unavailable` (an approval only: the function answered and could
not have the data service take back the grants of the login name's address; nobody approved),
`404 applications.not_found` (decided meanwhile; also an id that is not one),
`409 applications.refused` (the provider's function refused, with its reason — a group that
is not on its list, an account that is not an application),
`409 applications.console_conflict`.

**Which function.** The bundled provider's adapter invokes the identity stack's applications
function with the host's role: `oidc_applications_function`, or — the default — the name of
the read-only function with `-idp-directory` replaced by `-idp-applications`. A host
therefore needs no setting for it, and the host template grants the instance role exactly that
function (`deploy.md` §13). The function lists, approves and rejects accounts that may not
sign in yet, and deletes an account an approval let in (`DELETE /api/users/{id}`, above) —
never one an operator opened or changed since, and never an administrator; the provider's
administration function stays out of the host's reach. With the
`generic` adapter there are no applications: registering is that provider's business.

Tests: `tests/test_account_applications.py`, `frontend/src/v2/pages/users/Applications.test.tsx`,
`frontend/src/auth/AuthGate.test.tsx`; both products together:
`tests/e2e/oidc-local/applications.py`.

### 9.8 Console administrators by the provider's group

The identity provider has a group for the console's administrators — `launchpad-admins` at
the bundled provider, apart from COA's `Admin`. **A member is an administrator of the
console from their sign-in on**: the account is created `active` with `role = admin`,
without approval, and does not expire. Taken out of the group they are a member again. The
built-in administrator is then only what its name says: the way in on a new installation
before anybody is in the group, and while the provider is down.

**When the provider is asked** (`services/provider_roles.py`):

| When | From what |
|---|---|
| every sign-in, every confirmation of a `/v1` access credential (the person enters the password again; `api-access.md` §3) and every renewal of one (each trade of its refresh token — a turn that needs the person's token, the keep-alive every two hours — is answered with an ID token that restates the groups of that moment; `api_access.renewed`, verified by `oidc.refreshed_claims`: signature, issuer, audience, expiry, the account's own subject; no nonce, nobody authenticated) | the claim of the ID token that lists the person's groups — at the bundled provider `group_paths`, **full paths**, where the group is `/launchpad-admins`; at another provider the claim and the value the deployment names — in the token the back end itself got from the provider's token endpoint with its client secret and validated (signature, issuer, audience, nonce). Nothing a browser sends is read for it. A token without the claim says "in no group" |
| every directory check (§9.4: after a logout notification, and every `oidc_directory_check_seconds`) | the group paths `get-user` reports for the account (`groupPaths`; a function that reports names only says nothing). So a removal reaches a signed-in administrator within that interval, not at their next sign-in |

**The provider's silence and a `/v1` access credential.** A console session ends after
eight hours and its next sign-in asks the provider; a credential lives for days. Each time
the provider says an account is in the group — a token that lists it at any of the moments
above, or the directory — the account records when (`users.role_confirmed_at`). A
credential of an administrator the group made stops working once that is longer ago than a
console session may last (`auth_session_ttl_seconds`; `provider_roles.unconfirmed`, read by
`api_access._ended`): it is deleted, the account keeps its role — nothing says it left the
group — and pairing again asks the provider. With the bundled provider the word comes with
every renewal (two hours at most) and every directory check (fifteen minutes), so the limit
is met only when neither can be had; with a provider that offers neither (`generic` with
`oidc_admin_group`) such a credential lasts eight hours from the person's last sign-in or
confirmation. An administrator promoted by hand is not concerned.

**A sign-in, a confirmation or a renewal whose token lists no administrators' group, for an
administrator the group made** (`provider_roles.apply_at_sign_in`). The bundled provider leaves the claim out
altogether for somebody in no group, so "taken out of the group" and "the client's group
mapper is broken" look the same in a token. Before such a sign-in demotes the account, the
directory is asked once:

| The directory says | What happens |
|---|---|
| not in the group | demoted, every session ended (the row below) |
| **in** the group | token and directory disagree: nothing is changed, **this sign-in is refused** — `?auth_error=auth.oidc_misconfigured` — and an error is logged (a confirmation is refused with the same code; a renewal does not count: the token the provider returned is not kept, a turn is refused with that code, and the credential lasts only as long as the token it already holds — eight idle hours). The built-in administrator is the way in until the mapper is restored (a run of the provider's initializer) |
| it cannot be asked (no directory for the adapter, the call failed, it answers for another account, it reports no group paths) | demoted: towards less privilege when nothing confirms the role |

An account whose role did not come from the group is never asked about: somebody in no
group, an administrator promoted by hand and a first sign-in are not affected. The directory
is asked before a role is taken away, never before one is given.

**What a change does.**

| The provider says | The account |
|---|---|
| in the group | `role = admin`, `role_source = idp_group`; `pending` → `active`; `expires_at` cleared. A `disabled` account stays disabled: disabling one account is the console's decision and the group does not undo it |
| no longer in the group, and the role came from the group | `role = member` with the permissions the account stores (none stored = a business user); the validity starts now for `auth_account_valid_days`; **every session of the account ends**, and with them its `/v1` access credentials (`users.end_sessions`). The account stays `active` |
| not in the group, role given by hand in Users | nothing: an administrator somebody promoted in the console is not the group's to take away |
| the provider gives no say (no group for the adapter; a directory that reports no groups; a directory that cannot be asked) | nothing |

**The console does not overrule the provider.** For an account with
`role_source = idp_group`, `PATCH /api/users/{id}` with `role`, `extend_days` or `expires_at`
is `409 users.role_from_provider` — the next sign-in would undo the change without anybody
being told. Users shows where the role comes from ("from the identity provider's group") and
the controls that would change the role or the validity are off, with the reason. Disabling
the account stays the console's. Deleting it does not: an account is deleted
on both sides or not at all (9.2, "Deleting an account"), and the provider keeps an account
that is in its administrators' group — `409 users.identity_kept`, nothing changed; an
operator takes the person out of the group first. `serialize` carries `role_source`
(`"idp_group"` or null).

**The last-administrator guard (§9.5)** counts a group administrator like any administrator
row, so disabling or deleting the only one by hand is `409 users.last_admin`. A
demotion by the provider is **not** subject to it — like `disable_for_provider`, it is the
provider withdrawing a person, and the built-in administrator remains.

**Who can make an administrator.** Whoever can change the group's members at the provider:
with the bundled provider, operators only, through the administration function (`add-user`
with the group; `remove-from-group`). The console's host cannot (it may invoke the read-only
and the applications function, and an approval of an application can never add this group).
At the bundled provider the group is matched **by its full path** (`/launchpad-admins`, a
top-level group): a group of the same name nested under another group
(`/launchpad-users/launchpad-admins`) is another group and makes nobody an administrator —
the bare names of the `groups` claim, which COA reads, could not tell the two apart, so the
console does not read that claim for this. Renaming or deleting the group at the provider
demotes every administrator it made at their next sign-in or directory check.

**Once no group decides any more** — another provider whose deployment named a group and
later withdrew it — the role a group once gave can be changed by hand again (the `409`
above is only raised while a group is configured), and the account's `role_source` is
cleared by that change.

**Another provider** (`generic` adapter): nobody is an administrator by group unless the
deployment names one — `LAUNCHPAD_OIDC_ADMIN_GROUP`, compared exactly with what the claim
lists, and, when the claim is not `groups`, `LAUNCHPAD_OIDC_GROUPS_CLAIM`. Without them, the
built-in administrator approves the first person and promotes them by hand. With the bundled
provider `LAUNCHPAD_OIDC_ADMIN_GROUP` renames the (top-level) group the console looks for,
and `LAUNCHPAD_OIDC_GROUPS_CLAIM` is left empty (`group_paths`).

Tests: `tests/test_provider_roles.py`, `frontend/src/v2/pages/users/actions.test.tsx`;
`tests/e2e/oidc-local/applications.py` (an operator puts an account in and takes it out).

## 10. Model providers are owner-bound resources

**Model providers are owner-bound resources.** Administrators and members alike add, change
and delete the providers they added themselves; an administrator may also change or delete a member's.
`model_providers` is one of the stamped kinds — `created_by` (`users.id`) / `created_by_name` through
`services/creators.py`, plus a `scope` (`personal` | `workspace`). The two rules of §7 and §8 apply
in their order, hub-globally (identical under `shared` and `isolated`): a member SEES every
`workspace`-scope provider and their own `personal` ones — another member's personal provider is
`404 model_provider.not_found` on every route — and may CHANGE only the rows their account created
(`403 model_provider.forbidden {provider_id, action, created_by, created_by_name}`, raised by a
dependency before the body is validated); a NULL creator (the config admin's rows)
is an administrator's. Administrators see and change everything, and alone
set or flip `scope: workspace`. Sharing TRANSFERS the row to the workspace:
`created_by` becomes NULL, the former creator loses every mutation right and the journal
note names them; on a workspace-scope row `base_url`, `credential_ssm_parameter` and the key are
an administrator's whoever the creator is (403 `model_provider.forbidden {action}`) — the
creator keeps label / enabled / models (`model-registry.md` §4.1). A `created_by` that holds
a user name is re-pointed once by `_migrate_creator_columns` (`model_providers` is in
`_LEGACY_USERNAME_CREATOR_TABLES`; `system` / `bootstrap` record no creator), and a row
without a `scope` reads as `workspace`. What a member may USE follows the same line: the catalog offered
(`GET /api/capabilities`) is the shared providers' models plus their own,
and naming another member's personal model is `422 agent.model_not_visible` on deploy /
redeploy (`run.model_not_visible` for an evaluation actor; `models.model_not_visible` where the
hub itself would spend the key — a judge / derived evaluator's model, a plan approval's judges,
a recommendation's reflection model, the hub judge builder) — the owner or an
administrator may still deploy it. Contract and the owner-derived credential references: `model-registry.md`
§4.1; tests `tests/test_model_provider_ownership.py`, `tests/test_model_provider_visibility.py`.
