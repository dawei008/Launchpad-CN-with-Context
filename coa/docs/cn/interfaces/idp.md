# Interface: self-hosted identity provider

Consumers: the entry service, the MCP server, the serve runtime, the web app, the MCP proxy,
and the Launchpad console, which signs its users in through the same realm
(§2a). Builds on `entry-contract.md`.

One environment, two products, one sign-in: the realm is the environment's
and has a neutral, fixed name (§1); applications other than COA get a **login client** each
(§2a, §8); an account whose e-mail is not marked verified cannot sign in (§2). People apply for an
account themselves: the realm's own registration page is open, and the account it creates cannot sign in
until an administrator approves it (§8a); a third function, `<prefix>-<env>-idp-applications`,
decides applications and nothing else; the group `launchpad-admins` says who administers the
Launchpad console (§8); the sign-in pages are in Chinese first.

The gate runs against the real image (302 checks before the restart, 7 after). What it holds:
what §2 says about registration and unverified e-mail, the first administrator named by a login
name (§8), everything in §2a about the Launchpad client, its tokens and the logout notice
(sent over https to a stand-in for the console, with the CA handed in the way a deployment hands it
in, and accepted by the console's rules), the three user actions of §8, everything §8a says about an
application and everything §8 says about the group (its groups `apply` and `cadm`).

This is the identity provider deployed with the product: the default, and the only one the product
brings. A deployment may instead sign in at an OpenID Connect provider somebody else runs
(`SCL_IDENTITY_PROVIDER=external`): then nothing in this document is deployed, and `external-idp.md`
says what that provider's administrator sets up instead. What knows that the provider is Keycloak (its
realm, its paths, its ports) is in four places, each kept there by a test: `infra/lib/constructs/cn/idp`
with the identity stack, `entry/src/coa_entry/bundled_idp.py`, `scripts/lib/cn_bundled_idp.py`, and
`idp/` itself. Every token verifier takes the issuer, the key address, the `userinfo` address and the
names as configuration.

Product: Keycloak 26.8.2 on one Fargate task, PostgreSQL on Amazon RDS.
Every value below marked **(verified)** was checked by `idp/scripts/run_local.sh` against the real
image behind a TLS proxy with a self-signed CA on `https://127.0.0.1:28443`.

## 1. Addresses

`<ORIGIN>` = `https://<ENTRY_IP>:8443` (entry contract). The realm's name is `platform`. All
addresses are functions of `<ORIGIN>` only.

The realm name is **fixed, not a setting**. No context key, variable or stack output carries it:
the name is part of the issuer, and a second name on a deployed environment would make
the initializer build a second, empty realm beside the one that holds the accounts.

The name is one literal in each component that needs it:

| Component | Where |
|---|---|
| Infrastructure code (issuer, JWKS address, `oidcSettings`) | `IDP_REALM` in `infra/lib/constructs/cn/idp/oidc-settings.ts` |
| The initializer | `REALM` in `idp/init/idp_init.py` |
| The entry (`entry/src/coa_entry/routing.py`) | `IDP_REALM`; it forwards `/idp/realms/platform/` and no other realm (§4) |
| The JWKS-only listener | the path in `idp/jwks-proxy/default.conf.template` |
| The deploy scripts | `REALM` in `scripts/cn_deploy_config.py`: the issuer and the key address it writes to the config must be that realm's |
| The acceptance harness (`e2e-cn`) | `IDP_REALM` in `lib/config.py`; items 2 and 9 and `tools/keycloak_login_check.py` build the realm's URL from it |

`entry/tests/test_idp_contract.py` keeps the literals equal and checks that no deployed code reads
the name from a setting. Keycloak's administration realm (`master`) is never forwarded by the
entry, in any spelling; the same test file holds that.

## 2. Client, scopes, claims

**Who holds which token.** No browser holds a token that COA accepts. COA's pages are routes of the
Launchpad console; their requests carry the console's own session cookie to the console's host, whose
back end checks the session and puts that user's token on the request it forwards to the entry.

| Caller | Client at the identity provider | What it presents to COA | Accepted for |
|---|---|---|---|
| The Launchpad console's host, forwarding a request of COA's pages for the signed-in user | `launchpad-web` (confidential; the back end holds the secret and the refresh token) | an **access token** asked for with the scope `coa-console`: `aud` contains `coa-console`, `azp` = `launchpad-web`, 15 minutes, with `sub`, `email`, `groups` | the API (`/api/`), the question service (`/agentcore/serve/`) and downloads (`/files/`) — at the entry only from the console host's own address, and only while the provider still stands behind the token (§2b) |
| An agent of the console calling COA for a user | `launchpad-web` | an access token **without** that scope: `aud` = `coa-mcp-delegated` alone | a service runtime of the MCP endpoint and the serve runtime behind it (`mcp-service-identity.md` §3a); refused everywhere else |
| A person's own MCP client, through the command-line proxy | `coa-mcp-cli` (public; the only public client) | its **ID token**: `aud` = `coa-mcp-cli`, one hour | the MCP endpoint (`/agentcore/mcp/`) and the serve runtime behind it; **refused** for the API, the question service and downloads |
| An unattended caller | `coa-mcp-service-<name>` (§8) | a client-credentials token, `aud` = `coa-mcp-service` | its service runtime |

The two audiences of `launchpad-web` are two on purpose. The delegated token travels into an agent's
runtime; if the entry accepted it, a token that leaked there would be the user's whole access to COA.
The console token never leaves the console's host.

| Item | Value |
|---|---|
| Realm | `platform`, shown on the sign-in page as 统一登录 (both fixed). One realm for every application of the environment: an account is a person, not a COA user or a Launchpad user |
| Accounts | opened by an operator (`add-user`, §8), or applied for by the person on the realm's registration page and approved by an administrator of the console (§8a). **An account that was not approved cannot sign in through any client**: it does not hold the realm role `approved`, and the sign-in flow refuses an account without it. There is no mail server, so no self-service password reset |
| Languages | the realm's pages are in Chinese (`zh-CN`, the default) and English, following the browser's language |
| Unverified e-mail | **cannot sign in.** The realm requires a verified address (`verifyEmail`), and without a mail server the verification cannot be completed by the user: after the right password Keycloak redirects to the verification step, which answers HTTP 500 because no mail can be sent; no code is issued and no session is established; `add-user` and the initializer mark the address verified because an operator typed it. So no token is ever issued to an account whose address nobody vouched for, whichever way that account came to exist. An application (§8a) has **no address at all** until it is approved — what the applicant typed is kept as a contact detail, never as `email` — and the realm has nothing to verify for an account without one: what stops an application is the `approved` role, and behind it the fact that every verifier refuses a token without an `email` claim **(verified: with the role check switched off by hand an application gets a token without `email`, and `coa_common.auth` refuses it)**. This matters because COA grants are keyed by e-mail and may be given before the account exists. Server-side verifiers do **not** check `email_verified` themselves (§9, row 14) |
| Client id | `coa-mcp-cli` — the one public client (no secret), the MCP command-line proxy's: Authorization Code + PKCE, `S256` enforced; implicit, password and client-credentials grants are off **(verified)**. Its only redirect URI is a loopback address and it has no web origin, so no page of any origin can sign in through it or call the token endpoint for it |
| Other clients in the realm | Login clients of other applications (§2a) and service identities (§8), each created by its own action, and Keycloak's built-ins. `admin-cli`, `security-admin-console`, `broker`: **disabled**. `account`, `account-console` (the self-service password page) and `realm-management` (bearer-only role holder): enabled with password grant, implicit flow and service account off. The gate asserts, for every client of the realm, that a password grant and a client-credentials grant are refused through the entry **(verified)** |
| `offline_access` | cannot be requested: `coa-mcp-cli` has no optional scopes; a request with it is refused with `invalid_scope` before sign-in **(verified)**. Offline sessions are capped at 30 days in the realm as a second line |
| Used by | the MCP proxy (`packages/mcp-proxy`), which takes the client id from its `SCL_CLIENT_ID` setting (the console's MCP page shows it). The web application does not sign in at the identity provider |
| Scopes to request | `openid email profile` — nothing else is needed, and neither `offline_access` nor `groups` exists as a requirement |
| Signing | RS256, `kid` in the header, key published in the JWKS **(verified)** |
| ID-token claims | `iss` = issuer, `aud` = `"coa-mcp-cli"`, `sub`, `email` (lower-case; also the login name unless the account was given one of its own, §8), `preferred_username` (the login name), `email_verified`, `exp`, `iat` **(verified)**; `groups` **only when the user is in at least one group** (see "Group claim value" below) **(verified)** |
| Group claim name | `groups` |
| Group claim value | JSON array of bare group names, e.g. `["Admin"]` **(verified)**. **A user in no group has NO `groups` claim** — not in the ID token, not in the access token, not in userinfo **(verified)**; Keycloak omits it rather than sending `[]`. **Consumers must treat an absent claim as an empty list.** The shared Python library does (`extract_groups_claim`; the gate verifies a real group-less token → `groups == []`), and unit tests pin it for the API authorizer, the MCP server and the serve runtime. Group names contain no space, comma or `/` (the initializer refuses them) |
| Bearer to send to COA | from an MCP client: the proxy's **ID token**, to the MCP endpoint. The proxy's access token has no `aud` and is refused **(verified)**. For everything else see the table above: only the console's host sends it |

### Redirect URIs of `coa-mcp-cli` (exact match)

| Purpose | URI |
|---|---|
| MCP proxy loopback callback | `http://localhost:9876/oauth/callback` |
| Local development (optional) | `extraRedirectUris` on the construct — **loopback addresses only** (`http://localhost:…`, `http://127.0.0.1:…`); an https address of any origin is refused by the initializer |
| Web origins | none |
| Post-logout | none: a logout that names an address to land on is refused (400) and ends nothing; a logout with the ID token and no address ends the session at once **(verified)** |

Anything else is refused with HTTP 400 **(verified)**. In particular `<ORIGIN>/authenticate/` and
`<LAUNCHPAD_ORIGIN>/authenticate/`, where a page of the entry or of the console would receive a
code, are registered on no client.

**What a page at the console's origin can still get from a signed-in person's session: nothing COA
accepts** (**verified in the gate**, group `bff`, with the session cookies of a person signed in at
the console):

- an authorization request for `coa-mcp-cli` with a redirect under the console's or the entry's origin is refused;
- implicit and hybrid requests (`response_type=token`, `id_token`, `code token`) yield nothing, for
  any client;
- a code for `launchpad-web` goes to the back end's callback and is worth nothing without the client
  secret (401; that error is readable cross-origin — the provider lets any origin read the error of a
  client it could not authenticate — and holds no token);
- a code for `coa-mcp-cli` goes to `http://localhost:9876` on the person's own machine. Exchanged from
  a page at the console's origin, with the valid verifier, the token endpoint answers **403** without a
  CORS header and without a token. (A process on that machine can complete that flow, as the proxy
  does; the token it gets is the proxy's, which the API, the question service and downloads refuse.)

### What every run puts back

An existing realm or client is updated by naming settings, and a setting that is not named stays as it
is. The ones that would loosen sign-in are therefore named, and every run of the initializer restores
them (`idp/tests/test_asserted_state.py`, and against
the real image in the gate):

| What | Asserted value |
|---|---|
| Brute-force protection of the realm | on; **temporary**: after 30 wrong passwords for one account every password is refused, the right one included, for one more minute per further round and at most 15 minutes; never permanent. **The trade:** somebody who knows a person's address can keep that person out for up to 15 minutes per round. Accepted: without it a password can be guessed at leisure. Watch the failed sign-ins in the task log (the realm's `LOGIN_ERROR` events). No operator action clears a lock (the initializer has none and the admin API is not reachable from outside); it ends by itself after at most 15 minutes. The lockout itself was not exercised in the gate (30 failures per account): the gate checks the settings on the real image and that a run restores them |
| Every managed client (`coa-mcp-cli`, login clients, service identities) | not bearer-only; no authorization services; no front-channel logout; no root, base or admin URL; no authentication-flow override; device, CIBA and token-exchange grants off; no session-lifetime override of the client's own, except that a login client's session is pinned: eight idle hours for every login client, and a maximum of eight hours too — for the Launchpad console's client alone, seven days and eight hours (below; shorter than the realm's, never longer); each grant flag stated on or off; redirect URIs, web origins and the token lifetime replaced by the client's own values |
| Default scopes of a service identity | `basic` only, after every update of the client and not only when it is created: Keycloak puts its `service_account` scope back on such a client whenever it is updated, and with it the caller's host name and address (`clientHost`, `clientAddress`) and `client_id` in every token. Left alone, a token issued right after `enable-service-identity` carries them and one issued after the next deployment does not. COA's verifiers read `azp` when `client_id` is absent, so nothing depended on them **(verified in the gate: the token's claims are the same before and after a run)** |
| The public client's redirect URIs and origins | exactly the loopback callback(s); no web origin; no post-logout address. A callback or an origin added by hand is removed |
| Optional scopes of a login client | exactly the scopes of its optional audiences (`coa-console` for the console's client), each a scope of this module's with one audience mapper; a mapper added to such a scope is removed; `offline_access` or any other scope attached by hand is detached |
| Protocol mappers of a managed client | exactly its own (`coa-groups`; for a login client with groups also `console-group-paths`; the audience mapper of a login client or a service identity). A mapper this module did not add is **removed**: one that adds another client's audience or a fixed `groups` value would otherwise survive every run |

What is not a loosening is left alone: the server's own bookkeeping attributes, a description, the
secret, and whether a service identity is enabled. The built-in clients are covered by the hardening
described above, not by this table; client scopes of the realm are not asserted.

### Token lifetimes and refresh

| Item | Value |
|---|---|
| The realm's default access/ID token lifetime | **10 minutes**. It applies to a client without a lifetime of its own (the account pages); no such token is accepted by COA |
| `coa-mcp-cli` (the MCP proxy) | ID token / access token **60 minutes**. The proxy renews it with the cached refresh token while it runs, a minute before it expires and whenever the entry refuses it (`packages/mcp-proxy`, `src/forward.ts`), so an MCP session lasts as long as the sign-in, not as long as one token. The token is good for the MCP endpoint only |
| `launchpad-web` | access token **15 minutes**; a refresh token (held by the console's back end, never by a browser) is good for **8 hours after it was issued** — every renewal returns a new one — and they can be renewed for as long as the person's session at the provider lasts: the client has **no maximum of its own below the realm's 30 days** (`LAUNCHPAD_SESSION_MAX_S` = the realm's), only its own idle limit instead of the realm's 24 h **(verified: `refresh_expires_in` ≤ 28800; the maximum and the idle rule measured on the image with shortened values, see below)** |
| The person's session at the provider (browser cookie; the bound of the proxy's refresh token) | 24 h idle, 30 d maximum |
| Refresh call of the proxy | `grant_type=refresh_token&refresh_token=…&client_id=coa-mcp-cli`, no secret; returns a new ID token **(verified: the gate compares `email`, `aud` and `groups` of the refreshed token with the expected values; other claims are not compared)** |
| Rotation | **off, on purpose**: the same refresh token can be reused until the session ends. No browser holds one (rotation is the remedy for that case). The console's back end uses one user's refresh token from two places at once — the data pages and the agents' calls — and the proxy handles no rotation race: with rotation the second use of a replaced token is read as theft and ends the person's session |
| Revocation | `revocation_endpoint` is in discovery; `token=<refresh>&client_id=coa-mcp-cli` → 200, and the token is dead afterwards **(verified)** |
| Across a restart of the identity provider | signing keys, sessions, refresh tokens and users survive (all in the database) **(verified)** |

## 2a. Login clients: applications that share the realm

A login client is a third kind of client, next to the MCP proxy's and the service identities: a
**confidential** client through which another application's **back end** signs users in. The browser
is redirected to the realm's sign-in page and back with a code; the back end exchanges the code with
the client secret and the PKCE verifier. No token reaches the browser.

| Item | Value |
|---|---|
| Flow | Authorization Code + PKCE (`S256` enforced) + client secret. Password grant, implicit flow, client credentials: off, and refused even with the secret |
| Redirect URIs, post-logout URIs | exact, `https://host[:port]/path` only: no wildcard, no query, no fragment, no user information, no plain HTTP. At most 10 of each |
| Web origins | none: no browser calls the token endpoint |
| Scopes | default: `basic`, `email`, `profile`, `acr`. Optional: one scope per **optional audience** (below) and nothing else — `offline_access` cannot be requested. `roles` and `web-origins` are removed, so the tokens carry no realm or client roles and no audience `account` |
| ID token | `aud` = the client id. It is the application's proof of who signed in; it is **not** a COA token (no verifier of COA accepts a login client's id) |
| Access token | lifetime `accessTokenLifespanSeconds` (default **900**, 60 to 3600); `aud` = the client's `audience` when one is set, plus an optional audience **only when the token request names its scope**; `sub`, `email`, `email_verified`, `preferred_username`; `groups` only when the client asks for it. RS256, same keys and issuer as every token of the realm |
| Optional audiences | `optionalAudiences`: up to four names. Each becomes a client scope of that name (attribute `login.scope.managed=true`, one audience mapper, access token only) attached to the client as **optional**, never as a default. A token carries the audience when the sign-in asked for the scope and the token request names it (`scope=openid email profile <audience>`); a renewal with `scope=openid email profile` drops it **(verified)**; a renewal **without** a `scope` parameter returns the scopes of the sign-in **(recorded in the gate)**, so a caller that wants the default audience alone must say so; a sign-in that did not ask for the scope cannot add it when it renews **(verified)** |
| Refresh token | good for **8 hours** (`client.session.idle.timeout` = `client.session.max.lifespan` = 28800 s), usable only with the client secret; not rotated. The Launchpad console's client is the one exception, for the maximum only (below) |
| Back-channel logout | optional (`backchannelLogoutUri`, exact https). Without it the application is not told when a session ends |
| Marker | client attribute `login.client.managed=true`. The actions touch only clients that carry it, and refuse the ids of `coa-mcp-cli`, the bootstrap account, Keycloak's built-ins and anything starting with `coa-mcp-service-` |
| Reserved audiences | `coa-mcp-cli`, the reserved `coa-web`, `coa-mcp-service`, `coa-mcp-service-*`, Keycloak's built-in client ids, and the client's own id — as `audience` and as an optional audience alike; an optional audience may also not be the client's default audience or the name of one of Keycloak's own scopes |
| Credentials | Secrets Manager `<prefix>-<env>-idp/login/<client id>`: `{"clientId", "clientSecret", "issuer", "redirectUris", "postLogoutRedirectUris", "backchannelLogoutUri", "audience", "optionalAudiences", "accessTokenLifespanSeconds"}`. An application reads `optionalAudiences` before it adds such a scope to a sign-in: a request for a scope the provider does not know fails the whole sign-in (`invalid_scope`). Written by the initializer, which cannot read it back; the secret is in no response, no CloudFormation attribute and no log line (tested) |

### The Launchpad console's client

Declared by the deployment, not by an operator: when the initializer's environment has
`IDP_LAUNCHPAD_ORIGIN` (the console's public origin, `https://<LAUNCHPAD_IP>:<port>`), `initialize`
creates the client and re-applies it on every run, and writes its credentials. The operator actions
refuse to change or delete a declared client (`rotate-login-client` is allowed).

| Item | Value |
|---|---|
| Client id | `launchpad-web` (`IDP_LAUNCHPAD_CLIENT_ID` to name another) |
| Redirect URI | `<LAUNCHPAD_ORIGIN>/api/auth/oidc/callback` — the only one |
| Post-logout | `<LAUNCHPAD_ORIGIN>/` |
| Back-channel logout | `<LAUNCHPAD_ORIGIN>/api/auth/oidc/backchannel-logout`, with the session id in the token (`backchannel.logout.session.required`). When a session of a user who signed in through the client ends at the identity provider — a sign-out from either application, or `disable-user` (§8) — Keycloak posts a signed logout token there (OIDC Back-Channel Logout 1.0), and the console ends its own session of that user |
| Audience of the access token | `coa-mcp-delegated`, on every access token |
| Optional audience | `coa-console`, by the scope of that name: the token the back end puts on the requests of COA's pages (§2b) |
| Access-token lifetime | 900 s |
| Refresh token | **8 idle hours** (`client.session.idle.timeout` = 28800 s): one that is not renewed within eight hours of being issued is dead. **Maximum: the realm's**, 30 days (`client.session.max.lifespan` = 2592000 s, `LAUNCHPAD_SESSION_MAX_S` = `SSO_SESSION_MAX_S`). See "Why the console's client has the realm's maximum" below |
| `groups` in the tokens | yes (bare names, as for every client) |
| `group_paths` in the **ID token** | yes: the same groups by full path (`["/launchpad-admins"]`), for the console itself to decide by — a group of the same name nested under another group has another path. Not in the access token, not in userinfo **(verified)** |
| Credentials | `<prefix>-<env>-idp/login/launchpad-web`; the identity stack's output `LoginClientSecretPrefix` is the part before the client id |
| Client authentication at the token endpoint | the console's back end sends the secret in the request body (`client_secret_post`), not in a Basic header; Keycloak accepts both for this client |

**Why the console's client has the realm's maximum.** The console lets a person confirm an
access credential for its `/v1` API that lasts seven days (`launchpad/docs/cn/interfaces/api-access.md`). Each turn of such a credential trades a refresh token for the
15-minute token COA accepts, exactly as a console turn does — same client, same audience, so a
verifier of COA requires nothing more (§2a "The delegated token", `mcp-service-identity.md` §3a). A
refresh token that stops working eight hours after the sign-in cannot carry seven days, and the
console's back end cannot get a new one without the person. A maximum of seven days plus one console
session on this client would not do what it looks like: a
client's maximum counts from the **first** sign-in of that client in the person's session at
the provider, and neither a later sign-in in the same browser nor the confirmation of a
credential starts it again — so a credential confirmed on the fifth day of such a session would be
refused two days and eight hours later. The client
therefore has no maximum of its own: the realm's thirty days bound it, the seven days are
enforced by the console on every use, and the idle limit stays eight hours. What that means,
measured on the image with the values shortened
(`launchpad/docs/cn/interfaces/api-access.md` §8):

- every renewal returns a new refresh token, good for the idle limit from that moment; the one it
  replaced stays good until ITS idle limit (rotation is off), not longer;
- renewing in time carries a sign-in past the idle limit, also past the realm's 24 idle hours (a
  renewal counts as use of the person's session) — and never past the client's maximum, at which
  every token of the sign-in is refused although none was idle; an access token never outlives it;
- after the maximum, the next sign-in of the same browser session gets a fresh client session;
- revoking any refresh token of a provider session ends that whole session (every token of it
  answers `Session not active`, the browser's session with it); another browser's session of the
  same person is not affected.

The console's own session stays eight hours: its cookie lasts that long, and it revokes the
sign-in's refresh token when it forgets it. The second line behind that is the provider's:
a refresh token of the console's client that the console failed to revoke
is dead eight hours after its last renewal —
and can be renewed until the person's session at the provider ends, thirty days at most — and
only the console's back end can renew it (the client secret; a copy of the console's ledger or
backup together with that secret is what it takes for anybody else). The console keeps a credential's token
alive by renewing it every two hours, so its back end being down for more than eight hours ends
every credential (people pair again).

For the logout notice to arrive, three things hold in a deployment (§5): the client names the
address (above); the identity provider's task may open a connection to the console's address and
port, and to no other address outside AWS endpoints; and Keycloak trusts the entry's certificate
authority, which issued the console's certificate. What the deployment does **not** do is admit
that call on the console's side: the console's listener must accept connections from the address
the identity provider's subnets leave the VPC by (their NAT gateway).

**The delegated token.** The console's back end holds the refresh token and, once per turn, exchanges
it for a fresh access token. That access token is what it hands to COA on the user's behalf: it says
who the user is (`email`, as COA keys its grants), which groups they are in, and it is signed by the
realm. COA must verify it like any other token — signature, issuer, expiry, and the audience
`coa-mcp-delegated` — and take the identity from the verified claims, never from a field next to it:
whatever carries the token to COA (an MCP `_meta` key, a header) can also be written by the caller.

| Verifier, as configured | Result for the delegated access token |
|---|---|
| audience list contains `coa-mcp-delegated` | accepted by `coa_common.auth`; `principal_id` = the user's e-mail, `groups` = the user's groups |
| the entry (either rule), the REST authorizer (`coa-console`), the MCP runtime (`coa-mcp-cli`), with or without `require_id_token` | refused: audience mismatch |
| a serve runtime without a service identity (`coa-console`, `coa-mcp-cli`) | refused: audience mismatch |

Which runtimes list `coa-mcp-delegated` is not decided by this component. **Two do, in a deployment
with a service identity, and no other**: the service MCP runtime, which reads the token from the MCP
request's `params._meta`, verifies it — also that it was issued to `launchpad-web`, lives at most 900 s
and is still good at the realm's `userinfo` endpoint — and carries the call out as that user; and the
serve runtime behind it, which verifies it again (`mcp-service-identity.md` §3a).
The service runtime refuses a tool call without a user's token. The service runtime's limits, option
allow-list, switch and caller restriction belong to the service identity (§8) and do not depend on which
user's token a call carries. **A login client reconfigured
away from those values stops working there**: an access token lifetime above 900 s, or the audience
given to another client, is refused by the service runtime, not accepted.

Consequences to know before listing the audience anywhere:

- `groups` travels with the token. A member of `Admin` who asks through a Launchpad agent is a
  platform administrator in COA for that call, within whatever the service runtime still confines
  (fixed namespaces, read-only tools). A deployment that does not want that creates the client
  without `groups` and grants by e-mail.
- Verification is offline. A token issued before the user signed out or was disabled is valid until
  it expires (at most 15 minutes).
- The token is about 1.1 kB (1,117 characters for a user in one group, measured in the gate).

## 2b. The console token: what the entry and the verifiers behind it require

The token of the first row of the table in §2. The console's back end gets it by renewing the
signed-in user's refresh token with `scope=openid email profile coa-console`.

| Check | Where | Detail |
|---|---|---|
| Comes from the console's host | the entry | the peer address of the connection must be one the entry was told (`launchpad_host_address` → `ENTRY_OIDC_CONSOLE_ADDRESSES`). Checked first, before any key is fetched. **Until that address is handed in the entry accepts no console token at all**: the data pages answer 401 |
| Signature, issuer, expiry | the entry; again the REST authorizer and the serve runtime | RS256, `kid` in the realm's key set, `iss` = the public issuer, 30 s leeway |
| Audience | the entry; again behind it | `aud` itself contains `coa-console` (whatever else it names) |
| Issued to the console's client | the entry | `azp` = `launchpad-web` |
| Lifetime | the entry | `iat` and `exp` are whole numbers and `exp − iat` ≤ 900 s |
| Names a person | the entry | `sub` and `email` non-empty. The authorizer then takes `principal_id` = `email`, the groups from `groups`, `sub` — **the same values it took from an ID token (verified)** |
| Still good at the provider | the entry | the realm's `userinfo` endpoint, asked inside the VPC with the public origin in the forwarding headers **(verified against the real image: 200)**. 200 = good, believed for at most **60 s** per token; 401 = refused, never remembered; anything else = 503, never taken for good. So a person disabled at the provider, or whose session ended, stops at the entry within a minute **(verified: refused at once by an entry that had not asked before; still admitted by one that had asked within the minute)**; checked offline only, the same token still verifies until it expires |

Refused by the same rule (**verified**): the same token from another address; the token an agent's
call carries (delegated audience alone); the console client's ID token and refresh token; the MCP
proxy's ID token and access token. On the MCP endpoint the entry applies the other rule (the proxy's
ID token, offline) and refuses both tokens of the console's client.

**Limits.** The entry is the only place that checks the address, the issuing client, the lifetime and
the provider's word; the REST authorizer and the serve runtime behind it check signature, issuer,
expiry and audience. They are reachable through the entry's role only. A request the console's host
forwards is the console's responsibility: the entry cannot tell whether the host checked its own
session before it forwarded.

## 3. Configuration to write into SSM `/{prefix}/config`

```json
{
  "idpType": "OIDC",
  "oidcSettings": {
    "issuerUrl": "https://<ENTRY_IP>:8443/idp/realms/platform",
    "clientId": "coa-console",
    "mcpClientId": "coa-mcp-cli",
    "groupClaim": "groups",
    "jwksUri": "http://idp.<namespace>:8081/idp/realms/platform/protocol/openid-connect/certs"
  },
  "claimsMappings": [
    { "groupValue": "Admin", "mappedRoles": ["platform-admin"] }
  ]
}
```

- `clientId` is not a client's id here: it is the **audience** the REST authorizer and the serve
  runtime accept in a user's token, `coa-console`. `mcpClientId` is the MCP proxy's client, the
  audience the MCP endpoint accepts. Both are required and checked: the app refuses to synthesize, and
  `deploy.sh` to deploy, with a parameter that names `coa-web` or one name for both
  (write such a parameter again with `scripts/cn_deploy_config.py --write`).
- `groupClaim` must be present: the authentication stack refuses a config without one (there is no default claim name).
- `claimsMappings` must be present: in OIDC mode nothing maps `Admin` to `platform-admin` by default.
- `jwksUri` is the identity provider's address **inside the VPC** (`idp.internalJwksUri`); why, in §6.
- TypeScript: `selfHostedOidcSettings(origin, { jwksUri })`, `selfHostedClaimsMappings()`; the
  construct exposes the complete values as `idp.oidcSettings` and `idp.claimsMappings`.
- All values are known at synth, before the identity provider is deployed: the Elastic IP is handed
  in (`platform/addresses`) and the Cloud Map namespace name is the network stack's.

## 4. Forwarding rules for the entry service

| Rule | Detail |
|---|---|
| Paths to forward | `/idp/realms/platform/` (the one realm; any other realm name, `master` included, is 404) and `/idp/resources/` — these two prefixes are sufficient for sign-in, tokens, logout and revocation **(verified: the gate's proxy forwards nothing else)**. For pages, the gate fetched the login page with its five style/script assets (all 200, all under `/idp/resources/`) and the account page itself (200); the account page's own assets were not exercised; of its use, signing devices out is (the `Methods` row below) |
| Paths to refuse (404) | everything else under `/idp`, in particular `/idp/admin/`, `/idp/realms/master/`, `/idp/health`, `/idp/metrics`. The admin API and the bootstrap account live there |
| Target | `idp.internalOrigin` = `http://idp.<namespace>:8080`, plain HTTP inside the VPC |
| Path rewriting | **none**. Keycloak itself is mounted at `/idp`; forward the path and query unchanged |
| **Path normalization (MUST)** | Decide on the percent-decoded path, and **reject — do not forward, do not rewrite —** any request whose path is not already normal: an encoded slash or backslash (`%2f`, `%5c`), a backslash, a dot-segment (`.`/`..`, also as `%2e`), anything still containing `%` after one decoding (double encoding), an empty segment (`//`), or a path parameter (`;`). What remains must start, case-sensitively, with one of the two prefixes. The query string is not part of the decision and is forwarded as is. Reference implementation and its tests: `forwardable()` in `idp/scripts/tls_proxy.py`, `idp/tests/test_forwarding_rule.py`. The gate sends 15 such paths and requires the 404 to come from the entry, not from Keycloak **(verified)** |
| Request headers to set (overwrite, never pass a client's value) | `X-Forwarded-For: <client IP>`, `X-Forwarded-Proto: https`, `X-Forwarded-Host: <ENTRY_IP>:8443`, `X-Forwarded-Port: 8443`. Drop any incoming `Forwarded` and `X-Forwarded-*` |
| `Host` header | any value; URLs are generated from the fixed public base, not from `Host` or the forwarded headers **(verified)**. `X-Forwarded-For` matters for brute-force lockout and audit logs |
| Response | pass status, `Location`, `Set-Cookie` and body through unchanged; do not follow redirects; do not cache `/idp/realms/`; `/idp/resources/` is versioned and cacheable |
| Methods | `GET`, `POST`, `OPTIONS` — and `DELETE` for exactly three calls of the provider's own account page (`…/account/`, "device activity" and "applications"): `DELETE /idp/realms/platform/account/sessions/<id>` ("sign out" of one device), `DELETE /idp/realms/platform/account/sessions` ("sign out all devices") and `DELETE /idp/realms/platform/account/applications/<client>/sessions` ("end the sessions" of one application). Spelled as the page spells them: `<id>` and `<client>` are one segment of letters, digits, `-`, `_`, `.`, `~` (not starting with a dot, at most 128), nothing escaped, no trailing slash, not the API's versioned alias (`account/v1alpha1/…`), and without a query: the API reads one (`current=true` ends the caller's own session as well) that the page never sends, so a query on these calls is refused too. Every other method, and `DELETE` on every other path, is `405` with an `Allow` header, and nothing is forwarded. **Why these three and no more:** they are what the page's three buttons send; without them a button does nothing and says nothing — a device somebody had signed out would stay signed in. The account API takes more (`DELETE …/credentials/<id>`, `PUT …/credentials/<id>/label`, `DELETE …/linked-accounts/<alias>`, consents, shared resources, verifiable credentials); the page of this realm has no control that sends one of them — it removes a credential through a sign-in action, which asks for the password again, where the bare call would not — so they stay refused. Read from the image (Keycloak 26.8: the account API's resource classes and the page's own calls); a newer Keycloak whose page sends another call needs it added in `entry/src/coa_entry/bundled_idp.py` (`idp_methods`) and in the gate's stand-in (`idp/scripts/tls_proxy.py`, `allowed_methods`; `entry/tests/test_idp_contract.py` holds the two equal). These calls are authenticated by the person's own bearer token of the account page's client, never by a cookie, and act on that person's own sessions only **(verified, gate group `device`: a session signed out there is gone from the list, its refresh token is refused, its access token is refused at userinfo, its browser gets the sign-in form, and the console's logout notice arrives; the other `DELETE` and `PUT` calls answer 405 and change nothing; `/idp/admin/…` and another realm stay 404; the call with another person's session id signs nobody out; a token of the console or of the MCP proxy, no token, or the browser's cookies alone get 401 from the provider, and the right token from a page of another origin 403)** |
| Timeouts | 30 s is ample; no WebSocket, no streaming |
| Cookies | set by Keycloak with `Secure` and `Path=/idp/realms/platform/`, so they never reach the web app or `/api` **(verified for the three cookies set when the login page is requested — `AUTH_SESSION_ID`, `KC_AUTH_SESSION_HASH`, `KC_RESTART`; the cookies set after sign-in were not inspected)** |
| CORS | not needed: discovery, token, revocation and logout are same-origin with the web app **(verified)**. On the **token endpoint** a foreign origin gets no `Access-Control-Allow-Origin` **(verified; this is the only endpoint the gate asserts it for)**. The **JWKS endpoint** is different: Keycloak answers a foreign `Origin` with `Access-Control-Allow-Origin: <that origin>` and `Access-Control-Allow-Credentials: true`, through the entry stand-in and through the JWKS-only listener alike (gate output: `{"entry": {"status": 200, "Access-Control-Allow-Origin": "https://attacker.example", "Access-Control-Allow-Credentials": "true"}, "jwks-only listener": {… same …}}`). The key document is public, so this exposes nothing; Keycloak's configuration was left as is. Other endpoints (discovery, userinfo, revocation, logout) were not tested with a foreign origin, and nothing was tested through the real entry |
| CSP for the web app | the identity provider adds no origin: `authority` is `<ORIGIN>/idp/realms/platform`, same origin as the page |
| Network | call `idp.allowFrom(<entry service>)`. Port 8080 serves everything, including the admin API, so only the entry service (which applies the rules above) and the initializer are admitted to it; token verifiers get `idp.allowJwksFrom(...)` on port 8081 instead (§6) |

The entry service's own token check (before it signs AgentCore calls) can use the internal JWKS
address with `jwks_uri=` and needs no CA **(verified)**.

## 5. The construct

```ts
import { SelfHostedIdp } from "../constructs/cn/idp";

const idp = new SelfHostedIdp(this, "Idp", {
  vpc,                                   // private subnets with egress
  cloudMapNamespace: network.serviceNamespace,
  entryOrigin: `https://${entryIp}:8443`, // may be a deploy-time value
  initialAdminEmail: "admin@example.com",
});
idp.allowFrom(entryService);             // port 8080: the entry only (besides the initializer)
idp.allowJwksFrom(authorizerFunction);   // port 8081: each token verifier, keys only
```

| Property | Meaning |
|---|---|
| `issuerUrl`, `oidcSettings`, `claimsMappings` | §1, §3 |
| `internalOrigin` | forward target for the entry |
| `securityGroup`, `allowFrom(peer)` | port 8080 (Keycloak): the entry service only |
| `allowJwksFrom(peer)` | port 8081 (JWKS-only listener): token verifiers |
| `internalJwksUri`, `internalJwksDomain` | value of `oidcSettings.jwksUri`, and the namespace verifiers need to accept it |
| `adminPasswordSecret` | first administrator's password |
| `initializerFunction` | `{prefix}-{env}-idp-init`: the administration function (initialization and every operator action, §8) |
| `directoryFunction` | `{prefix}-{env}-idp-directory`: the read-only function (`get-user` only, §8) |
| `applicationsFunction` | `{prefix}-{env}-idp-applications`: decides applications for an account and nothing else (§8a) |
| `userSecretPrefix` | `{prefix}-{env}-idp/users/` |
| `trustCertificateAuthority(parameter, fingerprint)` | makes Keycloak trust a CA for the https calls it makes itself (the logout notice). The identity stack passes the entry's CA parameter and its fingerprint |
| `loginSecretPrefix` | `{prefix}-{env}-idp/login/` — where login clients' credentials are (§2a) |
| `service`, `database` | for monitoring and dependencies |

Optional props: `applicationGroups`
(`["launchpad-users"]`; the administrators' groups `Admin` and `launchpad-admins` are refused
at synth) — §8a; `vpcSubnets`, `cluster`, `image`, `cpuArchitecture` (default ARM64),
`databaseInstanceType` (default `db.t4g.micro`), `postgresVersion` (default 16), `removalPolicy`
(default `DESTROY`), `extraRedirectUris`, `trustedProxyCidr` (default the VPC CIDR).

### What it creates

| Resource | Notes |
|---|---|
| ECS Fargate service `{prefix}-{env}-idp`, 1 task, 1 vCPU / 2 GB | private subnets, no public IP; old task stops before the new one starts (brief sign-in outage on redeploy) |
| RDS PostgreSQL 16, `db.t4g.micro`, 20 GB gp3 | encrypted, not public, single-AZ, 7-day backups; ingress only from the task |
| Secrets Manager | `{prefix}-{env}-idp/database`, `…/bootstrap-admin`, `…/initial-admin-password`; later `…/users/<email>`, `…/login/<client id>` and `…/service/<name>`, created by the initializer and not part of the stack |
| Log groups | `/ecs/{prefix}-{env}-idp`, `/aws/lambda/{prefix}-{env}-idp-init`, `/aws/lambda/{prefix}-{env}-idp-directory`, one month |
| Lambda `{prefix}-{env}-idp-directory` (python3.12) | the initializer's code behind another entry point (`handler.directory_handler`), in the same subnets and security group. It answers `get-user` and refuses every other action and every CloudFormation event before anything is read or contacted. Its role is its own: it reads the bootstrap credential (it must authenticate to the admin API) and can write nothing — no secret, no table, no parameter. Its environment has the provider's address, the entry origin and the bootstrap client only. Stack output `DirectoryFunctionName` |
| Second container `jwks` in the task (nginx-unprivileged 1.28, from `idp/jwks-proxy`) | listens on 8081, forwards exactly `GET /idp/realms/platform/protocol/openid-connect/certs` to Keycloak on localhost, 404 for everything else, drops caller-supplied forwarding/auth headers **(verified in the gate: 15 other paths 404, POST 403)** |
| Lambda `{prefix}-{env}-idp-applications` (python3.12) | the initializer's code behind a third entry point (`handler.applications_handler`), same subnets and security group. It answers `list-applications`, `approve-application`, `reject-application`, `reject-applications`, `check-applications` and `delete-approved-account` (§8a) and refuses every other action and every CloudFormation event before anything is read or contacted. Its role is its own, like the read-only function's: it reads the bootstrap credential and can write nothing in AWS. Its environment has the provider's address, the entry origin, the bootstrap client, the administrators' group (to refuse it) and the groups an approval may add (§8a). Stack output `ApplicationsFunctionName` |
| EventBridge rule `{prefix}-{env}-idp-applications-check` | `rate(15 minutes)`, target the applications function with `{"action": "check-applications"}`, no retry; the stack's one Lambda permission. That run closes the registration page when the realm no longer holds an unapproved account back; it changes no account and deletes none (§8a) |
| Lambda `{prefix}-{env}-idp-init` (python3.12) + custom resource `Custom::CoaIdpInitialization` | in the VPC; runs the initializer at deploy time. The function is the service token and answers CloudFormation itself — no provider-framework Lambda, so no Node.js runtime is involved; `ServiceTimeout` 15 min |
| Three security groups | task, database, initializer; no rule names a CIDR as source; the task group has separate rules for 8080 and 8081. The task's egress: TCP 443 to anywhere (AWS endpoints), its database, and TCP `<port>` to `<LAUNCHPAD_IP>/32` (the logout notice) — the Launchpad origin must therefore be `https://<IPv4>:<port>` and known at synth |
| Two Docker image assets | `idp/keycloak` (pulls `quay.io/keycloak/keycloak:26.8.2`, pinned by digest; `--build-arg KEYCLOAK_IMAGE=` for a mirror; adds the start script and the login theme `themes/platform`, §8a) and `idp/jwks-proxy` (pulls `nginxinc/nginx-unprivileged:1.28-alpine` from Docker Hub, pinned by digest; `--build-arg NGINX_IMAGE=`) |

Nothing is created outside the stack that instantiates it.

### Environment, secrets, IAM

Container (plain): `KC_HOSTNAME=<ORIGIN>/idp`, `KC_HTTP_ENABLED=true`, `KC_HTTP_PORT=8080`,
`KC_HTTP_MANAGEMENT_PORT=9000`, `KC_PROXY_HEADERS=xforwarded`, `KC_PROXY_TRUSTED_ADDRESSES=<VPC CIDR>`,
`KC_DB_URL_HOST/PORT/DATABASE`, `KC_DB_URL_PROPERTIES=?sslmode=require`,
`KC_BOOTSTRAP_ADMIN_CLIENT_ID=coa-idp-bootstrap`, `JAVA_OPTS_KC_HEAP`,
`KC_SPI_EVENTS_LISTENER_JBOSS_LOGGING_SUCCESS_LEVEL=info` (sign-in events, successes included, go
to the task log; the gate checks that no password, secret or token appears in any log).
JWKS listener container: `JWKS_LISTEN_PORT=8081`, `JWKS_UPSTREAM=127.0.0.1:8080`. The realm whose keys it serves is fixed in its template.
Build-time (in the image): `KC_DB=postgres`, `KC_CACHE=local`, `KC_HEALTH_ENABLED=true`,
`KC_HTTP_RELATIVE_PATH=/idp`.

Container (ECS `secrets`, from Secrets Manager): `KC_DB_USERNAME`, `KC_DB_PASSWORD`,
`KC_BOOTSTRAP_ADMIN_CLIENT_SECRET`. From SSM, once `trustCertificateAuthority` was called:
`KC_TRUSTED_CA_PEM` = the entry's CA certificate (`/{prefix}/{env}/entry/ca-certificate`; public).
The image's entry point (`idp/keycloak/entrypoint.sh`) writes it to a file and adds that file to
`KC_TRUSTSTORE_PATHS` before starting Keycloak; a value that holds no certificate stops the start.
`KC_TRUSTED_CA_FINGERPRINT` (plain) is the CA's fingerprint: it changes when the authority is
replaced, so the task is replaced with it and reads the new certificate.

Initializer Lambda: `IDP_INTERNAL_URL`, `IDP_ENTRY_ORIGIN`, `IDP_CLIENT_ID`,
`IDP_ADMIN_GROUP`, `IDP_ADMIN_USERNAME` and/or `IDP_ADMIN_EMAIL` (§8), `IDP_BOOTSTRAP_CLIENT_ID`, `IDP_EXTRA_REDIRECT_URIS`,
`IDP_USER_SECRET_PREFIX`, `IDP_LOGIN_SECRET_PREFIX`, and two **ARNs** (`IDP_BOOTSTRAP_SECRET_ARN`,
`IDP_ADMIN_PASSWORD_SECRET_ARN`); it reads the values at run time. `IDP_LAUNCHPAD_ORIGIN` and `IDP_LAUNCHPAD_CLIENT_ID` declare the
Launchpad console's login client (§2a): the identity stack takes the console's origin as the
required context key `launchpad_origin` (`SCL_LAUNCHPAD_ORIGIN`) and the construct passes it on
(`launchpadOrigin`; the custom resource carries it as `LaunchpadOrigin`).
The custom resource carries `Realm` and `RealmDisplayName`, so changing either re-runs the
initializer.

Applications Lambda (§8a): `IDP_INTERNAL_URL`, `IDP_ENTRY_ORIGIN`, `IDP_BOOTSTRAP_CLIENT_ID`,
`IDP_BOOTSTRAP_SECRET_ARN`, `IDP_ADMIN_GROUP`, `IDP_APPLICATION_GROUPS`, and
`IDP_ADMIN_USERNAME` — the first administrator's login name (the address, when the
deployment names one by address only), so that the function never deletes that account.

Both the initializer and the applications Lambda: `IDP_GRANTS_FUNCTION`, the name of the data
service's account-grants function (`{prefix}-{env}-account-grants`), which they ask to take an account's
grants back (§8a "An account's grants in the data service").

IAM created by the construct: task execution role reads the three container secrets and pulls the
image; the initializer reads the bootstrap and admin-password secrets and may
`CreateSecret`/`PutSecretValue`/`DeleteSecret` only on `…:secret:{prefix}-{env}-idp/users/*`,
`…/login/*` and `…/service/*` (it cannot read any of them back). The initializer and the
applications function may each invoke one function of the data service, the account-grants function, by
its fixed name (`lambda:InvokeFunction` on `…:function:{prefix}-{env}-account-grants`); neither holds
a table or a key of the data service. The
task role has no AWS permissions. No SSM parameter is read or written by the construct.

An application that signs users in through a login client needs, on its own role:
`secretsmanager:GetSecretValue` on `…:secret:{prefix}-{env}-idp/login/<its client id>-*`, and
`ssm:GetParameter` on the entry's CA certificate (§6) to trust the issuer's certificate. Nothing in
this construct grants either; the application's own stack does.

Needed from the network: from the private subnets, reachability of ECR, CloudWatch Logs and
Secrets Manager (interface endpoints or NAT) on 443, and resolution of the Cloud Map namespace.

## 6. Trusting the self-signed CA, and `jwksUri`

### The helper (Python, every verifier)

```python
from coa_common.auth import build_token_authorizer, resolve_oidc_ca_bundle

authorizer = build_token_authorizer(
    issuer=os.environ["JWT_ISSUER_URL"],
    region=os.environ["AWS_REGION"],
    client_id=os.environ["JWT_CLIENT_ID"],
    jwks_uri=os.environ.get("JWT_JWKS_URI") or None,
    group_claim_name=os.environ.get("GROUP_CLAIM_NAME", "groups"),
    ca_bundle=resolve_oidc_ca_bundle(),          # <- the one added argument
)
```

`resolve_oidc_ca_bundle()` reads `COA_OIDC_CA_BUNDLE_PEM` (PEM text; literal `\n` accepted), else
`COA_OIDC_CA_BUNDLE_FILE` (path). It returns the path of a bundle with the public roots plus that CA,
or `None` when neither is set — then no `verify` argument is passed and behaviour is exactly upstream
v0.3.11's. A value that is not a certificate, an unreadable file or a private key raises `ValueError`
(the API authorizer turns that into a deny and logs the reason). The bundle is used for the
discovery and JWKS requests only; nothing else in the process changes its trust.

- **The verifiers that pass `ca_bundle=resolve_oidc_ca_bundle()`**: the `packages/control-plane` API
  authorizer (`authorization/handler.py`), the MCP server
  (`packages/mcp-server/src/coa_mcp/auth/claims.py`, the `build_token_authorizer` call),
  `packages/context-manager` and the entry service, wherever they verify the forwarded token.
  A test double for a self-signed provider is `coa_common.auth.testing.SelfSignedIdp`.
- **Not Python**: the MCP proxy on a user's machine needs the CA through Node
  (`NODE_EXTRA_CA_CERTS=/path/ca.pem`); browsers accept the certificate once.

### Distributing the CA

The CA certificate (public part) is an SSM String parameter written by the first deployment phase.
Its name is fixed by `entry-contract.md`: `/{prefix}/{env}/entry/ca-certificate`.
The stacks put it into each verifier's environment at deploy time:

```ts
import { apiAuthorizerOidcEnvironment, mcpServerOidcEnvironment, oidcCaEnvironment,
         caCertificatePemFromSsm } from "../constructs/cn/idp";

const trust = {
  jwksUri: authProps.oidcSettings.jwksUri,
  caCertificatePem: caCertificatePemFromSsm(this, caParam),
};
environment: { ...existing, ...apiAuthorizerOidcEnvironment(trust) }   // JWKS_URI + CA  (api-stack)
environment: { ...existing, ...mcpServerOidcEnvironment(trust) }       // JWT_JWKS_URI + CA (mcp-stack)
environment: { ...existing, ...oidcCaEnvironment(trust) }              // CA only (serve, entry)
```

Each helper returns `{}` when nothing is set. Constraints: the
parameter must exist before the consuming stacks deploy; a new CA takes effect on their next
deployment; Lambda allows 4 KB for all environment variables together, so use an EC P-256 or
RSA-2048 CA (about 0.6–1.2 KB of PEM), not a chain.

### `oidcSettings.jwksUri`

Upstream v0.3.11 writes it to SSM `/jwks-uri` and nothing reads that parameter. Here `app.ts` passes
`oidcSettings.jwksUri` to `ApiStack` and `McpStack`, and the library and both verifiers honour an
explicit JWKS URI: when set, verifiers skip discovery.

### Which address server-side verifiers use

Verifiers inside the VPC — the API authorizer Lambda (the API is PRIVATE in China and its authorizer
runs in private subnets), the MCP server, the serve runtime and the entry service — use two
different addresses for two different things:

| What | Value | Why |
|---|---|---|
| Expected issuer (`JWKS_ISSUER` / `JWT_ISSUER_URL`) | the **public** issuer `<ORIGIN>/idp/realms/platform` | tokens carry it in `iss`; the comparison is a string comparison and must be exact. It is never fetched when `jwksUri` is set |
| Keys (`oidcSettings.jwksUri` → `JWKS_URI` / `JWT_JWKS_URI`) | the **internal** JWKS URL `http://idp.<namespace>:8081/idp/realms/platform/protocol/openid-connect/certs` (the JWKS-only listener) | reachable from private subnets without NAT, without the entry and without its CA |

This is the default (`entry-contract.md`, "身份源的两个地址"). Reasons for not fetching through the
entry: the path private subnet → NAT → `<ENTRY_IP>:8443` → load balancer → entry → identity provider
makes every API call depend on the entry and on a hairpin that only a real deployment can prove; it needs egress to
8443 from groups that allow 443 only; and it needs the self-signed CA in every verifier.
Discovery cannot be moved inside the VPC instead: the library builds the discovery URL from the
issuer, and the document served at the internal address still lists the public `jwks_uri`. Hence
`jwksUri`, which skips discovery altogether.

What each verifier needs:

| Verifier | Issuer variable | JWKS variable | Audience | Group claim | Network |
|---|---|---|---|---|---|
| API authorizer Lambda (`packages/control-plane`) | `JWKS_ISSUER` = public issuer (from SSM `/issuer`, as in stock) | `JWKS_URI` = internal JWKS URL and `COA_OIDC_INTERNAL_JWKS_DOMAINS` = `<namespace>` — `apiAuthorizerOidcEnvironment({ jwksUri: idp.internalJwksUri, internalJwksDomain: idp.internalJwksDomain })`, fed by `app.ts` passing `oidcSettings.jwksUri` to `ApiStack` | `CLIENT_ID` = `coa-console` (the audience of the console's token, §2b; `oidcSettings.clientId`) | `GROUP_CLAIM_NAME` = `groups` | `idp.allowJwksFrom(authorizer)`; egress to 8081 |
| MCP server (`packages/mcp-server`) | `JWT_ISSUER_URL` = public issuer | `JWT_JWKS_URI` = internal JWKS URL and `COA_OIDC_INTERNAL_JWKS_DOMAINS` = `<namespace>` — `mcpServerOidcEnvironment({ jwksUri: idp.internalJwksUri, internalJwksDomain: idp.internalJwksDomain })` | `JWT_CLIENT_ID` = `coa-mcp-cli` (the MCP proxy's client; `oidcSettings.mcpClientId`) | `GROUP_CLAIM_NAME` = `groups` | `idp.allowJwksFrom(MCP runtime SG)`; egress to 8081 (443 only in stock) |
| Serve runtime (`packages/context-manager`) and entry service | the names in `interfaces/entry.md`; same two values | same | serve runtime: `coa-console`, `coa-mcp-cli`, and with a service identity `coa-mcp-service` and `coa-mcp-delegated`. Entry: two rules, `ENTRY_OIDC_MCP_AUDIENCES` = `coa-mcp-cli` for the MCP endpoint and `ENTRY_OIDC_CONSOLE_*` for everything else (§2b, `entry.md` §4) | `groups` | `idp.allowJwksFrom(...)`; egress to 8081 (the entry additionally has `allowFrom` on 8080 for forwarding) |

With these, no verifier needs `COA_OIDC_CA_BUNDLE_PEM`. In code every verifier still passes
`ca_bundle=resolve_oidc_ca_bundle()`, which returns `None` here; that keeps the fallback one
environment variable away.

Cost: the keys travel over plain HTTP inside the VPC, protected by the security group
(`idp.allowJwksFrom(<verifier>)`, port 8081) rather than by TLS.

**A verifier can reach the key document and nothing else.** Keycloak's own port serves the admin API
and the `master` realm next to the keys, so verifiers are not admitted to it. They are admitted to a
second listener in the same task that forwards one exact path. Chosen over fetching through the
entry (keeps verification independent of the entry) and over a copy of the keys in SSM or S3 (the
library fetches over HTTP only, and a copy would lag a key rotation). Cost: one small container.

**Plain HTTP is accepted only for an internal host.** The library refuses, when the authorizer is
built, an explicit `jwksUri` that is not `https://` unless its host is `localhost`, an RFC 1918 /
loopback / link-local / unique-local IP literal, or a name under a suffix listed in
`COA_OIDC_INTERNAL_JWKS_DOMAINS` (the Cloud Map namespace). The helpers apply the same rule at synth
time (`assertJwksUri`). A mistyped public address therefore fails closed instead of trusting keys from
the network path. With no `jwksUri` nothing is checked and behaviour is upstream v0.3.11's.

Fallback, kept working and tested: leave `jwksUri` unset (or set it to the public JWKS URL), give the
verifier the CA as above, and open its egress to `<ENTRY_IP>:8443`. Both variants pass in the gate
against the real provider.

## 7. Deployment order (requirement)

1. **Phase 1** — network, entry (on the Elastic IP handed in; certificate, CA parameter), `SelfHostedIdp`, and
   `idp.allowFrom(entry)`. At the end of this phase the identity provider is complete and usable —
   realm, client, `Admin` group and first administrator exist (and, when the console's origin was
   given, the Launchpad login client and its credentials), and `<ORIGIN>/idp/realms/platform/…`
   answers through the entry — with **nothing from phase 2 present**: the construct reads no SSM
   parameter, the initializer talks to the private address, and the entry's 503 for `/api` and
   `/agentcore` does not concern `/idp`. The identity provider needs only the Elastic IP from the entry, and the
   entry needs only `idp.internalOrigin` and the security group, so there is no cycle. The custom
   resource initializes the realm during this deployment, through the private address; it does not
   depend on the entry being up.
2. Write `/{prefix}/config` (§3). `app.ts` reads it at synth time, so this must precede step 3.
3. **Phase 2** — every other stack, with `idpType: "OIDC"`.
4. Sign in at `<ORIGIN>/` as the first administrator (§8).

The Elastic IP is not replaced in place. It is the addresses stack's (`platform/addresses`) and never
changes for an environment; `deploy.sh` refuses a deploy that is given another address, or another
Launchpad origin, than the deployed identity stack has (`cn_deploy_config.py --check-addresses`).
An identity stack that was destroyed and deployed again on the same addresses has the same issuer but
new signing keys and users: rewrite `/{prefix}/config` after its phase 1, then deploy phase 2.

Building the image needs `quay.io` from the build host and, for the default ARM64 task, an arm64
builder (QEMU works, about 2 minutes). `cpuArchitecture: X86_64` avoids emulation.

## 8. Initialization and operations

Changing `initialAdminEmail` and redeploying creates the new administrator and removes the previous
one from the `Admin` group (the account itself stays; delete it with `delete-user` if wanted).
Secrets created by `add-user` under `{prefix}-{env}-idp/users/` are not part of the stack: delete them
with `delete-user`, or by name when tearing the deployment down.

Initialization is automatic (custom resource). It is idempotent: realm settings (name shown,
languages, verified e-mail required), the `approved` role and the two flows that ask for it
(§8a), client, mapper, user-profile rules, `Admin` group, the console administrators' group,
first administrator and the login clients the deployment declares are asserted on every run;
an existing user's password and an existing client's secret are never touched. Whether the
registration page is open follows a rule of its own (§8a) and is the last thing a run decides. To run it again by hand:

```bash
aws lambda invoke --function-name <prefix>-<env>-idp-init \
  --cli-binary-format raw-in-base64-out --payload '{"action":"initialize"}' /dev/stdout
```

**First administrator.** The deployment names it by a login name that is not an e-mail address
(`idp_admin_username`, `SCL_IDP_ADMIN_USERNAME`; for example `admin`), by an e-mail
(`idp_admin_email`, `SCL_IDP_ADMIN_EMAIL`), or by both; one of the two is required and both are
checked at synth and by `preflight-deploy.sh`. The identity stack's output `AdminLoginName` is what
it signs in with.

| Given | Login name | E-mail (the principal in COA) |
|---|---|---|
| login name only | the login name | `<login name>@platform.invalid`, marked verified |
| e-mail only | the e-mail | the e-mail |
| both | the login name | the e-mail |

A login name is 3 to 32 characters: a lower-case letter or digit, then `a-z`, `0-9`, `.`, `_` or
`-` (no `@`, so it cannot be mistaken for anybody's address). The realm keeps login name and e-mail
apart (`registrationEmailAsUsername` off) and lets either sign in; a user can change neither
**(verified, including a forged profile submission)**.

Why an account without a given e-mail still gets one: COA's verifiers and the Launchpad console
both identify a person by the `email` claim and refuse a token without it, and the realm does not
sign in an unverified address. `.invalid` is a reserved top-level domain that can never be
delegated, so the address belongs to this account alone, nobody can receive mail at it or claim
it, and marking it verified vouches for no mailbox. Exempting one account from "has a verified
e-mail" instead would mean changing what every verifier takes as the principal. Giving the
account a real address later (set `idp_admin_email` and deploy) changes the address, not the
account; its administrator rights come from the `Admin` group, not from the address.

The login name cannot be changed: another name makes another account, and the previous one is
taken out of the `Admin` group **and out of the console administrators' group** (the account
itself stays). The answer of the run says so apart: `previousAdminDemoted` (the `Admin`
group), `previousConsoleAdminDemoted` (`launchpad-admins`).

Initial password:

```bash
aws secretsmanager get-secret-value --secret-id <prefix>-<env>-idp/initial-admin-password \
  --query SecretString --output text
```

It is **temporary**: the first sign-in asks for a new password (at least 12 characters) before
anything else **(verified: no code is issued with the initial password, and it stops working once
a new one is chosen)**. After that the secret no longer holds the administrator's password. To get
back in when the password is lost: put a new value into that secret, then invoke with
`{"action":"initialize","resetAdminPassword":true}` — that value is temporary again. No run of the
initializer enables a first administrator somebody disabled, with or without a new password: the
answer says `"adminEnabled": false`, and `enable-user` (below) is what switches the account on.

In the Launchpad console this account is found by issuer and `sub` and is an **administrator
from its first sign-in**: with a console in the deployment (`launchpad_origin`) the initializer
creates the group `launchpad-admins` and puts the first administrator in it **once** — on the
run that creates the account, on the run that creates the group (an administrator that existed
before the console did), or on the run that names another first administrator; the answer says
`consoleAdminGranted`. **Not on every run:** who administers the console is what the group
says, and a first administrator an operator took out with `remove-from-group` is not put back
by the next deployment **(verified)**. The console makes a member of that group an
administrator without approval (`launchpad/docs/cn/interfaces/users-and-ownership.md` §9.8). The console's built-in administrator is called `local-admin`, not `admin`, so this account is `admin` in
the console too. The two are unrelated accounts; `local-admin` is the way in before anybody is
in the group and while the provider is down.

**The console administrators' group, `launchpad-admins`.** A group of its own, so that
"administrator of COA" (`Admin`, mapped to `platform-admin`) and "administrator of the
console" can be different people; named like `launchpad-users`. Nothing in COA is granted to
it. The console reads it **by its full path, `/launchpad-admins`**: from the `group_paths`
claim of the ID token its own client is issued and from `groupPaths` of `get-user` between
sign-ins **(verified: the claim is there for a member and absent otherwise; `add-user` and
`remove-from-group` show in the next token and in `get-user`)**. The bare names of `groups`
cannot tell the group from one of the same name nested under another — somebody put into
`/launchpad-users/launchpad-admins` has `launchpad-admins` in `groups` **(verified)** — and
the console does not read them for this. (COA's own `Admin` → `platform-admin` mapping
goes by the bare name: only operators can create a group, at
any level.)
**Who can change its members: operators, through the administration function, and nobody
else** — `add-user` with `"groups": ["launchpad-admins"]` puts an account in (an existing
account too: `add-user` only adds groups), `remove-from-group` takes it out; the read-only
and the applications function refuse both, and an approval of an application can never add
the group (the function and the construct refuse it on the list of groups). The mapper sends
bare group names (`full.path` off), so a group of that name at any level of the realm's group
tree counts; only operators create groups.

**Add a user** (the password never appears on a command line or in a log):

```bash
aws lambda invoke --function-name <prefix>-<env>-idp-init --cli-binary-format raw-in-base64-out \
  --payload '{"action":"add-user","username":"analyst","email":"analyst@example.com","groups":[]}' /dev/stdout
# -> {"username": "analyst", "email": "analyst@example.com", "created": true, "enabled": true, "groups": [],
#     "passwordSecretName": "<prefix>-<env>-idp/users/analyst"}
aws secretsmanager get-secret-value --secret-id <prefix>-<env>-idp/users/analyst \
  --query SecretString --output text
```

An account is opened under a **login name**; the address is optional. The rules are the first
administrator's (the table above), for every account:

| `add-user` key | Required | What it is |
|---|---|---|
| `username` | yes | the login name: 3 to 32 characters, a lower-case letter or digit, then `a-z`, `0-9`, `.`, `_` or `-`. Never an address (a name with `@` is refused), and not a name Keycloak keeps for a client (`service-account-…`). Upper case is lowered. It cannot be changed afterwards |
| `email` | no | the person's address. Left out, the account gets `<login name>@platform.invalid`, marked verified — an address that receives nothing, which is what COA then sees as the principal. Given later (`add-user` again with the same `username` and an `email`), it replaces the made-up one on the same account (same `sub`). Asking again **without** it keeps whatever address the account has. An address another account has is refused; `…@platform.invalid` cannot be given by hand |
| `groups` | no | group names; `add-user` again only adds |
| `resetPassword` | no | `true` issues a new temporary password. It does not enable a disabled account |

Any other key is refused, and so is a request without `username` — in particular one
with `email` alone, which names nobody's login name. The temporary password is stored under the
**login name** (`<prefix>-<env>-idp/users/<login name>`), so the secret's name holds no address.

The user signs in with the login name (or the address, if it is a real one) and that temporary password and must choose a new one (at least 12
characters) before reaching COA **(verified in the gate for an account without an address: the password-update form is shown instead of a code — not the e-mail verification step, not a profile form — and the token then carries the login name as `preferred_username` and the made-up address, verified)**. `"groups":["Admin"]` makes an administrator; any
other group name needs its own `claimsMappings` entry or per-user grants in COA. Running `add-user`
again for an existing user only adds groups; `"resetPassword":true` issues a new temporary password.
`"enabled"` in the answer is whether the account may sign in as it is after the action: `false` is an
account somebody disabled, which `add-user` leaves disabled whatever it was asked to do.
`{"action":"delete-user","username":…}` (or `"email":…`) removes the user and the stored temporary password —
after the data service has taken back the account's grants (§8a "An account's grants in the data service";
`grantsRevoked` in the answer), and not while the person is the only owner of a data domain.
`{"action":"remove-from-group","username":…,"group":…}` (or `"email":…`) takes the account out of
one group and answers `{"username", "email", "group", "found", "removed", "groups"}` — the groups
it is in afterwards; nothing else about the account changes.

**`add-user` never takes over an application.** A login name held by an account that was not
approved — somebody's application (§8a), with a password that person chose — is refused, with
the way out (reject it in the console's Users page, or `delete-user`, then run `add-user`
again; or approve it there). Without this, somebody who guessed the login name an operator was
about to open could register it first and would be handed the operator's e-mail address and
groups on an account whose password they know **(verified: refused, and nothing about the
application changed)**. The same holds for the first administrator the deployment names: a
run that finds its login name held by an application fails and says so.

Access in COA is keyed by the e-mail claim. An account without an address is therefore granted
access under `<login name>@platform.invalid`; giving it a real address later changes the principal
COA sees, and grants made to the made-up address do not follow — grant by group where that matters.

Users can change their own password at `<ORIGIN>/idp/realms/platform/account/` (the page is served through
the entry; the change itself was not exercised in the gate). They cannot change their
e-mail (grants are keyed by it; **verified**: an account-API update with another e-mail and user
name is answered 204 and changes nothing; requesting the `UPDATE_PROFILE` action shows a form with
`firstName` and `lastName` only; requesting `UPDATE_EMAIL` produces no form at all — 0 input fields),
register themselves, or reset a forgotten password (no mail server):
an operator runs `add-user` with `resetPassword`.

**The made-up address is not shown on the provider's pages.** The one page of Keycloak's
that prints it is the account page's personal information (its e-mail field, read-only).
The account theme's script stands between that page and the account API: for an account
whose address ends in `@<realm>.invalid` the page is given the realm's text "未设置邮箱" /
"No e-mail set" (`accountNoEmailSet`, realm localization) in place of the address, and when
the person saves the form the request goes on to the provider with the address as the
provider holds it. The realm's name comes from the page itself, so the rule is the
initializer's (`placeholder_email`) and is written once. Nothing stored changes, the field
stays read-only, and an account with a mailbox is shown and sent as it is. Without the
script (a browser that blocks it, a parent theme that stops loading scripts) the page shows
the stored address again; nothing else depends on it. `idp/tests/test_account_theme.py`
runs the script against the page's two requests; the gate checks that the real page links
it and that it and the text are served (group `theme`). **Seen on the real image
(26.8.2), in a browser:** sign-in, the forced and the chosen password change, signing in
again (which shows the login name), the application form and the other account pages never
show the address; the personal information shows the text;
a save there sends the stored address and leaves it unchanged (204).

`add-user` marks the address verified, and repairs that mark when run again for an existing account.
An account that exists without the mark (created any other way) is stopped at sign-in (§2) until an
operator runs `add-user` for it.

To give every account an application creates the same COA access, put them in a group when they are
created (`"groups":["launchpad-users"]`) and grant the namespace role to the group once.

**Disable, enable, look up** (what an application that keeps its own user list needs from the realm):

These three and `delete-user` name the account by its login name (`"username"`) **or** by its address
(`"email"`) — exactly one of the two; both, neither, or any other key is refused. The answer names an
existing account by both.

| Action (`{"action": …, "username": …}` or `{"action": …, "email": …}`) | What it does |
|---|---|
| `disable-user` | The account can no longer sign in or refresh a token, and its sessions in **every** application of the realm are ended (Keycloak's per-user logout). Tokens already issued still verify offline until they expire (at most 60 minutes for the MCP proxy's, 15 for a login client's); the console's token, which the entry confirms with the provider, stops at the entry within a minute (§2b). Returns `{"username", "email", "found", "enabled": false}`; `found: false` (with only the name that was asked) when there is no such account, and nothing is created |
| `enable-user` | Switches the account on again; its password and groups are as they were. The **only** action that enables an account: `add-user` in any form and the initializer leave a disabled account disabled |
| `get-user` | `{"username", "email", "exists", "id", "enabled", "emailVerified", "approved", "groups", "groupPaths"}` — no credential of any kind. `groupPaths` are the groups of `groups` by full path (`/launchpad-admins`). `approved: false` is an application that waits (§8a): it cannot sign in whatever else is set. `id` is the account's number at the provider, the `sub` of its tokens **(verified in the gate)**: an address deleted and opened again is another account with another `id`, which is how an application that keyed a person by `sub` tells the two apart. An unknown account is `{"email", "exists": false}` or `{"username", "exists": false}`, whichever was asked |

**The read-only function.** An application that only needs to ask — the Launchpad console, which
stops a person's console account once the provider no longer lets them sign in — is allowed to
invoke `<prefix>-<env>-idp-directory` (stack output `DirectoryFunctionName`), **not** the
administration function: whoever can invoke that one can also add, disable and delete accounts and
clients. The read-only function takes `{"action": "get-user", "email": …}` or
`{"action": "get-user", "username": …}` and nothing else (an extra
key is refused), gives the same answer, and logs that somebody was asked about, not who. The
Launchpad host template, `deploy_cn.py` and the pre-flight tool accept only a name ending in
`-idp-directory` and refuse the administration function's. **Limit:** the function still holds the
bootstrap credential, because reading a user goes through the admin API; what is narrowed is what a
caller can make it do, not what its role could do if its code were replaced.

**Nothing but `enable-user` enables a disabled account.** `add-user` for a disabled account does
what it was asked — a new temporary password with `resetPassword`, the groups, the address, the
verified mark and the `approved` role repaired — and leaves the account disabled; so does every
run of the initializer for the first administrator. Their answers say so (`"enabled": false`,
`"adminEnabled": false`). No update these actions send names `enabled`, so an account disabled
between their read and their write stays disabled too **(verified against the image, 26.8.2: an
update without `enabled` and a password reset leave a disabled account disabled; an update that
carries the value read before the disabling switches it on again)**. Were `add-user` and
the initializer to enable the account as a side effect ("this person may sign in"), a
password reset would undo a disabling for everything that asks only the provider: the data
entry, the MCP proxy.

**(verified)** in the gate against the real image: after `disable-user` the refresh token the
account held is refused (`invalid_grant`), the browser that was signed in gets no code without
signing in again, and the right password yields no code; `add-user` with `resetPassword` then
repairs the address's verified mark, leaves the account disabled, and the password it was reset to
yields no code either; after `enable-user` that password signs in with the same groups, and the
refresh token of the ended session stays dead. An ID token issued before the account was disabled still
verifies until it expires.

## 8a. Applying for an account

A person without an account applies on **the realm's own registration page**. Opening the
Launchpad console without a session leads to the realm's sign-in page, and its "申请账户" link
(Keycloak's own, shown while the realm allows registration) opens the registration page in the
same sign-in request. Where the console shows its own sign-in page first (after a sign-out, a
refused sign-in), its "申请账户" button sends the browser there with an ordinary authorization
request plus `prompt=create`. The page is Keycloak's; the console never sees what is typed on
it.

| Item | Value |
|---|---|
| The form | login name, password, password again, e-mail — four fields **(verified)**. The login name's rule is shown under the field; the e-mail field is a **contact address** (user-profile attribute `contactEmail`: an address by form, at most 254 characters, required of the applicant, never unique and never verified) |
| What a submission creates | an account with that login name and password, enabled, **without `email`, without the `approved` role, in no group**, carrying the contact address **(verified, also for a submission that carries `email`, a role or a group: they are ignored)**. These four together are what an application *is* (below, "What an application is") |
| What the applicant sees | a notice of the provider — "申请已提交。管理员批准之后，请回到控制台…" — with a link back to the console (the login client's `baseUrl`, the one URL of its own the console's client has). No redirect, no code, no session: asking again in the same browser yields the sign-in page **(verified)** |
| Until it is approved | the right password yields no code for `coa-mcp-cli`, `launchpad-web` or the account pages, and no token by the password grant; the page says that the account waits for approval **(verified)**. No token means nothing to present to the entry, the API, the MCP endpoint or the console |
| Approving | `approve-application` (below): the account gets the address `<login name>@platform.invalid`, marked verified, joins the groups asked for, and is given the `approved` role — the role last, so until the last step it still cannot sign in. An approval that stops after the first step leaves an account that has an address and no role: no longer an application, reported as `unclassified`, and given its role by the next run of the initializer or by an operator's `add-user`. From then on it signs in with the password the applicant chose **(verified: `preferred_username`, the made-up `email`, `email_verified`, the group)** |
| Rejecting | `reject-application`: the account is deleted. The login name is free again; nothing remembers the rejection (to keep a name from being applied for, add it to the reserved names) |
| Not decided | it waits. Nothing deletes an application for its age and nothing limits how many wait: only an administrator's approval or rejection ends one ("How many may wait", below) |

**Why the address is made up.** COA grants access by e-mail, and a grant may exist before the
account does. An address the applicant typed is not theirs until somebody checked, and the
person who approves in the console is not necessarily somebody who may vouch for a mailbox in
COA. So approving vouches for the *person*, not for an address: the account's principal in COA
is `<login name>@platform.invalid`, exactly as for an account an operator opens without a
mailbox, and what it may read is what its groups are granted. Giving the account a real
address stays an operator's `add-user … "email"`. A side effect: the form cannot be used to
find out which addresses have an account — it never compares one.

### What an application is

The `approved` role being absent says only that an account cannot sign in. It is also absent
between creating the role and handing it out on the run that installs the gate, after the role
was deleted and made again, and for an account that was opened without it. So an
application is told by what the account **carries**, all four at once
(`registration.not_an_application`, `registration.accounts_apart`):

| It has | Why this tells an application |
|---|---|
| no `approved` role | it cannot sign in |
| no `email`, and `emailVerified` false | the realm's profile lets only an administrator write `email` **(verified: a submission that carries one creates the account without it)**; every account an operator opens and every approved account has one |
| the contact address (`contactEmail`) | the registration page requires it; no operator action writes it |
| no group | only an operator or an approval puts an account in one |

The applicant cannot change any of the four before the account is approved: that takes signing
in. Putting them on somebody else's account takes the Admin API, which can delete the account
outright. An account without the role that is **not** an application — it has an address, it
is in a group, it has no contact address — is reported as **`unclassified`** with the reason
(by `list-applications`, by the scheduled check's log, by the initializer's answer) and is never
listed as an application, approved or rejected. An operator decides: `add-user` gives
an account that has an address its role back; `delete-user` removes one.

**What a listing reads.** Applications are not limited in number, so nothing reads them all.
The realm pages and counts them itself: a listing asks for the accounts shaped like one
(`emailVerified=false` and a contact address, `q=contactEmail:@` with `exact=false`; the
profile takes only an e-mail address there) one page at a time, by login name, and for how
many there are (`/users/count`). The accounts apart are read from what only an
administrator's path makes — every account with an address or with one marked verified, and
every member of a group — so what a listing and the scheduled check read follows the number
of accounts that may sign in and never the number of applications. An account with neither an
address nor a contact address is counted (`unclassifiedTotal`) and not named: naming it would
take reading every account. **(measured on the local provider with 10,000 applications: one
page of 50 in 0.15 s with 76 requests, the scheduled check in 0.07 s with 24; reading every account takes 7.8 s there, and the former whole list 10 s)**

**What holds a rejection back**, each on its own, so that one wrong reading cannot cost a real
account (`applications.py`; every row **verified** against the real provider except the first
administrator's, which is unit-tested):

| Rule | Applies to |
|---|---|
| Nothing is listed, approved or rejected while the realm's sign-in flow is not the one that asks for the role. Two cases, told apart by whether the realm carries a trace of the gate (the role, or one of its flows): **none, and the realm takes no registrations** — the initializer never ran here (`"not installed"`), nothing is touched and nothing is reported; **none, but the registration page is open** — a realm without the gate must not take registrations (whoever registers is signed in at once); it is a realm made by hand, or one from which every trace was removed by hand (the role deleted, both flows bound back to Keycloak's own, the gate's four flows deleted), which looks the same: the page is **closed** and it is reported, once (`"gate changed"`, `problem`: "the realm took registrations although nothing in it holds an unapproved account back") **(verified: all six changes made on the real provider)**; **a trace** — the gate was here and the realm is bound to another flow now, so every application can sign in (or the initializer is in the middle of its first run): the registration page is **closed**, the answer says `"gate changed"` with the `problem`, and the scheduled run logs `idp_applications_attention` **(verified: the realm bound back to Keycloak's own `browser` flow)** | list, approve, reject, check |
| Nothing is deleted while **nobody** holds the role: a realm with accounts always has somebody who does | reject |
| Never the first administrator (the function is given the login name, `IDP_ADMIN_USERNAME`) | reject |
| Never an account that ever finished signing in: a session the realm holds, or a `LOGIN` event it still keeps (a month). An application has neither | reject |

### What the pages look like

The realm's pages — sign-in, change password, the application form, the notices — wear the
Launchpad console's look:

| Piece | Where | Notes |
|---|---|---|
| Login theme `platform` | `idp/keycloak/themes/platform/login/`, copied into the image (`/opt/keycloak/themes/platform`) | **Style sheets and one page**: `theme.properties` names Keycloak's own `keycloak.v2` as the parent, adds `css/platform.css` after the parent's sheet and sets `darkMode=false`. The sign-in page is laid out like the console's own sign-in page: the product's introduction on the left (title, a sentence, four steps), the card on the right. For that the theme carries `login.ftl`, Keycloak's own file with one line added that includes `platform-hero.ftl`; `idp/tests/test_login_theme.py` checks the rest against the hash of Keycloak's file, so an image upgrade to another Keycloak version fails there until `login.ftl` is taken again. The introduction prints realm localization only (`registration.SIGN_IN_PAGE`, the console's own words, held to them by the same test), escaped like Keycloak's texts, and is left out while the realm does not have the words. Every other page, field and text stays Keycloak's (the texts this deployment rewords are realm localization, §8a), with no message file of ours. Changing the theme changes the image: the identity stack's task is replaced at the upgrade, and sign-in is unavailable for about 90 seconds |
| What the realm says | `loginTheme = platform`; `displayNameHtml` = three `span`s (product name, the small region tag, the realm's display name) that the sheet lays out where the console has its top bar | re-applied on every run of the initializer. The markup is a constant of `idp_init.py`, never input |
| The page's frame per language | the realm's texts `loginTitle` (the tab's title) and, in English, `loginTitleHtml` (the header): `idp_init.PAGE_FRAME`, written with the form's texts (`registration.ensure_messages`). Keycloak would print the realm's one display name into both, so an English page read "Sign in to 统一登录"; the English header is the same three `span`s with the console's English region tag | texts of the realm, not of the image: a change re-runs the initializer and the sign-in service keeps running |
| Values | the console's design variables, the same names (`--lp-*`), the two Open Sans files and the mark | `integration/tests/test_sign_in_pages_look.py` fails when one side changes and the other does not |
| Account theme `platform` | `idp/keycloak/themes/platform/account/`, in the same directory the image copies; `accountTheme = platform` in the realm | **One script, no template**: `theme.properties` names Keycloak's own `keycloak.v3` (a single-page application) as the parent and adds `js/no-mailbox.js` after Keycloak's script. The page keeps Keycloak's look. What the script does is below |
| Not themed | e-mail templates (no mail channel) | Keycloak's own look |

**At an image upgrade**: the sheet is written against the class names the parent theme
renders (PatternFly 5, `pf-v5-c-…`; the real structure is noted at the top of the sheet). A
parent that renames them leaves the pages working and looking like Keycloak's again. The gate
checks that the sign-in page links the sheet and that its files are served through the entry's
`/idp/resources/` forwarding (group `theme`); whether it still *looks* right is a look at the
pages. A realm that names a theme the image does not carry is shown the default pages, without
an error: `idp/tests/test_login_theme.py` holds the name and the image together.

**Deploying it replaces the Keycloak task** (the image changed), unlike the initializer's and
the entry's changes: one task, the old one stops before the new one starts (§5).

### The gate: the `approved` role and two flows

| What | Detail |
|---|---|
| Realm role `approved` | held by every account that may sign in. Given by `add-user` and the initializer when they **create** an account (after its password is set), and by `approve-application`; never a default, never through a group — every run takes it out of the realm's default role and off every group, and removes default groups |
| Browser flow `platform-browser` | built from Keycloak's own authenticators through the Admin API: recognise the person as the built-in flow does (session cookie, or password and then a one-time code if the account has one), **then**, at the top level, "condition: user does not have role `approved`" → "deny access" with the notice. After both ways of being recognised: an account that loses the role is refused at its next authorization request although its session cookie is good **(verified)** |
| A second step that reads no role | after it, also at the top level: "condition: the user's `email` does not match `.+`" → "deny access". **Why:** Keycloak's role condition matches nobody when the role it names does not exist — with `approved` deleted the step above lets every application sign in **(verified)**. An application has no address, so this step still refuses it **(verified with the role deleted, and with the first step switched off: no code)**; every account that may sign in has one. Measured on 26.8: with no address to compare, the step ends the sign-in in the provider's generic error page, not in the notice — it is only reached when the first step did not refuse |
| A gate that is not intact | `registration.gate_problem`: the role exists and both bound flows have exactly their steps. Checked every time the registration page is opened or closed — by the initializer, by every action of the applications function, by its schedule every 15 minutes. Not intact: the page is closed (`registration.reason = "gate changed"`, with `problem`), no application is approved, and the scheduled run logs `idp_applications_attention` **(verified)**. The same when the realm is bound to a flow that is not the gate's at all — Keycloak's own `browser`, say — although the gate was installed: found, page closed, reported, and nothing listed or deleted meanwhile **(verified)**. The next run of the initializer puts it back |
| Outside the realm | for a token issued although both steps are gone (the realm bound to another flow by hand): the entry refuses a token without an `email` — or one that says `email_verified: false` — on the MCP path as on the console's, and the MCP runtime refuses one under IAM inbound; the API authorizer and the console refuse it too. The question service is reached through those only. **What is left:** a service that verifies tokens of this realm some other way would have to ask for the address itself |
| Registration flow `platform-registration` | the form (profile, password), then "deny access" with the notice: registering signs nobody in |
| The accounts that existed | every account whose address is marked verified — something only an administrator path writes — is given the role, **before** the flow that asks for it is bound **(verified)**. `accountsApproved` counts them |
| A mark that went missing | the same on **every** run: an account with a verified address and no role is given the role, and the answer names it (`accountsRepaired`) — the role was deleted and made again, the account was opened without it, an approval stopped before its last step **(verified: role deleted, every account named and signing in again)**. A bare `emailVerified` without an address is not read as anything |
| Re-asserted on every run | the shape of both flows is compared step by step with what it must be. A flow somebody changed is not repaired in place (a bound flow cannot be deleted): the run builds the other of two names (`…-b`), binds it and deletes the changed one **(verified)**. A realm bound to a built-in flow again has registration closed first |
| "Complete your profile" | the required action `VERIFY_PROFILE` is switched off: the contact address is required of an applicant, and with that step on every account an operator opened would be stopped at its next sign-in and asked for one **(verified: such an account signs in)** |

**Registration needs one deprecated option — check it at every image upgrade.** With
"verify e-mail" on, Keycloak 26.8 shows **no password fields** on the registration form (the
password is meant to be set once the address is verified, which never happens here) and the
account is created without one. The password step of the registration flow therefore carries
`always_set_password_on_register_form = true`, which Keycloak's own description calls
deprecated ("might be removed in the future"). The gate checks that the form has both password
fields and that an approved applicant signs in with the password typed there, and
`approve-application` refuses an application without a password, so an image in which the
option is gone fails the gate and produces applications that cannot be approved — not accounts
without a password. **If it is removed:** switch `verifyEmail` off in `realm_settings` (the
form then takes the password natively). What that gives up is the second line for an account
with an unverified address created some other way; an application is unaffected, because it
has no address to verify and is held by the role. The cleaner replacement would be to have
the verifiers refuse a token whose `email_verified` is not true (§9, row 14).

### Who may submit the form, how often, under which name

The entry screens every submission before it forwards it (`entry.md`, "The registration
form"): at most 10 from one source address per hour, whatever they contain, and at most 60
**forwarded to the provider** from all sources per hour (429 beyond). A submission the entry
refuses for its content counts against its own source only, so one source's junk takes
nothing from the others and one source can use at most its own 10 of the 60. Where the entry
sees a single source address for everybody (a load balancer that does not keep the client's
address; **not verified on AWS which it is**), the 10 are for all applicants together: raise
`ENTRY_REGISTRATION_PER_ADDRESS` for a training session. The
login name must match the rule of every account's login name and not be reserved (`admin`,
`local-admin`, `enduser-smoke`, `root`, … and `service-account-…`) or **contain** `admin`,
`root`, `support`, `security`, `sysop`, `helpdesk`, `official` or `launchpad` (`admin2`,
`it-support`: they read as an authority to the administrator who decides; somebody whose
own name contains one is opened an account by an operator). One list, held by the
entry and by `idp/init/registration.py`, kept equal by a test, which also keeps the form
from answering "taken" for somebody's address. The form's address is brought to one
spelling before it is recognised (decoded, slashes not repeated or trailing, lower case). The provider's answer for a name that is
taken, and the entry's for a reserved one, are one sentence. The realm's password rule is
"at least twelve characters and not the login name".

**What the form shows before it is submitted.** Keycloak's own form switches the
browser's validation off (`novalidate`), so the page cannot stop a submission, and the entry
answers a login name outside the rule on a page of its own. The form therefore says it while
the person is still on it: the login-name field carries the rule as its `pattern` and its
longest length (`inputTypePattern`, `inputTypeMaxlength` on the realm's user profile, from
`registration.LOGIN_NAME_HTML_PATTERN`), and the theme turns the field and the rule beneath
it red once the field is left with a name outside it; the label of the password field says
"at least 12 characters, not the login name" (the theme, kept equal to the realm's policy by
`idp/tests/test_login_theme.py`), and Keycloak's own check shows the length rule under the
field as soon as it is left. The entry's two refusal pages have a "back" button — the
browser's own back, so what was typed is still in the form: one constant script, admitted by
its hash in the page's policy like the style block — and the page for "too often" says for
how long, in minutes, as its `Retry-After` does.

**What a refused sign-in says.** A rejected application is deleted, so its login name
reads "wrong name or password" like any name nobody has. The sentence for that
(`invalidUserMessage`, and the two lock-out messages Keycloak words the same on purpose —
kept one text, `registration.SIGN_IN_REFUSED`) adds what may have become of an
application and whom to ask. Everybody who mistypes reads it, so it says nothing about any
one login name. The built-in texts that say "user name" say "login name" (realm
localization, both languages).

**How many may wait, and for how long.** As many as apply, until an administrator decides
each: that an administrator has to approve is the only rule. Nothing closes the page by a
number and nothing deletes an application for its age. The page is open when the gate is
intact, the deployment has a console (`launchpad_origin`; without one nobody could approve)
and no operator closed it; the rule is applied by the initializer at the end of a run, by
every action of the applications function, and by the scheduled check every 15 minutes.
While it is closed the provider's metadata no longer lists `prompt=create`, which is how the
console knows not to offer the page **(verified)**. An operator closes the page with
`{"action": "set-applications", "open": false}` on the administration function and opens it
with `true`; neither a deployment nor the schedule opens a page an operator closed.
**The trade:** the entry is reachable from the Internet and the form has no challenge and
no mail to confirm, so what bounds applications is the entry's two windows (above: 10 an
hour from one source, 60 an hour from all) and nothing else: somebody who keeps applying
adds up to 1,440 a day to the list, accounts that cannot sign in and hold nothing. An
administrator works the list off — a page of them can be rejected in one call
(`reject-applications`) — or an operator closes the page. A listing is one page whatever the
number (above, "What a listing reads"; §9, row 16).

### The applications function

`<prefix>-<env>-idp-applications` (stack output `ApplicationsFunctionName`) is the second
function an application of the environment — the Launchpad console's host — is allowed to
invoke, next to the read-only one. It takes six actions and refuses an unknown key. **The
four that list and decide act on an application only** ("What an application is", above);
`delete-approved-account` deletes an account an approval let in, and nothing wider;
`check-applications` changes no account:

| Action | What it does |
|---|---|
| `{"action": "list-applications", "first": 0, "max": 50, "search": …}` | `{"applications": [{"id", "username", "contactEmail", "email", "appliedAt", "source", "problem"}], "total", "unclassified": [{"id", "username", "why"}], "unclassifiedTotal", "groups", "registration": {"open", "reason"}}` — one page of the applications, by login name (`first` from 0, `max` 1 to 100, default 50; `search` keeps the login names that contain it: at most 32 letters, digits, `.`, `_`, `-`), `total` how many it keeps in all, and apart from them the accounts that cannot sign in and are not applications (`unclassifiedTotal` counts them, those without a name included). `email` is the address the account gets if approved; `source` the address the entry saw when the form was submitted (the account's `REGISTER` event, kept a month; null afterwards); `problem` why this one can only be rejected (a login name outside the rule or reserved); `groups` what an approval may add. With `{"id": …}` instead of the page keys: that application alone, or none (`{"applications", "groups", "registration"}`), which is what the console reads before an approval. The log line says how many, not who |
| `{"action": "approve-application", "id", "username", "groups": […], "by"}` | as above. `id` and `username` must name the same account; `groups` only from `applicationGroups`; refused for a login name with a `problem`, a disabled account, and an application without a password. `by` is who decided, for the log. Before the applicant gets the address, whatever the data service still has granted to it is taken back ("An account's grants in the data service", below); the answer carries `grantsRevoked`. `"grants": "revoke"` may be sent and changes nothing |
| `{"action": "reject-application", "id", "username", "by"}` | deletes the account, unless something holds the delete back. An account that is gone is `found: false`, not an error |
| `{"action": "reject-applications", "applications": [{"id", "username"}, …], "by"}` | 1 to 100 rejections in one call, each read and checked as `reject-application` checks one: `{"rejected": [{"id", "username"}], "notFound": […], "refused": [{"id", "username", "why"}], "by", "registration"}`. One that is not an application or that something holds back is left as it is and named in `refused`; the others go. A malformed list, a realm whose gate is not intact, and a realm where nobody holds the role refuse the whole call with nothing deleted **(measured on the local provider: 100 in 1.4 s, about six requests each)** |
| `{"action": "delete-approved-account", "id", "username", "by"}` | the reverse of an approval: deletes an account that came in through the application page and was approved, as the approval left it — it still carries the page's contact address, holds the role, has the made-up address an approval gives (`<login name>@platform.invalid`) and is in no group but the ones on `applicationGroups`. `{"id", "username", "found", "deleted", "by"}`; an account that is gone is `found: false`. Refused, with nothing changed, for every other account: one an operator opened, one an operator has since put into another group (`Admin`, `launchpad-admins`, any other) or given an address of its own, an application nobody approved (that is rejected), the first administrator, a client's service account. It may have signed in since — that is what an approved account does. What the console's "delete this account" calls. The data service's grants to the account go first (`grantsRevoked`); while the person is the only owner of a data domain nothing is deleted and the answer is `{"found": true, "deleted": false, "soleOwnerOf": [<namespace ids>]}`; for an account that is gone, what was left under its id — and under the address of its login name, unless another account holds that address now — is taken back all the same. `"grants": "revoke"` may be sent and changes nothing |
| `{"action": "check-applications"}` | what the schedule sends: applies the rule that opens the page — closing it when the gate is not intact — and counts the accounts that cannot sign in and are not applications: `{"unclassified": <n>, "registration": {"open", "reason"}}` (`reason`: null, `"no console"`, `"closed by an operator"`, `"gate changed"` with `problem`, `"not installed"`). It changes no account and deletes none, however long an application has waited, and reads no application (above, "What a listing reads"). A gate that is not intact and accounts that are neither are logged as `idp_applications_attention` |

For an account that is not an application — it holds the role, or it is `unclassified` —
`approve-` and `reject-application` (and `reject-applications`, for that entry) are refused; a
client's service account is refused as well **(verified for an approved account, and for
every account after the role was deleted)**. The function
cannot create an account, set or read a password, disable anybody, add a group that is
not on the list — `Admin` and `launchpad-admins` cannot be put on it — or delete an account
that an approval did not let in, or that an operator changed since: what the console let in,
the console may take out, and everything else stays the administration function's. **Limit**, as for the
read-only function: it holds the bootstrap credential, because every one of these goes
through the admin API; what is narrowed is what a caller can make it do. The administration
function takes the same five actions (for an operator without the console).

### An account's grants in the data service

COA grants a person access by the address their token carries (`User::<address>`; a grant
to the account's id, `User::<sub>`, is honoured too). The address of an account without a
mailbox is made from its login name, a deleted account's login name can be applied for
again, and an operator can give an account another address. A grant that outlives the
account it was made for is then held by whoever gets the address next: an account is deleted
in the console, somebody else applies under the same login name and is approved with nothing
ticked, and would hold the first person's `namespace-creator` from the first sign-in.

So the functions that end an account or give out an address have the data service
take the grants back in the same step (`idp/init/grants.py`):

| Where | What is taken back, before anything else changes |
|---|---|
| `delete-approved-account`, `delete-user` | every grant to the account's address and to its id. **Refused while the person is the only owner of a data domain** — the answer (`soleOwnerOf`), or for `delete-user` the refusal, names the domains: give each another owner, or delete it, first. Another `namespace-owner` grant counts only when it names somebody: a person who has an account in the realm (by address or id), or a group that has a member other than the account that is leaving. One left to an address nobody holds, or to an empty group, keeps nothing |
| the same two actions, for an account that is not there | what is still granted to the name asked for, as long as no account holds it (`delete-user` with an address nobody holds is how an operator clears what `list-ownerless-grants` lists) |
| `approve-application` | whatever is granted to the address the applicant is about to get: nobody holds it at that moment, so it was left behind (or granted ahead of time to nobody) |
| `add-user` | for a new account, whatever is granted to its address; for an existing account that is given **another** address, every grant to the address it leaves (refused while it alone owns a data domain under it) and whatever is granted to the new one. An account that keeps its address is not asked about. A person's grants do not move with a change of address: grant again under the new one |

Always the grants first and the account after: a step that fails leaves an account without
grants, which asking again finishes — never grants without an account. A group's grants
are the group's and are never touched; so are the grants of anybody the action does not
name.

**How.** The functions invoke a function of the data service that does this and nothing
else (`<prefix>-<env>-account-grants`, in the namespace stack, named in `IDP_GRANTS_FUNCTION`) with
`{"action": "revoke-principal-grants", "principals": [<address or id>, …], "soleOwner":
"refuse" | "allow", "by"}` (`coa_control_plane.grants.account_grants`), after
`{"action": "list-other-owners", "principals"}` where an account is ending — who else owns
what the account owns, which they check against the realm. It removes each
grant through the handlers of the grants API's own two `DELETE` routes, so the authorizer's
version counter moves as for any revocation. The identity stack's functions hold no table
and no key of the data service: `lambda:InvokeFunction` on that one function is all
(`infra/lib/utils/account-grants.ts`) — not on the grants API's function, which refuses a
direct invocation and stays that way. The account-grants function is on no route of the
API and answers nothing to an event that came through one, and nobody's token is involved:
the administrator who deletes or approves needs no role in the data service.

**A connection that sat idle.** The functions' execution environments stay warm for hours
(the console lists applications through one of them) and ask about grants once in a long
while, so the connection they keep to the account-grants function is usually one the other
side closed long ago; the first request over it fails before it leaves. A request the
connection could not carry (`ConnectionClosedError`, or no connection could be made) is sent
once more, and no other failure is: not a read that timed out, not a refusal. Asking twice
is safe whether or not the first request arrived — two of the three requests only read, and
taking the same principals' grants back again finds nothing left; the count in the answer is
then the second request's. Two attempts that both fail are a failure like any other.

**Where nothing is asked.** A deployment that names no such function (the identity stack
always names one): the action goes on and its answer carries no `grantsRevoked`. Every
failure — the function cannot be reached, it reports an error, its answer cannot be read,
**or it does not exist** — raises `GrantsUnavailable`, and nothing is deleted, approved or
changed. The last one is a deployment whose identity stack is there and whose namespace
stack, which brings the function, is not yet: until the namespace stack is deployed,
`delete-approved-account`, `delete-user`, `approve-application` and an `add-user` that
changes who holds an address are refused. The error is the function's own type,
`GrantsUnavailable` (what a caller of the function reads as `errorType`): the console tells it
from the provider being down by that name, and says to the administrator that the data
service could not be asked.

**Grants nobody holds, and what this does not see.** `{"action":
"list-ownerless-grants"}` (the administration function only; reads only) lists the grants
to people who have no account in the realm: `{"asked", "ownerless": [{"principal",
"grants": [{"namespaceId"?, "role", "grantedBy", "grantedAt", "restricted"}]}], "held",
"truncated"}`. Such a grant is from an account deleted in the provider's own admin console,
or was made ahead of time for somebody who has no account yet — nothing can tell the two
apart. Until somebody takes it back it waits for the address; an account
that gets the address through `approve-application` or `add-user` does not receive it. An
account made, or given an address, in the provider's own admin console is not seen by any
of this: do not open accounts there.

**Not done** (the change that removes the cause): a grant still names a person by
an address that can change hands. Binding a grant to the provider's account id — written
with the grant, compared by every reader of grants — would make a grant end with its account
by construction; it changes the authorizer and three other readers.

**An account nobody approved that is not an application** — created by hand, by an
`add-user` that failed between creating the account and giving it the role, by an approval
that stopped half-way — is `unclassified`: named, with why, and left alone. It cannot sign
in. `add-user` under its login name gives it the role back when it has an address (its
password is kept); otherwise `delete-user` and `add-user` again.

### Login clients (applications that sign users in through the realm)

What a login client is, and the one the deployment declares for the Launchpad console: §2a. Any
further one is created by an operator:

```bash
aws lambda invoke --function-name <prefix>-<env>-idp-init --cli-binary-format raw-in-base64-out \
  --payload '{"action":"ensure-login-client","clientId":"reports-web",
              "redirectUris":["https://198.51.100.20:8443/callback"],
              "postLogoutRedirectUris":["https://198.51.100.20:8443/"],
              "audience":"reports-api","accessTokenLifespanSeconds":900,"groups":false}' /dev/stdout
# -> {"clientId": "reports-web", "created": true, "issuer": "<ORIGIN>/idp/realms/platform",
#     "redirectUris": [...], "postLogoutRedirectUris": [...], "audience": "reports-api",
#     "accessTokenLifespanSeconds": 900, "groups": false,
#     "credentialsSecretName": "<prefix>-<env>-idp/login/reports-web"}
```

| Action | What it does |
|---|---|
| `ensure-login-client` | Creates the client, or brings an existing login client to **exactly** these settings: redirect URIs and post-logout URIs are replaced, an audience or the groups claim that is no longer named is removed. Only `clientId` and `redirectUris` are required; `audience` defaults to none, `accessTokenLifespanSeconds` to 900, `groups` to false. The client secret is generated by Keycloak on creation and never changed here. Stores the credentials document (§2a) and returns the secret's **name**. An unknown setting, a reserved client id or audience, or a URI that is not exact https is refused before anything is changed |
| `rotate-login-client` | `{"clientId": …}`: new client secret, stored under the same name with the client's current settings. The previous secret stops working at once: the application must read the new one before its next code exchange or refresh |
| `delete-login-client` | `{"clientId": …}`: deletes the client and the secret. Users signed in through it keep their SSO session; the application can no longer exchange codes or refresh |

A client the deployment declares (`launchpad-web`) is refused by `ensure-login-client` and
`delete-login-client`: it is changed by deploying. A client an operator added is not re-applied by
`initialize`; the initializer only makes sure, on every run, that no password grant, implicit flow or
service account is on for it. Variable: `IDP_LOGIN_SECRET_PREFIX` (`<prefix>-<env>-idp/login/`); IAM
added to the initializer: create, put and delete secrets under that prefix.

### Service identities (unattended callers of a service MCP runtime)

A service identity is a second kind of client in the realm: confidential, client credentials only. It is the
credential of the channel of a service MCP runtime, and it reads no data: every tool call there carries the
token of the user it is made for (`mcp-service-identity.md`). Nothing of
this exists until the first action is run; the public client `coa-mcp-cli` is not changed by any of them.
The deploy tool runs it for the identity named by `LPCOA_IDENTITY_NAME` (`lpcoa-deploy up`, step `service-identity`).
The local gate reads such a token from the provider's image (`idp/scripts/verify_oidc.py`, the `svc` checks): it
carries the service audience and names the client in `azp`, with no host, address, e-mail or groups.

```bash
aws lambda invoke --function-name <prefix>-<env>-idp-init --cli-binary-format raw-in-base64-out \
  --payload '{"action":"add-service-identity","name":"launchpad"}' /dev/stdout
# -> {"name": "launchpad", "created": true, "clientId": "coa-mcp-service-launchpad",
#     "principal": "<sub>", "audience": "coa-mcp-service",
#     "credentialsSecretName": "<prefix>-<env>-idp/service/launchpad"}
```

| Action (`{"action": …, "name": …}`) | What it does |
|---|---|
| `add-service-identity` | Creates client `coa-mcp-service-<name>`, **disabled**: service account on, every browser and password flow off, no redirect URI, access tokens 300 s, an audience mapper for `coa-mcp-service`, default scope `basic` only, no optional scope, no groups mapper. Stores `{clientId, clientSecret, tokenEndpoint, audience}` in Secrets Manager and returns the secret's **name** and the principal. Run again: settings re-applied; the secret, the principal and a disabled state are kept |
| `rotate-service-identity` | New client secret, stored under the same name. The previous secret stops working at once |
| `enable-service-identity` | The last step of going live. Refused unless `scripts/cn_service_runtime_policy.py verify` has recorded, in the principal's control item, the runtime that is deployed now and the caller role that is configured now. Then enables the client, **then** marks the control item enabled. Until this has run the service runtime refuses every tool call |
| `disable-service-identity` | Marks the control item disabled, **then** disables the client |
| `delete-service-identity` | Leaves it disabled, deletes the client (and its service account) and the secret |
| `set-service-identity-limits` | `{"callsPerMinute": n, "callsPerDay": n}` (`null` = configured default) into the control item; read by the runtime at its next tool call |
| `set-service-identity-namespaces` | `{"namespaces": [...], "expected": [...], "by": "<who asks>"}`: the namespaces the service runtime serves (its pin) into the control item, **on the condition that the pin is still `expected`** (`[]` = none); otherwise nothing is written and the answer says what the pin is. `[]` as `namespaces` takes the pin away, and the runtime then refuses every tool call. Read by the runtime at its next tool call. Enables nothing; opens a namespace only to users whom its owner has granted a role. Logged as `idp_set-service-identity-namespaces` with `previous`, `namespaces`, `by` (as stated by the invoker) and `at`; a refused attempt is logged too, before the function raises, as `idp_set-service-identity-namespaces_refused` with what was sent and the reason (`mcp-service-identity.md` §2b) |

`name`: 2–16 characters, a lower-case letter then `a-z0-9` (it becomes part of an AgentCore runtime name).
The client secret is read from Keycloak and written to Secrets Manager inside the function; it is in no
response and no log line (tested). The principal is the `sub` to configure as `mcp_service_identities[].principal`.
No grant is made to it. Variables: `IDP_SERVICE_SECRET_PREFIX` (`<prefix>-<env>-idp/service/`),
`IDP_SERVICE_RATE_TABLE` (`<prefix>-<env>-mcp-service-calls`), `IDP_SERVICE_RUNTIME_PARAMETER_PREFIX`
(`<ssm prefix>/mcp/service/`). IAM added to the initializer: create, put and delete secrets under that prefix;
`dynamodb:GetItem` and `UpdateItem` on that table for partition keys `SERVICE#*`; `ssm:GetParameter` under that
parameter prefix.

The service audience is accepted by the serve runtime only, and only in a deployment with a service identity
configured. The entry, the REST authorizer and the existing MCP runtime keep their audience lists, so a service
token is refused at each of them.

## 9. Production hardening before real use

Accepted for a test environment; each is a known limitation, with what to change:

| # | As built | Before real use |
|---|---|---|
| 1 | ID token 60 min; SSO session 24 h idle / 30 d max; refresh tokens not rotated | decide lifetimes per client; enable rotation |
| 2 | First administrator's initial password is temporary; the secret that held it stays, with a value that no longer works | delete the secret after the first sign-in, or keep it for `resetAdminPassword` |
| 3 | Database and secrets use `RemovalPolicy.DESTROY`; single-AZ `db.t4g.micro`; one task (sign-in is down during a redeploy) | `removalPolicy: RETAIN` or `SNAPSHOT`, Multi-AZ, two tasks with a clustered cache |
| 4 | Plain HTTP between the entry and the identity provider, and for the internal JWKS fetch; protected by security groups only | TLS on the identity provider with a certificate the callers trust |
| 5 | Admin console unreachable; users managed only through the initializer Lambda (`add-user`, `delete-user`, `disable-user`, `enable-user`, `get-user`, `remove-from-group`; no listing) | an operator path to the admin console (private access), or more Lambda actions |
| 6 | The bootstrap admin service account (full rights in the `master` realm) is kept for day-2 operations | replace it with a least-privilege service account in the realm itself |
| 7 | No mail server: no self-service password reset, no e-mail verification; no MFA; password policy is length ≥ 12 only | configure SMTP, required actions, OTP or passkeys, a fuller policy |
| 8 | Self-signed certificate on an IP address | a DNS name with a publicly trusted certificate; the issuer changes with it |
| 9 | Logout shows a confirmation page (the web app sends no `id_token_hint`) | the web app can send the hint |
| 10 | Keycloak image pinned to 26.8.2; only the newest minor receives fixes | a patching routine |
| 11 | `coa_common/auth/testing.py` (a test helper) ships in the wheel | harmless; move it if the wheel must be minimal |
| 12 | `KC_DB_URL_PROPERTIES=?sslmode=require` encrypts the database connection but does not verify the server certificate | `sslmode=verify-full` with the RDS CA bundle in the image |
| 13 | The `master` realm keeps the bootstrap service account; its other clients are disabled and brute-force protection is on, so a human admin recovered with `kc.sh bootstrap-admin` must re-enable a client first | accept, or define an operator procedure |
| 14 | "No token for an unverified e-mail" is enforced by the identity provider alone (§2), except that the entry and the MCP runtime (IAM inbound) refuse a token without an address or with `email_verified: false` (§8a). `coa_common.auth` takes `email` as the principal without looking at `email_verified` | have the verifiers refuse a token whose `email_verified` is not `true`, so the rule also holds if the realm setting is ever changed by hand. It must come before a mail server or self-registration is switched on |
| 16 | Applying for an account has no challenge to solve and no mail to confirm: what bounds it is the entry's two windows (§8a: 60 an hour from all sources) and nothing else. Nothing limits how many applications wait and none is deleted for its age, so the list can grow without bound, by up to 1,440 a day; an administrator works it off — the console rejects a page of them at once — or an operator closes the page (`set-applications`). A listing is one page and the realm counts the rest, so the time it takes does not grow with the list; an approval or a rejection reads the account it names **(measured on the local provider, a workstation next to it, with 10,000 applications, median of 5 runs: a page of 50 in 0.15 s, the console's path of an approval 0.08 s and of a rejection 0.06 s, 100 rejections in one call 1.4 s, the scheduled check 0.07 s, where the whole list took 10 s and the check 12 s; not measured on AWS)**. Clearing 10,000 is still 200 pages of 50, one confirmation each. Every refusal of an application's sign-in counts as a failed sign-in of that account, so an applicant who keeps trying can be locked for up to 15 minutes after approval; two attempts within a second trip Keycloak's "quick login" lock for a minute **(measured in the gate)** | a challenge on the form, or mail verification, once the deployment has either |
| 17 | The registration form's password fields depend on a deprecated option of Keycloak (§8a) | see §8a; check at every image upgrade |
| 15 | The logout notice to the Launchpad console is best effort, as in Keycloak: it is sent once when the session ends, and a console that is unreachable at that moment is not told later. Its own session then lasts until it next needs a token | accept; the console's session lifetime bounds it |

Local, for development and for re-running the gate: `idp/scripts/run_local.sh` (see `idp/README.md`).
