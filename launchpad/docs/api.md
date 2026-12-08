# Public API (/v1) / 公开 API

Every deployed agent is callable through the platform's `/v1` surface — the
same invoke chain the Chat playground uses. Interactive docs: **`/api/docs`**.

## Calling as yourself: the access credential

A program calls an agent **as the person who runs it** with an access credential in
`Authorization: Bearer lpat_…` (contract: [`cn/interfaces/api-access.md`](cn/interfaces/api-access.md)).
The call is then yours: the agents you see, a chat session of your own, and — on an agent's call to
COA — your own data permissions.

The quickest way is the helper shipped with the product (standard library only):

```bash
python3 samples/api-client/lpapi.py --server https://<console address> --ca-file coa-entry-ca.pem agents
python3 samples/api-client/lpapi.py --server https://<console address> --ca-file coa-entry-ca.pem \
  invoke <AGENT_ID> "What is 2+2?"
```

The first call pairs: the helper opens the console's confirmation page in your browser (without a
browser it prints the address and a code), you check what the page shows, confirm, and enter your
password again at unified sign-in; the helper is handed the credential, keeps it in
`~/.config/launchpad/credentials.json` (readable by you only) and uses it from then on. You can
also ask for a credential on the console's **API access** page and send it yourself:

```bash
curl -s --cacert coa-entry-ca.pem https://<console address>/v1/agents \
  -H "Authorization: Bearer $LP_CREDENTIAL"
```

A credential lasts **7 days**, ends after **3 days without a call**, and ends at once when you sign
out of the console, your account is disabled or expires, or you revoke it on the API access page
(closing the browser does not end it). Then `/v1` answers `401 auth.invalid_token` — the helper
pairs again by itself; an invalid credential is always `401`, never `429`. About once in thirty
days — when your session at unified sign-in in that browser reaches its maximum — the credentials
confirmed in it end together and you pair again. Each person may make 60 calls a minute
(`429 api.rate_limited`).
`GET /v1/me` says whom a credential stands for and when it ends; `POST /v1/auth/logout` gives it
back.

To write your own client: `POST /v1/auth/pairings` → show `verification_uri` and `user_code` (or
open `verification_uri_complete`) → poll `POST /v1/auth/pairings/token` with the `device_code`
every `interval` seconds until it answers `200` with `access_token` (`202` = not confirmed yet,
`410` = declined or expired).

**There are no API keys.** `/v1` reads `Authorization: Bearer` and nothing else: an
`X-Api-Key` header is ignored. A credential stands for one person and is confirmed with that
person's password, so every program pairs once.
`/v1` 只认本人的访问凭证，没有 API 密钥。

**Times (contract note).** Every date-time the API returns — `/v1`
and the console `/api` alike, JSON bodies and stream events — is ISO 8601 in the deployment's
display zone (`display_timezone`, default `Asia/Shanghai`), e.g.
`"2026-10-24T18:29:54.079198+08:00"`. Parse the
offset (any ISO 8601 parser does) and convert if you need UTC; never strip it. Only the
platform's own timestamp fields are converted (`*_at`, `*At`, `at`, `ts`, `time`, `timestamp`,
`start` / `end`, `since` / `until`, `first` / `last`, `bucket` / `bin`, …). Content you or an
agent wrote comes back exactly as stored, even when it is a date-time string: dataset items
and scenarios, proposal content, chat message text and stream text deltas, tool arguments and
results, span attributes, memory / KB metadata, evaluator configs, the agent spec. Storage,
logs and AWS stay UTC. `GET /api/capabilities` names the zone (`display_timezone`). Times you send
may carry any offset (`Z`, `+00:00`, `+08:00`) and are converted, not relabelled.

## Sync invoke / 同步调用

```bash
curl -s -X POST localhost:8000/v1/agents/<AGENT_ID>/invoke \
  -H "Authorization: Bearer $LP_CREDENTIAL" -H 'Content-Type: application/json' \
  -d '{"prompt": "What is 2+2?", "session_id": null}'
# → {"agent":"…","text":"4","session_id":"…","latency_ms":1234}
# optional "truncated": true when the turn ended at the model's token limit — absent on a complete answer
```

Every `/v1` turn (sync and streaming) is ledgered like a console turn, so the
session appears in the console's Chat session list, history and Observability
with `source: "public_api"`; the row's `actor_id` is the caller's
username.

**A turn is the caller's own.** The body is exactly `{prompt, attachments?,
session_id?}`: an unknown key is `422 validation.invalid_request` with the key in
`detail[].loc` (`extra_forbidden`), as on `POST /api/chat/{id}` — `actor_id` in particular.
The partition a turn reads and writes is
`scoped_actor(agent, <the caller's username>)` — the one that person's Chat conversations use —
and nothing in the request names it. A `session_id` continues a conversation only when the
caller opened it (at the console or through `/v1`) or is an administrator: another person's
conversation is `404 chat.session_not_found` in both visibility modes, exactly what an unknown
id answers on the by-id chat routes — before the agent's status and any runtime call, as a
plain response before the stream opens, with no turn appended to it. A turn that continues a
conversation keeps that conversation's partition, whoever sends it (an administrator's turn in
a member's conversation runs under the member's). An id nothing was ledgered under yet starts
a conversation under that id. The console's test invoke (`POST /api/agents/{id}/invoke`)
follows the same rules for the signed-in person, and its turns are ledgered too
(`source: "console"`): the conversation it opens is recorded as its sender's and listed on
the Chat page. The gate lives in the shared invoke chain (`services.invoke.own_session`: asked by each
entrance, by `chat_stream` before its `meta` event — a refused stream turn is one `error`
event and writes nothing — and first of all inside `invoke_agent_text` /
`invoke_agent_events`), so no entrance can skip it.

A caller-supplied `session_id` must be **33–100 characters** (the AgentCore Runtime
`runtimeSessionId` bounds). Anything else is refused up front with
`422 chat.session_id_invalid` (`detail {length, min_length: 33, max_length: 100}`) — before
the policy gate records a decision and before any AWS call — on `/v1/agents/{id}/invoke`,
`/v1/agents/{id}/invoke-stream`, `POST /api/chat/{id}` and the console test invoke.
The id must also match `[a-zA-Z0-9][a-zA-Z0-9-_]*` (the botocore
session-id shape; a CJK or blank-bearing id would pass the length check and fail at AWS as
a SigV4 signature mismatch) — the same 422 with `detail.pattern` added; the by-id chat
routes (history / memory / stop / reattach) apply the character-class check too, before
reading the ledger. Omit it (or send `null`) to start a new session: generated ids are 64
characters and never subject to the check. Likewise `AgentSpec.env` accepts at most 22
variables: the Runtime's `environmentVariables` cap is 50 and the platform reserves 28 of them
for its own keys (`deployer/environment.PLATFORM_ENV_KEYS`); the `422 validation.invalid_request`
names that budget, instead of a ValidationException after the whole pipeline ran; the
`generate` stage additionally derives the MERGED map (spec + platform keys) before any AWS call
and fails the job with `agent.env_budget_exceeded {user, platform, limit}` should it exceed 50.

a `session_id` whose chat session was ENDED (`POST /api/chat/{id}/sessions/{sid}/stop`)
is `409 chat.session_ended {session_id, ended_at}` on `/v1/agents/{id}/invoke` and
`/v1/agents/{id}/invoke-stream` exactly as on `POST /api/chat/{id}` — before the
policy gate and any runtime call, as a plain response before the stream opens, and the ledger
row is left untouched (the marker stays). The
gate lives in the shared invoke chain (`chat_ledger.require_session_open`, called by
`invoke_agent_text` / `invoke_agent_events`), so the two
entrances cannot disagree; send a new `session_id` (or none) to continue.

## Streaming invoke (SSE) / 流式调用

```bash
curl -N -s -X POST localhost:8000/v1/agents/<AGENT_ID>/invoke-stream \
  -H "Authorization: Bearer $LP_CREDENTIAL" -H 'Content-Type: application/json' \
  -d '{"prompt": "Tell me a two-sentence story."}'
# event: meta   → {"session_id": "…", "mode": "stream"}
# event: delta  → {"text": "Once"} … (incremental chunks)
# event: done   → {"latency_ms": 2100}
#   (`"empty_turn": true` when nothing renderable — no text, tool
#    call, consent ask, policy card or notice — was streamed this turn, e.g. a
#    reasoning-only end_turn; the chat history then carries one empty `agent` row with
#    `empty_turn: true`)
```

Pass the returned `session_id` on the next call to continue the conversation
(session context + memory ride on it).

The stream may also carry `tool` (`{name, id}`, a tool call started), the
`tool_input` / `tool_result` summaries that follow it (see *Console Chat
API*; `{id, name, input ≤ 512 chars}` / `{id, status, summary ≤ 256 chars}`) and, for a
Managed Harness, `policy_denied` — a Gateway tool call a Cedar policy refused:
`{tool, tool_use_id, reason, policy_id, gateway_id}` (`tool` is the catalog name
`<target>___<tool>` when the call went through the signed-in user's Gateway alias,
then `gateway_id` names the workspace gateway; otherwise the Harness tool name and
`null`; `policy_id` is set only when the reason names the determining policy).
The agent's own answer still follows; clients may ignore both events.

Ordinary Agent/proposal `timeout_seconds` defaults to **3600 seconds** and `max_iterations` to **100**; explicit
values are retained. The Harness runtime enforces them inside the agent, and neither
has an error code of its own. The `launchpad` loop enforces both and ends the turn
when it reaches either: the stream keeps what it had carried and closes with `done`,
and a turn that had shown nothing ends on `agent.empty_answer` (below). The `deepseek`
loop enforces the time limit only and ends a timed-out turn with the notice
`[stopped: the turn reached its time limit]` in the answer text. These limits are
separate from the SDK/network read timeout, which is `504 aws.timeout`.

## Python

```python
import requests

BASE, CREDENTIAL, AGENT = "http://localhost:8000", "lpat_…", "<AGENT_ID>"
AUTH = {"Authorization": f"Bearer {CREDENTIAL}"}

# sync
r = requests.post(
    f"{BASE}/v1/agents/{AGENT}/invoke",
    headers=AUTH,
    json={"prompt": "How many vacation days does EMP-1024 have left?"},
    timeout=120,
)
print(r.json()["text"])

# streaming (SSE)
with requests.post(
    f"{BASE}/v1/agents/{AGENT}/invoke-stream",
    headers=AUTH,
    json={"prompt": "Summarize our HR policy in one line."},
    stream=True, timeout=300,
) as stream:
    for line in stream.iter_lines(decode_unicode=True):
        if line.startswith("data:"):
            print(line[5:].strip())
```

Errors use the platform envelope `{code, message, detail}` — e.g.
`auth.missing_token` (401), `auth.invalid_token` (401 — unknown, revoked or ended
credential; `/v1` never says which), `agent.not_active` (409), `agent.not_found` (404),
`agent.runtime_error` (502 — the Runtime's stream ended on the AgentCore SDK's
terminal error frame `{"error", "error_type", "message"}` — a model timeout, throttle or
validation error inside the agent, an expired bearer, the one-body `{"error": …}` refusal,
a malformed frame or a structured `REJECTED` body — on the **sync** entrances
`/v1/agents/{id}/invoke` and the console `POST /api/agents/{id}/invoke`, where there is no
stream to carry Chat's `error` event; `message` is the platform's sentence `the agent's
runtime reported an error (<error_type>)` and `detail` is `{error_type, transient}` — the
exception class the frame names (absent when the frame names none) and whether the failure is
one a retry may get past; the frame's text is the runtime's own and is not relayed, see
"What the sender of a turn is told" below; nothing is ledgered, so the session's turn count
is unchanged),
`agent.empty_answer` (502 — the runtime completed without producing anything to
show — an empty `complete` / `{"result": ""}` body, for example from a BYOC model that
spent its whole token budget on reasoning and returned no text block, or a stream that ended
with no frame at all. On the sync entrances this is an error envelope rather than a `200` with
`text: ""`: the runtime ran and gave no answer, and a caller must be able to tell that apart
from a successful turn — on this protocol a runtime with nothing to say streams an `error` or a
notice, never silence. In Chat the same condition ends the turn on the `error` event with that
code, so the console shows an error row; a turn that
streamed a tool card, a consent ask, a policy card or the `truncated: true` notice is not empty).
An invalid credential is always answered `401` — never `429`. Every 401 from the credential
check is counted against the caller's source IP for the journal only: one WARNING when
`LAUNCHPAD_AUTH_API_CREDENTIAL_IP_LIMIT` (default 20) of them arrive within
`LAUNCHPAD_AUTH_API_CREDENTIAL_IP_WINDOW_SECONDS` (default 300). Behind nginx or the NLB every
caller shares one peer address, so a window that refused would let anybody who sends a handful
of made-up credentials hide "your credential ended — pair again" from everybody else; a
credential is 256 random bits and gains nothing from slowed guesses.

An AWS-side failure the platform did not map to a service code of its own
(`kb.not_found`, `memory.unavailable`, …) is still returned as an envelope, never
as a bare `500 Internal Server Error` or as botocore's
`An error occurred (…) when calling the … operation:` text. The global
`ClientError` handler in `app/core/errors.py` maps the AWS error code:

| AWS error code | HTTP | `code` |
|---|---|---|
| `ResourceNotFoundException` | 404 | `aws.not_found` |
| `ValidationException` | 400 | `aws.validation` |
| `AccessDeniedException`, `UnauthorizedException` | 403 | `aws.access_denied` |
| `ThrottlingException`, `TooManyRequestsException`, `ServiceQuotaExceededException` | 429 | `aws.throttled` |
| `ConflictException`, `ResourceInUseException`, `RetryableConflictException` | 409 | `aws.conflict` |

`message` is a generic per-code sentence on every route (`AWS resource not found`, `AWS
rejected the request as invalid`, `AWS access denied`, `AWS is throttling this request`,
`AWS resource conflict`) — never the AWS message: that text names the deployment's role ARN,
account, instance id and resources, and the console renders its own copy for these codes
(`apiErrors.aws.*`). What AWS said is in the backend log (logger `launchpad.errors`, one line
per failure with the AWS code, the operation and the message). `detail` is
`{"aws_error_code": "<AWS code>", "operation": "<boto operation>"}` on the console; `/v1` and
the console's two turn entrances, `POST /api/chat/{agent_id}` and
`POST /api/agents/{agent_id}/invoke`, carry `aws_error_code` alone. Any other AWS error code
(e.g. `InternalServerException`) remains an unhandled 500 with the traceback in the backend
log. A failed cross-account role assumption keeps its own answer, 502
`workspace.assume_role_failed` with `detail.aws_error_code`: on the console the `message` is
the platform's hint (`cannot assume this workspace's role (<code>) — check the spoke role's
trust policy …`), on `/v1` and the turn entrances the fixed sentence `this workspace's role
could not be assumed`; the STS sentence is logged. The same holds for the
envelopes and per-item `error` / `detail` / `failure_reason` fields a route builds itself
around a data-plane call (`kb.unavailable`, `registry.live_card_failed`,
`dataset.publish_failed`, `policy.bundle_write_failed`, `policy.s3_copy_failed`,
`demo.browser_failed`, a skill import's or attach's item, a canary cleanup step, a failed
KB index, a from-sessions or pipeline job): they carry `core/errors.reported_error` — the
exception type with the AWS error code and operation, or the HTTP status of an OpenSearch
answer — and never `str(exc)`. The one deliberate exception is the administrator's
`POST /api/workspaces/preflight`, whose `diagnostic` exists to say why the role cannot be
assumed and quotes STS. Job logs (a deploy, a bootstrap stage, an evaluation run, an agent
teardown report) are records read by whoever may read that job, not answers to a request,
and are not covered by this rule.

**What the sender of a turn is told.** On every entrance a turn is sent on —
Chat, `/v1 …/invoke`, `/v1 …/invoke-stream`, the console's test invoke — the answer to a
failed turn is a platform sentence per `code`, with classification tokens in `detail`, and
nothing an upstream wrote: not botocore's framing, not the AWS message, not a transport
error's endpoint URL, and not the text the agent's runtime failed with (the AgentCore SDK's
terminal error frame is `str(exc)` of whatever the agent loop raised; a failed A2A Task's
`status.message` likewise). One function decides it, `services/turn_errors.turn_failure`:

| The failure | `code` | `detail` |
|---|---|---|
| a `ClientError` with a mapped code | the `aws.*` code of the table above (same status) | `{aws_error_code}` |
| a failed role assumption | `workspace.assume_role_failed` (502) | `{aws_error_code}` |
| a transport failure (below) | `aws.timeout` (504) / `aws.unreachable` (502) | `{error_type}` |
| the runtime's terminal error frame, a malformed frame, a `REJECTED` body; the Harness template's own `{"event": "error"}` frame (`error_type: RuntimeEventError`), a Converse `runtimeClientError` / `internalServerException` event (`error_type` = the event's name), an A2A JSON-RPC `error` answer (`error_type: A2AError`) | `agent.runtime_error` (502) | `{error_type, transient}` |
| an A2A Task that failed, was rejected or canceled | `agent.invoke_failed` (502) | `{state}` |
| AgentCore had no environment for the conversation's runtime session yet — it ends an environment after about 15 idle minutes, and a turn that arrives just then is refused before any answer (`RuntimeClientError`, HTTP 424, "Received error (502) from runtime"). For an agent built from a platform template (`harness`, `zip_runtime`; not A2A) the hub first sends the same turn again — 1 s after the refusal, then 2 s after each further one, none begun later than 30 s after the first — and the turn is normally answered, some 10–35 s later than usual; this envelope is what remains when the environment did not come in that time, and what a BYOC or A2A agent's turn gets at once | `agent.runtime_starting` (503) | `{transient: true, sent_again}` — how many times the turn was sent again |
| anything else (an unmapped AWS code, a local exception) | `agent.turn_failed` (502) on a stream; the unhandled 500 above on a sync entrance | `{error_type[, aws_error_code]}` — the exception's class |

On a stream this envelope is the data of the terminal `error` event, and the transcript's
`error` row and the turn event log are written from it, so the history and a reattach show
the same sentence. What the exception said is written once to the backend log (logger
`launchpad.turn`, WARNING: the agent, the conversation, the code and the text — bounded to
600 characters, credential pairs redacted, with the traceback for `agent.turn_failed`); the
runtime's own trace keeps it for whoever may read that conversation's trace.

**Transport failures.** A call AWS never answered is not a `ClientError`, so
the table above does not see it; the botocore transport family has its
own handler and is **never a bare 500** either: a timeout (`ReadTimeoutError`,
`ConnectTimeoutError` — the request was sent, nothing came back in time) is
**504 `aws.timeout`**, and a connection that could not be made or was cut
(`EndpointConnectionError`, `ConnectionClosedError`, `SSLError`, `ProxyConnectionError`,
`ResponseStreamingError`, `IncompleteReadError`, …) is **502 `aws.unreachable`**. The
`message` is a static sentence (`AWS did not answer in time` / `AWS could not be reached`)
on the console and on `/v1` alike — botocore's text embeds the endpoint URL, i.e. the
runtime ARN — and `detail` is `{"error_type": "<botocore class name>"}`; the raw text is in
the backend log. On an invoke the caller cannot tell whether the runtime ran the turn (a
504 after a long turn usually means it did): retry on a fresh session or read the history.
Other `BotoCoreError`s (`ParamValidationError`, `NoCredentialsError`) are programming or
configuration faults and remain the unhandled 500 described above.

**A listing that cannot be followed.** Every AWS listing the backend reads page by page goes
through one loop (`core/paging.pages`). A page without a next-page token is the last one; a
token is followed only when it is non-empty text other than the token just sent, and for
10,000 pages at most. Anything else — and a page that says more follow but names no token —
is **502 `aws.bad_response`** with `detail` `{"operation", "reason"}` (`token_not_text`,
`token_repeated`, `token_missing`, `too_many_pages`), instead of a request that never ends.
The two listings that also run inside the evaluation worker (a job's objects in the artifacts
bucket, a session's log events) cannot use that loop — the worker's zip carries no `app`
package — and apply the same three rules themselves; there the refusal is a `RuntimeError`,
which ends the job step that asked.

## Health

| Method | Path | Auth | Response |
|---|---|---|---|
| `GET` | `/api/health` | public (no session) | `{status: "ok", version, region, build{sha, short, built_at, source, dist_sha}}` — `build` is the commit **this backend process was started on**: `sha` / `short` (8 chars) / `built_at` (ISO-8601 UTC) / `source`, read once when the process starts and served unchanged until it is restarted — `scripts/host-update.sh` rewrites `data/build-info.json` on every update, also on one that does not restart the backend (`--no-restart`, a job in flight, an update that only changed COA), and the running process must not report the new commit then. `source` = `env` (`LAUNCHPAD_BUILD_SHA` [+ `LAUNCHPAD_BUILD_AT`]) \| `file` (`data/build-info.json`, written by `scripts/host-update.sh` step 7 on every update) \| `dist_stamp` (`frontend/dist/.launchpad-build`, `built_at` = its mtime); every key null when the host carries no stamp. The V2 console shows `Build <short>` from it, in the bar under the top bar on every page, so a demo video's `recorded_version` can be checked against the running console. `dist_sha` is the commit the SERVED console bundle was built from, read on every request (nginx serves `dist/` from disk) — the dist stamp, else `dist_built_from` of `data/build-info.json`, else null (never the env / HEAD sha: host-update keeps `dist/` when `frontend/` did not change, so `sha` moves on a backend-only update while the bundle stays). An open V2 tab compares it with the sha its bundle was compiled with and shows a non-blocking new-version banner with a Reload button on a mismatch (never an automatic reload). That `Build <short>` label names the TAB's bundle sha (the deployed short sha only on a dev-server tab), its tooltip `This tab … · server <dist_sha> · deployed commit <sha> · <built_at>`, and it is marked `new version available` on the banner's verdict. Polled by the console (30 s), nginx / the NLB target group and host-update step 14 |

## Console Agents API — BYOC uploads

The `byoc` creation method deploys member-written code. The two zip artifact
kinds (`code_zip`, `container_source`) stage their archive here first; the
returned `upload_id` goes into the create body's `spec.byoc`.

| Method | Path | Result |
|---|---|---|
| `POST` | `/api/agents/uploads?python_version=PYTHON_3_13` | `perm:agents.deploy` — `multipart/form-data`, single part `file`, `.zip` only, ≤250 MiB (≤750 MiB uncompressed, ≤20k entries; zip-slip/absolute paths/symlinks refused). Stores `byoc/{workspace_id}/{upload_id}/source.zip` + `manifest.json` in the artifacts bucket → `201` `{upload_id, sha256, size_bytes, original_filename, uploaded_by, uploaded_at, entries_count, uncompressed_bytes, detected: {entrypoint_candidates[], has_requirements, has_dockerfile, agentcore_sdk_detected, requirements: {status: ok\|failed\|skipped, package_count, error}}}` — `requirements` is an upload-time dry resolve of the zip's requirements.txt against the deploy target (linux/aarch64 + the optional `python_version`, default PYTHON_3_13); `failed` means the deploy's package stage would fail the same way, `skipped` (no requirements.txt, resolver timeout ~90 s, `uv` unavailable) says nothing either way |
| `GET` | `/api/agents/uploads/{upload_id}` | member — the stored manifest (same shape, plus `uploaded_by_id`: the uploader's `users.id`, `null` for the config-driven administrator); another workspace's upload_id answers 404 `byoc.upload_not_found`. The workspace-visibility rule (users-and-ownership §7) applies — under `isolated` a member reads only an upload they staged, an administrator staged, or one with no recorded uploader; a hidden upload is the same 404. `shared` keeps by-id reads open |
| `GET` | `/api/agents/name-check?name=` | Is the name free for a new agent? What the create's refusal would say about the name alone, by the same rules, with nothing written: `200 {name, available, reason, agent_id}` — `reason` is `exists` (a live agent of this workspace holds it; `agent_id` names the holder only when the caller may see it, like the 409), `reserved` (a system preset's name family) or `null`. The create form asks while the name is typed; `POST /api/agents` still decides. `perm:agents.deploy` or `perm:agents.delete` (the Agents entry's permissions) |

Error codes: `byoc.invalid_upload` (400, missing/non-zip part or empty file),
`byoc.invalid_python_version` (422),
`byoc.upload_too_large` / `byoc.upload_request_too_large` (413),
`byoc.zip_invalid`, `byoc.zip_empty`, `byoc.zip_entry_unsafe`,
`byoc.zip_too_many_entries`, `byoc.zip_uncompressed_too_large` (422),
`byoc.upload_not_found` (404).

The zip's `requirements.txt` follows the pip file format (backslash
continuations, inline comments, environment markers all honoured); `--hash=`
options are dropped because the platform re-locks the file against its own
deploy target with fresh hashes. Refused with a clear error: `-r`/`-c`
includes, `-e`/editable installs, local paths, direct URL/VCS entries, index
options (`--index-url`/`--extra-index-url`/`--find-links` — the platform
installs from its own index only), and more than 500 entries. What is left of a
line must be one requirement: a `$` (nothing is expanded from the environment) or
anything else that does not parse as a single PEP 508 requirement is refused too.

`POST /api/agents` with `method: "byoc"` takes `spec.byoc`:
`{artifact_kind: code_zip|container_source|container_image, upload_id?,
image_uri?, entrypoint? (code_zip, default main.py), python_version?
(PYTHON_3_10…PYTHON_3_13, default PYTHON_3_13), install_requirements? (default
true), invoke_contract? (launchpad_prompt|raw), allowed_models? (1–20 unique
model ids of the catalog)}` — the zip kinds require
`upload_id`, `container_image` requires a private-ECR `image_uri` in the
workspace's account+region. `system_prompt` is optional for this method (it
serves as a description); tools/toolkits/skills/knowledge_bases and protocol
`a2a` are refused. The server stamps `spec.byoc.provenance` from the
upload manifest during deploy.

**Allowed models.** `byoc.allowed_models` is the list of catalog models the code may
call: the deployer hands the runtime one descriptor per entry (env
`LAUNCHPAD_MODEL_DESCRIPTOR` — endpoint, upstream model name, credential provider), so
user code has what it needs for those models and no other. Entry `[0]` is the **primary** model and
must equal `spec.model_id`: send only `allowed_models` and the server sets
`model_id` to the first entry; send both and `model_id` must be in the list (it
is moved to the front). A spec without `allowed_models` behaves as `[spec.model_id]`. Re-publish
rewrites the descriptors, so an edited list takes effect on the next deploy.
The deployer passes the primary id to the runtime as env `MODEL_ID` and the
full list as env `ALLOWED_MODEL_IDS` (comma-separated, primary first) — for
either variable, a value already in `spec.env` wins.

### TypeScript (Node) container agents in aws-cn

The upload's `detected.telemetry` also reads a Node zip: `{"adot": "node", "runtime": "node",
"adot_node": "<ADOT Node range>", "cn_exporter": "will_apply" | "not_applicable"}` for a
`package.json` that depends on `@aws/aws-distro-opentelemetry-node-autoinstrumentation`.
In aws-cn a Node `container_source` / `container_image` agent is deployed
with the platform's aws-cn trace exporter layer on top of its image (ADOT Node cannot sign the
China export itself — evaluation-engine.md §33.7); `byoc.cn_trace_exporter: false` (default
`true`) opts out. The row stamps `spec.byoc.telemetry.cn_exporter` (`applied` | `not_aws_cn` |
`opted_out` | `not_node` | `unknown_runtime`), `member_image` and `layer_image`.

`GET /api/agents/{id}/trace-status` (member, read-only) answers `{cn_exporter, member_image,
layer_image, hook: {state, reason, at} | null, traces: {session_id, arriving} | null, badge}`:
`hook` is the layer's start-up line in the runtime log (`attached` | `native` | `skipped` |
`unavailable` | `not_started`), `traces` whether the newest session (7 days) left spans in
`aws/spans` (`session_id` is null unless the caller opened that conversation or is an
administrator); `badge` = `ok` | `unavailable` | `not_arriving` | `unknown`. 404 `agent.not_found`.

## Console Agents API — versions and endpoints

`GET /api/agents/{agent_id}/versions` is the read-only AWS view behind the agent
detail's VERSIONS & ENDPOINTS panel. It follows every `nextToken` page of the two
list operations for the agent's resource family and returns an allow-listed
projection — no environment values, artifact locations, execution roles or
authorizer configuration.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/agents/{agent_id}/versions` | `{kind: "runtime", resource_id, versions[{version, status, description, last_updated_at}], endpoints[{name, live_version, target_version, status, description, created_at, last_updated_at, failure_reason}], latest_version, ledger_version, canary_endpoints[]}` — `versions` newest first; `endpoints` with `DEFAULT` first then by name; `latest_version` is the highest version AWS reports and `ledger_version` the one the last Launchpad deploy recorded (`Agent.version`) — they may differ after an out-of-band update or a canary candidate mint; `canary_endpoints` lists the `stable`/`treatment` names still present. Resource family: every method the platform deploys (`harness` included: it is Runtime-backed) and imported rows whose `spec.discovery.resource_type` is absent or `runtime` → `ListAgentRuntimeVersions` + `ListAgentRuntimeEndpoints`; an imported row with `resource_type == "harness"` has no versions to read → 409 `agent.no_resource`. Never mutates anything |

**Spec snapshots (upstream #277, reads only).** Every publish leaves a numbered
snapshot of the agent's spec in the ledger (`spec_snapshots`, workspace-scoped): create,
redeploy, recommendation accept and preset releases write one through
`create_deployment`; the Runtime-canary promote records its own. An agent without a
snapshot gets snapshot #1 (`note: "baseline"`) at startup. On success a snapshot is stamped with
the AWS version it left live and its spec is replaced by the spec **as deployed**; a failed
publish keeps `aws_version: null`. The evaluation scorecards read `seq` as the agent version
a run evaluated. A deleted agent's history stays readable (its runs keep their versions);
another workspace's agent, or one the caller cannot see, is `404 agent.not_found`. There is
no rollback route: a redeploy publishes any spec.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/agents/{agent_id}/snapshots` | member — `{snapshots[{seq, agent_id, aws_version, deployed, state, deployment_id, note, created_by, created_by_name, created_at}]}`, newest first and without `spec`. `state` is `deployed` \| `deploying` \| `failed` \| `not_deployed` |
| `GET` | `/api/agents/{agent_id}/snapshots/diff` | member — `?from_seq=&to_seq=`. An omitted side is the agent's **current** spec; both omitted → `422 snapshot.diff_side_required`. Result `{from, to, changes[{path, group, kind, before, after, added?, removed?, elided?}]}`, where `from`/`to` are a snapshot or `null` (current). `group` is `prompt` \| `model` \| `tools` \| `skills` \| `knowledge_bases` \| `memory` \| `guardrail` \| `other`, `kind` is `added` \| `removed` \| `changed`. Nested fields are compared by dotted path, lists by membership (`added`/`removed`), and `code_bundle` and `system_prompt` whole; a body over 2 KB comes back as `{length}` with `elided: true` |
| `GET` | `/api/agents/{agent_id}/snapshots/{seq}` | member — one snapshot, including `spec`. `404 snapshot.not_found` |

Error codes: `agent.not_found` (404, unknown id, another workspace's agent, **or a
deleted agent** — every `/api/agents/{id}*` and `/api/chat/{id}*` route
answers a deleted row exactly like `/v1` does, instead of `200 status: deleted` or
`409 agent.not_active`), `agent.no_resource` (409, the row has no AWS
resource to ask about — deploy still running, failed first deploy, or a shape that is
neither Runtime nor Harness; `message` is the human reason the panel shows). AWS
`ClientError`s map to the standard 4xx envelope.

### Deploy-job ownership of the Runtime canary's publishes

`POST /api/runtime-canaries/{id}/action` with `action: complete` (promote) or `rollback` is
`409 agent.deploy_in_progress {job_id, stage, job_status}` — the envelope `DELETE
/api/agents/{id}` answers — while the champion agent has a `queued` / `running` deploy job:
both publish the agent's live version, so the job owns it until it is terminal
(`docs/cn/interfaces/agents.md` §1.2). Nothing is written (agent row, canary row, snapshots,
the A/B split all unchanged); the check comes after `canary.stage_not_ready` and before the
verdict gate. `setup`, `traffic`, `verdict`, `advance` and `cleanup` act on the split only and
proceed. Once the job is terminal the same `complete` / `rollback` is the usual 202, and the
redeploy's snapshot holds the spec that job packaged — never a spec another writer put on the
row mid-job. `complete` / `rollback` are `409 canary.stale_base {setup_version, current_version, action}` once the champion's version moved since the canary's `setup` (the candidate was built on a base that is no longer production); the canary stays `running` — `cleanup` it and start a new one.

### Ownership

The rule below is `services/ownership.require_creator_or_admin` and gates every
user-managed kind's mutations, not only agents: runtime-canary actions other than `verdict`
(`POST /api/runtime-canaries/{id}/action` → 403 `canary.forbidden` `{canary_id, action,
created_by, created_by_name}`), dataset PUT / DELETE
(`dataset.forbidden`) and custom evaluator PUT / DELETE (`evaluator.forbidden`). A row with no
recorded creator (`created_by` NULL) is an administrator's. `GET /api/auth/status` and the
login response carry the caller's `user_id` so the console can mirror the rule. Contract:
`docs/cn/interfaces/users-and-ownership.md` §8.

An agent records the account that created it (`created_by`, set by `POST /api/agents`, never
by the request body).
Within a workspace the agent list, detail, versions, identity, invoke and every
`/api/chat/{id}*` route stay shared between members (route policy: Chat and invoke
are deliberately `MEMBER`). The two mutations that destroy or re-publish an agent are
**creator-or-admin**:

| Method | Path | Rule |
|---|---|---|
| `DELETE` | `/api/agents/{agent_id}` | `perm:agents.delete` **and** (creator or administrator) — otherwise `403 agent.forbidden` `{agent_id, created_by, created_by_name}` before any AWS call. `409 agent.deploy_in_progress {job_id, stage, job_status}` while the agent's deploy job is `queued` / `running` (members and administrators alike, no force; wait for the job to succeed or fail, then delete). `409 agent.in_use {canaries: [{id, name, status, stage}]}` while a Runtime canary whose status is not terminal (`running`) names the agent as champion or challenger (members and administrators alike, no force; `completed` / `rolled_back` / `cleaned` canaries never block; settle the canary with `cleanup` / `rollback` / `complete`, then delete). Both guards run before any AWS call and leave the row, the name claim and the canary untouched (`docs/cn/interfaces/agents.md` §1, §1.1). A 200 marks the row `deleted` and releases its name claim in the same commit, so `POST /api/agents` with that name answers 202 again (new id; `409 agent.name_exists` is only for a row that is not deleted — agents.md §4.4). Belt and braces: the pipeline re-reads the row before and after every stage and ends a job whose agent was deleted anyway as `cancelled` (Job / Deployment / stage status `cancelled`, `payload.cancelled {stage, reason, teardown[]}` naming what the job tore down of its own creation). Contract: `docs/cn/interfaces/agents.md`. Result `{deleted: true, agent_id, aws_resource_deleted, removed[], skipped[], failed[], failed_detail{}, steps[{step, status: deleted\|skipped\|failed, detail, job_id?, reason?}]}` — only a resource that existed counts as `removed`; an agent whose deploy never provisioned (failed at generate / package) reports `aws_resource_deleted: false` with `runtime` and `execution_role` under `skipped` (reason in `steps[].detail`), never "deleted". The Runtime is read back before `DeleteAgentRuntime` — already gone → `runtime` is `skipped` ("already gone") and the row still goes; the control plane's `AccessDeniedException` for a delete of an id that no longer exists is re-read and, when the runtime is gone, counted as deleted — only an AccessDenied on a runtime that is still there is `403 aws.access_denied`. The same `409 agent.in_use` is answered while an evaluation run on the agent is ACTIVE (`queued` / `invoking` / `waiting` / `evaluating`): `detail.runs: [{id, name, status}]` lists them (`detail.canaries` and `detail.runs` are both present, either may be empty); stop the run or wait for it, then delete (`docs/cn/interfaces/agents.md` §1.3). The run worker re-reads the agent at dispatch and fails a run whose agent is gone with `agent.not_found` (no version recorded). A key S3 refuses inside a 200 `DeleteObjects` is a `failed` `artifacts` / `memory_snapshots` step whose `failed_detail` reason carries the count + code; the row is still deleted. The local `data/builds/<name>` scratch of the package stage is one more residue step, `build_dir`, between `registry_record` and `log_groups` (`deleted` with the byte count, `skipped` when none exists, `failed` with the host's reason — never blocking the delete). |
| `POST` | `/api/agents/{agent_id}/redeploy` | `perm:agents.deploy` **and** (creator or administrator) — same 403. Body: the edited `AgentSpecRequest` (name and method immutable → `400 agent.redeploy_immutable`). Answers `202 {agent, job_id, deployment_id}` (the `POST /api/agents` shape) and flips the row to `deploying` while an update-mode job runs — chat answers `409 agent.not_active`, redeploy / inbound-auth / delete `409 agent.deploy_in_progress` meanwhile; the previous version keeps serving. The agent views carry `redeploying: true` for those minutes (`false` on a first deploy — the job's mode tells the two apart): the Chat page keeps such an agent in its picker, says that it cannot be talked to for now and asks again until it is `active`. While a Runtime canary on the agent is `running` the redeploy is `409 agent.in_use {canaries: [{id, name, status, stage}]}` — the delete's envelope, members and administrators alike, nothing written; settle the canary (`cleanup` / `rollback` / `complete`) first (`docs/cn/interfaces/agents.md` §1.1). A `failed` agent (no live version) is re-published the same way (cold re-publish: the deploy stage falls back to Create; a failure marks it `failed` again). A failed update of an agent that already serves a version keeps the agent `active` on the previous version with `last_deploy_failed: true` / `last_deploy_error` on its projection (`docs/cn/interfaces/agents.md` §4) |

`POST /api/agents` and `POST /api/agents/{id}/redeploy` take the spec as `AgentSpecRequest`:
an unknown top-level key (`frobnicate`, `system_key`, `owner`, …) is
`422 validation.invalid_request` with the key in `detail[].loc` (`extra_forbidden`), like
`OnlineConfigPatch` / `UserPatch`; `created_by` / `created_by_name` keep their own
explanation — still `422 validation.invalid_request`, with `created_by: the creator is recorded
by the server and cannot be set by the client` in `detail[].msg` (this route never
answers `validation.creator_not_settable`, which is the code of the dict-body routers that call
`creators.reject_client_creator`). A spec read back from the ledger tolerates a key that is no longer a parameter.

Every spec update goes through `routers/agents.py::republish_agent`, which takes the
caller's identity and applies the gate itself — so an AI-recommendation accept cannot
re-publish another member's agent either
(`tests/test_agent_ownership.py` guards the route table against an ungated write path).
A permission the caller does not hold still wins (`403 auth.permission_required` from
the route policy runs first; a new member holds none of the `agents.*` keys until an
administrator grants them). Discovered imports (no creator, externally owned — delete only
detaches the row) and system presets (no creator, refused by their own guard) are
not member-owned. An agent with no recorded creator is an administrator's.

## Refusal precedence — the gate order per route group

When several gates
could refuse one request, this is the order the code answers in. Where a
route group deviates from the generic order the deviation is recorded here and is the contract;
the matrix (`backend/tests/graph/refusal_matrix.py`, `KNOWN_ORDER` / `REGISTERED_PAIRS`) cites this
section. **Ownership-first everywhere — a caller the ownership gate does
not admit learns no state.** The generic order, left to right: schema 422 (framework; the envelope
is the same for any id) → visibility 404 (users-and-ownership.md §7: a hidden id answers the kind's
not-found; a deleted agent's `404 agent.not_found` sits here too) → ownership 403 (§8
creator-or-admin) or the personal session's 404 → system / preset refusal → `agent.deploy_in_progress` 409
(agents.md §1) → `*.in_use` 409 (agents.md §1.1 / §1.3, evaluation-engine.md §22) → the subject's
own lookups (404 / 422) → agent status 400 → semantic body validation 422 → scope lookups 404.

| route group | ordered gates (code → contract) | deviation from the generic order |
|---|---|---|
| `POST /api/chat/{id}` and every `/api/chat/{id}/sessions/{sid}/*` send | schema 422 → hidden / deleted agent `404 agent.not_found` (§7, api.md Chat) → **session ownership `404 chat.session_not_found`** → agent status `409 agent.not_active` → the session's own state (`409 chat.turn_in_progress`, `409 chat.session_ended`) | none: another member's post into a deploying agent's session reads the session's 404, never the status 409; the owner's send reads 409 |
| `/v1/agents/{id}/invoke[-stream]` | credential 401 → per-person rate limit `429 api.rate_limited` → the credential's environment / hidden agent `404 agent.not_found` → **session ownership `404 chat.session_not_found`** (another person's conversation) → agent status `409 agent.not_active` → `409 chat.session_ended` (before any AWS call) | as the chat route (`services/invoke.py`: `own_session` first, then the status, then `chat_ledger.require_session_open`, in both `invoke_agent_text` and `invoke_agent_events`; the console's test invoke `POST /api/agents/{id}/invoke` answers in the same order after its own visibility 404). Invoking an agent is not a policy decision: policies decide Gateway tool calls at the Gateway |
| `DELETE /api/agents/{id}` | hidden `404 agent.not_found` (§7) → **creator-or-admin `403 agent.forbidden`** (§8) → preset `403 agent.system_managed` → `409 agent.deploy_in_progress` (agents.md §1) → `409 agent.in_use {canaries, runs}` (§1.1 / §1.3) → teardown | **ownership before the deploy-job gate**: another member's delete of a redeploying agent reads 403, not 409 — the opposite of the chat family's status-first order |
| `POST /api/agents/{id}/redeploy` (every `republish_agent` caller) | hidden 404 → creator-or-admin 403 → preset 403 → `409 agent.deploy_in_progress` → `409 agent.in_use {canaries}` (§1.1; not for a canary whose rollback began and has no action running — evaluation-engine.md §30.11; runs never block a re-publish, §22) → method / pin / tool-auth validation 422 / 409 | as the delete |
| `POST /api/runtime-canaries` | schema 422 → **agent status `400 canary.agent_not_active`** (hidden agents alike) → `400 canary.agent_unsupported` (capability, presets included) → `409 canary.already_running` | **status before the already-running gate** |
| `POST /api/runtime-canaries/{id}/action` | hidden canary `404 canary.not_found` → hidden arm agent `404 agent.not_found` → `403 canary.forbidden` (§8, all but `verdict`) → system subject 403 → `409 canary.action_in_flight` (one action per canary, claimed with a compare-and-set; the gates after it run under the claim) → `409 canary.stage_not_ready` → `cleanup` only: `409 canary.cleanup_requires_decision` (a running canary past setup is completed or rolled back first; one whose rollback began: `409 agent.deploy_in_progress` while the agent has a deploy job, else cleaned up once DEFAULT is READY on the version a re-publish of the agent made, evaluation-engine.md §30.11) → `409 agent.deploy_in_progress` (agents.md §1.2) → `409 canary.stale_base` → the action's gates (`verdict_blocked` / `override_required`, `422 dataset_required`) | — (written in agents.md §1.2) |
| `POST /api/eval/runs` | schema 422 → `422 run.target_required` → **agent status `400 agent.not_active`** (hidden / deploying / deleted alike, §23) → semantic body (`422 run.no_evaluators`, scope rules) → scope lookups (`404 dataset.not_found`) | **status before semantic body validation and the dataset lookup** |
| `POST /api/eval/runs/{id}/rerun` | hidden / missing run `404 run.not_found` → the run's own rule `422 run.rerun_unsupported` → agent status `400 agent.not_active` → stored-body validation `422 run.no_evaluators` → dataset `404 dataset.not_found` | **the run's own refusals before the agent-status gate** (the rerun too) |
| `DELETE /api/eval/datasets/{id}` / `…/evaluators/{id}` (`?force=`) | hidden 404 → **creator-or-admin `403 dataset.forbidden`** (§8) → member force `403 auth.forbidden` (§22) → `409 *.in_use` (§22) → delete | **ownership before the force gate**: a non-creator member reads `dataset.forbidden` with or without `force` |
| `DELETE /api/knowledge-bases/{kb}` (`?force=`) | hidden 404 → member force `403 auth.forbidden` → preset mount `409 kb.attached_to_system_agent` → `409 kb.has_attached_agents` (unless force) → mounting agent mid-deploy `409 agent.deploy_in_progress` → strip + delete | — |

Rules of thumb the table encodes: (1) a hidden or deleted id always answers the kind's not-found
first (§7); (2) ownership answers next, on every route — the creator-or-admin 403 before the
deploy-job 409 and the in-use 409 on the **agent mutation** routes ("members and
administrators alike" in agents.md §1 means every caller the ownership gate admits), the personal
session's 404 before the status 409 on the **chat** routes; (3) for a caller the
ownership gate admits, the agent-status gate answers before a subject's own session / canary / run
gates on the **create and send** routes (chat, `/v1`, canary create, run create) but after the
run's own lookups on `rerun`; (4) a member's `force` is refused after ownership on datasets /
evaluators and first of all on knowledge bases.

## Console Identity API — Connections and bound Gateway targets

The console labels Connections **Outbound credentials** (出站凭证) and the caller's grants **My authorizations** (我的授权, the `?view=mine` tab of that page); paths, fields and error codes keep `connection`.

A **Connection** is an AgentCore Identity credential provider (OAuth2 or API key) in
the workspace's token vault; see [identity.md](identity.md) for the service-model
findings and the design. Reads are open to members; every mutation requires the
`identity.manage` agent permission (`perm:identity.manage` in `ROUTE_POLICY`).
Secrets (`client_secret`, `api_key`) are forwarded to AWS and never stored in the
ledger nor returned.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/identity/connections` | `{connections[{name, kind: oauth2\|api_key, vendor, arn, callback_url, client_id, scopes, template, description, created_at, created_by, system, source: system\|launchpad\|external, status: ready\|missing, referenced_by[{type: agent\|gateway_target, id, name}]}]}` — the token vault joined with the ledger; `missing` = recorded by Launchpad but gone from the vault |
| `GET` | `/api/identity/connections/templates` | `{templates[{id, kind, vendor, fields[], discovery_hint?}]}` — the create form's provider templates |
| `GET` | `/api/identity/connections/oidc-sources` | member — `{sources[{name, vendor, discovery_url, issuer, derived_from: discovery_url\|issuer}]}`: OAuth2 Connections whose stored `oauthDiscovery` yields an OIDC discovery URL (the inbound JWT form's "Choose from a Connection"). System providers and GitHub are left out; the Connection's client id is never returned |
| `GET` | `/api/identity/connections/{kind}/{name}` | one Connection (same shape), re-read from AWS — the callback URL dialog uses it |
| `POST` | `/api/identity/connections/oauth2` | `201` Connection. Body `{name, vendor, template?, description?, client_id, client_secret, discovery_url? \| issuer+authorization_endpoint+token_endpoint, scopes[], obo?{grant_type: TOKEN_EXCHANGE\|JWT_AUTHORIZATION_GRANT, actor_token_content?: NONE\|M2M, actor_token_scopes?[]}}`. `obo` sets `onBehalfOfTokenExchangeConfig` — CustomOauth2 only (`422 identity.obo_vendor_unsupported`), refused for Cognito or an IdP whose discovery document omits the grant (`422 identity.obo_unsupported`); the Connection item echoes it as `obo` |
| `POST` | `/api/identity/connections/api-key` | `201` Connection. Body `{name, description?, api_key}` |
| `DELETE` | `/api/identity/connections/{kind}/{name}` | `{deleted: true}`; refused with `409 identity.connection_referenced` while an agent spec's tool auth or a gateway target references it, and with `409 identity.in_use {referenced_by[≤20]{type: agent\|model_provider, id, name}, total, truncated}` while the provider is a model registry provider's `credential_provider` (a registered provider's `launchpad-<provider>-<env>` answers this, not `identity.external_connection`; an agent names a model, never a credential; isolation-hidden agents are dropped from the list and `total` / `truncated` follow the masked list, so a member never learns how many hidden agents pin it; the delete is refused even when nothing visible remains — `referenced_by: []`, `total: 0`). Online evaluation configs hold no credential reference. The external rule (`409 identity.external_connection`) stays for vault-only providers nobody pins |
| `GET` | `/api/identity/gateway-targets` | `{gateway_id, targets[{target_id, name, description, status, status_reasons, source, system, auth, connection, mode, scopes}]}` for the workspace gateway |
| `POST` | `/api/identity/gateway-targets` | `201` target + `warnings[{code, message, detail}]` (non-blocking). Body `{name, description?, source: openapi\|mcp, openapi_schema \| mcp_endpoint, connection, kind, mode: as_agent\|as_user\|obo, scopes[], api_key?{location: HEADER\|QUERY_PARAMETER, parameter_name, prefix?}}`; an MCP server target takes an OAuth2 Connection only. `mode: obo` sets `grantType: TOKEN_EXCHANGE` and needs a CUSTOM_JWT gateway (`409 identity.obo_needs_jwt_gateway`) and an OBO-configured Connection (`422 identity.obo_unsupported`). When the Connection's issuer differs from the gateway's JWT authorizer issuer, the target is still created and `warnings` carries `identity.obo_issuer_mismatch` `{connection, connection_issuer, gateway_issuer}`: the IdP must trust the gateway's inbound issuer |
| `DELETE` | `/api/identity/gateway-targets/{target_id}` | `{deleted: true}`; only Connection-bound, non-system targets |
| `POST` | `/api/identity/oauth/complete` | `identity.grant` — as_user (3LO) binding leg, called by the `/auth/return` page. Body `{session_id}` (the `session_id` AgentCore Identity appended to the return URL; an opaque one-time capability) → `{completed: true, provider, agent_id, agent_name, tool}` after `CompleteResourceTokenAuth` for the user recorded with the session. The caller must be that user. `404 identity.session_unknown` (never issued, already used, or dropped by a revoke), `409 identity.session_expired` (older than 15 minutes), `403 identity.session_user_mismatch`, `502 identity.session_completion_failed`. See [identity.md §7.4](identity.md#74-routes-permission-and-errors) |
| `GET` | `/api/identity/grants` | member — the caller's **own** as_user grants, never another member's: `{grants[{connection, agent_id, agent_name, tool, scopes[], status: pending\|authorized\|revoked, force_reauth, created_at, updated_at, authorized_at, revoked_at}]}`, newest first (My authorizations / 我的授权) |
| `GET` | `/api/identity/grants/{connection}/status?agent_id=` | member — `{connection, agent_id, status: none\|pending\|authorized\|revoked, force_reauth, authorized_at}`; what the Chat auth card polls until the consent completes (`none` until an ask was recorded). A grant is usable only when `authorized` with `force_reauth: false` |
| `DELETE` | `/api/identity/grants/{connection}` | `identity.grant` — revoke (force re-auth): `{revoked: true, provider, agents}`; the next call through this Connection carries `forceAuthentication=true` and asks for consent again. The revocation clears only when a fresh consent completes |
| `GET` | `/api/identity/consent-portal` | member — `{gateway_id, portal: {id, name, status, status_reason, portal_url, execution_role_arn, connection, scopes[], audience, created_at, …} \| null}`, the workspace gateway's Consent Portal read back from AWS every time (`gateway_id: null` without a gateway) |
| `POST` | `/api/identity/consent-portal` | **admin** — `202 {gateway_id, portal}`. Body `{name, description?, connection, scopes[] (default [openid]), audience?, execution_role_arn}`: creates the portal for as_user Gateway targets (`connection` = the inbound IdP, the same issuer as the gateway's JWT authorizer; the execution role is operator-supplied and named `launchpad-gateway-role-<name>-<env>` — the only kind of operator-made role the console host may pass, identity.md §7.6). Not member-grantable: `identity.manage` does not reach it. `409 identity.gateway_missing` / `identity.consent_portal_exists`, `422 identity.invalid_portal_name` / `identity.invalid_role_arn` / `identity.role_account_mismatch` / `identity.portal_scopes`; see [identity.md §7.6](identity.md#76-consent-portal-as_user-gateway-targets) |
| `DELETE` | `/api/identity/consent-portal` | **admin** — `{deleted: true}`; `404 identity.consent_portal_not_found` |
| `GET` | `/api/agents/{agent_id}/identity` | member — `{agent_id, name, method, workload_identity{status, name, arn, allowed_return_urls}, inbound{mode: iam, source}, downstreams[{type, name, tool_type, via: agent\|gateway, mode, connection, kind, scopes, connection_status: ready\|missing\|unbound}]}` — the read-only 身份 page |

Error codes (`identity.*`): 409 — `connection_exists`, `target_exists`,
`connection_referenced`, `system_connection`, `target_unbound`,
`no_gateway`; 404 — `connection_not_found`, `target_not_found`; 422 —
`unsupported_vendor`, `missing_endpoints`, `endpoints_custom_only`,
`invalid_target_name`, `invalid_openapi`, `invalid_mcp_endpoint`,
`target_auth_unsupported`, `obo_invalid`, `obo_vendor_unsupported`, `obo_unsupported`,
`discovery_unreachable`, `discovery_invalid`; 409 — `obo_needs_jwt_gateway`. The as_user
consent and Consent Portal codes (`session_*`,
`consent_portal_*`, `gateway_missing`, …) are listed in
[identity.md §7.4](identity.md#74-routes-permission-and-errors). Agent create/redeploy additionally rejects a `ToolRef.auth`
naming an unknown Connection (`connection_unknown`), a kind that does not match it
(`kind_mismatch`), `as_user` on an api_key Connection (422 from the schema), or `obo` on a
tool (`mode_unsupported`; obo runs on a Gateway target).

## Console System Agents API — managed presets

System presets (see architecture → *System presets*) are installed,
repaired and removed only here. Reads never touch AWS; the install is an explicit,
billable operator action that runs the normal deploy pipeline.

| Method | Path | Role | Result |
|---|---|---|---|
| `GET` | `/api/system-agents` | member | `{workspace_id, presets[{key, name, label, description, method, update_available, status, requirements[{code, message}], name_collision, agent_id, agent_status, error, last_deploy_failed, job_id, deployment_id, deployment_status, version, release, release_error, installed_release, catalog_version{installed, current}, snapshot_behind, last_job, model_id, default_changed, operation, can_install, can_repair, can_uninstall, updated_at}]}` — `method` is `zip_runtime` for every preset; `status ∈ configuration_required | not_installed | deploying | uninstalling | active | failed`; `model_id` is the model the installed spec names — the `agent_default` model role as it stood at the last install / repair (`null` when not installed) — and `default_changed` is true for an installed preset whose model is not what the role resolves to now; `catalog_version.installed` is the pinned model-catalog version of the newest **non-failed** deployment (`null` before one; a failed re-publish's pin is ignored) and `snapshot_behind` is true when that pin is older than the ledger's catalog stamp — the same verdict as the model-providers `preset_snapshot_behind` banner; `update_available` is true when the installed release was cut from another template version than this build's; `operation` is `{kind: uninstall, job_id, job_status, attempt, error, retryable} | null` while a teardown job owns the row; requirement codes `bootstrap_not_ready | missing_artifacts_bucket | missing_execution_role | per_agent_roles_disabled`; ledger-only |
| `POST` | `/api/system-agents/{key}/install` | admin | required JSON body `{force?}` (`{}` = install, or repair; any other member → `422` before any row, job or AWS call — nothing about a preset's spec is reachable from a request) → `202 {agent, job_id, deployment_id, created, changed, preset}` when a job is in flight (a repair of a deploying preset returns its existing job, `changed: false`; a racing first install returns the winner's job; a repair is decided against the row with a version-conditioned claim, decided again on a changed row and `409 system_agent.conflict` after three attempts), `200` with the last job's id when the active preset already matches — an active preset whose `snapshot_behind` is true never "already matches": `{}` re-publishes it like `force` (`202`, job payload `repair_reason: "catalog snapshot behind v<installed> < v<current>"`); likewise a preset whose `default_changed` is true: `{}` re-resolves `model_id` from the `agent_default` role and re-publishes (`202`, `repair_reason: "model default changed <old> -> <new>"`); `force: true` re-publishes when nothing the server compares has changed (the retry after a failed deploy). `422 system_agent.not_publishable {errors, preset}` when the spec the catalogue derives is not valid as it stands — the `agent_default` role has no model — with nothing written |
| `DELETE` | `/api/system-agents/{key}` | admin | `202 {agent, job_id, operation: uninstall, attempt, started, preset}` — claims the row (`uninstalling`, optimistic CAS) and queues the teardown job in one commit; simultaneous requests share one job (`started: false` for the loser); the row keeps its identity until the exclusive (per-agent advisory lock, single host), fenced worker has verified the Runtime and the dedicated role are gone (per-step `progress` — `runtime`, `role` — with exact resource ids on the job, carried into the next attempt only when verified); a failed teardown gets attempt N+1; `409 agent.deploy_in_progress` while a deploy runs. `409 agent.in_use {canaries}` while a Runtime canary whose status is not terminal still names the preset as an arm (the create route refuses presets as arms, so only a canary row that names a preset all the same reaches this) — settle the canary, then uninstall |

`GET /api/system-agents` additionally reports `release` (this build's release of the
preset, `{version, digest, tag}`, or `null`) and `release_error` (why
`release` is `null` — this build cannot read the preset's template; `null` when it can),
`installed_release` (the tag the stored spec pins) and `version` (the live Runtime version).
`POST /api/system-agents/{key}/install` on such a build answers `409
system_agent.bundle_invalid {preset_key, version, reason}` with the same message, before any
row, job or AWS call — never a 500.

`GET /api/system-agents[].last_job` additionally carries `trigger` (`auto` = the host's
auto-repair sweep, `null` = a card / API action) and `repair_reason`: the host
re-publishes every installed, active preset that `_repair` finds stale in EVERY workspace by
itself — 60 s after startup and, debounced, 180 s after the last catalog-shaping or model-role
registry write, claimed and deployed one at a time, a preset whose last re-publish failed
left to the administrator (`system_presets_auto_repair`, model-registry.md §9); the presets
panel renders a `deploying` card whose running job has `trigger: auto` as 自动修复中 /
AUTO-REPAIRING.

Registry records (`GET /api/registry/records[/{id}]`, search, action / update / reimport
responses) carry no `system` member: no record is platform-protected by a preset.
An ordinary Skill register / import under the platform
sample skill's name (`expense-report-writer`) answers `409 registry.sample_name_reserved` for
every caller (the defaults sync registers it), and a same-name record created between the name
check and the claim answers `409 registry.name_exists` with nothing uploaded — the record is
claimed before any file is uploaded. A skill's files lie under a prefix of their own per
content write (`skills/_v/<id>/<name>/`, the record definition's `path`): register, import,
edit and re-import each write a new version and never into one that exists. Every record
also carries its creator — `created_by` (`users.id`; `null` for gateway imports,
`sync-defaults` and the config admin; the A2A record a deploy registers carries
its agent's creator) + `created_by_name` —
stamped on `POST /api/registry/records` / `POST …/skills/import`; `PUT`, `POST …/reimport` and
`DELETE` are creator-or-admin (`403 registry.forbidden {created_by, created_by_name, record_id,
action}`, a `null` creator is an administrator's), reads stay open to every member
(users-and-ownership.md §8). `POST /api/registry/records/{id}/action` (`{action: submit |
approve | publish | reject | disable}`): any member who can see the record may `submit` it;
`approve`, `publish`, `reject` and `disable` are an administrator's decision — a member answers
`403 registry.approval_admin_only {action}` before the visibility check and any backend call
(a hidden, a visible and a missing record answer alike), so the status never moves. The body
carries `version` — the record version the caller read (the console sends the one its page
shows): a record whose content was written since answers `409 registry.record_changed
{record_id, expected_version, record_version}` and is not moved, so a decision is on the
content that was read; a content write that lands while the decision is being written
answers the same. `version` is required to `approve` / `publish` a skill record (`400
registry.version_required {action, record_id}`) and optional otherwise. A content write
(`PUT` with `url` / `skill_md` / `staging_id`, `POST …/reimport`) is conditional on the
record it read: one that another write overtook answers `409 registry.record_changed` and
writes nothing.
Platform-owned records (shared-gateway
targets, `sync-defaults`, the sample skill) are approved by the `system` actor inside
those paths. A platform target
record is one whose server URL is the workspace's gateway **and** that no account created;
the `system` reconcile never adopts a member-authored record, which an import reports as
`registry.name_held`. The same provenance holds for the sample skill: only a
creator-less record is the platform's. `POST /api/registry/records` and `PUT …/{id}` refuse an MCP
`url` equal to the workspace's platform gateway URL (scheme/host case, trailing slash and
query ignored) with `422 registry.platform_gateway_url_reserved` for every caller — those
records come from the import path only.
Error codes: `system_agent.unknown` (404), `system_agent.workspace_not_ready` (409,
`detail.requirements[{code, message}]`), `system_agent.name_collision` (409, an
ordinary agent holds the reserved name — never adopted), `system_agent.not_installed`
(404 on uninstall of an absent preset), `system_agent.uninstalling` (409 on install
or repair while a teardown job owns the row or its last attempt failed —
`detail.job_id/job_status/error`), `system_agent.bundle_invalid` (409),
`system_agent.not_publishable` (422), `system_agent.conflict` (409),
`agent.deploy_in_progress` (409 on uninstall while deploying). On the ordinary agent routes a preset answers
`agent.system_managed` (403, `detail.action ∈ redeploy | delete | convert |
canary | promote | …`, `detail.maintenance_route`) before any AWS call;
the runtime-canary action routes answer the same for rows referencing a preset; `DELETE /api/knowledge-bases/{kb_id}` answers `kb.attached_to_system_agent`
(409, `detail.agents`) when a preset's stored spec mounts the KB, with or without `force`
(no preset this build defines mounts one);
and `POST /api/agents` with a reserved name answers `agent.name_reserved` (422, 
`detail {name, reserved_for}` — the preset's name, its base name and every `<base>-<suffix>`, e.g.
`launchpad-eval-worker`, `docs/cn/interfaces/agents.md` §3).
**Creation-time validation.** `POST /api/agents`, every re-publish
(`POST /api/agents/{id}/redeploy`, the recommendation accept)
validate the spec against its method's declared domain — what the method's generate stage can
render (`deployer.pipeline.MethodCapabilities`, published as `GET /api/capabilities.methods`)
— **before any agent row, job or AWS call**: `422 agent.method_unsupported {method, field,
value, supported}` for a builtin (`field: tools.builtin`), a tool type rendered by no channel
of the method (`tools.type` — e.g. an unauthenticated `mcp` on `zip_runtime`), an acting mode
(`tools.auth.mode`), a native tool, a protocol, memory, a knowledge base, a byoc artifact
kind or a container image outside the workspace account / region (`byoc.image_uri`); `409
workspace.resource_missing {resource, how_to_fix}` when the workspace lacks a resource the
deploy needs from its first stage (`artifacts_bucket`; `gateway_id` for a Gateway tool).
`422 agent.reference_missing {field, value, kind, how_to_fix}` when the spec names a row this
workspace does not have (`knowledge_bases[].kb_id` → `kind: knowledge_base` — a
bogus id would deploy ACTIVE and fail at the first search; a KB hidden by isolation still
answers 404 `kb.not_found` first). The same answer with `kind: skill` for a `skills[]` path
that is not in this workspace's artifacts bucket, and for a Registry skill's path no
skill record of this workspace stands behind. **An agent attaches only APPROVED Registry
skills**: a record's path whose record is in any other state — DRAFT,
PENDING_APPROVAL, REJECTED, DEPRECATED — is `422 agent.skill_not_approved {field: skills,
value, kind: skill, skill, status, record_id, decided_by: administrator, how_to_fix}`, for
an administrator like for a member, with nothing written and no job. The whole list is
judged at every publish (this route, the re-publish, accepting or revising a recommendation,
`POST /api/runtime-canaries`), so a skill that left APPROVED after it was attached is
refused at the agent's next publish; the deployed agent is not touched. **The stored spec
is pinned to the approved content**: a Registry skill's entry is replaced by the `path` the
approved record names at that publish — whatever version the request wrote — and a
version's files are never written again, so what a deployed agent reads of a skill changes
only at its next publish, to the version approved then. The response's `agent.spec.skills`
shows the pinned paths. A bundle attached
without a record (`agent-skills/<id>/<name>/`) has no review and is not judged
(`cn/interfaces/registry-backend.md`, "What an agent may attach"). A skill path has one of
three shapes —
`s3://<artifacts bucket>/skills/_v/<16 hex>/<name>/` (a Registry skill record's `path`: one
version of its files), `s3://<artifacts bucket>/skills/<name>/` (the `path` of a record
that names the unversioned prefix) or
`s3://<artifacts bucket>/agent-skills/<id>/<name>/` (the `path` returned by
`POST /api/agent-skills/import`); any other string — a wildcard, another prefix, a bare
bucket — is a schema 422. Each `requirements[]` entry is ONE pinned requirement on one
line, `name==version` (extras and an environment marker allowed) and nothing else: a
line break, an option (`-r`, `--index-url`), a `$`, a backslash, a comment or a direct
reference (`name @ <url>` — a wheel URL, a VCS reference, a path: the platform installs
from its own package index only) is a schema 422.
`422 agent.gateway_tool_unbound {field: tools.gateway, name, reason: absent|malformed|foreign, value, workspace_gateway_id, how_to_fix}` when a Gateway tool is not bound to THIS workspace's Gateway: `config.gateway_id` must equal `resources.gateway_id`; a record-only ref (`config.record_id`, no id) is resolved against the workspace's MCP registry record and the stored spec is normalised with the id. `agent.reference_missing` has two more kinds: `kind: gateway_record` (`tools.gateway.record_id` is not an MCP record of this workspace) and `kind: a2a_peer` (`tools.a2a` — `config.record_id` must be an APPROVED A2A record of this workspace owned by an ACTIVE `protocol: a2a` agent, and `config.runtime_arn` exactly that agent's Runtime ARN in this account and partition; otherwise the consumer role would be granted `InvokeAgentRuntime` on an arbitrary runtime).
`agent.builtin_unsupported` is kept as an alias on the wire:
a `tools.builtin` refusal carries it as `detail.legacy_code`. A `__LAUNCHPAD_` substring in any
member-supplied text the templates embed (prompt, descriptions, names) is a schema 422 naming
the field; a `container_source` artifact needs the workspace `codebuild_project` (409
`workspace.resource_missing`, like `gateway_id`). Both builtins (`code-interpreter`, `browser`) render on the Harness;
the authoritative list per method is `GET /api/capabilities.methods[m].builtin_tools`
(mirrored as the `methods` field of each `GET /api/tools` builtin row). Contract:
`docs/cn/interfaces/testing.md` §6.
Every agent projection carries `system: {managed, key, label, version,
protected_actions} | null` (`version` = the template version the stored spec pins). `AgentSpec.allowed_tools` (harness only) accepts 1–64
character entries matching `*|@?name(/tool)?`.
`AgentSpec.native_tools` is a unique list drawn from `shell` and `file_operations`,
defaults to `[]`, and is only supported for Harness. `allowed_tools: null` derives
runtime selectors from the resolved attachments, Skills and native selections;
deployment always sends `allowedTools`, including `[]` for an empty selection.
Explicit patterns remain expert overrides with the existing mounted-KB support.
The console shows preserved overrides and requires an explicit switch back to
selection-derived access before native checkboxes take effect. Presets retain
their server-owned overrides.

## Console Evaluation-plan Wizard API — `/api/eval/plan-sources`

"Generate an evaluation plan" (evaluation centre, second entry; a direct entrance on an
Agent's page): pick an Agent → a model drafts test scenarios and evaluator suggestions →
the platform turns them into a plan → the person edits and confirms it → one click
creates the dataset and the evaluators. A **source** is one generation for one Agent; its
reviewed plan revisions and the operation that creates their assets hang off it.

**Who.** Every write asks for `eval.run`; the reads ask for what every evaluation read
asks for (`eval.run` or `agents.deploy`) — 403 `auth.permission_required` otherwise. A
source belongs to the person who started it: that person and administrators read and
work on it; everybody else gets `404 eval_plan.source_not_found`, in `shared` and
`isolated` workspaces alike (the draft may quote the creator's own conversations). What
is created from the plan — the dataset, the evaluators — is an ordinary workspace
resource under the ordinary visibility rule; the person acknowledges that before the
click. The Agent must be one the caller can see (`404 agent.not_found`), never a platform
preset (`422 eval_plan.system_agent`); a seed conversation must be the caller's own
conversation with that Agent (an administrator: anyone's) — `404
eval_plan.seed_session_not_found`. Every route is workspace-scoped.

**The generation** is a background task of the hub: `collect` (the Agent's stored spec, a
snapshot of its runtime tool names, the seed conversations' text — ledger reads, held
again to what the creator's account may read at that moment; one that is not the
creator's any more is left out with a note, a creator whose account is no longer
active fails the generation with `eval_plan.creator_inactive`) →
`generate` (one call on the `agent_default` model role through the hub's single chat-model
constructor, for the caller's principal) → `validate` (the answer must pass the source
contract and the checks the drafted plan would meet; a refused answer is sent back once
with its errors) → `draft` (the platform's first plan revision). One generation per person
and workspace at a time (`409 eval_plan.generation_in_progress`). A restart fails an
unfinished generation with the reason; nothing was created, the person starts it again.
Every generated scenario is drafted `review_required` — the plan cannot be created until
each is confirmed, rewritten or blocked — and an expected answer may stay empty.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/eval/plan-sources?agent_id=&limit=&offset=` | `{sources[…], total}` — the caller's generations (an administrator: everyone's), newest first, each with `plans` / `operations` counts |
| `POST` | `/api/eval/plan-sources` | body `{agent_id, should_do?, must_not?, language?: zh\|en, session_ids?[≤5]}` (the two statements ≤ 2000 characters each; unknown members are 422) → `202 {source}` (`queued`) |
| `GET` | `/api/eval/plan-sources/{id}` | `{source}` — where the task is, why it failed, what it produced |
| `POST` | `/api/eval/plan-sources/{id}/generate` | start a **failed** generation again on the same row → `202 {source}`; `409 eval_plan.generation_not_failed` otherwise |
| `DELETE` | `/api/eval/plan-sources/{id}` | discard a generation and its plan drafts → `{ok: true}`; `409 eval_plan.generation_in_progress` while it runs, `409 eval_plan.source_in_use` once an operation that is not `cleaned` exists |
| `GET` | `/api/eval/plan-sources/{id}/plan` | `{source, golden_tests[…], plans[…], operations[…], disclosure}` — ledger only |
| `POST` | `…/plan/prepare` | a fresh platform draft from the source (the current draft's edits are not carried over) → `201 {plan, …}`; `409 eval_plan.source_not_ready` while the generation has not finished |
| `PUT` | `…/plan` | body `{content}` (the plan contract; `content.source_revision` names the source revision) → `{plan, …}` — a **new** revision, `draft` or `invalid` with `validation_errors` (never corrected); `413 eval_plan.evaluation_plan_too_large` above 160 000 bytes |
| `POST` | `…/plan/materialize` | body `{plan_revision, plan_hash, acknowledge_disclosure: true}` → `202 {operation, started: true}` when this call atomically claimed the plan (still draft, this hash, newest revision; worker launched), `200 … started: false` for a repeated / concurrent request (same operation). `422 eval_plan.disclosure_required`, `409 eval_plan.evaluation_plan_stale`, `409 eval_plan.evaluation_plan_not_approvable` (invalid / superseded), `409 eval_plan.evaluation_plan_invalid`, `409 eval_plan.workspace_not_ready`, `409 eval_plan.evaluation_plan_name_taken`, `422 model.not_allowed` / `models.model_not_visible` (a judge model); the caller and the workspace identity are re-resolved from the database inside the claim and pinned on the operation |
| `GET` | `…/plan/operations/{operation_id}` | `{operation}` — ledger only, no AWS call |
| `POST` | `…/plan/operations/{operation_id}/retry` | `{operation, started}` — resumes the persisted intents of a `partial` / `failed` operation; `409 eval_plan.evaluation_assets_exhausted` after 5 attempts, `409 eval_plan.evaluation_assets_running` while a worker is live |
| `DELETE` | `…/plan/operations/{operation_id}/assets` | `{operation}` — deletes exactly the owned artifacts whose identity still matches (evaluator rows first; a code evaluator's function / log group / role once no owned evaluator of their chain remains); the dataset stays; `409 eval_plan.evaluation_assets_running`, `409 eval_plan.evaluation_assets_stopped` when the creator's authorization or the workspace identity changed |

A write body above 512 000 bytes is refused while it is received (`413
eval_plan.request_too_large`).

A source is `{id, agent_id, agent_name, agent_method, created_by, created_by_name,
requirements{should_do, must_not, language}, seed_sessions[{session_id, turns}] (ids and
counts only — never the conversations' text), revision (the ordinal of this generation for
the Agent), content_hash | null, status: queued|generating|ready|failed, stage:
collect|generate|validate|draft, stages[], attempts, max_attempts (2), model_id, error,
error_code (`eval_plan.generation_invalid` | `…generation_interrupted` | `…agent_gone` |
`…generation_error` | a model refusal code), error_details[{code, params, message}] (what
did not pass), notes[] (what the platform repaired in the answer by itself: a tool name
the Agent does not have, an evaluator outside the offered list), summary, golden_tests
(count), evaluator_recommendations (count), tool_catalog{open, names, patterns} | null,
created_at, updated_at}`.

A plan is `{id, source_id, source_revision, source_content_hash, revision, origin:
platform|member, status: draft|invalid|approved|superseded, content, content_hash,
validation_errors[], validation_error_details[], note_details{evaluators, recommendations,
scenarios}, summary{scenarios, blocked_golden_tests, evaluators_by_kind, cloud_evaluators,
lambda_functions, iam_roles, role_grants, unresolved_recommendations} | null, created_by,
created_at, operation_id}`. An operation is `{id, source_id, plan_id, plan_revision,
plan_hash, source_revision, approved_by, account_id, region, pinned{…}, status:
queued|running|succeeded|partial|failed|cleaning|cleaned, attempts, max_attempts,
dataset_id, error, resources[{kind: dataset|lambda_role|log_group|lambda_function|
evaluator|existing, key, plan_key?, code_group?, name, status, definition?, error, digest?,
rules_digest?, reference_dependent?, owned?, recovered?, attempts, result, cleanup?,
link?}], created_at, updated_at, running, requires_new_plan (always false)}`.

The AWS account is an administrator's to read: for the plan's owner an operation
carries `account_id: null`, `pinned: {}`, and every ARN in `resources[].result`,
`resources[].error` and `error` cut down to the resource's name (`function:<name>:<version>`,
`role/<name>`; `evaluation/cloud_names.py`). `GET /api/eval/evaluators/{id}` follows the same
rule for a code evaluator's `lambda_arn`: the ARN for whoever may edit the evaluator (its
creator, an administrator), the function's name for everybody else. A generated test
(`golden_tests[]`) may carry `earlier_messages[]` — what the user said before `input` in the
same conversation; the platform draft makes them the earlier turns of ONE scenario.

> **Substrate.** Evaluators become `eval_evaluators` rows, the dataset a
> ledger row bound to the Agent, and a **code** evaluator's Lambda (`launchpad-evalfn-*`,
> own role + log group + one published version, the reviewed static handler) is built only
> when `Settings.eval_code_evaluators_enabled` is on — otherwise the code chain and the
> code evaluator are recorded `skipped` and the operation still succeeds. Each code
> evaluator has its own single-rule package and resource chain (`code_group`).

## Console Registry API — live agent card

`GET /api/registry/records/{record_id}/live-agent-card` is the LIVE CARD read in
the Registry drawer's AGENT CARD block: the A2A card the runtime behind the record
serves *right now*, next to the card the record stored at deploy time. It is an
on-demand data-plane call (`GetAgentCard`), made only when the operator asks —
never on drawer open — and nothing is persisted.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/registry/records/{record_id}/live-agent-card` | `{agent_id, runtime_arn, status_code, card, diff}` — `card` is the JSON document the runtime serves (`GetAgentCard.agentCard`, what an A2A client reads at `/.well-known/agent-card.json`), `status_code` is `GetAgentCard.statusCode`; `diff` = `{identical, fields[{field, record, live}], skills_only_in_live[], skills_only_in_record[]}` comparing `name`/`url`/`version`/`protocolVersion` and the skill id sets against the record's `descriptors.a2a.agentCard.inlineContent` (description, capabilities and the platform `metadata` block are not compared). The route resolves record → ledger agent (`Agent.registry_record_id`, same workspace, not deleted) → `Agent.arn` server-side; the browser never supplies an ARN. No `runtimeSessionId` is sent; the session AWS opens to serve the card is ended with `StopRuntimeSession` fail-soft (a stop failure is logged, the card is still returned) |

Error codes, all decided on the ledger before AWS is called:
`registry.record_not_deployed` (404, no Launchpad agent owns the record),
`registry.record_not_a2a` (409, the agent's `spec.protocol` is not `a2a`),
`registry.agent_not_ready` (409, the agent is not `active` or has no runtime ARN
yet). A data-plane `ClientError` maps to the standard 4xx envelope (`aws.not_found`,
`aws.access_denied`, `aws.throttled`, …); a runtime-side failure with no mapping
(`RuntimeClientError`) is `registry.live_card_failed` (502) with
`detail.aws_error_code` — never a bare 500. The call is covered by the console role's
`bedrock-agentcore:*`.

## Console Registry API — consumer view

The Registry page shows the same registry from two sides. The **publisher list**
(`GET /api/registry/records`) is what the operator manages: every record of the
workspace in every state. The **consumer view** (`?view=discoverable`) is what a
consumer or agent is offered: the records whose status is `APPROVED`. Both are read
from the ledger, where this build keeps the registry's records. Records in the first
list but not in the second are the ones approval has not exposed; the console chips
them NOT DISCOVERABLE once both lists are known. Read-only; nothing is persisted.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/registry/records/counts` | `{pending, approved, draft, rejected, deprecated, total}` — per-status counts of the publisher list: the Registry page's status tabs and the sidebar's pending-approval badge on 注册中心 / Registry (administrators only, hidden at 0, re-read on a route change and after an approve / reject / submit / delete — no polling). MEMBER, workspace-scoped, the same visibility as `GET /api/registry/records`: under isolation a member's counts leave out the A2A record of an agent hidden from them. One `list_records` read counted server-side (no per-record projection, no payload); `total` also counts any status outside the five buckets |
| `GET` | `/api/registry/records/search?q=` | `{records[…, match, score], mode, reason, keyword_count, semantic_count}` — search over every record the caller may see, of every type and status (`services/registry_search.py`). The records that contain the words come first (`match: "keyword"`, the local registry's FTS5 / `LIKE` search); then, while an embedding model is registered, at most 10 other records nearest in meaning (`match: "semantic"`, `score` = cosine similarity of the query and the record's name, description and descriptor text, highest first — no threshold). `mode` is the search that answered: `semantic`, or `keyword` with `reason` `no_embedding_model` (nothing registered) or `embedding_unavailable` (the endpoint failed; its text is logged, not returned). Record vectors are kept in the process, embedded again when a record's text changes. |
| `GET` | `/api/registry/records/discoverable?type=` | `{records[{record_id, name, display_name, description, type, descriptor_types[], status, status_reason, version, created_at, updated_at}], count}` — the workspace's records whose status is `APPROVED`, ordered by name, in one ledger query (`LocalRegistryBackend.list_discoverable_records`); under isolation a member's list leaves out the A2A record of an agent hidden from them; `type` (optional) narrows to one record type and accepts the platform (`A2A`/`MCP`/`AGENT_SKILLS`) or GA (`agent`/`mcp`/`skill`) name; `type` in the rows is always the platform name. Summaries never carry `descriptors` — read `GET /api/registry/records/{record_id}` for the payload. `count` = number of rows |

Error codes: `registry.bad_type` (422, unknown `type`), `feature.unavailable` (503,
no registry backend is registered). Route policy: MEMBER, like the other registry
reads.

**Deleting a skill record removes its files.** `DELETE
/api/registry/records/{record_id}` on an AGENT_SKILLS record deletes the row and then the current
objects under the prefix it names (its `path`: the version its last content write uploaded)
in the artifacts bucket — unless another record or a
live agent's `spec.skills` still references the prefix, in which case the files stay and
`objects.kept_for` names the holders. The sweep is best-effort (`objects: {objects_deleted, prefix, kept_for?, error?}`); on a
versioned bucket noncurrent versions follow the bucket's lifecycle rules. A refused object is an
S3 failure too: the sweep deletes through the one reporting deleter
(`services/s3_sweep.py` — `DeleteObjects` in batches, its `Errors[]` read), so a raised
`DeleteObjects` or a key S3 refused inside a 200 answers `objects_deleted: false` with a redacted
`error` (`ClientError: AccessDenied (DeleteObjects)` / `1 of 1 objects refused (AccessDenied)` —
type, code, operation, never an S3 message); `objects_deleted: true` means every listed object is
gone.

## Console Registry API — Import Gateway targets

Registry → **Import Gateway targets** opens a dialog over these two
routes: pick an onboarded Gateway (the Governance inventory, platform gateway first),
tick targets (all by default), import, read one result per target. The platform
gateway keeps the `sync-defaults` semantics (live `tools/list`, APPROVED by `system`,
stuck DRAFT/PENDING records reconciled) — **for an administrator's request**; a member's import of the platform gateway creates new records and
only submits them (PENDING_APPROVAL, decided later by an administrator) and reconciles
nothing; the response's `auto_approved` says which. Any other Gateway is a member import (created +
submitted, PENDING_APPROVAL, an administrator approves). Details in
[docs/cn/interfaces/registry-backend.md](cn/interfaces/registry-backend.md#import-gateway-targets--selective-gateway--mcp-record-import).

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/registry/import-gateway/preview` | `{gateways[{gateway_id, name, gateway_arn, gateway_url, auth, auth_warning, platform, live_error, will_approve, member_submissions_to_approve, targets[{target_id, target, target_status, tools, tool_source, record_id, status, imported, held, held_by, endpoint, endpoint_kind, origin, will_approve}]}]}` — read-only; `auth` ∈ `aws_iam \| none \| oauth \| unmapped`, `auth_warning` set when the authorizer has no Launchpad-managed credential; `tool_source` ∈ `live \| schema \| none`; `record_id`/`status` = the record already holding the target's name, `imported` when it is this gateway's, `held` when another server owns the name (the import refuses it); `held_by` names that holder when `held`, else `null` — `{record_id, name, status, origin, gateway_id?, gateway_name?}`, `origin: gateway` when the holder's server URL is a gateway of this same inventory (its id + name, no extra AWS call), `member` for an external MCP server a member registered. `endpoint` is what the target points at, read from the inventory already listed with no extra AWS call. It is an MCP-server URL, a Lambda function ARN, an API Gateway `restApiId/stage`, or `null` for schema-only targets. `endpoint_kind` is the `targetConfiguration` member. `origin` applies to this gateway's own record: `member` when it waits in PENDING_APPROVAL because a member's sync / import only submitted it, `platform` otherwise, and `null` without such a record. `will_approve` is true when the caller's import approves that DRAFT / PENDING_APPROVAL record, which happens only for an administrator on the platform gateway. The gateway-level `will_approve` / `member_submissions_to_approve` count those rows across every target |
| `POST` | `/api/registry/import-gateway` | body `{gateway_id?, target_ids?, refresh?}` (`gateway_id` omitted = the platform gateway, `target_ids` omitted = every target) → `{gateway_id, gateway_name, gateway_arn, auth, platform, live_error, results[{name, target, target_id, gateway_id, record_id, created, reconciled, refreshed?, status, tool_source, auth_warning?, error?, error_code?, held_by?}]}` — one item per target: created / already imported (`created: false`) / reconciled / failed (`error`, `error_code: registry.name_held`, with the same `held_by` — here only the platform gateway and the requested one are known by URL, the platform gateway named by its id). Idempotent; never a duplicate or an overwrite. With `refresh: true` (an administrator's — a member's is 403 `registry.refresh_admin_only`) the import's own record whose tool list no longer matches its gateway is rewritten and re-settled as a new record of that gateway is (platform gateway: approved by `system`; any other: PENDING_APPROVAL), `refreshed` says whether; a REJECTED / DEPRECATED record (`registry.not_refreshable`) and a tool list that could not be read (`registry.refresh_unavailable`) are failure items, untouched. Records carry `descriptors.mcp.gateway = {gateway_id, gateway_arn, auth, runtime_tools[, auth_note]}` |
| `POST` | `/api/registry/sync-defaults` | `{results[{name, type, record_id, created, reconciled, status}], auto_approved}` — the whole-platform import (every target of the platform gateway + the sample skill). Only host bootstrap (`make bootstrap`, the workspace bootstrap job) and an administrator's call auto-approve — new target records APPROVED by `system`, stuck DRAFT/PENDING platform rows reconciled. A member's call creates new records and **submits** them for administrator approval (PENDING_APPROVAL) and reconciles nothing; `auto_approved: false`. The sample skill follows its own rule on every trigger: a new record is submitted for an administrator, and an APPROVED platform record whose bundle version moved is re-approved by `system`, because its files are the repo's own. A refreshed record still in review is re-submitted. A member-authored skill under the sample's name is never refreshed or approved; its result row carries `name_held: true` (skill rows also carry `updated`, `removed_duplicates`). A member can add targets to the platform gateway (Identity → gateway targets), so a member-run sync must not publish them. A later administrator sync / import or bootstrap promotes the platform rows a member's run left PENDING; the administrator can also approve or reject each one from the 待审批 tab first |

Error codes: `registry.gateway_target_not_found` (404, `detail.target_ids`, before any
write), `governance.gateway_not_found` (404), `gateway.not_bootstrapped` (503, no
platform gateway and no `gateway_id` given), `feature.unavailable` (503, no registry
backend).

## Console Governance API

These `/api` routes back the authenticated console. They are not part of the
public `/v1` agent invocation contract.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/tools` | Tool catalog → `{gateway_url, gateway_error, tools[]}`: the shared Gateway's live MCP tools (`source: gateway`, `target`) followed by the builtin rows (`source: builtin`: `code-interpreter`, `browser`), each builtin with `methods: string[]` — the deploy methods that render it (`["harness"]`; a method not listed answers `422 agent.builtin_unsupported` on create). `?refresh=true` bypasses the 60 s gateway cache |
| `GET` | `/api/governance/gateways` | `gateways`: the environment's MCP gateways (its own and the ones an administrator adopted; each `managed: true` with `origin: environment \| adopted`). `unmanaged_gateways`: the account's other MCP gateways — sent to an administrator only, empty for a member |
| `GET` | `/api/governance/gateways/{id}` | Targets (each with `kind: {protocol, variant}`), actions + `actions_uncovered_targets`, Registry, Engine, IAM, and attachability detail |
| `POST/DELETE` | `/api/governance/gateways/{id}/manage` | Administrator only: adopt a gateway of the account into the environment / release it (a ledger record — nothing is written on the gateway). The environment's own gateway cannot be released (409 `governance.gateway_platform`); one with a policy engine attached neither (409 `governance.gateway_in_use`) |
| `GET` / `PUT` / `DELETE` | `/api/governance/gateways/{id}/policy-engine` | The gateway's policy-engine attachment: read it (member), attach an engine with a gateway mode `LOG_ONLY` \| `ENFORCE` or change either (administrator), detach (administrator). Engines and their policies are under `/api/policy-engines`; contract: [policy-engines.md](cn/interfaces/policy-engines.md) |
| `GET` | `/api/governance/gateways/{id}/rate-limits` | `{rate_limits: [...]}` — every rate limit of one of the environment's gateways (all `nextToken` pages). Like every per-gateway route but the detail, a gateway the environment does not manage is 404 `governance.gateway_not_found`, to an administrator too |
| `POST` | `/api/governance/gateways/{id}/rate-limits` | Create a rate limit → `201` with the created record |
| `PUT` | `/api/governance/gateways/{id}/rate-limits/{rate_limit_id}` | Replace `entries` (+ optional `description`); `dimensionKeys` are immutable → `422` |
| `DELETE` | `/api/governance/gateways/{id}/rate-limits/{rate_limit_id}` | Delete → `{deleted: true, id, status}` |
| `POST` | `/api/governance/gateways/{id}/targets/{target_id}/synchronize` | `SynchronizeGatewayTargets` for one dynamic MCP-server target → `202` with the target projection (`status` = `SYNCHRONIZING`, same `kind` as the detail); a gateway the environment does not manage is `404 governance.gateway_not_found`; non-synchronizable target → `409 governance.target_not_synchronizable`, `detail.reason` ∈ `not_mcp_server`, `static_tool_schema`, `pending_auth`, `synchronizing`, `not_ready`; journaled as `target.synchronize` |

Every target in the gateway detail and in the synchronize response is the same
projection `{id, name, status, status_reasons, description, kind, listing_mode,
last_synchronized_at, synchronizable, not_synchronizable_reason}`. `kind` is
`{"protocol": "mcp" | "http" | "inference" | "unknown", "variant": <union key> |
null}` — the `TargetConfiguration` member AWS set (`mcp/lambda`, `mcp/mcpServer`,
`mcp/openApiSchema`, `http/passthrough`, `http/agentcoreRuntime`,
`inference/provider`, …); an empty configuration is `unknown`/`null` and an
unrecognized member is `protocol: <key>` / `variant: null`. The detail also carries
`actions_uncovered_targets: [name, …]` — the `http` / `inference` targets, which
have no tool schema and therefore never appear in `actions`.

The rate-limit routes are **synchronous**. A rate limit
is `{id, gateway_id, description, dimension_keys, entries, status, created_at,
updated_at}` with `status` ∈ `CREATING | ACTIVE | UPDATING | DELETING`. Create
takes:

```json
{
  "dimension_keys": ["targetName", "$.context.jwt.sub"],
  "entries": [
    {"dimensions": {"targetName": "orders-api", "$.context.jwt.sub": "*"},
     "requests": [{"rate": 10, "period": "second"}],
     "tokens": [{"rate": 5000, "period": "minute"}]},
    {"dimensions": {"targetName": "*", "$.context.jwt.sub": "*"},
     "requests": [{"rate": 60, "period": "minute"}]}
  ],
  "description": "per-target RPS with a default bucket"
}
```

Update takes `entries` (replace semantics) and optional `description`. Validation
runs before any AWS call and answers `422 governance.rate_limit_invalid` with
`detail.reason` ∈ `dimension_keys_count | dimension_key_unknown |
dimension_key_duplicate | entries_count | entry_dimensions_mismatch |
entry_dimension_empty | wildcard_not_trailing | entry_no_metric |
rate_config_count | rate_out_of_range | period_not_allowed |
description_too_long | dimension_keys_immutable`: 1–10 keys from `targetName`,
`toolName`, `qualifiedModelId`, `$.context.jwt.<claim>`,
`$.context.iam.principal`, `$.context.iam.sourceIdentity`; 1–1000 entries whose
`dimensions` carry exactly the parent keys; `*` only in trailing positions; at
least one metric per entry; `rate` 0–10 000 000; `requests` per
`second`/`minute`, `tokens` per `minute` only, `connections` per `second` only;
description ≤ 512 chars. A Gateway the environment does not manage answers `404
governance.gateway_not_found`; a duplicate dimension-key set or a busy Gateway
is AWS `ConflictException` → `409 aws.conflict`. Every mutation is journaled as
`rate_limit.create` / `rate_limit.update` / `rate_limit.delete` (`before` = prior
record or `{}`, `requested` = payload, `after` = AWS response, status
`succeeded`/`failed`).

## Console Knowledge Bases API

`/api/knowledge-bases/*` backs the Knowledge Bases page. A knowledge base is self-hosted:
documents in the artifacts bucket, chunks in an OpenSearch index of its own, embeddings
from the registered embedding model. The row is in the ledger, and no AWS knowledge-base
resource exists. See [architecture.md](architecture.md#knowledge-bases) and
`docs/cn/interfaces/knowledge-backend.md`.

Reading needs a session. Changing a knowledge base (edit, delete, upload, data sources,
full rebuild) is its creator's or an administrator's: `403 auth.forbidden` otherwise. A
knowledge base the caller may not see is `404 kb.not_found`.

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/knowledge-bases?status=` | `{items}`: every knowledge base of the workspace the caller may see, each `{kb_id, name, description, status, updated_at, data_source_count, attached_agents, created_by, created_by_name}`; `status` is an optional exact-match filter applied after the read (e.g. `ACTIVE`) |
| `POST` | `/api/knowledge-bases` | `202`. Body `{name, description?, source: {mode: "upload"\|"existing", bucket?, prefix?}}`. The row, the index and the first data source are made in the request, and the answer is the detail: `status` is `ACTIVE`, or `FAILED` with `failure_reasons` when the index could not be made. `409 kb.name_exists` for a name in use. An `existing` source must name the workspace's artifacts bucket and a prefix under `kb/<kb_id>/` (`422 kb.external_bucket_unsupported` / `kb.external_prefix_unsupported`) |
| `GET` | `/api/knowledge-bases/{kb_id}` | Detail: status, timestamps, `failure_reasons`, `attached_agents`, and each data source with bucket/prefix, status, its most recent ingestion jobs, `jobs_degraded` and `has_objects` (`true` when any object other than a `_text/` sidecar sits under the prefix, `false` when none does, `null` when the listing failed — the console's automatic first sync runs only on `true`) |
| `PATCH` | `/api/knowledge-bases/{kb_id}` | `{description}` (≤1000 chars) updates the description and answers the fresh detail |
| `DELETE` | `/api/knowledge-bases/{kb_id}?force=` | Deletes the KB row, then the index and the S3 prefix (best-effort, `cleanup` / `cleanup_job_id`). `409 kb.has_attached_agents` while agents mount it; `force=true` strips it from every mounted agent's spec first — in the shared router layer before any backend, hidden-by-visibility agents included, in one transaction: each stripped agent is marked `kb_stale` (`last_strip {kb_ids, at, by}` on its projection) because the deployed Runtime keeps its retrieval tool until the next re-publish, which clears the mark; a strip is not a publish (no spec snapshot — the agent's latest deploy job log records it); the response adds `stripped_agents: [{id, name}]`. **`force` is an administrator's override:** a member's `?force=true` is `403 auth.forbidden` whether or not anything mounts the KB (it would strip other members' agents' specs); a member's plain delete keeps the route policy (`409 kb.has_attached_agents` while mounted). A mounting agent whose deploy job is `queued` / `running` refuses the force as a whole with `409 agent.deploy_in_progress {kb_id, agents: [{id, name, job_id, stage, job_status}]}` and nothing is written (`docs/cn/interfaces/agents.md` §1). |
| `POST` | `/api/knowledge-bases/{kb_id}/files` | `multipart/form-data`, one or more parts named `files` (or `file`) → `{keys, job}`: the stored keys in the artifacts bucket under `kb/{kb_id}/`, and the ingestion sync the upload started once every put landed — `job` is `{job_id, status, coalesced, covers_upload}`; a job of that source still running is returned (`coalesced: true`) instead of a second one being enqueued, with `covers_upload: false` when it started before this upload (a sync started before this upload may not cover it; the next upload or a manual sync does); `job: null` when the files are stored but the sync could not start (sync by hand). Always 200 once the files are stored. A KB with no `upload`-mode data source (its last one removed, or all its sources `existing`) gets one created by the upload — a fresh `kb/{kb_id}/{ds_id}/` prefix record, the same thing `POST …/data-sources {mode: "upload"}` makes — and the response then carries `data_source: {ds_id, name, mode, bucket, prefix, status, created_at}` (absent otherwise; `keys` are under that prefix; two concurrent first uploads create one source) |
| `POST` | `/api/knowledge-bases/{kb_id}/data-sources` | Body `{mode, bucket?, prefix?}`. The answer is the data source plus `created`; mode `upload` is idempotent per KB — a KB that already has an `upload`-mode source answers **200** with that source and `created: false`, a new one **201** with `created: true` (concurrent calls create one source); mode `existing` always appends and answers 201 `created: true` |
| `DELETE` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}` | `{ds_id, deleted, cleanup, cleanup_warnings, cleanup_job_id}`. The source's index entries and, for an `upload` source, its S3 prefix are removed best-effort; what could not be removed at once goes to a cleanup job. Removing the knowledge base's last `upload`-mode source is allowed; the next upload creates a fresh one |
| `POST` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}/sync` | Optional JSON body `{full: bool}` (default `false`; unknown fields → 422). Seeds a `STARTING` ingestion job and enqueues the prefix for the extractor → `{job_id, status}`. The default sync is incremental: documents unchanged since their last indexing (same S3 ETag + size) are skipped; `{"full": true}` forces a full rebuild, re-chunking and re-embedding every document (the console's FULL REBUILD). The incremental sync is every viewer's; the full rebuild is the creator's or an administrator's. A full rebuild while a non-stale job of the data source is running (or when that check timed out) → 409 `kb.sync_in_progress {job_id}` with nothing enqueued; the incremental sync has no such check. A finished job's `statistics` carry `numberOfDocumentsScanned` / `numberOfNewDocumentsIndexed` / `numberOfDocumentsUnchanged` / `numberOfDocumentsFailed` (+ `numberOfDocumentsDeleted` when > 0), plus `prefix_empty: true` when the listing held no original. A job PUT whose ack timed out is confirmed with one GET before the hub gives up (the sync still answers normally when the write was applied); if the queue hand-off fails after the job document exists, the job is `FAILED` with `failure_reasons: ["enqueue_failed: <exception class>"]` and the route answers 502 `kb.unavailable` |
| `GET` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}/ingestion-jobs` | The 50 most recent ingestion jobs, newest first, in the same projection. A job still `STARTING` with empty `statistics` 30 min after it started is presented and persisted as `FAILED` with `failure_reasons: ["never_dispatched: no worker picked the job up within 30 min"]` (the detail's job list applies the same rule) |
| `GET` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}/documents?page_size=&token=` | One page of the data source's documents (`page_size` 1–100, default 50) as `{documents, next_token, page_size}`; each document carries the KB-side `status`/`status_reason`/`indexed_at` plus S3-side `size_bytes`/`uploaded_at` joined by object key (absent when the backend cannot list the bucket) |
| `POST` | `/api/knowledge-bases/{kb_id}/query` | Retrieval playground. `{text, number_of_results?}` (1–100, default 8) runs one k-NN search with the registered embedding model and answers `{results}` of `{text, score, location_uri, metadata}`. `409 kb.not_active` unless the knowledge base is `ACTIVE` |

Error codes: `kb.not_found` (404), `kb.data_source_not_found` (404), `kb.name_exists` (409), `kb.has_attached_agents` (409, with the blocking names in
`detail.agents`), `kb.attached_to_system_agent` (409), `kb.not_active` (409),
`kb.sync_in_progress` (409), `kb.no_files` (400), `kb.too_many_files` (422),
`kb.upload_too_large` (413), `kb.external_bucket_unsupported` /
`kb.external_prefix_unsupported` (422), `kb.not_provisioned` (503: the workspace has no
memory substrate yet) and `kb.unavailable` (502: the index or the queue did not answer).
Any AWS `ClientError` goes through the global mapping above.

## Console Memory API

`/api/memory/*` backs the read-only Memory console over the shared
`launchpad_memory` singleton. Every console route but one is a read: no endpoint
writes events or triggers extraction, and the one record mutation is
`DELETE /api/memory/records/{record_id}?actor_id=` below. The other
mutating surface — the `/api/memory/resources*` routes below, which manage the memory
*resources* themselves — lives in a separate router (`routers/memory_resources.py`).
Record routes answer their own codes, not the AWS mapping: `404 memory.not_found` for an
unknown, another actor's or another store's record, `403 memory.record_forbidden` on the
delete (`docs/cn/interfaces/memory-backend.md` "Error codes").
See [architecture.md](architecture.md#memory).

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/memory/overview` | Resource config, long-term strategies, bounded actor count, sibling memories |
| `GET` | `/api/memory/actors` | Actors with the compound `<agent_id>__<human>` id decoded and the agent name resolved |
| `GET` | `/api/memory/sessions?actor_id=` | Sessions for one actor, joined to the ChatSession ledger when the console wrote them |
| `GET` | `/api/memory/events?actor_id=&session_id=` | Short-term events; each payload entry is `kind` `conversational` (role + full text), `json` (the JSON value serialized losslessly into `text` — `null`, `false`, `0` and `""` included) or `blob` (byte count only); unknown kinds are omitted. `session_id` may be the id the Chat page knows a conversation by: the conversation's own id and then its derived per-principal runtime sessions (`lpp-…`) are read in order, `next_token` then being `src:<index>:<token>` (`400 memory.invalid_page_token` for one that names no session of the read); another member's conversation, by either id, is `404 memory.actor_not_found` (`docs/cn/interfaces/memory-backend.md`) |
| `GET` | `/api/memory/namespaces?actor_id=` | Strategy namespace templates with `{actorId}` substituted; trailing `{sessionId}` segments collapse into an actor-level prefix (`prefix: true`), a placeholder elsewhere yields `resolvable: false` |
| `GET` | `/api/memory/records?actor_id=&strategy_id=` or `?namespace=` | Long-term records for the resolved namespace. Records superseded, soft-deleted or expired by the merge strategy are hidden unless `include_superseded=true`; every item carries `updated_at`, `confidence`, `superseded_by`, `superseded_at`, `supersedes[]`, `deleted_at`, `expired_at`, `last_op`, `active` |
| `POST` | `/api/memory/records/search` | Semantic retrieval (`{query, actor_id, strategy_id?, namespace?, top_k}`) over ACTIVE records; `score` = similarity × recency decay × confidence floor, `similarity` = raw cosine |
| `DELETE` | `/api/memory/records/{record_id}?actor_id=` | The page's read permission (`memory.manage` or `agents.deploy`). One long-term record; the backend confirms the record belongs to that actor and this workspace's store before deleting — an unknown id, another actor's or another store's record answers `404 memory.not_found` and nothing is removed. The handler decides whose record it is: an administrator deletes any, a member their own memory — an actor `<agent>__<their username>` (`decode_actor`), whoever created the agent: `403 memory.record_forbidden {actor_id, agent_id}` otherwise (an unscoped actor is admin-only); a hidden actor is the 404 first. `GET /api/memory/records` and `POST /api/memory/records/search` carry `can_delete` — whether the caller may delete records of the `actor_id` they asked with — so the console offers the action only where it works. Unlinks the record's merge-v2 history neighbours in the same operation. `200 {record_id, actor_id, namespace, strategy_id, deleted: true}` |
| `GET` | `/api/memory/extraction-jobs` | The extractor's job rows of the workspace's default store, newest first, filterable by `actor_id`/`session_id`/`strategy_id`/`status` (the status the extractor wrote on the row, `FAILED` for a failed one). **Not surfaced in the console** |

Memory resource management (`?view=resources`):

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/memory/resources` | The workspace's memory stores, the default store first, each with the live agents whose spec pins it and `managed` (see below). A store is a ledger row (`memory_stores`), not an AWS resource; the default store has no row until its first edit and is listed all the same |
| `POST` | `/api/memory/resources` | `perm:memory.manage`. Writes the store's ledger row (`{name, description?, event_expiry_days?, strategies?, namespace_keys?}`; id `<name>-<8 hex>`) → `201` with the detail projection, `status: "ACTIVE"`; the new id is registered as managed. `409 memory.name_exists` for a name the workspace already has, `422 memory.unknown_strategy` for a strategy outside the catalog, `503 memory.not_provisioned` before the memory bootstrap has run |
| `GET` | `/api/memory/resources/{memory_id}` | Detail projection: description, status, event expiry, strategies, namespace keys (`arn` and `execution_role_arn` are always `null`) |
| `POST` | `/api/memory/resources/{memory_id}/adopt` | **admin**. Registers a store the workspace's ledger holds as managed (the store is read first, and an unknown id is `404 memory.not_found`); idempotent; replies with the detail projection |
| `GET`/`POST`/`PUT` | `/api/memory/resources[/{memory_id}]` — `merge` | The detail carries `merge {recall_half_life_days 90, max_facts_per_actor 200, max_preferences_per_actor 100, long_term_ttl_days null, actor_summary_interval 1}` with defaults filled (at `actor_summary_interval` 1 the rolling actor summary is rewritten after every extraction; recall also reads the actor's recent per-session summaries directly, so a new conversation sees the previous one at once). `POST` and `PUT` accept a partial `merge` object; on `PUT`, `null` resets one knob. Unknown keys or out-of-bounds values (1–3650 / 10–10000 / 10–10000 / 7–3650 / 1–100) answer `422`. A `merge` patch alone satisfies the at-least-one-field rule |
| `PUT` | `/api/memory/resources/{memory_id}` | `perm:memory.manage`. Edits the store's row, limited to `{description?, event_expiry_days?}` and `merge` (above) — at least one required (422 otherwise), `description` 1–4096 chars (it can be replaced, not cleared), `event_expiry_days` 7–365 (422 outside). Only the given fields are written: strategies and namespace keys stay as they are, and the first edit of the default store writes its row. The reply is the detail projection of the row as written. Not blocked by referencing agents or the platform default; a managed id whose store row is gone → `404 memory.not_found` |
| `DELETE` | `/api/memory/resources/{memory_id}` | `perm:memory.manage`. Deletes the store's row (irreversible), then purges the store's S3 prefix and its records in the memory index; `409 memory.default_protected` for the workspace default, `409 memory.in_use` (with the agents) while a live agent's spec pins it; the managed registration is dropped. Reply `{id, deleted: true, cleanup: {s3, index: ok\|skipped}, cleanup_warnings: [...]}` — the row is gone once the call answers 200; the two storage purges are best-effort and a failed one is `skipped` with a redacted warning (type + status / error code + operation, never a body) |

**Ownership.** A store id is never trusted because a store answers for it. A
memory is *managed* only when it is the workspace's bootstrap memory or a
`managed_memories` ledger row names it (written by `POST` above or by an
administrator's adopt — never from a client payload). Every per-id route answers
`404 memory.not_managed` for any other id, before the store is read; the list
shows such a store to an administrator only, with `managed: false`. A spec's `memory.memory_id` must be
managed: `POST /api/agents` and re-publish refuse any other id with
`422 agent.memory_not_managed`, and the deploy job re-checks before any stage. The
check reads the ledger only and does not probe the memory's status. The Chat memory
rail answers
`409 agent.memory_not_managed` for a spec that pins an unmanaged id.

Every list route of the console API above accepts and returns `next_token` and
accepts `max_results` (1–100, `422` outside; without it a page is 100 actors, sessions or
events, 20 records or jobs). Nothing is capped silently. The resources list is not
paged and returns every store of the workspace. Namespace
resolution order on `/records` and `/records/search`: an explicit `namespace`
wins, otherwise it derives from `actor_id` (+ optional `strategy_id`).

Error codes: `memory.not_configured` (409, bootstrap has not run — except
`/overview`, which instead returns `{"configured": false, …}` so the page can
render a setup state), `memory.namespace_required` (400, no namespace could be
derived), `memory.unavailable` (502, the underlying AWS / OpenSearch call failed in a way
the console cannot translate; the `message` is the static `memory lookup failed` /
`memory operation failed` and `detail.error_type` names the exception type — never the
backend's own text, which for an OpenSearch 403 / 400 is the raw body).

## Console Chat API

`/api/chat/*` backs the Chat playground over the same invoke chain as `/v1`
(`app.services.invoke`). Sessions are AgentCore Runtime sessions: the id the
console sends as `runtimeSessionId` is the one the ledger tracks.

| Method | Path | Result |
|---|---|---|
| `POST` | `/api/chat/{agent_id}` | One turn as SSE (`meta` → `delta`/`tool`/`auth_required`/`policy_denied`/`error` → `done`); the turn runs server-side to its terminal event whatever happens to this connection — each frame carries `id: <seq>`, `meta` carries `turn`, closing the response only drops the subscriber, and `GET …/sessions/{session_id}/turns/{turn}/stream` reattaches; `409 chat.turn_in_progress {active_turn}` before the stream while the session's previous turn still runs (one turn per session). `{prompt?, attachments?, session_id?}`, a missing id starts a new session (a supplied one must be 33–100 characters of `[a-zA-Z0-9][a-zA-Z0-9-_]*` — `422 chat.session_id_invalid` otherwise, before the policy gate and any AWS call — and must name the caller's own session or, for an administrator, any: another member's idle session is `404 chat.session_not_found` in both visibility modes, so no turn is ever appended into it); message text or at least one attachment is required. The body accepts exactly these keys — an unknown one (`as_user`, `actor_id`, a typo) is `422 validation.invalid_request` with the key in `detail[].loc` (`extra_forbidden`), never silently dropped. A `session_id` whose session was ended (`…/stop`) is `409 chat.session_ended {session_id, ended_at}` before any runtime call — the marker stays; start a new session instead. `auth_required` `{provider, tool, scopes[], url, agent_id}` is an as_user (3LO) consent ask from a tool: `url` is the single-use authorization URL (the console links it only when it is `https:`), the `sessionUri` stays server-side, and the answer keeps streaming around it. History keeps the ask as a `role: "auth"` row (`text` = the Connection, `name` = the tool) **without** the URL, so a restored ask can only be retried; poll `GET /api/identity/grants/{connection}/status` to see when consent completes. `policy_denied` (Harness; payload under *Streaming invoke*) is kept as a `role: "policy"` row (`text` = the reason, `name` = the tool) and restored as the V2 Chat policy-deny card, which then links to the Governance landing page rather than a specific gateway. The generated runtimes also stream `tool_input {id, name, input}` (the call's arguments, ≤ 512 characters, whitespace-collapsed, cut with an explicit `… [+N chars]` marker — never parsed) and `tool_result {id, status, summary}` (≤ 256 characters; for the `browser` builtin `title: … | url: … | text: N chars` — the final URL, the title and the text length, never the page text; otherwise the first characters of the result; credential-shaped `name=value` / `name: value` pairs and bare `Bearer <value>` are reduced to `<name>=[redacted]` in both fields, and the native `shell` / `file_operations` tools stream `summary: ""` — `status` only) after the `tool` event they belong to (matched on `id`; by `name`, then the newest tool row, when a runtime streams no id). Neither closes the answer bubble; a hub or console that does not know them ignores them |
| `GET` | `/api/chat/{agent_id}/sessions` | Replayable sessions for the agent: `{session_id, actor_id, turns, last_at, ended_at, preview, source, live_turn}` — `ended_at` is set once the console explicitly ended the runtime session, `null` while it is live or merely idle; `source` is `console` or `public_api` (a session opened through `POST /v1/agents/{id}/invoke[-stream]` — such rows carry the caller's username as `actor_id`) |
| `GET` | `/api/chat/{agent_id}/history?session_id=` | The rendered thread items of one session, in replay order — the newest 500 of them: a longer conversation is answered with its latest rows and `omitted` (`0` when the thread fits) = how many earlier rows come before them, which the console says above the first row; `live_turn` is `{turn, seq, started_at, state: running\|finishing, author}` while a console turn still runs server-side, else `null` — the page reattaches to it on load. Own session or administrator, in both visibility modes: another member's session is `404 chat.session_not_found`; an id with no row yet is an empty thread. **`role: "tool"` rows only:** `tool_input` (≤ 512 chars), `tool_result_summary` (≤ 256 chars) and `tool_result_status` (`success` \| `error`) — each present only when the runtime streamed the matching frame (`chat_messages.tool_call`); a row whose runtime streamed no summaries carries none of the three. `stopped: true` on the `agent` row of a turn its sender stopped (what had streamed, or an empty row), and top-level `ended_at` — when the session was ended, else `null`: the console offers a new session instead of a message box for an ended one |
| `GET` | `/api/chat/{agent_id}/memory?session_id=` | **Chat Inspector → MEMORY rail**: the session's short-term events and long-term records from the registered memory backend, plus `actor_id` = the compound `<agent_id>__<session owner>` the console deep-links with. Own session or administrator, in both visibility modes: `404 chat.session_not_found`; `503 feature.unavailable` without a backend; `409 agent.memory_not_managed` for a foreign pinned memory |
| `GET` | `/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stream?from=<seq>` | Reattach to a console turn: replays the persisted events with `seq > from` (default 0), tails the turn while it runs, then its terminal `done`/`error`. `404 chat.session_not_found` for an unknown id, another agent's / workspace's session and — in both visibility modes — another member's session (resolved before any turn is looked at, so neither its existence nor its author leaks); `404 chat.turn_not_found`; `409 chat.turn_not_yours {author}` only on a session the caller may read when THAT turn was sent by a different account (an administrator's turn in a member's session, or the reverse — ownership is per turn; `meta.author` names the sender); `422 chat.invalid_seq` for a `from` that is not an integer in `0..2^63-1` and `422 validation.invalid_request` for a `turn` outside that range (an unbounded value would reach SQLite as a Python int and raise `OverflowError`). A turn made through `POST /v1/agents/{id}/invoke` on the same session (sync, no event log) counts as a session turn and reattaches as `200` with a single bare `event: done {"turn": n}` — no `meta`, no `delta` (the answer is in `…/history`). Contract: [docs/cn/interfaces/assistant-turns.md §8](cn/interfaces/assistant-turns.md) |
| `GET` | `/api/traces/{session_id}?lookback_hours=` | **Chat Inspector → TRACE rail**: this session's spans read through the same multi-group Logs Insights source as the Observability views (`services/traces.py`) → `{session_id, span_count, spans[{name, category: model\|tool\|memory\|policy\|runtime\|other, start_ms, duration_ms, trace_id}], log_groups[], log_group, lookback_hours, cloudwatch_url, log_group_url, unavailable_reason}`. `lookback_hours` 1–336, default 3. Spans are sorted by start, times relative to the earliest span. The id must be a chat session of the caller's workspace (any of its agents — the chat-history ownership rule), else 404 `chat.session_not_found` before any query; the id shape is the Observability session-id alphabet (422 otherwise). Fail-soft: a Logs Insights failure answers 200 with an empty rail and `unavailable_reason` (e.g. `observability.query_failed`). **Console links are partition-aware**: `cloudwatch_url` is a CloudWatch **Logs Insights** deep link on the workspace's console host (`cn-northwest-1.console.amazonaws.cn` in aws-cn, `<region>.console.aws.amazon.com` in aws) pre-filled with the rail's own query (`filter @message like "<session_id>" \| filter ispresent(name) or ispresent(spanName)`), the contributing log groups as its source (the shared `aws/spans` when none answered) and `lookback_hours` as a relative window; `log_group_url` opens the primary group (the one that contributed most spans) |
| `POST` | `/api/chat/{agent_id}/sessions/{session_id}/stop` | **END SESSION** — data-plane `StopRuntimeSession(agentRuntimeArn, runtimeSessionId)` → `{session_id, ended: true, already_ended, ended_at}`. `already_ended: true` when AWS answered `ResourceNotFoundException` (the session had already ended or idle-expired) — a success, not an error. The ledger row is kept (history stays replayable) and stamped `ended_at`; a later turn posted under the same id is refused (`409 chat.session_ended`) — the console's next prompt opens a new session. Only runtime-backed agents qualify (`zip_runtime`, `container`, discovered runtimes); a managed Harness — deployed or imported — has no session-stop operation and answers 409 `chat.session_stop_unsupported` with `detail.reason_code` (`harness`). A session of another agent or workspace — and another member's session in BOTH visibility modes (a member ends only the sessions they opened, an administrator any) — is 404 `chat.session_not_found`. A `RetryableConflictException` that outlives botocore's retries is 409 `aws.conflict` |
| `POST` | `/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop` | **STOP GENERATING** — end the turn that is being answered and keep the conversation. A console turn runs server-side whatever the browser does, so closing the stream stops nothing; its sender asks here. `200 {session_id, turn, stopping}`: `stopping: true` when a running turn was told, `false` when it had already ended (not an error). The turn then ends on every stream that follows it with `done {stopped: true}`: the response of the agent's runtime is closed (at once — the read is ended, not waited for), **the runtime session's environment is ended** (`StopRuntimeSession` on the conversation's runtime sessions, best effort — a closed response alone does not stop an agent: the AgentCore SDK runs an entrypoint to its end whoever reads), what had streamed is kept as the answer (`stopped: true` on its history row; an empty marked row when nothing had), the claim is released. The session is NOT ended: its next prompt starts a fresh runtime environment under the same id (what the agent kept only inside the old environment — files outside a session-storage mount, a BYOC runtime's in-process state — is gone, as after the 15-minute idle expiry). Only the turn's sender: `404 chat.session_not_found` / `404 chat.turn_not_found` / `409 chat.turn_not_yours` as on the reattach. A business user's write (`BUSINESS_USER_WRITES`). The agent is told about the stopped answer — the next `POST /api/chat/{agent_id}` of that conversation is sent to the runtime with a plain-text note in front of the person's message (the stopped question, what had streamed, the tools called by name; `docs/cn/interfaces/assistant-turns.md` §8.6). The note is not a transcript row: the request, the stream and the history carry what the person typed. The turn's end (`done {stopped: true}`, the claim released) is handed out BEFORE the environment is ended, so the next prompt can be sent at once; that next turn is accepted (`meta`) and held server-side until the ending has returned — about ten seconds — and ends with `error` `chat.previous_turn_stopping` (nothing sent to the runtime) when the ending has not returned after 120 s |

**Malformed and refusing runtime answers.** The
Runtime's answer is parsed by one normaliser for every entrance
(`services/agentcore/runtime._runtime_payload_events`). Two shapes are protocol errors, not
the assistant's reply, and end the turn on the terminal `error` event
(Chat; `detail` carries `error_type`) or the 502 `agent.runtime_error` envelope (the sync
entrances), never as text and never with a `done`: (1) an SSE `data:` line that is **not
JSON** — the AgentCore SDK serialises every frame with `json.dumps`, so a line that does not
parse is a connection dropped mid-frame (for example the agent template's own
error frame cut at 300 characters) or a runtime writing outside the protocol; `error_type:
MalformedFrame` (the cut text goes to the backend log), whether the line is the
whole response or follows healthy deltas (which are kept, assistant-turns.md §8.2); (2) a JSON body
carrying a **`code` plus a `state` or an `error` key** — a structured refusal such as the
evaluation worker's `{"state": "REJECTED", "code": "evaluation.kind_unsupported", "message":
…}` ack (a Runtime invoked with a payload it refuses) — `error_type: RuntimeRejected` (its
code, state and message go to the backend log); the free-form `message` key does not win. A plain
`text/plain` body, the devguide's `{"answer": …}` / BYOC `{"result": …}` bodies and the
SDK's JSON-string frames render as text.

Ending is explicit: NEW SESSION in the console only forgets the id locally, so the
runtime session it leaves behind idles out on its own. END SESSION is what to press
after a re-publish — AgentCore pins a live session to the version that first
served it, so validation of the new version needs a fresh session.

All invoke entrances accept optional
`attachments: [{name, media_type, data}]`, where `data` is standard base64.
`GET /api/agents` and `/v1/agents` expose each agent's `attachment_capability`,
including `images`, `text`, `pdf` (`native`/`text`/`unsupported`), accepted
extensions, limits and a reason code when native inputs are unavailable.

`images` follows the agent's model's `vision` capability and `pdf: native` its
`documents` capability, both from the model registry: a model that reads images
may still refuse a document input, so a PDF goes to it as extracted text until an
administrator marks the model for documents.

Limits are five files, 3 MiB per file and 10 MiB total decoded bytes; the request
body is capped at 15 MiB. PNG/JPEG/WebP/GIF, PDF and UTF-8 text/code formats are
validated by content before invocation. PDFs are limited to 50 pages. Combined
prompt and extracted text may not exceed 100,000 characters.

Harness accepts text files and explicitly labeled PDF text extraction. Images
and nonblank scanned/graphic-only PDF pages require a native-capable agent.
Generated Strands/Claude/converted HTTP runtimes need a compatible
published artifact and a fresh session; old entrypoints cannot silently discard
files. Native attachments are unavailable during an active canary.

The SSE `meta.attachments` and each history message's `attachments` contain
`{name, media_type, size, delivery}` metadata (`native`, `text`, or `pdf_text`).
Original file bytes are transient and are not stored in chat history. File
validation returns localized `chat.attachment_*` errors before SSE starts;
runtime acknowledgement/model failures use the stream error envelope.

## Console Tools API — builtin demos

`/api/demos/*` drives the two AgentCore builtin tools from the Tools page, under the hub's
own credentials (a cross-account workspace is refused up front: `409
workspace.cross_account_tool_unavailable`).

| Method | Path | Result |
|---|---|---|
| `POST` | `/api/demos/browser` | `{url, web_bot_auth?, browser_identifier?, profile_identifier?, save_profile?}` → starts an `aws.browser.v1` (or the selected Web Bot Auth browser) session, opens `url` once over the session's CDP automation stream and answers `{url, title, session_id, latency_ms, live_view_url, live_view_expires_in, viewport, browser_identifier, web_bot_auth, profile_identifier, save_profile}`; the session is kept alive for the DCV live view until `DELETE` or the 300 s expiry. The stream and live-view URLs are signed by the hub against the data-plane endpoint boto3 resolved for the workspace region (`services/agentcore/browser_stream.py` — the recipe the Harness `browser` builtin carries; SDK 1.17.0's own builders dial a Global-only host, `ENOTFOUND` in aws-cn). `422 tools.url_blocked` (private / link-local / literal-IP targets), `422 tools.browser_profile_required`, **`409 browser.signing_unsupported_in_partition {partition}`** (`web_bot_auth: true` in a partition without a Web Bot Auth signer — every aws-cn workspace; checked before any AgentCore call; `GET /api/capabilities` carries `tools: {browser_signing}` so the console hides the toggle there), `409 tools.browser_required` / `tools.browser_web_bot_auth_unavailable` / `tools.browser_profile_unavailable`, `502 tools.browser_configuration_failed`; **`502 demo.browser_failed {reason}`** for any failure after the session started (session start, stream dial, navigation — `reason` is one bounded `Type: message` line, ≤ 300 chars, never a traceback), the SDK session always stopped first |
| `DELETE` | `/api/demos/browser/{session_id}` | Stops a retained demo session → `{session_id, stopped, profile_saved}`; an unknown, expired or another workspace's id is `stopped: false` (never a 404). `502 tools.browser_stop_failed` |
| `GET` | `/api/demos/browser/options` | The workspace's Web Bot Auth browsers and browser profiles for the demo form. `502 tools.browser_options_failed` |
| `POST` | `/api/demos/code-interpreter` | `{code}` → runs it in an `aws.codeinterpreter.v1` session of the workspace and answers its output |

## Console Evaluation Datasets API

`/api/eval/datasets` holds the local scenario datasets (SQLite, the editable source
of truth) and one cloud copy each. A cloud copy is a snapshot store in the workspace's
artifacts bucket (`eval-datasets/<cloud_id>/`: `meta.json`, `draft.json` and one
`v<n>.json` per version); no managed dataset service is behind it. It has a **DRAFT**
plus immutable numbered **versions**: SYNC TO AWS creates the copy once and afterwards
replaces the draft in place; PUBLISH VERSION snapshots the draft.

| Method | Path | Notes |
|---|---|---|
| `GET` | `/api/eval/datasets` | `{datasets[]}` — local rows with `items`, `kind`, `has_ground_truth` and the `cloud` blob |
| `POST` | `/api/eval/datasets` | Create from items (devguide scenarios, simulated personas or legacy prompts; kind is inferred) → 201. Items may carry `split: tuning | held_out` (omitted = the deterministic default; the row reports `split_counts` / `item_splits`, evaluation-engine.md §32.2). Optional `agent_id` links the agent whose runtime tool names gate every `expected_trajectory`: the other Gateway spelling is stored canonically (`tool_name_rewrites` on the response), any other unknown name is 422 `dataset.unknown_tool`, a missing agent 422 `dataset.agent_not_found` (evaluation-engine.md §32.1). `/datasets/upload` takes the same field; `PUT` links with `"<id>"`, unlinks with `""` |
| `PUT` · `DELETE` | `/api/eval/datasets/{dataset_id}` | **Creator-or-admin** (403 `dataset.forbidden` `{dataset_id, action, created_by, created_by_name}`; a NULL-creator row is an administrator's). Edit (kind is immutable → 400 `dataset.kind_immutable`) / delete the local row; a synced cloud copy stays. Delete answers **409 `dataset.in_use`** `{id, referrers[{kind, id, name, status}], total, truncated, force_allowed: "admin"}` while an ACTIVE run replays it or a pipeline outputs into it (finished runs keep their snapshot and never block); an administrator may add `?force=true` → `{deleted, forced: true}`. **Two 403s, in this order:** the creator-or-admin gate answers first — a member who is not the creator gets `403 dataset.forbidden` with or without `force` — then the force gate: the creator's own `?force=true` is `403 auth.forbidden` (the flag is an administrator override). Contract: `docs/cn/interfaces/evaluation-engine.md` §22 |
| `POST` | `/api/eval/datasets/{dataset_id}/sync-to-aws` | **Creator-or-admin** (403 `dataset.forbidden {dataset_id, action: "sync"}` — it rewrites the row's `cloud` blob and the shared draft). Without a live cloud copy: the store writes `draft.json` (the normalized scenarios) and `meta.json` under a new id. With one: the **draft is replaced in place**; the id and the published versions survive and the draft reads `MODIFIED`. A copy the store no longer holds, or one marked `deleted`, is re-created. Returns the row; a failed store call → 502 `dataset.sync_failed` with the reason, also recorded on the blob (`status` `CREATE_FAILED` / `UPDATE_FAILED`, `failure_reason`); a workspace without an artifacts bucket → 503 `dataset.store_unavailable` |
| `POST` | `/api/eval/datasets/{dataset_id}/publish-version` | **Creator-or-admin** (403 `dataset.forbidden {dataset_id, action: "publish"}`). Snapshots the draft of the row's cloud copy as the next numbered version (one above the highest ever published: the number of a deleted version is not used again) → the row with the new version first in `cloud.versions` and `cloud.draft_status == "UNMODIFIED"`. No live copy → 409 `dataset.not_synced`; a failed store call → 502 `dataset.publish_failed` (reason recorded on the blob, versions kept) |
| `GET` | `/api/eval/datasets/cloud` | Every cloud dataset of the workspace (one whose local rows are all hidden from the caller is left out): `{datasets[{datasetId, name, status, schemaType, exampleCount, draftStatus, updatedAt}]}` |
| `GET` | `/api/eval/datasets/cloud/{cloud_id}` | Draft detail: `{datasetId, name, status, schemaType, exampleCount, draft_status, failure_reason, versions[{version, example_count, created_at}], runnable, has_ground_truth}` — versions newest first |
| `POST` | `/api/eval/datasets/cloud/{cloud_id}/publish-version` | PUBLISH VERSION for a cloud-only dataset → the refreshed detail above; failures as for the local route. **Derived creator-or-admin**: the caller must be allowed to mutate every local row pointing at the store (403 `dataset.forbidden {cloud_id, dataset_id, action}` names the first they may not); a store with no pointing row stays open |
| `DELETE` | `/api/eval/datasets/cloud/{cloud_id}` | **Derived creator-or-admin** on every pointing local row (403 `dataset.forbidden {cloud_id, dataset_id, action}`, before the 409). Deletes the draft and every version from the store; local rows pointing at it are marked `cloud.status = "deleted"` and re-create on the next sync. **409 `dataset.in_use`** while an ACTIVE run replays it or any run pinned one of its published versions (`referrers[].dataset_version`; the `dataset.version_pinned` rule applied to the whole store); administrators may `?force=true` |
| `DELETE` | `/api/eval/datasets/cloud/{cloud_id}/versions/{version}` | **Derived creator-or-admin** on every pointing local row (403 `dataset.forbidden`, before the `dataset.version_pinned` 409). Deletes one published version; the draft and the other versions stay, cached lists are refreshed |

The `cloud` blob on a local row: `{dataset_id, arn, status, synced_at, failure_reason,
draft_status (MODIFIED|UNMODIFIED), example_count, versions[{version, example_count,
created_at}]}` (`arn` is the S3 ARN of the copy's prefix). It caches display state
only — the store's `meta.json` is the source of truth and every mutation writes the
blob from it.

## Console Data Processing API (V2)

Console V2's 评估数据 turns observed sessions (Agent trajectories) into local
evaluation datasets. One extractor (`app/evaluation/pipelines.py`) serves both
routes below: it reads the session transcript through the observability service, pairs each
user input with the following agent reply, and writes a **predefined** scenario per
session (`scenario_id = trace-<session>`, `turns[{input, expected_response}]`,
`metadata.source = "trace"`) — or a `{prompt, expected}` pair from the first
exchange when the target is a **legacy** dataset. Simulated-persona datasets are
refused (400 `dataset.kind_unsupported`). Merging skips a scenario id already
present, optionally an identical first input (`dedupe`), and anything past the
200-item cap; nothing here calls a model.

| Method | Path | Behavior |
|---|---|---|
| `POST` | `/api/eval/datasets/from-sessions` | `{session_ids[1..50], range, dataset_id XOR name, description?, first_turn_only?, dedupe?}`; optional `?sync=true|false`. **≤ 10 sessions (or `?sync=true`)** → 201 `{dataset, added, skipped[{session_id, reason}], timing{elapsed_ms, sessions, read, workers}}` (the per-session span reads run on a 4-worker pool; items keep the request order). **> 10 sessions (or `?sync=false`)** → 202 `{job_id, status: "queued", sessions, poll: "/api/jobs/{job_id}"}` — the dataset is written by a job (`type: eval_dataset_from_sessions`); poll `GET /api/jobs/{job_id}`: `payload.progress{read, total}`, then `payload.result{dataset{id, name, kind, item_count}, added, skipped, timing}` on `succeeded` or `payload.error{code, message, detail}` on `failed`. `?sync=true` above 10 sessions → 400 `from_sessions.sync_too_large`. Reasons: `not_found`, `no_transcript`, `no_exchange`, and (with an empty `session_id`) `duplicate` / `dataset_full`. A new dataset with nothing usable → 422 `dataset.nothing_extracted` with `detail.skipped` (on the job: `payload.error`) |
| `GET` · `POST` | `/api/eval/pipelines` | List / create a saved processing task: `{name, description, source{agent, range, status: all\|ok\|error, max_sessions ≤ 50}, processing{first_turn_only, dedupe, min_input_chars}, output{dataset_id XOR dataset_name}}` (an unknown or simulated output dataset → 404 / 400) |
| `GET` · `PUT` · `DELETE` | `/api/eval/pipelines/{pipeline_id}` | Read / replace (409 `pipeline.running` while running) / delete — the output dataset is kept |
| `POST` | `/api/eval/pipelines/{pipeline_id}/run` | `202` with the row as `running` (409 `pipeline.running` if it already is); the bounded run proceeds in the background: list the window's sessions, filter by agent/status, read at most `max_sessions` newest, extract, merge. The outcome lands on the row as `last_run{at, scanned, matched, added, skipped, dataset_id, error}` with `status` `succeeded` / `failed` (a run interrupted by a server restart reads back as `failed`); a member who did not start that run reads `last_run{at, error, dataset_id, hidden: true}` — what it scanned is about the sessions its starter may read; a `dataset_name` output is created on the first run and the pipeline then targets its id |
| `GET` | `/api/eval/log-services?hours=1..336&log_group=…` | Service names seen in the spans of `aws/spans` (plus any `log_group` given — spans sent to an agent's own group), one Logs Insights query → `{services[{service_name, spans, sessions, last_seen, log_group_names, agent}], log_groups, hours}`. `log_group_names` is the suggested batch input: `aws/spans` + the content log group(s) the spans' resource names (`aws.log.group.names`); `agent` is the platform agent that owns the service, or `null`; `scopes` are its spans' instrumentation scopes and `evaluable` says whether AgentCore Evaluation reads any of them as agent spans (the supported-frameworks scopes, or the generic `opentelemetry.instrumentation.*` / `openinference.instrumentation.*` prefixes minus transport instrumentation such as botocore or starlette; `null` = unknown) — a service with only custom scopes fails every session with "No evaluable agent spans found" |
| `GET` | `/api/eval/log-groups?q=` | Log groups whose name contains `q` (case-insensitive `logGroupNamePattern`), at most 150 → `{log_groups[{name, created_at, retention_days, stored_bytes}], truncated}` |
| `GET` | `/api/eval/log-sessions?service_name=&log_group=…&hours=&q=` | The 日志 source of a `log_source` task: sessions of `service_name` in the given log groups (1–10), found from its spans (the records that always carry both `service.name` and `session.id`), newest first, at most 500 — in the `/agents/{id}/log-streams` row shape (`stream` = the log group · stream of the session's latest record, plus `traces`). `q` keeps sessions with any record containing it (case-insensitive regex match over spans and content logs, with the hit count and an excerpt) |
| `GET` | `/api/eval/agents/{agent_id}/log-streams?hours=1..336&q=` | The evaluation-task wizard's 日志 source (`app/evaluation/log_streams.py`): the streams of the agent's runtime log group with an event in the window, newest first → `{log_group, streams[{stream, session_id, kind, first_event, last_event, match, matches, snippet}], truncated, hours, q}`. `kind`: `session` (a code runtime's `[runtime-logs-<sessionId>]` stream), `otel_session` (one session's slice of `otel-rt-logs` — a Harness runtime names its streams per microVM, so its sessions exist only there) or `shared` (no single session; not selectable). `q` keeps rows whose stream name contains it (case-insensitive) or whose events contain it as a literal term (`FilterLogEvents`, case-sensitive; an `otel-rt-logs` hit is credited to the session its event names), with `match` `name` / `content`, the hit count and an excerpt. Both scans are capped (500 streams, 10 filter pages) — `truncated` says a cap hid sessions (told to an administrator: the caps count everybody's streams). A member is listed the rows of their own sessions only — no `shared` row, no stream that names no session. The picked `session_id`s start an ordinary `POST /api/eval/runs` with `session_ids` + `session_source: "logs"` |

All routes are `MEMBER` and workspace-scoped (`eval_pipelines.workspace_id`).

## Console Evaluators API

`/api/eval/evaluators` is the custom-evaluator CRUD behind the `?view=evaluators`
sub-page. A custom evaluator is a ledger row (`eval_evaluators`): these routes write
it and the evaluation engine reads its definition; no managed evaluator service is
behind it. Built-in and third-party ids are read-only. A custom evaluator has exactly
one of three **definitions**, chosen by which body field is present — `instructions`
(LLM-as-a-judge), `base_evaluator_id` (derived) or `lambda_arn` (code-based); two or
none → 400 `evaluator.definition_ambiguous`.

| Method | Path | Notes |
|---|---|---|
| `GET` | `/api/eval/evaluators` | `{evaluators[], builtin_count}` — local builtin catalog first (`source: builtin`, trajectory matchers flagged `requires_ground_truth`), then this workspace's custom evaluator rows from the ledger (`eval_evaluators`; `source: custom`, `name`, `evaluator_type`, `provider`, `status`, `definition: judge \| derived \| code`, creator fields; filtered by workspace isolation). There is no partial-failure marker (upstream's `custom_unavailable`, upstream #257): a ledger read failure is a 500 the console shows as a load error, never as an empty custom section |
| `POST` | `/api/eval/evaluators` | Create → 201 `{evaluator_id, arn}`. Common: `name` (`^[a-zA-Z][a-zA-Z0-9_]{0,47}$`), `description`. **Judge**: `instructions` (10–4000 chars, ≥1 `{placeholder}` else 422 `evaluator.missing_placeholder`; a placeholder its level cannot fill → 422 `evaluator.placeholder_not_allowed`), `rating_scale[≥2]` (default pass/fail), `model_id` (omitted = the `judge` model role), `level` (TOOL_CALL \| TRACE \| SESSION, default TRACE). **Derived**: `base_evaluator_id` (`Builtin.*` \| `ThirdParty.*`; unknown → 400 `evaluator.base_not_found`), `model_id`; the level is the base's. **Code-based**: `lambda_arn` (`arn:aws[-partition]:lambda:<region>:<account>:function:<name>[:qualifier]`), `lambda_timeout_s` 1–300 (default 60), `level`; an operator opt-in (`eval_code_evaluators_enabled`, default off → 403 `evaluation.code_evaluators_disabled`); the Lambda must be in the workspace Region, else 422 `evaluator.lambda_region_mismatch` (`detail: {lambda_region, workspace_region}`). `rating_scale` with a derived or code-based body → 400 `evaluator.rating_scale_not_allowed` |
| `GET` | `/api/eval/evaluators/{evaluator_id}` | `{id, name, level, description, definition, instructions, rating_scale, model_id, base_evaluator_id, lambda_arn, lambda_timeout_s, evaluator_type, provider, status}` — the other definitions' fields are empty/null (a code-based evaluator has `instructions: ""`, `rating_scale: []`, `model_id: null`) |
| `PUT` | `/api/eval/evaluators/{evaluator_id}` | **Creator-or-admin** (403 `evaluator.forbidden` `{evaluator_id, action, created_by, created_by_name}`; NULL creator → administrator-only). Full-config replace (the row's definition is rewritten as a whole, so every field is sent back) with the same bodies as create minus `name` → the refreshed detail. The payload must be of the evaluator's **current** definition: a judge/derived payload against a code-based evaluator, or a code payload against a judge/derived one → 400 `evaluator.definition_mismatch` (`detail: {current, payload}`) — the evaluator is never converted. Managed ids → 400 `evaluator.builtin_immutable`. **Scoring lock:** an edit that changes a SCORING field (`level`, `instructions`, `rating_scale`, `model_id`, `base_evaluator_id`, `lambda_arn`, `lambda_timeout_s` — the definition hash) while an ENABLED online config or a running canary scores with the evaluator → **409 `evaluator.in_use`** with the referrers (the delete's detail shape); a description-only edit passes; an administrator may `?force=true` (the version moves), a member's `force` is 403 `auth.forbidden`. Contract: evaluation-engine.md §32.5 |
| `DELETE` | `/api/eval/evaluators/{evaluator_id}` | **Creator-or-admin** (403 `evaluator.forbidden`). → `{deleted: true}` (`forced: true` added on a forced delete); managed ids → 400 `evaluator.builtin_immutable`; operation-managed → 409 `evaluator.managed_by_operation` (first, forced or not). **409 `evaluator.in_use`** `{id, referrers[{kind: run\|online_config\|canary, id, name, status}], total, truncated, force_allowed: "admin"}` while an ACTIVE run, an online config (any status) or a running canary names it — finished runs never block; an administrator may `?force=true` (the referrers keep the dangling id), a member's `force` is 403 `auth.forbidden`. Contract: `docs/cn/interfaces/evaluation-engine.md` §22 |

**Code-based (Lambda) contract.** The evaluator's function is invoked with
`{schemaVersion, evaluatorId, evaluatorName, evaluationLevel, evaluationInput.sessionSpans,
evaluationReferenceInputs, evaluationTarget}` and returns `{label, value?, explanation?}`
or `{errorCode, errorMessage}` — the envelope of a function written for AgentCore
Evaluations, so such a function runs as it is (evaluation-engine.md §28). The invocation
is capped at the configured timeout (≤ 300 s) and 6 MB of payload. Whoever runs the
evaluator invokes it: the evaluation worker for runs and online evaluation, the backend
for on-demand scoring. With `eval_code_evaluators_enabled` on, both roles may invoke
functions named `launchpad-evalfn-*` (the ones an evaluation plan creates). **The console
manages no IAM for any other function**: its operator grants `lambda:InvokeFunction` to
those roles. Nothing is checked at create time — a run against a function that cannot be
invoked fails per unit, like any evaluator error.

## Console Evaluation Runs API

`/api/eval/runs` drives evaluations / insights analyses through the bounded
run queue (`eval_max_concurrent_runs`, default 3, capped at 20). A run is a job on the
self-hosted evaluation worker (several jobs when the run is split into shards): the
backend plans it; the worker replays the dataset, waits for the telemetry and judges;
the judge records are ingested into the ledger (`eval_results`). No managed
batch-evaluation API is called, and `batch_eval_id` on a row is the job id.
Run status: `queued → invoking → waiting → evaluating → completed |
failed | stopped`. Every row carries `stop_requested` (an operator stop is pending
on a run whose job has not stopped yet).

**Whose turns a replay sends.** A run that replays a dataset
(`dataset_id` / `cloud_dataset_id`, persona scenarios included), a canary's `traffic` action
and a recommendation by an `optimize` provider send turns to the agent. Those turns are the
CALLER's: the agent's Gateway tool calls are decided by the policies that apply to the
person who started the replay, and its COA reads are authorised as that person — an
evaluation is not exempt from policy and never runs under a system identity or
COA's service identity. Nothing in the body names that person (an unknown key is ignored).
A replay that cannot be sent that way is refused with `409 evaluation.replay_*` at the
request — `replay_initiator_inactive` (the account may not act in this environment),
`replay_coa_no_identity` (the built-in administrator and an agent that reads data through
COA), `replay_coa_interceptor_missing` (such an agent on a gateway whose interceptor is not
attached: the initiator's COA token travels only sealed for it),
`replay_coa_unsupported` (such an agent that is BYOC, a converted code bundle, an A2A agent,
or deployed without the principal carrier) — or, for what can only be told when the job is dispatched,
fails the run / the canary action / the recommendation with the same codes
(`replay_coa_sign_in`: no live sign-in of the initiator is left; `replay_credential_
unavailable`; after an update, `replay_interrupted_by_upgrade`). Scenarios the worker did
not send for this reason are `session_failures` of kind `not_sent`. A replay the hub stops
part-way — it ended the job's credential while the job ran, because the person who started
it may not act any more or the tested agent changed, and scenarios were not sent for that —
ends the run `failed` with that code as its reason (`error` = `<code>: …`, `error_code`
`app_error`, `error_params.code`), the scores of what had been replayed kept; a canary's
round of traffic fails its action the same way. System presets (the
evaluation worker's own Runtime) and the hub's own Gateway reads stay exempt from policy.
Contract: `cn/interfaces/policy-principal-contracts.md` amendment 16,
`cn/interfaces/evaluation-engine.md` §39, `cn/interfaces/coa-delegation.md` §4.1.

**Who reads what a replay said.** A replay runs with its
initiator's rights, so its content is read like a conversation that person opened: by the
initiator and by an administrator. For everybody else the session is absent from the
observability lists and `404` by id (session, transcript, trace, score now, the Chat
routes, memory events), the judges' text about it is withheld in `…/results`,
`/runs/compare`, `insights` and recommendations (`withheld: "other_members_conversation"`;
scores, labels and counts stay) — a recommendation an optimiser somebody else started is
withheld as a whole — and it is neither offered by the session pickers nor turned into a
dataset or judged by an evaluation they start. The dataset itself stays shared. Sending a
turn under such a session id is `404 chat.session_not_found` on every entrance.
`GET /api/eval/replay-identity?agent_id=` (a member holding `eval.run` or `agents.deploy`)
says, before anything is started, that the replay will be sent as the caller, whether it
can be (`sendable`, `refusal {code, message}`), which parts its turns carry (`needs
{principal, coa}`) and, for an agent that reads data through COA, until when the caller's
sign-in lasts (`sign_in_expires_at`) — the replay stops sending when it ends or the
caller signs out. Contract: `cn/interfaces/users-and-ownership.md` §7.3.

**Whose questions a replay sends.** The questions are the dataset's, and a dataset
is shared: they may be somebody else's, or changed since the caller last ran them — and the
replay sends them as the CALLER. A replay of questions the caller neither wrote nor already
ran is refused with `409 evaluation.replay_questions_unconfirmed` and
`detail.questions {dataset_id, fingerprint, count, author, author_known, mine,
needs_confirmation}` until the request carries `confirm_questions: "<that fingerprint>"` —
on `POST /api/eval/runs`, `POST /api/eval/runs/{id}/rerun`, the canary's `traffic` action
and a recommendation with `provider: harness_optimizer` (its rollouts send the tuning
split). The fingerprint is of exactly the content that will be sent (the split, every
item): after an edit by anybody the old one confirms nothing. `GET
/api/eval/replay-identity` takes the scope as well — `dataset_id` | `cloud_dataset_id`
(+ `dataset_version`), `split`, or `run_id` for a re-run — and answers the same `questions`
block (`null` without a dataset), so that the console's one pre-start notice names the
writer and carries the confirmation. The writer is known only when one person wrote every
item: a dataset somebody else appended to or partly edited, one gathered from
conversations its creator did not open, and a cloud dataset whose ledger row is gone or no
longer holds that content have `author_known: false` and are confirmed by everybody, an
administrator too. A dataset that still is as it was created, without a creator, is an
administrator's own. Contract: `cn/interfaces/users-and-ownership.md` §7.4.

**How long a replay goes on after its initiator may not act.** One poll of the
job's watcher (15 s for a run) plus the turn already in flight: every poll asks whether the
account is still active, has the same role, is still granted the environment and still
holds the permission the replay was started with (`eval.run`; `agents.deploy` for canary
traffic), and whether the tested agent came to need a credential the job was not issued (it
gained a tool that reads data through COA: `evaluation.replay_target_changed`). The
remaining scenarios are `not_sent` with that code. Signing out stops a replay only when the
agent reads data through COA; any other replay runs to the end of its job.

**An agent's data queries need the person's own token.** COA answers a tool call
only for the person it is made for; a call that names nobody is refused
(`coa.identity.no_user` in the tool's error) instead of being answered under COA's service
identity. So an agent published in a way that cannot carry a person's identity (a
converted code bundle, a BYOC agent; the plain `zip_runtime` template too on a gateway
without its interceptor), a turn started by the
built-in administrator, an agent reached over A2A by another agent and — while the identity
provider cannot be reached — everybody's turn get no data from COA tools; the turn itself
is still answered. Contract: `cn/interfaces/coa-delegation.md` §3 and §4.

**Whose conversations an evaluation covers.** A passive scope —
`session_ids` or `lookback_hours` — covers the conversations of whoever starts the run: an
administrator's run everybody's; a member's (`eval.run`) the conversations that member
opened (with their derived runtime sessions and the sessions of the replays that member
started). A member's `session_ids` are narrowed to those — another member's, an
unattributed and an unknown id are dropped alike — and a member's window is read from the
chat ledger, not from the telemetry; with nothing of their own in scope the answer is
`409 run.no_own_sessions {scope: "own", requested}` and nothing is read. A `log_source` run
is `403 run.log_source_admin_only` for a member. The run payload carries
`session_scope: {mode: "own" | "all", requested, evaluated}` (null for a dataset replay and
for a run that recorded none). Online evaluation is an administrator's to start: `POST /api/eval/online`,
`PATCH`, `…/resume` and `POST …/reports` are `ADMIN` (403 `auth.forbidden`); `…/pause` and
`DELETE` stay creator-or-admin; the scheduler samples by the configuration creator's identity
at every tick (a configuration a member created samples the member's own conversations; a
creator whose account lapsed samples nothing). `POST …/recommendations` takes its evidence
from the same scope (`409 recommendation.no_own_sessions`; `result.scope: {mode, left_out}`).
**Reading:** for a caller who is not an administrator, `GET /api/eval/runs/{id}/results`,
`/runs/compare`, `GET /api/eval/online/{id}/results` and `…/reports/{batch}`, every run
payload's `insights` and `GET …/recommendations` withhold the text about other members'
conversations — `explanation`, extraction excerpts, an insights cluster's `description` /
`subCategories` / per-session lines, a recommendation's `result` text — and mark it
`withheld: "other_members_conversation"`; scores, labels and counts stay. Accepting or
revising a withheld recommendation is `403 recommendation.withheld`. Contract:
`docs/cn/interfaces/users-and-ownership.md` §7.2.

`POST /api/eval/runs` also takes an optional operator-facing `name` (1–64) and
`description` (≤ 1000) — console V2 lists runs as named evaluation tasks — and every
run row carries them (null on unnamed runs) plus `updated_at`. Every run row also carries
`hidden: {agent, dataset}`: when workspace isolation hides the run's dataset
(local row or cloud store) or agent from the caller, the reference keeps its id,
`dataset_name` / `agent_name` is `null` and the flag is `true` — the console renders a
placeholder; administrators, the run's creator and shared workspaces always read the names.

Every run row (list, detail, create, stop, recheck, re-run) also carries `snapshot`:
the agent version the run evaluated, `{seq, source}` with `seq` the agent's spec
snapshot number (`#N` on the Agent page). `source` is `stamped` (recorded at submit:
the newest snapshot that had reached AWS — one still deploying is not what the run
invokes), `inferred` (a row without a stamp, read from the snapshot timeline: the newest
snapshot deployed by the time the run was created, else the oldest) or `observed` (a
time-window / chosen-session / log-stream run, whose sessions predate the run: the
version live when it was made). `null` for a log-source run, an agent with no
deployed snapshot, or a run older than every snapshot when a deployment of the agent
succeeded between the run and the oldest snapshot (the version it evaluated is
unknown). Inferred versions are never written back.

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/eval/runs?limit&offset&mode&agent_id` | Newest-first page `{runs, total, limit, offset}` |
| `GET` | `/api/eval/runs/{run_id}` | One run (scores / insight trees / `batch_eval_id` / `budget_stops` — dataset scenarios that ended on the agent's own budget and are scored as they stand, `[{scenario_id, session_id, code, stop_reason}]` / `scenario_failures` — simulated persona scenarios skipped after their replay attempts while the rest of the run went on, `[{scenario_id, retries, code, error}]` (`[]` when none; the run fails only when every scenario failed — a predefined scenario that failed to replay is listed under `session_failures` instead) / `errors` — evaluator records that errored on the worker, `{count, total, first_type, first_message}` / `session_failures` — the sessions a partially failed evaluators run left unscored and why, `{total, failed, kind telemetry_incomplete|replay_failed|evaluator_error|mixed, sessions: [{session_id, index, kind, error_type, message}]}`, null on a clean run / `error` / `stop_requested`). |
| `GET` | `/api/eval/scorecard?agent_id=` | **Agent scorecards**, ledger-only (no AWS call) → `{runs, agents, truncated}`. `runs` = the workspace's evaluator-mode runs the viewer may see (insights runs excluded; under workspace isolation the run's creator rule applies, and runs of an agent hidden from the viewer are dropped), the newest 1000, oldest first (`truncated: true` when older ones were left out): `{id, name, agent_key, status, error, created_at, updated_at, evaluators, scores, sessions, scope, dataset_name, dataset_version, benchmark, snapshot, created_by_name}`. `agent_key` = the agent id, or `logs:<service_name>` for a log-source run. `scope`: `dataset` \| `cloud` \| `window` \| `sessions` \| `logs`. `benchmark` = `{kind, key, label, dataset_id, revision, size}`: a local dataset is `dataset` / `ds:<id>`, labelled with its current name (the name stored on the run when the dataset is gone), with `revision` = the fingerprint of the items the run replayed (16 hex of sha256 over the normalized scenarios; null on a row that recorded none); a cloud dataset is `cloud` / `cloud:<id>` with `revision` `v<N>` (pinned) or `draft:<fingerprint>`; every passive run (window, sessions, logs) is the agent's `live` benchmark (`key: "live"`, null label/revision). `size` = the replayed scenario count. `agents` (newest evaluation first) = `{key, agent_id, name, method, log_source, deleted, current_seq, versions: [{seq, aws_version, created_at, created_by_name, note}]}` — `current_seq` is the newest deployed snapshot; a deleted agent keeps its runs under the stored name with an empty timeline. With `agent_id` the read narrows to that agent (listed even before its first run when visible) and each version adds `changes`: the diff groups (`prompt`, `model`, `tools`, …) against the newest deployed snapshot before it. **Isolation:** a run whose dataset the viewer cannot see keeps `dataset_id` / `benchmark.key` but answers `dataset_name: null`, `benchmark.label: null`, `benchmark.hidden: true` and `hidden: {agent: false, dataset: true}` (`benchmark.hidden` / `hidden` are always present); administrators, the creator and shared workspaces see the names |
| `GET` | `/api/eval/runs/compare?a=&b=` | **Two runs side by side** → `{runs: {a, b}, alignment, alignment_reason, cases, results, config}`. Both must be terminal evaluator runs (else 422 `run.compare_unsupported`); a run that is missing, of another workspace or hidden → 404 `run.not_found`. `runs.*` = the run payload plus its `benchmark`. `alignment`: `scenario` (both runs recorded which scenario each session replayed — `EvalRun.scenario_map`), `order` (a run without that map, paired by position only when it skipped no scenario and has exactly one session per scenario of its dataset's current items, or of its pinned cloud version) or `none` with `alignment_reason` (`live_traffic`, `different_benchmark`, `scenarios_skipped`, `session_count_mismatch`, `dataset_unavailable` — gone, unreadable or hidden from the viewer): overall scores only, and no results are read. When aligned, `cases` = `[{scenario_id, input, a: {session_id, results} \| null, b: …}]` in B's scenario order, then A-only ones (`input` ≤ 200 chars), with each side's judge records (one ledger read per side, as `GET /runs/{id}/results`); `results` = `{a: {available, reason?, detail?, truncated?}, b: …}` — a side that cannot be read degrades alone (its cases carry empty `results`). `config` = `{agent_id, from_seq, to_seq, between: [{seq, aws_version, note, created_at, created_by_name}]}` when both versions are known and differ (`between` = the snapshots after the lower seq up to the higher), `{same: true, agent_id, seq}` on one version, `null` when a version is unknown, the agents differ or the agent is hidden from the viewer. The diff itself is `GET /api/agents/{id}/snapshots/diff?from_seq=&to_seq=`. A run's judge records come from the ledger `eval_results` rows (`service.run_results`). Each side is the run payload (`dataset_name` / `agent_name` masked under isolation as `GET /api/eval/runs` masks them) plus `benchmark`, whose `label` is null and `hidden` true when the dataset is hidden from the viewer |
| `GET` | `/api/eval/runs/{run_id}/results` | **Per-session judgements** of a terminal evaluators run — `{available, sessions: [{session_id, results: [{evaluator_id, level, score, label, explanation, error_type, error_message}]}], count, truncated}`. The run row stores per-evaluator averages; the judge's record of every unit — score, label, explanation — is a row of `eval_results`, ingested from the job's results while the run evaluates, and this route reads those rows. Sessions follow the run's `session_ids` order. `available=false` + `reason` (`insights_run` \| `no_batch` — no job was dispatched \| `run_active` \| `stream_missing` — the run has no result rows \| `unreadable` + `detail`) instead of an error when there is nothing to read. Unknown → 404 `run.not_found` |
| `POST` | `/api/eval/runs` | Start a run (exactly one scope: `dataset_id` \| `cloud_dataset_id` \| `session_ids` \| `lookback_hours`) → 201. `session_source: "logs"` (display only, `session_ids` scope only — else 422 `run.session_source_scope`) records the scope as `dataset_name` `logs:<n>`, like `window:<N>h`. **Target**: exactly one of `agent_id` or `log_source {service_name, log_group_names[1..10]}` (else 422 `run.target_required`). A `log_source` run evaluates telemetry already in CloudWatch without naming a platform agent: the job reads the spans of `service_name` from the log groups as given, only passive scopes apply (`session_ids` / `lookback_hours`; a dataset scope → 422 `run.log_source_scope`), every log group must exist (422 `run.log_group_missing`, `detail.missing`), and with sign-in on the source must be this environment's (422 `run.log_source_not_in_environment`; `cn/interfaces/users-and-ownership.md` §7.5). The row echoes `log_source` with `agent_id: ""` and `agent_name` = the service name. A `cloud_dataset_id` scope may add `dataset_version` (a published version number such as `"2"`, never `DRAFT`; omitted = the draft): the version must be one of the copy's published versions (else 422 `run.dataset_version_unknown`, no run row) and the run replays that snapshot's examples. `dataset_version` with any other scope → 422 `run.dataset_version_scope`. Every run row echoes `dataset_version` (`null` for draft, local, session and window runs). **Evaluators** (mode `evaluators`, the default): omitted → the built-in set; an explicit `evaluators: []` → 422 `run.no_evaluators` before any row (a run that scores nothing is refused; insights runs ignore the field). **Insights windows** (`mode: insights` + `lookback_hours`): the window is resolved to session ids at request time (one Logs Insights query); zero sessions → 409 `run.no_sessions` (`detail.lookback_hours`) before any row or job, otherwise the row carries the resolved `session_ids` from creation. Evaluators-mode windows are still resolved on the queue worker. **Refusal precedence:** the target's status gate answers first — a `deploying` / `failed` / `deleted` / hidden `agent_id` is `400 agent.not_active` — then the body (`422 run.no_evaluators` for an explicit `evaluators: []`, `422 run.target_required`, …), then the scope lookups (`404 dataset.not_found`); so `evaluators: []` on a non-active agent reads 400, not 422. **Trajectory tool names:** a dataset scope's `expected_trajectory` names are checked against the run's agent (evaluation-engine.md §32.1) — the other Gateway spelling is replayed canonically and recorded as `tool_name_rewrites` on the row, any other unknown name is 422 `run.unknown_tool` `{agent_id, unknown, agent_tools, suggestions}` before any row. **Split:** `split: all | tuning | held_out` (default `all`; dataset scopes only, else 422 `run.split_scope`) replays only that split's scenarios — an empty one is 422 `run.split_empty`; the row echoes `dataset_split` and each `session_scenarios[]` entry its `split` (evaluation-engine.md §32.2). |
| `POST` | `/api/eval/runs/{run_id}/stop` | **Stop an active run** → 202 with the run. A run whose job was dispatched (`batch_eval_id` set) gets the job's cancel marker: the worker stops at its next checkpoint — between prompts while it replays, between sessions while it judges — the sessions already judged keep their results, and the poller records the run as `stopped` with those partial scores / insight trees and `error = "stopped by operator"`. A worker that does not stop within the grace period has its runtime session ended. A run still `queued` is cancelled locally (the queue skips it, nothing is dispatched) and returns `stopped` at once. Terminal runs (`completed` / `failed` / `stopped`) → 409 `run.not_active`; unknown → 404 `run.not_found` |
| `POST` | `/api/eval/runs/{run_id}/recheck` | `eval.run` — **Re-read a failed run's job** → 202 with the run. For a `failed` run that dispatched a job (`batch_eval_id` set): what the job wrote to the artifacts bucket is read again. A finished job settles the row exactly as the poller would have (e.g. `completed` with scores, or `failed` with the job's own reason), a job still running puts the row back to `evaluating` with a fresh poller, and a job that left nothing fails the run for good. Reads only — nothing is re-run. Other runs → 409 `run.not_recheckable`; unknown → 404 `run.not_found`. Every wait for a job is bounded by `eval_batch_wait_s` (default 7200 s, 15 s polls); a run that outlives it fails with "evaluation job still running after the N-minute wait …" and can be re-checked from the V2 task detail |
| `POST` | `/api/eval/runs/{run_id}/rerun` | `eval.run` — **Evaluate the run's target again** on the same scope → 201 with the new run, started exactly as `POST /api/eval/runs` would start it: the same validation and visibility refusals (incl. 422 `run.no_evaluators` for a source whose stored evaluator list is empty); the caller is the new run's creator (there is no per-person budget gate). Body `{name?}` (1–64; default `<source name> · 再评`). The same target (agent or `log_source`), evaluators and description, and the same dataset (a cloud run's pinned `dataset_version` stays pinned, the draft stays the draft — the examples are read again) or the same window length (`window:<N>h` → `lookback_hours: N`). A simulated-persona dataset plays the user with the platform's actor model (`eval_actor_model_id`). A chosen-session or log-stream run (it would only re-score the same sessions) and an insights run → 422 `run.rerun_unsupported`; unknown → 404 `run.not_found` **Refusal precedence:** as on `POST /api/eval/runs` — the source agent's status gate (`400 agent.not_active`) before the stored body's validation (`422 run.no_evaluators`) before the dataset lookup (`404 dataset.not_found` for a deleted dataset). |
| `DELETE` | `/api/eval/runs/{run_id}` | `eval.run` — **Remove a run that produced no result** (`failed` / `stopped`) from the ledger → `{deleted, run_id, status, aws_batch_left_in_place}`. Only the row goes: what a dispatched job wrote to the artifacts bucket is left as it is, and `aws_batch_left_in_place` is that job's id (null when none was dispatched). `completed` runs are the evaluation history and active runs must be stopped first → 409 `run.not_deletable`; unknown → 404 `run.not_found`. The Evaluation runs table and the evaluation-assets NEXT STEPS history show ✕ on such rows |
| `GET` | `/api/eval/recommendation-providers` | **The recommendation generators the console can offer** → `{providers: [{id, label, requires_source, supports, models: [{model_id, label, available}], default_model_id, enabled}]}` (`gepa_lite` default; `harness_optimizer` `enabled` only when the workspace opted in). No AWS call |
| `GET` | `/api/eval/runs/{run_id}/recommendation-inputs` | **What a recommendation from this run would revise** → `{source, system_prompt, tools: [{name, description, origin}], notes, agent_method, accept_eligible, accept_ineligible_reason, evaluators, excluded_evaluators, default_evaluator, eligible, reason_code, tools_eligible}`. `source: "spec"` = the Launchpad agent spec (its system prompt, and the tools the spec names: registry tool attachments, platform toolkits, the `@tool` docstrings of a code bundle); `"manual"` = nothing readable (a spec with neither, a log-source run, a deleted or hidden agent) — the console then requires both inputs. Gateway-served tools exist only at runtime and are added by hand. `evaluators` = every evaluator the job can optimize toward, as `[{id, name, level, group: run\|builtin\|custom, recommended}]`: the run's own first, then the two recommended targets (`Builtin.GoalSuccessRate` / `Builtin.Helpfulness`, `recommended: true`), then the other built-ins and this workspace's custom ones. `excluded_evaluators` = `[{id, reason}]` for what cannot be a target — `lower_is_better` (penalty scores), `ground_truth` (trajectory matchers, judges reading `{expected_response}` & friends, managed reference-reading code evaluators), `categorical` (non-numeric judge scale), `unavailable` (the run's evaluator no longer exists). `POST` applies the same rules (422 `recommendation.evaluator_<reason>`). `accept_eligible` says whether accepting a system-prompt recommendation can re-publish the run's agent (`accept_ineligible_reason`: `agent_missing` · `method` · `system_preset` · `converted_locked`). `eligible` is false with `reason_code` `run_not_completed`, or `run_no_batch` for a completed run without result rows. `tools_eligible` is false for a run without session ids (a time-window run) |
| `GET` | `/api/eval/runs/{run_id}/recommendations` | Recommendations started from this run, newest first → `{recommendations: [{id, kind, recommendation_id, status, input_source, system_prompt, evaluator, optimized_toward, tools, skipped_tools, result, error, accepted, edits, final_prompt, …}]}`. A recommendation is a provider job on the evaluation worker and `recommendation_id` is its job id. Each non-terminal row is refreshed from the job's status on read (no background poller); a job that ends without text reads as `FAILED` with the job's own error |
| `POST` | `/api/eval/runs/{run_id}/recommendations` | `eval.run` — **Start recommendations** `{kinds: ["system_prompt" \| "tool_descriptions"], input_source, system_prompt?, evaluator?, tools?: [{name, description}], provider?, model_id?, confirm_questions?}` → 201 `{recommendations}` (plus `held_out_excluded` when held-out scenarios were left out of the evidence). One provider job per kind on the evaluation worker: `gepa_lite` (the default) reflects on the run's judged sessions; `harness_optimizer` also replays the dataset's tuning split, as the caller. The evidence is the run's sessions and their `eval_results` rows. Only a `completed` run with result rows → else 409 `recommendation.run_not_completed` / `run_no_batch`; a run without an agent → 422 `recommendation.provider_needs_agent`; an unknown or disabled provider → 422 `recommendation.provider_unknown` / `provider_disabled`; a kind the provider does not generate → 422 `recommendation.kind_unsupported_by_provider`; an empty prompt / no tools / a tool without description → 422 `recommendation.system_prompt_required` / `tools_required` / `tool_description_required`; a run whose sessions are all adversarial or all held out → 409 `recommendation.only_adversarial_sessions` / `only_held_out_sessions`. Every refusal happens before the first job is submitted, so a request never leaves one kind running and the other unstarted; a target evaluator that cannot be one → 422 `recommendation.evaluator_<reason>` (unknown → 400 `recommendation.evaluator_unknown`). Results are shown for review/copy; only the accept route below applies one |
| `POST` | `/api/eval/runs/{run_id}/recommendations/{rec_id}/accept` | `agents.deploy` — **Accept** a `COMPLETED` system-prompt recommendation into a new version of the run's agent → 202 `{agent, job_id, deployment_id, recommendation}`. Body `{system_prompt?}`: the reviewed text, the recommendation as generated when omitted. Re-publishes the agent with that prompt through the same guards and update-mode deploy job as `POST /api/agents/{id}/redeploy` (a new version; `DEFAULT` follows it). The platform-appended `## Knowledge bases` section is stripped from the recommended text first — the recommendation revised the *live* prompt, which already carries it. Records `accepted {by, at, agent_id, previous_version, job_id, deployment_id}` on the row (then exposed by the list route); accepted once → 409 `recommendation.already_accepted`; a tool-description recommendation → 400 `recommendation.accept_kind`; not completed / no text → 409 `recommendation.not_completed`; an agent whose prompt a re-publish cannot change (a method other than `harness` / `zip_runtime`, a system preset, a converted code bundle) → 400 `recommendation.accept_not_harness` `{method, reason}`; an agent that is not `active` → 409 `recommendation.agent_not_active` |
| `POST` | `/api/eval/runs/{run_id}/recommendations/{rec_id}/revise` | `agents.deploy` — **Publish a manual edit** of an ACCEPTED system-prompt recommendation, body `{system_prompt, expected_version}` → 202 `{agent, job_id, deployment_id, recommendation}`: a new version of the agent on top of the live one through the accept path (same eligibility, owner-or-admin, preset / converted refusals; snapshot note `recommendation edited`), recorded as `accepted.edits[] {by, at, version_before, job_id, deployment_id, system_prompt}`. Pinned: the agent must still be `active` on `expected_version` — checked, then claimed by a compare-and-set in the publish transaction, so a concurrent publish answers 409 `recommendation.version_moved {expected_version, current_version}`; not accepted yet → 409 `recommendation.not_accepted` (accept takes the edit); empty → 422 `recommendation.accept_prompt_empty`. The row payload adds `edits` and `final_prompt` (the text an edit starts from) |
| `GET` | `/api/eval/queue` | `{running, queued, locked, max_concurrency}` — cancelled runs leave the queue immediately, so the count covers active runs only |

## Console Online Evaluation API

`/api/eval/online/*` manages **online evaluation configs** — continuous,
sampled scoring of live sessions. The ledger row is the config: its evaluators, sampling,
session timeout, filters, mode and execution status are columns, and nothing is read
back from a managed service. A scheduler in the backend scans each ENABLED config's log
group for idle sessions, samples them and dispatches jobs to the evaluation worker; the
judge records land in the ledger (`eval_results`). Contract: evaluation-engine.md §17.
Configs are classified by `owner`: `agent` (created here), `experiment` (`can_*` arms
owned by runtime canaries, plus any config named `exp_*`, which nothing in this build
creates — read-only).

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/eval/online?scope=mine\|all` | `{configs, total}` — newest first, with `owner`, both statuses, `failure_reason`, evaluators, sampling, timeout, `duplicate_enabled` (two ENABLED agent configs on one agent), `results_log_group`. A member's default (`mine`) is the configs they created; `all` adds the ones on an agent they created; an administrator is listed every config either way |
| `POST` | `/api/eval/online` | Create for an active agent, or with `log_source {service_name, log_group_names[1..10]}` in place of `agent_id` for a log source of this environment: `{agent_id, mode: scores\|insights (scores), evaluators[1..10] (scores mode), insights[1..3] ⊆ Builtin.Insight.FailureAnalysis\|UserIntent\|ExecutionSummary + clustering_frequencies[0..3] ⊆ DAILY\|WEEKLY\|MONTHLY (insights mode), sampling_percentage 0.01–100 (omit → 10 scores / 100 insights), session_timeout_minutes 1–1440 (15), filters[0..5], description?, enable_on_create (true)}` → 201 row (`status: ACTIVE`; `execution_status` `ENABLED`, or `DISABLED` without `enable_on_create`). The config pins the `judge` model role's model at create. Mixing kinds → 422 `online_eval.mode_conflict`; rows carry `mode` (derived: `insights` non-empty) |
| `GET` | `/api/eval/online/{config_id}` | Full detail incl. `filters`, `data_source {log_groups, service_name}`, `judge_model_id` (`execution_role_arn` is always null: the jobs run under the evaluation worker's role) |
| `PATCH` | `/api/eval/online/{config_id}` | `owner=agent` only: any of `description, sampling_percentage, session_timeout_minutes, filters` plus the mode's own analysis field — `evaluators` (scores) or `insights` / `clustering_frequencies` (insights; complete lists, `[]` frequencies clears clustering); the other kind → 422 `online_eval.mode_conflict`, mode is immutable. The body is **closed**: any other key — protected ones such as `agent_id` / `mode` / `config_id` or a typo — is 422 `validation.invalid_request` (`detail[].type: extra_forbidden`, naming the key) and the row is untouched; nothing is silently ignored |
| `POST` | `/api/eval/online/{config_id}/pause` · `/resume` | Flip `execution_status` (`agent`-owned configs; an `experiment` arm once its owning canary is terminal). A resume samples from then on: sessions that were active while the config was paused are not back-filled |
| `DELETE` | `/api/eval/online/{config_id}` | Drop the ledger row and its samples (`agent`-owned configs); the result rows stay, and the response carries `results_log_group` |
| `GET` | `/api/eval/online/{config_id}/results?range=1h\|6h\|24h\|7d` | From the config's `eval_results` rows in the window: `evaluators[{evaluator_id, level, mean, count, sessions, labels}]`, `series{evaluator: [{bucket, mean, count}]}`, `recent[≤50]` with judge `explanation`, `errors{count, first_message}`; empty collections while nothing has been evaluated yet |
| `GET` | `/api/eval/online/{config_id}/reports` | Insights **reports** = insights runs over the sessions the config sampled: `{config_id, mode, reports[{batch_id, name, status, run_status, created_at, updated_at, insights, sessions{completed, failed, in_progress, total}, origin: console, run_id, error}], aws_unavailable}` newest first — the rows of the run ledger with `EvalRun.dataset_name == "online:<config_id>"` that the caller may read (`aws_unavailable` is always `false`: nothing remote is consulted) |
| `POST` | `/api/eval/online/{config_id}/reports` | RUN REPORT NOW `{range: 1h\|6h\|24h\|7d (24h)}` → 202 `{run_id, status, queue_position}`: agent-owned insights configs only (403 / 422 otherwise); an `EvalRun(mode=insights, dataset_name="online:<config_id>")` through the bounded run queue over the sessions the config **sampled** in the window, with the config's insights; no session sampled in the window → 409 `online_eval.no_sampled_sessions` |
| `GET` | `/api/eval/online/{config_id}/reports/{batch_id}` | `{batch_id, name, status, created_at, updated_at, time_range, sessions, insights{failures, userIntents, executionSummaries}, error_details}` (the run's insight trees, same as a Runs-page insights run); 404 `online_eval.report_not_found` when the id is not a report of this config |

Filter shape: `{key: "[a-zA-Z0-9._-]+", operator: Equals|NotEquals|GreaterThan|LessThan|
GreaterThanOrEqual|LessThanOrEqual|Contains|NotContains, value: {stringValue|doubleValue|booleanValue}}`
(exactly one typed value).

Error codes: `online_eval.no_telemetry` (400, the agent has no telemetry log group
yet — run one session first — or a named log group does not exist),
`online_eval.evaluator_unsupported` (400, trajectory
matcher / unknown built-in / custom evaluator that needs ground truth),
`online_eval.read_only` (403, action not allowed for that owner: an experiment / canary arm
config — except pause / resume once its owning canary or experiment is terminal; 
experiment-owned rows carry `owner_run {kind, id, status, terminal, created_by,
created_by_name}`, null on agent-owned rows),
`online_eval.not_found` (404), `online_eval.no_sampled_sessions` (409),
`online_eval.target_required` / `online_eval.log_source_not_in_environment` /
`online_eval.invalid_filter` / `online_eval.bad_range` (422).

Results appear only after a session is idle for `session_timeout_minutes`. A custom
evaluator that an ENABLED config scores with is locked against scoring edits, and one
that any config names against deletion (409 `evaluator.in_use`, see the Evaluators API).

Online scores also surface where sessions are looked at:

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/observability/sessions/{session_id}` | The session detail carries `online_scores: {configs[{config_id, config_name, owner, agent{id,name}?, records[{time, evaluator_id, level, score, label, explanation, trace_id}]}], total, unavailable, configs_exist}` — every config's result records for that session (agent-owned blocks first), read from the ledger's `eval_results` rows. Fail-soft: a failed read sets `unavailable: true` and never removes traces or transcript; `configs_exist` is whether the workspace has an agent-owned config (the UI hides the block when neither results nor configs exist) |
| `GET` | `/api/observability/sessions/{session_id}/transcript` | Conversation only — `{session_id, transcript}` with the same `transcript` shape as the session detail (a console conversation's `turns` are the newest 500 user / agent rows of the chat ledger, starting on a prompt, and `omitted` says how many earlier ones come before them; the page says so above the first turn), and **no** Logs Insights query (the V2 evaluation result drawer's read). Optional `agent_id` attributes a session no ledger row claims (an id from another workspace is ignored); optional `since` (ISO time of its first span) then lets a session with nothing in Memory rebuild its turns from that agent's runtime content logs — the session detail passes its own first-span time the same way. Eval-run sessions with no memory events rebuild turns from the runtime's otel-rt-logs content records — for a harness, from its backing runtime's log group (`harness_<name>-<id>-DEFAULT`), which is the only copy when the harness has memory disabled. A session an evaluation run replayed (a key of its `scenario_map`) needs neither parameter: the run supplies its agent and start, and the transcript carries `source: "eval"` + `run_id`. A member who cannot see that run gets `404 observability.session_not_found` |
| `GET` | `/api/observability/traces/{trace_id}?range=` | The trace waterfall `{trace_id, range, meta{root_operation, service, agent, session_id, session_ids[], start, duration_ms, span_count, llm_count, status: ok\|error, tokens{input,output,cache_read,cache_write,total}, malformed{rows, attrs, status, resource}}, tree[], spans[]}`. **`meta.malformed`:** a Logs Insights row that is not an OTEL span object is never a 500 — a non-JSON or non-object `@message` row is skipped (`rows`), a span whose `attributes` / `status` / `resource` is not an object is rendered with empty ones (`attrs` / `status` / `resource`) — and every skip / coercion is counted here, with ONE `WARNING` per trace in the backend log naming the shapes (never row content). All four are `0` for a clean export; a non-zero count means the waterfall shows fewer or barer spans than the trace had. |
| `POST` | `/api/observability/session-previews` | A read (POST only to carry per-session start times). Body `{sessions: [{session_id, first?}] (1–20), agent_id?}` → `{previews: [{session_id, available, reason, input, output, user_turns}]}` — each session's first user input and last agent reply (each clipped to 600 characters) and its user-turn count, from the same sources as `/transcript` read in parallel, without the long-term record count (the V2 task wizard's Agent-trajectory picker, one page per call). `agent_id` attributes sessions no ledger row claims; `first` (the session list's first-span time) lets such a session fall back to that agent's runtime content logs. A session the caller may not see, or whose read fails, keeps its row with `available: false` and a `reason` (`not_found` · `read_failed` · `not_platform_session` · `memory_unavailable` · `no_turns`) |
| `GET` | `/api/overview/online-quality` | ONLINE QUALITY · 24h tile: `{range: "24h", mean, scores, sessions, agents, configs, evaluators[{evaluator_id, mean, count, polarity}], cached}` — count-weighted mean over every (evaluator, agent-owned config) pair with lower-is-better evaluators inverted (`1 − mean`), so the tile always reads higher-is-better; `evaluators[].mean` stays raw; `configs` counts the workspace's agent-owned configs (ledger) and `agents` the agents that scored, so "configured, nothing judged yet" is distinguishable from "no config". 120 s per-workspace cache with single-flight, `force=true` bypasses; a workspace without agent-owned configs answers the empty payload at once. The figure is over the configurations the caller may read (their own and the ones on an agent they created; every one for an administrator), cached per member, and `scope: own \| environment` says which |

## Console Observability API — on-demand session scoring

The Observability session detail (`/observability?session=<id>`) can score a
session **right now**: the backend runs the evaluation engine in its own process. This
is the third scoring mode next to evaluation runs (asynchronous, persisted, scoped by
dataset / session ids / window) and online evaluation (sampled, continuous):

| Mode | Started by | Where it runs | Latency | Where results live |
|---|---|---|---|---|
| Run | `POST /api/eval/runs` | a job on the evaluation worker | minutes, polled | ledger `EvalRun` + `eval_results` |
| Online | `POST /api/eval/online` | the scheduler's jobs on the evaluation worker | continuous, after the session's idle timeout | ledger `eval_results`, read back per config and per session |
| **On demand** | **`POST /api/observability/sessions/{id}/evaluate`** | **the backend process** | **synchronous, one judge inference per evaluator** | **response body only — nothing is persisted** |

| Method | Path | Body / Result |
|---|---|---|
| `POST` | `/api/observability/sessions/{session_id}/evaluate` | Body `{evaluator_ids: string[] (1..5, built-in or custom ids), range?: "1h"\|"6h"\|"24h"\|"7d" (default 24h)}`. One Logs Insights query finds the log groups the session's spans are in; the engine then reads the session and judges it with each evaluator. Returns `{session_id, range, span_count, results[{evaluator_id, evaluator_name, evaluator_arn, value, label, explanation, span_context{traceId} \| null, token_usage{input,output,total}, error_code, error_message}], extraction_check}`. A result carrying `error_code` is a per-evaluator **partial failure** (row returned, request still 200). A live session carries no ground truth, so an evaluator that reads one is refused. |

Errors: `observability.session_spans_missing` (409 — no span records for the
session in the range yet; `detail.hint` explains spans land a couple of minutes
after the invoke), `observability.too_many_evaluators` (422),
`observability.evaluator_needs_ground_truth` (422), `run.evaluator_not_found` (422 —
an unknown evaluator id), the standard
`validation.invalid_request` (422 — >5 ids, empty list, bad range or id shape),
`observability.query_failed` (502 — Logs Insights failure/timeout). Another member's
conversation answers `404 observability.session_not_found`. Results are
**never written to the ledger**; re-run any time (each run costs one judge
inference per evaluator).

## Console Runtime Canary API — stages and refusals

The engine behind a Runtime canary is described in `docs/cn/interfaces/evaluation-engine.md` (§9a
eligibility, §30 verdicts). The rows below state what the stage actions and the creation route answer;
the backend's state-graph tests quote them.

| input | expected |
|---|---|
| `advance` to 50/50 then 1/99 (`allow_non_significant` on tie / insufficient-n) | `setup.ramp_stage 1 → 2`, `weights [50,50] → [1,99]`; a new round pops the previous `verdict` |
| BYOC agent / preset (`system_key`) / A2A agent as champion | `400 canary.agent_unsupported {agent_id, canary_capability {reason, reason_code}}`; inactive or hidden agent → `400 canary.agent_not_active` |
| second canary on the same agent while one is `running` | `409 canary.already_running` |
| `traffic` before `setup`; `verdict` before traffic; `complete` at stage 0 / 1; `advance` at 1/99 | `409 canary.stage_not_ready` with "run canary setup first" / "send traffic at the current weights first" / "reach the final 1/99 stage first" / "the final 1/99 stage must be completed, not advanced" |
| `traffic` without `dataset_id`; with a `simulated` dataset | `422 canary.dataset_required` / `422 canary.dataset_unsupported` |
| `cleanup` twice; `cleanup` on a `cleaned` row | 202 both times, not-found deletes swallowed, categories `skipped` |

## Console Workspaces API — routes, resolution, deletion and purge

- **Routes (all hub-global: none is scoped to a workspace):** `GET /api/workspaces` = `MEMBER` (returns only the caller's workspaces, `all_workspaces false`, no `role_arn`); `POST /api/workspaces`, `GET …/hub-identity`, `POST …/preflight`, `PATCH/DELETE …/{id}`, `POST …/{id}/purge`, `POST/GET …/{id}/bootstrap`, `GET/PUT …/{id}/grants`, `GET/PUT …/{id}/settings/visibility` = `ADMIN`.
- **Workspace resolution for every scoped route:** `X-Workspace` header → admin without header lands on `default`; a member with exactly one grant needs no header; several grants → `400 workspace.header_required {available}`; no grant → `403 workspace.forbidden`; unknown id → `404 workspace.not_found`; a member asking for an ungranted workspace → `403 workspace.forbidden` (the member is **not** told which role reaches it). A workspace whose `bootstrap_status != ready` serves reads only (`409 workspace.not_ready` on writes) — except `default`, which is never gated.

| input | expected |
|---|---|
| register → grant → purge | `POST /api/workspaces {id "hr-spoke", name, account_id, region "cn-north-1"}` 201 `bootstrap_status "registered"`; `PUT …/hr-spoke/grants {grant:[<member id>]}` 200 `{added 1, removed 0, granted_total 1}` (allowed before bootstrap); `POST …/hr-spoke/purge?dry_run=true` 200 `{purged false, rows {...}, resource_keys []}`; `POST …/purge` 200 `purged true`; the `(account_id, region)` slot is free again |
| `DELETE /api/workspaces/default` / `DELETE` a workspace that still owns rows in any scoped table | `400 workspace.reserved_id` / `409 workspace.in_use {rows:{table: count}}` naming what remains |
| `POST …/purge` on `default` / on a `ready` or `bootstrapping` workspace / with a live agent / racing another purge | `400 workspace.purge_refused {reason "default"}` / `409 … {reason <bootstrap_status>}` / `409 … {reason "agents"}` / `409 workspace.purge_refused` "changed while preparing" with nothing deleted; `?dry_run=true` deletes nothing |

## Console Workspaces API — bootstrap

Provisioning a registered workspace (`architecture.md` "Workspaces — multi-account/multi-region
environments"). Hub-global, administrator-only; the target is the path parameter, never the
`X-Workspace` header (the environment is not usable yet). Progress is polled through
`GET /api/jobs/{job_id}` with `X-Workspace: <workspace_id>`; `payload.stages` carries the
per-stage records `{name, status, detail}`, `payload.mode` the run's mode.

| Method | Path | Auth | Result |
|---|---|---|---|
| `POST` | `/api/workspaces/{workspace_id}/bootstrap` | admin | `202 {job_id, workspace_id, bootstrap_status, mode: "full", stages[]}` — queues the FULL staged job (`validate-access → iam → model-credential → storage → codebuild → gateway → registry → memory → observability → policy → finalize`); a retry after a failure is a resume (the stages the previous full job completed are carried forward as `succeeded` with the detail `already provisioned by an earlier run`). `400 workspace.default_not_bootstrappable` for `default`; `409 workspace.bootstrap_conflict {workspace_id, bootstrap_status}` while the workspace is `bootstrapping` or `ready`; `404 workspace.not_found` |
| `POST` | `/api/workspaces/{workspace_id}/bootstrap` with body `{"validate_only": true}` (or `{"stages": ["validate-access"]}`) | admin | `202 {…, mode: "validate-only", stages: [validate-access]}` — runs the `validate-access` stage ALONE: the hub's credentials are probed for every service the bootstrap needs in the workspace's region, nothing is provisioned, and when the job ends the workspace row is handed back the `bootstrap_status` it had (`registered` or `failed` — never `bootstrapping`, `ready` or a new `failed`). The job's terminal status is the verdict: `succeeded` with the stage detail `<region> usable · 5 services probed`, or `failed` with the stage's own sentence (`<service> <Operation> failed in <region>: <Code> — the hub's credentials must be able to provision this workspace`; `<service> is not usable in <region> (…) — region not supported`; `<service> <Operation> failed in <region> after 2 attempts (<redacted cause>) — transient — retry the bootstrap; …` after the one retry of a transport timeout / throttle / 5xx; `<service> endpoint (<service> · <region>) unreachable from this host after 2 attempts (<Operation>: EndpointConnectionError) — network/DNS, not the region: …` after the one retry of a resolved-but-unreachable endpoint, the host redacted to service + region; `cannot assume this workspace's role (…)`). A validate-only job is never carried forward by a later full run. A probe a backend restart interrupts is not re-run: startup marks the job `failed` (`interrupted by a backend restart before the probe finished …`) and hands the row back its status, so the next probe or full run is accepted (a full job interrupted the same way is resumed instead). Any other `stages` subset is `422 workspace.bootstrap_stages_unsupported {stages, supported}`; the same `400` / `409` / `404` as the full run apply. The release smoke `backend/scripts/e2e_workspace_region_smoke.py` drives this mode (deploy.md §8.1) |
| `GET` | `/api/workspaces/{workspace_id}/bootstrap` | admin | `{workspace_id, bootstrap_status, job: {id, status, mode, stages[]} \| null}` — the latest run of either mode, so a browser that did not start it can find and watch it (live polling stays on `GET /api/jobs/{job_id}`). `404 workspace.not_found` |

## Console Workspaces API — member visibility

Who sees the resources members create in a workspace (upstream #262 /
#263). Hub-global, administrator-only; the target is the path parameter, like grants.

| Method | Path | Auth | Result |
|---|---|---|---|
| `GET` | `/api/workspaces/{workspace_id}/settings/visibility` | admin | `{resource_visibility: "shared" \| "isolated"}` — absent or unknown stored values read as `shared`. `404 workspace.not_found` for an unknown id. Every row of `GET /api/workspaces` carries the same `resource_visibility` |
| `PUT` | `/api/workspaces/{workspace_id}/settings/visibility` | admin | body `{resource_visibility: "shared" \| "isolated"}` → the stored value; any other value is `422`. Changes no resource and applies from each member's next request (the workspace row is re-read per request). Works on a workspace that is not bootstrapped yet |

**What `isolated` changes.** A member sees a resource only when its `created_by` is their
`users.id`, is `null`, or names a *current* administrator; administrators see everything.
A hidden resource answers the kind's **existing** not-found — `dataset.not_found`,
`run.not_found`, `pipeline.not_found`, `online_eval.not_found`, `evaluator.not_found`,
`canary.not_found`, `kb.not_found`, `memory.not_managed`, `agent.not_found`
(every `/api/agents/{id}*` and `/api/chat/{id}*` route, `/v1`), `job.not_found`,
`registry.record_not_found` (a hidden agent's A2A record), `memory.actor_not_found` — so
a hidden id is indistinguishable from a missing one, and it lands before any AWS call and
before the policy gate. Lists filter in SQL before `total` / paging (`GET
/api/eval/runs`, `/api/runtime-canaries` cap after filtering);
create-time references are checked (`POST /api/eval/runs`, `/api/eval/pipelines`,
`/api/eval/datasets/from-sessions`, canary actions: a hidden dataset or run is a missing
one; a hidden custom evaluator is an unknown one — `run.evaluator_not_found`,
`online_eval.evaluator_unsupported`, `canary.evaluator_unsupported`). Agents: `POST /api/agents` and `…/redeploy` refuse a
pinned KB / memory the caller cannot see (`kb.not_found` / `agent.memory_not_managed`;
redeploy checks only pins **added** relative to the stored spec), and a skill bundle
attached without a Registry record (`agent-skills/<id>/<name>/`) that only agents hidden
from the caller carry (422 `agent.reference_missing`, `kind: skill` — the answer another
bucket's path gets); the `agent.name_exists`
409 carries `agent_id: null` when the holder is hidden; KB summaries / details carry
`attached_agent_count` (every mounting agent) next to `attached_agents` (visible names
only); `memory.in_use` / `kb.has_attached_agents` / `identity.connection_referenced` 409s
keep the true count but name only visible agents. `/v1`: an access credential sees what its **account
currently** sees — a hidden agent is `404 agent.not_found` on invoke and absent from
`GET /v1/agents`; an administrator's credential is unrestricted.
Observability rows (traces, sessions, the Chat trace rail `GET /api/traces/{session_id}`)
attributable to a hidden agent are dropped and their details `404`; memory-console actors
`<hidden agent>__<human>` and the sessions / namespaces carrying them are dropped or `404`.
Overview: `registry_assets.agents` is the viewer's; `active_sessions` counts the
conversations the caller opened on the agents they may see, in BOTH modes
(`sessions_scope: own`; an administrator's is the environment's, `environment` —
users-and-ownership §7.5). The evaluation
figures are over the evaluations the caller may read in BOTH modes — what they started and
what is on an agent they created; the environment's for an administrator
(users-and-ownership §7.6) — and say so: `eval_runs` / `eval_pass_rate` /
`services.evaluation` with `eval_scope: own | environment`, and
`GET /api/overview/online-quality` (cached per member) with `scope`. Internal paths
(deploy, resume, workers, purge, presets) are never filtered. A member's own `/v1` access
credentials and own chat sessions are theirs alone in both modes; policies stay shared.
**Chat sessions by id.** Chat sessions are personal in BOTH modes:
`GET …/history`, `GET …/memory?session_id=`, `POST …/sessions/{sid}/stop`, the reattach
stream and a `POST /api/chat/{agent}` naming an existing `session_id` answer another member's
session `404 chat.session_not_found` under `shared` as under `isolated` (own session, or any
as an administrator — one resolver, `routers/chat._session_for`). The
observability by-id surfaces (`GET /api/traces/{sid}`, observability session / transcript /
trace details, previews, on-demand scoring), the observability `traces` / `sessions` lists and
the Memory page's per-user reads follow the same own-sessions predicate **in both modes**:
another member's session is
`observability.session_not_found` / `observability.trace_not_found` / `chat.session_not_found`
and its rows are dropped; an administrator reads everything. The evaluation pages' session
pickers (`GET /api/eval/agents/{id}/log-streams`, `GET /api/eval/log-sessions`) drop those rows
too, and a session whose ledger row names no creator is its first actor's. The observability,
evaluation and memory reads also ask for a member permission (`agents.deploy | eval.run`,
`eval.run | agents.deploy`, `memory.manage | agents.deploy`; 403 `auth.permission_required`
with `detail.any_of`) — `docs/cn/interfaces/users-and-ownership.md` §7.1. A session with no
ledger row is read by the creator of the agent that served it — until that agent is
deleted — and by an administrator (§7.5 there). `GET /api/policy-engines/{engine_id}/entities` stays
member-readable (authoring needs the ids; they are not secrets).

## Console Model Providers API — owner-bound providers

Model providers are owner-bound resources. Every signed-in member
registers their OWN providers (`scope: personal` — visible to them and to administrators only),
reads / changes / deletes them, adds models, probes and registers keys; an administrator does
everything, shares a provider with the workspace (`scope: workspace`) and may change or delete
members' rows. Hub-global (`/api/settings` prefix). Contract:
`docs/cn/interfaces/model-registry.md` §4 / §4.1; ownership rules
`docs/cn/interfaces/users-and-ownership.md` §10.

| Method | Path | Auth | Result |
|---|---|---|---|
| `GET` | `/api/settings/model-providers` | member | `{catalog_version, providers[], models[], workspaces[], warnings[]}` narrowed to what the caller may see: workspace-scope providers + the caller's personal ones (and only their models / probe warnings); `workspaces` is `[]` for a member. Every provider carries `created_by` (users.id), `created_by_name`, `scope`, `owned` |
| `POST` | `/api/settings/model-providers` | member | body `ProviderCreate` + `scope?` + `api_key?` (write-only — probed against the endpoint FIRST, `422 model_provider.probe_failed` stores nothing; then written to the row's SSM SecureString by the console host and registered with Identity; the response carries the key's last four characters only (`ProviderOut.key_last4`; `ProviderOut` has one flat credential shape); `502 model_provider.ssm_write_failed` names the IAM statement). A member's row is `personal` (omitted or explicit; `workspace` → `403 model_provider.forbidden {scope, action: scope}`); an administrator's defaults to `workspace`. A personal provider's SSM parameter / Identity provider are owner-derived (`launchpad-user-<uid>-<name>-api-key` / `launchpad-user-<uid>-<name>`, no host-env variable) — a different `credential_ssm_parameter` is `422 model_provider.invalid_ssm_parameter {expected}`. An administrator's shared provider may name the operator's own parameter the deployment was given for the model gateway's key (`model_key_parameter`); it is read only, so `api_key` together with it is `409 model_provider.key_parameter_read_only {ssm_parameter, own}` before anything is probed or stored |
| `GET` | `/api/settings/model-providers/{provider_id}` | member | the row, or `404 model_provider.not_found` when it does not exist OR is another member's personal provider (indistinguishable) |
| `PUT` / `DELETE` | `/api/settings/model-providers/{provider_id}` | member (creator-or-admin) | `DELETE`: `409 model_provider.in_use {referrers, agents[{id, name, workspace_id, system_key}], roles[{role, field, model_ids}]}` while a non-deleted agent spec (system presets included), a platform-role override or an evaluator names one of its models. After the visibility 404: `403 model_provider.forbidden {provider_id, action, created_by, created_by_name}` for anyone but the creator or an administrator — raised before the body is validated; a NULL creator is an administrator's. `scope` on `PUT` is administrators only; **sharing (`personal → workspace`) transfers the row to the workspace — `created_by` becomes NULL, the former creator loses every mutation right**; on a workspace-scope row `base_url`, `credential_ssm_parameter` and `api_key` are administrators only too — a non-admin creator changing one of them is `403 model_provider.forbidden {action: base_url \| credential_ssm_parameter \| api_key, scope: workspace}` (an unchanged echo of the same value is not a change); a personal row's `credential_ssm_parameter` cannot be changed (422). A `base_url` change on a row holding a registered key needs `api_key` in the same body, otherwise the stored key is cleared (console-written SSM parameter, Identity provider, hub record, cache — best-effort) and the row is `configured: false` until a key is entered again; the journal note names the old and new host |
| `POST` | `…/{provider_id}/credential`, `…/probe`, `…/models`; `PUT` / `DELETE` / `POST …/probe` on `…/models/{model_ref}` | member (creator-or-admin on the provider) | same two gates; `is_default` on a model stays an administrator's (`403 … action: is_default`); `POST …/credential` (with or without a body) on a workspace-scope row is an administrator's (`403 … action: credential` — a body-less call registers the OPERATOR's parameter for the row's Identity provider, a typed key overwrites it). `POST …/credential {api_key}` (or `PUT /{id} {api_key}`) = "replace key": probe → SSM write → Identity rotation, `CredentialOut.last4`; an empty body keeps the SSM-read registration. `DELETE /{id}` deletes a console-written parameter best-effort (residue in the journal note), drops the hub's cached key for the name and marks the hub / spoke `model_credentials[<name>]` record `configured: false` — a same-named successor provider starts unconfigured |
| `GET` | `/api/settings/model-providers/changes?target_id=` | admin | the journal; `target_id` narrows it to one provider's audit trail (one row per create / update / scope flip / key entry / delete — console user, provider, action, time, host and scope in `before` / `after`, a key's last four characters at most) |
| `PUT` | `/api/settings/model-providers/workspaces/{workspace_id}/models` | admin | the per-workspace flags |

**What a user may USE.** `GET /api/capabilities` lists, for the caller, the
models of workspace-scope providers plus the caller's own personal providers (administrators:
everything) — every picker reads it. Naming another member's personal provider's model is refused
where it is named: `POST /api/agents` / `POST /api/agents/{id}/redeploy` → `422
agent.model_not_visible {model_id}` (its owner or an administrator may deploy it); an evaluation
run's `actor_model_id` → `422 run.model_not_visible`; a platform role → `422
models.model_not_allowed` reason `personal_scope`; a judge / derived evaluator's `model_id`
(`POST /api/eval/evaluators`, `PUT /api/eval/evaluators/{id}`), the judges of an evaluation-assets plan at approval,
a recommendation's `model_id` (`POST /api/eval/runs/{id}/recommendations`) → `422
models.model_not_visible {model_id}` (the hub would spend the other member's key).

`base_url` needs no operator allowlist: any public https host passes;
the console host resolves it before every request and refuses loopback / private / link-local /
IMDS / internal names (`422 model_provider.invalid_base_url`). `model_provider_allowed_hosts`
(non-empty = lock mode) and `model_provider_denied_hosts` are operator yaml / env settings; a
refusal is `422 model_provider.host_not_allowed {host, setting, mode: lock | deny}`.

## Console Model Roles API — platform model per job

Which catalog model the platform itself uses or pre-selects for each job (upstream #275
subset: roles only — no prices, Claude SDK or codex roles). Hub-global; the tab lives on
Settings → Model Providers (`?view=roles`). Contract: `docs/cn/interfaces/model-registry.md` §12.

| Method | Path | Auth | Result |
|---|---|---|---|
| `GET` | `/api/model-defaults` | member | `{roles: [{role, field, model_id, default, overridden_by, updated_at, needs_tools, allow_empty, default_disabled, kind, calibration}]}` (`calibration`: the `judge` role only, else `null` — `{state: unset\|calibrated\|uncalibrated, fingerprint, model_id, recorded_at, below_bar[{tier, evaluator, kappa, false_pass_rate, false_fail_rate, note}]}`: whether the built-in judge prompts of this build were calibrated with the role's model, and the evaluators that stayed under the bar in that calibration) — roles `agent_default`, `judge`, `judge_fallback`, `failure_detection`, `actor`, `prompt_opt`, `memory_extract` (Settings-backed, `kind: chat`) and `embedding` (the registry's active embedding row, `field: ""`, `kind: embedding`); a member reads the same rows with `overridden_by` redacted to `""` when overridden (the Model roles tab is read-only for members; writes stay admin); `model_id` = the administrator's override, else env / `launchpad.yaml` / the built-in default (`default`); `overridden_by` is null when not overridden. The V2 pickers pre-select from here |
| `PUT` | `/api/settings/model-roles/{role}` | admin | body `{model_id, accept_uncalibrated?}` → the role row; `judge` pointed at a model without a calibration record: `409 model_role.judge_uncalibrated {role, model_id, fingerprint, calibrated_models}` until repeated with `accept_uncalibrated: true` (the journal row keeps the acceptance) (`embedding`: the registry's guarded default flip — `409 embedding.reindex_required` while any vector index holds documents). `404 models.unknown_role`; `422 models.model_not_allowed {role, model_id, reason}` (`empty \| not_in_catalog \| not_chat \| not_embedding \| disabled \| personal_scope \| no_tool_use` — a role accepts only an enabled chat row of the registry, tool-capable where the role runs tools; `""` only for `judge_fallback`). Persisted in `platform_settings`, applied at once (no restart), journaled as `model_catalog_changes` `model_role.set` (audit-only: the catalog version does not move) |
| `DELETE` | `/api/settings/model-roles/{role}` | admin | → the role row at its default again; journaled `model_role.reset` (a no-op without an override writes nothing) |

A model (or provider) a role points at can neither be deleted nor **disabled** —
`409 model.in_use` / `model_provider.in_use` with the setting referrers (`{kind: setting, id:
<field>, role, model_ids}`, `suggest: "repoint"`) — until the role is repointed. Probing a role's
model is the registry's own `POST /api/settings/model-providers/{provider_id}/models/{model_ref}/probe`.

## Console Accounts API

`/api/auth/*` signs people in to the console. `/api/users/*` manages their accounts.
Everyone signs in at the shared identity provider (OpenID Connect), and the console then
issues its own session cookie. The console has no registration route, no local passwords,
no password policy, and no per-account lockout. The one local password is the built-in
administrator's. The contract is
[cn/interfaces/users-and-ownership.md](cn/interfaces/users-and-ownership.md) §9. The
overview is in [architecture.md](architecture.md#sign-in-accounts-and-authorization).

| Method | Path | Auth | Result |
|---|---|---|---|
| `GET` | `/api/auth/status` | open | `{auth_required, authenticated, sso_login_url, apply_url, session_ended, username, user_id, role, email, account_expires_at, permissions}`. The identity fields are null (`permissions` is `[]`) until the caller is signed in. `sso_login_url` is `/api/auth/oidc/login` while a provider is configured, and null otherwise. `apply_url` is `/api/auth/oidc/apply` while the provider's application page is open, and null otherwise. `session_ended` says why the session cookie on this request is no longer accepted: `auth.account_disabled`, `auth.account_expired`, `auth.account_removed`, or `auth.session_ended`. It is null for a request without a cookie that this console signed. |
| `GET` | `/api/auth/oidc/login?next=<path>` | open | Starts the sign-in. Answers `302` to the provider's authorization endpoint (Authorization Code with PKCE). `next` is the console path to return to. The browser navigates here. It is not a fetch target. |
| `GET` | `/api/auth/oidc/callback` | open | Receives the provider's answer. The backend validates the ID token, maps the identity to a `users` row, sets the `launchpad_session` cookie, and answers `302` to `next`. A refused sign-in answers `302 /?auth_error=<code>`. |
| `POST` | `/api/auth/oidc/backchannel-logout` | open | Called by the provider with the form field `logout_token`. A valid token ends every console session of that account. |
| `GET` | `/api/auth/oidc/apply` | open | Sends somebody without an account to the provider's own application page (`302`). `404 applications.not_supported` when this console takes no applications. |
| `POST` | `/api/auth/login` | open | The built-in administrator only. Body `{username, password}`. Sets the `launchpad_session` cookie and answers `{ok, auth_required, expires_at}` with the identity fields. Any other name answers the same `401 auth.invalid_credentials` as a wrong password. |
| `POST` | `/api/auth/logout` | session | Ends every session of the caller's account and clears the cookies. Answers `{ok: true, logout_url}`. The console navigates to `logout_url`, the provider's end-session address, when it is set. It is null for the built-in administrator. |
| `GET` | `/api/users?q=&status=all\|pending\|active\|expired\|disabled&limit=&offset=` | admin | `{items, total, limit, offset}`. An item is `{id, username, email, role, role_source, status, state, expires_at, days_remaining, created_at, last_login_at, login_count, permissions, workspaces}`. `role_source` is `idp_group` for an administrator by the provider's group, and null otherwise. |
| `GET` | `/api/users/stats` | admin | `{total, pending, active, expired, disabled, expiring_soon, registered_last_7d, active_last_7d, registrations, top_domains, valid_days, deletes_identity}`. `expiring_soon` counts active accounts with 3 days or less left. `registrations` is the number of accounts created on each of the last 14 days. `deletes_identity` says whether deleting an account here also deletes it at the provider. |
| `GET` | `/api/users/{user_id}/groups` | admin | `{known, groups[]}` — the bare names of the groups the account is in at the identity provider, asked of its directory now (nothing is kept or written). `known: false` = the directory did not say (no directory with this provider, the call failed, the account is not there, or another identity holds its address there today); `groups` is then empty, which is not "in no group". The Users page reads it to show a data-service role an account holds through a group. `404 users.not_found` |
| `PATCH` | `/api/users/{id}` | admin | Any of `status` (`pending`\|`active`\|`disabled`; `active` on a pending account approves it and starts its validity window), `role`, `extend_days`, `expires_at` (`null` = never expires), `permissions` (`{permission_key: bool}` sets the keys it names; `null` returns the account to the defaults), and `workspaces` or `workspace_ids` (full replacement of the account's workspace grants; sending both is 422). An unknown key is 422. Answers the account in the list's item shape. |
| `DELETE` | `/api/users/{id}` | admin | Removes the account on both sides or not at all: after the two guards below, the account at the identity provider is deleted first, then the console's row. `{"ok": true, "identity": "deleted" \| "absent" \| "unmanaged"}` (`unmanaged`: this provider's accounts are not the console's to delete — only the console account went). `409 users.self_delete` for the caller's own row; `409 users.last_admin` when the row is the last active, non-expired administrator (the config admin does not count); `409 users.identity_kept` / `users.identity_function_outdated` when the provider's account stays — nothing is changed then. The person's grants in the data service are taken back first, by the provider's function: `data_grants_revoked` in the answer says how many; `409 users.sole_data_owner` (`detail.namespaces`) while the person is the only owner of a data domain, nothing changed; `503 users.delete_unfinished` when the function did not finish — the console account is kept, some or all of the grants may be gone, deleting again finishes it (`cn/interfaces/users-and-ownership.md` §9) |
| `GET` | `/api/users/applications?offset=&limit=&q=` | admin | One page of the applications that wait at the provider, by login name (`limit` 1 to 100, default 50; `q` keeps the login names that contain it): `{items: [{id, username, contact_email, applied_at, source, approvable, problem}], total, offset, limit, unclassified, unclassified_total, groups, registration: {open, reason}}`. `total` is how many wait in all (with `q`, how many match). `409 applications.function_outdated` while the identity stack is older than the console. |
| `POST` | `/api/users/applications/reject` | admin | Body `{applications: [{id, username}]}`, 1 to 100, each once. Rejects them in one call: `{rejected, not_found, refused}`, each a list of `{id, username}`; `refused` entries carry `why` (the provider kept that one). |
| `POST` | `/api/users/applications/{application_id}/approve` | admin | Body `{groups?, workspace_ids?, extend_days?, expires_at?, permissions?}`. An unknown key is 422. Approves the application at the provider and creates the approved console account. Answers that account. |
| `POST` | `/api/users/applications/{application_id}/reject` | admin | `{ok, rejected}`. Deletes the application at the provider. The login name is free again. |

The three sign-in routes under `/api/auth/oidc/` answer `404 auth.oidc_disabled` while no
provider is configured. The built-in administrator is then the only account that can sign
in.

A person's `/v1` access credentials (`/api/auth/api-credentials`, `/api/auth/pairings/*`)
are described in [cn/interfaces/api-access.md](cn/interfaces/api-access.md).

**Accounts.** The console creates no account through `/api/users`. A first sign-in at the
provider creates a `pending` member row and answers `auth.account_pending`. An
administrator approves it with `PATCH /api/users/{id} {"status": "active"}`. The approval
starts the validity window of `auth_account_valid_days` days (default 90) unless the same
patch sets the expiry. Somebody without an account at the provider applies on the
provider's own page, and an administrator decides the application through
`/api/users/applications`. A newly approved member holds one permission, `identity.grant`.
An administrator grants the others by name: `agents.deploy`, `agents.delete`,
`agents.convert`, `eval.run`, `identity.manage`, `memory.manage`, and `policy.manage`.

**Refused sign-ins** (`302 /?auth_error=<code>`):

| Code | Meaning |
|---|---|
| `auth.account_pending` | The account waits for an administrator's approval. This is the normal result of a first sign-in. |
| `auth.account_disabled`, `auth.account_expired` | The account's row says so. |
| `auth.oidc_unavailable` | The provider cannot be reached, its certificate is not trusted, or it answers a 5xx. |
| `auth.oidc_no_email` | The ID token carries no usable e-mail address. |
| `auth.oidc_identity_conflict` | The e-mail address already belongs to another identity's account, or no user name is free. |
| `auth.oidc_denied` | The provider answered `error=`. For example, the person cancelled. |
| `auth.oidc_state_mismatch` | The sign-in transaction is missing, expired, or not this browser's. |
| `auth.oidc_exchange_failed` | The provider refused the code exchange with a 4xx. |
| `auth.oidc_invalid_token` | The ID token failed validation. |
| `auth.oidc_misconfigured` | The provider's discovery document is unusable. |

**Last-admin / self guards** (`PATCH` and `DELETE /api/users/{id}`, before any write):
`409 users.last_admin` when the change would leave zero active, non-expired `role=admin`
rows — demoting (`role=member`), disabling, re-pending, setting a past `expires_at`, or
deleting the only one, including an administrator doing it to themselves. The
config-driven built-in admin does **not** count: it is a break-glass credential, so at
least one real administrator row must remain (promote another account first).
`409 users.self_delete` when an administrator deletes their own row (the config admin
has none). `detail {user_id, username}`. An account that is an administrator by the
provider's group answers `409 users.role_from_provider` to a change of its role or
validity.

**The built-in administrator's sign-in** (`POST /api/auth/login`). The account is named
`local-admin` and has no `users` row. It is the way in while the provider is down, and it
approves the first accounts. A wrong name or password is `401 auth.invalid_credentials`.
The route has no per-name lock. It counts failed sign-ins per source address and allows
`LAUNCHPAD_AUTH_LOGIN_IP_LIMIT` (default 20) failures within
`LAUNCHPAD_AUTH_LOGIN_IP_WINDOW_SECONDS` (default 300) seconds. The window is checked before the
password. Once a source address has that many failures, every further attempt from the
address answers `429 auth.rate_limited`, the correct password included, until the oldest
failure leaves the window. A limit of `0` turns the window off. The 429 carries a
`Retry-After` header and `detail: {retry_after}` in seconds. Behind the console NLB every
caller shares the NLB's private address, so the operator then signs in on the host's own
address. The state is in the backend process, and a restart clears it. Each window trip is
a `WARNING` on the `launchpad.auth` logger, and the line never contains the password.

**Sessions.** The `launchpad_session` cookie is `HttpOnly`, `SameSite=Lax`, and
`Path=/api`. It carries `Secure` in production mode, whenever a provider is configured,
and with `LAUNCHPAD_AUTH_COOKIE_SECURE=true`. Its lifetime is
`LAUNCHPAD_AUTH_SESSION_TTL_SECONDS`, 8 hours by default and at most. The lifetime is
absolute. Activity does not extend it, and the cookie never outlives the account's
validity. The role is not in the cookie. Each request reads the `users` row, so a
disabled, demoted, expired, or deleted account loses access on its next request. A
session also ends when the account signs out, when the provider reports that the
identity's session ended, and when the provider's directory says the person may no longer
sign in.

**Session secret.** The cookie is signed with a random 32-byte secret generated on first
start and persisted at `data/session_secret` (0600; `LAUNCHPAD_SESSION_SECRET_FILE`), or
with `LAUNCHPAD_SESSION_SECRET` when set. To sign everyone out, set a new value, or delete
the file and restart the backend.

A request without a valid session, or without the right to a route, gets one of these
errors:

- `auth.required` (401). The cookie is missing, tampered with, or expired, or the account
  has since been disabled, expired, or deleted. `detail.reason` carries the
  `session_ended` code when the session was ended.
- `auth.forbidden` (403). A member session called an administrator's route.
- `auth.permission_required` (403). `detail.permission` names the missing member
  permission.
- `users.not_found` (404). No account has the id in the path.
