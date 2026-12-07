# Interface: unified entry and AgentCore inbound authentication

Builds on `entry-contract.md` and `idp.md`.

`<ORIGIN>` = `https://<ENTRY_IP>:8443`. `HDR` = `X-Amzn-Bedrock-AgentCore-Runtime-Custom-Coa-User-Token`.
The entry fronts every deployment, and the AgentCore runtimes always take IAM inbound authentication.

**The entry has no web application.** The product's pages are part of the Launchpad console
(`launchpad/frontend/src/coa`); a browser reaches the entry only for the sign-in pages of the identity provider.
What the entry offers is four things: the identity provider's sign-in, the API behind the console's data pages
(accepted only as the console's host forwards it), the endpoint of external MCP clients, and a few public files.
Its root answers with a one-paragraph notice, and every path of a web application's pages answers
404 (§2). Where a section below says "the web app", it means the data pages in the console, which call the
API through the console's host.

## 1. Ports and network path

| Hop | Protocol and port | Notes |
|---|---|---|
| Internet → load balancer | TCP `8443` (`EntryAddress.port`) | the only self-built port open to the internet; one listener; source CIDRs default `0.0.0.0/0` (`allowedCidrs`) |
| Load balancer → entry task | TCP `8443`, client address preserved | TLS is **not** terminated at the load balancer; health check `HTTPS /healthz` on the same port |
| Entry task → AWS endpoints | TCP `443` | SSM, Secrets Manager, S3, ECR, CloudWatch Logs, AgentCore data plane, `execute-api` — through VPC endpoints where they exist, else NAT |
| Entry task → identity provider, forwarding `/idp/…` | TCP `8080` (the provider's main port), plain HTTP inside the VPC | opened by `idp.allowFrom(entry)`; only the entry and the initializer are admitted there |
| Entry task → identity provider, signing keys | TCP `8081` (the provider's JWKS-only listener, `idp.md` §6) | opened by `idp.allowJwksFrom(entry)`. **The entry needs both edges**: one to forward sign-in traffic, one to verify tokens |

The load balancer is a network load balancer with one node in one availability zone, bound to one Elastic IP.
The address is handed in, never allocated here: the addresses stack (`platform/addresses`) allocates it before
anything else and keeps it when this deployment is destroyed.
The task runs in a private subnet **of the same zone** (a network load balancer only reaches targets in its own
zones). TLS 1.2 (ECDHE with AES-GCM or ChaCha20 only) and TLS 1.3, HTTP/1.1.

## 2. Routing table

The entry validates the percent-decoded path (to see what a server behind it could make of it), decides on the
literal prefixes of the raw path, and forwards the raw path and query byte for byte as received. aiohttp's router is
not consulted: every request, whatever its target, gets the entry's own answer.

| Path | Methods | Goes to | Notes |
|---|---|---|---|
| `/healthz` | GET, HEAD | the entry | `{"status":"ok"}`; no backend is consulted |
| `/api/<rest>` (default mode `passthrough`; for `entry-iam` see §14) | GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS (others 405) | `<api-invoke-url>/<rest>` | `Authorization` and the other end-to-end headers pass through; not forwarded: `Cookie`, hop-by-hop headers, `Expect`, and the client-supplied headers listed below; body ≤ 10 MiB; 35 s |
| `/idp/realms/platform/…`, `/idp/resources/…` (only with the bundled identity provider; without `ENTRY_IDP_ORIGIN` these are 404 like the row below) | GET, POST, OPTIONS; DELETE for the three sign-out calls of the provider's account page and nowhere else (`…/account/sessions`, `…/account/sessions/<id>`, `…/account/applications/<client>/sessions`; `idp.md` §4, "Methods"); others 405 | `ENTRY_IDP_ORIGIN` + same path and query | per `idp.md` §4: `X-Forwarded-For/Proto/Host/Port` set by the entry, client copies and `Forwarded` dropped; redirects and `Set-Cookie` passed through; 30 s |
| any other path whose first segment is `idp`, `api` or `agentcore` (any case, any encoding) | — | **404**, nothing is forwarded | includes `/idp/admin/`, `/idp/realms/master/`, `/idp/health`, `/idp/metrics` |
| `/agentcore/serve/`, `/agentcore/serve/invocations` | POST | `InvokeAgentRuntime` on the serve runtime | §6; other methods 405 |
| `/agentcore/mcp/`, `/agentcore/mcp/invocations` | POST | `InvokeAgentRuntime` on the MCP runtime | §6; `GET`/`DELETE` → 405 (allowed by the MCP specification) |
| `/downloads/coa-entry-ca.pem` | GET, HEAD (others 405) | the CA certificate from SSM | 404 if the parameter is absent. Never read from the site bucket |
| `/downloads/<file>` | GET, HEAD (others 405) | the file of that name in the site bucket | the MCP proxy's source bundle `coa-mcp-proxy-src.zip` and its `.sha256` (published by the `-web` stack, §8 item 13); `Content-Disposition: attachment`; **404 if the bucket has no such file** |
| `/questions/<file>` | GET, HEAD (others 405) | the file of that name in the site bucket | optional sample questions of a namespace, `questions/<namespaceId>.json`, which an operator puts into the bucket (nothing in the repository publishes them; the deployment neither uploads nor prunes that prefix); **404 if absent** |
| `/runtime-config.json` | GET, HEAD (others 405) | that file of the site bucket | the deployment's description (§9), `no-store`; read by tools, not by a page; 404 until phase 2 has published it |
| `/`, `/index.html` | GET, HEAD (others 405) | the entry itself | a notice in Chinese (one English sentence) that this address has no pages and the product is used from the Launchpad console. Part of the image (`coa_entry/notice.py`): it needs no bucket and names no address of the console, which is deployed after the entry |
| `/files/<ticket>` | GET (others 405) | S3, after the authorizer has allowed the user — **only in `entry-iam` mode (§14)** | downloads by one-time ticket. In the default mode the prefix answers 404 |
| everything else | — | **404** `{"message":"Not found."}`, nothing is read | the routes of a web application's pages (`/namespaces`, `/playground`, `/authenticate/`, …), their assets (`/assets/…`), and any other file of the site bucket, whatever is in it. There is no fallback to a page |

Refused with **400** before any routing, on every path: a target that is not origin-form (no leading `/`, an
absolute URL, `*`) or contains `#`; dot segments (literal, percent-encoded, with `;` parameters); backslashes (raw
or `%5c`); control characters (raw or encoded) and a raw space; malformed escapes; escapes that are not valid UTF-8
(overlong encodings). Nothing is normalised and then forwarded: a path either passes as received or is refused.

Per prefix:

| Prefix | Additionally refused (400) | Forwarded |
|---|---|---|
| `/idp/realms/platform/`, `/idp/resources/` | `//`, `%2f`, `%25` (double encoding), `;` raw or as `%3B` (`idp.md` §4) | path and query unchanged |
| `/api/` | `//`; a raw `;`; anything that becomes a dot segment, a backslash or a control character after further decoding (`%252e%252e`, `%255c`, `%2500`, `%250d%250a`; up to three more rounds; a path still changing after that is refused for its depth) | **the raw path, byte for byte, including `%2f`, `%25` and `%3B`** — not decoded, not re-encoded (`entry-contract.md`). The web app sends identifiers as one percent-encoded segment, e.g. an ontology IRI in `/api/namespaces/<id>/ontologies/http%3A%2F%2Fexample.org%2Fonto%23Order/download` |
| `/agentcore/serve/`, `/agentcore/mcp/` | — (only the bare prefix or `invocations` exists; anything else is 404) | nothing of the path |

Why `%2f` under `/api/` cannot be turned into an escape: the suffix after `/api` is only ever appended to the API's
own invoke URL — the entry never routes on the decoded form, so no spelling under `/api/` selects the identity
provider or a runtime — and a path whose decoded forms contain `..` is refused, so the stage cannot be left even by
a server that decodes more than once. One consequence: an identifier that itself contains a `/../` or `/./`
segment (an IRI such as `http://example.org/a/../b`) is refused; such IRIs are not normal form.

A sample of the paths the web app really produces is recorded by
`launchpad/frontend/src/coa/services/api-path-encoding.contract.test.ts` into `entry/tests/data/webapp_api_paths.json`
(hand-written service calls and the generated Smithy client: ontology IRIs, metric names, table ids, principal ids,
foundational-ontology keys, proposal ids — one or more routes per kind of identifier, not every route), and the
entry's tests forward every one of them unchanged. The entry's rule does not depend on that list.

The rule under `/idp/` is held to the identity provider's reference implementation and its cases by
`entry/tests/test_idp_contract.py`; the one deliberate difference is the status (400 here for a malformed path, 404
for a well-formed one outside the two prefixes; `idp.md` says 404 for both). The first-segment test that reserves
a prefix ignores case, encoding and trailing dots, so `/IDP/admin/`, `/idp%2fadmin/` and `/idp./admin/` are 404.
The public files are served under their literal prefixes only: `/Downloads/x` and `/downloads./x` are 404 too.

Never forwarded from a client, on `/api/` and `/idp/` (also when spelled with underscores, e.g. `X_Forwarded_For`):
`Forwarded`, `X-Forwarded-*`, `X-Real-IP`, `X-Client-IP`, `X-Cluster-Client-IP`, `X-Originating-IP`,
`True-Client-IP`, `Via`, `X-Original-URL`, `X-Original-Host`, `X-Rewrite-URL`, `X-HTTP-Method`,
`X-HTTP-Method-Override`, `X-Method-Override`, `X-Amz-Security-Token`, `X-Amz-Date`, `X-Amz-Content-Sha256`,
`x-apigw-api-id`, and `HDR`. On `/agentcore/…` nothing is copied at all (§6).

Responses: `X-Coa-Entry-Request-Id` and `Server: coa-entry` on every response (no software name or version; an
upstream's `Server`, `X-Powered-By` and `Via` are dropped). The notice and the public files carry HSTS,
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY` and `Referrer-Policy`. The notice's policy is
`default-src 'none'; style-src 'sha256-…'` (the hash of its one style block) with `base-uri`, `frame-ancestors`
and `form-action` `'none'`: it loads and runs nothing. A public file is served with
`sandbox; default-src 'none'; frame-ancestors 'none'` and a type from a fixed list by suffix (`.json`, `.zip`,
`.pem`, `.sha256`/`.txt` as `text/plain`); anything else is `application/octet-stream`. The sign-in pages are on
this origin, so a file put into the bucket is never a page or a script of it. Cache policy:
`runtime-config.json` `no-store`, everything else `no-cache` (revalidated by ETag); JSON of 1 KiB or more is
served gzipped. Identity-provider responses are passed through with the provider's own headers.

**503 on a prefix** means its backend is not registered. The body says only that (the caller of `/api/` is not
authenticated at this point, and `/agentcore/…` answers 401 before 503); the missing SSM parameter is named in the
entry's log (`backend_missing`). `/` and `/idp/` do not depend on those parameters.

### The registration form of the bundled identity provider

A submission of the identity provider's registration form — `POST
/idp/realms/platform/login-actions/registration`, however the path is spelled (the path
is decoded, repeated and trailing slashes dropped and letters lowered before it is
compared) — creates an account there (`idp.md` §8a: an application that
cannot sign in until an administrator approves it). It is the one path under `/idp/` the
entry does more with than forward (`applications.py`; the path, the form's field names and
the login-name rule are in `bundled_idp.py`, with everything else that is the bundled
provider's):

| Check | Detail |
|---|---|
| How often | two counts within `ENTRY_REGISTRATION_WINDOW_SECONDS` (3600). **Per source:** at most `ENTRY_REGISTRATION_PER_ADDRESS` (10) submissions from one source address, asked first, before a byte of the body is read; every submission that fits counts, also one refused below, so trying names is bounded like applying. **In all:** at most `ENTRY_REGISTRATION_TOTAL` (60) submissions **forwarded to the provider**, counted once the content was found in order — a submission refused for its content takes nothing from the other sources, and one source can use at most its own share of the total. Beyond either bound: `429` with `Retry-After`, nothing reaches the provider. The source is the peer of the connection; no header a client sends is read for it. Only admitted submissions are remembered, a refused one pushes nobody's window out, and what is held is bounded (the forwarded ones by the total, the per-source ones at 10,000 in one window, beyond which nobody is admitted). **Where the entry sees one source address for everybody** (a load balancer that does not keep the client's address) the per-source bound is the bound for all applicants together and the total is never reached |
| The body | read whole (within `ENTRY_MAX_IDP_BODY_BYTES`), then forwarded **byte for byte** with its length. It must be one `application/x-www-form-urlencoded` form in UTF-8 with exactly one `username`: another content type is `415`; a body that is not UTF-8, has a field without `=`, a raw `;`, more than 32 fields, no login name or two is `400`. The point is that the entry and the provider can never read two different login names out of the same bytes |
| The login name | 3 to 32 characters, a lower-case letter or digit, then `a-z`, `0-9`, `.`, `_`, `-` — the rule of every account's login name — and not reserved (`admin`, `local-admin`, `enduser-smoke`, `root`, …, anything starting `service-account-`, and anything that contains `admin`, `root`, `support`, `security`, `sysop`, `helpdesk`, `official` or `launchpad`). `400` otherwise. The provider itself would lower `Admin` to `admin` and would answer "taken" for a login name that is somebody's e-mail address; refusing both here keeps the form from saying which addresses have an account |
| The answer to a refusal | a small page of the entry's own text, in the language of the page the form came from (the form's `locale` field; Chinese otherwise), `no-store`. It echoes nothing the client sent. A reserved name is answered with the provider's own sentence for a name that is taken |

The rule and the reserved names are also the initializer's (`idp/init/registration.py`;
`tests/test_idp_contract.py` keeps the two copies equal), which applies them again when an
application is approved. Fetching the form, signing in, the token endpoint and every other
path under `/idp/` are forwarded as they are and are not counted. A deployment whose identity
provider is somebody else's has no `/idp/` and none of this. **The bounds are per entry
task**: with more than one task each counts for itself. Access log: `registration` =
`forwarded`, `too_often` (the source's bound), `too_often_in_all` (the total), `malformed`,
`name_form` or `name_reserved`.

### Limits on connections and slow clients

| Limit | Default | Variable | What happens |
|---|---|---|---|
| TLS handshake | 10 s | `ENTRY_TLS_HANDSHAKE_TIMEOUT_SECONDS` | connection closed |
| Request header block: from the first byte of a request, or from connect for a new connection | 10 s | `ENTRY_HEADER_TIMEOUT_SECONDS` | connection closed |
| Idle keep-alive connection (has answered a request, sends nothing) | 60 s | `ENTRY_KEEPALIVE_TIMEOUT_SECONDS` | connection closed |
| Request body: silence between chunks / whole body | 15 s / 120 s | `ENTRY_BODY_IDLE_TIMEOUT_SECONDS`, `ENTRY_BODY_TIMEOUT_SECONDS` | 408, connection closed |
| Request body: minimum progress — after the first 5 s the body received so far must average at least 512 bytes per second | 512 B/s after 5 s | `ENTRY_BODY_MIN_BYTES_PER_SECOND` (0 = off), `ENTRY_BODY_RATE_GRACE_SECONDS` | 408, connection closed |
| Response the client does not read: the write side has been blocked for this long (unblocking takes the client reading about 48 KiB). **Not applied to an authenticated `/agentcore/` request** | 30 s | `ENTRY_SEND_STALL_TIMEOUT_SECONDS` | connection closed |
| Open connections, total / per source address | 2000 / 50 | `ENTRY_MAX_CONNECTIONS`, `ENTRY_MAX_CONNECTIONS_PER_ADDRESS` (at most a tenth of the total, else the entry does not start) | at a cap the entry makes room and admits the new connection. It closes, in this order: (1) a **parked connection** — one that has answered a request and is waiting for the next, longest-idle first (not one whose answer is still being sent or that is closing by itself); (2) a connection whose **unauthenticated request has not been received completely, or whose response is not being read, for 2 s** (`ENTRY_STALL_EVICTION_GRACE_SECONDS`) — counted from the first byte of the request or the start of its body, not from the last byte, so a request kept open by a trickle of bytes is as evictable as a silent one; an address holding more than half of its per-address allowance gets no grace at all; (3) a connection that **has not sent the first byte of any request yet**. The third kind may be a client about to speak (every client is silent between its handshake and its request), so it goes last — but it goes: if it were exempt, connections that never send anything could hold every slot. In each kind the victim is of that address for the per-address cap, and of the address holding most connections for the total, its longest-waiting first, so a hoard goes before a lone newcomer. Only when every connection is doing work for its client, or carries an authenticated request, does the new connection get `503 Too many connections` |
| Slots only callers inside the VPC may use | 16 | `ENTRY_RESERVED_INTERNAL_CONNECTIONS` (at most half of the total) | connections from public addresses are capped at total − reserve, so the load balancer's health check (a private address) is not refused when the internet has taken its share |

The deadlines of the first four rows apply while the entry is waiting for a request. What is protected from all of
this:

- **An authenticated `/agentcore/` request** (token verified by the entry): never closed to make room and not
  subject to the send deadline, however long its answer is silent or unread. It ends with the answer, with the
  client, or after `ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS` of silence from the runtime (**780 s**; 900 or more is
  refused at start — see §12 "Long answers").
- **A request the entry itself is still working on** (waiting for the API, the identity provider or a runtime) is
  not "stalled on its client" and is never closed to make room.

A client whose idle connection was closed sees what it sees after any keep-alive timeout and opens a new one. A
client whose incomplete request was closed had been sending it for at least 2 s while the entry was full (or
came from an address holding more than 25 connections). A slow honest upload from an address with few connections
is closed only after every heavier holder's incomplete request has gone.

The per-address cap counts the address the task sees:

- With client-IP preservation that is the caller. **Everybody behind one NAT address (an office, a VPN exit)
  shares the 50.** At the cap their own idle connections are recycled, so they are slowed down rather than locked
  out; a large office that keeps more than 50 requests in flight at once needs a higher
  `ENTRY_MAX_CONNECTIONS_PER_ADDRESS` (and, to keep the 1:10 ratio, a higher total).
- If preservation is turned off (§13 #2) every caller is the load balancer: the per-address cap then acts as the
  total and the reserve protects nothing; raise both caps together (per-address = total / 10 is the most the entry
  accepts, so set the total to ten times the connections wanted).

**A shared address: the Launchpad console's host.** COA's pages are routes of the Launchpad console, and the
console's host forwards their API calls, questions and MCP calls to the entry (`/coa/api/`, `/coa/agentcore/…`
on the console's origin). Every console user therefore reaches the entry from that one address, and each bound the
entry keeps per source address would be shared by all of them. `ENTRY_SHARED_ADDRESSES` (IP addresses separated
by commas or spaces; set by the construct from `sharedAddresses`, which the identity stack fills from
`launchpad_host_address` / `SCL_LAUNCHPAD_HOST_ADDRESS`) names such addresses. A named address may hold **half of
each total** instead of one address's share (`networks.SHARED_ADDRESS_FRACTION`); nothing else changes for it,
and nothing changes for any other address:

| Bound | An ordinary address | A shared address |
|---|---|---|
| Open connections (total 2000) | 50 | 1000 |
| `/api/` request bodies set aside (budget 256 MiB, §14.6) | 80 MiB | 128 MiB |
| `/agentcore/` request bodies set aside (budget 64 MiB) | 8 MiB | 32 MiB |
| Writes going on without their client (128 in all, §14.1) | 16 | 64 |

Why a half, and why these numbers are enough:

- **The other half always stays** for whoever calls the entry directly — external MCP clients, operators, the
  load balancer's checks (which have their reserve besides). A cap of the whole total would let the console's
  traffic, or somebody flooding the console, shut them out.
- **It is above what the console's host can open.** Its nginx (Ubuntu's package defaults: `worker_processes auto`,
  `worker_connections 768`) holds two connections per forwarded request, so the default instance type (2 vCPU)
  can have at most about 768 requests in flight towards the entry, fewer in practice because the console's own
  pages and API use the same workers. On the larger type (4 vCPU) the entry's 1000 is the bound that is met first.
- **The memory sizing does not move** (§14.6): it is computed from the totals, which are unchanged. A shared
  address changes who may fill them, not how much there is to fill.
- **Each user is still bound individually** where the entry knows the user: the body shares per user (the
  token's `sub`: 40 MiB and 4 MiB) apply behind a shared address as anywhere.
- What it does not give: per-user fairness for connections. One console user who opens very many streams can
  use up the console's 1000; the entry cannot tell the console's users apart at connection time (it sees the
  host's address, and deliberately trusts no forwarding header from outside). The console's host is where
  that would have to be limited.

The address must be the one the entry's task sees as the peer. With client-IP preservation and the console's host
reaching the entry over its public address, that is the host's own Elastic IP (the host stack's output
`PublicIp`) — **not** the console's address, which belongs to the console's load balancer. If the entry was not
told (the variable is unset, or names another address), the console's users share one ordinary address's 50
connections: the entry logs `connection_refused` with `client_ip`, `scope: "address"`, `cap: 50` and
`shared_address: false` (at most one line per ten seconds, with the number refused since the last line), which is
how to recognise it. A refusal reaches the console's user as nginx's **502**, not the entry's 503: the entry
closes a connection over the cap at once, and nginx, which has already sent its request, reports the closed
connection **(measured with nginx 1.18 in front of the listener, `tests/test_shared_address.py`)**. Not verified:
the address the task actually sees for the console's host in the deployment.

**Not covered by the caps: connections that have not finished the TLS handshake.** They are counted from the
handshake on; before it a connection lasts at most `ENTRY_TLS_HANDSHAKE_TIMEOUT_SECONDS` (10 s) and is bounded
only by the accept rate and the task's file descriptors (4300 such connections from one address against a limit
of 4096 descriptors caused no failure).

**What a legitimate client can meet**: a response is abandoned only if the client takes less than about 48 KiB of
it in 30 s (the largest asset of the web app is 2.8 MB); a request body must average 512 B/s once 5 s have passed
and must be complete within 120 s, so an upload at one byte every few seconds
is answered 408 at 5 s; and while the entry is completely full, a request still being received
may be closed after 2 s to admit a newcomer (at once, if its address holds more than half of its allowance).

What the caps do not stop: holders of valid tokens keeping authenticated streams open
(50 per address), and clients that keep making just enough progress on very many connections.

**The per-address budget of 50 is sized for the validation environment.** Every open streamed answer is a busy,
authenticated connection that is never evicted, so a team behind one NAT address with more than 50 requests in
flight at once gets 503 for the rest until one ends.

## 3. Certificates

| Item | Value |
|---|---|
| Authority | self-signed, EC P-256, `CA:TRUE, pathlen:0`, key usage certificate/CRL signing, 3650 days, CN `COA entry CA ({prefix}-{env}-entry)` |
| Server certificate | EC P-256, SAN = the Elastic IP (IP address entry), EKU server authentication, 397 days |
| Created by | custom resource `Custom::CoaEntryCertificates` (Lambda `{prefix}-{env}-entry-certificates`, Node.js, no third-party code) during the phase-1 deployment |
| Authority's certificate **and key** | Secrets Manager `{prefix}-{env}-entry/ca` — JSON `{"certificate","privateKey","generation"[,"previous":{…}]}`; the only IAM grant on it is the issuing Lambda's |
| Server certificate and key | Secrets Manager `{prefix}-{env}-entry/tls` — JSON `{"certificate","privateKey"}`; the only IAM grants on it are the entry task role's (read) and the issuing Lambda's (write) |
| The Launchpad console's server certificate and key | the same authority and the same custom resource, SAN = the console's address (the address in `launchpad_origin`); Secrets Manager `{prefix}-{env}-entry/launchpad-tls` — JSON `{"certificate","privateKey"}`. Issued together with the entry's on every create and update of the resource, from the first phase-1 deployment on, so a client that imported the CA certificate trusts both origins. The only IAM grant on it in this deployment is the issuing Lambda's (write): the console host reads it with a grant of its own. Stack outputs `LaunchpadTlsSecretArn`, `LaunchpadCertificateNotAfter` |
| CA certificate (public) | SSM String `/{prefix}/{env}/entry/ca-certificate`; also served at `<ORIGIN>/downloads/coa-entry-ca.pem` |
| Fingerprint for users | `EntryCertificate.caFingerprintSha256` (make it a stack output) or `openssl x509 -noout -fingerprint -sha256` on the SSM value |

No private key appears in a template, parameter, output or log: the Lambda writes the keys with `PutSecretValue`,
returns only the CA certificate and, for the authority and each server certificate, a fingerprint and a date, and
logs nothing.

Limits of this protection, stated plainly: access to the two secrets is restricted by IAM grants only (no resource
policy on the secrets, default KMS key), so an account administrator can read them; the authority has no name
constraints and its key lives as long as the certificate. Whoever holds the CA key can impersonate the entry to
every client that imported the CA.

**The authority is never replaced silently.** What each event does:

| Event | Authority | Server certificate |
|---|---|---|
| First deployment (secret empty or holding CloudFormation's generated placeholder) | created | issued |
| Any other update (address, validity, `certificateGeneration`, common name) or a re-run | kept | re-issued |
| `caGeneration` changed | new one created; the replaced one is kept in the secret as `previous` | issued under the new one |
| Rollback of that change, or `caGeneration` set back | the previous one is **restored** (not a third one) | issued under the restored one |
| CA secret holds JSON that is not a usable authority (edited, truncated, key not matching) | **deployment fails**; nothing is written | — |
| CA secret empty on an update | **deployment fails**, unless `caGeneration` changed in that update | — |
| Authority expired (or expires within a day) | **deployment fails** with the instruction to change `caGeneration` | — |

A changed common name alone does nothing; it is used when an authority is next created.

The secret remembers exactly one replaced authority (`previous`, certificate **and private key**, so that a
rollback can issue a server certificate under it again). Two consequences: after a rotation the old authority's
key still exists in the CA secret until the next rotation replaces it — anyone who could read that secret could
already read the current key, so this widens nothing, but the old CA must not be considered destroyed; and
setting `caGeneration` back to a label older than `previous` does not bring that authority back — a new one is
created under the old label. Use a label once.

**After a suspected compromise of the authority's key**, rotating is not enough: change `caGeneration`, deploy,
and then delete the `previous` entry from the CA secret by hand (edit the secret's JSON, keeping `certificate`,
`privateKey` and `generation`), so that the compromised key no longer exists anywhere; a rollback to it is then
impossible, which is the point. A server certificate is
never valid beyond its authority (its validity is shortened if the authority has less left than requested).

Operator actions:

| Goal | How | Effect |
|---|---|---|
| New server certificates (before the 397 days end; the stack outputs below tell when) | give `SCL_ENTRY_CERTIFICATE_GENERATION` (context `entry_certificate_generation`) a value not used before and deploy phase 1 | same CA, so users keep their imported file. Both server certificates are issued again: the entry service rolls (new task before the old one stops) because `ENTRY_TLS_CERTIFICATE_FINGERPRINT` changes; the Launchpad host fetches its new one at its next `scripts/host-update.sh` (step 12a) and keeps serving the old one, which stays valid until its own expiry, until then |
| Another Elastic IP | not done in place. The address is the addresses stack's and never changes for an environment; `deploy.sh` refuses a deploy that is given another one than the deployed identity stack has | it would change the issuer (`idp.md` §7), both server certificates and the Launchpad client's redirect URI at once |
| New authority | give `SCL_ENTRY_CA_GENERATION` (context `entry_ca_generation`) a value not used before, **and** `SCL_ENTRY_CA_REPLACE_CONFIRM` the same value, and deploy phase 1 | every browser and MCP client must import the new CA certificate; verifiers that received the CA through `oidcCaEnvironment` need a redeploy; the Launchpad host needs the new CA certificate written to it by hand (below) |
| Repair a damaged CA secret | restore the secret's previous version in Secrets Manager; or, to give the authority up, put any non-JSON text into the secret **and** change `caGeneration` | the second way is a new authority, with the effect above |

There is no automatic renewal: an expired server certificate makes every browser warning permanent and breaks MCP
clients.

**The two generations are deploy variables.** Each is a label of the operator's choosing — 1 to 32 characters, a
letter or digit, then letters, digits, `.`, `_` or `-` (`2`, `2027-11`); anything else is refused at synth — and
`1` when unset. Like every context key they must be on every deploy once set.

| Variable (context key) | Changing it | Asked to confirm |
|---|---|---|
| `SCL_ENTRY_CERTIFICATE_GENERATION` (`entry_certificate_generation`) | issues the entry's and the console's server certificates again from the same authority | no: nobody has to import anything |
| `SCL_ENTRY_CA_GENERATION` (`entry_ca_generation`) | replaces the authority (or restores the one it replaced) | **yes** |
| `SCL_ENTRY_CA_REPLACE_CONFIRM` (not context) | — | the confirmation: the generation that may replace the deployed one |

What the identity stack publishes, for the operator's record and for the checks:

| Output | Value |
|---|---|
| `EntryCertificateGeneration`, `EntryCaGeneration` | the generations the stack is deployed with |
| `EntryServerCertificateNotAfter`, `LaunchpadCertificateNotAfter` | expiry of the two server certificates (they are issued together, so the two dates are within a second of each other) |
| `EntryCaNotAfter` | expiry of the authority. Within a day of it the deployment fails; a server certificate is never valid beyond it |
| `EntryCaFingerprintSha256` | what users compare before importing the CA certificate |

**Replacing the authority is refused unless confirmed.** `scripts/deploy.sh` (every phase, and
`deploy-serve.sh`) compares `SCL_ENTRY_CA_GENERATION` with the deployed stack's `EntryCaGeneration`
(`cn_deploy_config.py`; `1` on both sides when not given or not published) before anything is built or
synthesized. A difference stops the deploy with what it would cost, unless `SCL_ENTRY_CA_REPLACE_CONFIRM` names
exactly the generation asked for. This also catches the variables file that lost its `SCL_ENTRY_CA_GENERATION`
line after a replacement: no value means `1`, which would put the replaced authority back. A first deployment has
nothing to compare. The confirmation may stay in the file afterwards; it confirms that one generation only.
**Limit:** the question is the deploy script's. `cdk deploy` run by hand with another `entry_ca_generation`
replaces the authority without being asked.

What a replaced authority means, component by component:

| Who trusts the CA | After the phase-1 deploy that replaced it |
|---|---|
| Browsers at the entry and at the Launchpad console | warn until the user imports the new CA certificate (`<ORIGIN>/downloads/coa-entry-ca.pem`; compare `EntryCaFingerprintSha256`) |
| External MCP clients, the wiring and acceptance tools, any script given the CA file | fail to connect until given the new file |
| The identity provider (its logout notices to the console) | follows by itself: the task is replaced with the authority's fingerprint and reads the new certificate at start |
| The service runtime of an MCP service identity | follows by itself: it reads the parameter at each token request |
| Verifiers that were handed the CA at deploy time (`oidcCaEnvironment`) | need phase 2 deployed again |
| The Launchpad host | **by hand.** Its copy of the CA (`/etc/ssl/launchpad-entry-ca.pem`, written at first boot) is what its back end verifies the identity provider with and what its nginx verifies the entry with; `host-update.sh` fetches the new server certificate (step 12a) but not the CA. Until the file holds the new CA, nobody can sign in at the console and its data pages cannot reach the entry. Write the value of `/{prefix}/{env}/entry/ca-certificate` to that file, check its fingerprint, run `host-update.sh`, restart the back end and reload nginx (these steps follow from the host scripts; no test runs them) |

## 4. Environment variables

### Entry container (set by `PublicEntry`; names, addresses and ARNs only — no secret value)

| Variable | Value | Without it |
|---|---|---|
| `ENTRY_PUBLIC_ORIGIN` | `<ORIGIN>` | required |
| `ENTRY_LISTEN_PORT` | `8443` | 8443 |
| `AWS_REGION` | deploy region | required |
| `ENTRY_TLS_SECRET_ARN` | ARN of `{prefix}-{env}-entry/tls` | the process refuses to start (no plaintext mode in a deployment) |
| `ENTRY_TLS_CERTIFICATE_FINGERPRINT` | fingerprint of the current server certificate | only there to roll the service on rotation |
| `ENTRY_SSM_PREFIX` | `/{prefix}/{env}/entry` | no backend is ever registered |
| `ENTRY_CA_CERTIFICATE_PARAMETER` | `/{prefix}/{env}/entry/ca-certificate` | CA download answers 404 |
| `ENTRY_SITE_BUCKET` | the site bucket | no public file is served: `/downloads/<file>`, `/questions/…` and `/runtime-config.json` answer 404 (the notice and the CA certificate do not need it) |
| `ENTRY_SITE_DIR` | `/tmp/coa-entry-site` — on the task volume mounted at `/tmp`, the only writable path (the root file system is read-only). **The image must own `/tmp` and declare it with `VOLUME`** (`entry/Dockerfile`): Fargate creates a task volume as root with mode 0755 unless the image declares the mount path, and then gives it the ownership the path has in the image. Without that the task's user (10001) cannot write the site and `/` answers 503. A test ties the Dockerfile to the mount path; `make cn-entry-image-check` runs the image that way | — |
| `ENTRY_IDP_ORIGIN` | `idp.internalOrigin` (`http://idp.<namespace>:8080`). Set only when the deployment brings its own identity provider | nothing exists under `/idp/…`: 404 (a deployment with an external provider, `external-idp.md`) |
| `ENTRY_OIDC_ISSUER` | `<ORIGIN>/idp/realms/platform` (no trailing slash) | `/agentcore/…` answers 503 (fail closed) |
| `ENTRY_OIDC_MCP_AUDIENCES` | `coa-mcp-cli` (comma- or space-separated list): client ids accepted in `aud` on the **MCP endpoint**, the ID token of a person's own MCP client | `/agentcore/mcp/` answers 503. The issuer, the JWKS URI and at least one of this and the console audience must be set together or the process refuses to start |
| `ENTRY_OIDC_CONSOLE_AUDIENCE` | `coa-console`: the audience of the access token the Launchpad console's back end puts on the requests its host forwards (`idp.md` §2b). Accepted for `/api/`, `/agentcore/serve/` and `/files/`, and for nothing else | those three answer 503 for a request that needs a user (fail closed: never "whatever the authorizer takes"). Must not be one of the MCP audiences; needs `ENTRY_IDP_ORIGIN` |
| `ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES` | `launchpad-web`: the clients such a token may have been issued to (`azp`) | required with the audience; the process refuses to start without it |
| `ENTRY_OIDC_CONSOLE_ADDRESSES` | the Launchpad host's own address (`launchpad_host_address`; IP literals): the only source a console token is accepted from | **no console token is accepted at all** — every request of the data pages is 401. The address comes from the addresses stack with the entry's own, so the first phase 1 has it; an environment whose addresses stack has no host address gets none until the address is handed in and phase 1 redeployed |
| `ENTRY_OIDC_USERINFO_URL` | where the identity provider says whether a console token is still good (200 good, 401 not; anything else is no answer, 503): `idp.internalUserinfoUrl` for the bundled provider, asked inside the VPC with the public origin in the forwarding headers; the `userinfo_endpoint` of its discovery document for an external one, asked as it is. `https`, or plain `http` to an internal host (the rule of the JWKS URI). The entry builds no address of its own | required with the console audience unless the check is switched off; the process refuses to start without it |
| `ENTRY_OIDC_ONLINE_CHECK` | `off`: the provider is not asked (its `userinfo` says nothing about a disabled account). A console token is then good until it expires, fifteen minutes at most; the entry logs `console_token_online_check_off` when it starts. `on` or unset: asked. Any other value stops the entry | asked |
| `ENTRY_OIDC_JWKS_URI` | `idp.internalJwksUri` = `oidcSettings.jwksUri` (one configuration value; the port is the identity provider's to choose, 8081 today) | same |
| `ENTRY_OIDC_INTERNAL_JWKS_DOMAINS` | `idp.internalJwksDomain` (the Cloud Map namespace; `tokenVerification.internalJwksDomain`) | a plain-`http` JWKS URL on a host name is refused at start (accepted without it only for `https`, localhost or a private address) — the rule `coa_common.auth` applies to the other verifiers |

Optional tuning (prop `environment`; it cannot replace a variable of the table above, nor
`ENTRY_SHARED_ADDRESSES`, which the construct sets from its prop `sharedAddresses` — §2, "A shared address"):
the limits of §2
(every variable named in its table),
`ENTRY_BACKEND_REFRESH_SECONDS` (60), `ENTRY_SITE_REFRESH_SECONDS` (30), `ENTRY_MAX_AGENTCORE_BODY_BYTES` (1 MiB),
`ENTRY_AGENTCORE_CONFLICT_RETRIES` (4: further attempts after AgentCore's retryable conflict, §6; 0: none),
`ENTRY_AGENTCORE_CUT_RESEND_SECONDS` (30: for how long after an answer ended before its first byte, or after
a first answer that says the session has no environment yet, a request that only reads is sent again, §6; 0:
never, the client gets the error in the stream at once; at most 120),
`ENTRY_AGENTCORE_BODY_BUDGET_BYTES` (**64 MiB**: all `/agentcore/` request bodies in flight together; at least
the per-request limit — §14.6), `ENTRY_AGENTCORE_BODY_USER_SHARE_BYTES` (4 MiB: what one user may have set
aside of it) and `ENTRY_AGENTCORE_BODY_ADDRESS_SHARE_BYTES` (8 MiB: what one source address may),
`ENTRY_REGISTRATION_PER_ADDRESS` (10), `ENTRY_REGISTRATION_TOTAL` (60), `ENTRY_REGISTRATION_WINDOW_SECONDS` (3600; §2, "The registration form"),
`ENTRY_MAX_API_BODY_BYTES` (10 MiB), `ENTRY_MAX_IDP_BODY_BYTES` (**64 KiB**, §14.6), `ENTRY_AGENTCORE_CONNECT_TIMEOUT_SECONDS`
(5), `ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS` (**780**: longest silence inside one streamed answer; a value of 900
or more stops the entry at start, §12),
`ENTRY_API_TIMEOUT_SECONDS` (35), `ENTRY_IDP_TIMEOUT_SECONDS` (30), `ENTRY_SITE_PREFIX` (key prefix inside the site
bucket, none), `ENTRY_LOG_LEVEL` (INFO).

Read by the process but not for a deployment: `ENTRY_LISTEN_HOST` (0.0.0.0), `ENTRY_AGENTCORE_ENDPOINT` (default:
the region's AgentCore data-plane endpoint from the SDK's endpoint rules), `ENTRY_TLS_CERT_FILE` +
`ENTRY_TLS_KEY_FILE` and `ENTRY_SITE_LOCAL_DIR` (local runs, instead of the secret and the bucket),
`ENTRY_ALLOW_PLAINTEXT` and `ENTRY_ALLOW_INSECURE_BACKENDS` (tests only). `PublicEntry` refuses the last two and
any attempt to override a variable it sets.

### Runtimes and callers (set by the stacks from the switch)

| Component | Variables in `iam` mode | Set by |
|---|---|---|
| serve runtime | `AGENTCORE_INBOUND_AUTH=iam`, `JWT_ISSUER_URL`, `JWT_CLIENT_ID` (comma-separated: web and MCP client ids), `JWT_JWKS_URI`, `COA_OIDC_INTERNAL_JWKS_DOMAINS`; `GROUP_CLAIM_NAME` as in stock | `agentCoreRuntimeInboundAuth(…).environmentVariables` (§8), spread last |
| MCP runtime | the same five; `GROUP_CLAIM_NAME` as in stock | the same helper |
| data-layer Lambda | `AGENTCORE_INBOUND_AUTH=iam` | `AGENTCORE_INBOUND_AUTH_ENVIRONMENT` |

Rules every Python component applies (`coa_common.agentcore_inbound.inbound_auth_mode`):

- `iam` and `jwt` (any case) are the two values. Anything else, **including a set-but-empty value**, makes the
  component refuse every request.
- Unset means `jwt` — except in the `aws-cn` partition, where an unset variable is refused: the default deployment
  there cannot use JWT inbound, so absence is a wiring mistake, and reading it as `jwt` would put the stock
  request-body fallback behind an IAM authorizer. An explicit `jwt` is accepted in `aws-cn`, and
  `agentCoreRuntimeInboundAuth` writes it there (§8).
- **In `aws-cn` a runtime never takes the user's identity from the request body**, in either mode
  (`coa_common.agentcore_inbound.requires_verified_identity`): an AgentCore request context without a usable
  identity — no `Authorization` / forwarded header, or one that is not a bearer JWT with a subject, or a forwarded
  token that fails verification — is a 401. In the `aws` partition the stock fallback of v0.3.11 is unchanged
  (a local run of the serve runtime without headers still resolves `profile.userId`). Both partition rules are
  run-time consistency checks, not switches: they select no behaviour, they refuse to act without a verified user.
- **In `iam` mode `JWT_CLIENT_ID` is mandatory on both runtimes.** AgentCore does not check the audience there, so the
  runtime's own check is the only one; without it a token the identity provider issued for another client
  (`admin-cli`, …) would pass. The serve runtime and the MCP server refuse every token when it is missing or empty.
  In `jwt` mode the stock rule is unchanged.

The helpers return nothing for `jwt`; the stacks always pass `iam`.

## 5. SSM parameters and secrets

| Name | Type | Written by | Read by |
|---|---|---|---|
| `/{prefix}/{env}/entry/ca-certificate` | String (PEM, public) | `EntryCertificate` (phase 1) | entry task; the wiring → verifiers' environment if the fallback of `idp.md` §6 is used; operators |
| `/{prefix}/{env}/entry/api-invoke-url` | String | **phase 2** (`registerEntryBackends`) | entry task, every 60 s |
| `/{prefix}/{env}/entry/serve-runtime-arn` | String | **phase 2** | entry task |
| `/{prefix}/{env}/entry/mcp-runtime-arn` | String | **phase 2** | entry task |
| `{prefix}-{env}-entry/tls` | secret | certificate custom resource | entry task (at start) |
| `{prefix}-{env}-entry/ca` | secret | certificate custom resource | certificate custom resource only |

Rules for the three backend parameters: plain `String`; the API value is the invoke URL **with the stage**, `https`,
no query (`https://<api-id>.execute-api.<region>.<suffix>/prod` with private DNS on the `execute-api` endpoint, or
`https://<api-id>-<vpce-id>.execute-api.<region>.<suffix>/prod` when the API lists the endpoint in
`EndpointConfiguration.VpcEndpointIds`; both resolve inside the VPC and need no `Host` or `x-apigw-api-id` header —
the entry strips a client-supplied `x-apigw-api-id`). Runtime values are the runtime ARN (no endpoint suffix), in
the entry's region. An invalid value is treated as absent and logged (`backend_parameter_invalid`).
A new or changed value takes effect within a minute, without a restart.

## 6. AgentCore through the entry

**Two rules, one per route, and neither takes the other's token** (`idp.md` §2 and §2b; `coa_entry/tokens.py`):

| Route | Who calls | Token | Checks |
|---|---|---|---|
| `/agentcore/mcp/` | a person's own MCP client (the proxy) | the ID token of `coa-mcp-cli` | RS256, `kid`, issuer, `aud` contains an `ENTRY_OIDC_MCP_AUDIENCES` value, expiry with 30 s leeway; offline. **The token must name an `email`, and must not say `email_verified: false`** (as the console's gate requires): at the bundled provider an account without an address is an application nobody approved (`idp.md` §8a) |
| `/agentcore/serve/`, and `/api/`, `/files/` (§14) | the Launchpad console's host, forwarding a request of COA's pages for the signed-in user | the access token of `launchpad-web` with the console audience | first the peer address (one of `ENTRY_OIDC_CONSOLE_ADDRESSES`), then the same offline checks with `aud` containing `coa-console`, then `azp` among the authorized parties, `exp − iat` ≤ 900 s, `sub` and `email` present, and last the identity provider's `userinfo` (200 believed for at most 60 s per token; 401 → 401; anything else → 503) |

Request the entry accepts: `POST <ORIGIN>/agentcore/{serve|mcp}/` with `Authorization: Bearer <token of that route>`,
`Content-Type`, `Accept`, and optionally `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`, `Mcp-Session-Id`,
`Mcp-Protocol-Version`. Body ≤ 1 MiB.

What the entry does, in this order: 405 unless `POST` → 503 if token verification is not configured → verify the
token (below); on any failure 401 with `WWW-Authenticate: Bearer error="invalid_token"`, without calling AWS and
without saying anything about the deployment → 503 if the runtime is not registered → build a **new** header set
(nothing is copied from the client except the five headers named above; a client-supplied `HDR` is dropped) → sign
`POST https://bedrock-agentcore.<region>.<suffix>/runtimes/<url-encoded ARN>/invocations?qualifier=DEFAULT` with
SigV4 (service `bedrock-agentcore`, task role); `HDR` is one of the signed headers → relay a 2xx response as it
arrives (no buffering; SSE and JSON both), passing back `Content-Type`,
`X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`, `Mcp-Session-Id`, `Mcp-Protocol-Version`, `x-amzn-RequestId`.

Status codes a client can see: 200 (stream), 400 (bad session header), 401 (token), 405, 408 (request body too
slow), 413, 502 (runtime unreachable; AgentCore answered 401/403 to the *entry's* credentials; or a redirect), 503,
504, and the status of any other failed call. **No body of a non-2xx answer from AgentCore is passed on**, whether
it comes from the service or from the runtime: the client gets `{"message": "The runtime call failed."}` with the
status, `errorType` when AgentCore sent an error-type header, the session id and `x-amzn-RequestId`; the original
body goes to the entry's log (`agentcore_call_failed`). The serve runtime reports its own errors inside a 200
stream, so the web app loses nothing. An MCP client that receives a non-2xx status (for example for an unknown
`Mcp-Session-Id`) gets the status without the JSON-RPC error object; clients act on the status, and the detail is
in the entry's log. This is deliberate: the entry cannot tell a runtime's error body from the service's, and the
service's can name the account and the runtime.

### The one call the entry sends again: AgentCore's retryable conflict

An invocation that AgentCore refuses with **HTTP 409 and `x-amzn-ErrorType: RetryableConflictException`** is
sent again by the entry: up to 4 more attempts (`ENTRY_AGENTCORE_CONFLICT_RETRIES`; 0 turns it off), waiting
0.2, 0.4, 0.8 and 1.6 s — each 20 % more or less at random — and no attempt is begun that would end its wait
later than 5 s after the first. Every attempt is signed anew and carries the same body, the same token header
and the same session headers. Applies to `/agentcore/serve/` and `/agentcore/mcp/` alike.

Why, from AWS:

- The service model of `bedrock-agentcore` (2024-02-28, as shipped in botocore 1.43) lists
  `RetryableConflictException` among the errors of `InvokeAgentRuntime`, HTTP 409, marked
  `retryable: {throttling: false}`. An AWS SDK in its standard retry mode repeats a call that fails with an
  error modelled that way.
- The developer guide, "Invoke an AgentCore Runtime agent", Error handling
  (`https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-invoke-agent.html`):
  *"Occurs (HTTP 409) when a second operation targets a session while the service is provisioning or tearing
  down that session. The message is `Session operation in progress, please retry`. This condition is transient
  and retryable. The window is brief and already-running sessions are not affected. Retry with short
  exponential backoff. The AWS SDKs auto-retry this exception when default retries are enabled. If you disabled
  retries or call the API directly, retry it yourself."*
- In a stock deployment the browser reaches AgentCore through such an SDK. Here the entry makes the call by
  hand, so without this the first question after a few idle minutes fails (two 409s within
  200 ms, the question and one of the page's session calls, both on the user's one runtime session id).

**The limit of that evidence**: AWS does not say in so many words that the refused invocation did not start.
It is implied — the call is refused because the session cannot take an operation yet or any more, the answer
is an error and not the runtime's stream, and AWS has every SDK repeat it — and the entry relies on that
exactly as the SDKs do. A question cannot be answered twice to the client in any case: the retry happens only
on an error answer, of which nothing has been relayed.

What is **not** sent again: any other status; the other 409 (`ConflictException`, or a 409 without the
error-type header); throttling (429); a time-out; a connection that fails; and anything once a 2xx answer has
begun and carried a byte — a stream that breaks or falls silent is never repeated. (An event stream that ends
before its first byte is the one other case: next section.) The retry runs only after the entry has
verified the caller's token and set the body's share aside (§14.6): a request without a valid token is
answered 401 and AgentCore is not called at all, so nothing unauthenticated is held longer by it.

What the client sees: nothing, when an attempt succeeds — the answer simply begins up to about 4 s later. If
the conflict outlasts the attempts, the conflict itself: `409 {"message": "The runtime call failed.",
"errorType": "RetryableConflictException"}` with the session id and `x-amzn-RequestId`. The Playground then
shows its failed answer with the Retry button; the page's session calls treat it as "nothing" silently, as
they treat any failure; an MCP client gets the 409. How long AgentCore's window can be is not documented
beyond "brief"; if it is longer than about 5 s the user has to ask again.

Cost: the request's body stays set aside in the `/agentcore/` budget for up to 5 s more than it would have
(it is at most about 12 KiB for a real request, against a user's share of 4 MiB), and the connection stays
exempt from eviction for that time, as every authenticated request is.

Log: one `agentcore_call_retried` line per further attempt — `request_id`, `runtime` (`serve` / `mcp`),
`attempt`, `wait_ms`, `status`, `error_type`; no body, token, session id or AgentCore text — and
`agentcore_retries` on the request's access line. `agentcore_call_failed` is written only for the answer that
is passed on.

### An answer that ends before its first byte: sent again, or ended with an error the client can read

**What it is.** AgentCore ends a session's environment (microVM) when the session has been idle for the
runtime's idle time (900 s for both runtimes) and when it reaches its maximum lifetime. Measured
(23 sessions): the environment is ended about **912 s** after the session's
last activity, and a request that arrives from about **907 s** on is still given to it. If it has not been
answered by then, the invocation's answer — `200`, `text/event-stream`, already begun — ends with nothing in
it (4 of 4 requests sent 908 to 911 s after the last one). A new environment answered **7 to 19 s** after the
old one had ended; a call sent in between was held by AgentCore until then, or was answered `424`
("Received error (502) from runtime") after about 4 s, or got the empty answer again within 0.4 s. No 409
was seen, but it is what AWS documents for a session that is being torn down.

Nobody behind the entry can repair the empty answer: on
`/agentcore/mcp/` the MCP runtime does send its own call to the question service again
(`mcp-service-identity.md` §5), but a person's MCP session and the question-service session it uses are
always last used at the same moment, so both environments are ended together and the one that would send
again is gone too; on `/agentcore/serve/` there is nobody in between.

**What the entry does.** A `200` event stream that ends, or breaks off, before its first byte is never
passed on as it is. One of two things happens, and in both the client keeps reading the answer it already
began to receive (status 200, the first attempt's headers):

1. **The request is one that only reads: it is sent again** until the session's new environment answers,
   and that answer is relayed. Signed anew, same body, token header and session headers. The first further
   attempt goes out 1 s after the cut (when AgentCore holds it, that is the quickest way to the answer); an
   attempt that meets "no environment yet" — `424`, the retryable 409, for the MCP runtime their JSON-RPC
   forms (next subsection), or an empty answer again — is followed by the next 2 s later, and no attempt is begun later than `ENTRY_AGENTCORE_CUT_RESEND_SECONDS`
   (**30**; 0 turns sending again off; at most 120) after the cut. An attempt that is under way is not cut
   short by that time: it has the connect timeout and the silence limit of any invocation, and no total.
   If every attempt is refused `424` after 4 s, attempts begin 1, 7, 13, 19 and 25 s after the cut: the
   last two at or after the 19 s by which a new environment had always answered.
2. **Any other request**, a further attempt that fails in any other way (another status, any other answer
   that is not an event stream, a connection that fails, silence), or the time running out: **one message in the
   stream's own format** says that the answer was interrupted and to ask again, and the stream is ended
   properly.

| Route | Sent again | Not sent again (message instead) |
|---|---|---|
| `/agentcore/mcp/` | `initialize`, `ping`, `tools/list`; `tools/call` of `list_metrics`, `describe_schema`, `query`, `translate_sparql`, `rag_retrieval`, `graph_traversal` (all six tools read) | any other method or tool, a batch, a body that is not JSON |
| `/agentcore/serve/` | the actions `getRecentSession`, `getSessionHistory`, `listSessions`, `listQueryTraces`, `getQueryTrace`, `translate`, `kbSearch`, `graphTraverse`; a question that is **not** a stream | `createSession`, `deleteSession`, any action not in the list, **a question asked as a stream** (`"stream": true`, the Playground's) |

A tool or action that is added later is not sent again until it is added to the entry's lists on purpose
(`REPLAYED_MCP_TOOLS`, `REPLAYED_SERVE_ACTIONS` in `coa_entry/agentcore.py`; a test compares them with the
MCP server's tool list and the question service's actions).

**What may happen twice, and what may not.** The client has received nothing when the request is sent again,
so it cannot get an answer twice. Nothing is counted per call on either route (the only call counters are
the dedicated MCP service's, taken once per tool call; that service is not behind the entry). No
conversation turn is stored twice: a turn of a Playground conversation is the query-history record of a
streamed question (`query-trace-history.md` §12), and a streamed question is not sent again. What can be left twice is **a record in the
query history**, for a question only (the tool `query`, a question that is not a stream): the question
service writes a query's record when the query has ended, or when it sees its caller go away. In the four
environments that were seen being ended in the middle of a query the log simply stops — no record, no line
about a caller going away — so no second record was ever seen; but AWS does not document that an environment
is always ended like that, so "at most one more record, of the attempt that was cut" is the honest bound.
It is the bound the MCP runtime's own further attempts have (`mcp-service-identity.md` §5).

**Why a streamed question is not sent again.** The same bound applies to it, and there it would show: the
question belongs to a conversation its user is looking at, next to a query history that would list a
question asked once twice. The Playground has a Retry button for exactly this message, so the person
decides. Asking again within the 7 to 19 s it takes the new environment can be answered `424` once more
(the Playground shows "The request failed" with Retry) or be held until the environment is there.

**What the client gets when the request is not answered** (`interrupted_farewell`):

- MCP: `event: message` with `{"jsonrpc":"2.0","id":<the request's id>,"error":{"code":-32000,"message":"The
  answer was interrupted before it finished. Ask again."}}`. A body without one id to answer (a notification,
  a batch) has no such message: the connection is cut, so that the client sees a truncated answer and not a
  complete-looking empty one.
- Question service, a request that asked for a stream: `data: {"type":"error","requestId":…,"timestamp":…,
  "payload":{"error":"StreamEnded","message":"The answer was interrupted before it finished. Ask
  again.","statusCode":503}}` — the type the Playground shows as "interrupted, ask again" with its Retry
  button (the sentence is the key of its translation; a test holds the two together).
- Question service, any other request: `data: {"error":"StreamEnded","message":…,"requestId":…,
  "statusCode":503}`, the flat shape the runtime itself answers such requests with. The console's
  query-history pages show it as a failure with Retry; its session calls treat it as "nothing", as they treat
  any failure.

Only an event stream is treated this way. Any other kind of answer may be empty (a notification is answered
`202` without a body). **Silence is not an end**: an answer that has begun and then says nothing — a runtime
still working on its one event, or stuck — is ended after `ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS` with the
silence message of §2, and is not sent again; a further attempt that is silent from its start ends the
attempts. Once a byte of an answer has been relayed, the first attempt's or a later one's, nothing is sent
again.

What the client sees when it works: nothing but time — the answer begins up to about 20 s later than it
would have (the pages of the console give a call 30 s; a page call that needs longer shows its own
"could not be reached, try again"). Cost: the request's body stays set aside in the `/agentcore/` budget
and the connection stays exempt from eviction for that time, as for the retried conflict above. The
attempts stop when the client goes away.

Log: `agentcore_answer_cut` (warning: `request_id`, `runtime`, `sent_again`), then
`agentcore_answer_cut_recovered` (`attempts`) when a further attempt was answered; `agentcore_call_failed`
for a further attempt that failed in another way (its body goes to the log only). On the request's access
line: `upstream_ended` ("before the first byte"), `agentcore_resends`, `resend_status`, `resend_request_id`,
`resend_error`, and `stream_ended_by` ("interrupted answer") when the message was written. No body, token or
session id.

### A request refused because the session has no environment yet

Two more forms of the same condition.

**How AgentCore says "no environment yet" for the MCP runtime.** For a runtime of the MCP protocol AgentCore
returns its own errors as JSON-RPC errors in an HTTP `200` whose body is JSON, not an event stream (protocol
versions up to 2025-11-25; AWS developer guide, "MCP protocol contract", Error handling): `-32010` for
`RuntimeClientError` — the `424` of the other protocol — and `-32005` for the conflicts, the retryable one
with the message `Session operation in progress, please retry`. Both forms count as "no environment yet"
wherever `424` and the retryable 409 do. Taken for another failure, such an answer to a further attempt would
end the request in "The answer was interrupted" seconds before the new environment comes.

**A request that arrives just after the old environment has ended is not cut.** It is refused as its
**first** answer, 5 to 7 s later: `424` "Received error (502) from runtime" (for the MCP runtime the JSON-RPC
form). Passed on as it is, the client would get that `424` — or, on the MCP route, AgentCore's own sentence
inside a `200`.

One question, `_no_environment_yet` in `agentcore.py`, is asked of every answer:

| When | Counts as "no environment yet" |
|---|---|
| The entry is already waiting for a new environment (after a cut, or after a first refusal) | `424`; `409` with `RetryableConflictException`; on `/agentcore/mcp/` a `200` JSON body that is a JSON-RPC error `-32010`, or `-32005` whose message has "please retry" |
| A first answer | only the refusal that says so itself: `424` whose body has `(502) from runtime`, on `/agentcore/mcp/` the JSON-RPC error `-32010` with that text (and `-32005` "please retry") |

The first row is wide because the cut or the first refusal is the evidence that the environment is being
replaced. The second is narrow because `RuntimeClientError` is also what a runtime's own HTTP error becomes
("Received error (500) from runtime": the request ran) and what a runtime that never became healthy gets;
those stay failures (`424`, "The runtime call failed.").

**What the entry does with a first refusal** — the same as with a cut, from the same list, with the same
pauses and the same time (`ENTRY_AGENTCORE_CUT_RESEND_SECONDS` counted from the first refusal):

1. **The request only reads** (the "Sent again" column above): it is sent again, 1 s after the refusal, then
   2 s after each further one. Nothing has been sent to the client, so the attempt that is answered is
   relayed as any first answer is — its status, its headers, and the cut handling above if that answer in
   turn ends before its first byte.
2. **Any other request**, or the time running out: `200`, `text/event-stream` and one message in the format
   the request's stream would have had (`starting_farewell`) — the shapes of `interrupted_farewell` with the
   error type `RuntimeStarting` and the sentence `The service is starting. Ask again in a moment.` (the
   Playground has it in its catalogue; a test holds the two together). An MCP body without one id to answer
   gets `503` with that sentence as a plain JSON error. Nothing AgentCore wrote is passed on.

A further attempt that fails in another way is answered the way a first attempt's failure is: its status,
"The runtime call failed.", the body in the entry's log only.

To tell the JSON-RPC form the entry reads the first 2,047 bytes of a `200` JSON answer on `/agentcore/mcp/`
before relaying it; what it read is the beginning of what the client gets, byte for byte. An event stream
is never read ahead.

Log: `agentcore_runtime_not_ready` (warning: `request_id`, `runtime`, `sent_again`), then
`agentcore_runtime_not_ready_recovered` (`attempts`) when a further attempt was answered. On the access
line: `upstream_status` is the refusal's, `agentcore_resends` and `resend_status` the attempts', and
`stream_ended_by` is "runtime not ready" when the sentence was written.

### The forwarded header and who verifies what

| Receiver | Reads the user token from | Verification | If absent or invalid |
|---|---|---|---|
| Entry | `Authorization: Bearer` of the client | RS256 only, `kid` required, signature against the JWKS inside the VPC, `iss` equal to `ENTRY_OIDC_ISSUER`, `aud` contains an allowed client id, `exp`/`nbf` with 30 s leeway, non-empty `sub` | 401; no AWS call |
| serve runtime (`iam`) | `HDR` in `context.request_headers` (case-insensitive) | `coa_common.auth.build_token_authorizer(...).verify_claims`: same checks, with `JWT_*` | the entrypoint answers `{"error": "Unauthorized", "statusCode": 401, …}` (a typed `error` event for streaming callers) and runs nothing else; identity is **never** taken from the request body in this mode |
| MCP runtime (`iam`) | `HDR` of the inbound HTTP request | `coa_mcp.auth.claims.extract_caller_identity` as in stock mode, with the audience check mandatory (`JWT_CLIENT_ID`) | `ClaimsExtractionError` on every tool call |
| serve runtime (`jwt`) | `Authorization` | as in v0.3.11 (AgentCore has verified it) | `aws`: as in v0.3.11, including the fallback to identity fields of the request body when the context carries no usable `Authorization` header — with one added refusal (401): a request carrying `HDR`, which only reaches the container when the allow-list was set up for IAM inbound. `aws-cn`: a request context without a usable identity is a 401; the body is never an identity (§4) |
| MCP runtime (`jwt`) | `Authorization` | as in v0.3.11 | as in v0.3.11; `HDR` is ignored (without `Authorization` every tool call fails) |

The entry and the runtimes differ on four token shapes. The entry is the stricter
side in all four, so nothing reaches a runtime that the runtime would refuse; the runtimes' rules are those of
`coa_common.auth` (stock behaviour):

| Token | Entry | serve / MCP runtime |
|---|---|---|
| no `exp` | refused | accepted |
| no `aud` but a `client_id` claim equal to the client id (an access-token shape) | refused | accepted |
| `aud` list containing a non-string | refused | accepted if one member matches |
| longer than 8192 characters | refused | accepted |

None can be produced without the identity provider's signing key, and a caller that goes around the entry (it needs
`InvokeAgentRuntime`) gains nothing from them beyond what the provider signed.

Why `HDR` has this name: AgentCore forwards a custom request header to the runtime only if it is on the runtime's
allow-list, refuses every `x-amz-*`/`x-amzn-*` name except the prefix `X-Amzn-Bedrock-AgentCore-Runtime-Custom-`,
and only that prefix (and `Authorization`) appears in `context.request_headers`. `Authorization` can be allow-listed
only together with a JWT authorizer. Values are limited to 10 KB (the entry refuses tokens above 8192 characters).
Source: AgentCore developer guide, "Pass custom headers to Amazon Bedrock AgentCore Runtime"
(`docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-header-allowlist.html`).

Server-side callers in `iam` mode send the same thing the entry sends: the data-layer Lambda
(`coa_common.agentcore_inbound.invocation_headers`) and the MCP server (`ContextManagerClient._invoke_once_signed`
→ `signed_invocation_headers`) sign with their own role and put the caller's token in `HDR`.

One module holds what the Python callers and receivers share — the mode parser, the header name, the signing of
an invocation: `libs/common/src/coa_common/agentcore_inbound.py`. The entry service (which does not depend on
`coa_common`) and the CDK constructs cannot import it and carry the literal; they are not independent definitions:
`entry/tests/test_logging_and_config.py::test_header_name_is_the_one_the_shared_module_defines` compares the
entry's constant (and signing name) with the module's, and `public-entry.test.ts` compares the constructs' header
and variable names with the module's source and with the entry's. Change the name in the module and both fail.

## 7. IAM per component

| Principal | Statement | Resource |
|---|---|---|
| Entry task role | `ssm:GetParameters` | the four parameters of §5, by exact ARN |
| | `secretsmanager:GetSecretValue`, `DescribeSecret` | `{prefix}-{env}-entry/tls` only |
| | `s3:GetObject*`, `s3:GetBucket*`, `s3:List*` | the site bucket |
| | `bedrock-agentcore:InvokeAgentRuntime` | default: `arn:<partition>:bedrock-agentcore:<region>:<account>:runtime/{prefix}_{env}_*`, because the runtimes do not exist in phase 1. **This pattern also matches any other runtime of the account whose name starts with `{prefix}_{env}_`** (and those of a deployment whose prefix is `{prefix}-{env}`). A request cannot choose the runtime — the ARN comes from SSM only — but the grant is wider than the need. Recommended: `runtimeInvokeGrant: "none"` on `PublicEntry` and, in phase 2, `entry.grantInvokeRuntime(serveArn)` and `entry.grantInvokeRuntime(mcpArn)` (exact ARNs and their endpoints) |
| Entry execution role | image pull, log stream, GuardDuty agent pull | as the other Fargate services |
| Certificate Lambda | `…/ca`: `GetSecretValue`, `DescribeSecret`, `PutSecretValue`, `UpdateSecret`, `UpdateSecretVersionStage`; `…/tls`: `PutSecretValue`, `UpdateSecret`, `UpdateSecretVersionStage` (what CDK's `grantRead`/`grantWrite` give) | the two secrets |
| data-layer Lambda | `bedrock-agentcore:InvokeAgentRuntime` on the serve runtime ARN and its endpoints | already granted in v0.3.11 (`data-layer-stack.ts`); nothing to add |
| MCP runtime role | `InvokeAgentRuntime` and `InvokeAgentRuntimeForUser` on the serve runtime's ARN | `mcp-stack.ts`. Under IAM inbound a grant on `runtime/*` would let the MCP role invoke every runtime of the account |

In the default mode the private API needs no IAM permission from the entry (its methods use the Lambda
authorizer, not `AWS_IAM`); access is by network path and the API's resource policy. In `entry-iam` mode the
entry's role is the only caller the API accepts and needs the grants of §14.

With IAM inbound **every principal in the account that holds `InvokeAgentRuntime` on a runtime can call it** (any
administrator-equivalent role included). That is why the runtimes verify `HDR` themselves. The principals that are
*meant* to hold it are three: the entry task role, the data-layer Lambda, the MCP runtime role.

## 8. What the stacks must do (checklist)

Constructs: `import { EntryAddress, PublicEntry, registerEntryBackends, … } from "../constructs/cn/entry"`.

**Phase 1 (a stack deployed before the API and the runtimes)**

1. `const address = new EntryAddress(this, "EntryAddress", { allocationId, ipAddress })` → `address.origin`,
   `address.ipAddress` (both required: the Elastic IP of the addresses stack, `platform/addresses`; the construct
   creates no resource).
2. `const idp = new SelfHostedIdp(this, "Idp", { entryOrigin: address.origin, … })`.
3. `const entry = new PublicEntry(this, "Entry", { vpc, address, idpOrigin: idp.internalOrigin,
   tokenVerification: { issuerUrl: idp.issuerUrl, clientIds: [idp.oidcSettings.clientId], jwksUri: idp.internalJwksUri,
   internalJwksDomain: idp.internalJwksDomain }, runtimeInvokeGrant: "none" })` (`"none"`: see §7; then item 11a).
4. `idp.allowFrom(entry)` **and** `idp.allowJwksFrom(entry)` (the entry is an `IConnectable`; each call also opens
   the entry's egress to that port). The entry is the **only** component besides the initializer that gets
   `allowFrom` (the provider's main port, where the admin API also lives). Every other verifier gets
   `allowJwksFrom` only.
5. Stack outputs: `address.origin`, `address.ipAddress`, `entry.certificate.caFingerprintSha256`,
   `entry.certificate.serverCertificateNotAfter`, `entry.siteBucket.bucketName`.
6. Network stack: an `execute-api` interface endpoint (`interfaceEndpointService(switches, …EXECUTE_API…)`; private
   DNS on is the simplest, see §5) reachable from the entry task's security group on 443, and the existing
   `bedrock-agentcore` endpoint likewise. `PublicEntry` needs a public subnet and a private subnet with egress in
   one zone (`availabilityZone` selects it).

**Phase 2**

**Items 7–8: the only supported way to wire a runtime's inbound authentication.** Authorizer, header allow-list
and environment come from ONE call and are spread into the runtime together:

```ts
import { agentCoreRuntimeInboundAuth, assertRuntimeInboundAuthConsistent } from "../constructs/cn/entry";

new bedrockagentcore.Runtime(this, "AgentCoreRuntime", {
  …,                                            // no authorizer, allow-list or environment here
  ...agentCoreRuntimeInboundAuth({              // spread LAST
    issuerUrl,                                  // public issuer
    allowedAudience: [clientId, mcpClientId],   // serve; [mcpClientId] for the MCP runtime
    jwksUri: props.jwksUri,                     // oidcSettings.jwksUri; required for "iam"
    internalJwksDomain: props.internalJwksDomain,
    environmentVariables: { …existing },        // the runtime's own variables go IN; they come back merged
  }),
});
```

- `jwt` returns exactly the stock wiring (`usingJWT(discovery, undefined, allowedAudience)`, `["Authorization"]`, no
  added variable), so the commercial template does not change — except in `aws-cn`, where it adds
  `AGENTCORE_INBOUND_AUTH=jwt`, because the runtime code refuses to run there without an explicit mode. `iam`
  returns `usingIAM()`, the allow-list `[HDR]` and `AGENTCORE_INBOUND_AUTH`, `JWT_ISSUER_URL`, `JWT_CLIENT_ID`,
  `JWT_JWKS_URI`, `COA_OIDC_INTERNAL_JWKS_DOMAINS`. It throws at synth without a partition, without an audience
  (a blank one or one containing a comma counts as none), without a JWKS URL for `iam`, and when the caller's own
  variables set `AGENTCORE_INBOUND_AUTH`.
- The returned `environmentVariables` already contain the runtime's own. Do not write
  `{ ...auth, environmentVariables: {…} }`: that drops the mode (the assertion below and the runtime both refuse
  the result).
- Do not write `usingIAM()`, an allow-list or `AGENTCORE_INBOUND_AUTH` by hand anywhere. A runtime with an IAM
  authorizer whose code still expects AgentCore to have verified a user is the one dangerous state of this design;
  the run-time guards (§4, §6) catch it in `aws-cn`, the helper prevents it.
- In the stack's jest test:
  `assertRuntimeInboundAuthConsistent(Template.fromStack(stack), { partition: switches.partition })`.
  It checks every `AWS::BedrockAgentCore::Runtime` of the template — IAM authorizer ⇔ allow-list exactly `[HDR]` ⇔
  mode `iam` with issuer, JWKS URL and at least one non-blank audience; JWT authorizer ⇔ allow-list exactly
  `["Authorization"]` ⇔ no mode variable in `aws`, `AGENTCORE_INBOUND_AUTH=jwt` in `aws-cn`; and in `aws-cn`
  `AWS_REGION` on every runtime (the stock stacks set it; the runtime code derives its partition from it) — reports every problem with the resource's logical id, and fails on a template without a runtime.
- AgentCore reference for the allow-list: developer guide, "Pass custom headers to Amazon Bedrock AgentCore
  Runtime": `x-amzn-*` names are refused except the prefix of `HDR`, and `Authorization` "requires the agent runtime
  to be configured with a customJWTAuthorizer".

7. Serve runtime (`serve-stack.ts`): the block above with `allowedAudience: [clientId, mcpClientId]`;
   `idp.allowJwksFrom(agentCoreSg)` — the JWKS-only port, **never** `allowFrom`.
8. MCP runtime (`mcp-stack.ts`): the block above with `allowedAudience: [mcpClientId]` (its `JWT_ISSUER_URL` /
   `JWT_CLIENT_ID` lines may stay; the helper's values, spread last, are the same); `idp.allowJwksFrom(mcpSg)` (its
   egress is 443-only in stock); narrow its `InvokeAgentRuntime` grant (§7).
9. data-layer Lambda (`data-layer-stack.ts`, `environment`): `...AGENTCORE_INBOUND_AUTH_ENVIRONMENT`.
   Its role already has `InvokeAgentRuntime`. (If this is forgotten the Lambda refuses in `aws-cn`, and elsewhere
   sends a bearer token that an IAM runtime rejects: it fails closed.)
10. API (`api-stack.ts`): `EndpointConfiguration.Types = ["PRIVATE"]` with
    `VpcEndpointIds` if private DNS is off; resource policy allowing `execute-api:Invoke` only with
    `aws:SourceVpce` = the endpoint. `allowedOrigin` = `address.origin` (see item 12).
11. Register the backends: `registerEntryBackends(this, "EntryBackends", { apiInvokeUrl: api.url (without a trailing
    slash is fine, with one too), serveRuntimeArn, mcpRuntimeArn })` — may be called from different stacks, one
    value each.
    11a. With `runtimeInvokeGrant: "none"` (item 3): `entry.grantInvokeRuntime(serveRuntimeArn)` and
    `entry.grantInvokeRuntime(mcpRuntimeArn)`. Until then `/agentcore/…` answers 502.
12. `app.ts`: `allowedOrigin = address.origin`, passed to `StorageStack`, `SourcesStack`, `MetricServiceStack`, the service
    stacks' `ALLOWED_ORIGIN` and the API's gateway responses. This is what gives the three buckets of §10 their rule.
13. Public files (`entry-files-stack.ts`, the stack named `<prefix>-<env>-web`, the name of the stack that
    publishes the web application in stock): they go into the entry's bucket:
    `new s3deploy.BucketDeployment(…, { destinationBucket: entry.siteBucket, prune: true, exclude: ["questions/*"],
    sources: [Source.asset(Paths.mcpProxyBundle), Source.jsonData("runtime-config.json",
    { ...buildRuntimeConfig({...}), ...entryRuntimeConfig() })] })`. `Paths.mcpProxyBundle`
    (`packages/mcp-proxy/bundle`) is written by the `coa-mcp-proxy` build and holds
    `downloads/coa-mcp-proxy-src.zip` and its `.sha256`. Pruning removes whatever else is in the
    bucket; `questions/` is an operator's and is neither uploaded nor pruned.
    Keep `stage`, `region`, `serveRuntimeArn` and `mcpRuntimeArn` in the file: the acceptance runner
    (`e2e-cn/lib/cmd.py`, `deployment_mismatch`) refuses an address whose file does not name the deployment it was given.
14. Do **not** grant `InvokeAgentRuntime` on the two runtimes to anything but the entry task role, the data-layer
    Lambda and the MCP runtime role, and narrow the MCP role's stock `runtime/*` grant (§7).
15. API stage WAF (`api-stack.ts`, the rate-based rule, 2000 requests / 5 min per IP): behind the entry every
    request has the entry task's address as source. Key the rule on the forwarded address
    (`forwardedIpConfig: { headerName: "X-Forwarded-For", fallbackBehavior: "MATCH" }` with
    `aggregateKeyType: "FORWARDED_IP"`) or raise/disable it for `load-balancer`; otherwise all users share one
    bucket. The entry overwrites `X-Forwarded-For` with the caller's address (client copies are dropped), so the
    header is trustworthy on this path. The same applies to anything else that keys on `$context.identity.sourceIp`.
    This depends on client-IP preservation staying enabled on the entry's target group: if it is turned off (the
    fallback of §13 #2), the address the entry writes into `X-Forwarded-For` is the load balancer's, the rule keys
    on one address again, and the entry's own per-address connection cap must be raised (§2).
16. Security groups whose members must reach `<ENTRY_IP>:8443` (only if a verifier is configured with the public
    JWKS address instead of the internal one — not the default): egress 8443.

## 9. runtime-config keys per mode

The file at the entry (`/runtime-config.json`) is the deployment's description. No page reads it there: the
console's host writes its own file for the data pages (`launchpad/infra/ec2/data-pages.sh`). Its readers are
tools: the acceptance runner asks it which deployment an address is and where the endpoints are
(`e2e-cn/lib/oidc.py`).

| Key | `cloudfront` (stock) | `load-balancer` |
|---|---|---|
| `region`, `stage`, `version`, `graphSourcesEnabled`, `serveRuntimeArn`, `mcpRuntimeArn` | as in stock | as in stock |
| `authority` | Cognito / external issuer | `<ORIGIN>/idp/realms/platform` (absolute: it is compared with `iss`) |
| `clientId` | as in stock | not used by the pages: they do not sign in at the identity provider (the console's back end holds the token). The MCP page shows the proxy's client, `coa-mcp-cli` (SSM `/{prefix}/mcp-client-id`) |
| `apiEndpoint` | execute-api URL or API domain | `/api` |
| `agentCoreEndpoint` | absent → `https://bedrock-agentcore.<region>.<suffix>/runtimes/…` | `/agentcore/serve/` |
| `mcpEndpoint` | absent → derived as above | `/agentcore/mcp/` |
| `entryCaCertificateUrl` | absent | `/downloads/coa-entry-ca.pem` |

`entryRuntimeConfig()` returns the four `load-balancer` values. A value starting with one `/` is resolved against
`window.location.origin` when the file is loaded; an absolute URL is accepted in the three keys stock does not have only if it is
of the page's own origin (or `http://localhost` when the page itself is served from localhost, i.e. local
development); anything else there is ignored. Redirect URI (`<origin>/authenticate/`) and post-logout URI (`<origin>/`) come from
`window.location.origin`, port included.

The entry sends no policy for a web application (it serves none); the policies of its own two kinds of
response are in §2.

There is no AgentCore Memory: the web app needs no change. `getRecentSession` and `getSessionHistory`
answer from the query trace history with the caller's own turns of the session (`query-trace-history.md` §12),
so a reloaded Playground shows its conversation again and the next question is a follow-up. With the
trace history switched off they answer without messages.

## 10. S3 from the browser: buckets and CORS

The browser reaches three buckets through presigned URLs. Their rules already exist in v0.3.11; the only value that
must change is the origin. **The origin is the Launchpad console's** (`launchpad_origin`,
`https://<LAUNCHPAD_IP>:<port>`, with the port): COA's pages are routes of that console and load from its address,
so that is the origin a presigned upload is sent from. One origin, never `*`, and not the entry's as well: the
entry's root is only a notice and serves no page that uploads. `bin/app.ts` hands that origin to every stack as
`allowedOrigin`; `test/cn-wiring.test.ts` pins the three rules. In this deployment the **uploads** are what
uses these rules: downloads are one-time tickets (`/files/<ticket>`, §14), fetched from the page's own origin,
not presigned `GET`s. Not verified against S3 itself.

`<ORIGIN>` in the table below stands for that origin.

| Bucket (stack file) | Presigned by | Browser request | CORS rule needed |
|---|---|---|---|
| ontology artifacts `{prefix}-{env}-ontology-artifacts-{account}` (`storage-stack.ts`) | `coa_ontology/dynamo_store.py`, `catalog/routers/ontologies.py` | `PUT` with `Content-Type` and `If-None-Match: *`; `GET` (Turtle, JSON) | origins `[<ORIGIN>]`, methods `GET, HEAD, PUT`, headers `*`, expose `ETag, Content-Length, Content-Type`, max age 3600 |
| sources data (`sources-stack.ts`, `SourcesDataBucket`) | `coa_sources/api/document_routes.py` | `PUT` with `Content-Type` | origins `[<ORIGIN>]`, methods `PUT`, headers `Content-Type`, max age 3600 |
| metric OSI (`metric-service-stack.ts`) | `coa_metrics/api/get_osi_upload_url.py`, `export_osi.py` | `PUT` with `Content-Type: application/x-yaml`; `GET` | origins `[<ORIGIN>]`, methods `PUT, GET`, headers `Content-Type`, max age 3600 |

All three take the origin from the stack prop `allowedOrigin` (checklist item 12); `entryCorsRule(origin, methods,
{allowedHeaders, exposedHeaders})` builds such a rule if a bucket is defined elsewhere. Presigned hosts in Ningxia are
`<bucket>.s3.cn-northwest-1.amazonaws.com.cn` (and the path-style host).

## 11. Connecting an external MCP client

1. Get the CA certificate from the administrator (the value of SSM `/{prefix}/{env}/entry/ca-certificate`), or
   download it in a browser from `<ORIGIN>/downloads/coa-entry-ca.pem` (the console's MCP page links it). A file
   fetched over a connection that cannot be verified yet proves nothing by itself: before using it, compare
   `openssl x509 -in coa-entry-ca.pem -noout -fingerprint -sha256` with the fingerprint the administrator publishes
   (stack output, or the same command on the SSM value).
2. Build the proxy (`packages/mcp-proxy`, or the source zip on the console's MCP page, which is
   `<ORIGIN>/downloads/coa-mcp-proxy-src.zip`). Node.js 18+ and `uv`.
3. Client configuration (the MCP page shows it pre-filled):

   ```json
   { "mcpServers": { "coa": { "command": "node", "args": ["/abs/path/coa-mcp-proxy/dist/index.js"],
     "env": { "SCL_CLIENT_ID": "coa-mcp-cli",
              "SCL_ISSUER": "<ORIGIN>/idp/realms/platform",
              "SCL_RUNTIME_URL": "<ORIGIN>/agentcore/mcp/",
              "SCL_CA_FILE": "/abs/path/coa-entry-ca.pem" } } } }
   ```

   `SCL_CA_FILE` is resolved to an absolute path before it reaches the bridge, so no value of it (a file named
   `off`, `false`, …) can be read as "do not verify".

   No AWS credentials and no SSM access are needed.
4. First tool call: the proxy fetches `<issuer>/.well-known/openid-configuration` (trusting the CA file), opens the
   browser at the authorization endpoint (Authorization Code + PKCE, redirect `http://localhost:9876/oauth/callback`,
   scopes `openid email profile`); the browser shows its certificate warning once. The proxy exchanges the code,
   caches the refresh token in `~/.scl/tokens.json`, and starts `uvx mcp-proxy==0.13.3 --transport streamablehttp
   --verify-ssl <CA file> <ORIGIN>/agentcore/mcp/` with the ID token in that process's environment
   (`API_ACCESS_TOKEN`, which the bridge sends as `Authorization: Bearer`). The token is never an argument: a
   command line is readable by every account of the machine.
5. Every MCP request is then a `POST` to `<ORIGIN>/agentcore/mcp/` with the ID token; the entry verifies and signs.
   Verification is never disabled anywhere in this chain, and no option exists to do so.

A client that speaks streamable HTTP itself can skip the proxy: `POST <ORIGIN>/agentcore/mcp/` with
`Authorization: Bearer <ID token>`, trusting the CA file. The ID token lives 60 minutes (`idp.md`); the proxy
obtains a new one at each start through the refresh token.

**A caller without a user** (another product's AgentCore Gateway) does not come through the entry at all. It
invokes a separate *service runtime* directly with its own IAM role; that runtime is not registered with the
entry and the entry's role has no permission on it. See `mcp-service-identity.md`.

## 12. Operations

- The entry is a **single point of failure** by design of the verification environment: one load balancer node,
  one zone, one task. A failed task is replaced by ECS (about a minute); a zone outage takes the whole deployment
  offline. The identity provider and the API keep running, but nothing can reach them from outside.
- Logs: `/ecs/{prefix}-{env}-entry`, one JSON object per line. Request lines: `request_id`, `client_ip`, `method`,
  `path` (never the query string), `route`, `status`, `duration_ms`, and where they apply `upstream_status`,
  `upstream_request_id` (AgentCore's), `user` (the token's `sub`), `auth_failure`, `refused`, `backend_missing`,
  `client_disconnected`, `client_closed`, `carried`.
  **`status: 499` with `client_closed: true` is a request whose client closed the connection before the answer**
  (a page change in the browser aborts the requests of the page left behind): nothing was sent, 499 is only
  what is logged, and it is not a failure of the entry — do not count it with the 5xx. On a write to `/api/` the line also has `carried: true` when the request went on
  without its client (§14.1), and a second line `write_finished_without_client` follows with the same
  `request_id`, `forwarded` (whether the API was called), `upstream_status`, and `ended` when it was not
  (`refused 403`, an exception's class). `carried: false` with `refused: "too many writes going on without
  their client"` means the bound of §14.4 was reached and the write was dropped with its client.
  No header value is ever logged. Other events: `entry_started`, `backends_changed`, `backend_parameter_invalid`,
  `backend_parameters_unreadable`, `site_synced`, `site_sync_failed`, `agentcore_call_failed`,
  `agentcore_call_retried` (§6),
  `connection_timed_out`, `body_budget_exhausted`.
- `503` on `/api/` or `/agentcore/…` ("not been registered"): the parameter named in the request's log line
  (`backend_missing`) is missing or invalid (phase 2 not deployed, or a wrong value). `503` on `/agentcore/…` with
  "signing keys are not reachable": the entry cannot fetch the JWKS (`idp.allowJwksFrom(entry)` missing, or the
  identity provider is down). `404` on `/runtime-config.json` or on the MCP proxy's download: the entry has no
  copy of the public files. Either the site bucket does not have them (phase 2 not deployed; the log has no
  `site_synced` and no `site_sync_failed`), or the copy failed: `site_sync_failed` every 30 s, with `stage`
  (`list`: reading the bucket; `write`: copying it to the task's volume), `aws_error` when S3 refused
  (`AccessDenied`: the task role's access to the site bucket), and for a local failure `errno`, `site_dir` and
  `path` (`site directory`, `a copy below the site directory`, `a file of the site`). `errno: EACCES` on
  `path: site directory` means the task volume at `/tmp` is not writable by the task's user — see the note on
  the volume below. No object key, bucket name or exception text is logged. `503 Too many connections`: a
  connection cap of §2 was reached while every connection that could make room was busy (`connection_evicted` in
  the log is the ordinary case, where room was made). A `502` or another failure status on `/agentcore/…` with "The runtime call failed": look for
  `agentcore_call_failed` in the log, which has AgentCore's own text (role permissions — e.g. `grantInvokeRuntime`
  not called — a runtime that is not IAM-inbound, a wrong ARN, throttling).
- `503` with `"code":"EntryBusy"` and `Retry-After: 2` on `/api/` or `/agentcore/…` is **not an outage**: the
  request bodies in flight had used up their budget (§14.6) and the caller is asked to come back. Look for
  `body_budget_exhausted` in the log (it says which budget, how much was held and asked, and how many refusals
  there have been since the task started) or at the metrics `ApiBodyBudgetRefusals` /
  `AgentCoreBodyBudgetRefusals` in the CloudWatch namespace `{prefix}-{env}-entry`. A few are a burst of large
  uploads; a steady stream is either somebody holding large bodies on purpose (the access lines of the requests
  that were *served* at that time name the `user`) or a budget too small for the use
  (`ENTRY_API_BODY_BUDGET_BYTES`, `ENTRY_AGENTCORE_BODY_BUDGET_BYTES`; mind the task's memory, §14.6).
- `429` with `"code":"EntryCallerBusy"` is for one caller only: that user, or that source address, already has
  its share of a body budget set aside (large uploads or questions still in progress). Everybody else is
  served. `body_share_exhausted` in the log says which budget and whether it was the user's or the address's
  share; metrics `ApiBodyShareRefusals` / `AgentCoreBodyShareRefusals`. Many users behind one address (an
  office) meeting the address's share is a reason to raise `…_ADDRESS_SHARE_BYTES`.
- The task has 4096 MiB (`memoryLimitMiB`). The sum of what clients can make the entry hold with the default
  limits is in §14.6; raising a connection cap, a body cap or a budget changes that sum. **If the task does run
  out of memory** the container is killed (ECS: `OutOfMemoryError: Container killed due to memory usage`, exit
  code 137, in the stopped task's reason) and ECS starts a new task; until that one passes its health checks
  the load balancer's only target is unhealthy and every connection fails — about a minute, for everybody, with
  all answers in progress lost. The log simply stops: there is no last line. `MemoryUtilization` of the service
  in CloudWatch shows the climb.
- `connection_evicted` has a `state`: `idle` (a parked keep-alive connection), `stalled` (a request not
  received, or an answer not read), `new` (a connection that had not sent a request yet). Many `new` evictions
  from a few addresses are connections being opened and held without a request.
- Under attack or load: the limits of §2 are per task; lower `ENTRY_HEADER_TIMEOUT_SECONDS` /
  `ENTRY_KEEPALIVE_TIMEOUT_SECONDS`, lower `ENTRY_MAX_CONNECTIONS_PER_ADDRESS`, or restrict `allowedCidrs`. There is
  no request-rate limit and no WAF in front of the entry (a network load balancer cannot carry one).
- A change of the public files is picked up within 30 s of the bucket changing; no restart. The notice at `/`
  changes only with the entry's image.
- Long answers: the entry sets TCP keep-alive (60 s) on client connections, which keeps the load balancer's flow
  alive through quiet periods.
- **A silent answer is ended by the entry after 780 s, with an error the client can read.** AgentCore gives
  up on an invocation that has been silent for somewhere between 780 s and 900 s (measured: a write
  after 783 s of silence arrived; one after 903 s was lost) **and does not tell the caller**: the connection
  stays open and silent. So the entry's own limit has to come first. 780 s is the longest silence measured to
  survive — the latest moment at which the entry still knows the stream is alive; anything from 781 s to 899 s
  is unmeasured, and at 900 s it is too late. `ENTRY_AGENTCORE_IDLE_TIMEOUT_SECONDS` may be lowered; **a value
  of 900 or more is refused at start.** What the client gets when the limit is reached:
  - serve runtime (`text/event-stream`): a last event
    `data: {"type":"error","requestId":<the question's>,"timestamp":…,"payload":{"error":"TimeoutError","message":"The answer stopped arriving and was ended after 780 seconds of silence. Please ask again.","statusCode":504}}`
    and a proper end of the stream. The Playground shows it as a failed answer with a Retry button: in English
    the sentence above, in Chinese the catalogue's wording for "Query resolution timed out" with that sentence as
    detail;
  - MCP runtime (`text/event-stream`): a last `event: message` carrying the JSON-RPC error
    `{"jsonrpc":"2.0","id":<the request's id>,"error":{"code":-32000,"message":…}}`. For a body without one id
    to answer (a notification, a batch) and for an answer that is not an event stream there is no such message:
    the connection is cut, which a client sees as a truncated body, never as a complete answer;
  - a runtime that has not started to answer at all: `504 {"message":"The runtime did not answer in time."}`.

## 13. What only a real deployment can prove

| # | Check | Notes |
|---|---|---|
| 1 | Port 8443 on the Elastic IP is reachable from the internet in Ningxia | |
| 2 | A network load balancer with a security group and client-IP preservation to a Fargate IP target accepts the flow, and the task's group may name the load balancer's group as source | fallback: `allowedCidrs` on the task group, or no load-balancer group. Turning preservation off has the consequences of §8 item 15 |
| 3 | AgentCore delivers `HDR` to the container (and in which case) with IAM inbound and `PlatformVersion=V2` in `cn-northwest-1`; `usingIAM()` is accepted there; which headers and context fields the container receives under IAM inbound (is there a dependable "IAM-invoked" marker); the shape of AgentCore's error answers | |
| 4 | SigV4 `InvokeAgentRuntime` from the entry through the `bedrock-agentcore` VPC endpoint streams; first-byte and idle timing through NLB → entry → AgentCore for an answer of several minutes | |
| 5 | The private API answers through the `execute-api` endpoint at the URL written to SSM, with the Lambda authorizer receiving `Authorization` | |
| 6 | Runtimes in VPC mode resolve `idp.<namespace>` and reach the JWKS-only port | |
| 7 | Browser PUT/GET to S3 presigned URLs from `<ORIGIN>` with the CORS rule carrying the port | |
| 8 | Browsers accept the certificate after one warning and keep the exception across the OIDC redirects; `crypto.subtle` (PKCE) is available on an `https://<IP>:8443` origin with a certificate exception | |
| 9 | Node 18+/Python (`mcp-proxy`) accept the CA file and the IP-address SAN | |
| 10 | Lambda `nodejs22.x` and the CDK provider framework run in `cn-northwest-1` (certificate custom resource) | |
| 11 | The image builds on the deployment host (`public.ecr.aws` base image, PyPI) and Fargate X86_64 is available | |
| 12 | MCP session behaviour through the entry with a real client (`Mcp-Session-Id` round trip, 405 on `GET`) | |
| 13 | After some minutes without a question, the first Playground question is answered without an error; the entry's log shows `agentcore_call_retried` for it if the session had to be provisioned, and how many attempts and how long it took (so the 5 s cap of §6 can be judged against the real window) | |

## 14. API authentication by the entry, and downloads by ticket (`entry-iam` mode)

Contract: `interfaces/api-auth.md` (backend half; this section is the entry's side of it).
Everything in this section applies only when the entry runs with `ENTRY_API_AUTH=entry-iam`. With the variable
unset (or `passthrough`) the entry is exactly the one of §1–§13: `/api/` passes `Authorization` through to the
API's Lambda authorizer, `/files/` answers 404, none of the parameters below is read, and none of the code
described here runs. The entry never looks at the partition to choose; the identity stack passes `entry-iam`.

### 14.1 What the entry does for `/api/<rest>`

1. **Route.** Method and path are matched against the API's routes; path parameters are the raw segments, not
   decoded, not re-encoded. No route → 404 `{"message":"Not found"}`, nothing called. A method the API has no
   route for (`HEAD`, for example) is such a 404.
2. **`GET /health` and every `OPTIONS`** (mock integrations): signed and forwarded without asking the authorizer
   and without the two headers.
   Everything that can be refused from the request head alone is refused first, in this order: no route (404),
   a query parameter named `X-Amz-…` (400), a parameter missing (503), a declared `Content-Length` over 10 MiB
   (413), no `Authorization` (401), an `Authorization` over 8192 bytes (431), and then **the console gate**
   (§6, `idp.md` §2b): the token must be the one the Launchpad console's back end forwards, from the console
   host's address, still good at the identity provider — else 401 `{"message":"Unauthorized"}` (or 503
   `{"message":"Service unavailable"}` when the keys or the provider cannot be had, or the entry was not told the
   console audience). Only then is the authorizer asked, with the same token. **Nothing is read from the socket
   for a request body before the authorizer has allowed the request** (what a refused client goes on sending is
   taken off the socket and thrown away, §14.6). **One exception: the body of a
   write that has already arrived completely is taken out of the HTTP layer's buffer before the authorizer is
   asked** — before the `Authorization` header is even looked at — because it cannot be had once the client
   has gone (next point). Nothing is read from the socket for it. **It is reachable without a valid token**:
   any `POST`, `PUT`, `PATCH` or `DELETE` to a path that matches an API route, with a garbage token or none (taken,
   then dropped with the 401; a token the console gate admits and the authorizer denies: with the 403). **How much**: whatever the HTTP layer
   had buffered. It pauses reading at 128 KiB, but that is a mark, not a ceiling — the read that crosses it is
   kept: a body of 160,000 bytes sent in one write was taken whole (130,000 too; 200,000 and more were not),
   and the theoretical bound is the mark plus one read. For a client that is still connected this is not new
   memory: the same bytes sat in the connection's buffer while the authorizer was asked. What is new is only
   that after the client has left they are held by a task that the connection caps no longer reach, outside
   the body budget, until the authorizer answers (10 s at most) — §14.6.
   **A write is carried through without its client.** For `POST`, `PUT`, `PATCH` and `DELETE` the entry goes on
   — authorizer, then the API — if the client closes the connection after its request has arrived, as API
   Gateway alone would: a user who clicks "Approve" and changes page within the authorizer's round trip
   (200–400 ms) would otherwise lose the write without a trace. Every check and limit applies as if the client were
   there: nothing is forwarded that the authorizer did not allow; the body budget and shares hold and are given
   back; the API's 35 s limit ends it. **A body that had not arrived completely when the client left is not
   forwarded** (it cannot be: the rest will never come); the request ends there. Reads (`GET`) are dropped
   with their client. A request without a client holds no connection, so their number has its own
   bound (§14.4: 128 in all, 16 per source address); beyond it a write is dropped with its client.
   **Limits of this**:
   - When the entry task stops (every deployment rolls the one task), a write still going on without its
     client is given `ENTRY_API_DETACHED_DRAIN_SECONDS` (5 s) to finish before the entry closes its outgoing
     connections — after requests of clients that are still connected have held the stop for **twice**
     `ENTRY_SHUTDOWN_TIMEOUT_SECONDS` (10 s; below); what has not finished by then is cancelled and lost with
     the task, and the log says so
     (`write_finished_without_client` with `ended: cancelled`, and one line `writes_without_client_at_stop`
     with the counts). After that point nothing is carried (`carried: false`, `refused: "the entry is
     stopping"`). **The arithmetic of a stop**: the task definition sets no stop timeout, so ECS gives the
     task 30 s between SIGTERM and SIGKILL. The HTTP library applies its shutdown wait twice to every
     connection with a request in progress — it waits that long for the handler to finish, then marks the
     request's body as cancelled (which stops only a handler that is reading a body), waits that long again,
     and only then cancels the handler — so a request waiting for the authorizer, the API or a stream holds
     the stop for 2 × 10 s; then come the 5 s. **2 × 10 + 5 = 25 s of the 30** (measured with shortened
     settings: 2 × T + drain to within a few tenths of a second). With the library's default of 60 s
     the task would be killed before its cleanup whenever a request is in progress. So
     **a long `/agentcore/` answer is cut 20 s after the task is told to stop** — by the entry, as a truncated
     stream — instead of at the kill; with one task that cannot be avoided at a replacement. Raising either
     variable needs `stopTimeout` on the container raised with it; `ENTRY_SHUTDOWN_TIMEOUT_SECONDS=0` is
     refused (to the library zero means no limit).
   - The 128 and the 16 per address can be filled by anyone — an authorized user from eight addresses
     with slow calls, or unauthenticated requests from eight or more addresses that keep sixteen slots each
     busy for the authorizer's latency. Everybody else's abandoned write is then dropped with its client
     and logged (`carried: false`); nothing is exhausted. There is no per-user bound on these slots.
   - The figure for a body taken early is the one above (about 160,000 bytes measured), not "128 KiB".
   - Two ways a write the client believes it sent is still lost: a body larger than what the HTTP
     layer had buffered when the client left (200,000 bytes written in full, client gone 0.3 s later:
     not forwarded — behind API Gateway alone it would have completed; console writes are small JSON); and
     a client that closes in the same instant its request arrives, before the handler has started (by reading
     the HTTP library, not tested).
   - A second request sent on the same connection behind a carried one (pipelining) is dropped without
     a log line.
3. **Authorizer.** `lambda:InvokeFunction` (`RequestResponse`) on the function in `authorizer-function-arn`, with
   the REQUEST event of `api-auth.md` §3 and the user's `Authorization` value verbatim (of two such headers, the
   first — the same one the handler is given). Nothing is cached: every request asks again. The answer is read
   to its end, in however many pieces it arrives, up to 256 KiB. **An Allow counts only if its `Resource`
   covers the method ARN the authorizer was asked about** (`*` and `?` wildcards; a string or a list) **and the
   statement has no `Condition` or `NotResource`.** This is stricter than `api-auth.md` §3 step 3, which looks at
   effect and action only; API Gateway evaluates the policy against the method ARN, and the stock authorizer
   returns `<api>/<stage>/*`, which covers every method.
4. **Body.** A body on a `GET` or `DELETE` is refused (400): the API model gives none of those operations one,
   and a route every signed-in user may call is not a place to park a body. (`POST`, `PUT` and `PATCH` take one
   even where the model has none: clients send `{}`.) Then the request's share of the body budget is set
   aside (§14.6: 429 if this caller already holds its share, 503 if the budget is full), and only now is the
   body read, whole (its SHA-256 is part of the signature), within the 10 MiB cap and the body deadlines of §2. `GET /health` and `OPTIONS` requests that carry a body are answered 400: those
   routes are served to anybody, and the entry does not read a body for an unauthenticated caller.
5. **Signed call.** One SigV4 request (`execute-api`) to `<api-invoke-url>` + the raw path, with
   `X-Coa-Authorizer-Context` (the envelope) and `X-Coa-User-Authorization`. Never retried.

| Request | Answer | Called |
|---|---|---|
| No route for method and path | 404 `{"message":"Not found"}` | nothing |
| No `Authorization` header | 401 `{"message":"Unauthorized"}` | nothing |
| `Authorization` value over 8192 bytes | 431 `{"message":"Request header too large"}` | nothing |
| Authorizer denies (anything that is not exactly one `Allow` / `execute-api:Invoke` statement with a non-empty string `principalId`, a `Resource` covering the method ARN and no `Condition`) | 403 `{"Message":"User is not authorized to access this resource with an explicit deny"}` | authorizer |
| Authorizer invocation failed (network, permissions, function error, unreadable answer) | 500 `{"message":"Internal server error"}` | authorizer |
| Authorizer context missing, not an object of strings, or containing `principalId` | 403 `{"message":"Forbidden"}`, error log `authorizer_context_not_strings` | authorizer |
| Envelope over 8192 bytes even compressed | 403 `{"message":"Authorization context too large"}`, error log | authorizer |
| A parameter of §14.4 missing or invalid | 503 | nothing |
| Declared `Content-Length` over 10 MiB | 413 | nothing |
| A chunked body that turns out over 10 MiB, or too slow (§2) | 413 / 408 | authorizer (it had allowed the request) |
| A query parameter named `X-Amz-…` (any case, any encoding) | 400 `{"message":"Bad request"}` | nothing |
| A body on a `GET` or `DELETE` (declared or chunked) | 400 `{"message":"Bad request"}`, before any of it is read | authorizer |
| This user, or this source address, already has its share of the body budget set aside (§14.6) | 429 `{"message":"Too many request bodies in progress for this user or address. Wait for them to finish and try again.","code":"EntryCallerBusy"}`, `Retry-After: 2`, log event `body_share_exhausted` | authorizer |
| The bodies of the requests in flight would exceed the budget (§14.6) | 503 `{"message":"The API is busy. Try again shortly.","code":"EntryBusy"}`, `Retry-After: 2`, log event `body_budget_exhausted` | authorizer |
| `GET /health` or `OPTIONS` with a body | 400 `{"message":"Bad request"}` | nothing |
| Allowed | the API's answer, as in §2 | authorizer, API |

A non-`Bearer` `Authorization` is not judged by the entry: it goes to the authorizer, which denies it (403).

**What is sent to the API** (`api-auth.md` §3.1): the method; the raw path; the body bytes as received;
`Content-Type`, `Accept` and the other end-to-end headers as received; `User-Agent` as received or `coa-entry`;
`X-Forwarded-For/Proto/Host/Port` written by the entry. **Never from the client**: `Authorization` (on the way to
the API that header is the entry's signature), `X-Coa-Authorizer-Context`, `X-Coa-User-Authorization`,
`x-apigw-api-id`, `Cookie`, the list of §2, **every header named `x-amz-…` or `x-amzn-…`, and `x-api-key`**
(an invocation type, a target, a trace id or an API key from a client would travel unsigned next to the entry's
signature), and the underscore spellings of all of them. Checked for what this drops: the web app's own API
client sends none of these; the generated Smithy client sends `x-amz-user-agent`, which no handler reads.

**Signed headers**: `host`, `x-amz-date`, `x-amz-security-token`, `x-coa-authorizer-context`,
`x-coa-user-authorization`; the body's hash is in the canonical request. Headers
passed through from the client are not signed.

**One deliberate deviation from "the query string is forwarded unchanged" (`api-auth.md` §3.1).** A `+` in the query string is sent as `%20`. The web app builds queries with `URLSearchParams`, which
writes a space as `+`; SigV4 has one spelling for a space, and what API Gateway's verifier makes of a literal `+`
is not known here — a wrong guess is a 403 on every search with a space in it. `%20` means the same to a server
that reads `+` as a space, a literal plus arrives as `%2B` and is untouched, nothing else is changed, and the
query is signed in canonical form (each name and value decoded once and encoded once, sorted) whatever its
spelling. The authorizer event's `queryStringParameters` are the decoded values (`+` read as a space).

### 14.2 `GET /files/<ticket>`

Exactly `api-auth.md` §7.3; reference implementation `coa_common.download_tickets`, re-implemented in
`entry/src/coa_entry/downloads.py` and held to the shared vectors.

| Request | Answer |
|---|---|
| Method other than `GET` (`HEAD`, `OPTIONS` included) | 405, `Allow: GET`; nothing read, asked or claimed |
| `Authorization` over 8192 bytes | 431 `{"message":"Request header too large"}` |
| No `Authorization`, or not `Bearer <non-empty>` | 401 `{"message":"Unauthorized"}` |
| The token is not the console's (§6: audience, issuing client, lifetime), does not come from the console host's address, or the identity provider no longer stands behind it | 401 `{"message":"Unauthorized"}`; nothing about a ticket is read or said, nothing claimed |
| The keys or the identity provider cannot be had, or the entry was not told the console audience | 503 `{"message":"Service unavailable"}` |
| Not exactly one ticket after the prefix (a query string, a further segment, an unknown store, a malformed secret) | 404 `{"message":"Not found"}` |
| Store's bucket not registered, authorizer or API not registered, or the store's self-test not passed | 503 `{"message":"Downloads are not available"}` |
| Record absent, or not a ticket by the eight rules | 404 |
| `now >= exp` | 410 `{"message":"Download link expired or already used"}`; the authorizer is not asked |
| Authorizer denies; or the ticket is bound to another `sub` | 403 `{"message":"Forbidden"}`; nothing claimed |
| Authorizer invocation failed | 500 `{"message":"Internal server error"}`; nothing claimed |
| Claim lost (412 or 409 on the create-only write) | 410 |
| Object missing after the claim | 404, error log `download_object_missing`; the ticket stays spent |
| Any other S3 error | 502 `{"message":"Bad gateway"}`, error log `download_storage_error` |
| Otherwise | 200, the whole object (`Range` / `If-Range` ignored), with exactly: allow-listed `Content-Type` or `application/octet-stream`, `Content-Disposition: attachment`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox; default-src 'none'`, `Cache-Control: no-store`, `Content-Length` |

**Self-test.** Once at start and then whenever a store's bucket name is new or changed, the entry writes
`download-tickets/self-test-<random>.used` twice with `If-None-Match: *`: the first write must succeed, the second
must be refused with 412 or 409. Until a store's current bucket has passed, its tickets answer 503. A failed test
is retried every **60 s** (`ENTRY_DOWNLOAD_SELF_TEST_RETRY_SECONDS`); a passed one is not repeated. The two test
objects fall under the lifecycle rule of `api-auth.md` §6.4.

S3 calls are header-signed, made with boto3 on a small thread pool, one attempt each (a create-only write that
is retried after a lost answer would be refused by its own first attempt and read as "already used").

### 14.3 Decisions on the three points the contract left open

| Point | Decision |
|---|---|
| Where the route table comes from | `entry/src/coa_entry/api_routes_table.json`, generated by `entry/scripts/generate_api_routes.py` from the two OpenAPI documents the API stack merges (`smithy-generated/openapi/openapi/{ControlPlaneService,DataLayerService}.openapi.json`), with the stack's merge rule (per method; a path and method defined by both is an error). It is a committed file, copied into the image with the package. `entry/tests/test_api_routes.py` regenerates it and **fails** on any difference — also when the documents are absent (they are build outputs of `make setup`). After a change of the Smithy models: `make setup`, then `python entry/scripts/generate_api_routes.py`, then rebuild the entry image. No deploy-time source is used |
| `<api-id>`, `<stage>`, `<region>` of `methodArn` | Api-id and stage from the invoke URL the entry already reads, which in this mode **must be the API's own host name**: `https://<api-id>.execute-api.<region>.<suffix>/<stage>`. The region is the entry's own (`AWS_REGION`) and must be the one in that host name. **Account id and partition are not in the URL: they come from the authorizer function ARN.** Any other URL — the VPC-endpoint host form, an address, another region, a path that is not exactly one stage — gives no API: `/api/` and `/files/` answer 503 and the entry logs `backend_parameter_invalid` with the parameter's full name and the expected form, at start and at every refresh while it lasts. There is no parameter for the API id and nothing is guessed |
| Self-test retry interval | 60 s, see §14.2 |

### 14.4 Parameters and variables

SSM parameters under `/{prefix}/{env}/entry/` (`api-auth.md` §7.4;
they are `entryParameterNames(scope)`), read every 60 s like the others, only in `entry-iam` mode:

| Parameter | Value | If absent or invalid |
|---|---|---|
| `api-invoke-url` | `https://<api-id>.execute-api.<region>.<suffix>/<stage>` — **this form only** (§14.3) | `/api/` and `/files/` answer 503 |
| `authorizer-function-arn` | ARN of the authorizer function (a qualifier is allowed), in the entry's region | `/api/` (Lambda-backed routes) and `/files/` answer 503 |
| `download-bucket-ontology` | name of the ontology artifacts bucket | tickets of store `ontology` answer 503 |
| `download-bucket-metric` | name of the metric OSI bucket | tickets of store `metric` answer 503 |

Variables of the entry container:

| Variable | Set by | Meaning |
|---|---|---|
| `ENTRY_API_AUTH` | `PublicEntry` prop `apiAuth` | `passthrough` (default) or `entry-iam`; any other value, an empty one included, stops the entry at start |
| `ENTRY_AUTHORIZER_TIMEOUT_SECONDS` | optional (`environment`) | 10 |
| `ENTRY_API_BODY_BUDGET_BYTES` | optional (`environment`) | 268435456 (256 MiB): request-body bytes held for all `/api/` calls in flight; at least the per-request limit |
| `ENTRY_API_BODY_USER_SHARE_BYTES` | optional (`environment`) | 41943040 (40 MiB): the most one user (the authorizer context's `sub`) may have set aside of that budget; at least the per-request limit |
| `ENTRY_API_DETACHED_WRITES`, `ENTRY_API_DETACHED_WRITES_PER_ADDRESS` | optional (`environment`) | 128 and 16: writes that may be going on after their client went away, in all and per source address; 0 switches carrying off |
| `ENTRY_API_DETACHED_DRAIN_SECONDS` | optional (`environment`) | 5: how long such writes are given to finish when the entry stops |
| `ENTRY_SHUTDOWN_TIMEOUT_SECONDS` | optional (`environment`) | 10, and more than 0: the wait the HTTP library applies when the entry stops to each connection with a request in progress — **twice** (once for the handler to finish, once more before it is cancelled), all modes. 2 × this + the 5 above must stay inside the task's stop timeout (30 s): 25 s with the defaults |
| `ENTRY_API_BODY_ADDRESS_SHARE_BYTES` | optional (`environment`) | 83886080 (80 MiB): the same per source address; at least a user's share. A share above the budget switches that bound off |
| `ENTRY_DOWNLOAD_SELF_TEST_RETRY_SECONDS` | optional (`environment`) | 60 |
| `ENTRY_API_TIMEOUT_SECONDS` | optional (`environment`) | 35 — above API Gateway's 29 s integration limit |
| `ENTRY_LAMBDA_ENDPOINT` | not for a deployment (tests) | default: the region's Lambda endpoint from the SDK's endpoint rules |
| `ENTRY_API_CONNECT_URL` | tests only; refused without `ENTRY_ALLOW_INSECURE_BACKENDS`, and `PublicEntry` refuses both | sends the API call to a local fake while it is built and signed for the invoke URL's host |

### 14.5 What the stacks pass, and what the construct exports

```ts
const entry = new PublicEntry(this, "Entry", { …, apiAuth: "entry-iam" });   // phase 1

// phase 2 — the values exist now
registerEntryBackends(this, "Entry", {
  apiInvokeUrl, serveRuntimeArn, mcpRuntimeArn,
  authorizerFunctionArn,                 // {prefix}-{env}-authorizer
  downloadBucketOntology, downloadBucketMetric,
});
entry.grantInvokeAuthorizer(authorizerFunctionArn);
entry.grantInvokeApi(`arn:${partition}:execute-api:${region}:${account}:${apiId}`);
entry.grantDownloadStore("ontology", artifactsBucket.bucketArn);
entry.grantDownloadStore("metric", osiBucket.bucketArn);
```

| The stacks need from the entry | Where |
|---|---|
| The task role ARN for `COA_API_AUTH_ENTRY_ROLE_ARN` on the eight integration Lambdas and for the API's resource policy (`api-auth.md` §4.1, §6.2) | `entry.apiCaller.roleArn` (= `entry.taskRole.roleArn`) |
| The role's unique id for `COA_API_AUTH_ENTRY_ROLE_ID` | `entry.apiCaller.roleId` |
| The parameter names | `entry.parameterNames` / `entryParameterNames(scope)` |
| The policy statements, to attach from a phase-two stack instead of through the `grant…` methods (which add to the role's own policy and so create a dependency of the entry's stack on the granted resource) | `entryAuthorizerInvokeStatements(arn)`, `entryApiInvokeStatements(apiArn)`, `entryDownloadStoreStatements(store, bucketArn)` — put them into an `iam.Policy` of the phase-two stack and `attachToRole(entry.taskRole)` |

The task's memory is the prop `memoryLimitMiB` (default **4096** — the largest size
Fargate offers for the task's 512 CPU units; 1024, 2048, 3072 or 4096; in the identity stack the context
`entry_memory_mib`). The default is what the sums in §14.6 need: about 2850–2910 MiB sustained and 3170–3230 MiB
at the peak, which leaves about 870 MiB at the worst moment; lower it only together with the connection cap
or the body budgets. More than 4096 MiB would need more CPU units as well. **Nothing in the entry is computed
from the task's memory** — the connection caps, the body budgets and shares, the bound on writes without
their client are fixed numbers or their own variables — so raising the memory adds headroom and no capacity.
Do not raise those limits because there is more memory: that would spend the headroom the raise was for.

| The entry needs from the stacks | Why |
|---|---|
| `apiAuth: "entry-iam"` exactly when the API's methods are `AWS_IAM` and the wrapper is in front of the Lambdas (always, in these stacks) | With `passthrough` in front of an `AWS_IAM` API every call is 403; with `entry-iam` in front of a Lambda-authorizer API the API refuses the entry's signature. Neither opens anything |
| The four parameters of §14.4 | 503 otherwise |
| **Private DNS enabled on the `execute-api` interface endpoint, and the invoke URL written to SSM in the form `https://<api-id>.execute-api.<region>.<suffix>/<stage>`** (not the VPC-endpoint host form) | the entry takes the API id and the stage from that URL. `registerEntryBackends` throws at synth for a URL of another form when it is known at synth (it is called with `authorizerFunctionArn`); a deploy-time value is checked by the entry at run time (503 and a log line naming the parameter) |
| `apiAuth` set from the switches module — the entry never derives it from the region | the choice is the deployment's, not the partition's |
| The grants above | 500 (authorizer), 403 from API Gateway, 502 (storage) otherwise |
| Network from the entry task: the Lambda endpoint (interface endpoint `lambda`, or NAT), S3 (gateway endpoint or NAT), `execute-api` as in the default mode | the calls time out otherwise (500 / 502 / 504) |
| The API's resource policy naming `entry.apiCaller.roleArn`; `aws_proxy` integrations only; no `binaryMediaTypes` (`api-auth.md` §6.2) | the wrapper's checks rest on them |
| Lifecycle rule on `download-tickets/` in both buckets; nobody else may `PutObject` there (`api-auth.md` §6.4) | records, claims and self-test objects accumulate otherwise |
| The API's rate rule keyed on `X-Forwarded-For` (`api-auth.md` §6.3) | the entry writes the client address there; keyed on the source address all users share one budget |

The entry role's statements, complete (`infra/test/constructs/cn/entry/public-entry.test.ts` asserts them):
`lambda:InvokeFunction` on the authorizer function and its qualifiers; `execute-api:Invoke` on `<api-arn>/*`;
`s3:GetObject` on `<artifacts>/proposals/*`, `<artifacts>/downloads/*`, `<osi>/*/exports/*` and
`download-tickets/*` in both; `s3:PutObject` on `download-tickets/*` in both; `s3:ListBucket` on both buckets
with `s3:prefix` like `download-tickets/*`. Nothing else on either bucket.

### 14.6 Connection rules (§2) for `/api/` and `/files/`, and what an unauthenticated client can pin

- Until the authorizer has allowed it, an `/api/` or `/files/` request is an unauthenticated request like any
  other: its head and body are subject to the deadlines, and at a cap it can be closed to make room.
- **Once allowed, the connection is never evicted**, however long the API takes (up to its 29 s; the entry
  waits 35 s) or the download runs.
- **The send deadline stays** for these answers (it is waived only for AgentCore streams, which may be silent or
  unread for minutes). It closes a connection whose client has taken nothing at all for 30 s. A reader that is
  slow but alive keeps unblocking the write side and is never cut: tested with a 32 MiB download read 1 MiB at a
  time over three times the deadline.
- A download is read from S3 in 256 KiB pieces as the client takes them; nothing is buffered whole.

**Memory a client can make the entry hold**, with the default limits. The task has **4096 MiB**
(`memoryLimitMiB`), the largest size for its 512 CPU units. It is sized for
the largest row below.

Measured with the entry as its own process behind its production listener, TLS on, on
loopback (no AWS involved). The figures are the process's resident memory.

| Situation | Resident memory |
|---|---|
| idle | 53–65 MiB |
| 2000 TLS connections that have sent nothing (the connection cap) | 639 MiB — 287 KiB each; asyncio keeps a 256 KiB read buffer per TLS connection |
| **what those 2000 connections can hold without a valid token — a connection does one of the two, so the sum takes the larger:** | |
| – each holding 63 KiB of an unfinished chunked `/idp/` body (the cap is 64 KiB) | 1037 MiB, the connections included |
| – each having sent an `/api/` `POST` of 1 MiB or more, the body sitting in the connection's buffers while the authorizer is asked (10 s at most; it takes an authorizer near its limit) | **2390–2460 MiB, the connections included** — about 0.9 MiB per connection; it levels off there (1 MiB: 2387, 2430, 2458; 3 MiB: 2392). Smaller bodies hold less: 300 KiB 1374–1622, 150 KiB 1350 |
| `/api/` body budget full: 256 MiB of bodies of the 10 MiB limit, arriving | +272 MiB — 1.06 resident bytes per body byte (25 connections holding 248 MiB: +263 MiB) |
| `/agentcore/` body budget full: 64 MiB of bodies of the 1 MiB limit, held | +102 MiB — 1.59 resident bytes per body byte (64 connections holding 60 MiB: +95 MiB) |
| writes going on without their client (§14.1): 128 at most, each holding a body taken early until the authorizer answers | +20 MiB measured, +77 MiB by the theoretical bound (128 × 384 KiB × 1.59) |
| **Sustained worst case** (2460 + 272 + 102 + 20–77) | **about 2850–2910 MiB of 4096** — about 1190–1250 MiB of headroom |
| **Peak**: every budgeted body copied for sending in the same instant (once when its pieces are joined, once as it is encrypted), +320 MiB | **about 3170–3230 MiB of 4096** — about 870–930 MiB of headroom |
| not in the sum: an unfinished request head — 100 connections each sending 1.8 MiB of header fields | +403 MiB: 4.1 MiB each, for up to 10 s; see below |

The sum counts some slots twice (a connection holding an authorized body is not also holding an `/idp/` body),
so it errs upwards; downloads in flight (one 256 KiB piece each) were not measured separately and are of the
order of the `/idp/` row per connection.

What bounds each row:

- **Connections**: `ENTRY_MAX_CONNECTIONS` (2000), 50 per address. Unauthenticated connections can be closed to
  make room (§2); the memory is the same whoever holds them.
- **`/idp/`** (public by nature): a chunked body is collected before it is forwarded, up to
  `ENTRY_MAX_IDP_BODY_BYTES` = **64 KiB** per connection, for 120 s at most and at
  512 B/s at least, evictable at a cap after 2 s. A body declared over the cap is refused (413) at once; a
  chunked one as soon as it passes the cap.
- **`/api/` in `entry-iam` mode, `/files/`, `/agentcore/`, not authenticated**: the entry reads no body from
  the socket — with the one exception of §14.1 (a write's body that has already arrived whole is taken out of
  the HTTP layer's buffer before the authorizer is asked, token or no token), and what the layers below hold
  meanwhile is the largest row of the table above. What a
  refused client goes on sending is taken off the socket by the HTTP layer and discarded as it arrives — it is
  read, it is not kept: sending 10 MiB after a 401, 403, 404, 405, 413 or 400 changes the entry's memory by
  0.1 MiB or less (measured).
- **`/api/` bodies of authorized requests** are held whole while the call is signed and sent — up to 120 s for
  the upload and 35 s for the API — and such a request is never closed to make room. One budget bounds them
  together: `ENTRY_API_BODY_BUDGET_BYTES` = **256 MiB**. A request sets aside its declared length, or the whole
  10 MiB limit while a chunked body arrives (its real length afterwards), before a byte is read.
- **`/agentcore/` bodies** (a question, an MCP call; both modes) are read after the token has verified and kept
  until the answer has ended, which can be minutes. One budget for both runtimes:
  `ENTRY_AGENTCORE_BODY_BUDGET_BYTES` = **64 MiB**, 1 MiB per request. Declared length, or 1 MiB
  while a chunked body arrives and its real length afterwards.
- **One caller cannot use a budget up.** Of each budget one user (the `sub` of the authorizer's context, or of
  the token) and one source address may have only a share set aside at a time:

  | Budget | Whole | One user | One address |
  |---|---|---|---|
  | `/api/` | 256 MiB | 40 MiB (`ENTRY_API_BODY_USER_SHARE_BYTES`) | 80 MiB (`ENTRY_API_BODY_ADDRESS_SHARE_BYTES`) |
  | `/agentcore/` | 64 MiB | 4 MiB (`ENTRY_AGENTCORE_BODY_USER_SHARE_BYTES`) | 8 MiB (`ENTRY_AGENTCORE_BODY_ADDRESS_SHARE_BYTES`) |

  A user's share is four bodies of the per-request limit: enough for parallel imports, or for several hundred
  real questions (about 12 KiB at most), and a sixth of the `/api/` budget or a sixteenth of the `/agentcore/`
  one. An address gets twice that, because several users can sit behind one address. A request over its
  caller's share is answered **429** (below) and takes nothing from the budget, so the others go on: with one
  user holding four 10 MiB uploads open at a byte a time and trying twenty-two more, every write of another
  user was served (tested at the default sizes, for both routes). **What remains**: seven accounts on four
  or more addresses, each holding its share, do fill the `/api/` budget (sixteen accounts on eight addresses
  for `/agentcore/`); the entry then answers 503 to the rest until bodies complete or their deadlines pass.
- **`GET` and `DELETE` carry no body** on `/api/` (§14.1): the routes every signed-in user may call cannot be
  used to set bodies aside.

**Why 64 MiB for `/agentcore/`.** The largest real request is small: the Playground sends the question,
the namespace, a request id and options — some hundreds of bytes, and about 12 KiB with a question of the 4000
characters the runtime accepts at most; the session calls and an MCP `tools/call` are of the same order.
Nothing legitimate was found that needs more than the 1 MiB per-request cap, so the cap stays. 64 MiB is room
for 64 requests of the maximum size at once and for several thousand real ones — more than there are connection
slots — so a real user meets the budget only when somebody is filling it on purpose.

**Bodies buffered during the authorizer's round trip (the largest row of the table).**
While the authorizer is asked, the body a client has sent is not read by the entry, but the layers below have
taken part of it off the socket and hold it: asyncio's TLS transport stops reading only when its incoming
buffer passes 256 KiB, the HTTP layer's body buffer at 128 KiB, each plus the read that crosses its mark — a
body of up to about 1 MiB is held nearly whole. No token is needed.

What it takes to reach the row: the authorizer answering near its 10 s limit instead of in 0.3 s, and 2000
connections from 40 or more addresses each delivering about 1 MiB inside that wait — about 2 GiB in 10 s,
**1.6 Gbit/s or more** — at the moment both body budgets are also full of authorized bodies. With the
authorizer at its usual latency the same bytes are held for a third of a second, and holding them needs the
2 GiB again every third of a second. The unfinished-request-head row below is left out of the sum on a
bandwidth argument at about half this rate; this row is in the sum, and the task's memory is set for it.

Measured (the entry as its own process in `entry-iam` mode, production listener, TLS, loopback; a stand-in
authorizer that answers after 9 s; 2000 connections from 40 addresses, each sending one `POST` with a garbage
token and its whole body; resident memory of the entry; one run per line):

| Body per connection | Peak resident |
|---|---|
| 150 KiB | 1350 MiB |
| 300 KiB | 1374, 1525, 1622 MiB |
| 1 MiB | 2387, 2430, 2458 MiB |
| 3 MiB | 2392 MiB |
| 300 KiB, HTTP read buffer 16 KiB instead of 64 KiB (experiment, not kept) | 1477 MiB — no real difference: most of the bytes are held below the HTTP layer |

1350–1622 MiB is the size for bodies up to 300 KiB only. Idle in these runs was 53 MiB and the 2000 open connections 533–640 MiB. Only 200
of the 2000 requests reach the authorizer at a time (the entry's outgoing connection limit); the rest wait for
a connection and are answered 500 when the 10 s limit passes, so the hold ends there in any case. Not
measured: bodies between 300 KiB and 1 MiB and above 3 MiB; a second wave starting from the memory the
allocator keeps after the first (2250–2360 MiB stayed resident); Fargate itself. Like runs differ by 100–150
MiB.

**What the sum leaves out: unfinished request heads.** A client may send up to about 2 MiB of header fields
before the head is refused, and the entry holds 4.1 MiB for it; about 980 such connections alone fill the
task's 4096 MiB for the 10 s the header deadline allows, and they can be reopened. It needs
upload bandwidth (980 × 1.8 MiB within 10 s is about 1.4 Gbit/s), which is why it is listed and not counted.
Closing it means bounding the head as a whole in the listener (some tens of KiB instead of 128 fields ×
16 KiB); that has not been done.

**Options not taken**: asyncio's TLS read buffer set to 32 KiB — a class attribute of a
standard-library internal — brings 2000 idle connections from 639 to 202 MiB and the `/idp/` case from 1037 to
446 MiB (both measured); halving `ENTRY_MAX_CONNECTIONS` halves every per-connection figure.

**"Busy" is not "down".** Before any of its body is read, and without the API or AgentCore being called:

    503   Retry-After: 2      the bodies of everybody's requests in flight fill the budget
    {"message":"The API is busy. Try again shortly.","code":"EntryBusy"}        (/api/)
    {"message":"The service is busy. Try again shortly.","code":"EntryBusy"}    (/agentcore/…)

    429   Retry-After: 2      this user, or this address, already holds its share
    {"message":"Too many request bodies in progress for this user or address. Wait for them to finish and try again.","code":"EntryCallerBusy"}

Logged as `body_budget_exhausted` (`budget`, `limit_bytes`, `held_bytes`, `asked_bytes`, `callers`,
`refused_since_start`) and `body_share_exhausted` (`budget`, `scope` = `user` / `address`, `share_bytes`,
`held_bytes`, `asked_bytes`, `refused_since_start`), both warnings; the request's access line has `refused`
and, for 429, the `user`. `PublicEntry` turns the events into four CloudWatch metrics in the namespace
`{prefix}-{env}-entry`: `ApiBodyBudgetRefusals`, `AgentCoreBodyBudgetRefusals`, `ApiBodyShareRefusals`,
`AgentCoreBodyShareRefusals` (count 1 per refusal; no data when there are none). The other 503s of `/api/` and
`/agentcore/…` (a backend not registered, signing keys unreachable) have no `code` and no `Retry-After`.

What the web app does with these: an API call throws `ApiError(503, "EntryBusy", …)` or
`ApiError(429, "EntryCallerBusy", …)` with the sentence above, and pages show that sentence where they show a
failed call's message; a request without a body is never refused this way. React Query's defaults apply (the
app sets none): a refused query is retried three times with growing pauses before its error shows, a refused
mutation is not retried. The Playground shows a failed answer whose text is the raw body
(`{"message":"The service is busy. …","code":"EntryBusy"}`), as it does for every error before the stream
starts, with its Retry button. The session list treats any failed call as "no sessions". A generic
"service unavailable" page is not shown in either case.

In the default mode a chunked `/api/` body is collected up to 10 MiB before the API's authorizer sees the request
(not used in the China deployment). The `/idp/` cap is 44 times the largest body in the identity
provider's flows that the entry forwards, measured against the
real Keycloak image (59 requests with a body: account page 1484 bytes, token requests — code exchange with PKCE,
refresh, offline — up to 727, revocation 694, sign-in and required-action forms 79, logout confirmation 77).
**The `/idp/` cap and the `/agentcore/` budget act in both modes.**

### 14.7 The data pages (in the console)

Fields that carry a presigned URL in stock (`ontology_url`, `r2rml_url`, `matches_url`, `constraints_url`, the
ontology `downloadUrl`) may carry a download reference `/files/<ticket>`. The app recognises exactly that shape
(`utils/download-reference.ts`), fetches it on the page's own origin with `Authorization: Bearer <ID token>`
(no cookies, no redirects followed) through `ApiClient.fetchDownload`, and reads the body as text or JSON. It
never opens a reference in a window or frame and never builds a blob URL from one. A presigned URL is fetched
without a token. A reference is used once; a second use gets 410 and the app asks the API
again by reloading the resource. The OSI export of the web app uses the inline form (`content`), not
`format=s3`, so no reference occurs there.

### 14.8 Logs

Never logged: the user's token, either header value, the envelope, the SigV4 signature, a ticket, an object key,
`principalId`/e-mail. The access line of a `/files/` request has `path: "/files/<ticket>"`. An allowed request's
line has `user` = the authorizer context's `sub`, `api_resource`, `authorizer` (`allow` / `deny` /
`unavailable`) and `authorizer_ms`. botocore's loggers are held at INFO whatever `ENTRY_LOG_LEVEL` says: at DEBUG
botocore prints the canonical request with every signed header value.

### 14.9 What only a deployment can show (in addition to `api-auth.md` §9)

| # | Check | If not as expected |
|---|---|---|
| 1 | Through the real API Gateway: **one search containing a space** (the web app sends `…?search=a+b`; the entry sends `a%20b`) **and one containing a literal plus** (`…?search=a%2Bb`, sent unchanged). Both return 200, and the handler receives `a b` and `a+b` | API Gateway's verifier canonicalises the query differently from this entry: 403 `The request signature we calculated does not match`. Report; the fix is in `api_auth.query_pairs` / `wire_query` |
| 2 | A request whose path parameter holds `%2F` reaches the handler (`api-auth.md` §9 #2) | 403 from API Gateway (signature: the canonical path is the wire path encoded once more) or `route_mismatch` in the Lambda log |
| 3 | The entry task reaches the Lambda endpoint and S3 from its subnet | 500 on `/api/`, 503 on `/files/` (self-test cannot run) |
| 4 | The self-test passes on both buckets (`download_store_ready` twice in the entry's log) | `/files/` answers 503; `download_store_self_test_failed` |
| 5 | Latency added per `/api/` call by the authorizer invocation (`authorizer_ms` in the access log) | — |
| 6 | **The entry task's memory during the acceptance run**: `MemoryUtilization` of the entry service (CloudWatch, `AWS/ECS`), read at the end of the run and at its peak | Far above the idle figure (65 MiB of 4096, under 2 %) with a handful of users means something holds memory that §14.6 does not account for. Report the figure either way |
| 7 | A path where a literal route and a parameter route compete and the literal leads nowhere: `GET /api/namespaces/<ns>/ontologies/upload-url/download` (an ontology whose id is `upload-url`) reaches the download handler, or answers that handler's own 404 | API Gateway's 403 or 404 without a handler having run: API Gateway does not fall back from the literal to the parameter as the entry does (39 template pairs differ this way). Report; the fix is in `api_routes.ApiRouteTable._find` |
| 8 | The four metric filters on the entry's log group exist after the deployment (CloudWatch Logs accepted the JSON patterns in this partition) | the stack fails to create, or the metrics never appear: report; the log events are there regardless |
| 9 | An authorizer answer larger than 16 KiB (a user in many groups) is served | 500 on every call of such a user: the answer is not being read to its end |
