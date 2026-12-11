# Unified sign-in, end to end, on one machine

A throwaway copy of both halves of the console's sign-in — a real Keycloak and this
checkout's Launchpad — and a real browser walking between them. Nothing here touches AWS
or any deployed environment, and every account is synthetic (`@example.com`,
`@example.org`, passwords generated per run).

It is not part of `make verify`: it needs docker, nginx, openssl and a Chromium for
Playwright. The contract it exercises is `docs/cn/interfaces/users-and-ownership.md` §9;
the hermetic tests of the same code are `backend/tests/test_oidc_login.py` and
`backend/tests/test_oidc_rp.py`.

## What runs

The console bundle nginx serves is `launchpad/frontend/dist`, or the directory named by
`OIDC_E2E_DIST` (a build made elsewhere, used read-only).

| Piece | How |
|---|---|
| Identity provider | PostgreSQL (tmpfs) + the Keycloak image COA builds from `coa/idp/keycloak/Dockerfile`, started with the options of COA's own local script. The realm (`platform`) **and the console's `launchpad-web` login client** are created by the platform's own initializer (`coa/idp/init/idp_init.py`), given the console's origin the way the identity stack gives it — so realm name, password rules, user profile, the closed self-registration and the client registration are the deployment's, not this test's. |
| Users | `realm.py`, on top of that: it asserts that the initializer registered `backchannel.logout.url` on `launchpad-web`, reads the client secret Keycloak generated, and creates six synthetic users with the initializer's `ensure_user`. |
| COA's entry | An nginx server on its own port that forwards only `/idp/realms/<realm>/` and `/idp/resources/` (everything else under `/idp/` is 404), as COA's entry does. |
| Launchpad | The backend of this checkout (uvicorn, `run_mode=prod`, its own SQLite ledger in the state directory) behind the product's own nginx site (`infra/ec2/nginx-site.sh`) serving `frontend/dist`. |
| TLS | One private CA signs the certificate both servers present; addresses are IP literals. The Launchpad backend trusts the CA through `oidc_ca_bundle`; Keycloak has it in its truststore, which is what lets its back-channel logout call reach the console over https. |

Addresses: console `https://<host ip>:28443`, provider `https://<host ip>:28444/idp` — one
IP, two ports, so the run also shows that the console's session cookie (scoped to `/api`)
is not sent to the provider.

## Run

```bash
# once: the Keycloak image and the console bundle
docker build -t coa-idp-local-keycloak:local coa/idp/keycloak        # from the repository root
(cd launchpad/frontend && npm ci && npm run build)
(cd launchpad/backend && uv sync --frozen && uv run playwright install chromium)

cd launchpad/tests/e2e/oidc-local
./env.sh up
../../../backend/.venv/bin/python run.py            # or: run.py core refusals
./env.sh down                                       # containers, certificates, secrets, ledger
```

State (certificates, generated passwords, the ledger, logs, `results.json`) lives outside
the repository, in `$OIDC_E2E_STATE` (default `/tmp/launchpad-oidc-e2e`), and `down`
deletes it. To look around by hand after `up`: open the console address; the synthetic
users' passwords are in `<state>/users.json`, the built-in administrator's in
`<state>/secrets/launchpad-admin-password`.

A second copy on a machine where one is already up (another session's): give it its own
ports, state directory and container names, on every command —
`OIDC_E2E_PORT_SHIFT=20 OIDC_E2E_STATE=<dir> OIDC_E2E_PG_NAME=<name> OIDC_E2E_KC_NAME=<name> ./env.sh up`
(the shift is 10, 20 … 90 and moves all seven ports).

## Applying for an account, and administrators by group

`applications.py` walks what `docs/cn/interfaces/users-and-ownership.md` §9.7 and §9.8 describe,
on a fresh `./env.sh up` (41 checks):

```bash
./env.sh up
../../../backend/.venv/bin/python applications.py
./env.sh down
```

It adds three things to the environment for the length of the run. **COA's real entry**
(`coa_entry_real.py`: `coa_entry.app.create_app`, nothing behind it but the identity provider)
takes the one path the provider's registration form is submitted to, so the bounds on
submissions and the login-name rule are the product's own; the stand-in nginx keeps everything
else. **COA's own handler** (`coa/idp/init/handler.py`) answers behind a loopback Lambda Invoke
endpoint under two names, `…-idp-directory` and `…-idp-applications` — the two functions the
console's host may invoke; the administration function is not behind that endpoint and is
called by the walk only where an operator would. The **backend** is restarted with the
read-only function's name (the applications function's is derived from it) and a directory
check every 60 seconds.

The walk: somebody applies on the provider's page, reached from the provider's sign-in page the console opens on → a
login name outside the rule and a reserved one are refused by the entry → while the application
waits, the applicant has no console session, the console no account, and the provider issues no
code for `launchpad-web` or `coa-mcp-cli` → an administrator sees the application in Users and
approves it → one sign-in and the applicant is in, a business user, the data pages theirs to
open → a second application is rejected and the name applied for again → an operator's
`add-user` does not take over a waiting application → an operator closes the provider's page
(no number of waiting applications does) and the console stops offering it → the entry answers 429 after nine
submissions from one address → an operator puts the new account in `launchpad-admins` (an
administrator at the next sign-in, Users says where the role comes from, the API refuses to
demote it by hand) and takes it out again (a member within the next directory check, the
administrator's session over). Screenshots of the pages a person sees are left in
`<state>/applications-shots/`.

## The acceptance driver's sign-in items, here

`acceptance.py` runs items 21 to 24, 28 and 32 to 37 of the command that accepts a deployed
environment (`integration/acceptance`: built-in administrator, the first administrator's first
sign-in, a new user waiting for approval, disabling at the provider, the data pages; sign-out
on either side, an expired account, tokens of one product at the other, the provider's
exposed surface and lockout, a class signing in at once, members' boundaries) against this
environment. The data pages' items send the console session only (no token is asked
of the provider), so an expired, disabled, pending or signed-out account gets a 401. The
driver walks Keycloak's pages over HTTP; this is where that walk meets the real pages and
the real backend before a deployed environment exists.

```bash
./env.sh up
../../../backend/.venv/bin/python acceptance.py            # eleven items
../../../backend/.venv/bin/python acceptance.py --items 21,23,24 --no-notice                 # the periodic directory check alone
../../../backend/.venv/bin/python acceptance.py --items 24 --without-directory-function      # must FAIL: the key outlives the person
../../../backend/.venv/bin/python acceptance.py --items 35 --applications-closed             # item 35 with the provider's application page closed by an operator
../../../backend/.venv/bin/python acceptance.py --items 22 --end-user-identity               # item 27's second half, on COA's own service, behind the gateway's interceptor
./env.sh down
```

`--end-user-identity` runs the second half of item 27 after item 22: the first administrator,
a member without any COA grant and the built-in administrator each call a COA tool through the
console's "try a tool", and the driver reads COA's audit lines. Behind the backend are
`delegation.py`'s loopback gateway and COA's dedicated service itself (`coa_service.py`; it
needs COA's interpreter, `coa/.venv`, or a checkout named by `OIDC_E2E_COA_SRC`). The gateway carries its interceptor,
as every deployed one does: the product's own command attached it
(`attach_policy_interceptor.py --apply`, as `lpcoa-deploy up` / `upgrade` run it). The two
users' tokens travel sealed, and the built-in administrator's call is refused by the
function. The driver checks the console's answer (`gateway.data_identity_required`, reason
`builtin_admin`) and that COA's log holds no line of a call that named nobody. On a gateway
without the interceptor nobody reads data and the item stops and says so (its own tests
cover that; `run.py` walks such turns).

Both options go with the whole set as well (`acceptance.py --end-user-identity`, with or
without `--interceptor`: twelve items) — that is how the set is run on both kinds of
environment before a release.

What stands in for AWS is local and named in the script's header: the identity function is
COA's own Lambda handler run in-process against this Keycloak, and the backend is restarted
with `oidc_directory_function` behind a loopback endpoint that speaks Lambda's Invoke API —
so, unlike `run.py`'s `backchannel` group, the account itself IS disabled here when the
provider disables the person. The first administrator's item (22) needs a provider where
that account never signed in, and the data-pages item (28) needs 22 in the same invocation:
run them once per `up`. Results: `<state>/acceptance/<run id>/`.

## What is checked

| Group | Checks |
|---|---|
| `core` | status and the authorization request; first sign-in creates a pending row and no session; approval with a workspace; second sign-in lands on the page asked for; cookie attributes (HttpOnly, Secure, SameSite=Lax, `Path=/api`, at most 8 hours, no token in any cookie); the session cookie is not sent to the provider; API authorization; role change, expiry, disable and enable reach a live session; sign-out through the provider without a confirmation page, and a copy of the cookie from before it is refused; the provider asks for the password again afterwards |
| `identities` | console user names (collision numbered, refused characters dropped); COA's `Admin` group is an ordinary member; a temporary password is changed at Keycloak mid-flow |
| `refusals` | forged callback, replayed callback, `next` pointing off the console; Keycloak refusing a request without PKCE and an unregistered redirect URI; a made-up logout token |
| `backchannel` | Keycloak's "sign out all sessions" ends that account's console session and nobody else's; disabling an account at Keycloak alone does not, the second step does (this environment has no identity-stack function for the console to ask — `oidc_directory_function` — so the account itself is not disabled here; that path is covered by `backend/tests/test_idp_directory.py`) |
| `outage` | the local form refuses provider accounts; with Keycloak stopped a live session keeps working, a new sign-in is told so on the console's page, the built-in administrator signs in locally |
| `trust` | backend without the CA bundle cannot sign anyone in; a wrong client secret fails the exchange; a 60-second session ends by itself and the provider then asks for the password again (`max_age`) |
| `datapages` | the console's data pages with the console's back end holding the token, against a stand-in for COA's entry (`coa_entry_stub.py`, which admits every request with COA's own `ConsoleGate`: audience `coa-console`, authorized party `launchpad-web`, at most 15 minutes, the console host's address as the peer, and the provider's online word that the token is still good). The host side is the product's: `infra/ec2/data-pages.sh` generates `/runtime-config.json`, `infra/ec2/nginx-site.sh` asks the back end and forwards. The optional client scope `coa-console` on `launchpad-web` is the initializer's (`realm.py` prints `dataPages.scope: initializer`; against an older initializer it attaches the scope itself and prints `stand-in`). Checks: the runtime configuration; a data page opens without any trip to the provider; its requests carry the session cookie, the marker header and no `Authorization`; the entry gets a short-lived token of exactly the signed-in person; an encoded identifier arrives byte for byte; a page script cannot choose the credential or pose as COA's front; nothing else is forwarded and `/api/coa/authorize` is 404; a download by one-time ticket and an answer that is silent for 90 seconds and then streams (a minute and a half); requests another site makes with the cookie are refused; **no token anywhere in the browser** (storage, script-readable cookies, every request, every answer); sign-out, no session, waiting for approval, disabled, expired (also after signing in again), the built-in administrator; a sign-in older than the scope is asked to sign in again and returns to the page |
| `datalimits` | four limits of the data pages, 14 checks. one person signed in twice (two cookies) has four answers under way and the fifth is 429 whichever cookie carries it, while their other pages and other people's answers go on; the same session in quotes, with a backslash or after a second cookie of the name is refused by the host before anybody is asked. 600 requests that fail the session check leave a signed-in person's requests alone. with Keycloak paused (it accepts connections and answers nothing) 24 data requests of two people are each 503 within about three seconds, the built-in administrator's page answers at once meanwhile, the next data request is refused at once, and the pages come back with the provider. after a sign-out that never reaches the provider's logout page, and after an account is disabled in the console, Keycloak refuses every refresh token the console had kept (read from this harness's own ledger with its own session secret) |
| `queryhistory` | query history in the console (always there: no key of the runtime configuration stands in front of it), against the same stand-in, which answers Playground questions and keeps their records for two data domains. 14 checks: the console's runtime configuration has no switch; the Playground's Rationale panel links an answer to its stored record and the link opens it (question, the tiers' steps, the SQL); the sidebar entry opens the list of the data domain the reader was in; choosing another data domain on the list stays on the list; a row opens its record; a record opened by its address shows the record's data domain and the list reached from it is that domain's; choosing another data domain on a record goes to that domain's list; the Chinese names; no script error. Each step starts from an address of its own, so on a console that lacks the feature every missing piece is its own FAIL |
| `breadcrumbs` | the breadcrumb trail above every data page (15 addresses, the stand-in's two data domains and one stored question). 11 checks: no crumb is a link to a placeholder (`#0`, `#1` …); which crumbs are links and where each leads is as designed — a group without a page (the data semantics centre 数据语义中心, COA's menu sections) and the open page are text; clicking a text crumb changes nothing; each link, clicked from a fresh copy of its page, lands on the address it carries and on the page it names; the data-domain list reads 数据语义中心 › 管理 › 数据域 with no link; a crumb's address opened in a new tab is that page |
| `productname` | the product's name wherever a person reads it (`frontend/src/lib/product.ts`, `v2.brand`). 6 checks: the sign-in page, the top bar and a data page show “Launchpad-CN with Context（中国区专用）” and the browser tab “Launchpad-CN with Context”; on a phone-wide window the name shortens and neither the page nor the top bar scrolls sideways; in English the region note is English |

## A person's access credential for `/v1`

`api_access.py` walks the credential a program calls `/v1` with as a person
(`docs/cn/interfaces/api-access.md`): the command-line helper `samples/api-client/lpapi.py` runs
as a subprocess against the console's address with the harness CA (`--ca-file`, no browser), a
"person" confirms through the console's API and Keycloak's own pages, and behind the backend
stand `delegation.py`'s loopback runtime and gateway — the interceptor attached, so the
person's token travels sealed — and COA's dedicated service itself
(`coa_service.py`; it needs COA's interpreter as described below). It restarts the backend
several times (deployed settings; one-minute console sessions; a 150-second credential).

```bash
./env.sh up
../../../backend/.venv/bin/python api_access.py              # every group, about thirteen minutes
../../../backend/.venv/bin/python api_access.py pair attacks # some groups
./env.sh down
```

| Group | Checks |
|---|---|
| (always) | the initializer registered `launchpad-web` with eight idle hours and no maximum of its own below the realm's thirty days |
| `pair` | the helper prints the confirmation address and a code; **seconds after signing in, the confirmation address without `prompt=login` and `max_age=0` is answered by Keycloak from its session and refused by the console**, and again right after a confirmation and with nothing recorded about the person's earlier authentications; a confirmation asks for the console's own scopes only, a sign-in also for the data pages'; the confirmation shows the program's own name and machine, when it asked and how long the credential would last — no source address; confirming sends the person to Keycloak with `prompt=login` and `max_age=0` and **Keycloak asks for the password although the person is signed in**; nothing exists before that; the credential file is 0600 and the credential is never printed; the console lists it; the ledger holds a hash and a sealed refresh token of its own; a turn through the helper reaches COA's service as that person (audit line: `identity=user`, the person's `sub` and e-mail) with `entry: api` in the caller reference; the token COA is shown is `launchpad-web`'s, audience `coa-mcp-delegated` alone, at most 900 s; the turn traded the credential's own refresh token |
| `attacks` | ten wrong user codes, then 429 for that account only; the user code and a made-up device code collect nothing; the same device code a second time is 404; somebody else confirming a code of a helper that named its account is refused by the helper, which gives the credential back; another person's password at Keycloak confirms nothing; a GET cannot confirm and a session-less POST is 401; the credential is refused by the console's own API |
| `ends` | sign-out; disabled at Keycloak (its logout notification); disabled in the console — the same credential is a 401, and re-enabling the account does not bring it back |
| `lapse` | console sessions of one minute: the sign-in runs out and is forgotten, its refresh token is **held** in the revocation queue (not revoked: Keycloak still has the person's session), the credential still gets the person's token and COA still sees the person; giving the credential back releases what was held and Keycloak has no session of the person left |
| `limits` | a credential of 150 seconds with a 60-second idle limit: unused for the idle limit it is over; in constant use it ends at its lifetime |
| `provider` | Keycloak's own lifetimes shortened (realm session maximum 420 s; the console client's idle limit 60 s and, as the initializer sets it, its maximum the realm's): three console sign-ins whose tokens ran out there — two of one Keycloak session issued before the limits were shortened (Keycloak: `Client session not active` for the first, then `Session doesn't have required client` for the other), one after (`Token is not active`) — have the turn refused with `auth.sign_in_again`, all three tokens forgotten, and **nothing else ends**; a credential confirmed 120 s into the person's session at Keycloak works — COA seeing the person on every turn — for its whole 150 s and ends by the console's rule. Restores the lifetimes afterwards |
| `roles` | console administrators by Keycloak's group (`launchpad-admins`): somebody in it confirms a credential — the confirmation's ID token lists the group like a sign-in's, the account stays an administrator, the credential works; taken out of the group with nobody signing in, the credential's next turn trades its refresh token and Keycloak's answer no longer lists the group — the turn is refused, the account is a member again, its session is over and the credential is a 401; and the same at a confirmation with the console session still open — nothing is issued. (No directory function here: a token that lists no group is not contradicted. The periodic keep-alive, which hears the group the same way, is not waited for) |
| `browser` | the console pages in a real Chromium (needs the console bundle of THIS checkout — `OIDC_E2E_DIST`, or `frontend/dist` built here — set before `./env.sh up`): the confirmation page reached through the sign-in, what it shows, the tick, Keycloak's password page, the list, "revoke all", and the one-time display of a credential asked for in the console |

Not covered: browsers other than Chromium, the keep-alive pass (its interval is five minutes;
`backend/tests/api_access/test_kept_sign_in.py` and the measurements in the contract's §8), and
everything `delegation.py` lists as standing in for AWS.

## A bot in Feishu that answers as the person who asked

`feishu_bot.py` walks `docs/cn/interfaces/channels.md` on a fresh `./env.sh up` (47 checks,
about a minute):

```bash
(cd ../../../channels/feishu && uv sync --frozen)     # once: the channel process's own environment
./env.sh up
../../../backend/.venv/bin/python feishu_bot.py
./env.sh down
```

What runs beside the environment: a stand-in for the Feishu open platform on loopback
(`channels/feishu/tests/fake_feishu.py` — the long connection and the message API as the
platform's own SDK expects them); the channel process itself, `python -m feishu_channel`,
with the real `lark-oapi` client, connected to the back end's loopback port; the operator's
ledger command (`backend/scripts/feishu_channel.py`) with the back end's settings; and what
`delegation.py` stands behind the back end. The public entrance is the product's nginx
site, so what it refuses is refused here.

The walk: a channel without an organization answers nobody → an unbound sender's question
goes nowhere and is kept nowhere → the channel key alone invokes nothing, and nothing of
the channel is served through the entrance → a program may not be called like the bot, and
neither page finds the other kind's request → a confirmed request hands nothing over
before a number was shown, on a program's route, with another channel's key, without the
sender or for another one; twenty-four wrong numbers at once spend it → the binding, the
turn as that person through the interceptor (`entry: feishu`), the conversation in the
ledger → a second person; a stored credential taken out of the channel; a credential whose
binding row is gone → the account bound to a second sender ends the first and tells it →
groups, strangers, an event delivered three times, a dropped connection, a late event →
unbinding, revoking, signing out, a disabled account → an account without the channel's
environment → the operator ends the channel → the record that stays → what the logs hold.

Nothing here reaches Feishu: the platform's side is a stand-in written from the SDK's own
client. What only the real platform can show is checked on a deployed environment.

## The user's identity on an Agent's calls to COA

`delegation.py` walks turns from the console to COA's dedicated MCP service with BOTH
products' code, on the **sealed path** (`docs/cn/interfaces/coa-delegation.md`;
amendments 17, 18 and 20 of `docs/cn/interfaces/policy-principal-contracts.md`): the
person's COA token travels sealed inside the hub's principal token and the gateway's
interceptor puts it on the call — from section 11 on, encrypted for the data service
before it is sealed.

| Piece | How |
|---|---|
| Backend | Real: it trades the sign-in's refresh token at the real Keycloak once per turn (and again during a turn that outlives its token), seals the token with the gateway's seal key and signs the principal token. It is restarted once with the settings a deployed console host has (the carrier and interceptor switches, the hub's role, the resource map a bootstrap writes). |
| S3, KMS, IAM, the AgentCore control plane, CloudWatch Logs | Loopback (`aws_local.py`, `kms_local.py`), reached through `AWS_ENDPOINT_URL_<SERVICE>`: the artifacts bucket with the conditional writes the product uses, the hub's signing key, `PutRolePolicy`, one gateway whose `UpdateGateway` replaces its configuration, and the two list operations that say whether the gateway's application logs are delivered (none are). |
| Attaching the interceptor | Real: `backend/scripts/attach_policy_interceptor.py` — a dry run, `--apply`, later `--detach --apply` and `--apply` again — with the backend's interpreter, settings and ledger. The engine key and the first seal key are made beforehand by the functions the bootstrap stage calls. |
| Agent runtime | A loopback endpoint that speaks `InvokeAgentRuntime` (`AWS_ENDPOINT_URL_BEDROCK_AGENTCORE`) and runs, per runtime session, the carrier and the SigV4 Gateway transport the deployer renders for that agent — the self-built Harness, the DeepSeek Harness and the plain `zip_runtime` template — signing as the agent's own execution role. |
| Gateway | Loopback: names the caller by its IAM role and, while the control plane says the function is attached, runs the interceptor Lambda's own code on the request and on the response (`handler.handle`, its bundle reader over S3), then routes by target. Detached, it sends a request on as it came. |
| COA | Real: `coa_service.py`, a second process on COA's interpreter — `coa_mcp` with its verifier, its grant resolver and the seed policies, its audit line, and serve's own token check and trace recorder (its header lists what stands in: the grants table, serve's query engine, the DynamoDB tables). |

The agents are written straight into the ledger (there is no AgentCore to deploy to).

```bash
(cd ../../../../coa && uv sync --frozen --all-packages)   # once; needs coa/smithy-generated
./env.sh up
../../../backend/.venv/bin/python delegation.py     # 82 checks, about eight minutes; exit 0 = all pass
../../../backend/.venv/bin/python delegation.py --full-length-turn   # 84 checks, 17 minutes more
./env.sh down
```

What is walked, each once:

- **The ordinary path**: a Harness (both templates) and the platform's `zip_runtime`
  template read data as the person who asked; the runtime is handed the principal token and
  nothing of the person's token; the console's own "try a tool" is sealed the same way.
- **The situations of the contract an honest console cannot produce** — an expired token,
  a wrong audience, a wrong signature, a swapped algorithm, a token that is not the user the
  caller's reference names — made on the wire **between the gateway and COA**: COA is shown
  what the interceptor wrote for a real turn with the one thing changed, and refuses it.
- **What an agent's code could send**, made on the wire between the runtime and the gateway:
  a token of its own under the two keys (discarded — the call is judged as the asking user),
  one person's sealed claim put into another person's principal token and a seal key id the
  bundle does not name (both signed with the hub's key, so only the seal refuses them), and
  a call without the principal token.
- A user without a grant; the built-in administrator and the identity provider down (the
  reason is in the principal token and the interceptor refuses, COA is not reached); a user
  disabled at the provider (COA asks the provider and refuses, her next turn is a 401).
- **A turn that outlives its token**: `launchpad-web`'s token lifetime is set to 60 seconds
  for one 95-second turn and back; the hub renews the principal token with a freshly traded
  token sealed into it. With `--full-length-turn` there is also one 990-second turn on the
  real 15-minute lifetimes.
- **A gateway without its interceptor reads no data, and says why**: detached with the
  product's command, a Harness turn and a `zip_runtime` turn are each handed a caller
  reference with the reason `interceptor_missing` and no token, COA refuses the call and
  names the reason; attached again, the next turn is sealed again.
- **The token encrypted for the data service before it is sealed** (amendment 20; section
  11, `delegation_sealed.py`; the key service is `kms_local.py`: symmetric keys with a key
  policy, an encryption context and rotation). Until there the hub holds no key of the data
  service, as an environment before the attach step of 1.0.11. The attach command is given
  the key (it probes, records, and keeps it through a detach); turns read as the person
  while the gateway's request, the data service runtime's payload and the agent runtime's
  payload — what AgentCore would record — hold no token; only the data service's role
  decrypts; the data service on sealed only (`userTokenForm`, every spelling) refuses a
  clear token unread; both states of a rollback; a request copied out of the gateway's log
  presented again in every way, the three the data service must tell apart among them
  (another person's digest, another use, a key it is not configured for) — and the one
  that is accepted, stated; the key service failing, the key rotated in flight and
  replaced. Not walked: the read-only check (`--verify --require-data-key`), which reads
  the function and the data target; `backend/tests/policy_principal/test_data_key_attach.py`.
- Nothing of a token, a sealed value or the seal key is in a log, the ledger, a trace record
  or a bundle.

The walk stops and starts the Keycloak container once (the outage check) and disables and
re-enables one synthetic account. Not covered: the real AgentCore Runtime and Gateway (in
particular: that an invocation of a session in the middle of a turn reaches the same
process, and that what the function writes reaches the target unchanged), the Lambda
service, a policy engine on the gateway (the bundle says `attachment: null`), IAM, the
bucket policy of the seal keys, serve's query engine. The hermetic tests of the Launchpad
side are `backend/tests/coa_delegation/`.

## Back-channel logout

The initializer registers the console's back-channel logout address on `launchpad-web`
(`realm.py` refuses to go on if it did not). Two things in `env.sh` stand in for what the
deployment provides: the entry CA in Keycloak's truststore (`KC_TRUSTSTORE_PATHS`) and a
network path from Keycloak to the console's https address — in the deployment, the
console's entry admits the identity provider's egress address (`IdentityProviderCidr`).

## Another identity provider (the generic adapter)

`env.sh other-up` starts, INSTEAD of Keycloak, **Dex** — a provider this product knows
nothing about — with what the administrator of an external provider would register
(`coa/docs/cn/interfaces/external-idp.md`): one confidential client for the
console and one person. The backend runs with `LAUNCHPAD_OIDC_PROVIDER=generic`.
`other_provider.py` (13 checks, a real browser) walks: the first sign-in at Dex's own form
waits for approval; the built-in administrator approves; the next sign-in opens the console
on the console's own session cookie; the data pages are answered `503
data_pages.not_supported` and a data page shows one sentence in their place; the backend's
log names the adapter and each capability Dex lacks (all seven) with what follows; sign-out
ends the console session (Dex has no end-session page), a copy of the old cookie is refused,
and signing in again works.

```bash
./env.sh other-up && ../../../backend/.venv/bin/python other_provider.py; ./env.sh down
```

## Not covered here

COA's real entry service (nginx stands in for it), two different IP addresses (the same
code path; the run uses two ports), browsers other than Chromium, the "continue anyway"
click on a certificate warning (the browser is told to accept this run's certificate), and
anything that needs AWS.
