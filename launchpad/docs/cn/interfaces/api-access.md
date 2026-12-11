# Interface: a person's access credential for `/v1`

- A program calls an Agent *as the person who runs it*; the person
  gets the credential by confirming in the console (the sign-in pops up, the person signs in, the
  program gets the credential); it lasts **7 days**, ends after **3 days** without a call
  (configurable), and the console session stays at 8 hours.
- Code: `backend/app/services/api_access.py`, `routers/api_access.py`, `routers/public_api.py`,
  `services/coa_delegation.py` (`credential=`), `services/users.forget_kept`,
  `services/token_revocation.py`; console `frontend/src/v2/pages/ApiAccess.tsx`; helper
  `samples/api-client/lpapi.py`. The provider's side: `coa/idp/init/idp_init.py`
  (`LAUNCHPAD_SESSION_MAX_S`), `coa/docs/cn/interfaces/idp.md` §2a.

## 1. What it is

An **access credential** is an opaque random string, `lpat_` followed by 256 random bits, that a
program sends as `Authorization: Bearer lpat_…`. The ledger keeps its SHA-256 only
(`api_credentials.token_hash`); the string exists once, in the answer that hands it over.

It stands for **one console account in one environment**. A `/v1` call that carries it is that
person's call:

| | With a credential |
|---|---|
| Agents listed / callable | the ones that person sees in that environment (workspace isolation included) |
| Chat session | theirs (`created_by`), marked `source: public_api` |
| Policy principal | `Launchpad::User` — the same principal as their console session; a `forbid` naming the user applies on both entrances |
| An Agent's call to COA | carries **their own** 15-minute token, traded for the credential's own kept sign-in; `coa/caller-ref.entry` is `api` |
| A turn longer than 15 minutes | renewed from the same credential (`services/turn_credentials.py`) |
| `as_user` tools that need a consent page | `409 identity.as_user_requires_console`: there is no page behind a `/v1` call |

It is good on `/v1` and nowhere else: the console's `/api` never reads it, so a credential cannot
list, make or delete credentials, and is not a console session.

The built-in administrator cannot hold one (`409 api_access.no_identity`): it is nobody at the
identity provider, and a credential is a person's.

## 2. How long it lasts

A credential works until the first of the following; each is checked **on every use**, and the
row of a credential that stopped working is **deleted** where it is found (never disabled and
kept — nothing can bring one back). The pass every five minutes
(`token_revocation.Sweep`) deletes the ones nobody uses any more.

| What | When | Setting |
|---|---|---|
| Its lifetime | 7 days after it was confirmed — the console's rule, checked on every use; nothing at the provider stands in for it (§8) | `api_access_ttl_seconds` (60 … 7 days) |
| The account's own end | `users.expires_at`, when earlier | — |
| Idle | 3 days after the last `/v1` call (after it was confirmed, if never used) | `api_access_idle_seconds` |
| The person signs out of the console | at once: sign-out ends every session of the account | — |
| The provider reports the session ended (back-channel logout), e.g. `disable-user` | at once | — |
| An administrator disables or deletes the account; the directory check finds the person may not sign in | at once | — |
| The account is taken out of the provider's administrators' group (an administrator the group made, `users-and-ownership.md` §9.8) | when the console learns it — the account's next sign-in, its next confirmation of a credential, **the next trade of a credential's refresh token** (a turn that needs the person's token, or the keep-alive: every answer carries an ID token that restates the person's groups, `api_access.renewed`), or the directory check (at most `oidc_directory_check_seconds`, 15 minutes): the account is a member again and every session and credential of it ends. Until then a credential acts with the administrator's role, as a console session does | — |
| The account is an administrator the group made and the provider has not said so again — by a token that lists the group or by the directory — for as long as a console session may last | at the next use: that account's credentials end (`role_unconfirmed`; the account is not demoted — nothing says it left the group — and pairing again asks the provider). With the bundled provider the word comes with every renewal and every directory check; with a provider that has neither, it is eight hours after the person last signed in or confirmed (`users-and-ownership.md` §9.8) | `auth_session_ttl_seconds` |
| The environment grant is withdrawn (members) | at the next use | — |
| The provider refuses the credential's refresh token (the person's session there ended; or that one token ran out there — §8, the thirty-day point) | at the next turn that needs it, or the next keep-alive: that credential only | — |
| Its owner — or an administrator — revokes it; its owner revokes all | at once | — |
| A program gives it back (`POST /v1/auth/logout`) | at once | — |

**Not** an end: closing the browser, or the console session's eight hours running out. That is
the point of the credential.

The console session has its own rules: 8 hours, absolute (`auth_session_ttl_seconds`), `max_age`
re-authentication, the kept refresh token forgotten when it lapses.

## 3. Getting one

Nobody gets a credential on the strength of a console session alone. Every credential is
**confirmed by a person who enters their password at the identity provider at that moment**:

1. something asks — a program (`POST /v1/auth/pairings`) or the console page;
2. a signed-in person confirms in the console — a `POST` with the session cookie, never a link;
3. the console answers `{redirect}`: the provider's authorization request with `prompt=login`
   and `max_age=0`. The browser goes there; the person enters the password again;
4. the provider returns to the console's one registered callback
   (`/api/auth/oidc/callback`); a confirmation is told apart from a sign-in by its `state`
   (its own encrypted cookie, `launchpad_api_confirm`, ten minutes, single-use). The console
   session that asked must still be live and the same account; the code is exchanged; the ID
   token must be for **the account whose console session asked** (`sub`, issuer); and its
   authentication must be **the password entered for this request** (below);
5. the refresh token of *that* authentication is what the credential keeps. No console session
   is issued or changed by a confirmation.

**"For this request" is checked, not assumed.** `prompt=login` and `max_age=0` travel through
the browser. A script in the page, or the person at the keyboard, can drop them from the
address before following it; Keycloak then shows no password page and answers from the session
it already has. So:

- **A new authentication** (`oidc.require_new_authentication`). The ID token's `auth_time` must
  be *strictly later* than the latest authentication of the account the console has seen
  (`users.idp_auth_time`: every sign-in records its `auth_time`, every confirmation claims
  its own with one conditional `UPDATE`, so the same authentication cannot serve twice). Both
  numbers are the provider's clock: no allowance, not a second.
- **No older than the request.** When the provider issued the token (`iat`) the authentication
  was `iat − auth_time` old by its clock; the request is `now − started` old by the console's.
  An authentication older than the request it answers was not made for it. Two durations, each
  on one clock, so the two machines' clocks need not agree; the claims are whole seconds, which
  leaves about two seconds. This is what stands against an authentication the console never
  saw — the person signing in to another application of the provider just before. When
  Keycloak answers from its session, `iat` is the moment of issue, so `iat − auth_time` is
  the session's age.
- One comparison across the two clocks is the backstop: `auth_time` may not be more than five
  seconds before the request by the console's clock (`REAUTH_CLOCK_LEEWAY_S`).
- `auth_time` is whole seconds, so a confirmation in the very second of the person's last
  authentication is refused (`api_access.password_not_entered`; start again). A person
  entering a password is never that fast; a script is — the suites that drive the flow wait
  out the second.
- **The answer belongs to the one confirmation under way for that pairing.** The pairing row
  remembers the request it is waiting for (`api_pairings.confirm_hash`: a digest of what the
  browser's cookie holds — `state`, `nonce`, the pairing, the account, the environment, the
  moment). Pressing confirm again replaces it; an answer spends it. An answer to an earlier
  request, a second answer to the same one, or a cookie from another confirmation is
  `api_access.confirmation_replaced` — even with a password really entered for it.
- **The console's own scopes only**: a confirmation does not ask for the optional
  scope a sign-in adds for the data pages, and a refresh never yields a scope its sign-in
  lacked — so the token a credential keeps cannot be traded for one COA's entry accepts.
- **What the answer says about the provider's administrators' group is applied as at a
  sign-in** (`services/provider_roles.py`, `users-and-ownership.md` §9.8): the ID token of a
  confirmation is one the back end got and validated itself, like a sign-in's. An
  administrator the group made whose token no longer lists it is asked about in the
  directory: not in the group → the account is a member again, every session and credential
  of it ends and nothing is issued (`api_access.session_changed`); the directory says
  otherwise → the confirmation is refused, nothing changes (`auth.oidc_misconfigured`). A
  credential is never issued to an administrator the provider no longer names.

A provider whose adapter does not promise `auth_time` (`generic`) is believed without it (§8).

Refusals come back as `/v2/api-access?view=<pair|issued>&error=<code>`:
`api_access.session_changed`, `api_access.reauth_cancelled`, `api_access.other_account`,
`api_access.password_not_entered` (not a new authentication made for this request),
`api_access.confirmation_replaced`, `auth.oidc_invalid_token`, `pairing.expired`,
`api_access.too_many`, `workspace.not_found`, `auth.oidc_misconfigured`.

### 3.1 Pairing (a program asks)

RFC 8628 in shape; the provider's device grant stays off — the console implements the two legs.

```
program                              console                         person
POST /v1/auth/pairings ───────────▶  device_code (secret, 256 bit)
        ◀───────────────────────────  user_code  BCDF-GHJK (10 min)
show address + code, or open the browser at /v2/api-access?view=pair&code=…
POST /v1/auth/pairings/token ─────▶  202 pending                      looks the code up, sees what the
        (every `interval` seconds)                                    program says it is and when it asked;
                                                                      ticks, confirms ─▶ password at the provider
POST /v1/auth/pairings/token ─────▶  200 {access_token, …}  once
```

- **Bound to whoever started it**: only the holder of the device code collects. The user code,
  which the person sees, collects nothing.
- **Once**: the pairing row is deleted in the transaction that issues the credential; a second
  poll is `404 pairing.not_found`.
- **Whose credential**: the account that confirmed. The answer names it (`username`); a program
  that knows whom it works for checks (`lpapi --expect-user`) and gives the credential back
  otherwise.
- **Guessing**: a user code is 8 letters of a 20-letter alphabet (≈ 2.6 × 10¹⁰), valid 10
  minutes, and only signed-in accounts can look one up — 10 wrong codes per account per 10
  minutes, then `429` for every lookup of that account. A wrong device code is `404`, every
  time (256 random bits: nothing is gained by slowing guesses down).
- **Opening a pairing is not limited per source**. Behind the load balancer every
  program has the same source address, so a limit per source would let anybody's requests
  lock everybody's programs out. What bounds the table is the number of pairings open at once
  (2000). When it is full the **oldest pairing nobody has looked at** makes room (then the
  oldest still unconfirmed); a confirmed one — a password was entered for it — never does, and
  only a table full of those answers `429 pairing.busy`. So a flood costs a waiting program
  its place only if it opens two thousand pairings before the person has opened the
  confirmation page (looking a code up marks the pairing as seen), and a WARNING says so. An
  unconfirmed pairing is gone after ten minutes whatever happens. With one visible source
  address the console cannot tell the flood's requests from anybody else's; it does not try.
- **A program may not be called like a chat channel or its bot** (`channels.md` §2.1):
  `422 pairing.name_reserved` when `client_name` or `client_host` reads like one, and
  `422 pairing.name_characters` when a letter or digit shown of either is neither ASCII nor
  a Chinese character — `detail.field` says which of the two, and a program refused for its
  machine's name pairs without it. A pairing let in before a channel took its name is
  dropped where a person looks it up (`404`) and where it would be collected (`410`). A
  program's pairing is confirmed without the number a channel's binding needs and its
  credential reaches every Agent its person sees, so it must not be able to pass for the bot.
- **What the program says about itself** (`client_name`, `client_host`) is a claim: stripped to
  printable characters, bounded, and labelled as reported by the program wherever it is shown,
  next to the time the console received the request. The address the request came from is
  kept in the ledger (`requested_from`) for an operator and **shown to nobody**:
  behind the load balancer it is the balancer's for every request, and beside the program's
  own words it would pass for evidence it is not.

### 3.2 In the console (a person asks for themselves)

The same mechanism with the browser as the program: `POST /api/auth/api-credentials` opens a
pairing whose device code sits in an HttpOnly cookie (`launchpad_api_collect`), answers
`{redirect}`; after the password page the page calls `POST /api/auth/api-credentials/collect`,
which hands the credential over once. A program's poll never collects such a request and its
user code is not confirmable on the pairing page.

## 4. Routes

Console (session cookie; every route is the member's own — `BUSINESS_USER_WRITES`; hub-global,
the environment is named in the body and the handler checks the account's grant to it):

| Route | Answer |
|---|---|
| `GET /api/auth/api-credentials[?everyone=true]` | `{credentials[], ended_by_administrator[], available, reason, policy}`; `everyone` is honoured for administrators only. A row: `id, name, prefix, origin, client_host, workspace_id, user_id, username, created_at, last_used_at, expires_at, idle_expires_at` and `channel` (§13) — never the credential. `ended_by_administrator`: the caller's OWN credentials an administrator ended in the last 14 days — `id, name, prefix, ended_by, ended_at`, nothing of the credential — so that a credential does not just vanish from its owner's list; empty in everybody's list, and ending one's own leaves no entry (`api_credential_notices`, forgotten with the account) |
| `POST /api/auth/api-credentials` `{name, workspace_id}` | `{redirect}` (to the provider) |
| `POST /api/auth/api-credentials/collect` | `201 {…row, token}` once; `409 api_access.not_confirmed` / `api_access.nothing_to_collect` |
| `DELETE /api/auth/api-credentials/{id}` | owner or administrator; anybody else's is `404 api_access.not_found` |
| `DELETE /api/auth/api-credentials` | `{deleted: n}` — all of the caller's own, and what a program was confirmed for but has not collected |
| `GET /api/auth/pairings/{user_code}` | `{user_code, client_name, client_host, requested_at, expires_at, credential_ttl_seconds}`; `404 pairing.not_found`; `429 auth.rate_limited` (wrong codes of that account) |
| `POST /api/auth/pairings/{user_code}/approve` `{workspace_id}` | `{redirect}` |
| `POST /api/auth/pairings/{user_code}/deny` | `{denied: true}`; the program's next poll is `410 pairing.denied` |

Program (no session):

| Route | Answer |
|---|---|
| `POST /v1/auth/pairings` `{client_name?, client_host?}` | `{device_code, user_code, verification_uri, verification_uri_complete, expires_in, interval}`; `429 pairing.busy` only when the table holds nothing but confirmed pairings |
| `POST /v1/auth/pairings/token` `{device_code}` | `202 {status: "pending", interval}`; `200 {access_token, token_type: "Bearer", expires_at, expires_in, idle_seconds, username, workspace_id, credential_id}`; `429 pairing.slow_down`; `410 pairing.expired` / `pairing.denied`; `404 pairing.not_found` |
| `GET /v1/me` | whom the credential stands for and when it ends |
| `POST /v1/auth/logout` | ends the credential the request carries |
| `GET /v1/agents`, `POST /v1/agents/{id}/invoke`, `…/invoke-stream` | as the person: the turn's memory partition is that person's (the body takes no `actor_id`) and a `session_id` continues only a conversation they opened — another person's is `404 chat.session_not_found` (api.md "Sync invoke") |

`/v1` errors: `401 auth.invalid_token` with `WWW-Authenticate: Bearer` for every credential that
does not work — made up, expired, idle, revoked: `/v1` never says which. `401 auth.sign_in_again`
when the provider turned the credential's sign-in away at a turn (the credential is deleted).
**An invalid credential is never answered `429`**: the count per source
(`auth_api_credential_ip_limit` in `auth_api_credential_ip_window_seconds`) writes one WARNING
to the journal when it fills and refuses nobody — behind the load balancer that source is
everybody, and a program whose credential ended has to be told so (`401`: pair again),
whoever else is sending made-up ones. `429 api.rate_limited` when the **person** made more than
`api_access_user_rate_per_minute` (60) valid calls in a minute — per account, whichever
credential or address; `0` switches it off.

## 5. The console page (`/v2/api-access`)

Listed for every member (no permission, no feature flag); Chinese first.

- **List**: name and prefix, how it was obtained, the machine the program reported, the
  environment, when it was paired, when it was last used, when it ends and when it would end
  unused. Above the list, while the person holds one: **signing out of the console revokes
  them all** (also said on the confirmation's and the one-time display's last screen, and
  in the rules beside the list) — the one ordinary action that ends credentials, said where
  they are rather than found out. Revoke one; **revoke all** of one's own in one
  click; an administrator can switch to everyone's (and revoke any).
- **`?view=pair[&code=]`**: the confirmation. A code in the address is looked up, never
  confirmed. The page shows the code large, the program's claims labelled as claims, the
  time the console received the request, the environment, and a warning that names the risk
  ("if somebody sent you this link or this code, decline …"). The confirm button works only
  after a tick; it then leaves for the provider's password page.
- **`?view=issued`**: the one-time display after the password page. The credential is held in
  the component's state only — not in the address, not in storage.

## 6. The helper (`samples/api-client/lpapi.py`)

Standard library only. `lpapi.py --server https://… --ca-file ca.pem agents | whoami | invoke
<agent> "<prompt>" [--stream] | login | logout`. Without a credential, or when the server answers
`401 auth.invalid_token` / `auth.sign_in_again`, it pairs — opens the browser when there is one,
otherwise prints the address and the code — keeps the credential in
`~/.config/launchpad/credentials.json` (0600, written atomically, keyed by server; a directory
the helper creates for it is 0700, one that was there keeps its mode) and retries once. A
credential it cannot store is given back (`POST /v1/auth/logout`) before it says so. Verified TLS only (`--ca-file` names the console's own CA; there is no
switch that turns verification off), no redirect is followed, the credential is never printed
and goes to the server it came from only. `--expect-user NAME` refuses a credential confirmed by
anybody else.

## 7. The credential as a kept sign-in, and when refresh tokens are revoked

A credential row keeps **its own refresh token** — the one its confirmation returned —
encrypted like `oidc_sessions.refresh_token`. A turn trades *that* token
(`coa_delegation.user_token(..., credential=)`), never a console sign-in's, so the credential
works with no console session and stops when its own sign-in stops. A refusal of the provider
ends the credential only (`401 auth.sign_in_again`); the account's console sessions are left
alone and the directory is asked about the person at once.

**One provider session, several kept tokens.** A credential and the console sign-in of the browser that
confirmed it belong to **one provider session** (same `sid`). In Keycloak, *revoking any
refresh token of a provider session ends the console client's part of
that session* — every other console token of it is refused (`Session not active` when nothing
else was in the session, which is then gone altogether; `Session doesn't have required client`
when another application keeps it, §8). So the console cannot revoke a sign-in's token the
moment it forgets it: a console session that ran out after eight hours would end the credential
confirmed from the same browser. The rule (`users.forget_kept`):

> A provider session's refresh tokens are revoked when the console's **last** record of that
> session goes. Until then a forgotten record's token is **held** in the revocation queue
> (`pending_revocations.held`), still encrypted, used by nothing.

| Case | What the console does |
|---|---|
| A console sign-in lapses (8 h); nothing else of that provider session is kept | revoked at once |
| A console sign-in lapses; a credential of the same provider session lives | forgotten, token **held**; revoked when the credential ends |
| Two console sign-ins of one browser session; the first lapses | held until the second goes: revoking it at once would end the provider session the second is using |
| A record without a `sid` | revoked at once |
| The provider cannot be asked | **queued in the ledger and retried** every five minutes until the provider answers; given up — with a WARNING — only after 31 days, longer than a session at the provider can last (§8) |
| A queued revocation is sent late, and the person has signed in again meanwhile (same browser: the same provider session) | **aimed again before it is sent**: the console keeps a record of that session once more, so the token waits like any other of the session; revoking it then would end the new sign-in. A late revocation without a session to aim at (a record with no `sid`) is not sent at all |
| The process stops between the commit and the request | the queue row is written in the same transaction; the next start sends it |

Every path, and what is sent when (all covered in `tests/api_access/test_kept_sign_in.py`,
`tests/coa_delegation/test_token_revocation.py`):

| What ends a record | Console sign-in's token | Credential's token |
|---|---|---|
| Sign-out | every record of the account goes: **all revoked** | all revoked |
| Provider's logout notification | all revoked | all revoked |
| Account disabled (console or provider), deleted | all revoked | all revoked |
| Account expired (periodic pass) | all revoked | all revoked |
| Console session's 8 hours, credential alive | **held** | — (still in use) |
| … then the credential's 7 days / 3 idle days / revoked / given back | released and revoked | revoked |
| Credential ends first, console session alive | — (still in use) | **held**; released and revoked when the console sign-in goes |
| Provider refused the credential's token | released and revoked if held | nothing left to revoke (the provider already refuses it) |
| Back end down longer than a refresh token lives (8 h), then restarted | lapsed sign-ins are forgotten by the first pass and their revocation is sent (the provider no longer honours such a token either way) | the keep-alive finds the token refused: the credential is deleted, and what was held for its provider session is released |
| A transaction that is rolled back | nothing | nothing |

A held token that waited longer than a session at the provider can last (31 days) is dropped
quietly: it has nothing left to revoke.

**What a refused token ends**. The provider refuses a refresh token for one of two
kinds of reason, and says which (Keycloak's `error_description`; the adapter
maps it, `identity_provider.token_lapsed`):

| The provider says | It is about | The console |
|---|---|---|
| `Token is not active`, `Client session not active`, `Session doesn't have required client` | that one token: unused past the client's idle limit, or its sign-in past the session maximum (the thirty-day point, §8). The first is said of a token past its own expiry, the second of one whose expiry is still ahead while the client's part of the session is past the client's limits, the third when the person's session there is alive but holds nothing of this client any more (§8: after the second was answered once, or after one of the client's tokens of that session was revoked while another application keeps the session). A disabled person and an ended session get their own answers first | forgets that token and nothing else. A credential: it is deleted, `401` — pair again. A console sign-in: the turn is `401 auth.sign_in_again`; the console session, the account's other sign-ins and every credential stay; the person signs in again for a new token |
| `Session not active`, `User disabled`, anything else, nothing | the person's session there (ended, signed out, a token of it revoked, or past the provider's maximum while the token is not) or the person; and whatever the adapter cannot place — the cautious reading | a credential: deleted. A console sign-in: every session of the account ends and its credentials with them, as the provider's logout notification does |

Either way the directory is asked about the person at once.

## 8. The identity provider's side

One number is set for the console's client only (`coa/idp/init/idp_init.py`): refresh tokens of
`launchpad-web` have **8 idle hours** and **no maximum of their own below the
realm's**: `client.session.max.lifespan` is the realm's session maximum, thirty days. The token a
credential's turn carries is
the console client's, audience `coa-mcp-delegated`, 15 minutes, confirmed online with `userinfo`
like a console turn's. A credential needs no client of its own, no token exchange and no
offline access.

**Why not "seven days and a bit" at the provider.** Keycloak counts a client's maximum from the **first** sign-in of that client in
the person's session at the provider. Neither a later sign-in in the same browser nor the
confirmation of a credential starts it again (with both limits at 120 s, a credential
confirmed 60 s after the sign-in gets a token good for 60 s). And a
credential's keep-alive keeps that session going. So with a seven-day maximum at the provider
a person who signed in on Monday and paired on Friday would lose the credential the next
Monday, and a re-pairing on day eight would live for hours. The seven days are therefore **the console's alone** — `expires_at`, read on every
use — and the provider's bound is only the realm's.

**What is left of it: the thirty-day point.** A session at the provider cannot last longer
than thirty days (and the keep-alive does keep it that long). At that moment the tokens of
everything confirmed in it run out together: each such credential is refused with `Token is
not active` and deleted — that credential only — and the program pairs again; in a browser
whose session is that old the person enters the password, a new session starts, and the new
credential has its whole seven days. At most once a month per person.

**How soft the provider's side is.** A refresh token nobody uses is dead eight hours
after it was issued. One that somebody keeps trading can be renewed until the
person's session at the provider ends: thirty days after it began, or when any token of it is revoked,
the person signs out there or is disabled there. To trade one, somebody needs the ledger with
the session secret kept beside it (the host's data volume) AND the client secret; the credential string
(`lpat_…`) has nothing to do with it and stops at seven days whatever the provider thinks.

How the bundled Keycloak image behaves (observed with shortened lifetimes):

| Case | What Keycloak does |
|---|---|
| Client idle 60 s, a renewal every 40 s | every renewal answers and returns a new refresh token good for 60 s more; the **first** token, 120 s old, is refused (`Token is not active`) although the session is alive. So a kept token must be traded within the idle limit of when it was issued |
| A person disabled at the provider, sessions not ended; then the sessions ended by an administrator | `User disabled`; then `Session not active` — neither is `Token is not active` |
| A token issued under the eight-hour idle limit; the client's idle limit then set to 60 s; refreshed 70 s after it was issued | `Client session not active`: the token's own expiry is hours ahead, the client's part of the session is past the limit. It is about that token, like `Token is not active` |
| The realm's session maximum set to 60 s; one sign-in made after that and one made 5 s before it; both refreshed 70 s later | the one made after: `Token is not active` (a token is issued to expire with its session at the latest). The one made before, its expiry still hours ahead: `Session not active`. So with limits that do not change, the thirty-day point is `Token is not active`; **shortening the provider's lifetimes under live sign-ins** makes a sign-in from before the change answer `Session not active` once its session is past the new maximum, and the console then ends that account's sessions and credentials at its next console turn (the cautious reading) |
| Two tokens of one session (two sign-ins in one browser); the client's idle limit then set to 60 s; both refreshed 70 s later | the first: `Client session not active` — and Keycloak drops the client's part of the session (the session is still listed, with no client). The second, and the first asked again: `Session doesn't have required client` |
| Two tokens of one session; the first revoked (RFC 7009) | nothing else in the session: the whole session is gone, the second token is `Session not active`. **Another application signed in to the same session** (COA's command-line client in the same browser): the session stays with that application only, and the second token is `Session doesn't have required client` |
| … the person then disabled; then their sessions ended by an administrator | `User disabled`; then `Session not active`: both come before `Session doesn't have required client` |
| A token revoked while another application keeps the session; the person then signs in to the console again in the same browser | the new sign-in is the **same** session (`sid`) with a new part for the client — and **the revoked token is honoured again** (HTTP 200) until its own expiry. Without another application in the session a new sign-in is a new session and the revoked token stays `Session not active`. So a revocation is final only when it ends the session (§9) |
| A refresh of a token of somebody in the administrators' group, with the scope the keep-alive asks for; the person then taken out of the group; then put back | every answer carries an ID token (no `nonce`) whose `group_paths` is the membership of that moment: listed, absent, listed again. The access token's `groups` follows |
| An authorization request without `prompt=login` / `max_age=0`, the browser holding a session 70 s old | no password page; the ID token's `iat` is the moment of issue and `auth_time` the session's: `iat − auth_time` = 70 s |
| Client idle and maximum both 120 s; a credential confirmed 60 s into the session | its refresh token is good for 60 s: the maximum counts from the first sign-in of the client in that session |
| … continued to the client's maximum (400 s) | refused at 400 s although never idle; the last access tokens shrank to the time left. After the maximum the next sign-in of the same browser gets a fresh client session |
| The **realm's** idle limit (60 s + its 120 s grace), client idle 8 h, a renewal every 40 s | still alive after 360 s; 200 s without a renewal: refused. A renewal counts as use of the person's session, so the realm's 24 idle hours do not end a credential that is kept alive |
| Two sign-ins in one browser | one provider session (`sid`), both refresh tokens work |
| `prompt=login&max_age=0` while signed in | the password form is shown; same `sid`; `auth_time` moves to now; the earlier sign-in's token keeps working |
| Revoking one refresh token | every token of that provider session is refused afterwards and the browser's session is gone; another browser's session of the same person is not affected |
| Provider logout | the refresh token is refused and `userinfo` answers 401 for an access token issued before |

**Keep-alive.** The provider forgets a refresh token eight hours after issuing it, and the
credential's idle rule is three days. So the pass every five minutes trades the token of every
credential whose last trade is older than `api_access_keepalive_seconds` (2 hours; a turn's trade
counts). Keeping alive is not a use: an idle credential still ends after three days. A renewal
counts as use of the person's session at the provider, so the realm's 24 idle hours
do not end a credential that is kept alive. **If the
keep-alive stops** (the back end is down, or the provider cannot be reached) a credential
survives as long as its last trade is less than 8 hours old — at least 6 hours with the default
interval — and after that the provider refuses it and it is deleted; people pair again.

**Another provider** (`LAUNCHPAD_OIDC_PROVIDER=generic`): credentials are issued and work on `/v1`.
No token for COA can be had there, so none is kept and nothing is kept alive; a turn reaches COA
without the user (`provider_unsupported`, as from the console). The confirmation still sends
`prompt=login` and `max_age=0`; a provider that returns no `auth_time` is believed (the
capability `reauthentication` it lacks). The credential then ends by the console's own rules
only.

## 9. Threat model

| Threat | What stands against it |
|---|---|
| The credential leaks (a file, a log, a screenshot) | 7 days at most, 3 idle days; listed with machine and last use; one click revokes it or all; sign-out revokes all; hashed at rest; never logged; `/v1` only; per-person call limit |
| Somebody guesses a credential or a device code | 256 random bits; a source that sends many is noted in the journal (and never answered 429: §4) |
| **Device-code phishing**: an attacker starts a pairing and gets the victim to confirm it | see weakest point 1 |
| Somebody guesses or walks user codes | only signed-in accounts can try; 10 per account per 10 minutes; ≤ 2000 open codes of 2.6 × 10¹⁰; and a hit only lets the guesser give *their own* access to a stranger's program |
| A stolen or unattended console session is turned into a 7-day credential | the password must be entered at the provider at confirmation |
| … by dropping `prompt=login` and `max_age=0` from the address, so that the provider answers from its session | the answer must carry an authentication strictly later than every one the console has seen for the account, and no older than the request (§3); one answer per request, only the request under way |
| Somebody floods the pairing endpoint, or sends made-up credentials, from the one address everybody shares | neither is limited per source: a full table drops its oldest unseen pairing; an invalid credential is always a 401 (§3.1, §4) |
| A revocation sent late ends a sign-in made since | it is aimed again before it is sent (§7) |
| Another site makes the browser confirm (CSRF) | a confirmation starts with a `POST` carrying a JSON body and the `SameSite=Lax` session cookie; no `GET` starts one; the provider's answer is bound to the browser by an encrypted, single-use cookie and its `state` |
| Somebody else's password at the provider's page | the ID token's `sub` must be the account whose session asked; nothing of the other person is kept |
| The wrong person confirms a code (shoulder-surfed, misread) | the program is told whose credential it got and can refuse (`--expect-user`); the confirmer sees the program in their list |
| A confirmed pairing is collected by somebody else, or twice | only the device code collects; the row is deleted with the handover |
| A credential outlives the person's standing | every use re-reads the account (status, expiry, session epoch, environment grant); the provider's word is asked at every turn that reaches COA and every two hours otherwise |
| One script uses up everybody's quota at COA | 60 valid calls a minute per person (`api.rate_limited`) |
| The ledger is copied | credentials and device codes are hashes; refresh tokens are encrypted with a key derived from the session secret |

**The three weakest points**

1. **Device-code phishing is not eliminated.** Whoever persuades a signed-in person to open the
   confirmation, tick the box, press confirm *and* type their password gets that person's
   access for up to seven days. The page names the risk, shows what the console knows about the
   request and requires the tick and the password, but a person who believes the story will do
   all of it. What limits the damage is the list (machine, last use), revocation and
   the per-person call limit. A flow without this property needs a loopback redirect — it cannot
   serve a machine without a browser.
2. **The provider-side second line is soft.** An unused refresh token of `launchpad-web` dies
   eight hours after it was issued, but one that somebody keeps trading can be renewed for as long
   as the person's session at the provider lasts — thirty days (§8) — and a held token stays
   good there while the credential of the same session is kept alive. Nothing uses a
   forgotten or held token; it sits encrypted in the ledger. It matters to someone who holds
   the ledger with the session secret beside it and the client secret — which is
   why a leaked copy of the data volume is answered by resetting the client secret. What
   the console adds: the revocation queue (retried for 31 days) and its own
   seven-day rule for the credential string.
   **A revocation is not a tombstone at the provider** (§8): Keycloak removes the
   client's part of the session and remembers nothing about the token. If the person's
   session there survives — another application of the provider is signed in to it, e.g.
   COA's command-line client opened from the same browser — and the person signs in to the
   console again from that browser, the revoked token is honoured again until its own
   expiry (eight idle hours after it was issued), and can then be renewed like any other.
   The console forgot that token when it revoked it, so again this matters only to someone
   who took it from the ledger and holds the client secret; the answer is the
   same (reset the client secret). Ending the person's sessions at the provider
   (`disable-user`, an administrator's sign-out there) does end it for good.
3. **A person can be made to authenticate for somebody else's request.** A script in the
   console page (it would take a flaw of the console itself) can start a confirmation for an
   attacker's pairing at the moment the person is about to enter their password for
   something they asked for — the provider's password page does not say what is being
   confirmed. The checks of §3 make sure a password was entered for *a* request of this
   browser, by this account, now; they cannot make the person read what it was for. The same
   limits the damage as in point 1.

The sweep is in-process (one worker; a restart loses nothing, the queue is the ledger's). The
per-person and per-source windows are in memory and reset on a restart.

## 10. Settings (`LAUNCHPAD_…`)

| Setting | Default | Range |
|---|---|---|
| `api_access_ttl_seconds` | 604800 (7 d) | 60 … 604800 — seven days is the ceiling; nothing at the provider enforces it |
| `api_access_idle_seconds` | 259200 (3 d) | 60 … 604800 |
| `api_access_keepalive_seconds` | 7200 (2 h) | 60 … 21600 — well below the provider's 8 idle hours |
| `api_access_max_per_user` | 10 | 1 … 100 |
| `api_access_user_rate_per_minute` | 60 | 0 (off) … |
| `api_access_pairing_ttl_seconds` | 600 | 30 … 900 |
| `api_access_pairing_interval_seconds` | 3 | 1 … 60 |
| `auth_api_credential_ip_limit` / `_window_seconds` | 20 / 300 | invalid credentials per source before ONE journal warning; refuses nobody |

## 11. Tests

- `backend/tests/api_access/` — the credential (asking, the re-authentication and each way it
  is refused, listing, revoking, every ending, the two limits on an injected clock), pairing
  and the attacks on it, `/v1` as the person (COA's token, the credential's own sign-in,
  renewal, refusal, visibility, limits), the kept sign-in (every row of the tables in §7,
  keep-alive), the helper against the real routes.
- `backend/tests/test_permission_matrix.py` (kind `api_credentials`),
  `tests/consistency/test_surface_consistency.py` (the sidebar entry),
  `tests/test_default_member_permissions.py`, `tests/test_route_policy.py`.
- `frontend/src/v2/pages/ApiAccess.test.tsx`.
- `coa/idp/tests/test_asserted_state.py`, `test_login_clients.py` — the client's maximum, and
  that no operator document can ask for it.
- `tests/e2e/oidc-local/api_access.py` — the helper, the real Keycloak, this backend and COA's
  dedicated service: pairing, the password asked again, COA's audit line naming the person,
  the attacks, sign-out / disabled at the provider / disabled in the console, the console
  session running out while the credential lives, the two limits on shortened settings; the
  confirmation address without `prompt=login` / `max_age=0` right after a
  sign-in, right after a confirmation and with nothing recorded (refused each time, by the
  real Keycloak's answer); the scopes a confirmation asks for; and group `provider` —
  Keycloak's own lifetimes shortened: a credential confirmed two minutes into a session there
  lives its whole lifetime, and a console sign-in whose token ran out there ends nothing else.
- `integration/acceptance` items 24 / 34 / 37 try the confirmation without the password first
  (check `credential.not_confirmed_by_an_authentication_the_browser_already_had`).

## 12. Not done

- No step that makes the *program's machine* provable to the person (see weakest point 1).
- No consent page for `as_user` tools on `/v1`.
- No per-credential scopes: a credential can do on `/v1` what its person can. (A credential
  confirmed for a chat channel is narrower, by the channel's rules: §13.)

## 13. Chat channels

A bot in a chat application can answer with one Agent as the person who asked
(`channels.md`). It adds nothing to this contract's rules and takes none away; what it
touches here:

- `origin` has a third value, `channel`: the credential an account confirmed for one sender
  of one registered channel. Such a pairing row is opened with the channel's key, has a
  ten-letter code and its own page and routes; `pairing_for_code`, `collect` and the console's
  collection never find, confirm or hand over one (`channels.collect` does, with the number).
- The handover of a confirmed pairing is one staged function, `api_access.hand_over`, which
  both collections call under `account_mutation_lock`.
- A credential row is deleted in one place, `users.forget_kept`; it takes the reason
  (`why`) so that a channel's binding record can say what ended a binding.
- A list row carries `channel`: `null`, or `{kind, name, agent_id, sender}` for a binding.
- On `/v1`, `require_caller` asks `channels.admit` after `api_access.resolve`: a program's
  credential is unaffected and is refused together with a channel key.
