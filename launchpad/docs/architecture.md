# Architecture

Launchpad is one console over one backend. It gives Amazon Bedrock AgentCore in
`cn-northwest-1` a create, deploy, invoke and observe workflow, and it hosts itself the
services AgentCore does not offer in the China regions. This page is the map. Each
section names its code and links to the contract under `docs/cn/interfaces/` that holds
the detail.

中文版: [architecture.zh-CN.md](architecture.zh-CN.md)

## What runs where

```
 Browser
    │ https :8443
    ▼
 EC2 host ───────────────────────────────────────────────────────────────┐
 │ nginx          console files · /api, /v1 → backend · data pages → COA │
 │ backend        FastAPI on 127.0.0.1:8000, one process                 │
 │                deploy jobs · invoke chain · evaluation · policy hub   │
 │ policy engine  Cedar service, called by the gateway interceptor       │
 │ data volume    SQLite ledger (data/launchpad.db), media               │
 └───────────────┬────────────────────────────────────────────────────────┘
                 │ boto3 (SigV4)
                 ▼
 AWS cn-northwest-1
   AgentCore      Runtime · Gateway · Identity · Code Interpreter · Browser
   This build's   S3 artifacts · ECR · CodeBuild · per-agent IAM roles ·
   own stacks     OpenSearch domain · SQS + extractor Lambda · interceptor Lambda
   Telemetry      CloudWatch Logs (aws/spans and the runtime log groups)

 Outside the account's AgentCore services
   Model gateway      an OpenAI-compatible endpoint an administrator registers
   Identity provider  Keycloak (OpenID Connect), shared with the data service
   Data service (COA) semantic layer the data pages and data agents call
```

The backend is the only thing that talks to AWS. It builds every boto3 client in
`app/services/aws_clients.py`, keyed by the workspace the request names, and a guard test
fails on a client built anywhere else. ARNs and hostnames are built from the workspace's
partition, never written as `arn:aws:` literals.

AWS is the source of truth for resources. The ledger holds identifiers, ownership and
derived progress. Runtime status, versions and traces are read back from AWS.

## What AgentCore provides and what this build hosts

| Capability | Where it runs |
|---|---|
| Runtime | AgentCore. Every agent is a Runtime, created with `platformVersion="V2"`. |
| Gateway | AgentCore. One gateway per environment, AWS IAM (SigV4) inbound only. |
| Identity | AgentCore. Credential providers for outbound credentials and model keys. |
| Code Interpreter, Browser | AgentCore. |
| Telemetry | CloudWatch Logs, read with Logs Insights. |
| Harness | This build. A Harness agent is a Runtime rendered from the platform's templates. |
| Memory | This build: S3 session snapshots, an OpenSearch index, an extractor Lambda. |
| Knowledge bases | This build: S3 documents and one OpenSearch index per knowledge base. |
| Registry | This build: records in the ledger, skill bundles in S3. |
| Policy | This build: a Cedar engine on the host and an interceptor Lambda on the gateway. |
| Evaluation | This build: an evaluation worker that runs as a Runtime. |
| Models | None in the account. Every model call goes to the registered model gateway. |

Memory, the Registry, knowledge bases and policy each sit behind a Protocol module
(`services/{memory,registry,knowledge,policy}_backend.py`) with a `set_backend()` slot.
A router answers `503 feature.unavailable` until a backend is registered.
`Settings.features` lists the modules a deployment exposes. `GET /api/capabilities`
serves that list, and the console builds its navigation from it.

## Models

No model is built in. An administrator registers the model gateway under Configuration →
Model Providers: an OpenAI-compatible endpoint (LiteLLM), the models it serves, and its
API key. The only provider kind is `openai_compatible`.

The catalog is data in the ledger (`model_providers`, `models`, `model_catalog_changes`).
`services/model_registry.py` publishes it as an immutable snapshot, and every reader goes
through the function views of `schemas/agent.py` (`allowed_model_ids()`,
`model_capabilities()`, and so on). A fresh environment has an empty catalog. A request
that needs a model is then refused with `model.none_registered`, `model.default_unset` or
`embedding.none_registered`, never pointed at a model that does not exist.

Keys never reach IAM, the ledger or the API. A provider's key lives in an SSM
SecureString and in an AgentCore Identity API-key provider named
`launchpad-<provider>-<env>`. A runtime exchanges its workload token for the key
(`GetResourceApiKey`) and holds it in memory. No role carries a model-invocation action.

The platform's own jobs each use a model role (`services/model_roles.py`):
`agent_default`, `judge`, `failure_detection`, `actor`, `prompt_opt`, `memory_extract` and
`embedding`. An eighth role, `judge_fallback`, is the model an evaluation judges a case on
again when the judge ran out of output budget; left empty, there is no such retry. An
administrator picks the model of each role. A chat role nobody picked follows
`agent_default`; `judge_fallback` does not.

Contracts: [model-registry.md](cn/interfaces/model-registry.md),
[model-credential.md](cn/interfaces/model-credential.md).

## Creating an agent

### Three methods, one pipeline

`AgentSpec.method` is one of three values. All three converge on the same ordered
stages in `backend/app/deployer/pipeline.py`:

```
generate → package → provision → deploy → register
```

| Method | What it deploys | Module |
|---|---|---|
| `harness` | The platform's Harness: a declarative agent with native tools, skills, memory and knowledge bases. Two agent loops, fixed at creation by `harness_template`: `launchpad` (Strands) and `deepseek`. | `deployer/harness_local.py`, `deployer/harness_dsh.py` |
| `zip_runtime` | The platform's Strands template, over HTTP or A2A. | `deployer/zip_runtime.py` |
| `byoc` | Code the member wrote: a Python zip, a Dockerfile context, or an image already in the account's ECR. | `deployer/byoc.py` |

A method registers one callable per stage with `register_method()` and declares what it
can render in a `MethodCapabilities` record: tool types, auth modes, protocols, memory,
knowledge bases. `services/method_validation.py` checks every creation request against
that record, so an unsupported combination is a 422 at the request and never a failed
deploy. `GET /api/capabilities` publishes the same records for the wizard.

What the stages do for the two platform-rendered methods:

1. `generate` renders the entrypoint and its support modules from `app/templates/`.
2. `package` resolves and installs the requirements for linux/aarch64, zips the tree and
   uploads it to the artifacts bucket.
3. `provision` creates or reconciles the agent's own execution role.
4. `deploy` calls `CreateAgentRuntime` or `UpdateAgentRuntime` and polls until READY.
5. `register` writes the agent's A2A record into the Registry and submits it.

For BYOC, `generate` verifies the upload and renders nothing, and a Dockerfile context
is built into an image in CodeBuild during `package`.

### One place assembles a version

`deployer/version_build.py` produces the package, the zip and every argument of the call
that publishes a version. The deploy stages use it, and so do the two versions a canary
publishes (its candidate and the version a rollback restores). What a version carries is
read off its package and stamped on the agent when that version goes live
(`version_build.stamp_live`). A scan in `tests/test_version_build_is_one_place.py` fails
on a second place that renders or zips a package.

### Job/event model

Creating an agent returns `202` with a `job_id`. The deploy job runs on a background
thread, appending one JSONL event per stage transition to `Job.log`.
`GET /api/jobs/{id}` returns those events and `GET /api/agents/{id}` returns the
`Deployment.stages` array. The agent moves `deploying → active` (or `failed`) as the job
finishes.

Stage progress is persisted, so a restarted backend resumes from the first stage that
did not succeed (`resume_pending_jobs()` runs on startup). Stages are therefore written
to be idempotent.

A failed update-mode job keeps the live version. When a re-publish
(`POST /api/agents/{id}/redeploy`) fails before its `deploy` stage ran, or after it
finished, the `Job` and the `Deployment` are `failed` but the `Agent` goes back to
`active`, keeps serving the previous version, and the read model carries
`last_deploy_failed: true` / `last_deploy_error`. A first deploy, a cold re-publish of a
`failed` agent (nothing serves yet) and a failure inside the `deploy` stage itself still
mark the agent `failed`.

A stage whose build subprocess was killed by a signal is `interrupted`, not failed. If
the backend is shutting down, the job resumes at the next start. If the backend keeps
running, the stage is re-run once, and a second kill fails the job.

Contract: [agents.md](cn/interfaces/agents.md).

### Execution roles

Every agent gets its own IAM role, derived from its spec by `services/agent_iam.py`. The
role grants what the spec uses and nothing else. An agent with skills can read its own
skill prefixes. An agent with memory can write its own snapshot prefix and search its
environment's memory index. Model access is one statement on the environment's
credential-provider family (`ModelCredentialApiKey`), because no statement names a model.

The role is created in `provision`, rewritten on every re-publish so a dropped capability
shrinks it, and deleted after the runtime. The console host may create a role only under
the environment's permissions boundary (`services/role_boundary.py`). A grant the
boundary does not cover is accepted by IAM and has no effect, so a new action goes into
the boundary first. [deploy.md](cn/interfaces/deploy.md) §14 has the rules.

Per-agent roles do not isolate memory. Memory is partitioned by the actor id (see
[Memory](#memory)).

### What goes into a build

Dependencies are resolved, locked and verified. The `package` stage runs
`uv pip compile --generate-hashes` for the deploy target (aarch64, defined once in
`app/core/runtime_target.py`) with wheels only, then installs the same candidates with
`--require-hashes`. The lock ships in the zip as `requirements.lock`. A resolve failure
fails the stage.

Member text never becomes a build option. A `spec.requirements` entry, or a line of an
uploaded `requirements.txt`, must parse whole as one PEP 508 requirement
(`schemas/requirements.requirement_line`). A direct URL is refused. `uv`, `pip` and `git`
run with an allowlisted environment (`core/build_env.build_env()`), never the backend's
own, which holds secrets.

A skill path is a skill of this workspace: `s3://<artifacts bucket>/skills/_v/<id>/<name>/`
for one version of a Registry skill, or `…/agent-skills/<id>/<name>/` for a bundle
attached without a record. A spec may name a Registry skill only while its record is
APPROVED, and the stored spec is pinned to the approved version at each publish
(`method_validation.require_approved_skills`).

Container images are deployed by digest, and ECR's scan result gates the deploy
(`image_scan_enabled`, `image_scan_block_severities`). A scan that could not be read is
logged as such and never counted as clean.

Failure text kept for people (job logs, `error` columns) passes through
`core/secret_mask.py`, so a secret the process knows is replaced with `[redacted]`.

### BYOC — bring your own code

A BYOC agent is code that satisfies the Runtime contract: ARM64, port 8080,
`POST /invocations` and `GET /ping`. Chat, `/v1` and evaluation replays read whatever it
answers through one parser (`services/agentcore/runtime.py`), which prefers
`{"result": …}` or the platform's SSE events and falls back to the first conventional
text key.

`spec.byoc.artifact_kind` picks the path. `code_zip` is uploaded with
`POST /api/agents/uploads`, its `requirements.txt` is resolved like a platform build,
and nothing is executed on the host. `container_source` is a Dockerfile context built in
CodeBuild. `container_image` must live in the workspace's own account and region.

The platform sends `actor_id` in the request body: `<agent id>__<caller's user name>`
for a person's turn, and a partition of its own for every replayed session. BYOC code
that keeps memory should key it on that value. The platform does not review or scan the
code, and it cannot wire tools, skills or knowledge bases into it. Samples:
[`samples/byoc/`](../samples/byoc/README.md).

### System presets

A system preset is an agent whose spec belongs to the platform. The one preset is the
evaluation worker (`launchpad-eval-worker`), rendered from `templates/eval_worker/` as a
bare `zip_runtime` Runtime. `Agent.system_key` marks the row and is never settable from
a request. The ordinary redeploy and delete routes refuse a preset before any AWS call,
and administrators install, repair and uninstall it through `/api/system-agents`.
Nothing installs on startup or on a read. A sweep repairs an installed preset after a
new build or a model catalog change (`system_agents/auto_repair.py`).

### Spec snapshots

`Agent.spec` is overwritten on every publish. `services/snapshots.py` keeps one row per
publish in `spec_snapshots`, with a per-agent `seq`. `deployer.pipeline.create_deployment`
writes the row in the same transaction as the Deployment and the Job. On success the row
is stamped with the AWS version and the spec the job packaged, not the agent row's spec
at that moment. A canary's promote and rollback write their own rows.

Evaluation reads `seq` as the version a run measured, and the agent page diffs two
snapshots (`GET /api/agents/{id}/snapshots/diff`). There is no rollback route. A redeploy
publishes any spec.

## The invoke chain

The Chat playground (`/api/chat/{id}`) and the public API
(`/v1/agents/{id}/invoke` + `/invoke-stream`) share **one** entry point,
`app.services.invoke.invoke_agent_text` (and `app.services.chat.chat_stream` for
SSE), so both entrances behave identically. `/v1` adds its own authentication, a
person's access credential, and nothing else.

```
console /api ─┐
              ├─▶ invoke_agent_text / chat_stream ─▶ InvokeAgentRuntime (SigV4)
public  /v1 ──┘                                          │
                                                         ▼
                                         the agent's Runtime session
                                           ├─ model gateway
                                           ├─ memory (S3 snapshots, recall)
                                           ├─ gateway tools (MCP over SigV4)
                                           │     └─ interceptor → policy engine
                                           └─ spans → CloudWatch
```

Rules that hold on every entrance:

- A `session_id` continues a conversation only for the person who opened it, or for an
  administrator. Another person's id is `404 chat.session_not_found`
  (`invoke.own_session`).
- Whose turn it is comes from the caller, never from the request. No entrance takes an
  `actor_id`. The memory partition is `scoped_actor(agent, <the caller's user name>)`.
- A failed turn tells its sender which kind of failure it was and never what the failing
  service wrote. `services/turn_errors.turn_failure` builds the answer, and the raw text
  goes to the backend log.
- AgentCore ends an idle runtime session after about 15 minutes. A turn refused at that
  moment is sent again by the backend for the platform-rendered methods, and answers
  `503 agent.runtime_starting` for the rest.

Platform-rendered agents stream. The template drives the agent from an async generator
and yields `delta`, `tool` and `complete` events, which the backend forwards as SSE
without waiting for the end. An A2A agent's answer is forwarded when it is complete. A
console turn is detached work
(`services/chat_turns.py`), so closing the browser tab does not stop it. Stopping is a
request: `POST /api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop`.

Attachments use one contract on every entrance: `attachments: [{name, media_type,
data}]`. `services/attachments.py` validates them once. The ledger stores names, types
and sizes, never bytes.

Contracts: [assistant-turns.md](cn/interfaces/assistant-turns.md),
[api-access.md](cn/interfaces/api-access.md).

## Tools, the gateway and policy

### The gateway

The bootstrap creates one gateway per environment, `launchpad-gw-<env>`, with AWS IAM
inbound auth and no target. Nothing is built in: a gateway offers what somebody attached
to it through a Registry import, the Outbound credentials page, or the data-service
wiring. An agent reaches the gateway as itself, signing with its execution role
(`templates/sigv4_gateway_transport.py.tmpl`, [gateway-iam.md](cn/interfaces/gateway-iam.md)).

Several environments may share one AWS account, so "what is in the account" is never an answer to a member. A
gateway belongs to the environment when its bootstrap recorded it or an administrator
adopted it (`services/gateway_ownership.py`, table `managed_gateways`). Any other gateway
is absent from a member's list and 404 by id. The Gateways & tools page
(`routers/governance.py`) reads the environment's gateways and their targets, manages
rate limits, and re-synchronizes an MCP server target.

### Outbound credentials

A Connection is one AgentCore Identity credential provider (OAuth2 or API key). A tool
or a gateway target names a Connection, and the secret lives in AWS only. Three acting
modes exist: `as_agent`, `as_user` (the person consents once) and `obo`. The last two on
a gateway target need a JWT-inbound gateway, which this build does not have.
[identity.md](identity.md) has the whole model.

### Policy

A policy engine is a workspace resource. Policies belong to an engine. A gateway is
attached to at most one engine in `LOG_ONLY` or `ENFORCE` mode, and one engine may serve
several gateways (`services/policy_engines.py`, routes under `/api/policy-engines`).

Only tool calls at the gateway are decided. The interceptor Lambda
(`app/policy/interceptor/`) receives each MCP request, verifies the principal token the
hub signed for the turn, and asks the Cedar engine on the host (`policy-engine/`, Rust).
An attached engine with no policy denies. An engine failure denies in `ENFORCE`. A
gateway with no engine is unguarded. Every decision is a `policy_decisions` row, mirrored
to a CloudWatch log group by `services/policy_audit.py`.

The same interceptor puts a person's data-service token on calls to the data target. The
hub seals the token into the principal token (`services/coa_seal.py`), and the
interceptor opens it. A runtime never holds that token in the clear. A call to the data
target without a person's token is refused.

Contracts: [policy-engines.md](cn/interfaces/policy-engines.md),
[policy-principal-contracts.md](cn/interfaces/policy-principal-contracts.md),
[coa-delegation.md](cn/interfaces/coa-delegation.md).

## Memory, knowledge bases and the Registry

### Memory

`SelfHostedMemoryBackend` (`services/memory_selfhosted.py`) implements the
`MemoryBackend` Protocol. Short-term state is the session snapshot a runtime writes to
S3 through the rendered `launchpad_memory` library. After each turn the runtime queues a
message, and the `memory-extractor` Lambda (`infra/stacks/memory_stack.py`) turns the
conversation into long-term records in the environment's OpenSearch domain: facts,
preferences and per-session summaries.

A memory namespace is keyed on the actor alone, so the platform folds the agent into
it: `scoped_actor(agent_id, human)` gives `<agent>__<human>`. A replay the platform
starts gets a partition of its own, `<agent>__replay-<job>-<session>`, and the hub
deletes it when the job is over.

Contracts: [memory-backend.md](cn/interfaces/memory-backend.md),
[memory-runtime.md](cn/interfaces/memory-runtime.md).

### Knowledge bases

`SelfHostedKnowledgeBackend` (`services/knowledge_selfhosted.py`) stores documents in
the artifacts bucket under `kb/<kb_id>/` and chunks in one OpenSearch index per
knowledge base. The row is in the ledger (`knowledge_bases`). There is no AWS knowledge
base resource. An agent that mounts a knowledge base gets two tools, `kb_search` and
`kb_deep_search`, which run k-NN queries with the registered embedding model.

Changing the active embedding model while an index holds documents is refused with
`409 embedding.reindex_required`.

Contracts: [knowledge-backend.md](cn/interfaces/knowledge-backend.md),
[kb-runtime.md](cn/interfaces/kb-runtime.md).

### Registry

The Registry catalogues three kinds of record: A2A agents, MCP servers and skills
(`services/registry_local.py`, table `registry_records`). A record moves
`DRAFT → PENDING_APPROVAL → APPROVED`, and an administrator decides. Every deploy
registers the agent's A2A record. A gateway can be imported as one MCP record that holds
its tool catalog.

Approval gates what an agent may attach. Each write of a skill's content goes to a new
S3 prefix, and an agent reads the version that was approved until its next publish.

Contract: [registry-backend.md](cn/interfaces/registry-backend.md).

## Evaluation and canaries

The evaluation engine runs on the evaluation worker, a Runtime of its own. The hub
writes a job to S3, invokes the worker, and reads the results back
(`evaluation/runtime_executor.py`, `services/strands_eval/`). Up to
`eval_max_concurrent_runs` runs execute at once.

A run scores one of three scopes: a dataset (the worker replays each scenario against
the agent), named sessions, or a time window of existing traffic. Evaluators are
built-in judges, custom judges and code evaluators. Online evaluation scores a sampled
share of live sessions on a schedule. SCORE NOW scores one session in-process.

Two rules shape who an evaluation acts as and who reads it:

- A replay is sent as the person who started it. The job carries that person's principal
  token and, for a data agent, that person's sealed data-service token. A replay that
  cannot be sent as its initiator is refused.
- An evaluation is read by its starter, the creator of the evaluated agent, and an
  administrator (`evaluation/eval_access.py`). A member evaluates the conversations they
  opened. Judging everybody's is an administrator's to start.

The plan wizard (`evaluation/plan/`) drafts golden tests and evaluators for one agent
with the `agent_default` model. The person reviews every generated scenario before
anything is created.

A runtime canary tests a new version against the one in service. The hub publishes the
candidate as a version of the same Runtime, pins both versions behind named endpoints,
and routes each session to one arm by a hash of its id (`optimization/routing.py`). It
ramps 90/10, 50/50, 1/99. A verdict that names a winner needs `verdict_min_arm_n` scored
records in each arm. The candidate and the version a rollback restores are both built by
`version_build`. A promote publishes nothing: it records the candidate's spec as the agent's.

Contract: [evaluation-engine.md](cn/interfaces/evaluation-engine.md).

## Observability

The observability page reads CloudWatch with Logs Insights: `aws/spans` and the
per-runtime log groups (`observability_spans_source` narrows it to one). Trace and
session lists, span trees and token counts come from spans. A session's transcript comes
from memory and the chat ledger. Views are cached for 60 seconds.

Telemetry storage is the account's, so every read asks whose a call is
(`services/observability_access.CallRule`). A call the ledger gives somebody is that
person's and an administrator's. A call it gives nobody is read by the creator of the
agent that served it and by an administrator. The dashboard is computed from the rows
the caller's own lists show, so no figure counts more than a list carries.

Contract: [observability.md](cn/interfaces/observability.md).

## Sign-in, accounts and authorization

Everyone signs in at the shared identity provider. The backend is the relying party
(`services/oidc.py`: Authorization Code with PKCE). After a sign-in it issues its own
session cookie, so no token of the provider reaches the browser. A first sign-in creates
a `pending` account, and an administrator approves it on the Users page. Console
administrators come from the provider's group `launchpad-admins`.

One local account exists: the built-in administrator `local-admin`, set in the host's
configuration. It has no ledger row and no identity at the provider. It is the way in
while the provider is down, and it approves the first accounts.

Authorization is resolved per request from the `users` row, never from the cookie, so
disabling an account takes effect on the next request. One table,
`backend/app/core/route_policy.py`, classifies every `/api` route, and a route without
an entry does not serve. A newly approved member is a business user: they can talk to
agents and manage their own `/v1` credentials. An administrator grants the other
permissions by name (`agents.deploy`, `eval.run`, `identity.manage`, `policy.manage`,
and so on).

A program calls an agent as a person, with `Authorization: Bearer lpat_…` on `/v1`
(`services/api_access.py`). The credential is the account's and ends with it. Nobody
gets one from a console session alone: every confirmation goes through the provider
with a fresh authentication.

Contracts: [users-and-ownership.md](cn/interfaces/users-and-ownership.md) §9,
[api-access.md](cn/interfaces/api-access.md).

## Who sees what

Every user-managed resource records its creator (`created_by`,
`services/creators.py`). Three rules build on that column:

- Changing or deleting a resource is the creator's or an administrator's
  (`services/ownership.py`).
- A workspace is `shared` or `isolated`. Under `isolated`, a member sees a resource only
  when it is theirs, has no creator, or belongs to a current administrator
  (`services/visibility.py`). A hidden id answers the kind's ordinary not-found.
- A conversation is private in both modes. What was said to an agent is read by the
  person who opened the conversation and by an administrator
  (`services/session_visibility.py`).

Contract: [users-and-ownership.md](cn/interfaces/users-and-ownership.md) §7.

## Workspaces — multi-account/multi-region environments

Every environment the console manages is a **workspace**: one
`(account_id, region)` pair (UNIQUE-constrained) carrying its own AgentCore
resource map on a ledger row (`workspaces` table). The hub's own
environment is the reserved `default` workspace, whose row mirrors
`config/launchpad.yaml` on every startup; all other workspaces are
row-authoritative and are provisioned by a console-driven, resumable
**bootstrap job** (`POST /api/workspaces/{id}/bootstrap`, eleven idempotent
stages: validate-access → iam → model-credential → storage →
codebuild → gateway → registry → memory → observability → policy →
finalize; `model-credential` registers each model provider's API
key as an AgentCore Identity provider in the workspace's region (a provider without a
key is reported, not an error; an empty registry is a no-op) and the key
material is never written to the row or the job log, `gateway` creates the
shared MCP gateway with IAM inbound auth and no targets (a gateway gains
its targets from the Registry and the Connections page), `registry` records the local
Registry identifier `local-<workspace_id>` and imports the default records
best-effort, `memory` inherits the hub's self-hosted substrate only for a
hub-colocated workspace and records `memory_unavailable_reason` anywhere else,
`observability` / `policy` degrade with a reason instead of
failing).

`validate-access` probes, with the hub's credentials, every service
the later stages depend on in the WORKSPACE's region (AgentCore control plane,
S3, ECR, CodeBuild, IAM) — ECR, CodeBuild and IAM by NAME, against the exact
repository, project and regional execution role the later stages create, a
not-found answer counting as usable, so the hub's resource-scoped ops policy can
grant every probe — and fails the job before anything is created
when one of them refuses — the detail names the service, the operation, the
region and the error code — or when a service has no endpoint there (region not
supported); a probe that gets no usable answer (a transport timeout, a throttle,
a 5xx) is retried once and then fails the stage as transient — retry, naming the
service, the operation and the redacted cause, never as a region or permission
verdict. It also refuses a region that already hosts a foreign Launchpad
deployment, and IAM roles are adopted only when they carry the
`launchpad:workspace` tag.

Every stage records the identifiers it produced on
the workspace row as it goes, so a stage that fails leaves the job `failed`
with the stage's detail, the workspace `failed`, and the resource map exactly
as the previous stage left it; the next `POST /api/workspaces/{id}/bootstrap`
is a resume — the stages the previous full job completed are carried forward
as `succeeded` and the run continues from the first one that did not. A job
interrupted mid-run (a backend restart) is left `running` with its stage
`running`; `resume_pending_jobs()` adopts it on startup and continues from the
first stage that has not succeeded, reading the identifiers the interrupted run
already recorded, so no resource is provisioned twice. While a
job owns the workspace (`bootstrapping`) and once it is `ready`, another
bootstrap is refused with `409 workspace.bootstrap_conflict`. With the body
`{"validate_only": true}` the route runs the `validate-access` stage alone: a
validate-only run provisions nothing, hands the workspace back the status it
had when it ends, and is never carried forward by a later full run.

A workspace in another account carries a `role_arn` and an `external_id`. The hub
assumes that role, and every call for the workspace signs with it: bootstrap, build,
invoke, CloudWatch read. The spoke role ships as plain CloudFormation
(`infra/spoke/launchpad-workspace-role.yaml`).
[cross-account-workspaces.md](cross-account-workspaces.md) has the setup and the trust
boundary. `POST /api/workspaces/preflight` probes the pair with one AssumeRole before
anything is recorded.

**Request boundary.** Console requests name their workspace with an `X-Workspace`
header. Resolution runs inside the route-policy dependency: the grant check (a member
needs a `user_workspaces` row, an administrator does not), a readiness gate for
mutating methods, and `request.state.workspace` for handlers. Routes are
workspace-scoped by default. Every per-environment ledger table carries a
`workspace_id`, and queries filter by it, so a resource id of another workspace answers
404. `/v1` ignores the header: an access credential authorizes exactly the workspace it
was confirmed in. Background work (deploy stages, evaluation runs, canaries) rebuilds
its `WorkspaceContext` from the row it belongs to, never from ambient settings.

**Removal.** `DELETE /api/workspaces/{id}` is a detach — the row and its grants
go, AWS is untouched — and it is refused while any scoped row still names the
workspace. That guard also traps a *failed* registration: the one job row its
bootstrap left behind blocks the detach and keeps the `(account, region)` slot,
so the environment cannot be re-registered. `POST /api/workspaces/{id}/purge`
(admin; `?dry_run=true` previews the row counts) deletes the scoped rows, the
grants and the row in one transaction, and is admissible only for a workspace
that never became usable: `registered` or `failed`, agent-free, never `default`.
Whatever a failed run had already provisioned stays in the target account — the
response's `resource_keys` says which resource kinds that is.

## The ledger

State that is cheap and local lives in SQLite at `data/launchpad.db`
(`backend/app/models/ledger.py`, plus the evaluation, optimization and policy models).
On the host, `data/` is a bind mount onto a retained, encrypted data volume, so the
ledger survives a rebuilt instance. Nothing backs the ledger up: a lost one is answered
by deploying the console again.

The main tables, by area:

| Area | Tables |
|---|---|
| Agents and deploys | `agents`, `deployments`, `jobs`, `spec_snapshots` |
| Conversations | `chat_sessions`, `chat_messages`, `chat_turn_events` |
| Accounts | `users`, `user_workspaces`, `oidc_sessions`, `api_credentials`, `api_pairings`, `pending_revocations` |
| Workspaces and settings | `workspaces`, `platform_settings`, `managed_gateways` |
| Models | `model_providers`, `models`, `model_catalog_changes`, `workspace_model_settings` |
| Memory, knowledge, Registry | `memory_stores`, `managed_memories`, `knowledge_bases`, `registry_records` |
| Outbound credentials | `identity_providers`, `user_grants`, `oauth_pending_sessions`, `user_token_revocations` |
| Policy | `policy_engines`, `policies`, `policy_versions`, `policy_engine_attachments`, `policy_decisions`, `policy_changes` |
| Evaluation | `eval_datasets`, `eval_evaluators`, `eval_runs`, `eval_results`, `online_eval_configs`, `eval_plan_sources`, `eval_asset_plans`, `replay_sessions` |
| Canaries | `runtime_canaries`, `experiment_assignments` |

Schema changes are additive migrations run at startup (`app/core/db.py`). API times
leave in the display zone (`Settings.display_timezone`, default `Asia/Shanghai`). Storage
stays UTC.

## The console

The console is React with Vite and `react-router-dom` (`frontend/src/App.tsx`). Its
pages live under `src/v2/pages/` on `/v2/*` routes, inside one shell
(`v2/V2Shell.tsx`). A page's sub-pages are `?view=` states of one route, not nested
routes. `src/lib/api.ts` is the single typed client.

The navigation is a top bar of centres (`src/v2/nav.ts`): the workbench, chat, the Agent
centre, the data-semantics centre, the evaluation centre, the configuration centre and
Help. It follows the viewer. An entry declares the permissions that open it, and those
are the permissions its own API asks for in `route_policy.py`. A test holds the two
tables together. A typed address the viewer may not open renders a no-permission page
without mounting the target.

The data-semantics pages are the data service's own pages (`frontend/src/coa`, mounted
by `src/coa-shell/`). Their requests carry the session cookie only. nginx asks the
backend (`GET /api/coa/authorize`) before it forwards one, and the backend answers with
that person's token, traded from the kept sign-in. Signing out stops the data pages at
once.

Every user-facing string is an i18n key with English and Simplified Chinese parity
(`scripts/i18n_check.py`). The console opens in Chinese unless the reader chose English.

## Errors

Every error leaves the backend as `{code, message, detail}` through the handlers in
`app/core/errors.py`. The console translates `code` through its `apiErrors.*` strings
and falls back to `message`. A service that anticipates a failure raises `AppError` with
its own code.

An AWS `ClientError` nobody anticipated is mapped in one place. The closed list
`AWS_ERROR_MAP` turns `ResourceNotFoundException` into `404 aws.not_found`,
`ValidationException` into `400 aws.validation`, access denials into
`403 aws.access_denied`, throttles into `429 aws.throttled` and conflicts into
`409 aws.conflict`. Any other code stays a 500 with the traceback in the log. The answer
carries a generic sentence per code plus the AWS error code and operation in `detail`.
The AWS message itself goes to the backend log, because it names roles, accounts and
resources of the deployment.

During a backend restart nginx answers 502, 503 or 504 without an envelope. The typed
client retries an idempotent GET for up to 20 seconds and sends a write once.

## Processes and ingress

On the host, `launchpad-backend` is a systemd unit that runs uvicorn on
`127.0.0.1:8000`. nginx terminates TLS on the console port (8443), serves the built
console from `frontend/dist`, proxies `/api` and `/v1` to the backend with buffering off
for SSE, and forwards the data pages' requests to the data service's entry. The policy
engine is a second local service.

The host is created by `scripts/deploy_cn.py`. It first creates a host state stack (the
data volume and the permissions boundary, both retained), then the host stack, and turns
termination protection on for both. An optional Network Load Balancer on a fixed address
fronts the console port. `scripts/host-update.sh` updates a running host. Every
environment is named, and every fixed resource name ends in `-<env>`: there is no
default environment. The deployment guide in `docs/deployment-guide/` at the repository
root is the procedure. [deploy.md](cn/interfaces/deploy.md) is the contract.

For local development, `make dev` starts the backend on port 8000 and the Vite server
on 5173 in the foreground. `./start.py` starts both in the background and records them
under `.run/`, and `./stop.sh` stops what it recorded. With no administrator password
set, the console is open to loopback callers only and needs no sign-in.
[setup.md](setup.md) has the steps.
