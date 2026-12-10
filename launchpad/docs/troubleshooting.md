# Troubleshooting / 故障排查

Problems you may meet while running the platform on AWS, with what to do
about each.

中文版: [troubleshooting.zh-CN.md](troubleshooting.zh-CN.md)

## Account & environment

- **The platform deploys in `cn-northwest-1` only.** The deployment script refuses
  another region. Harness, Registry, Memory and Cedar policy are the
  platform's own implementations there, so the deployment notes of the managed
  services in other partitions do not apply.
- **No model is built in.** Models come from the model gateway an administrator
  registers on the Model Providers page. A new agent defaults to the model of the
  `agent_default` role, and existing agents keep their own `model_id`. A request
  that needs a model is refused with `model.none_registered` until one is
  registered, and with `model.default_unset` while no default is chosen. Override
  per agent with `model_id` in the AgentSpec.
- **`config/launchpad.yaml` is gitignored.** It holds the account id and the
  identifiers of the environment's resources, so it is never committed. If it is
  missing (fresh clone, or you deleted it), rerun `make bootstrap`. The bootstrap is
  idempotent and rewrites the file from the resources that exist.
- **The built-in administrator's sign-in answers `429 auth.rate_limited`.** The source
  address made 20 failed sign-ins within 5 minutes. Every further attempt from that
  address is refused until the oldest failure leaves the window, the correct password
  included. Wait for the `Retry-After` seconds. On the host's own address the source is
  the real client (nginx forwards it). Behind the console NLB every caller shares the
  NLB's private IP, so one noisy client keeps the built-in administrator out through the
  NLB. Sign in on the host's own address, or raise `LAUNCHPAD_AUTH_LOGIN_IP_LIMIT` (`0`
  turns the window off). The state is in the backend process, and a restart clears it.
  Each trip is a `WARNING` on `launchpad.auth` in `journalctl -u launchpad-backend`. The
  window does not apply to people who sign in at the identity provider. The provider
  protects their passwords. On `/v1` an invalid access credential (`Authorization:
  Bearer`) is always a 401. Twenty of them from one IP in 5 minutes write one `WARNING`
  and refuse nobody.
- **Sign-in comes back to the sign-in page with a notice.** The address then carries
  `?auth_error=<code>`. `auth.account_pending` means the account waits for an
  administrator's approval on the Users page. That is the normal result of a first
  sign-in. For `auth.account_disabled` or `auth.account_expired`, an administrator
  enables the account or extends its validity. `auth.oidc_unavailable` means the backend
  cannot reach the identity provider or does not trust its certificate
  (`LAUNCHPAD_OIDC_CA_BUNDLE`). [api.md](api.md#console-accounts-api) lists the other
  codes.
- **Opening the console stops on the console's own sign-in page.** Without a session the
  console goes straight to the identity provider's sign-in page. It stops on its own page
  when it has something to say first: you just signed out, the session ended for a reason
  (the page names it), a sign-in came back refused, or the provider cannot be reached.
  Press the sign-in button to go on. It also stops there after it went to the provider by
  itself several times within a minute, and says so. A page opened with `?auth=local` shows
  the built-in administrator's form instead.
- **Opening the console always shows the browser's own error page.** The console sends the
  browser on to the identity provider's address, and this computer cannot open it (the CA
  certificate is not imported, the network or the name lookup fails), while the console's
  back end can. The console has no page of its own to show then. Open `<console address>/?auth=local`
  for the built-in administrator's way in, and fix the browser's access to the provider.
- **The sign-in page shows only the administrator's form, or no link to apply for an
  account.** Read `GET /api/auth/status`. `sso_login_url: null` means no identity
  provider is configured (`LAUNCHPAD_OIDC_ISSUER`), so only the built-in administrator
  can sign in. `apply_url: null` means the console takes no applications, or the
  provider's application page is closed.
- **Everyone was signed out.** The session cookie is signed with a random secret in
  `data/session_secret` (or `LAUNCHPAD_SESSION_SECRET`). A new secret ends every session.
  To sign everyone out on purpose, delete `data/session_secret` (or set a new
  `LAUNCHPAD_SESSION_SECRET`) and restart the backend. The sessions of one account end
  when the account signs out, when an administrator disables it, and when the identity
  provider reports that the person's session ended. A new `LAUNCHPAD_AUTH_PASSWORD` ends
  the built-in administrator's sessions.
- **The built-in administrator cannot be locked out.** This is by design. The built-in
  `LAUNCHPAD_AUTH_USERNAME` is the break-glass credential, so the console keeps no
  per-name lock for it. It has the per-IP window above and a generated password. A
  production process refuses to start with a password shorter than 20 characters.
- **`409 users.last_admin` / `users.self_delete` on the Users page.** You are demoting,
  disabling, expiring or deleting the last active administrator *account* (the
  config-driven admin does not count), or deleting your own account. Promote another
  account to administrator first, then retry.
- **uv-managed venvs need `uv run`.** Run backend/infra commands through
  `uv run …` (as the Makefile does). The zip package stage additionally needs
  `pip` inside the venv — uv venvs don't ship it, so it is declared as an
  explicit dependency.

## Deploys and updates

- **Where a deploy spends its time.** A `harness` or `zip_runtime` agent spends it
  in the `package` stage, which resolves and installs ARM64 wheels and uploads the
  zip. A BYOC `container_source` agent spends it in CodeBuild (docker build and
  push). Watch progress with `GET /api/jobs/{id}` or the agent's
  `deployment.stages`.
- **An evaluation run completed with errors after an `internalServerException`
  (`EventStreamError` on a judge record, or a scenario `failed after 1/3 attempts:
  RuntimeError: runtime returned error: An error occurred (internalServerException)…`).**
  The evaluation worker retries both the scenario replay and the judge
  call on any transient upstream error
  (5xx / throttling / read timeout, `runtime_invoke.is_upstream_transient`), up to 3
  attempts, waiting `LAUNCHPAD_EVAL_TRANSIENT_RETRY_BACKOFF_SECONDS` (default `5,15`)
  between them. A record that still errors names every attempt: the replay failure
  reads `failed after 3/3 attempts: … (retried after: #1 …, waited 5 s; #2 …)` and a
  judge failure `judge <id> errored on every one of 3 attempts (transient upstream; waited
  5 s, 15 s): EventStreamError: …` (the record's `error_type` is the cause's class). The
  wait list reaches the worker on install / repair of the `launchpad-eval-worker`
  preset; the in-process executor and SCORE NOW read it live.
- **Starting an evaluation run, canary traffic or a prompt optimisation answers `503
  evaluation.worker_outdated`.** The evaluation worker that is serving is older than
  this console needs (`detail.worker_release` says which release serves, `detail.needs`
  which one is needed). Such a worker would not send a replay as the person who started
  it, so it is handed no replay. An update republishes the worker: the bootstrap does it
  for the default workspace, the automatic repair a minute after start for the others.
  If that failed, repair the `launchpad-eval-worker` preset on the System presets panel
  (`/agents/new`). Scoring existing sessions and SCORE NOW are not affected.
- **Every bootstrap prints `shared replay partition … holds … — would be deleted`.** The
  environment's memory holds records under the shared replay partitions
  (`launchpad-eval`, `launchpad-experiment-traffic`). Replays write to a partition of
  their own per session, so nothing reads those records. The bootstrap only lists them (counts, names, S3 prefixes) and
  deletes nothing. Once whoever is responsible for the environment has seen the list, run
  the bootstrap ONCE with `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete` in its environment.
  Through `host-update.sh`, put the variable in front of the command and never in
  `/etc/launchpad/env`: `host-update.sh` refuses to run while that file sets it. That run
  prints the list, then what it deleted, and later runs print
  `shared replay partitions: nothing to delete`. Any other value (another case, a trailing
  space) lists only and says so. A line ending in `NOT to be deleted` names an account that
  carries the partition's name.
- **A console page is blank or a feature (browser live view, video
  playback) stops working after a host update, and DevTools shows `Refused to load …
  Content Security Policy`.** nginx sends an enforced CSP plus the other browser
  security headers on every response (`infra/ec2/nginx-site.sh`). A new third-party CDN, iframe or non-`wss:` WebSocket needs its source
  added to the directive table there (the test in `infra/tests/test_nginx_site.py` pins
  it), then `scripts/host-update.sh`. Directive-by-directive rationale and the rollback:
  `docs/cn/interfaces/deploy.md` §11.

## Registry

- **`DEPRECATED` is terminal.** The lifecycle is `DRAFT → PENDING_APPROVAL →
  APPROVED`. `APPROVED` is the live state. A rejected record can be submitted again.
  Disabling an approved record moves it to `DEPRECATED`, and from there it can only be
  deleted.
- **A skill's git import fails with `returned error: 301` (or 302 / 307 / 308).** The
  import does not follow redirects: the public-address check is made on the host you
  typed, and a redirect could lead anywhere. Give the address the repository redirects
  to — a renamed repository's new address; on a host that redirects `…/repo` to
  `…/repo.git`, the one ending in `.git`. The host must be written plainly (a name or
  an address, nothing percent-encoded) and must resolve from the console host.
- **A skill's git import answers `registry.git_unavailable` although git is installed.**
  The message names the version: the import needs git 2.37 or newer, so that git connects
  to the address the public-address check judged. The host image (Ubuntu 24.04) ships
  2.43; on an older git only the archive of a known host at a full commit SHA is imported.
- **A skill's git import answers `registry.git_clone_timeout`.** A clone gets 60 seconds,
  and is given up after a few when it is plain the repository will not arrive: nothing
  accepts a connection at the host within 5 seconds, or the host delivers less than
  100 kB/s for 8 seconds in a row.
  From the China regions a public git host answers over https, but slowly: on a console
  host in cn-northwest-1, expect only repositories of a few tens of KB to arrive in time.
  Download the repository on a machine that reaches the host, zip the
  skill's directory and import it with **Upload zip**. An upload goes from the browser
  to the console and waits on no other host.

## Evaluation & optimization

- **A run stays `queued`.** At most `eval_max_concurrent_runs` runs execute at once
  (default 3). A run beyond that waits and reports its `queue_position`. It starts when
  a slot frees.
- **A canary's verdict is `insufficient-n` or `insufficient-data`.** Each arm needs
  `verdict_min_arm_n` scored records (default 10) before the verdict may name a winner.
  With fewer, the verdict says so whatever the p-value is. Send more traffic through
  the canary, then ask for the verdict again.
- **A judge that needs ground truth is refused before the run starts.** A custom
  LLM-judge prompt that references `{expected_response}`, `{expected_tool_trajectory}`
  or `{assertions}` is filled from the dataset's scenarios. Against a time window or
  named sessions, or a dataset that carries none of it, every judgement would fail. The
  console therefore refuses the submission with `422 run.judge_needs_ground_truth`
  (`run.trajectory_needs_ground_truth` when only trajectory matchers are affected). Add
  the ground truth to the dataset scenarios (`turns[].expected_response` /
  `expected_trajectory` / `assertions`), or edit the judge prompt to drop the
  placeholder.
- **TypeScript (Node.js) agents in cn-northwest-1 get traces through the platform's
  layer.** ADOT Node (<= 0.13.0) cannot sign its trace export in the China
  regions, so for a Node container agent the deploy adds the platform's aws-cn trace exporter
  layer on top of your image (default on; the wizard's toggle / `byoc.cn_trace_exporter: false`
  turns it off). The agent detail shows your image, the deployed one and a **Traces** badge.
  The runtime log prints one line at start; its states:
  `attached` (the export is signed for the `.amazonaws.com.cn` endpoint), `native` (your ADOT
  release signs it itself — the layer stays out of the way), `skipped (no ADOT Node in the app)`
  (add `@aws/aws-distro-opentelemetry-node-autoinstrumentation` and start with
  `--require …/register`), `skipped (traces disabled by the app: OTEL_TRACES_EXPORTER=…)` /
  `skipped (… OTEL_SDK_DISABLED=true)` (your own setting wins — unset it for traces),
  `unavailable (no exporting span processor: …)` (ADOT installed nothing that exports spans),
  `unavailable (<reason>)` (a new ADOT release changed what the layer
  hooks — the agent still runs, without traces; report it). "Traces not arriving" means the
  newest session left no spans although the layer attached — check the execution role's X-Ray /
  Logs permissions. Traces only: the OTLP logs exporter is turned off by the layer. See
  evaluation-engine.md §33.7.

## Local dev

- **Vite auto-shifts the frontend port.** If `5173` is taken, the platform
  frontend lands on `5174` (or the next free port). Set `PLATFORM_UI_PORT` to
  pin it. The backend stays on `8000`. This applies to `make dev`;
  `start.py` uses strict ports and fails before starting if any configured
  port is occupied.

## Policy

- **A denied tool call names the policy that denied it.** When a gateway's engine is in
  `ENFORCE` mode and blocks a tool call, the decision carries the ids of the determining
  policies. Chat shows them on the policy-deny card, and the engine's Decisions tab on
  `/v2/policy` lists the decision. Use the id to find the statement that fired.

## Identity

- **Creating an `obo` Gateway target answers `409 identity.obo_needs_jwt_gateway`, and an
  `as_user` Gateway target `409 identity.consent_portal_required`.** Both need a gateway
  with a JWT authorizer, and the workspace gateway accepts IAM only. Put `as_user` on the
  agent's tool instead ([identity.md §7](identity.md#7-as_user-3lo)).

## Chat and `/v1` turns

- **A turn ends on "The agent's runtime reported an error" (`agent.runtime_error`) or
  "This turn could not be completed" (`agent.turn_failed`) and says no more.** By design:
  whoever sends a turn — in Chat, on `/v1`, through the test invoke — is told
  which kind of failure it was (`detail.error_type`, and `detail.transient: true` when a retry
  is worth it), never what the failing service wrote: that text names roles, accounts and
  operations of the deployment. The cause is in the backend log, one WARNING per failed turn
  on logger `launchpad.turn` with the agent id, the session id, the code and the text
  (`journalctl -u launchpad-backend | grep "turn failed"`; the traceback follows an
  `agent.turn_failed` line), and in the agent's own logs and trace on the Observability page.
- **A turn ends on "The agent is starting. Ask again in a moment." (`agent.runtime_starting`),
  or the first answer after a pause of about a quarter of an hour takes half a minute.**
  AgentCore ends a conversation's runtime environment after about 15 idle minutes; a turn sent
  just then is refused before the agent has run anything, and the next environment needs
  10–20 s to start. For an agent built from a platform template the backend sends that turn
  again by itself (for up to 30 s after the refusal), so the sender only waits longer; a BYOC
  or A2A agent's turn is not repeated — the backend cannot tell that none of it ran — and ends
  on this sentence at once. Asking again a few seconds later works. In the backend log the wait
  is three kinds of line on logger `launchpad.turn`, each with the runtime and the session:
  `agentcore_runtime_not_ready … sent_again=true|false` (with what AgentCore said),
  `agentcore_runtime_not_ready_recovered … agentcore_resends=N total_ms=…` and
  `agentcore_runtime_not_ready_failed … agentcore_resends=N waited_ms=…`
  (`journalctl -u launchpad-backend | grep agentcore_runtime_not_ready`). If the sentence
  keeps coming back for one agent, its runtime is not starting at all: look at the agent's own
  logs.
- **A console request fails with "AWS access denied" / "AWS rejected the request as invalid"
  and nothing more.** By design: no route answers what AWS wrote (it names
  roles, accounts and resources of the deployment). The answer's `detail` has the AWS error
  code and the operation; the AWS message is in the backend log, one line per failure on
  logger `launchpad.errors` (`journalctl -u launchpad-backend | grep "launchpad.errors: aws"`),
  and for a failure a route reports itself (a memory lookup, a policy write, a dataset publish …)
  one WARNING naming what failed.
