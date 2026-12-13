# Setup / 环境搭建

## Prerequisites / 前置条件

- An AWS account in `cn-northwest-1`, where AgentCore Runtime, Gateway, Identity and Observability are generally available — no preview enablement
- An OpenAI-compatible **model gateway** (LiteLLM): its address and an API key, serving the chat and embedding models you want. Nothing is built in — after deployment an administrator registers the gateway under Settings → Model Providers and chooses the model roles; until then the model list is empty (see [architecture.md](architecture.md))
- Credentials with administrator-level access in the `cn-northwest-1` account (`aws sts get-caller-identity` works)
- `uv` ≥ 0.8, Node.js ≥ 20 (`npm`), AWS CDK CLI v2 at the version pinned in `infra/ec2/cdk-cli.sh` (`LAUNCHPAD_CDK_CLI_VERSION`; `npm i -g aws-cdk@<that version>`, never an unpinned install), Docker (ARM64-capable; only needed for the BYOC Dockerfile path)
- The account/region already has its CDK bootstrap stack (`CDKToolkit`). It is shared by everything that deploys with CDK there; creating or upgrading it is a separate, recorded operator action and not a deployment step — do not run `cdk bootstrap` as part of a deployment (a host only reads it)

## Bootstrap / 引导

```bash
# 1. install dependencies
cd backend  && uv sync && cd ..
cd frontend && npm install && cd ..
cd infra    && uv sync && cd ..

# 2. deploy shared infra + AgentCore singletons, write config/launchpad.yaml
make bootstrap          # = cd backend && uv run python ../scripts/bootstrap.py
```

The bootstrap is **idempotent**: the CDK stacks (`launchpad-base-<env>` and the memory
stacks) are deployed only when missing, and the gateway and the default memory store
(`launchpad_memory`) are created **once** and reused on every later run.
再次运行只会打印 `reused`,不会产生重复资源。

Bootstrap also owns the CLI used to convert managed Harness agents into Runtime
agents. It installs exactly `@aws/agentcore@0.21.1` at
`data/agentcore-cli/node_modules/.bin/agentcore` without a global npm install,
verifies the version, and reuses it on later runs. Conversion never uses an
`agentcore` executable from `PATH`; if the managed installation is deleted or
unusable, rerun `make bootstrap`. This CLI version supports both Harness exports
without Skills and Skill-bearing exports whose generated code calls
`get_or_create_agent(session_id, user_id, _skill_plugins)`.

What it creates / 创建内容:

| Resource | Name |
|---|---|
| S3 artifacts bucket | `launchpad-artifacts-<acct>-<region>-<env>` |
| ECR repo | `launchpad-agents-<env>` |
| CodeBuild (ARM64) | `launchpad-agent-builder-<env>` |
| IAM execution role | `launchpad-agent-execution-role-<region>-<env>` |
| Registry | no cloud resource: the records live in the console's ledger (`docs/cn/interfaces/registry-backend.md`) |
| Memory (self-hosted; AgentCore Memory does not exist in the China regions) | the `launchpad-memory-<env>` stack and the workspace's default store `launchpad_memory` (short-term events + semantic, user-preference and session-summary long-term strategies) — see `docs/cn/interfaces/memory-backend.md` |
| AgentCore Gateway | `launchpad-gw-<env>` |
| Managed AgentCore CLI | `data/agentcore-cli/` (`@aws/agentcore@0.21.1`) |

The bootstrap writes `config/launchpad.yaml` (**gitignored** — treat it as local
configuration; a sanitized `config/launchpad.example.yaml` is committed).

## Run locally / 本地运行

```bash
./start.py          # detached development mode
./start.py --prod   # build and run the local production preview
./stop.sh
```

Use `make dev` for the foreground, terminal-attached development stack.

Every setting named in this document is a key in `config/launchpad.yaml`, or the
same name upper-cased with a `LAUNCHPAD_` prefix in the process environment
(`database_url` → `LAUNCHPAD_DATABASE_URL`). Precedence is defaults <
`config/launchpad.yaml` < environment < init kwargs, so an env var always wins
over the file bootstrap generated. Three keys decide how the backend itself
starts:

| Setting | Default | Effect |
|---|---|---|
| `database_url` | `sqlite:///<repo>/data/launchpad.db` | SQLAlchemy URL of the ledger. The default is a single SQLite file under `data/`. In this build the ledger is the only copy of what the console itself knows: accounts, agent records, registry records, the model registry and policies. It has no backup, and a lost ledger is answered by deploying the console again ([deploy.md §12](cn/interfaces/deploy.md#12-host-state--data-volume-termination-protection-no-backup)). Point it elsewhere to relocate the file. |
| `cors_origins` | `["http://localhost:5173", "http://127.0.0.1:5173"]` | Browser origins allowed to call `/api`. The defaults cover the dev frontend under either loopback spelling; add your own origin when the console is served from a different host or port. `./start.py --prod` serves console and API from one origin and needs no entry. |
| `agentcore_read_timeout_s` | `1000` | boto read timeout for the AgentCore data-plane client (`backend/app/services/agentcore/client.py:30`). A synchronous AgentCore invoke may run for **up to 15 minutes**, so this has to stay above that service limit — botocore's 60 s default abandons a slow buffered agent before it can return its final response. |

### Console login / 控制台登录

People sign in to the console at the shared identity provider (OpenID Connect). The
built-in administrator signs in with a local password. Authentication is disabled until
that password is configured.

**An unauthenticated console only answers loopback callers.** `./start.py --prod`
binds both servers to `0.0.0.0`, so a reachable deployment must configure a
password; without one, requests to `/api` from any non-loopback address are
refused with `auth.open_console_refused`, and `./start.py` fails its pre-flight
rather than starting. `/api/health` and the sign-in endpoints stay reachable so a
locked-out operator can still see the gate.

```bash
export LAUNCHPAD_AUTH_USERNAME=local-admin   # the built-in administrator's name (also the default)
export LAUNCHPAD_AUTH_PASSWORD='replace-with-a-strong-password'
./start.py
```

With these two settings alone, the built-in administrator is the only account that
can sign in. To let people sign in, configure the identity provider with
`LAUNCHPAD_OIDC_ISSUER`, `LAUNCHPAD_OIDC_CLIENT_ID` (default `launchpad-web`),
`LAUNCHPAD_OIDC_CLIENT_SECRET` and `LAUNCHPAD_OIDC_CA_BUNDLE`, and set
`LAUNCHPAD_PUBLIC_BASE_URL` to the console's `https://` address. A host that
`scripts/deploy_cn.py` creates gets these values from the deployment. The contract is
[cn/interfaces/users-and-ownership.md](cn/interfaces/users-and-ownership.md) §9.

Sessions use an 8-hour HttpOnly cookie. `Secure` is set automatically in
production mode (`run_mode: prod`, which `./start.py --prod` sets), together with
an HSTS response header; `LAUNCHPAD_AUTH_COOKIE_SECURE=true` forces it on in
development too. **Both require HTTPS end to end** — a `Secure` cookie is never
sent back over plain HTTP, so sign-in silently fails if TLS terminates somewhere
that then forwards over HTTP without the console knowing.

The same values may be placed in `config/launchpad.yaml` as `auth_username`,
`auth_password`, and `auth_cookie_secure`, following the normal configuration
precedence. Prefer the process environment for the password. Changing the
credentials and restarting the backend invalidates existing sessions.

### Roles: what a member can do / 成员权限

There are two roles, administrator and member. **A newly approved member is a
business user**: they chat with agents, hold their own `/v1` access credentials and
consent to tools that act as them (`identity.grant`, the one permission that is on by
default). Everything that builds, evaluates or manages resources is granted per person
by an administrator on the Users page: `agents.deploy`, `agents.delete`, `eval.run`,
`identity.manage`, `memory.manage`, `policy.manage`. User management and workspaces
are administrator-only. The authoritative list is the table in
`backend/app/core/route_policy.py`; a route missing from it is refused rather than
served.

What a member sees follows the workspace's `resource_visibility`: `shared` (the
default) or `isolated`, where a member sees their own and administrators' resources.
A member's conversations are private in both modes, and changing or deleting a
resource is its creator's or an administrator's
([cn/interfaces/users-and-ownership.md](cn/interfaces/users-and-ownership.md)).

### System-managed presets / 系统托管预置

The Create page's **SYSTEM PRESETS** panel lists the platform-owned presets. Every preset
is a template run as a bare `zip_runtime` Runtime, and the only one shipped is the
evaluation worker (`eval-worker`, which runs the evaluation engine); the `evaluation`
bootstrap stage installs it. Nothing else is installed
by bootstrap, startup or any page read: an **administrator** installs a preset per
workspace with the panel's INSTALL button (or `POST
/api/system-agents/<key>/install`), which is a billable deploy through the normal
pipeline. The workspace must be `ready` (bootstrap done, `artifacts_bucket`
and `execution_role_arn` present, per-agent execution roles enabled) and the
`agent_default` model role must name a model (Settings → Model Providers → Model roles).

A preset has nothing to configure: no model of its own (it runs the `agent_default`
role's model as it stood at the last install or repair), no prompt, tools, knowledge
bases or memory to set, and no editor in the console. The card offers three actions.
**INSTALL** creates the Runtime and its own execution role (never the shared role).
**REPAIR** re-publishes the preset in place and appears only when there is a reason,
which the button's hint names: the last deploy failed, the model catalog changed since
the preset was published (REPAIR SNAPSHOT), the agent-default model changed, or this
build carries a newer release than the installed one. **UNINSTALL** queues a teardown
job — the preset shows UNINSTALLING and keeps its identity until the Runtime and role
are gone, a failed teardown shows its reason with RETRY UNINSTALL, and install
or repair are refused meanwhile. In the agent list a preset carries a SYSTEM chip and
offers neither edit nor delete; the backend refuses redeploy / convert / delete on it
regardless of permissions. If an ordinary agent already holds the reserved name, the
install is refused — delete or rename that agent first; the preset never adopts it.

**Auto-repair.** An installed preset falls behind whenever the model catalog
changes (a provider or model added / removed on Settings → Model Providers) or a new build
ships a newer release of the template. The host repairs every installed, active, behind preset in **every**
workspace by itself — 60 s after startup and 180 s after the last catalog change (a burst of
edits is one sweep), one deploy at a time — and the card shows AUTO-REPAIRING meanwhile.
Keys of `config/launchpad.yaml` (or the `LAUNCHPAD_`-prefixed env, which wins):

| Setting | Default | Effect |
|---|---|---|
| `system_presets_auto_repair` | `true` | Set false to turn the automatic sweep (startup + catalog-change triggers) off; the per-card REPAIR SNAPSHOT stays. |
| `system_presets_auto_repair_start_delay_s` | `60` | Seconds after startup before the first sweep (0–3600). |
| `system_presets_auto_repair_debounce_s` | `180` | Seconds of quiet after the last catalog-shaping registry write before a sweep (0–3600). |

### Generate an evaluation plan / 生成评估方案

The evaluation centre's second entry (and a button on an Agent's page) is a four-step
wizard: choose an Agent and say what it must do well and must never do (optional,
strongly recommended; a few of your own conversations with the Agent may be offered as a
reference) → a model drafts test scenarios and evaluator suggestions and the platform
turns them into a plan you edit → confirm → one click creates the dataset and the
evaluators. It needs the `eval.run` permission; a plan is its creator's and
administrators' until its assets are created. The model is the **Agent default** model
role (Model providers → Model roles): nothing else is configured and no preset is
installed. Every generated scenario waits for a person's confirmation, and an expected
answer may stay empty. Creation registers a dataset, the evaluators and — for code rules,
only with `eval_code_evaluators_enabled` — one Lambda per code evaluator with its own
role; it does not deploy, run, write the dataset's cloud copy, enable online evaluation or call a
model, and "created" does not mean passed. Retry resumes the same resources; the cleanup
action removes exactly what the operation created (the dataset stays — remove it under
Evaluation data). Owned artifacts are named `launchpad-evalfn-<op>` (Lambda, its role,
`/aws/lambda/launchpad-evalfn-<op>`); `scripts/teardown.py` removes the functions, roles
and log groups tagged for this environment.

### Escape hatches / 应急开关

| Variable | Effect |
|---|---|
| `LAUNCHPAD_ALLOW_OPEN_CONSOLE=true` | Serve an unauthenticated console on a reachable interface. Use only on a trusted network. |
| `LAUNCHPAD_AUTH_COOKIE_SECURE=false` | Drop `Secure` when TLS is not actually terminated in front of the console. |

There is no switch that disables role authorization: a flag that turns
authorization off is the vulnerability. Correcting a misclassified route means
editing `route_policy.py`.

### Per-agent execution roles / 按 Agent 的执行角色

Each deployed agent gets its own IAM execution role, derived from its spec, instead of
every agent assuming the one shared execution role. The point is
isolation: on the shared role, any agent could mount any other agent's file systems,
read every agent's skill bundles, and rewrite
gateway routing.

Roles are named `launchpad-agent-{name}-{agent-id-prefix}-<env>` and tagged
`launchpad:agent-id`. They are created in the `provision` stage, reconciled on
re-publish (a dropped capability shrinks the policy), and deleted with the agent.

| Setting | Default | Effect |
|---|---|---|
| `per_agent_execution_roles` | `true` | Set false to fall back to the shared role. Not where agents use memory: an agent on the shared role is not confined to its own memory, and from 1.0.12 its long-term memory is no longer written (below). |
| `agent_role_count_warn_threshold` | `800` | Warn once this many roles exist. |

**The IAM default quota is 1000 roles per account**, and this consumes one per agent.
At demo scale that is not a concern, but hitting it would surface as an
otherwise-mysterious deploy failure.

**An agent whose runtime uses the shared role runs as it is — except for its memory.**
From 1.0.12 what confines an agent to its own memory is its own role, and the extraction
function acts only on messages sent by an agent's own, registered role. An agent with
memory on that still runs on the shared role is therefore not confined (the shared role
reaches the whole memory store and writes the memory index), and its long-term memory is
no longer written; its turns do not fail. On the console host
`sudo scripts/agent-memory.sh narrow` lists such agents and does not pass while there is
one. Its next **re-publish**
creates its own role and moves the runtime to it. A hand-rolled `UpdateAgentRuntime` is
not the way, because it resets omitted fields and would silently clear file-system mounts,
protocol config or the environment. List the agents whose runtime uses the shared role
with:

```bash
cd backend && uv run python scripts/migrate_agent_roles.py
```

A re-publish re-validates the spec, so pin the agent's requirements **first**: an
unpinned requirement is refused (below).

> **Why the shared role exists and carries broad grants.** It backs agents that run
> on it (`per_agent_execution_roles: false`, or an agent whose runtime names the
> shared role); narrowing it would strip grants from those agents. Its trust policy carries
> no `aws:SourceArn` condition. Note also what per-agent roles do and do not give you.
> Memory is a single shared store partitioned by actor id. From 1.0.12 an agent's own
> role reaches only its own partition of it in S3 and writes nothing on the memory index;
> what a search on that shared index can learn of other agents' records is confined by
> the index engine's document-level security, not by IAM
> (`docs/cn/interfaces/memory-backend.md`, "What stays possible"). And the
> account's 1000-role quota is consumed one role per agent.

**A green deploy does not prove a policy is correct.** These policies are scoped per
spec, and an over-tight statement fails at **invoke** time, not deploy time. After
a re-publish, invoke the agent and check CloudTrail for `AccessDenied`.

### Dependency and image supply chain / 依赖与镜像供应链

**Requirements must be pinned.** `spec.requirements` entries have to name one
immutable artifact, written `name==version`. A direct reference (`name @ <url>` — a
wheel URL, even with its hash; a VCS reference, even at a full commit) is refused: the
platform installs from its own package index only. A range is refused at validation with the
required form in the message. The platform's own requirement lists keep ranges
deliberately; reproducibility comes from the lockfile below, not from hand-pinning
them.

A deployed agent whose stored requirements hold a range or a direct reference runs as
it is. Its next deploy is refused, and the message names each entry with the required
form. Edit the agent's requirements to `name==version` and publish again. A git skill
record that names no commit needs a **re-import** from the Registry, because a commit
SHA needs a fetch.

**Every zip build is locked.** The package stage resolves the declared
requirements with `uv pip compile --generate-hashes` for the deploy target
(aarch64, Python 3.13) and installs with `--require-hashes`, so a substituted or
re-uploaded distribution fails the build instead of shipping. The lock travels
inside the deployment zip as `requirements.lock`. **The backend therefore needs the
`uv` CLI on PATH and access to the package index at deploy time**; if the resolve
fails, the deploy fails — there is no fall back to an unverified install.

**Container images are scanned and deployed by digest.** ECR scans on push, and
the package stage refuses to continue when the image carries findings at or above
`image_scan_block_severities`:

| Setting | Default | Effect |
|---|---|---|
| `image_scan_enabled` | `true` | Set false to skip the gate (the job log then says the image was not scanned). |
| `image_scan_block_severities` | `["CRITICAL"]` | Severities that block a deploy. |
| `image_scan_timeout_s` | `300` | How long to wait for the scan; a timeout is logged, not treated as clean. |

Deployment references the image by immutable digest, not by its `{agent}-v{version}`
tag, and the digest is recorded on the deployment. Image tags stay **mutable** on
purpose: packaging runs before the version is bumped, so a re-publish pushes the
same tag twice and an immutable-tag policy would fail that push.

> **Scan-on-push is set by the base stack.** Where the repository does not scan
> on push, the gate reports that it could not read a scan; `make bootstrap`
> deploys the stack that turns it on.

> **Expect the default to block on day one.** A base image can carry CRITICAL
> findings in unpatched OS packages (for example `glibc` and `perl` in a Debian
> base) rather than in anything this project installs. With the
> `["CRITICAL"]` default, such an image stops container deploys until the base
> image ships fixes. The block message names the CVEs and packages so you can tell
> whose problem it is. Decide deliberately between rebuilding on a newer base,
> relaxing `image_scan_block_severities` to `[]` (report-only: findings are logged
> on every deploy, nothing is blocked), and accepting the block.

Not implemented: SBOM generation, build provenance/attestation, image signing,
approved-mirror enforcement, and skill *content* review. Pinning makes a source
immutable, not trustworthy.

### Prompt optimization

A recommendation on an evaluation run asks a provider
(`backend/app/optimization/providers`) to rewrite an agent's system prompt and
tool descriptions from that run's worst- and best-scoring sessions. The console
offers the enabled chat models of the model registry as reflection models, and
calls them through the model gateway like every other model call.

| Setting | Default | Effect |
|---|---|---|
| `prompt_opt_default_model_id` | empty | The `prompt_opt` model role. Its model leads the list and is used when a request names none. Empty means the role follows the `agent_default` role. An administrator sets it on the **Model Providers** page, tab **Model roles**. |
| `prompt_opt_max_sessions` | `30` (3–100) | How many sessions of the pinned run a provider reads (worst-first plus a best-scoring contrast set). Fewer is cheaper and faster; more gives the reflection more evidence to generalise from. |
| `prompt_opt_max_tokens` | `8192` (512–16000) | Output budget of the reflection call. A two-component reflection (prompt plus several tool descriptions) can run past 4096, and the provider doubles this once on its own when a response comes back truncated. |
| `prompt_opt_read_timeout_s` | `900` | Read timeout of the reflection call. The call streams, so this bounds the gap between chunks rather than the total. A 60-second timeout is far too low for a large model that reads 30 sessions. |

### Accounts and user management

A person's first sign-in at the identity provider creates a **`pending`** console
account. The person cannot use the console until an administrator approves the account.
The **90-day** validity window starts at approval. The approval dialog shows the number,
and the administrator can change it (`LAUNCHPAD_AUTH_ACCOUNT_VALID_DAYS` sets the
default). Somebody who has no account at the provider applies on the provider's own
page. The sign-in page links to that page while it is open. The built-in admin above is
never stored in the database, so it cannot be locked out.

The administrator sees the **Users** page (`/v2/users`). It lists the accounts, the
accounts that wait for approval, and the applications that wait at the provider. Per
account, the administrator can approve or reject, extend the validity, disable or
enable, change the role, grant permissions and workspaces, and delete. A newly approved
member can chat with agents. Building, evaluating, and managing resources need permissions
that an administrator grants.
Expiry and disabling are enforced on every request, so an account loses console access
immediately — it does not have to wait for the session cookie to lapse.

## Production deployment / 生产部署

A host is created by `scripts/deploy_cn.py` from `infra/ec2/launchpad-cn-ec2.yaml` (no
CDK toolchain needed on the operator machine beyond the checkout) — see
[docs/cn/distribution.md](cn/distribution.md) for the procedure and
[docs/cn/interfaces/deploy.md](cn/interfaces/deploy.md) for the exact parameters and
verification commands. Every deployment names its environment (`environment` in the
config, `EnvName` on the stack): there is no default one, and a name
whose resources would carry no suffix is refused. Its
systemd/nginx shape:

```text
browser → nginx :8443 (self-signed TLS) on the instance
              ├─ /api/, /v1/ → 127.0.0.1:8000   (backend, proxy_buffering off for SSE)
              └─ /,  /assets/ → frontend/dist
```

No CloudFront, no public ALB. TLS is always on (`TlsMode=selfsigned`), so
`LAUNCHPAD_AUTH_COOKIE_SECURE` is `true`. Models are reached through the model
gateway, registered in the console after deployment; the host template has no model-key
parameter and the boot path writes no model key.

**Fixed public entry (`console_entry: public_nlb`).** `scripts/deploy_cn.py` creates a
second stack, `launchpad-cn-console-nlb-<env>`, from
`infra/ec2/launchpad-console-nlb.yaml`: a Network Load Balancer in front of the host,
TCP passthrough on the console port (the host's self-signed TLS stays), open to **any
source IP** — the console sign-in is the only gate, so keep the built-in administrator's
password a generated secret. The Elastic IP is not created by that
stack: it comes from the addresses stack (`console_address` in the config) and survives
the NLB stack. Delete the NLB stack with
`scripts/delete_console_nlb.py --env <env> --stack-name launchpad-cn-console-nlb-<env>`
(a dry run unless `--yes`). Details:
[docs/cn/interfaces/deploy.md §9](cn/interfaces/deploy.md#9-console-nlb-fixed-public-ip).

**Update an existing host.** Run the update script as root from a copy outside the
checkout (deploy.md §8.1). The target is always named — a release tag or a full commit
id; the same command moves forward or back:

```bash
sudo cp /home/ubuntu/launchpad/scripts/host-update.sh /root/host-update.sh
sudo /root/host-update.sh --root /home/ubuntu/launchpad --ref <tag|commit> \
  --bundle s3://<artifact bucket>/bundles/<commit>.bundle                     # add --dry-run to preview
curl -sk https://localhost:8443/api/auth/status                               # expect auth_required: true
```

It installs the locked dependencies, rebuilds the console when
its sources changed, re-runs the bootstrap stages and restarts the service. It refuses
to run on a host whose `/etc/launchpad/env` names no environment.

New ledger tables (such as `users`) are created on startup, so no migration step
is needed.

## Teardown / 资源清理

```bash
cd backend
uv run python ../scripts/delete_console_nlb.py --env <env> --stack-name launchpad-cn-console-nlb-<env>   # dry run; --yes deletes
uv run python ../scripts/teardown.py --env <env> --dry-run   # list what would be removed
uv run python ../scripts/teardown.py --env <env> --yes       # delete
```

`--env` is required and must equal `LAUNCHPAD_ENV_NAME`; see
[teardown.md](teardown.md). Deletion is best-effort and ordered dependents-first; the
S3 bucket auto-empties and the ECR repo force-deletes via the stack.
