# The signed-in user's identity on an Agent's calls to COA

COA's side — key names, what COA verifies, what it answers — is in
`coa/docs/cn/interfaces/mcp-service-identity.md` §3a. This page is the
Launchpad half: where the token comes from, the path it travels, what happens without one,
and how to check it on a deployed environment.

## 1. What is sent

On a `tools/call` of a tool of the COA Gateway target (`Settings.coa_gateway_target`, default
`coa`; tools `<target>___<tool>`) — and on no other request:

| `params._meta` key | Value |
|---|---|
| `coa/user-token` | The signed-in user's access token from the shared identity provider: client `launchpad-web`, audience exactly `coa-mcp-delegated`, 900 seconds. Absent when the turn has no user. |
| `coa/caller-ref` | `{agentId, sessionId, turn, entry}` (display only), `userSub` with a token (the provider's `sub` of the account the turn belongs to — COA refuses a token of somebody else), `noUserReason` without one. `entry` says which entrance the turn came through: `console` for a console session, `api` for the public `/v1` API (absent for a call with no person behind it). |

`sessionId` is the conversation as the user sees it, never the derived per-principal runtime
session; `turn` is an opaque id minted per turn (it is also in the hub's log line of the turn).

## 2. Where the token comes from

Token exchange is switched off at the provider and `launchpad-web`'s own access tokens
already carry the audience, so the grant is the **refresh grant** and the provider needs no
setting for it. The sign-in's refresh token is kept server-side (`oidc_sessions.refresh_token`),
encrypted with a key derived from the session secret. Once per turn, before the turn's
Runtime call, `services/coa_delegation.user_token` trades it for a fresh access token
(`scope=openid email profile`, so an optional client scope of another use never widens it),
stores the refresh token the provider hands back, and checks — without trusting the token —
that it names this account and exactly the delegated audience. Nothing is cached: a turn may
last as long as the token.

**A turn longer than its token.** A Harness turn may run for an hour; its token lasts 15
minutes and the runtime cannot ask the hub for anything. So the hub pushes
(`services/turn_credentials.py` — one loop for the two credentials a turn carries, this
token and the policy interceptor's principal token): while the turn's Runtime call is open
it trades the refresh token again three minutes before the carried token expires
(`RENEW_MARGIN_S`; a third of the lifetime when that is less) and invokes the SAME runtime
session — same endpoint, same workload user — with `payload["launchpad"]["renew"] = {turn,
coa?, principal?}` and an empty prompt (`agentcore/runtime.send_turn_update`). `turn` is the
id the turn's own request carried as `payload["launchpad"]["turn"]` (and as the caller
reference's `turn`). The carrier swaps the credentials of the running turn that id names,
answers `{"launchpad_renewed": true|false}` and never starts a turn for that request; a
renewal for another turn, a user token for a turn that has none, or a renewal when no turn
is running changes nothing. A provider outage or an undelivered renewal is retried every 20
seconds; a renewal the provider refuses ends the account's sessions as at the start of a
turn and the running turn keeps the token it has, which COA stops accepting within a minute
(its own check with the provider). The caller reference of the turn — and so COA's audit
lines and trace records — is the same before and after.

`user_token(user_id, scope=…, audience=…)` is the one function through which the console
obtains a token of the signed-in user for another service; a second use passes its own scope
and audience.

| The provider's answer | The turn |
|---|---|
| a token | carries it |
| unreachable, 5xx | runs without a token, `noUserReason: token_unavailable` |
| `invalid_grant` on every sign-in the console holds for the account (disabled, signed out, session ended), or no usable refresh token | **refused**: 401 `auth.sign_in_again` before any Runtime call; the account's console sessions end and the directory check for it runs at once. Never traded for the service identity. |
| any other refusal, or a token for another audience | refused: 503 `coa.delegation_misconfigured` (the console's client registration; sessions untouched) |

## 3. The path

The hub chooses one of two paths per gateway (`coa_seal.for_workspace`); an agent's code
has no say. §7 describes the sealed path in full.

| The gateway of the turn | How the token reaches the call |
|---|---|
| its interceptor is attached (the hub's ledger; `lpcoa-deploy up` / `upgrade` attach it, §7) — **sealed** | the hub seals the token into the principal token of the turn; the interceptor opens it and writes both keys onto the call. The runtime never holds the token |
| no interceptor — **carried** | the hub hands the token to the runtime, which adds both keys to the call |

1. **Hub** (`services/invoke.py`, `services/principal_mint.py`), only for an agent whose
   spec declares a tool of the COA target. Sealed: the `coa` claim of the principal token
   holds the sealed token, or the reason there is none. Carried:
   `payload["launchpad"]["coa"] = {tools, gateway, caller, token?}` in the one
   `InvokeAgentRuntime` request of the turn, beside the principal token. On neither path is
   the token an environment variable of the runtime, a tool argument or part of the prompt.
   A long turn gets its renewals the same way, in further requests to the same runtime
   session (§2).
2. **Runtime** (`templates/principal_carrier.py.tmpl`, shipped by both Harness templates —
   the DeepSeek template shares the module and the Gateway client — and by the plain
   `zip_runtime` template). Sealed: the runtime carries the principal token and nothing
   else; it cannot read the claim. Carried: the delegation is taken OUT of the payload when
   the turn starts, held per process for that turn only, and added to `_meta` of
   `tools/call` requests that name a tool of the target AND go to the workspace's own
   Gateway URL.
3. **Gateway interceptor** (`policy/interceptor/core.py`, the sealed path). On a
   `tools/call` of the target named by its environment (`LAUNCHPAD_COA_GATEWAY_TARGET`,
   written by the `policy-interceptor` bootstrap stage) it verifies the principal token,
   opens the sealed value with the gateway's seal key and writes `coa/user-token` and
   `coa/caller-ref`, with `agentId` the agent it identified from the IAM caller. Whatever
   the runtime sent under the two keys is discarded, and on every other request the keys
   are removed. It does not verify the person's token: COA does. A call of the target that
   is not a person's, with that person's token, is refused there (§4; amendments 17 and 18).
4. **Console "try a tool"** (`services/mcp_client.py`): a COA tool is called with the console
   user's token and `agentId: "hub"`; where the gateway has its interceptor, the token is
   sealed into the hub's own principal token like an agent's. A call the interceptor
   refuses for want of a person's
   identity (the built-in administrator, a token that could not be had or sealed) is answered
   `gateway.data_identity_required` — `detail.reason` is the interceptor's word, the message
   the text a conversation shows for it; 503 for a reason that passes on its own
   (`token_unavailable`, `seal_unavailable`, `sealed_token_unreadable`), 403 otherwise.
   The console's copy for that code is the Chat
   notice's sentence for the reason (`apiErrors.gateway.data_identity_required` nests
   `v2.chat.dataIdentity.reason.<word>`): one set of sentences. Without the interceptor the
   same call reaches COA and comes back as the tool's error (§4).

**Which runtimes a person's token can go with** (`coa_delegation._carried`). All of them
need the principal carrier (platform switch `policy_gateway_interceptor` — one runtime
session per principal, one turn at a time):

| Path | Runtimes |
|---|---|
| sealed | a Harness (both templates) and the platform's plain `zip_runtime` template: the runtime holds only the principal token, which it cannot read |
| carried | a Harness only: the token itself is in the runtime, so it goes only to code the platform renders, which keeps a turn's credentials to that turn and that principal |

A converted code bundle, a BYOC agent, an A2A-protocol agent and anything deployed while
the carrier was off are `unsupported_runtime` on both paths (§4).

**A person's `/v1` call** (`docs/cn/interfaces/api-access.md`). A `/v1` call that carries an
access credential is that person's turn exactly as a console turn is: the same client, the
same audience, the same 15 minutes, the same renewal. One thing differs: the token is traded
for the **credential's own** kept refresh token (`user_token(..., credential=)`,
`Principal.credential`), never for a console sign-in of the same account — so the credential
works when no console session exists and stops when its own sign-in stops. A refusal of the
provider is `401 auth.sign_in_again` and ends that credential; unlike a console turn's it
leaves the account's console sessions alone (the directory is still asked about the person
at once).

## 4. Calls without a user token

**COA refuses them** (`coa/docs/cn/interfaces/mcp-service-identity.md` §3a): a
`tools/call` of a COA tool without the person's token comes back as the tool's error,
`coa.identity.no_user: no data was read (reason: <word>). <sentences>` (the interceptor,
where one is attached, refuses first with `coa_identity_required:` and the same words). The
turn itself is sent and answered; the agent reports that it could not read the data, in its
model's own words — so the sentences say whether asking again helps and who can change it,
and the Chat page draws a notice of its own under the failed tool call, in the console's
language, by the `<word>` (`frontend/src/lib/data-identity.ts`, one sentence per word of
`policy/interceptor/core.py` `COA_REASON_SENTENCES`; a refusal that names no word reads as
`not_stated`). These cannot use COA tools:

| Caller | `noUserReason` |
|---|---|
| an internal call through the invoke chain with no principal | `system_task` |
| the built-in administrator | `builtin_admin` |
| an agent acting for nobody | `agent_to_agent` |
| a user's turn on a runtime the gateway's path cannot serve (§3): a converted code bundle or a BYOC agent, anything deployed while the principal carrier was off, and — on a gateway without its interceptor — the plain `zip_runtime` template | `unsupported_runtime` |
| identity provider unreachable — **everybody's** turn, on every agent, for as long as it lasts | `token_unavailable` |
| an identity provider whose adapter issues no such token (`generic`) | `provider_unsupported` |
| sealed path: the hub cannot seal the token for the gateway (no readable seal key, or none the live bundle names) | `seal_unavailable` |
| sealed path: the sealed token does not fit the principal token | `token_too_large` |

The reason picks the hint in the refusal and is written to COA's audit line; it decides
nothing. What to do in each case: publish the agent with the Harness method (the plain
`zip_runtime` template qualifies too where the gateway has its interceptor; converted
bundles and BYOC code qualify on neither path);
sign in with a personal account instead of the built-in administrator (break-glass only);
let the agent that holds the COA tools face the person instead of sitting behind another
agent; wait for the identity provider; for the two sealing reasons, tell an administrator
(§7, the seal key).

An agent invoked by another agent over A2A, and an A2A-protocol agent, do not receive the
hub's payload. Their COA calls carry no principal token and neither key — the contract's
"no token" all the same, refused like the rest: by the interceptor where one is attached,
else by COA with `not_stated` on its audit line.

**The interceptor refuses the same calls first, where it is attached**
(`policy-principal-contracts.md` amendments 17 and 18): a call of the COA target is
forwarded only with a verified principal token that names a person AND holds a sealed
token the function can open; the function then writes the `coa/user-token` key itself. It
is attached by a command of the deployment, with or without a policy engine (§7); the hub
never attaches it. On a gateway without one the refusal is COA's. Online evaluation sends no turn at all (it scores
conversations that already happened).

### 4.1 A replay the platform runs is not a call without a user

An evaluation run replaying a dataset, a round of canary traffic and an optimiser's rollouts
are sent by the evaluation worker (`services/strands_eval/`), not through the invoke chain.
If they carried neither key, COA would answer them under its service identity
— whoever held `eval.run` could read, through a dataset of their own questions, whatever that
identity was granted. So **a replay reads data as the person who started it, or not at all**
(`policy-principal-contracts.md` amendment 16):

* `coa_delegation.for_replay` trades one of the initiator's live console sign-ins for their
  access token — through `user_token`, the one place a kept refresh token is traded —
  when the job is prepared and again at every re-issue of the job's credential (every 300 s
  while the job runs). The token is **sealed into the job's principal token**
  (§7): the job's file holds that token and nothing else — never a COA token in the clear,
  in any state — and the worker carries one thing. The interceptor opens it and writes it
  onto the call with `coa/caller-ref` `entry` = `replay` and `turn` = `replay:<job id>`.
  COA verifies the token and authorises that person; its audit row names
  them as `end_user` and the job in the turn reference.
* There is no fallback. Where a person's own turn would go to COA without a token (the table
  above) and have its COA calls refused there, a replay of an agent that can reach COA is
  REFUSED as a whole, before anything is sent:

  | Situation | Code (409 at the request, or the run's / row's error) |
  |---|---|
  | the built-in administrator starts it (no identity at the provider) | `evaluation.replay_coa_no_identity` |
  | the agent's gateway has no interceptor attached (nothing would open a sealed token, and the worker is never handed one in the clear) | `evaluation.replay_coa_interceptor_missing` |
  | a BYOC agent, a converted code bundle, an A2A agent, an agent deployed without the principal carrier, an identity-provider adapter that issues no such token | `evaluation.replay_coa_unsupported` |
  | the initiator has no live sign-in (signed out, the eight-hour console session over, turned away by the provider) | `evaluation.replay_coa_sign_in` |
  | the provider cannot be reached, or refuses the console's client; the token cannot be sealed for the gateway (no readable seal key — retried; too large to be carried — permanent) | `evaluation.replay_coa_unavailable` |

  The first three are told when the request arrives; the others when the job is dispatched or
  re-issued. A sign-in that ends while the job runs ENDS the job's credential: the worker
  sends no further turn of it (`scenario <id> was not sent: evaluation.replay_coa_sign_in:
  …`). A provider outage while the job runs leaves the file as it is for the next poll; the
  token in it expires after 15 minutes and the worker then refuses the turn.
* **The COA half depends on the initiator still having a sign-in at the identity provider**
  (the principal token of the policy interceptor does not: it is the hub's own signature).
  COA accepts only a token the provider issued to `launchpad-web` for that person; keeping a
  copy of their refresh token for the job would be a key to everything they may do there,
  not to one job — so none is kept, and a replay of a data agent that outlives its
  initiator's sign-in stops with the reason above.
* An agent that cannot reach COA (no COA target, no COA tool in its spec, no Gateway) needs
  no COA token: nothing is asked of the provider and the replay is anybody's to start who may.
* **The initiator is told before they start** (the COA half stays tied
  to the web session; no refresh token is kept for a job). `GET
  /api/eval/replay-identity?agent_id=` answers `needs.coa` and `sign_in_expires_at` — when
  the caller's latest usable console sign-in ends (`coa_delegation.sign_in_lasts_until`,
  read from the ledger; at most the console session's eight hours) — or, with none, the
  refusal the start would get (`evaluation.replay_coa_sign_in`). The console shows it
  wherever a replay is started: "this agent reads data through COA, which needs your
  sign-in for as long as the replay sends turns; your current sign-in lasts until …; after
  that, or once you sign out, the remaining scenarios are not sent and the run says why".
The principal token of the policy interceptor (`launchpad/principal`) is renewed by the same
loop, in the same request when both are due (`policy-principal-contracts.md` I1, "Renewal"),
so on a gateway whose policy engine is attached in `ENFORCE` mode a governed tool call late
in a long turn is still decided for the turn's principal. It is renewed for every runtime
whose entrypoint is the platform's (both Harness templates and the plain Strands template),
whether or not the agent has COA tools.

## 5. Tests

`backend/tests/coa_delegation/` — `test_turn.py` (per-turn fetch, renewal of the refresh
token, refusals, reasons, the console's own call), `test_replay.py` (§4.1: the replay's token
is its initiator's, every refusal, the re-issue, sign-out ending a running job's credential),
`test_renewal.py` (the long turn: hub and carrier), `test_carrier.py` (both templates), `test_interceptor*.py`, `test_refresh_grant.py`
(a real HTTPS provider behind a private CA), `test_guard.py` (no token in any log record,
ledger row, API answer, stream event or other field of the Runtime request; no log call is
handed a credential-bearing name). `tests/e2e/oidc-local/delegation.py` walks both products'
code against a real Keycloak — COA's dedicated MCP service is the real one
(`coa_service.py`) — through the situations of §2 and §4 and a turn that outlives
its token; with `--full-length-turn` also one 16-minute turn on the real 15-minute lifetimes
of both credentials (not part of `make verify`).

## 6. Checking a deployed environment

A hermetic suite cannot show these; do them once on a deployed environment:

1. Bootstrap the host again so the interceptor function has `LAUNCHPAD_COA_GATEWAY_TARGET`
   (the stage reports `updated`); if the wiring used a target name other than `coa`, set
   `LAUNCHPAD_COA_GATEWAY_TARGET` in `/etc/launchpad/env` first.
2. Publish a Harness agent (one per template) with a `coa` gateway tool; as a signed-in
   user ask it a question that calls `coa___query`. COA's audit line of the call must say
   `identity=user` with that user's e-mail, and the trace history row must carry the caller
   reference.
3. Repeat with the built-in administrator: the agent's COA call is refused
   (`coa.identity.no_user` in the tool's error; COA's audit line `refused` /
   `user_token_missing` with `no_user_reason=builtin_admin`, no `identity`). With a person's
   `/v1` access credential the line says `identity=user`, as in step 2.
4. Search the runtime's log group, the interceptor's log group and the turn's spans for the
   token's signature part (take it from a token minted for a synthetic account): no hit.
5. Disable the synthetic account at the provider; its next turn must be 401
   `auth.sign_in_again`.
6. The renewal relies on one thing only a real runtime can show: an invocation of a runtime
   session that is in the middle of a streaming turn reaches the same process. Ask a Harness
   agent for something that takes more than 13 minutes and calls `coa___query` at the end;
   the hub's log must say `carries a renewed principal token and user token` for that turn
   and COA's audit line of the late call `identity=user`. If the hub logs `did not take the
   renewed …` instead, the invocation landed elsewhere: the late call is then refused
   (`coa.identity.token_expired`; `principal_invalid:expired` at an enforcing
   interceptor).

## 7. The sealed path: the gateway puts the token on the call

Contract: `policy-principal-contracts.md` amendment 18.

**Two paths, chosen by the hub per gateway** (`coa_seal.for_workspace`; an agent's code has
no say):

| The gateway of the turn | What the runtime is handed | Who reads data through COA |
|---|---|---|
| its interceptor is verified attached (the hub's ledger) — **sealed** | the principal token only; the person's COA token is a sealed claim inside it, opened by the interceptor, which writes `coa/user-token` and `coa/caller-ref` and discards whatever the runtime sent under those keys | a Harness (both templates) and the platform's plain `zip_runtime` template; converted bundles, BYOC and A2A agents are `unsupported_runtime` |
| no interceptor — **carried** | `payload.launchpad.coa` with the token (§1) | a Harness only |

For the person the two paths are the same: the token is traded per turn from the same kept refresh
token (§2), renewed with the principal token by the same loop, and every "no user" situation
of §4 is refused — on the sealed path the reason travels as `coa: {why}` in the
principal token and the interceptor refuses the call with the matching sentence. A token
that cannot be sealed (`seal_unavailable`) or does not fit (`token_too_large`) is a refusal
with that reason; it is never handed to the runtime instead.

**Attaching the interceptor is a command** (an `UpdateGateway` on
a live gateway is run by somebody, and logged). `lpcoa-deploy up` / `upgrade` run it as a
step; by hand, on the console host:

```
sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad            # dry run
sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --apply
sudo scripts/attach-interceptor.sh --root /home/ubuntu/launchpad --check    # read-only
```

(`backend/scripts/attach_policy_interceptor.py` with the host's environment.) In order, each
part idempotent: the gateway's first seal key; the engine key object; the gateway role's
grant to invoke the function; the gateway bundle written and live (without one the function
denies every call); `UpdateGateway` carrying every field `GetGateway` reported and changing
only `interceptorConfigurations`, then the read-back; and only then the ledger says
"attached" — from that moment the hub seals. With or without a policy engine: the bundle
then says `attachment: null` and the function decides nothing. Detaching a policy engine
leaves the function on a gateway that has the COA target. `--detach --apply` of the backend
script is the way back: the hub returns to the carried path at once.

The console tells an administrator: `GET /api/governance/gateways/{id}/policy-engine`
carries `data_identity: {target, has_target, target_problem, interceptor_attached, path:
sealed | carried, needs_attach}`, and the gateway page warns where the gateway has the COA
target and no interceptor. The hub checks and reports; it never attaches.

**The data target is known by its name, so the name is guarded**. A call is
"a call of the COA target" when its tool name begins with `<coa_gateway_target>___`, for the
hub and for the interceptor alike; whoever could put another backend behind that name would
be handed every asking person's token. So:

* the console neither creates nor deletes a gateway target of that name (409
  `identity.target_reserved`; there is no route that changes a target) — only the wiring
  tool, on the operator's side, does;
* wherever the hub looks at a gateway's data target (what an engine's detach keeps the
  interceptor for, the gateway page) a target of that name counts only if it IS the data
  service: an MCP-server target called as the gateway's own IAM role whose endpoint is an
  AgentCore Runtime of this account and region. Anything else is treated as no data target,
  logged, and shown to an administrator (`data_identity.target_problem`);
* the check after the attach compares the endpoint with the exact runtime the deployment
  tool knows (`--coa-runtime-arn`).

What this does not do: the per-call path (the hub sealing a token, the interceptor writing
it) goes by the name alone and makes no call to find out what is behind it. Somebody
who can change gateway targets in AWS itself, outside the console, is not stopped by it —
that is the account's IAM, and the check after the attach and the gateway page are where it
would be seen.

**"Attached" is not "whole"**. `attach-interceptor.sh --check` — the backend
script's `--verify` — fails when the function does not run this release's code, is not
configured for this gateway and the data target's name, when the hub cannot seal (no seal
key, or the live bundle does not name it) or when the data target is not the data service;
in each of these states the gateway reads "attached" while every data call is refused. `lpcoa-deploy` runs
it as `interceptor-check` and then reads data once as the smoke test account through the
console (`interceptor-smoke`), when the deployment's inputs name one.

**The seal key — where it is, how it is rotated.** A key is 32 random bytes in the artifacts
bucket at `policy/gateway/<gateway>/seal-keys/<kid>` (SSE-S3, never rewritten). The bucket
policy lets the interceptor's role and the hub's role read that prefix and nobody else; the
gateway bundle names the key ids the function may open with.

* On its own: a new key every 7 days, made where the gateway bundle is written; used for
  sealing once it is 180 s old; the key before it deleted 1200 s after that.
* By an operator (a key that may have been read, or a rehearsal), on the console host in
  `backend/`: `uv run --frozen python scripts/rotate_coa_seal_key.py` (dry run: key ids and
  ages) and `--apply`. It makes a key and writes the bundle that names it at once; if the
  bundle cannot be written the key is deleted again and the command fails. Two keys exist
  side by side for about 23 minutes. To stop a key being usable sooner than that, delete its
  object after the new key is in use (180 s): turns in flight that were sealed under it have
  their COA calls refused (`sealed_token_unreadable`) until their next renewal.
* The hub chooses the key to seal with among the keys the gateway's LIVE bundle names,
  never from the bucket's listing alone: a key whose bundle was not written is not used. No
  live bundle, or one that names no key of the bucket, means nothing is sealed
  (`seal_unavailable` — the call is refused with that reason) until a bundle is published.
  "No key" and "none published" are never said from the listing the process remembers (30 s):
  the hub reads the bucket and the live bundle again before it refuses. The first key of a
  gateway and the bundle that names it can be written by another process — the attach step,
  where the bootstrap stage made none.
* Nothing prints key material; the commands show ids and ages.

**Why not KMS, and how to change that later.** The function runs in private subnets behind
a security group whose only ways out are the policy engine on the host and HTTPS to the S3
prefix list (whatever else the subnets route to, the group does not let it leave), so it
cannot call KMS — neither `Decrypt` nor, for an SSE-KMS object, the implicit one inside
`GetObject`. What
this leaves open: whoever can read the object's bytes can open sealed tokens of that gateway
for as long as the key lives — that is the two roles the bucket policy names, and an
account administrator who changes the policy. To harden it later without changing the
contract: add a KMS interface endpoint to the function's subnets (and its security group),
encrypt the key objects with a customer-managed key whose key policy names the same two
roles, and keep everything else — the claim, the key ids, the bundle and the rotation do not
change. The cost is one endpoint per environment and a KMS call per key load (once per
bundle refresh, not per tool call).

**The added hop.** Every tool call through a gateway with the interceptor passes the function
twice (request, response). `backend/scripts/measure_interceptor_latency.py` measures what
the function's own code adds on the machine it is run on, repeatably (the verification of the principal
token, opening the sealed token, the rewrite; cold and warm); the Lambda invocation and the
network are only measurable on a real gateway.

**Tests.** `tests/coa_delegation/test_sealed_turn.py`, `test_replay.py`,
`test_interceptor_identity.py`; `tests/policy_principal/test_coa_seal_codec.py`,
`test_coa_seal_keys.py`, `test_coa_interceptor_attach.py`,
`test_interceptor_real_engine.py`; `tests/test_attach_interceptor_script.py`. End to end with
both products' code, a real Keycloak, the attach command and the function's own handler over
loopback stand-ins for S3, IAM and the control plane: `tests/e2e/oidc-local/delegation.py`
(not part of `make verify`).
