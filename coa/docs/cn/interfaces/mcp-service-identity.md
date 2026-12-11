# Interface: service identities of the MCP endpoint

A dedicated MCP runtime that a program — the Launchpad gateway — calls with a service identity
instead of a signed-in user's session.

**Every tool call is made for a user.** A tool call carries that user's access token in the MCP
request's `params._meta`. The service runtime verifies the token and carries the call out as that user, with
that user's grants (§3a). The service runtime refuses a tool call that carries no `coa/user-token`, with the
code `coa.identity.no_user` and the audit reason `user_token_missing`. What the caller states about why it names
no user (`noUserReason`) picks the sentence the caller reads and is written to the audit line. No value of
`noUserReason` lets a call through.

**The service identity is the credential of the channel. It reads no data.** These belong to the service
identity and are counted on it: who may call (IAM and the resource policy), the kill switch, the limits, the
concurrency bound, the option allow-list, and the namespace pin. The runtime resolves no grant for the
service principal and requests no token for it. A grant to the service principal has no effect, so do not
make one. To open a namespace to Launchpad's users, grant a role to the identity provider's group
`launchpad-users`, or to the people who are to read the namespace.

**The namespace pin is in the control item** ("the pin" where it is described).
Which namespaces a service runtime serves is not part of the deployment's configuration and not a
variable of the runtime: it is the attribute `namespaces` of the identity's control item, set after the
deployment with the initializer's `set-service-identity-namespaces` action and read by the runtime at every
tool call (§2b, §3, §4). A runtime whose item lists none refuses every tool call.

A service identity lets one caller, an AgentCore Gateway of another product, use the six MCP tools and
`list_data_domains` (it lists what the user of a call may query, §3) for that product's signed-in users,
in the namespaces that are open to agents. It is off by default. A deployment without the context key
`mcp_service_identities` contains no service runtime, no counter table, no `mcp-service-reader` role and no extra
audience.

## 1. Parts

| Part | Where | What it is |
|---|---|---|
| Service client | Keycloak realm `platform`, client `coa-mcp-service-<name>` | Confidential client, client credentials only (no browser flow, no password grant, no redirect URI). Tokens: 300 s, audience `coa-mcp-service`, default scope `basic` only (no e-mail, no profile, no roles), no groups mapper |
| Principal | the client's service-account user id | The `sub` of its tokens, and the key of the identity's items in the counter table (`SERVICE#<principal>`). It has no groups and no e-mail. No grant is resolved for it |
| Credentials | Secrets Manager `<prefix>-<env>-idp/service/<name>` | JSON `{clientId, clientSecret, tokenEndpoint, audience}`. Written by the initializer only. No role of the deployment may read it: the service runtime requests no token. An operator reads it for the token-claims step of the go-live (§4, step 8) |
| Service runtime | AgentCore runtime `<prefix>_<env>_mcp_svc_<name>` (MCP stack) | The MCP server image in service mode. IAM inbound, **no header allow-list** (the property is left out, the measured case), not registered with the entry. Same subnets as the existing MCP runtime; security groups: the existing MCP group, one with a single egress rule to the entry's address on its port (for `userinfo`, which the runtime asks through the entry), and the group admitted to the identity provider's key-only listener (the runtime verifies user tokens with those keys). Idle sessions end after 60 s, any session after 3600 s |
| Delegated audience | `coa-mcp-delegated`, on the access tokens of the console's login client `launchpad-web` (`idp.md` §2a) | Accepted by a service runtime (for a token in `_meta`) and by the serve runtime behind it (`JWT_CLIENT_ID`, with `COA_DELEGATED_AUDIENCE` naming it), and by no other verifier: not the entry, not the API authorizer, not the stock MCP runtime |
| Resource policy | on the runtime and on `<runtime ARN>/runtime-endpoint/DEFAULT`; **put by `scripts/cn_service_runtime_policy.py`, not by CloudFormation** | Four statements. Allow for one role, **`InvokeAgentRuntime` only**. Deny for `Principal: *` on the four invoke actions unless `aws:PrincipalArn` is that role. Deny for `Principal: *` without exception on `InvokeAgentRuntimeForUser`, `InvokeAgentRuntimeCommand`, `InvokeAgentRuntimeCommandShell`, `InvokeAgentRuntimeWithWebSocketStream` and `InvokeAgentRuntimeWithWebSocketStreamForUser`: nobody — not the caller role, not an administrator — runs a command or a shell in the runtime's container, opens a WebSocket invocation or invokes for a user id. A fourth statement denies `InvokeAgentRuntime?*` (any longer action name) to everyone, for invoke actions AWS adds later; `--without-pattern-deny` on `put`, `verify` and `show` leaves it out if the service refuses the pattern. The named list is the six `InvokeAgentRuntime…` actions of the Service Authorization Reference as read and must be re-read when AWS adds one. Not denied, on purpose: `StopRuntimeSession` (an operator must be able to end a session; a role that could misuse it can already update or delete the runtime) and `GetAgentCard` (agent-to-agent metadata, which an MCP runtime does not serve). (Within one account an Allow in a resource policy is a grant by itself, so the Allow lists nothing else.) `AWS::BedrockAgentCore::ResourcePolicy` is not a registered CloudFormation type in `cn-northwest-1` (`describe-type` → `TypeNotFoundException`, measured) |
| Counter table | DynamoDB `<prefix>-<env>-mcp-service-calls` (MCP stack) | Per principal: `MIN#<yyyymmddHHMM>`, `DAY#<yyyymmdd>` counters (TTL `expiresAt`) and the `CONTROL` item: `enabled`, `verifiedRuntimeArn` (+ `verifiedCallerRoleArn`, `verifiedAt`), the pin `namespaces` (a string set; + `namespacesSetAt`, `namespacesSetBy`; §2b), optional `callsPerMinute`, `callsPerDay` |
| Parameters | SSM `<ssm prefix>/mcp/service/<name>/runtime-arn`, `/caller-role-arn`, `/principal` (MCP stack) | What the operator script and the initializer read; `runtime-arn` is also what the runtime compares its verification with, and, with the entry's CA certificate, the only parameters its role may read |
| Role | `mcp-service-reader` (Roles table: namespace template; a namespace created after the template has its own copy, an older one is offered the template) | `viewNamespace`, `viewOntology`, `query`, `searchDocuments`, `traverseGraph` — what the six tools are gated on. No `viewSource`: generated SQL, source tables and metric SQL stay withheld. The role is for people. A grant of it to the service principal does nothing. See §1a |
| Alarms | `<prefix>-<env>-mcp-svc-<name>-refusals`, `…-volume`, `…-namespaces-changed` | 20 refusals in 5 minutes; `dailyCallsAlarmThreshold` calls in a day (default 1000) — both built on the audit line (§5). With the pin in the control item, a third: one or more changes of the pin, or refused attempts, through the initializer in 5 minutes — built on the initializer's own log line (§2b). **No notification target, and no way to configure one** (§2a): the alarms have no action in any partition |

### 1a. The role `mcp-service-reader`, and who can be given it

- **Where it is grantable: in every namespace of a deployment with a service identity.** A grant needs the
  role as the namespace offers it (grant creation looks it up under `NS#<namespace>` in the Roles table). Those
  items are copied from the namespace templates when a namespace is created, so every namespace created after
  the template was seeded has its own copy. A namespace older than the template has none; the control plane
  then reads the template itself (`roles/late_templates.py`, as for `ontology-analyst`), so its owner can grant
  the role too and nothing is written. A namespace's own copy, where it has one, wins over the template.
  It has to be every namespace: which of them a service runtime serves is set after
  the deployment (§2b). Offering the role opens nothing — the grant is for the namespace's owner to decide, and the
  runtime serves a namespace only while an operator has pinned it as well.
- **What it is worth to a person.** It is an ordinary role. A user granted it in a namespace gets those five
  read actions there, through a service runtime, the normal tools and the web app. That is a strict subset
  of what the read-only `platform-viewer` holds everywhere and of what `data-steward` holds. Against
  `data-analyst` it differs both ways: it has `viewOntology` (ontology classes, properties and generated SPARQL,
  which the analyst is deliberately denied) and lacks `readMetric`, `translateQuery` and `list` (the last comes
  from the default policy anyway). It grants no `viewSource` and no write or manage action. Through a service
  runtime a grant counts only in a pinned namespace, because the pin is checked before the grant.
- **It is not the role to give people who need to see the ontology.** That is `ontology-analyst` (seeded in
  every deployment): everything `data-analyst` holds plus `viewOntology`, read-only, no `viewSource`
  (`packages/control-plane/docs/authz-access-matrix.md`). Through a service runtime a user who holds it gets all
  six tools with the ontology shown.
- **Holding this role does not make anyone a service identity.** Who is one is the deployment's configuration
  (`mcp_service_identities`; serve reads the subjects from `QUERY_TRACE_SERVICE_LABELS`). The query
  trace history does not decide it by this role: a person granted it keeps their own history, and their
  questions are not filed as `mcp-service` (`query-trace-history.md` §6, §8.1).

## 2. Configuration

Context key `mcp_service_identities` (`SCL_MCP_SERVICE_IDENTITIES` for the deploy scripts): a JSON array.

```json
[{
  "name": "launchpad",
  "principal": "<sub returned by add-service-identity>",
  "callerRoleArn": "arn:aws-cn:iam::<ACCOUNT_ID>:role/launchpad-gateway-role-cn-northwest-1"
}]
```

| Key | Rule (checked at synth; a violation stops it) |
|---|---|
| `name` | 2–16 characters, a lower-case letter then `a-z0-9`. Same rule in the initializer |
| `principal` | lower-case UUID |
| `callerRoleArn` | one IAM role ARN of the deployment's partition. A pattern, a session ARN, a user, the account root are refused |
| `callsPerMinute`, `callsPerDay`, `maxResults`, `maxTimeoutMs`, `maxConcurrentCalls`, `cmSessions` | optional positive integers; defaults 120, 10000, 200, 45000, 4, 1 (`cmSessions` at most 4, `maxTimeoutMs` at most 120000 — why 45000, and why not more: §3, "The budget of a call"). The two call limits here are the defaults; an operator can override them at run time (§4) |
| `defaultMaxResults` | optional positive integer, not above the identity's `maxResults` (200 when that is absent). The `maxResults` that `describe_schema` and `graph_traversal` use when the caller names none (§3). Absent: **25** — or the cap, if the cap is smaller. What it does and does not bound is in §3 |
| `defaultIncludeProperties` | optional `true` or `false` (a JSON boolean; a string or a number is refused). What `describe_schema`'s `includeProperties` is when the caller does not pass it (§3). **Absent: `true`** — no variable is set, and the template and the published tool list are the same as without the key (both tested). **Whether to set it to `false` is the deployment's choice**; nothing in this repository sets it |
| `idleSessionTimeoutSeconds`, `maxLifetimeSeconds` | optional, 60–28800; defaults 60 and 3600; the lifetime not below the idle timeout |
| `dailyCallsAlarmThreshold` | optional; tool calls in a day that raise the identity's volume alarm; default 1000 |
| `allowedModes` | optional list; default `["standard"]` |
| `userTokenSealerRoleArn`, `userTokenKeyAlias` | optional, both or neither. The IAM role of the calling console's host (one role ARN of the deployment's partition, as for `callerRoleArn`) and the alias (`alias/<name>`, not one of AWS's own) of the key a user's token is sealed under for this runtime (§3a, "A token sealed for this runtime"). Absent: the stack makes no key and the runtime opens no sealed token. Two identities may not name the same alias: a key is one identity's |
| anything else | refused (a misspelt limit must not leave the default in place unnoticed) |

It rests on IAM inbound authentication of the runtimes and on the self-hosted identity provider, which every deployment has.

### 2a. Alarm notification: none

**The alarms of an identity (two; three with the pin in the control item) have no action, in any partition, and
nothing in this repository can give them one.** No template of this app contains an SNS resource (a synth test checks every stack, with and without an
identity, in `cn-northwest-1` and `us-east-1`). Whoever must know that an alarm fired looks at its state (§4).

An e-mail notification (an SNS topic with an e-mail subscription as the alarm action) cannot work in
`aws-cn`: the `AWS::SNS::Subscription` fails with **"Email/Email-JSON subscriptions are not supported in this
region"** (`cn-northwest-1`) and takes the stack update with it.

A notification, if one is wanted, is a new piece of work with another target (a chat webhook through a
forwarding function, a topic in another region); the stock app has the same gap (`infra/README.md`, "Alarms do
not send notifications yet").

**The Launchpad identity** — configuration values, not code defaults:
`callsPerMinute`: 300; `callsPerDay`: 50000. The code defaults are
120 and 10,000. The same two limits can be changed at run time with `set-service-identity-limits`.

Variables of the service runtime (set by the stack; an operator does not set them by hand):
`MCP_SERVICE_PRINCIPAL`, `MCP_SERVICE_RATE_TABLE`, `MCP_SERVICE_RUNTIME_ARN_PARAMETER`,
`MCP_SERVICE_RUNTIME_NAME`; the user verifier's five — `MCP_SERVICE_USER_ISSUER` (the realm's issuer),
`MCP_SERVICE_USER_JWKS_URI` (the key-only listener, as for the stock runtime), `MCP_SERVICE_USER_USERINFO_URL`
(where the provider answers for a token: `<issuer>/protocol/openid-connect/userinfo`, built by the bundled
provider's module of the infrastructure code; the server is given the address and builds none),
`MCP_SERVICE_USER_AUDIENCE` (`coa-mcp-delegated`), `MCP_SERVICE_USER_AUTHORIZED_PARTIES` (`launchpad-web`) — with
`GROUP_CLAIM_NAME` and `COA_OIDC_INTERNAL_JWKS_DOMAINS`; none of them is per identity, and without any one of the
five the server does not start and the template check fails. Dedicated MCP services exist only with the bundled
identity provider (`external-idp.md` §4). Still **not** set: `JWT_ISSUER_URL`, `JWT_CLIENT_ID`, `JWT_JWKS_URI`
(the stock runtimes' verifier, for a header that never reaches this runtime). The optional limits as
`MCP_SERVICE_CALLS_PER_MINUTE`, `…_CALLS_PER_DAY`, `…_MAX_RESULTS`, `…_MAX_TIMEOUT_MS`, `…_MAX_CONCURRENT_CALLS`,
`…_CM_SESSIONS`, `…_ALLOWED_MODES`, `…_DEFAULT_MAX_RESULTS` (only when `defaultMaxResults` is configured),
`…_DEFAULT_INCLUDE_PROPERTIES` (`true` or `false`, only when `defaultIncludeProperties` is configured);
`AGENTCORE_INBOUND_AUTH=iam`; `MCP_SERVICE_CA_PARAMETER` — the **name** of
the SSM parameter holding the entry's CA (`/{prefix}/{env}/entry/ca-certificate`), not the certificate: AgentCore
refuses a variable value that contains a line break ("Environment variable value
contains invalid control characters (0x00-0x1F, 0x7F)"; ECS and Lambda accept it). A synth test checks every
variable of every AgentCore runtime in every template for control characters.
Also read by the server, not set by the stack:
`MCP_SERVICE_ALLOWED_STRATEGIES` (default `nl_to_sql`), `MCP_SERVICE_ALLOWED_TIER_OVERRIDES` (default none).
Service mode is on only when `MCP_SERVICE_PRINCIPAL` is set; the existing MCP runtime never has it.

### 2b. The namespaces a service runtime serves: the pin, in the control item

**Where.** The attribute `namespaces` of the identity's control item (`pk=SERVICE#<principal>`, `sk=CONTROL` in
the counter table): a DynamoDB string set of 1 to 10 namespace ids (letters, digits, `-`, `_`; at most 64
characters). With exactly one, `namespaceId` is optional in the service runtime's tools. Beside it
`namespacesSetAt` (epoch seconds) and `namespacesSetBy` (who asked, as they stated it; `console:<sub>` when
the last change came through the console, below), and `namespaceOpenings`: a map from a namespace
id to who opened it in the console (`by` the e-mail address, `sub`, `at`) and the namespace's `name`,
`displayName` and `description` as they were then. **The map is a record and a label, never a rule**: the
runtime decides by `namespaces` alone, and names the entries of `list_data_domains` (§3) from each namespace's
own record; the map is the fallback when that record cannot be read.
**A record stands only while the set was last changed through the console** (`namespacesSetBy` begins
`console:`). The initializer's action does not know the map and leaves it as it is, so after a change made
that way a record may describe an opening that no longer exists — the namespace was taken out and put back,
by somebody else. From then on no record is shown by the console (the state says "not opened here" and names
what the operator stated), none is used by the runtime (the list carries ids alone), and the next write of
the agent-access function drops them. That write is also conditional on `namespacesSetBy` and
`namespacesSetAt` being what it read, so two changes by another way that leave the same set behind are not
written over.

In the product these are "the data domains open to agents". **None open is the normal state of a new
deployment**: the gateway target and the tool catalog are wired while nothing is open, every tool call
is refused with `no_namespace_pin`, and the first data domain is opened in the console afterwards.

**Nothing stands in for a missing pin.** No item, or an item without `enabled` true → `disabled`. An enabled,
verified item without `namespaces` → `no_namespace_pin`. Anything under that name that is not a string set of
1 to 10 well-formed ids → `bad_namespace_pin` (and the log line `service_bad_namespace_pin`; one bad entry
and none of the set is used). The table unreachable → `limiter_unavailable`. In each case every tool call is
refused, whatever namespace it asks for: there is no default namespace and no "all of them".

**Who can write it.**

| Who | Can it write the pin? |
|---|---|
| The service runtime's own role | **No.** `dynamodb:UpdateItem` on its own partition with `dynamodb:Attributes` limited to `pk`, `sk`, `calls`, `expiresAt` and `ReturnValues` to `NONE`; `GetItem`; nothing else on the table (template test). A container that was talked into anything still cannot open a namespace |
| The initializer (`<prefix>-<env>-idp-init`) | Yes: `GetItem` and `UpdateItem` on `SERVICE#*` items — the same statement the switch and the limits are written with. **This is the writer**: action `set-service-identity-namespaces` |
| Whoever may invoke the initializer | by identity policy only: the function has no resource policy that admits another principal. In the deployment as described that is an account administrator. The Launchpad console's host cannot **directly** (it may invoke the applications and the directory function, and a test of Launchpad's template keeps `idp-init` out). What that host's role can reach indirectly — it may create roles named `launchpad-*` and functions that run under them — is not narrowed by anything here |
| The build host's role | No: it has no DynamoDB write and may not invoke the function |
| An account administrator, directly in DynamoDB | Yes, as with every item of the account. Such a write is not validated and leaves no line in the function's log; the runtime refuses a malformed pin (above) |
| The operator script (`cn_service_runtime_policy.py`) | Runs with the operator's credentials, but no command of it writes the pin (test); `show` prints it |
| The agent-access function (`<prefix>-<env>-agent-access-api`) | Yes — **the second writer**, behind the console's "open to agents". `GetItem` on this identity's control item, `UpdateItem` on it with `dynamodb:Attributes` limited to `pk`, `sk`, `namespaces`, `namespacesSetAt`, `namespacesSetBy`, `namespaceOpenings`, and a read of the namespaces table; nothing else. It cannot write the switch, the verification, the limits or a counter, and cannot create the item (template test) |
| Whoever may call the agent-access API | The owner and the maintainers of **that** namespace and a platform administrator, as a signed-in person (below). Not an agent's token, not the service principal, not the console's host |

**The action.** `{"action":"set-service-identity-namespaces","name":"launchpad","namespaces":["<id>"],
"expected":[],"by":"<who asks>"}`:

- `namespaces`: the pin from now on; `[]` takes it away (the runtime then refuses every tool call).
- `expected`: the pin the caller read (`[]` for none). **The write is conditional on it**: when the pin is
  something else by then — another operator changed it, or the caller never looked — nothing is written and
  the answer says what the pin is. Two changes made at the same time cannot overwrite one another unseen. The
  switch, the verification and the limits are separate attributes written by separate updates, so none of
  those writers can overwrite the pin or be overwritten by it.
- `by`: who asks, 1 to 256 printable characters, **as the invoker states it**: a Lambda function is not told
  who invoked it. `integration/scripts/coa-wiring set-namespaces` fills in the caller identity it reads from
  STS.
  A name that begins with `console:` (in any case, after leading blanks) is refused: that prefix is the mark
  of a change made in the console (below), and stated here it would make the console's records stand again
  after a change they do not describe.
- Refused before anything is written: an id of another shape, a duplicate, more than 10, a missing `expected`
  or `by`, any other key, an identity that does not exist.
- It enables nothing and needs nothing to be enabled: the pin may be set before or after the resource policy
  is verified.

**The console's writer: the agent-access API.** Three operations on one resource of the control-plane
API, `/namespaces/{namespaceId}/agent-access`: `GET` (the state: open or not, who opened it and when, how many
are open, the limit, and whether the caller may change it), `PUT` (open) and `DELETE` (close). They exist only
in a deployment with exactly one service identity; without one the paths answer 501 and the console says that
the environment has no agent channel.

- **Who decides.** The control-plane authorizer, with the Cedar action `manageAgentAccess`, which the owner
  and maintainer roles of a namespace and the platform administrator hold. The namespace is the one in the
  path; the request has no body. For an allowed `PUT` or `DELETE` the authorizer writes
  `agentAccessDecision = "<METHOD> <namespaceId>"` into its context, and for a `GET` it writes
  `canManageAgentAccess` (`"true"` only when that person would be allowed the action there). Only a person's
  token gets either: an agent's access token, the service principal and the roles-table-less development mode
  do not. Every request is decided anew: this deployment's API authenticates with IAM and the entry asks the
  authorizer for each request, so there is no cached authorizer result that a later request could ride on.
- **What the function does with it.** It is invoked by the API's entry only (a direct invocation is refused by
  the wrapper every control-plane function has). It writes only when the mark names exactly this method and
  this namespace, and records the verified `sub` and e-mail of that person. Opening needs the namespace to
  exist and be `ACTIVE` (read with a consistent read); closing does not, so a namespace that was archived or
  deleted can still be closed. Already as asked: nothing is written and the first opening's record stays.
- **The write.** One conditional update: the item must exist (the function never creates it — an identity
  that was not added by the initializer stays without one) and `namespaces` must still be what the function
  read; otherwise it reads again, three times at most, then answers 409 with nothing changed. The eleventh
  open namespace is refused (409). The last one closed removes the attribute: the endpoint then refuses every
  call with `no_namespace_pin`, and opening one again restores it at the next call.
- **Deleted namespaces.** An id whose namespace was deleted reads nothing, but it would keep one of the ten
  places, and no page is left on which to close it. Two things take it out. The console closes a namespace to
  agents as part of deleting it — the same `DELETE`, sent as the person who deletes, before the deletion; when
  it does not succeed the deletion goes on and the console says so. And every opening first takes out the ids
  that no longer stand for a namespace: the namespaces table answers, consistently, that there is no such
  record, or that the record is `DELETING`, `DELETED` or `DELETE_FAILED` — the states a namespace only reaches
  after somebody with the right to delete it asked for that. The count against the limit is made afterwards.
  It is on record: `agent_access_swept`, with the ids, the reason for each, the opening it came with and the
  verified person of that opening. **An `ARCHIVED` namespace is not taken out** (it can still be queried, and
  closing it is for its owner to decide, not a side effect of somebody else's opening), nor one in a state the
  function does not know, nor one whose record could not be read just then. A read, a closing, a repeated
  opening and a refused one take nothing out.
- **Fails to "not open".** No mark, a mark for another namespace, a token that is not a person's, an item
  that is missing or unreadable, a `namespaces` attribute the runtime itself would refuse: nothing is written
  and the answer is an error. A state that cannot be read is never shown as "closed" either: the console shows
  that it could not be read and offers no button.
- **The create form.** The console's create-namespace form has an "open to agents" box, ticked unless the
  creator clears it. It is the same `PUT`, sent by the console as the creator after the namespace exists; the
  create operation itself knows nothing of it and the function that creates namespaces has no new permission.
  When the `PUT` does not succeed the namespace stays closed and the page says so.
- **What it does not change.** Opening gives nobody a right to read: a call through an agent is carried out
  as the person it is made for, with that person's grant (§3a). The operator's action below works beside it and
  replaces the whole set; a namespace opened that way shows in the console as opened by the operator's
  way — and so does every namespace that was open before, whoever opened it in the console (above).

**The record — a weak one, and what makes up for it.** A change of the pin is an invocation of a function,
or a write to a table, and neither is a CloudTrail management event recorded by default with the real
identity (a deployment — a CloudFormation update and an `UpdateAgentRuntime` — would be). What there is
instead:

- **The initializer's line per change**: `idp_set-service-identity-namespaces` in the function's log group,
  with `name`, `principal`, `previous`, `namespaces`, `by` and `at` — who (as stated), when, from which pin to
  which. The item itself keeps the last `by` and `at`.
- **A line per refused attempt**: `idp_set-service-identity-namespaces_refused`, written before the function
  raises, with `name`, `by`, the `namespaces` and `expected` that were sent (as sent, on one line, cut to a
  length) and the reason. Somebody who tried and was stopped by the condition, or by the checks, is on record
  too.
- **An alarm**: `<prefix>-<env>-mcp-svc-<name>-namespaces-changed`, on a metric filter over the initializer's log
  group that counts the lines naming the action and the identity — one in five minutes raises it. Like the
  other two alarms it has no action (§2a): it is a state somebody looks at, and it is expected right after an
  operator changed the pin. **Known limit:** a change always counts (its line holds the event name as a whole
  word). Whether a *refused* attempt counts depends on how CloudWatch matches a term against the longer
  word `…-namespaces_refused`; that has not been tried on a real log group. Until it has, read the alarm as
  "the pin was changed", and look for refused attempts in the log itself.
- **The agent-access function's lines**: `agent_access_changed` per change made in the console, with
  `action` (`open` or `close`), `namespace`, `by_sub` and `by_email` — **the verified identity of the signed-in
  person**, not a statement —, `previous`, `namespaces` and `at`; and `agent_access_refused` per `PUT` or
  `DELETE` that was stopped, with the reason. They are in that function's own log group. **They do not raise
  the alarm above** (a change in the console is ordinary work and is recorded; the
  alarm stays for changes that go round the console). The console shows, on each data domain, who opened it
  and when.
- **The runtime's own line**: `service_namespace_pin_changed` (with `previous` and `current`) in the service
  runtime's log group, whenever a process reads a pin that is not the one it read last. This is the only
  record of a pin changed **by writing the table directly**, which passes the initializer and its log. It is
  written for the record alone: what a process remembers for it is never read to decide a call. Each process
  writes its own line; a process that has read no pin before has nothing to compare with. **Known limit:**
  that makes the line depend on a process living across the change. A gateway without MCP sessions starts a
  runtime session per call and an idle one ends after 60 s, so with that wiring most processes read the pin
  once and the line is rarely written; a direct write to the table may then leave no line at all. What
  always exists is the audit line of every call (§5), whose `namespace` shows which namespace was served
  when; and data events for the table, where they are turned on (below).
- **`by` is a statement, not an identity.** Whoever may invoke the function can state anybody; whoever may
  write the table can write any `namespacesSetBy`. Misstating it attributes the change to somebody else; it
  gives nobody a permission they did not have. Who really invoked the function is in CloudTrail only if data
  events for Lambda are recorded for it. This app does not turn them on and the deployment does not need
  them; **where a stronger record is wanted, turn on CloudTrail data events for the function
  `<prefix>-<env>-idp-init`** (and, for direct writes, for the table `<prefix>-<env>-mcp-service-calls`).

**When a change takes effect.** At the next tool call. The runtime reads the control item with a consistent
read at every call and uses nothing it remembers to decide one (what a process remembers is the deployed
runtime's ARN from SSM, for 30 s, which has nothing to do with the pin, and the pin it read last, for the log
line above). A call that has read the item is carried out under what it read: one that is under way when the
pin is changed or taken away runs to its end. **How long that can be** is the tool's own time budget — 45 s by
default, plus 2 s of grace — plus the steps between the read and the tool, each of which has its own
time-out: the two counter writes (the gate's clients give up after 2 s to connect and 3 s to read, and try
once more: about 10 s each at most) and then the check of the user's token (the realm's keys; `userinfo`
at 5 s). Normally those steps take milliseconds; with the table
or the identity provider slow, a call can end well after 47 s. That is the same as for the kill switch.

**It is still only the second lock.** The pin says which namespaces this endpoint serves; the grant says what
the caller may read there, and the namespace's owner makes it. A pin on a namespace nobody granted opens
nothing (`no_grant`); a grant on a namespace that is not pinned opens nothing (`namespace_not_pinned`, before
the grant is looked up). Both are tested with the real grant resolver. So an operator who may invoke the
initializer can make the endpoint serve less at will, and more only where an owner has granted the calling
user already.

## 3. What a service runtime does differently

- **Who may call is configuration. For whom, the request says (§3a).** The channel is
  `MCP_SERVICE_PRINCIPAL`'s. No request header is read (none reaches the container). A tool call with a
  valid user token is carried out as that user. A tool call without a user token is refused.
- **The namespace pin is the first check of what a call asks for.** Every tool call starts by reading the
  control item (§2b): not enabled, not verified, or without a pin, and the call is refused whatever it asks
  for. Then the pin: a namespace ID that is not pinned is refused before any argument is looked at and before any
  grant is looked up. The pin narrows; the grant still decides. Serve does not know the pin.
- **Only a call that carries a pinned namespace ID reads data.** A tool policy on the gateway reads a call's
  arguments, so a rule on `namespaceId` must see the ID of the data domain that is read. A call with no
  `namespaceId`, or with any value that is not shaped like a namespace ID (the control plane makes them as
  UUIDs; a data domain's name is lowercase letters, digits and hyphens), reads nothing, whether one namespace
  is pinned or several. It passes the counters and the user token like any other call. Then the tool asks
  what `list_data_domains` asks, which of the open data domains this user may view, and answers, not fails,
  with `{namespaceRequired: true, dataDomains, hint}`: the entries `list_data_domains` would answer, possibly
  none. When the value is, as a whole, the name of exactly one of those entries (its own record's, or the one
  recorded at a console opening), the answer adds `matchedNamespaceId` (that entry's ID) and `matchedBy:
  "name"`; failing that, when it is the display name of exactly one of them, `matchedBy: "displayName"`. The
  name comes first: it is unique and fixed when the data domain is made, and a display name is free text its
  owner may change. Only the entries of this user's own list are looked at, so a name of an open data domain
  this user may not view and a name of nothing get the same answer: trying names tells nobody which data
  domains exist. Its audit line is `ok` with reason `namespace_choice`, `namespace` `null` and
  `namespace_requested` the value the call gave (§5). The calling model repeats the call with an ID, and the
  user sees no failed call. An endpoint built without a way to ask the grant resolver (no deployed endpoint
  is) refuses such calls as the pin always did (`namespace_required`, `namespace_not_pinned`) and uses the one
  pinned namespace for a call without a value.
- **A seventh tool, `list_data_domains`.** It takes no argument and reads no data: it answers the
  namespaces that are open to agents **and** that the verified user of the call may view (the real grant
  resolver, asked per open namespace), each with its `namespaceId` and the name, display name and description
  of the namespace's own record (`MCP_SERVICE_DATA_DOMAIN_NAMES_TABLE`: one `GetItem` of `NS#<id>` / `METADATA`, limited
  to `PK`, `SK`, `name`, `displayName` and `description`), whichever way it was opened and whichever way the
  user holds the grant; when that record cannot be read, the names recorded at a console opening
  (`namespaceOpenings`, §2b), else the id alone. It passes the same gate in the same order as the other
  six — control item, concurrency bound, counters, the user token — so with nothing open it is refused with `no_namespace_pin`, and without a user token with
  `coa.identity.no_user`; it has an audit line like every call. The refusals `no_namespace_pin`,
  `namespace_required` and `namespace_not_pinned` end by saying what to do (open a data domain in the
  console; call `list_data_domains` first). The refusal of a
  `namespaceId` that is not the ID of an open data domain (`namespace_not_pinned`) does not say
  "that data domain is not open to agents": a calling model would tell its user so when
  the user has no grant, because a user without a grant is listed nothing and the model then passes the
  data domain's name. There are two sentences. On a deployed endpoint a name never reaches this refusal (it is
  answered with the list, above), so it hears the second one only for a UUID that is not pinned; the first is
  said by an endpoint without the grant resolver. A value that is the recorded name of an open data domain
  is told to be a name, and that the data domain is open and, if `list_data_domains` does not list it, not
  granted to this user. Any other value is told to be no ID of an open data domain, and that a data domain
  missing from the list is either not open to agents (its owner or a platform administrator opens it) or
  not granted to this user (its owner grants access): the endpoint does not say which, and says nothing of a
  data domain beyond "one of this name is open to agents". The refusal by the user's grant
  (`coa.identity.not_authorized`) adds that the data domain is open and that its owner changes the grant.
- **Options are an allow-list**, on `query`: `mode` absent or `standard`; `strategy` absent or `nl_to_sql`;
  `tierOverride` absent; `includeDebugInfo` absent or `false` (always sent to serve as `false`); `maxResults` at
  most 200 and `timeoutMs` at most 45000, each taking the cap when absent. `maxResults` of the other tools and
  `topK` are held to the same cap. A value outside is refused with the argument named; nothing is changed
  silently. An argument the tool does not declare is refused by name.
- **Default result size of `describe_schema` and `graph_traversal`.** With the cap (200) as the default,
  one call without `maxResults` returns 41,339 characters (`describe_schema`) and 101,448
  (`graph_traversal`) on one measured namespace. So these two tools use `defaultMaxResults` (25 unless
  configured, never above the cap) when the caller names none; an explicit `maxResults` is allowed up
  to the cap. `list_metrics` and `query` take the cap when absent; `rag_retrieval` defaults `topK`
  to 10. The applied default is on the audit line (`default_max_results`, §5). On that namespace
  `graph_traversal` without `maxResults` then returns 17,178 characters (25 entities, 31 relationships);
  `describe_schema` without it **returns 41,339 characters all the same** — the namespace has 19 classes, fewer than
  25, so the default removes nothing, and the size is the classes' properties. What `maxResults` does and does
  not bound, read from the code:
  - `describe_schema`: the number of **classes** (mapped classes first, then by label). Properties are read in
    one query for all returned classes with a row limit of 5 × `maxResults` — rows, not properties (a property
    with two labels is two rows), and across all classes, not per class; what is beyond is dropped without notice.
    The length of labels and descriptions is not bounded. `includeProperties: false` leaves the properties out.
  - `graph_traversal`: the number of **entities** discovered. Relationships have their own cap,
    max(50, min(5000, 20 × `maxResults`)): 500 at 25, 4000 at 200, and never fewer than 50 allowed. Each is four
    fields with full IRIs, so **relationships, not entities, are the larger part of the text**, and 25 lowers
    their ceiling but does not make the answer small in a dense graph. Nothing bounds the characters.
  - Not built: a character budget on the service runtime (an answer over it is replaced by an error
    naming the arguments that narrow it — `maxResults`, `maxDepth`, `relationshipFilter`, `classFilter`,
    `includeProperties`), which would bound what reaches a model whatever the graph looks like; and compact
    JSON instead of the stock two-space indentation for the service tools.
- **What `describe_schema` includes when the caller does not say (`defaultIncludeProperties`).** The tool's
  `includeProperties` defaults to `true`, and it is the properties that make the answer large: the
  same namespace returned 41,339 characters with the default of 25 classes, and 19,045 / 2,046 with small
  explicit `maxResults`. An identity may set `defaultIncludeProperties`; the service runtime then uses that value
  when the caller leaves `includeProperties` out (or sends `null`), and passes an explicit `true` or `false` on
  unchanged. `includeProperties: null` means "left out" (the gateway's copy of the schema
  does not allow `null`, so a call through it cannot send one), and every audit line has the key (§5).
  The stock tools (signed-in users) are not touched.
    - **Not configured**: properties are included,
    and the published tool list is the stock one (a test compares all six tools'
    schemas and descriptions with a snapshot).
  - Configured `false`: `describe_schema` without the argument returns classes without their properties; a
    caller that wants them sends `includeProperties: true`. The published schema then says `"default": false` and
    the description "(default False on this endpoint)", so **the calling gateway must synchronize its target
    again** (§4). How much smaller the answer is has not been measured on this code.
  - The line of a call says when the endpoint chose (`default_include_properties`, §5).
    - **Setting it to `false` is a trade.** It gives a smaller first answer and costs a second call for
    any agent that needs property names (to write a query, say). The alternative is a smaller
    `defaultMaxResults`.
- **Published input schema.** FastMCP derives it from the tool signatures. Published as `anyOf [integer, null]` with `default: null`, an optional numeric
  argument leads one model family to send `"10"` as a string, which the gateway refuses by schema; the model then retries without the argument and gets the
  unbounded answers above. So
  `maxResults` (four tools), `tierOverride`, `timeoutMs`, `topK` are a bare `{"type": "integer"}` and `minScore`
  a bare `{"type": "number"}`, none of them required. `maxDepth` is `integer` with default 2. The
  server takes absent and `null` alike as absent. Optional strings, booleans and lists are
  published as `anyOf [..., null]`. The stock tools (signed-in users) keep the derived schema. **After a deployment
  that changes a tool schema the calling gateway must synchronize its target again** (§4).
- **Disabled until enabled.** Every tool call starts with a consistent read of the principal's `CONTROL` item.
  The call is served only if (1) the item exists and says `enabled` true, (2) the ARN in SSM `…/runtime-arn`
  (remembered for 30 s) is an ARN of **this** runtime — the container is told its own name
  (`MCP_SERVICE_RUNTIME_NAME`), and the id in a runtime's ARN is `<name>-<suffix>` — and (3) the item's
  `verifiedRuntimeArn` equals that ARN. No item — a new deployment — means refused ("This service identity is not
  enabled"). So a runtime that has no resource policy yet exposes nothing.
- **A replaced runtime.** CloudFormation creates a replacement before it deletes the old runtime, and it can
  only do so under a new name (the name is fixed and unique in the account; a replacement that kept the name
  would fail to create). The replacement has no resource policy. While the stack's parameter still names the old
  runtime — until the stack updates it, or for the whole time of a failed update and its rollback — the
  replacement sees an ARN that is not its own and refuses (2). Once the parameter names the replacement, the
  old runtime refuses for the same reason and the replacement refuses by (3) until `put`, `verify` and `enable`
  have run for it. A synth test shows that the name the runtime is told is the name it is created under.
- **Two conditional counters per tool call**, minute then day, each one atomic update of one item
  (`calls < limit`), shared by all instances of the runtime. Concurrent calls do not disturb one another: a
  failed condition always means the limit. The limits come from `CONTROL` when it carries them, else from
  configuration. A call refused by the day limit has been counted in its minute. Throttling and internal errors
  of the table are tried three times; then, and on any other error, the call is refused.
  Outcomes are distinct: `disabled`, `policy_unverified`, `rate_minute`, `rate_day`, `limiter_unavailable`.
- **Per instance**: at most 4 tool calls at once (one over is refused, "busy"); the wait for serve is bounded by
  the call's `timeoutMs` (or the cap) plus 2 s. A call stopped by that bound is answered as an error, but the
  serve invocation behind it runs on: `query` until its `timeoutMs`, the other tools — which pass no budget to
  serve — up to the transport timeout of 120 s. That costs serve time, not correctness. The 4 are places in
  one instance (microVM) of the runtime, not a number for the identity: instances do not know of one another,
  and a gateway that starts a runtime session per call (below) puts each call in an instance of its own. What
  holds across instances is the two counters above.
- **The budget of a call** (`maxTimeoutMs`, default **45 s**). It has to hold the one
  thing that is slow through no fault of the question: serve's microVM being replaced while the call is under
  way (§5). Measured: the call is cut up to 5 s after it was sent and the new microVM answers 7 to 19 s after
  the old one ended, so up to about 28 s with the answer — which 30 s would hold only just (the attempt that
  is answered would start with 6 s left). 45 s leaves 17 s, and further attempts may begin until 35 s after the cut.
  **Why not more**: what a caller waits at most is the budget, plus the 2 s above, plus what the gateway adds
  outside the container (about 3 s measured) — 50 s — and that must stay under the shortest wait in the calling
  chain:

  | Link | Waits | Source |
  |---|---|---|
  | The console's "try a tool" call to the gateway | **60 s** (the console host's proxy in front of it waits 3,600 s) | `launchpad/backend/app/services/mcp_client.py` (`_rpc`, `timeout=60`); `launchpad/infra/ec2/nginx-site.sh` |
  | An agent's gateway client (self-built harness) | 300 s for a read; 30 s to connect or write; no limit per tool call | `mcp` 1.28.1 `streamablehttp_client` defaults (`httpx.Timeout(30, read=300)`), Strands `MCPClient` 1.47.0; the template passes neither |
  | An agent's tool call (DeepSeek harness) | the turn's time limit, at least 60 s; 600 s by default | `harness_dsh/engine.py.tmpl` (`LAUNCHPAD_DSH_TOOL_TIMEOUT_MS`) |
  | A turn of an agent | its `timeout_seconds` (3,600 s by default) | Launchpad's agent settings |
  | AgentCore gateway invocation; AgentCore runtime request | 15 minutes each | AWS, "Quotas for Amazon Bedrock AgentCore" (the commercial page; not checked for the China regions) |
  | The model | nothing: it is not waiting while a tool runs | — |

  So the limit is the console's 60 s, which leaves room for a budget of about 50 s; 45 s keeps 10 s spare. An
  identity that needs more can be given it (`maxTimeoutMs`, up to 120000), at the price of the console's "try
  a tool" giving up before a call that uses it all; the agents' own calls are not affected below 300 s. A test
  holds the default under 60 s and checks the console's number where its sources are next to COA's. No
  deployment check sends a call near the budget through the gateway: the wiring smoke asks short questions.
  To check it on a deployment, ask through the gateway a question that runs longer than 30 s and read
  `outcome` and `duration_ms` on its audit line (§5).
- **One serve session** per verified user and namespace, whatever `Mcp-Session-Id` says. `cmSessions`
  configures a pool of up to 4 sessions per user instead of one. The number of serve microVMs is that of the
  users active within serve's idle timeout (§3a).
- **Sessions of the service runtime itself.** A gateway with MCP sessions off may start a new runtime session
  (microVM) per call. Sessions held ≈ call rate × idle timeout: at one call a second the service default of
  900 s would hold about 900 against an account-wide quota of 2500 active sessions (Service Quotas;
  an account may be shared), 60 s holds about 60. 60 s is the smallest value the CDK construct accepts
  and the default here. AgentCore in `aws-cn` accepts it: the value is in the runtime's definition in the
  stack's template, and the stack is created with it.
  The existing runtimes pass no lifecycle setting (900 s / 28800 s are the service defaults). Enabling MCP
  sessions on the gateway target removes the problem at its source.
- **The token for serve** is the verified user's own token. The runtime requests no token of its own and
  reads no secret. The connection to `userinfo` trusts exactly one CA, the entry's, which
  the runtime reads from its SSM parameter at each request. The connection does not trust the system's roots,
  and it is never an unverified connection. The runtime refuses the call when the CA is missing, unreadable
  or not a certificate (`user_check_unavailable`).
- **Every tool is marked read-only.** `tools/list` gives each of the seven tools the MCP tool annotations
  `readOnlyHint: true` and `openWorldHint: false`, as the stock runtime gives its six: each reads, and its
  domain is the namespace's own data. A client that finds no `readOnlyHint` treats a tool as one that writes
  and asks a person before every call. The audit line, the query trace history and the call counters are what
  the service records about a call, not a change the tool makes. `destructiveHint` and `idempotentHint` are
  not set: they mean something only for a tool that is not read-only. A calling gateway shows the annotations
  only after it has synchronized the target again (§4, "After a deployment that changes a tool's published
  schema, description or annotations").
- `initialize` and `tools/list` touch neither the identity provider nor the table. Start-up checks names
  only, and refuses: authentication disabled, no table name, a user issuer or a `userinfo` URL that is not
  `https`.

## 3a. The end user of a call

**Where the identity comes from.** `params._meta` of a `tools/call` request:
`coa/user-token` (the user's access token, as text) and `coa/caller-ref` (an object: `agentId`, `sessionId`,
`turn`, `userSub`, `noUserReason`). Measured: `_meta` reaches a runtime's container
unchanged through a gateway, and so does anything the calling side puts there — the carrier proves nothing,
so the runtime verifies the token itself. It is not a tool argument (a model would fill it in; an undeclared
argument is refused by name) and not a header (none reaches the container). That the MCP library hands
`_meta` to a tool is tested through the server's HTTP transport.

**The order inside a tool call:**

1. the namespace pin; 2. the option allow-list; 3. the per-instance concurrency bound; 4. the gate (kill
switch, verified runtime, the two counters) — **all four before the token is looked at, and counted for the
service identity whoever the call is for**; 5. the identity (below); 6. the stock tool as that identity.
(The control item — kill switch, verified runtime, pin, limits — is read first, then 1 to 3, then the two
counters. Still all before the token is looked at.)

**Step 5, in this order; the first that fails refuses the call:**

| Check | Refusal (`reason` on the audit line) |
|---|---|
| The `coa/user-token` key is there (an absent or emptied `_meta` is the same as no key) | `user_token_missing` (text code `coa.identity.no_user`; `no_user_reason` = what the caller stated, else `not_stated`) |
| The key holds a non-empty string without surrounding space, at most 8192 characters | `user_token_malformed` |
| `alg` is `RS256` with a `kid` of the realm's key set; the signature verifies; `iss` is the realm's issuer; not expired (30 s of clock tolerance) | `user_token_invalid`; expired: `user_token_expired` |
| `aud` itself names `coa-mcp-delegated` (a `client_id` claim does not stand in for it); `azp` is `launchpad-web` | `user_token_audience` |
| `iat` and `exp` are whole numbers at most 900 s apart; `sub` and `email` are there | `user_token_claims` |
| `coa/caller-ref.userSub` equals the token's `sub` | `caller_ref_mismatch` |
| *(a sealed token only)* the digest of the token's `sub` is the one the token was sealed under | `user_token_sealed_binding` |
| The identity provider's `userinfo` answers 200 for this token and this `sub` (below) | 401: `user_inactive`; anything else: `user_check_unavailable` |
| The realm's keys can be fetched | `user_check_unavailable` |

The key holds the token as it is, or — from 1.0.11 — sealed for this runtime; a sealed one is opened first
("A token sealed for this runtime", below), and what comes out goes through every row of the table.

**Nothing becomes a call of the service principal**: not a call without a token, not a token that fails
a check. The stock tools' own helpers refuse a second time. They resolve the grant for the verified user only,
and they forward only that user's token to serve (`server._verified_end_user`). A different verifier
could not make a call run as the service principal either.

**Still valid?** Verification is offline, and Keycloak keeps a token valid until it expires (15 minutes) after
the account was disabled or the user signed out. So the runtime asks the realm's `userinfo` endpoint with the
user's token (`<issuer>/protocol/openid-connect/userinfo`, through the entry, trusting the entry's CA from its
SSM parameter and nothing else; no redirect is followed). Measured against the real image: 200 while the
session lives; **401 after `disable-user` and after a sign-out**. A 200 is remembered for 60 s per token, never
past the token's `exp`; a refusal is not remembered. So a disabled user's token stops working here within a
minute. A token past its `exp` but inside the 30 s tolerance is not asked about (the provider would only say
"expired"). Token introspection does not work for this: asked by the service client, the
provider answers `active: false` for a live token whose audience does not name that client (measured).
Anything but 200 or 401 — the provider unreachable, another status, an answer about another subject —
refuses the call. An outage of the identity provider therefore refuses every call whose token was not
confirmed in the last 60 s. The request waits 5 s at most, and while it waits the call holds one of the
instance's concurrent places (4 by default): with the provider hanging, calls that carry a token can keep
all of them for 5 s each, and other calls on that instance are then refused as `busy`.

**As that user.** The stock tool resolves the grant for the user — by e-mail and groups, exactly as for a
user signed in to the web app — and calls serve with the user's own token; serve verifies it again and applies
the user's table, column and metric restrictions. What follows:

- A user without a grant on the pinned namespace is refused (`no_grant`, text code
  `coa.identity.not_authorized`).
- A user in the `Admin` group keeps the global role. The pin, the six read-only tools and the option allow-list bound an administrator like
  everyone else.
- The limits, the kill switch and the alarms are the service identity's; there is no per-user limit.
- Each user has their own serve session (microVM) per namespace: serve's sessions are keyed by caller, and two
  callers are never put on one. Serve itself identifies every request by its own token (tested). The cost is
  a cold serve microVM for a user's first call after a quiet period, and as many microVMs as there are users
  active within serve's idle timeout.
- In the query trace history a user's query is filed under the user (label: the e-mail) with entry
  `mcp-service`. Serve decides that from the verified token's audience, not from a label in the request.
  `agentId`, `sessionId` and `turn` of
  `coa/caller-ref` are stored with the record (`callerRef`, `query-trace-history.md` §5.4); `turn` may be an
  opaque id of at most 64 characters. The console's query history shows such a record under the person's
  e-mail (not as "Service identity") and lists the calling agent, its conversation and the turn on the
  record's page, labelled as the caller's own word.

**What the caller is told.** A refusal for the identity carries a stable code in the tool error's text:
`coa.identity.token_malformed`, `token_invalid`, `token_expired`, `token_audience`, `token_claims`,
`user_inactive`, `unavailable` (the audit reason `user_check_unavailable`), `caller_ref_mismatch`;
`coa.identity.not_authorized` when the user's grant does not allow the call, and `coa.identity.no_user` when no
user was named (always a refusal. Its text is `coa.identity.no_user: no data was read
(reason: <word>). <sentences>`: the word is the stated `noUserReason` when it is one this endpoint has
sentences for and `not_stated` otherwise, and nothing else the caller wrote is repeated. The sentences say what
happened, whether asking again helps and who can change it — the calling agent's model retells them to the
person who asked, and the Launchpad console shows its own sentence for the word, which is why the word comes
first. Launchpad's Gateway interceptor refuses the same call with the same words. One word is about the
gateway rather than the caller: `interceptor_missing` — the gateway in front of this service has no
interceptor, the calling console therefore sent nobody's token, and an administrator has to attach it). After each of the two codes comes that fixed text and
nothing else: **no subject, no namespace id, nothing of the grant resolver's own text**
("User '<sub>' has no grants on namespace '<id>' …").
A tool error is read by the calling agent's model and shown to its user; who was refused and where is on the
audit line (`principal`, `end_user`, `namespace`, `reason`) and in the resolver's log lines
(`grant_lookup_empty`, `cedar_access_denied`). A grant that could not be read at all — not a refusal — is
answered "The grant for this call could not be read; try again later", without a code, and stays `error` on
the line. No message, log line or audit line contains a token or a part of one.

**A token sealed for this runtime (1.0.11).** The token above is a bearer token, and between the calling
console and this runtime it passes places that can record a request: the gateway's application log and this
runtime's own, where an operator has AgentCore deliver them (measured: both hold the request with the
token). So the calling console encrypts the token before it leaves the console's process, under a KMS key
that only this runtime's role can decrypt with, and what arrives in `coa/user-token` is an *envelope*:

```
lpe1 . base64url(json(context)) . base64url(KMS CiphertextBlob)
```

`context` is the KMS encryption context the token was encrypted under — authenticated by KMS (a context that
differs in one character does not decrypt), not secret, written to CloudTrail with every use, and so without a
token or a person's identifier in it:

| Key | Value | What this runtime compares it with |
|---|---|---|
| `lp:use` | `coa-user-token/1` | the fixed value; the key's policy allows no other use either |
| `lp:agt` | the agent the envelope was made for | `coa/caller-ref.agentId`, which the calling gateway's interceptor writes |
| `lp:sub` | a digest of the user's subject (SHA-256, the first 16 bytes) | the digest of the verified token's `sub` |
| `lp:jti` | the calling console's own token the envelope was made for | nothing; it is on the key service's record |
| `lp:exp` | when that token ends, unix seconds | the clock, with the 30 s of tolerance a token's own `exp` gets |

Opening one (`coa_mcp/sealed_token.py`), in this order; the first that fails refuses the call:

| Check | Refusal (`reason` on the audit line; the code the caller reads) |
|---|---|
| Three segments, canonical base64url, a context of exactly the five keys in its one spelling (keys sorted, no space), printable ASCII values, `lp:exp` of 1 to 12 ASCII digits | `user_token_sealed_malformed` (`token_malformed`) |
| `lp:use` is this use | `user_token_sealed_malformed` (`token_malformed`) |
| `lp:exp` has not passed | `user_token_sealed_expired` (`token_expired`) |
| `lp:agt` is the agent `coa/caller-ref` names (a reference that names none is refused too) | `user_token_sealed_binding` (`caller_ref_mismatch`) |
| KMS decrypts it under that context with a key of this runtime's configuration | not this key's ciphertext, or another context: `user_token_sealed_invalid` (`token_invalid`). KMS cannot be asked, the key is disabled, this role may not use it, no key is configured: `user_token_sealed_unavailable` (`unavailable`) |
| What comes out unpacks to a token | `user_token_sealed_invalid` (`token_invalid`) |

The first four cost no request to KMS. Then the table of step 5 applies to the token, and last the digest
of its `sub` is compared with `lp:sub`. What this is built on, each with a test:

- **The key is named.** KMS reads the key off a symmetric ciphertext when a `Decrypt` names none, and
  decrypts with any key the caller may use (measured). The runtime decrypts with the keys of
  `MCP_SERVICE_USER_TOKEN_KEYS` only — key ARNs, never an alias: an alias can be pointed at another key —,
  names the key in every request and does not take an answer that names another one.
- **Nothing that was decrypted is kept.** Every call asks KMS: a key that is disabled refuses the next call.
  The confirmation with `userinfo` is still remembered per token, by its digest.
- **Sealing vouches for nothing.** The checks of the envelope come on top of the token's own; none replaces
  one. In particular the agent in `lp:agt` is compared with a label the calling side wrote: it keeps a
  call's audit line from naming another agent than the one the console sealed for, and decides nothing else.
- **Nothing of it is logged**: no envelope, context value, plaintext or text of a KMS error — the reason,
  and for a failed request the error code (`sealed_token_decrypt_failed`).

**The key** is the MCP stack's, one per service identity that names `userTokenSealerRoleArn`
(`<Service>UserTokenKey`, symmetric, rotated by KMS, deleted with the stack after KMS's seven days). Its
policy is the whole of who may use it; the runtime's role has no KMS statement of its own:

| Statement | Principal | Actions |
|---|---|---|
| `AccountAdministersTheKey` | the account | the administration of the key, action by action (describe, key policy, rotation, tags, aliases, enable / disable, deletion). No wildcard, and none of `kms:Encrypt`, `kms:Decrypt`, `kms:ReEncrypt*`, `kms:GenerateDataKey*`, `kms:CreateGrant`: no IAM policy — an administrator's included — can decrypt with the key or hand out a grant |
| `TheServiceRuntimeDecrypts` | this identity's runtime role, named | `kms:Decrypt`, only with `lp:use` in the context |
| `TheConsoleHostEncrypts` | the account, on the condition that the caller's ARN is `userTokenSealerRoleArn` | `kms:Encrypt`, only with `lp:use` in the context. The role is in a condition and not named as a principal because the console's stacks are deployed beside this one — KMS refuses a policy that names a role which does not exist — and a rebuilt host is a new role of the same name; so the role needs an IAM statement of its own as well (the console's host template), limited to keys that carry `userTokenKeyAlias` |

Whoever wants the plaintext of a sealed token without being this runtime has to do one of these, each of
which CloudTrail records: rewrite the key policy (`kms:PutKeyPolicy`); change the trust policy of the
runtime's role; or run code as that role without changing either — a runtime created with the role
(`iam:PassRole` on it) or this runtime given another image (`UpdateAgentRuntime`). The key's ARN is in
`<ssm prefix>/mcp/service/<name>/user-token-key-arn` for the console's deployment to read.

**Which form is taken** is the control item's `userTokenForm`, read at every call like the pin:

| `userTokenForm` | A clear token | A sealed token |
|---|---|---|
| the attribute is absent (an environment not switched yet), or it is the string `either` | verified as before | opened |
| anything else — `sealed`, another spelling of it, another type | refused unread: `user_token_not_sealed` (the caller reads `token_malformed`) | opened |

A slip of the hand in the item therefore refuses calls; it never quietly keeps clear tokens accepted. Only an
operator writes the attribute (`cn_service_runtime_policy.py token-form --form sealed | either`, which reads
it back; `--check-only` for a gate): the runtime's role may write the four counter attributes of its item
and nothing else, the function that opens data domains has no such attribute in its list, and no action of
the initializer touches it. What reads `sealed` in an upgrade and what the two directions of a rollback are:
the console's interface document `coa-delegation.md`, §7. A value that starts like an envelope is never
tried as a clear token.

**A long turn and its tokens.** The console's back end hands a running turn a fresh token three minutes
before the old one expires, so calls of one `caller_turn` can arrive with different tokens. Nothing here
assumes one token per turn: every call is verified on the token it carries, and the "still good" answer is
remembered per token, so the first call on a renewed token asks the identity provider once more.

**Trying it locally with real tokens** (no AWS access; about four minutes, two of them waiting for a token to
expire):

```bash
uv sync --frozen --all-packages            # the script imports the MCP server and serve
idp/scripts/run_local.sh --keep            # the identity provider's gate, left running
# export what run_local.sh exports (IDP_BASE_URL, IDP_ENTRY_ORIGIN, IDP_BOOTSTRAP_CLIENT_ID/_SECRET,
# IDP_GATE_CA_FILE, IDP_GATE_STATE_DIR, IDP_GATE_KC_MGMT_URL, IDP_GATE_JWKS_ORIGIN, IDP_GATE_LAUNCHPAD_ORIGIN,
# IDP_ADMIN_USERNAME, and any value for IDP_ADMIN_PASSWORD and IDP_GATE_ADMIN_NEW_PASSWORD), then:
uv run --frozen --no-sync python idp/scripts/verify_end_user.py
idp/scripts/run_local.sh --down
```

It signs users in through the console's login client, takes their access tokens with the refresh token, and
sends them through the service runtime's code over its HTTP transport into serve's own token verification: 33
checks (a valid token; the console's and the web app's ID tokens, a service identity's own token, a refresh
token; a wrong signature, a changed payload, `alg` `none` and `HS256`; another login client with the same
audience; a user without a grant; a mismatched and a missing `userSub`; no token; a disabled user, a signed-out
user; a 20-minute token; an expired token; nothing of a token in the log). The grants table, serve's query
engine and the gate's table are stand-ins there.

**Checks on a deployed runtime.** In this
order, after the go-live steps of §4 (the identity enabled, the gateway target created). Steps 2, 3 (the
console's "try a tool" half) and 5 are what `integration/scripts/coa-wiring smoke-user-token` does: two calls
without a token (one stating `system_task`) and two invalid tokens, all four of which must be refused,
and a call as a signed-in synthetic account through the console, with the five
audit lines read back (`--coa-checks`).

1. *The settings arrived.* The service runtime's `MCP_SERVICE_USER_*` variables name the realm's issuer, the
   key-only listener, `coa-mcp-delegated` and `launchpad-web`; serve's `JWT_CLIENT_ID` ends in
   `coa-mcp-service,coa-mcp-delegated` and `COA_DELEGATED_AUDIENCE` is set (`get-agent-runtime`, read-only).
2. *A call without a token is refused*: `coa-wiring smoke-ungranted` — the text carries
   `coa.identity.no_user`, the audit line says `refused` / `user_token_missing` and has no `identity`. Data is
   read with `smoke-granted`, which signs a synthetic account in to the console and makes the six tools' calls
   as that account.
3. *A call with a user's token, through the gateway* (the console's "try a tool" for a signed-in user who
   holds a grant, or one agent turn). Expected: an answer; the audit line `identity: user` with `end_user` =
   the user's subject and `end_user_email`; a trace record with entry `mcp-service` under the user's e-mail,
   with `callerRef`. **This is the step that shows the whole chain** — agent runtime, gateway, interceptor,
   this runtime, serve. The two keys are written by the gateway's interceptor and by nothing else: the
   console and an agent's runtime never hold the user's token. So if the call is refused with
   `coa.identity.no_user` and the line says `user_token_missing`, the interceptor did not write them, and
   `no_user_reason` on the line says which case it is. `interceptor_missing`: the console's ledger knows
   of no interceptor on the gateway, so it sent no token at all — attach it
   (`launchpad/scripts/attach-interceptor.sh --apply`, then `--check`). `not_stated`: the console sealed
   a token for an interceptor that is not in the gateway's request path any more (somebody took the
   function off the gateway), or the call came from code that carries nothing — check with
   `attach-interceptor.sh --check`.
4. *The keys are reachable from the runtime's network*: step 3 succeeding shows it. `user_check_unavailable`
   on every call with a token, with `end_user_token_unverifiable` in the runtime's log, is the key listener
   (the third security group); with `end_user_check_failed`, it is `userinfo` through the entry (the egress
   rule, the CA parameter, or the entry's forwarding of the realm's path).
5. *A user without a grant*, same way: refused with `coa.identity.not_authorized`; the line `refused` /
   `no_grant`, `identity: user`.
6. *A disabled user*: sign a test user in to the console, make one call (an answer), run `disable-user`
   (`idp.md` §8), wait a minute, call again with the token the console still holds — in practice the console
   ends its own session on the provider's logout notice and cannot get a new token, so this needs a turn that
   is already running or a token kept by hand. Expected: `coa.identity.user_inactive`.
7. *Other targets do not get the token*: a call to any other target of the same gateway, with the target
   echoing or logging its `_meta` — the two keys must be absent. That is the console's interceptor; it is the
   only thing between a user's COA token and an unrelated tool back end.
8. *The interceptor failing* must not take the gateway down (an exception in it turns every call of the
   gateway into "internal error"): the console's side, to be checked there.

## 4. Runbook

Initializer actions are direct invocations of `<prefix>-<env>-idp-init` (see `idp.md` §8). The policy script is
`scripts/cn_service_runtime_policy.py`, run with the operator's own credentials. No secret appears in a
payload, a response, an argument or a log. Every command of the script names its deployment:
`--resource-prefix <prefix> --env <env>` have no default, and a frozen environment is refused.

**First go-live, in this order.** Data is reachable only when the identity is enabled, a data domain is open
to agents, and the user of the call holds a grant. Enable the identity before you grant anybody a role. A tool call
without a user token then passes the gate, is counted and is refused. That call exercises what cannot be
tested while the identity is disabled, and it reads nothing.

1. Deploy the identity stack. `{"action":"add-service-identity","name":"launchpad"}` →
   `principal`, `credentialsSecretName`. The client is created **disabled**: no token can be requested until
   step 7.
2. Set `mcp_service_identities` and deploy **authnz, serve, mcp**. The service runtime now exists and refuses
   every tool call ("not enabled"); `initialize` and `tools/list` answer. No namespace is named at this
   deployment (§2b): it does not have to wait for the data, and it is the same deployment as the first one of
   everything else if the identity of step 1 exists by then. Then set the retention of the runtime's log
   group, which AgentCore creates and this stack does not manage (it holds the audit lines):
   `aws logs put-retention-policy --log-group-name /aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT
   --retention-in-days 90` (the runtime id is stack output `Service<Name>RuntimeId`). Repeat after a
   replacement of the runtime: the new runtime has a new group.
3. `cn_service_runtime_policy.py put --name <name> --region <region> --resource-prefix <prefix> --env <env>` —
   the policy on the runtime and on the
   endpoint, for the role in the deployment's configuration (read from SSM, not from the command line). `put`
   first withdraws any earlier verification: a policy that is written again has not been verified.
   **The caller role must exist by now.** With a role that does not exist the service refuses the policy:
   `ValidationException: Invalid principal in policy` (measured). The deployment of step 2 does not look at the role, so
   this is the first place a missing role shows: Launchpad's base stack, which creates its gateway role, comes
   before this step.
4. **Wait at least a minute**, then
   `cn_service_runtime_policy.py verify --name <name> --region <region> --resource-prefix <prefix> --env <env>`,
   **with administrator-equivalent credentials**, and keep the output: it shows the probe's refusal for the
   record. It checks both documents against the expected one and invokes the runtime as a principal other than
   the allowed role — the operator's own, and `--deny-test-role-arn <role>` as well if given (required when the
   operator is the allowed role) — until it has been refused three times in a row, for at most 120 s. A refusal
   counts only if it is an `AccessDeniedException` whose message ends "with an explicit deny in a
   resource-based policy" (the text measured for a role with `bedrock-agentcore:*` and for an
   administrator). A principal that merely lacks permission is refused too, without any policy; `verify` reports
   that as "refused, but not by the resource policy" and does not count it. Measured: the Deny applied 19 s
   after the put for one principal and between 19 s and 41 s for another. Only on success does it record the
   runtime and the caller role as verified. Anything else is a failure, and the runtime stays disabled.
5. **A person reads `cn_service_runtime_policy.py show`** and compares the line "configured caller role" with
   the ARN of the gateway role of the Launchpad environment that is to call this runtime. No check can catch a wrong role in the
   configuration: the policy is written for whatever role is configured, and `verify` only proves that everyone
   else is denied.
6. `{"action":"disable-service-identity","name":"launchpad"}` once. Harmless on a new identity; it proves that
   the initializer can write the control item — the kill switch — before anything is switched on. The response
   must say `"control": "disabled"`.
7. `{"action":"enable-service-identity","name":"launchpad"}`. Refused unless step 4 passed for the runtime that
   is deployed now **and** for the caller role that is configured now. It enables the client, then the control
   item.
8. **Read one token's claims** (the command is below). Expected: `sub` equal to the
   configured principal; `aud` containing `coa-mcp-service` and no client of COA's web or MCP proxy; **no
   `groups`, no `email`**; `exp` − `iat` = 300. The service runtime sends this token to nobody. Serve accepts
   the audience `coa-mcp-service` and gives the administrator bypass by a token's groups, so a token of this
   client must carry no group. On any deviation, run `disable-service-identity`. This step comes after step 7
   because the client cannot issue a token while it is disabled.
8a. **Open a data domain to agents** (§2b), once the namespace exists. This is done **in the
   console**: the create-namespace form opens the new namespace unless its box is cleared, and the namespace's
   page has the button — the owner, a maintainer or a platform administrator, no command and no deployment.
   It is not part of the wiring: the gateway target is created, smoke-tested (`coa-wiring smoke-channel`: a
   call without a user token is refused, with `no_namespace_pin` while nothing is open) and registered in the
   tool catalog before any namespace is open. The operator's way stays:
   `{"action":"set-service-identity-namespaces","name":"launchpad","namespaces":["<namespace id>"],"expected":[],"by":"<who>"}`,
   or `integration/scripts/coa-wiring set-namespaces`, which reads the pin, writes it on that condition and
   reads it back; it replaces the whole set and raises the alarm of §2b. Until a namespace is open every tool
   call is refused with `no_namespace_pin`, so the smoke call of step 9 would not get as far as the identity
   check. Nothing is readable yet: there is no grant.
9. **Smoke call without a user.** Launchpad makes it through its gateway, because only the allowed role can
   invoke the runtime. Hand the runtime ARN (stack output `Service<Name>RuntimeArn`) to Launchpad for the
   gateway target, and recommend MCP sessions on the target. The call is `tools/list`, then one tool call for
   an open data domain. The tool call **must be refused** with the code `coa.identity.no_user` in its text.
   The text names neither the principal nor the namespace. The audit line says `refused` /
   `user_token_missing` and names both. The refusal does not depend on anybody's grant.
   Launchpad's side of this step is `integration/scripts/coa-wiring` (`integration/README.md`): `precheck`,
   `create-target`, then `smoke-ungranted`, which asserts exactly this refusal. The refusal shows that the
   call passed the gate (the control item, and the `dynamodb:Attributes` condition on the counters) and that
   the audit line reached the log. Then look at the two metrics (namespace `<prefix>-<env>-mcp-service`). Both
   count the line.

   `limiter_unavailable` instead points at the table or its IAM condition.
10. **Grant people** (the identity provider's group `launchpad-users`, or the
    accounts that are to read the namespace; `ontology-analyst` or `data-analyst`). A grant to the service
    principal has no effect.
11. A call that returns data, again by Launchpad through its gateway (`coa-wiring smoke-granted`: the six tools
    once each, and the calls that must be refused; made as a signed-in synthetic account that
    holds a grant, plus one call without a token that must be refused). **The first call after a quiet period may
    be slow or cut and may need repeating** (cold serve microVM).

Reading a token's claims (step 8), from a host that reaches the entry and may read the secret. It prints the
claims only; the secret and the token are not printed and not passed on a command line:

```bash
python3 - <<'PY'
import base64, json, ssl, urllib.parse, urllib.request
import boto3
NAME, CA = "launchpad", "coa-entry-ca.pem"   # the CA file of entry.md section 11
s = json.loads(boto3.client("secretsmanager").get_secret_value(
    SecretId=f"<prefix>-<env>-idp/service/{NAME}")["SecretString"])
body = urllib.parse.urlencode({"grant_type": "client_credentials",
    "client_id": s["clientId"], "client_secret": s["clientSecret"]}).encode()
with urllib.request.urlopen(urllib.request.Request(s["tokenEndpoint"], data=body),
        context=ssl.create_default_context(cafile=CA), timeout=15) as r:
    payload = json.load(r)["access_token"].split(".")[1]
claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
print(json.dumps({k: claims.get(k) for k in
    ("sub", "aud", "azp", "iss", "groups", "email", "scope", "iat", "exp")}, indent=1))
print("lifetime_s:", claims["exp"] - claims["iat"], "other claims:", sorted(set(claims) -
    {"sub", "aud", "azp", "iss", "groups", "email", "scope", "iat", "exp"}))
PY
```

**What CloudFormation treats as a replacement of `AWS::BedrockAgentCore::Runtime` is not established here**:
read the resource reference's create-only properties, and run one `cdk diff` after a
harmless change. The runtime's own-name check and the rule below both rest on it.

**Before a deployment that replaces the service runtime** — `cdk diff` of the MCP stack shows the runtime
with "replace": run `{"action":"disable-service-identity","name":…}` first, deploy, then steps 3, 4 and 7. The
runtime's own check (§3, "A replaced runtime") already refuses during the replacement; disabling first makes
that independent of it and of the order in which CloudFormation updates things. What replaces the runtime: a
change of its name (the identity's `name`, the resource prefix or the environment), deleting and re-creating the
stack or the identity's entry, and any property CloudFormation marks as create-only for
`AWS::BedrockAgentCore::Runtime` — check the resource reference before changing network or protocol settings.

**After a deployment that changes a tool's published schema, description or annotations** (any change to the signatures,
docstrings or annotations in `service_tools.py`; setting `defaultIncludeProperties` to `false` for an identity is one): the calling gateway holds a copy of the tool list from its last
synchronization and validates arguments against it. **Ask the gateway's owner to synchronize the target again**
(the AgentCore Gateway operation that re-reads a target's tool list; the first synchronization
happens when the target is created) and to re-register the tools wherever it keeps a further copy (Launchpad's
tool catalogue). Until then models are still shown, and calls are still
validated against, the old schema. Compare afterwards: `tools/list` through the gateway shows `maxResults` as
`{"type": "integer"}`.

**After every deployment of the MCP stack**: `cn_service_runtime_policy.py show`. If the runtime id changed
(stack output `Service<Name>RuntimeId`), the new runtime has no policy and refuses every call
(`policy_unverified`) until steps 3, 4 and 7 are repeated. An update in place keeps the policy (measured: it
survived a version update). After a change of `callerRoleArn`: `put`, `verify`, then `enable` again — `put`
withdraws the verification, and `enable` refuses a verification made for another role.

**After the caller role was deleted and created again under the same name** — Launchpad's base stack deleted
and deployed again, or a failed deployment of it retried: `put`, `verify`, then switch the identity on again.
The role's ARN is the same and nothing in this deployment changed, so **nothing here notices**: the control
item still says "verified" for that ARN, and `enable` would accept it. Measured:

- **The Allow statement no longer names the role.** A resource policy holds the role by its internal id, not by
  its name. After the role is recreated, reading the policy back shows the principal either still as the ARN or
  as `{"AWS": "AROA…"}` — the id of the role that no longer exists. Which of the two differed between two runs
  with the same timing, so the read-back is not a test for it.
- **Calls keep succeeding, for another reason.** The recreated role is let through by its own identity policy
  (within one account that is a grant by itself), and the Deny statements compare `aws:PrincipalArn` as text,
  which did not change. With the invoke permission taken out of the recreated role's identity policy it was
  refused — HTTP 403, "is not authorized to perform: bedrock-agentcore:InvokeAgentRuntime", without the words
  "explicit deny" — where the original role under the same conditions was allowed. So the day someone narrows
  the gateway role's identity policy every call fails at once, long after the role was recreated.
- `verify --check-only` and `show` compare the document read back with the expected one, so they report a
  difference only when the read-back happens to show the id (read from the script; not measured).

What to do, in this order. `put` alone already stops the runtime (it withdraws the verification) and `verify`
alone lets it serve again, because `put` leaves `enabled` as it was; disabling first makes the reopening a
step of its own, taken after a person has read `show`. From `disable` to `enable` every call of the gateway
is refused — the minute's wait, `verify` (at most 120 s) and the reading of `show`: choose the moment.

1. `{"action":"disable-service-identity","name":"<name>"}`.
2. `cn_service_runtime_policy.py put --name <name> --region <region> --resource-prefix <prefix> --env <env>`
   (step 3; the recreated role must exist, or "Invalid principal in policy").
3. Wait at least a minute, then `cn_service_runtime_policy.py verify …` with the same arguments (step 4), and a
   person reads `cn_service_runtime_policy.py show …` (step 5).
4. `{"action":"enable-service-identity","name":"<name>"}` (step 7).
5. Launchpad's side: `integration/scripts/coa-wiring precheck … --principal <principal>`. It is the only check
   that finds a recreated role when the read-back still shows the ARN: besides the verified role and the two
   policies' principals it compares the time of the verification with the role's creation time, and it stops
   the other `coa-wiring` steps while they disagree. Run it after every deployment of Launchpad's base stack.

**Routine, while an identity is enabled** — there is no scheduler in this app and no alarm notification
(§2a), so these are a person's tasks. Owner: the operator responsible for the COA deployment (to be named by the
deployment's owner); once a day, and after every deployment:

- `cn_service_runtime_policy.py verify --name <name> --region <region> --resource-prefix <prefix> --env <env>
  --check-only` — compares both policies
  with the expected document; no probe, nothing written. Exit status 1 means a policy is missing or was changed
  by hand: `disable-service-identity`, then `show`, `put`, `verify`, `enable`.
- The state of the alarms `<prefix>-<env>-mcp-svc-<name>-refusals`, `…-volume` and `…-namespaces-changed` (the
  last: somebody changed, or tried to change, the namespaces the runtime serves — expected only right after an
  operator did it; §2b) in CloudWatch. Nobody is
  told when they fire (§2a); the per-minute and per-day limits are the only things that act on their own. The
  refusals alarm also counts calls refused for lack of a user token or of a grant. A caller that keeps
  calling without a user, or for users without a grant, raises it (20 in five minutes). It also counts what serve answers with 403
  (`cm_denied`) and rejected page tokens (`invalid_argument`): an agent that keeps asking for data the grant
  does not cover, or keeps inventing page tokens, can raise it — 20 such calls in five minutes. **And so does
  an outage of serve's authorization machinery** (§5): serve answers 403 when it cannot evaluate its policies,
  so such an outage is a burst of `refused` / `cm_denied` on every `query`, `translate_sparql`, `rag_retrieval`
  and `graph_traversal` call, **with no `error` line at all**. (An outage of the Roles table itself is not
  that: the MCP runtime cannot decide the grant either, every tool ends as `error`, and no alarm counts it —
  last row of the table below.)

**When the refusals alarm is in ALARM** — read the `reason` of the `mcp_service_call` lines of the last minutes
in the service runtime's log group (`/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT`), then:

| Mostly | Meaning | Do |
|---|---|---|
| `cm_denied` on **every** call to the four serve-backed tools, whatever was asked, while `list_metrics` and `describe_schema` still answer | serve cannot decide: an outage, not the caller | serve's log for `cedar_authorize_deny_policies_unavailable` (the Roles table unreadable **to serve only** — serve's role, or its `ROLES_TABLE_NAME` — for longer than serve keeps its last good policies, 900 s by default, and at once on a new serve microVM; a table that nobody can read, or that is empty, looks different: last row), `cedar_policy_loader_unavailable`, `cedar_roles_table_not_configured`, `cedar_authorize_error`. Fix serve or the Roles table; the caller did nothing |
| `cm_denied` on some questions only | serve refused those questions (the grant's tables, columns or metrics; a query serve's own model wrote that the firewall could not check against a table or column restriction). A question whose generated query read no data source is not one of them (§5) | serve's log for `namespace_authorize_denied`, `nl_to_sql_firewall_denied`, `tier1_firewall_denied`, `tier1_allowed_metrics_denied` and their `reason`. Usually nothing to do; if it is one agent in a loop, tell its owner |
| `user_token_missing` | a caller sends tool calls that name no user. Examples: a turn of the built-in administrator, an agent called by another agent, a system task, an agent published in a way that cannot carry the user's identity. Or the two `_meta` keys did not arrive | the calling application's owner, with the `no_user_reason` and the `caller_agent_id` of the lines |
| `no_grant`, `action_denied` | the user of the call holds no grant on the data domain, or the grant does not allow the tool | the data domain's owner grants or changes the grant. Intended or not? (§4 "Stop it") |
| `invalid_argument` | a caller invents `nextToken` values | the calling agent's owner |
| `namespace_not_pinned`, `namespace_required`, `option_not_allowed`, `undeclared_argument` | a caller sends what the endpoint does not accept | the calling agent's owner; persistent probing of other namespaces is worth a question |
| `rate_minute`, `rate_day`, `busy` | the limits are doing their work | raise them (`set-service-identity-limits`) or not |
| `disabled`, `policy_unverified` | the endpoint is switched off or replaced | `cn_service_runtime_policy.py show` |
| `no_namespace_pin` on **every** call | the control item lists no namespace: **no data domain has been opened to agents yet — the normal state of a deployment until the first one is opened in the console, and of one whose last open data domain was closed there**; or somebody took the pin away | `cn_service_runtime_policy.py show` (the line "namespaces:"); the initializer's log for the last `idp_set-service-identity-namespaces`, and the agent-access function's log for `agent_access_changed`; open a data domain on its page in the console (§2b) |
| `bad_namespace_pin` on **every** call | `namespaces` in the control item is not a string set of 1 to 10 namespace ids: the item was edited by hand (the action cannot write that) | the item; put it right by hand — the action refuses to replace what it cannot compare with `expected` — or remove the attribute and set the pin with the action |
| `user_token_expired` | turns that outlast their token, or a console clock that is off | the console's owner: the token is taken at the start of a turn and lives 15 minutes; 30 s of tolerance |
| `user_token_malformed`, `user_token_invalid`, `user_token_audience`, `user_token_claims`, `caller_ref_mismatch` | the calling side sends something that is not a user's delegation: another kind of token, a token of another client or realm, a token under another user's reference. A burst right after a deployment of either side is a contract mismatch; otherwise it is worth a question | the console's owner, with the `caller_agent_id` and `caller_session_id` of the lines. Check also that the login client still issues 900 s tokens with the audience (`idp.md` §2a): a changed client shows as `user_token_claims` or `user_token_audience` on every call |
| `user_inactive` | calls for users who were disabled or signed out while a turn was running | usually nothing |
| `user_token_not_sealed` on **every** call | the control item takes sealed tokens only and the calling console sends clear ones: it was taken back to a release before 1.0.11, or it holds no key for this gateway (never recorded, or forgotten on purpose) | `cn_service_runtime_policy.py show` (the line "user token form"); the console's `attach-interceptor.sh --check`. Until the console seals again: `token-form --form either` |
| `user_token_sealed_unavailable` on **every** call | an outage on the runtime's own side: KMS cannot be reached from its subnets, the key is disabled or scheduled for deletion, the runtime's role is not the one the key policy names (a replaced role), or `MCP_SERVICE_USER_TOKEN_KEYS` is not set | the service runtime's log: `sealed_token_decrypt_failed` with KMS's error code, or `sealed_token_no_key_configured`; the key's state and policy |
| `user_token_sealed_invalid` on **every** call | the console encrypts under another key than this runtime's: the key was replaced on one side only | the key ARN the console recorded (`attach-interceptor.sh --check`) against `<ssm prefix>/mcp/service/<name>/user-token-key-arn` |
| `user_token_sealed_expired`, `user_token_sealed_binding`, `user_token_sealed_malformed` | a few: turns that outlast their credential, a console clock that is off. Many: the calling side is not this release's console, or somebody presents envelopes of their own making | the console's owner; the audit lines' `caller_agent_id` |
| `user_check_unavailable` on **every** call that carries a user token | an outage on the runtime's own side: the realm's keys (the key-only listener) or `userinfo` through the entry cannot be reached | the service runtime's log: `end_user_token_unverifiable` (keys) or `end_user_check_failed` (`userinfo`, with the status or the error's type); the identity provider; the entry |
| `limiter_unavailable` on **every** call | an outage on the runtime's own side, not the caller: the counter table cannot be reached | the service runtime's log for `service_call_gate_unavailable`; the table |
| *(not this alarm)* `outcome=error`, `reason=ValueError` on **all six** tools | the Roles table is unreadable or empty for everyone. The MCP runtime reads it itself, uncached, before every tool, so the grant cannot be decided and serve is never called. **No alarm counts `error` lines** | the Roles table and the MCP runtime's log (`cedar_gate_no_roles_table`, the grant resolver's errors). Found only by looking: the refusals alarm stays quiet |

**Log groups left behind.** The log group `/aws/bedrock-agentcore/runtimes/<runtime id>-DEFAULT` belongs to
AgentCore: it is created with the runtime and is not deleted with it. After a rollback of a failed deployment,
a replacement of the runtime, or the removal of an identity or of the stack, the group of the runtime that no
longer exists stays behind with its audit lines. Decide whether they are still needed, then delete it by name
(`aws logs delete-log-group --log-group-name …`); list candidates with
`aws logs describe-log-groups --log-group-name-prefix /aws/bedrock-agentcore/runtimes/<prefix>_<env>_mcp_svc_`.
A failed first deployment leaves such groups.

**Stop it** (each is enough on its own)

| Action | Effect | Takes effect |
|---|---|---|
| `{"action":"disable-service-identity","name":…}` | marks `CONTROL` disabled, then disables the client | next tool call |
| `{"action":"set-service-identity-namespaces","name":…,"namespaces":[],"expected":[…],"by":…}` | takes the pin away: every tool call is refused (`no_namespace_pin`); the switch and the verification stay as they are. | next tool call |
| Revoke a user's or a group's grant on the data domain | the tool calls of those users are refused by the grant resolver (audited as `refused` / `no_grant`). Other users are not affected | next tool call |
| `cn_service_runtime_policy.py remove` | withdraws the verification and disables, then deletes both policies | next tool call (the control item); the policies themselves within about 40 s |
| Removing the Allow statement by hand | the caller role is denied by AgentCore | up to about 40 s (measured propagation) |
| `{"action":"delete-service-identity","name":…}` | leaves it disabled, deletes the client and the credentials secret | next tool call; afterwards remove the identity from `mcp_service_identities` and deploy |

**What re-applying does not do.** `add-service-identity` run again, and `initialize`, re-assert the client's
own settings, its scopes and the audience mapper. They do not remove a protocol mapper that a realm
administrator added to the client by hand (a groups or e-mail mapper, say), so they cannot guarantee what a
token carries. The check for that is the token-claims step of the go-live (step 8); repeat it after any manual
change to the client in the identity provider's console.

**Change the namespaces without a deployment** (§2b): read the pin (`cn_service_runtime_policy.py show`, the
line "namespaces:"), then `{"action":"set-service-identity-namespaces","name":…,"namespaces":[<new>],
"expected":[<what you read>],"by":…}`. In force at the next tool call. Pinning a namespace opens it only to
users whom its owner has granted a role. Make the grants first if the switch is to be seamless, and repeat
the smoke of step 11 for the new namespace. To serve two
namespaces during a move, pin both, then drop the old one.

**Change the limits without a deployment**:
`{"action":"set-service-identity-limits","name":…,"callsPerMinute":60,"callsPerDay":7200}` (`null` restores the
configured default). Read by the runtime at the next tool call.

`rotate-service-identity` replaces the client secret under the same secret name. The runtime does not read
the secret, so nothing restarts. `add-service-identity` run again re-applies the client's
settings and changes neither the secret nor the enabled state. A new identity created after a delete is a new
principal: the old control item does not carry over.

Response field `control` of `disable` / `enable` / `delete`: `enabled`, `disabled`, `no-table` (no service
runtime has been deployed yet), `not-configured`, `not-found`.

## 5. The audit line

One JSON line per tool call on a service runtime, event `mcp_service_call`: `tool`, `namespace`, `principal`
(always the service identity's: whose channel and whose limits), `outcome` (`ok`, `refused`, `error`),
`reason` (on an `ok` line `null`, or `namespace_choice`: the call carried no pinned namespace ID and was
answered with the data domains to choose from, §3), `namespace_requested` (on a line whose `namespace` is
`null` because no namespace was decided from the call's value: that value, printable characters only, at
most 128; else `null`), `duration_ms`, `result_chars`, `mcp_session_id`,
`runtime_session_id`, `request_id`; and
`identity` (`user`: for whom the call was carried out),
`end_user` (the verified subject), `end_user_email` and `user_token_form` (`sealed`: the token arrived
sealed for this runtime; `clear`: as it is) — all four `null` on a line written before that is
decided (pin, allow-list, gate), when the call carried no token (`reason` `user_token_missing`) and when the
token was refused, because an unverified token names nobody — and the calling side's own labels
`caller_agent_id`, `caller_session_id`, `caller_turn`, and `caller_entry` (which entrance of the
calling application the turn came through: `console`, `api`, `replay` — a replay's job is named in
`caller_turn`, `replay:<job>:<nonce>`) (on every line, verified by nothing) and `no_user_reason`
(its stated reason for sending no token; on a line refused for carrying none, `reason` `user_token_missing`, it
is never empty — a caller that states none, such as a runtime without the console's carrier or an agent's A2A
peer, is recorded as `not_stated`); and `default_max_results`: the result size the endpoint chose because
the caller named none (`describe_schema`, `graph_traversal`), `null` when the caller named one or the tool has no
such default. Also `default_include_properties`: the `includeProperties` the endpoint chose because the
caller did not say (`describe_schema` only; `true` unless the identity configures `false`), `null` when the caller
said and for every other tool. The stock `mcp_tool_invocation` line is written as well once the grant is
resolved.

`cm_stream_retries`: how many times this call was sent to serve again after serve's response to it had ended
before its first event, or after AgentCore had refused it for want of a microVM — usually 1, more when the session's new microVM was not there yet (12 at most), `null`
when that did not happen and for the two tools that do not call serve. The line stays one per tool call and
the call is admitted and counted once: `outcome` is the last attempt's, `duration_ms` covers all of them.

**The one call to serve that is sent again: a response cut before its first event.** Serve's entrypoint always
answers with one event (a result, or an error with a status), so a response that begins (HTTP 200) and ends
with none was cut from outside serve's process: AgentCore ends a session's microVM when the session has been
idle for the runtime's idle time (900 s; serve's runtime sets no lifecycle of its own, and the session id is
fixed per caller and namespace, §3a) and when it reaches its maximum lifetime. Measured
(23 sessions): the microVM is ended about 912 s after the session's last activity, a
call that arrives from about 907 s on is still given to it, and one it has not answered by then is cut (4 of
4 sent 908 to 911 s after the last one; serve's log stops in the middle of the request). A new microVM
answered 7 to 19 s after the old one had ended. A call sent in between was held by AgentCore until then, or
answered 424 ("Received error (502) from runtime") after about 4 s, or cut again within 0.4 s; no 409 was
seen. A single further attempt is not enough: of 2 made, none succeeded —
once the MCP runtime's own microVM was ended with serve's (a person's MCP session and its serve session are
always last used together; the entry handles that, `entry.md` §6), once the attempt met 424.

The client (`clients/context_manager.py`) therefore sends such a call again **until the session's new
microVM answers**, inside the call's own budget: the first further attempt 1 s after the cut, each next one
2 s after an attempt that met "no microVM yet" — 424, the retryable 409 once its own short retries are used
up, or a response cut again — and 12 further attempts at most. Two conditions: the action is one of
the four the tools send, which only read (another run repeats no write; at worst the question is answered
twice and the cut attempt leaves a trace record of its own, if it got as far as writing one — none did in the
four cuts whose logs were read); and at least 5 s of the call's budget (`options.timeoutMs`, else the
transport's 120 s) are left when the attempt starts (3.0 to 3.9 s were measured from a new microVM's first
log line to the answer). Every further attempt gets what is left as its `timeoutMs` and is stopped there, so
the call never takes longer than one attempt was allowed. After a cut every 424 and the 409 are read as
"no microVM yet". **A first attempt that is refused** enters the same wait when it is the refusal
that says so itself — 424 whose body has `(502) from runtime`: measured, a call
that arrives just after the old microVM has ended is not cut but refused this way 5 to 7 s later (the tool
path 1 call of 8, a kept-alive MCP session 2 of 5). Any other 424 on a first
attempt stays a failure: it is also what serve's own HTTP error becomes ("Received error (500) from
runtime": the call ran). A refused call that is not sent again — one that may write, or too little of the
call's time left — fails with `CM 503: Context Manager was starting and did not take the call.` (followed by
the sentence below when the call only reads). When the new microVM does not answer in
the call's time the tool fails with `CM 503: Context Manager was restarting and did not answer within the
call's time. This is temporary and says nothing about the data: call the tool again once with the same
arguments.` — a failure the caller can act on.

**What the calling agent's model is told when a call runs out of time.** A tool error is read by the model,
and "no answer" must not be taken for "no such data". Every failure of that kind ends in one of two fixed
sentences (`RETRY_HINT`, `TIMEOUT_HINT` in `clients/context_manager.py`; "once" bounds what a model does with
them):

| Failure | Text after the code |
|---|---|
| Serve was being restarted and did not come back in the call's time (`CM 503`); a call that reads was refused for want of a microVM with too little time left to send it again (`CM 503 … did not take the call`); the attempt sent again was stopped at the end of the call's time (`CM 504 … sent again after an interrupted response`); the response was cut with too little time left to send it again (`CM 502 … empty SSE stream`) | … `This is temporary and says nothing about the data: call the tool again once with the same arguments.` |
| Serve itself ran out of the call's time (`CM 504: Query resolution timed out`); the transport's 120 s (`CM 504`); this endpoint's own bound (`The call took too long and was stopped`) | … `This says nothing about the data: call the tool again once with the same arguments; if it is stopped again, ask a narrower question.` |

A call that may write is never told to call again (none of the six tools is one).
Its log lines: `cm_invoke_stream_cut` or, for a first attempt that was refused, `cm_invoke_not_ready`
(`retry` true or false), then per further attempt `cm_invoke_stream_cut_again` or
`cm_invoke_replay_refused` (`status`), and at the end `cm_invoke_stream_cut_recovered` (`attempts`,
`first`: `cut` or `refused`), `cm_invoke_stream_cut_not_recovered` (the same two) or
`cm_invoke_retry_timeout`. Not sent again: an error serve reported, any HTTP error status on a
first attempt but the retryable 409 and the 424 above, a time-out, a
connection that could not be made. An `error` event without a status (what serve's runtime framework writes
when an exception escapes serve's entrypoint) is a failure, `CM 502: Context Manager failed while
answering`, not a result with the exception's text in it.

Refusal reasons: `namespace_not_pinned`, `namespace_required` (only on an endpoint built without the grant
resolver; no deployed endpoint answers it since 1.0.11), `option_not_allowed`, `undeclared_argument`,
`busy`, `disabled`, `policy_unverified`, with the pin in the control item `no_namespace_pin` and
`bad_namespace_pin` (§2b; on these two and on `disabled` / `policy_unverified` the line's `namespace` is what
the caller asked for, or null: the call was refused before the pin could say which namespace it is for), `rate_minute`, `rate_day`, `limiter_unavailable`;
`user_token_missing` (the call names no user); `no_grant` (the user holds nothing on the namespace) and `action_denied` (the user holds
a grant whose policies deny the tool's action); `cm_denied` (serve answered 403: it refused the
request **or could not decide it** — see below) and
`invalid_argument` (`list_metrics`: the metric service rejected a request parameter — for this caller, the
`nextToken`); `user_token_malformed`, `user_token_invalid`, `user_token_expired`, `user_token_audience`,
`user_token_claims`, `caller_ref_mismatch`, `user_inactive`, `user_check_unavailable`, and for a token
sealed for this runtime `user_token_not_sealed`, `user_token_sealed_malformed`, `user_token_sealed_expired`,
`user_token_sealed_binding`, `user_token_sealed_invalid`, `user_token_sealed_unavailable` (§3a). The refusals
metric counts every one of them.
An `error` line carries the exception's type only (`timeout` for the bounded wait); the detail is in the stock
tool's own log line.

**No grant.** The stock tools turn every error of the grant resolver into a
`ValueError` with the resolver's text. The resolver raises a distinct type (`GrantDeniedError`) when the answer is "not
allowed", the service wrapper reads it from the error's cause — not from the text — and the line is
`outcome=refused` with `no_grant` or `action_denied`. What the caller is told
is a code and a fixed sentence (§3a, "What the caller is told"). Still `error`: a
lookup that failed, no policies to evaluate, a missing roles table — the grant could not be decided, which is
not the caller's doing.

**A refusal by serve.** A refusal can also be serve's, made after the grant was resolved
("CM 403: Access denied"):

- The Context Manager client has a second type, `ContextManagerDeniedError`, raised **only** for `statusCode`
  403 in serve's own response. The stock tool passes it on as `ValueError("CM 403: …") from error`, the service
  wrapper reads the type of that cause, and the line is `outcome=refused, reason=cm_denied`. No text is
  matched.
- Which statuses count, each decided from the code of `packages/context-manager` and of the client:

  | Status | Where it comes from | Line |
  |---|---|---|
  | 403 in serve's response | `AccessDeniedError` and its subclass only. Serve raises it (a) when it decided no: the namespace admission check, a metric not in the grant's `allowedMetrics`, the SQL firewall and the policy check on generated SQL or SPARQL (a table or column outside the grant, a reference outside the namespace); (b) when the firewall fails closed on a query serve's own model wrote: SQL it cannot parse for authorization, a relation it cannot attribute to stored tables, a malformed grant profile; **(c) when serve could not decide at all**: its policies are unavailable (the Roles table unreadable to serve past its stale window, the policy loader not built, no Roles table configured for serve) or the policy evaluator or loader raised. (c) reaches every call through the namespace admission check. Through this endpoint it arises only when serve alone is affected: the MCP runtime reads the same Roles table itself before every tool, so a table that is empty or unreadable for everyone ends as `error` before serve is called (§4). Serve sends the same "Access denied" for all three and gives the client nothing typed to tell them apart; the reason is only in serve's log | `refused` / `cm_denied` |
  | 403 as the HTTP status of the invocation | AgentCore refusing the MCP runtime's own call to the serve runtime (IAM, resource policy) — a fault of the deployment, not an answer to the caller | `error` |
  | 401 | serve could not verify the forwarded token, which on this runtime is the user's own | `error` |
  | 404 | the namespace does not exist (here that is the pinned one: a configuration fault), or a pinned tier found nothing (`tierOverride`, which this endpoint refuses unless enabled) — "nothing there", not "not allowed" | `error` |
  | 400 | mixed: a query text serve will not take and a bad traversal argument (the caller's), but also a translation that failed and an ambiguous table reference in generated SQL (not the caller's). Serve's response names the kind in its `error` field, which the stock client drops; telling them apart would mean matching message text | `error` |
  | 422, 429 | serve sends neither (its validation errors are 400). A 429 could only be AgentCore throttling the invocation — capacity, not a decision about the caller | `error` |
  | 409, 5xx, 502/504 of the transport | conflicts, failures, timeouts | `error` |

- **A question that reads no data is not a 403.** The role `mcp-service-reader`
  holds no `viewSource`, and neither do `data-analyst` and `ontology-analyst`; for such a caller serve's SQL
  firewall refuses a generated statement that reads no stored table (it could only hand back schema names the
  model was shown). Serve leaves that way of answering and
  goes on: the call is answered by the next strategy or by document retrieval, is audited `ok`, and is not
  counted by the refusals alarm. What ends as 403 / `cm_denied`: a table, column or
  metric outside the grant, a query the firewall cannot check against a table or column restriction, the
  namespace admission check, and case (c). Detail: `packages/context-manager/README.md`, "When a generated
  statement is refused".
- **`cm_denied` does not always mean the caller was refused — an outage of serve's authorization shows up as
  refusals.** Case (c) of the table was checked by running serve's own classes (`RealCedarAuthorizer` behind
  `SQLFirewall.authorize_namespace`) with a policy loader that returns nothing and with one that raises, and
  passing serve's answer through the real client code: both end as `ContextManagerDeniedError` and so as
  `refused` / `cm_denied`. This is **the opposite of the rule the MCP side keeps for itself** (previous
  paragraph: a lookup that failed, no policies to evaluate, a missing roles table are `error`, because the
  grant could not be decided). The difference is not a choice made here: the MCP side's resolver has two types
  for the two situations, serve has one status for both, and separating them in this layer would mean matching
  message text — which is the same for all. Consequences for whoever reads the log or the alarm:
  - During such an outage every `query`, `translate_sparql`, `rag_retrieval` and `graph_traversal` call writes
    `refused` / `cm_denied`. **No `error` line is written.** `list_metrics` and `describe_schema` do not call
    serve and are unaffected.
  - The refusals alarm fires at 20 such calls in five minutes, so the outage is visible, under the wrong name.
  - What to check is in §4 ("When the refusals alarm is in ALARM").
  - Serve does separate the neighbouring case: when the grant lookup itself fails it answers 502 ("Unable to
    verify access"), which is `error` here. Answering 502 for (c) as well would put it right at the source;
    not built.
- **`list_metrics` with a page token the service did not mint.** A model can invent a
  `nextToken`. That is the metric service's list handler
  answering **400 `{"message": "Invalid nextToken"}`**, which the Lambda client raises as `LambdaApiError` with
  `status_code` 400 and the stock tool lets through unchanged. (This rests on another package's status codes: a
  400 added to that handler later for some other reason would be counted as a refusal here without any test of
  this package failing.) The handler answers 400 for a request parameter
  it will not accept and for nothing else (`maxResults`, `nextToken`, two filters this tool never sends; a
  failure inside it surfaces as a different type), and of those a service caller controls only `nextToken`
  (its `maxResults` is already held to a positive integer here). So, `list_metrics` +
  `LambdaApiError` + status 400 is `outcome=refused, reason=invalid_argument`. Every other status of that
  backend stays `error`, and so does **every** status of `describe_schema`'s backend, which passes on whatever
  the ontology engine answered and was not analysed.
- Left as it is, on purpose: a 400 from serve for a query it will not take (too long, empty) is the caller's
  mistake too but stays `error` (previous table). Making it a refusal needs serve's `error` field carried
  through the client — a further small change to the stock client, not made here.

AWS does not tell the container who called, and (as far as measured) no log names the invoking principal per
call, so there is no alarm on "another principal invoked it": the resource policy is the control, `verify` its
test.
