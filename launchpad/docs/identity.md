# AgentCore Identity in Launchpad

Launchpad productizes AgentCore Identity around three objects:

- **Connection**: the product shell over one AgentCore Identity *credential
  provider* (OAuth2 or API key) in a workspace's token vault. Secrets flow one way,
  from the request to AWS. The ledger keeps identifiers only.
- **Acting mode**: how one downstream is called. `as_agent` (M2M / API key, the
  agent acts as a service account), `as_user` (3LO, the end user consents once),
  `obo` (the gateway exchanges the caller's token).
- **Identity view**: the read-only identity page of one agent: workload identity,
  inbound mode, and every downstream with its acting mode and Connection.

§1 lists the service-model facts the implementation relies on. §2 to §5 cover
Connections, Gateway targets bound to a Connection, tool-level auth and the agent
identity page. §7 covers `as_user`: consent sessions, grants, revocation,
`/auth/return` and the Consent Portal for Gateway targets. §8 covers inbound auth,
the memory actor and `obo`.

Every Runtime and the workspace gateway accept AWS IAM (SigV4) only in this build.
Two paths below need a gateway with a JWT authorizer, so they are refused here:
`as_user` on a Gateway target (§7.6) and `obo` (§8.3). `as_agent` everywhere and
`as_user` on a tool work.

## 1. Service-model findings

Source: the `bedrock-agentcore-control` and `bedrock-agentcore` service models
of the botocore the backend venv installs (`uv run python -c "import
botocore; print(botocore.__version__)"`), dumped operation by operation. Gateway
target/auth compatibility is from the AWS devguide pages
[gateway-outbound-auth](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-outbound-auth.html)
and
[gateway-building-adding-targets-authorization](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-building-adding-targets-authorization.html),
cross-checked against [aws/agentcore-cli docs/gateway.md](https://github.com/aws/agentcore-cli/blob/main/docs/gateway.md).

### 1.1 Credential provider CRUD

| Operation | Notes |
|---|---|
| `CreateOauth2CredentialProvider` | `name`, `credentialProviderVendor`, `oauth2ProviderConfigInput`, `tags`. Output: `credentialProviderArn`, **`callbackUrl`**, `clientSecretArn`, `status`. |
| `GetOauth2CredentialProvider` | Output also carries `callbackUrl`, so the callback URL can be re-read. The ledger still snapshots it at create time. |
| `ListOauth2CredentialProviders` | `maxResults` **1–20** (declared in the model). A larger value fails with a `ValidationException`, so pages are fixed at 20. |
| `UpdateOauth2CredentialProvider` | **Exists.** Rotating a client secret is possible without delete/recreate. The console does not expose it (see §6). |
| `DeleteOauth2CredentialProvider` | Error list includes `ConflictException`. |
| `CreateApiKeyCredentialProvider` | `name`, `apiKey` (≤ 65536), optional `apiKeySecretConfig`, `tags`. Output: `credentialProviderArn`, `apiKeySecretArn`. |
| `ListApiKeyCredentialProviders` | `maxResults` 1–100. Launchpad pages at 20 for both kinds. |
| `UpdateApiKeyCredentialProvider` | **Exists** (key rotation). Not exposed in the console. |
| `DeleteApiKeyCredentialProvider` | No `ConflictException` in its error list. |

- `CredentialProviderName` pattern: `[a-zA-Z0-9\-_]+`, length 1–128.
- Vendors (`credentialProviderVendor`): `GoogleOauth2`, `GithubOauth2`,
  `SlackOauth2`, `SalesforceOauth2`, `MicrosoftOauth2`, `AtlassianOauth2`,
  `LinkedinOauth2`, `CustomOauth2`, and newer entries: Okta, OneLogin, PingOne,
  Facebook, Yandex, Reddit, Zoom, Twitch, Spotify, Dropbox, Notion, Hubspot, CyberArk,
  FusionAuth, Auth0, Cognito, X. The newer vendors take an
  `includedOauth2ProviderConfig` (`clientId`\*, `clientSecret`, `issuer`,
  `authorizationEndpoint`, `tokenEndpoint`).
- `customOauth2ProviderConfig`: `oauthDiscovery` is **either** `discoveryUrl`
  (pattern `.+/\.well-known/(openid-configuration|oauth-authorization-server)`)
  **or** `authorizationServerMetadata` {`issuer`\*, `authorizationEndpoint`\*,
  `tokenEndpoint`\*}. It also takes `clientId`, `clientSecret` (≤ 2048),
  `clientAuthenticationMethod` (`CLIENT_SECRET_BASIC` / `CLIENT_SECRET_POST` /
  `PRIVATE_KEY_JWT` / `AWS_IAM_ID_TOKEN_JWT`), `privateKeyJwtConfig`,
  `onBehalfOfTokenExchangeConfig`, and `privateEndpoint`.
- The creation templates (`services/identity_providers.TEMPLATES`) cover
  `CustomOauth2` (discovery URL or explicit endpoints), five built-in vendors whose
  config is `clientId` + `clientSecret` (Slack, Salesforce, Microsoft, Atlassian,
  LinkedIn), and API key. Other vendors are refused with
  `identity.unsupported_vendor` rather than guessed.

### 1.2 Token exchange (data plane, `bedrock-agentcore`)

- `GetResourceOauth2Token`: `workloadIdentityToken`\*,
  `resourceCredentialProviderName`\*, `scopes`\* (required list, may be empty),
  `oauth2Flow`\* ∈ {`M2M`, `USER_FEDERATION`, `ON_BEHALF_OF_TOKEN_EXCHANGE`}, plus
  optional `audiences`, `customParameters`, `resources`, and the 3LO fields.
  Output: `accessToken` | `authorizationUrl` + `sessionUri`.
- `GetResourceApiKey`: `workloadIdentityToken`\*, `resourceCredentialProviderName`\*
  → `apiKey`.
- IAM resources for both: the token vault (`token-vault/default`), the provider ARN
  (`token-vault/default/oauth2credentialprovider/<name>` or
  `.../apikeycredentialprovider/<name>`), the workload identity directory plus the
  agent's **own** workload identity (`workload-identity/<runtime base>_??????-*`,
  never `workload-identity/*`: a wildcard would let one agent's role mint tokens
  for another agent's identity and read its users' 3LO tokens), and
  `secretsmanager:GetSecretValue` on
  `bedrock-agentcore-identity!default/{oauth2|apikey}/<name>-*`.

### 1.3 Workload identity

- `GetWorkloadIdentity(name)` returns `workloadIdentityArn` and
  `allowedResourceOauth2ReturnUrls`. Runtime auto-creates one per agent runtime
  and reports it as `workloadIdentityDetails.workloadIdentityArn` on
  `GetAgentRuntime`. The identity page reads it from there.

### 1.4 Gateway target credential configuration

`CreateGatewayTarget` takes `credentialProviderConfigurations`, a list of:

```
{ credentialProviderType: GATEWAY_IAM_ROLE | OAUTH | API_KEY | CALLER_IAM_CREDENTIALS | JWT_PASSTHROUGH,
  credentialProvider: {
    oauthCredentialProvider:  { providerArn*, scopes* (list), customParameters,
                                grantType CLIENT_CREDENTIALS | AUTHORIZATION_CODE | TOKEN_EXCHANGE,
                                defaultReturnUrl },
    apiKeyCredentialProvider: { providerArn*, credentialParameterName,
                                credentialPrefix, credentialLocation HEADER | QUERY_PARAMETER },
    iamCredentialProvider:    { service*, region } } }
```

- Target `name` pattern: `([0-9a-zA-Z][-]?){1,100}`. `description` is 1–200.
- Target status adds `CREATE_PENDING_AUTH` / `UPDATE_PENDING_AUTH` /
  `SYNCHRONIZE_PENDING_AUTH` (3LO targets waiting for consent).
- Target type ↔ outbound auth (devguide + agentcore-cli):

  | Target type | OAuth client credentials | API key | IAM only |
  |---|---|---|---|
  | OpenAPI schema | ✓ | ✓ | — |
  | MCP server | ✓ | — | — |
  | Lambda / Smithy | — | — | ✓ |

  Launchpad therefore binds a Connection to **OpenAPI** targets (OAuth or API key)
  and **MCP server** targets (OAuth only). Lambda and Smithy targets never take a
  Connection.

## 2. Connections (credential providers)

**Environment scope.** The token vault and the Secrets Manager secrets behind
it are the account's, shared by every Launchpad environment in it. A Connection therefore
carries its environment in its provider name: a Connection created as `crm-key` is stored as
**`lpconn-<env>-crm-key`** (`backend/app/core/connection_names.py`; the response and every
list carry the stored name, and agents / gateway targets reference that). What follows:

* A Connection is **used** — a tool's `auth.connection`, a gateway target's `connection` —
  only when it is this environment's; anything else in the vault (another environment's
  Connection, any model credential) is `422 identity.connection_not_in_environment` before
  the vault is asked. The Connections list shows this environment's providers only.
* The roles that are not scoped to one agent's exact credentials read by name, never the
  whole vault (`backend/app/services/identity_scope.py`, CDK twin
  `infra/stacks/credential_names.py`): the **gateway role** this environment's Connections;
  the **shared execution role** those plus this environment's model credentials
  (`launchpad-*-<env>`); a per-agent role's gateway statement this environment's Connections.
  Secrets: `…identity!default/{apikey,oauth2}/lpconn-<env>-*`. Nothing is granted on
  `Resource: "*"` or `bedrock-agentcore-identity!*`.
* A prefix rather than the usual `-<env>` suffix, because the secret is named
  `<provider name>-<random>`: a suffix would need a wildcard in the middle of the name.
* API-key Connection names may not start with `launchpad-` (`422 identity.reserved_name`);
  a name longer than 128 characters with the prefix is `422 identity.name_too_long`.

Backend: `app/services/identity_providers.py` + `app/routers/identity.py`.

| Route | Policy | Behavior |
|---|---|---|
| `GET /api/identity/connections` | member | Reconciles the vault (both kinds, paged at 20) with the ledger. Ledger rows AWS no longer has read `status: "missing"`. Providers created outside Launchpad read `source: "external"`. A provider named `launchpad-gw-m2m-<env>` reads `system: true` and cannot be deleted here (nothing in this build creates one; the gateway is reached with SigV4). Each row lists `referenced_by` (agents and Gateway targets). |
| `GET /api/identity/connections/templates` | member | The creation templates (vendor, kind, required fields). |
| `GET /api/identity/connections/{kind}/{name}` | member | One Connection with its callback URL re-read from AWS (OAuth2). |
| `POST /api/identity/connections/oauth2` | `perm:identity.manage` | Creates an OAuth2 provider. The response carries `callback_url`: the redirect URI to register at the IdP. |
| `POST /api/identity/connections/api-key` | `perm:identity.manage` | Creates an API-key provider. |
| `DELETE /api/identity/connections/{kind}/{name}` | `perm:identity.manage` | Refuses a system provider, any provider still referenced by an agent spec's tool auth or a Gateway target, and any provider in use as a **model credential** — a model registry provider's `credential_provider` (`launchpad-<provider>-<env>`). |

Error codes (all under `apiErrors.<code>` in the console):

- `identity.connection_exists` (409): the name is taken in this vault. This is
  checked against AWS **before the secret leaves the request**, and AWS's own
  `ConflictException` maps to the same code.
- `identity.system_connection` (409) and `identity.connection_referenced` (409,
  `detail.referenced_by`).
- `identity.in_use` (409, `detail.referenced_by` ≤ 20 `{type: model_provider, id,
  name}`, `detail.total`, `detail.truncated`): the provider is a model registry provider's
  credential (`services/identity_providers.model_credential_references`; an agent names a
  model, never a credential, so agents are not referrers). Checked before the external rule,
  so a registered provider's key answers this.
- `identity.connection_not_found` (404).
- `identity.unsupported_vendor`, `identity.missing_endpoints`,
  `identity.endpoints_custom_only` (422).
- `validation.invalid_request` (422): a malformed body. Its `detail` rows carry
  `loc`, `msg` and `type` but **never `input`**, because Pydantic's `input` is the
  whole body for a missing field and the value itself for a too-long one, so it
  would echo `client_secret` or `api_key`. `ctx` is also dropped when `loc` names
  a credential-like field (`*secret*`, `*token*`, `api_key` / `apiKey`,
  `password`, `private_key`, `authorization`, `credential`; case-insensitive,
  `core/errors.py`).

### Ledger

`identity_providers` holds one row per Connection, unique on
`(workspace_id, kind, name)`, with `client_id`, `scopes`, `template` and
`description` beside the identifiers. It is workspace-scoped: a token vault belongs
to one (account, region).

`as_user` (§7) uses three more tables: `oauth_pending_sessions`, `user_grants` and
`user_token_revocations`. `agents.inbound_auth_mode` is `iam` or NULL, and NULL
means IAM. `agents.inbound_auth_config` is always NULL, because every Runtime is
IAM (§8.1).

### Permission

`identity.manage` is a member-grantable permission: off for a new member, granted
and revoked per user in Users (`docs/cn/interfaces/users-and-ownership.md` §9.2). It
gates Connection create/delete and Gateway target create/delete, and
the other outbound credentials too (registering a model provider and its key, taking a
gateway under management). Reads are plain member. The v2 page (`/v2/connections`, shown in the
console as **Outbound credentials** / 出站凭证 — each entry a credential / 凭证; the
API and this document keep the name Connection) lives in the admin
navigation group, but a member who holds the permission can use it by URL.

## 3. Gateway targets bound to a Connection

`POST /api/identity/gateway-targets` (`perm:identity.manage`) creates a target on
the **workspace gateway** (`resources.gateway_id`) with
`credentialProviderConfigurations` built from the Connection:

- OAuth2 Connection → `OAUTH` + `grantType: CLIENT_CREDENTIALS` + scopes
  (`as_agent`, M2M).
- API-key Connection → `API_KEY` + `credentialLocation` / `credentialParameterName` /
  `credentialPrefix` (OpenAPI targets only).

Supported target sources: OpenAPI (inline JSON/YAML schema) and MCP server
(https endpoint). The acting mode is `as_agent`, or `as_user` on an OAuth2
Connection (it needs the workspace gateway's Consent Portal, §7.6), or `obo`
on an OAuth2 Connection with an on-behalf-of config, on a CUSTOM_JWT gateway
(§8.3; refused with `identity.obo_unsupported` 422 / `identity.obo_needs_jwt_gateway`
409). `GET /api/identity/gateway-targets`
lists the gateway's targets with their bound Connection (read back from
`GetGatewayTarget`, so AWS stays the source of truth), and
`DELETE /api/identity/gateway-targets/{target_id}` removes one. Platform-owned
targets are refused.

Error codes:

- `identity.no_gateway` (409): the workspace has no `gateway_id` (bootstrap first).
- `identity.invalid_target_name`, `identity.invalid_openapi`,
  `identity.invalid_mcp_endpoint`, `identity.target_auth_unsupported` (API key on
  an MCP server target), `identity.mode_unsupported` (422). All are raised before
  any AWS write.
- `identity.target_exists` (409): the name is taken on the gateway, checked
  up front and mapped from `ConflictException`.
- `identity.target_not_found` (404).
- `identity.target_reserved` (409): the name is the configured data target's
  (`coa_gateway_target`, default `coa`; compared without case). The hub and the Gateway
  interceptor know the data service by that name and put the asking person's token on its
  calls, so the console neither creates nor deletes a target under it — the deployment's
  wiring tool does.
- `identity.target_unbound` (409): a target with no Connection
  binding belongs to the surface that created it (Registry, KB mounts), not this
  one.

Deleting a Connection re-reads the gateway's targets with the non-swallowing
list, so a gateway read failure refuses the delete instead of skipping the
reference check. The read paths tolerate the failure.

Any agent that attaches the gateway, of any method, gets the target's outbound
auth with no code change. The gateway performs the exchange.

## 4. Tool-level auth (`ToolRef.auth`)

```json
{"type": "rest", "name": "crm", "config": {"url": "https://api.example.com/v1"},
 "auth": {"connection": "crm-oauth", "kind": "oauth2", "mode": "as_agent",
          "scopes": ["crm/read"]}}
```

- `connection` names the credential provider. The key `provider` is
  accepted in its place, and a `flow` value is mapped: `M2M` → oauth2 + `as_agent`, `API_KEY` →
  api_key + `as_agent`, `USER_FEDERATION` → oauth2 + `as_user`.
- `kind` is `oauth2` | `api_key`. `api_key` takes an optional placement
  `{"in": "header"|"query", "name": "..."}`, with a default of
  `Authorization: Bearer <key>`. Scopes apply to oauth2 only.
- Supported on `zip_runtime` (HTTP) and `byoc`. On zip_runtime the generated agent
  performs the exchange (`templates/identity_tools.py.tmpl`: workload token →
  `GetResourceOauth2Token(M2M)` / `GetResourceApiKey`). On byoc the auth is a
  declaration: exact IAM grants plus the `LAUNCHPAD_OUTBOUND_AUTH` env JSON, and
  the member's code performs the exchange. The execution role gets exact
  per-provider grants, never the family-wide identity wildcard.
- **Request-time validation** (`POST /api/agents`, redeploy): every referenced
  Connection must exist in the live vault, with a matching kind
  (`identity.connection_unknown` / `identity.kind_mismatch`, 422). `as_user` is
  accepted on oauth2 Connections only (an api_key Connection can only act as the
  agent, a 422 from the schema), and `obo` is refused on a tool with
  `identity.mode_unsupported` (422): obo runs on a Gateway target bound to the
  Connection instead (§3, §8.3). A stored spec
  keeps validating after its Connection is deleted, and the next save fails loudly.
- **No silent stripping**: `auth` is declared in the backend
  `AgentSpec` (which ignores unknown fields, so an undeclared key would be dropped
  on every save). In the console it round-trips `formFromStoredSpec` ↔
  `buildAgentSpec` (`lib/agent-spec.ts`) in the agent wizard. When editing,
  a Connection missing from the catalog **blocks submission** with an error instead
  of dropping the block. `authToolIssues` is unit-tested in
  `frontend/src/lib/agent-spec.test.ts`.

## 5. Agent identity page

`GET /api/agents/{agent_id}/identity` (member) returns:

- `workload_identity`: `{status, name, arn, allowed_return_urls}`, from
  `GetAgentRuntime` → `workloadIdentityDetails` and then `GetWorkloadIdentity`.
  `status` is `ready`, `none` (the runtime reports no identity), `missing` (AWS no
  longer has the runtime) or `not_deployed`.
- `inbound`: `{mode: "iam", source}` (§8.1).
- `downstreams[]`: each tool with auth (mode, Connection and that Connection's
  status), each attached gateway (`as_agent`, `kind: "aws_iam"`, no Connection: the
  agent signs with its own execution role), and each Gateway target bound to a
  Connection.

The v2 page is `/v2/agents?view=identity&id=<agent>`.

## 6. Not offered

- Secret rotation through `Update*CredentialProvider`. The API exists (§1.1, §8.4).
  The console has no action for it: delete the Connection and create it again.
- Inbound JWT on a Runtime or on the gateway (§8.1).
- Per-Connection workspace visibility. A Connection is scoped to its workspace's
  token vault by construction.

## 7. `as_user` (3LO)

An `as_user` downstream is called with **the end user's own token**. That token
comes from a one-time consent at the IdP and is kept in the AgentCore Identity
token vault under (workload identity, user). Launchpad never sees it. The ledger
holds only derived progress: pending sessions, grants and revocations.

### 7.1 The four legs

1. **Ask.** On zip_runtime the generated tool
   (`templates/identity_tools.py.tmpl`) calls
   `GetResourceOauth2Token(oauth2Flow=USER_FEDERATION)` with the workload token of
   the invoking user (the platform always sends `runtimeUserId` when a tool carries
   auth), `resourceOauth2ReturnUrl` and a `customState` of `{agent_id, tool,
   session_id}`. The call is **non-blocking**. With no vaulted token, the response
   carries `authorizationUrl` + `sessionUri`. The tool then queues an auth notice
   and answers the model with a structured auth-required result. It never polls. On
   byoc the declaration (`mode: as_user` in `LAUNCHPAD_OUTBOUND_AUTH`, plus
   `LAUNCHPAD_OAUTH_RETURN_URL`) is handed to the member's code, which performs the
   exchange.
2. **Surface.** The invoke chain (`services/agentcore/runtime.py`) turns the notice
   into an `auth_required` SSE event `{agent_id, provider, tool, scopes, url}`. The
   `sessionUri` is stored server-side in `oauth_pending_sessions` (with the
   invoking user, the agent, the Connection and a `SESSION_TTL_S` = 900 s expiry)
   and **never reaches the browser**. A `user_grants` row goes to `pending`.
3. **Consent.** The user opens the single-use authorization URL. After consent,
   AgentCore redirects the browser to the return URL with `session_id` (the
   `sessionUri`) and `state` (the `customState`).
4. **Bind.** `/auth/return` posts `session_id` to `POST /api/identity/oauth/complete`,
   which calls `CompleteResourceTokenAuth` with the user **recorded on the pending
   session**. The caller must be that user. This leg is required: until it runs,
   the vault does not release the token. The grant goes to `authorized` and the
   session row is deleted, because it is single-use.

### 7.2 Return URL

The return URL is `oauth_return_url` (env `LAUNCHPAD_OAUTH_RETURN_URL`), or
`{public_base_url}/auth/return` when that is unset. For every spec with an as_user
tool, the deployer does two things:

- It bakes the URL into the runtime environment.
- It reconciles it onto the runtime's workload identity
  (`allowedResourceOauth2ReturnUrls`, `deployer/return_url.py`, zip_runtime and
  byoc).

A reconcile failure **fails the deploy stage** visibly. Without the URL on the
allow-list, every consent redirect would end at the provider's callback page.

### 7.3 Grants and revocation

AgentCore Identity has no API that revokes a vaulted user token. Launchpad
revokes by **forcing re-authentication**:

- `DELETE /api/identity/grants/{connection}` records a `user_token_revocations`
  row for (workspace, user, Connection). It marks each of the caller's grants on
  that Connection `revoked` and drops in-flight sessions for it, so a consent
  already under way cannot bind after the revoke.
- On every invoke of an agent with as_user tools, `services/invoke.py` computes
  the Connections whose revocation is still in force *for this agent*. The
  generated tool then sends `forceAuthentication=true`, so the IdP asks again.
- A revocation stops being in force for an agent once that agent's grant is
  re-authorized after it (`authorized_at >= requested_at`).

`effectiveStatus` in the console treats `authorized` with `force_reauth: true` as
still pending.

### 7.4 Routes, permission and errors

| Route | Policy | Behavior |
|---|---|---|
| `POST /api/identity/oauth/complete` | `perm:identity.grant` | Leg 4. Returns `{provider, agent_id, agent_name, tool, …}` |
| `GET /api/identity/grants` | member | The caller's **own** grants, never another member's |
| `GET /api/identity/grants/{connection}/status?agent_id=` | member | `{status, force_reauth, …}`, polled by the Chat auth card |
| `DELETE /api/identity/grants/{connection}` | `perm:identity.grant` | Revoke (§7.3). Returns `{revoked, provider, agents}` |
| `GET /api/identity/consent-portal` | member | The workspace gateway's portal, read back from AWS |
| `POST` / `DELETE /api/identity/consent-portal` | **admin** | Create / delete the portal (§7.6). Not member-grantable: `identity.manage` does not reach it |

`identity.grant` is a member-grantable permission and the one a new member holds by
default (revocable per user in Users): consenting is how a business user uses an agent
whose tool signs in as the caller. Without it, a member can still see their grants but
cannot bind or revoke.

Error codes (all under `apiErrors.<code>` in the console):

- `identity.session_unknown` (404): no pending session with that id. It was never
  issued, has already been used, or was dropped by a revoke.
- `identity.session_expired` (409): older than 15 minutes.
- `identity.session_user_mismatch` (403): the caller is not the user the session
  was issued for.
- `identity.session_completion_failed` (502): `CompleteResourceTokenAuth` refused.
- `identity.consent_portal_required` (409), `identity.gateway_missing` (409),
  `identity.consent_portal_exists` (409), `identity.consent_portal_not_found`
  (404), `identity.invalid_portal_name` / `identity.invalid_role_arn` /
  `identity.role_account_mismatch` / `identity.portal_scopes` (422): see §7.6.

### 7.5 Console surfaces (v2)

- **Chat auth card** (`v2/pages/chat/AuthCard.tsx`, logic in `lib/user-grants.ts`):
  - Shows the Connection, the tool, the scopes and an "Open authorization" link.
  - While live, it polls the grant status every 2.5 s, up to the 15-minute
    session limit. It flips to authorized as soon as consent completes in another
    tab, and the **Retry** then re-sends the user turn that triggered the ask.
  - A card restored from history has no URL, because the URL is single-use and
    never persisted. It checks the status once and offers the retry.
- **`/auth/return`** (`v2/pages/AuthReturn.tsx`):
  - Runs leg 4 and removes the spent `session_id` from the address bar.
  - Shows binding / done / failed, with the mapped error code.
  - Offers a way back to the chat named in the `state`.
- **My authorizations** / 我的授权 (`/v2/connections?view=mine`, a tab of Outbound
  credentials): the caller's
  grants per (Connection, agent), with status. Revoke goes through a ConfirmDialog, is busy while the call
  runs, and is disabled while a revocation is in force or without
  `identity.grant`.
  Deleting an agent drops every user's grants on it (its workload identity, and
  every vaulted token keyed by it, goes with the runtime); deleting a Connection
  drops its grants, revocations and in-flight consents. A grant whose agent no
  longer exists is hidden from the list.
- **Agent wizard**: an OAuth2 tool can pick the acting mode `as_user`. An api_key
  tool cannot.

**`/v1` never starts a consent.** Leg 4 needs a signed-in console user matching
the recorded runtime user and a page for the person to consent on; a `/v1` caller
is a person (an access credential) but has no such page.
So when an `as_user` tool asks for consent on a `/v1` call, Launchpad records no
pending session and the call fails with `identity.as_user_requires_console` (409;
an `error` event on the stream). Authorize the tool once from console Chat.

### 7.6 Consent Portal (as_user Gateway targets)

An as_user **Gateway target** (`grantType=AUTHORIZATION_CODE`) differs from an
as_user tool. The *gateway* performs the exchange, so the consent has to happen
somewhere the gateway knows about. AgentCore provides this as a managed **Consent
Portal**, one per gateway. The portal signs the user in with the gateway's inbound
IdP and lists the gateway's AUTHORIZATION_CODE targets for the user to connect.

**Not usable on this build's gateway.** The portal signs users in through the
gateway's JWT authorizer, and the bootstrap creates the workspace gateway with
`AWS_IAM` (`docs/cn/interfaces/gateway-iam.md`). So no portal is `ACTIVE` for it,
and creating an `as_user` Gateway target is refused with
`identity.consent_portal_required` (409) before any AWS write. The `as_user` *tool*
path (§7.1) needs no portal and is the one to use.

The backend half exists and is covered by hermetic tests
(`tests/test_consent_portal.py`): the wrappers are
`services/agentcore/consent_portal.py`, the service is `services/consent_portals.py`,
and the routes are listed in §7.4. There is no console page for the portal. With an
`ACTIVE` portal, the target is created with `grantType: AUTHORIZATION_CODE` and
`defaultReturnUrl: <portalUrl>/connect/callback`, and the portal view returns both
URLs the operator must wire (`callbacks`).

**What a portal needs** (from the devguide):

1. **A JWT-inbound workspace gateway.** Its authorizer must reference an OIDC IdP
   that issues JWT access tokens. OAuth2-only vendors (GitHub, Slack, Salesforce,
   Atlassian, LinkedIn) cannot be the portal's IdP, although they remain valid as
   target providers.
2. **An OAuth2 Connection for that IdP**, passed as `connection`.
   - It must have the **same issuer** as the gateway authorizer, which AWS
     validates at create time.
   - The IdP app must be an OIDC web app using the authorization-code grant, with
     a client secret.
   - Its scopes must include `openid`; otherwise the create fails with
     `identity.portal_scopes`.
3. **An execution role** (`execution_role_arn`), which Launchpad deliberately does
   not create. The backend principal passes this role to AgentCore, so:
   - Only an **administrator** can create or delete the portal (route policy
     `ADMIN`; a member gets `403 auth.forbidden` even with `identity.manage`).
   - The ARN must be `arn:<partition>:iam::<workspace account>:role/…`, where the
     partition is the one of the workspace region. A role in any other account or
     partition is refused with `identity.role_account_mismatch` (422) before any
     AWS call, as is any role while the workspace account is unknown.
   - **Its name must be one the console host may pass to AgentCore**:
     `launchpad-gateway-role-<name>-<env>` (the environment's name last). The host's
     role passes five kinds of role, by name and for its own environment, and no other
     (`docs/cn/interfaces/deploy.md` §14.1); a role named anything else is refused by
     IAM with `AccessDenied` on `iam:PassRole` when the portal is created.
   - The role needs:
     - Trust: `bedrock-agentcore.amazonaws.com`, with `aws:SourceAccount` and
       `aws:SourceArn` = the portal ARN. The ARN can only be added after the portal
       exists.
     - `bedrock-agentcore:GetGateway`, `GetGatewayTarget` and `ListGatewayTargets` on
       the gateway.
     - `GetOauth2CredentialProvider` and `ListOauth2CredentialProviders` on
       `token-vault/default` and its `oauth2credentialprovider/*`.
     - `CompleteResourceTokenAuth`, `GetResourceOauth2Token` and
       `GetWorkloadAccessTokenForJWT` on `*`.
     - `secretsmanager:GetSecretValue` on
       `bedrock-agentcore-identity!default/oauth2/*`, conditioned on the
       `aws:secretsmanager:owningService` tag.
4. **Two URLs to wire once the portal is `ACTIVE`:**
   - `<portalUrl>/callback` goes on the IdP app's allowed redirect URIs.
   - `<portalUrl>/connect/callback` is every as_user target's `defaultReturnUrl`,
     which Launchpad sets itself.

Sources (AWS devguide, `https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/`):
[identity-consent-portal-prerequisites](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-consent-portal-prerequisites.html),
[identity-consent-portal-execution-role](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-consent-portal-execution-role.html),
[identity-create-consent-portal](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-create-consent-portal.html),
[identity-configure-consent-portal-target](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-configure-consent-portal-target.html),
[identity-update-consent-portal](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-update-consent-portal.html),
[identity-create-consent-portal-console](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/identity-create-consent-portal-console.html),
and the AWS ML blog post
[Manage end-user OAuth consent for AI agents with Amazon Bedrock AgentCore](https://aws.amazon.com/blogs/machine-learning/manage-end-user-oauth-consent-for-ai-agents-with-amazon-bedrock-agentcore/).

## 8. Inbound auth, the memory actor and `obo`

### 8.1 Inbound auth: IAM (SigV4)

A Runtime accepts one inbound mode in this build: AWS IAM SigV4. No JWT authorizer
is configured on a Runtime, a workspace has no inbound-auth default, and the agent
page has no switch. `GET /api/agents/{agent_id}/identity` reports
`inbound: {mode: "iam"}` for every agent. The Gateway side of the same decision is
in `docs/cn/interfaces/gateway-iam.md`.

### 8.2 The memory actor

The Memory actor does not depend on a caller's token. Launchpad keeps the actor at
`scoped_actor(agent_id, human)` = `<agent>__<human>` and carries it in the payload
(`actor_id`), with `human` derived server-side from the signed console session or
the `/v1` access credential. Memory namespaces are keyed on the `actorId` the
runtime code passes. Nothing in the `bedrock-agentcore` model binds it to a token
subject.

### 8.3 `obo`: on-behalf-of token exchange

An `obo` downstream exchanges the **caller's inbound JWT** for a downstream token
at the IdP, so the downstream sees the user rather than the agent. Unlike
`as_user`, there is no consent click.

**Not usable on this build's gateway.** The exchange needs a JWT that the gateway
accepted, and the workspace gateway is created with `AWS_IAM` (§8.1,
`docs/cn/interfaces/gateway-iam.md`). Creating an `obo` target on it is refused with
`409 identity.obo_needs_jwt_gateway`. What does work here: a `CustomOauth2`
Connection can be created with an on-behalf-of config, and the checks below run.
An agent's call to the data service carries the asking person's token by another
route, sealed by the hub and opened by the gateway interceptor
(`docs/cn/interfaces/coa-delegation.md`).

**What AWS offers** (`bedrock-agentcore-control`):

- `CustomOauth2ProviderConfigInput.onBehalfOfTokenExchangeConfig` takes a
  `grantType`:
  - `TOKEN_EXCHANGE`, RFC 8693 (`urn:ietf:params:oauth:grant-type:token-exchange`)
  - `JWT_AUTHORIZATION_GRANT`, RFC 7523 (`urn:ietf:params:oauth:grant-type:jwt-bearer`)
- `TOKEN_EXCHANGE` also takes a `tokenExchangeGrantTypeConfig`:
  - `actorTokenContent` is one of `NONE`, `M2M` or `AWS_IAM_ID_TOKEN_JWT`.
  - `actorTokenScopes` applies to M2M only.
  - Launchpad offers `NONE` and `M2M`. `AWS_IAM_ID_TOKEN_JWT` needs
    `iam:EnableOutboundWebIdentityFederation` on the account, which is an account
    decision.
- A Gateway target's `oauthCredentialProvider.grantType` accepts `TOKEN_EXCHANGE`.
  The runtime-side call is `GetResourceOauth2Token(oauth2Flow=ON_BEHALF_OF_TOKEN_EXCHANGE)`.
- Doc sources:
  - [on-behalf-of-token-exchange](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/on-behalf-of-token-exchange.html)
    has the grant mapping. It says MicrosoftOauth2 exchanges via jwt-bearer.
  - [gateway-outbound-auth](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/gateway-outbound-auth.html)
    says token exchange is supported on MCP-server and OpenAPI targets.
  - The AWS ML blog *Implement on-behalf-of token exchange for multi-tenant agents
    with AgentCore Gateway* covers Auth0, Keycloak and Okta over RFC 8693, and
    Entra ID over jwt-bearer.

**Requirements Launchpad enforces:**

1. **A CUSTOM_JWT gateway.** The gateway exchanges the inbound token, so an
   IAM-authorized gateway has nothing to exchange (`409 identity.obo_needs_jwt_gateway`).
   This is the check that refuses every `obo` target in this build.
2. **A CustomOauth2 Connection created with `obo`.** Other vendors get
   `422 identity.obo_vendor_unsupported`. A target on a Connection without an OBO
   config gets `422 identity.obo_unsupported`. Malformed fields get
   `422 identity.obo_invalid`.
3. **An IdP that implements the chosen grant.**
   - A discovery document whose `grant_types_supported` omits the grant URN gets
     `422 identity.obo_unsupported`.
   - An IdP that declares nothing is let through. The exchange then fails at call
     time.

**Issuer consistency hint (non-blocking).** The token the gateway exchanges is the
caller's inbound JWT, which the gateway's `customJWTAuthorizer` accepted. The
Connection's IdP has to trust that issuer as a subject-token issuer. When an
`obo` target is created, Launchpad compares the Connection's issuer with the
gateway authorizer's issuer. Each is the discovery URL minus the well-known suffix,
with scheme and host lowercased. When they differ, the `201` response carries

```json
"warnings": [{"code": "identity.obo_issuer_mismatch", "message": "...",
              "detail": {"connection": "...", "connection_issuer": "...",
                         "gateway_issuer": "..."}}]
```

The console shows it above the targets table. It is not a refusal: a
cross-issuer trust (one IdP configured to accept subject tokens another IdP issued)
is a legitimate setup. An issuer that cannot be derived on either side
yields no warning. `warnings` is always present, and empty when nothing applies.

The hermetic tests cover the Connection's config, the refusals and the warning
(`tests/test_obo.py`). A successful exchange has not been run: it needs a
CUSTOM_JWT gateway and an RFC 8693 or RFC 7523 IdP.

### 8.4 `Update*CredentialProvider`

The service model has `UpdateOauth2CredentialProvider` and
`UpdateApiKeyCredentialProvider`. The OAuth2 update requires `name`,
`credentialProviderVendor` and a full `oauth2ProviderConfigInput`: it is a
replace, not a patch. The console exposes neither rotation nor editing the OBO
config of an existing Connection. To change either, recreate the Connection, and
keep the target's binding in mind.

### 8.5 Policy on Gateway tool calls

Which tool a person may call through a gateway is decided by policy, not by a
Connection. A policy engine is attached to a gateway, and the gateway interceptor
evaluates every tool call against that engine's policies with the caller's
identity (`docs/cn/interfaces/policy-engines.md`). The console page is `/v2/policy`.

In Chat, a tool call that a policy denies for the signed-in user shows a
**policy-deny card** next to the `as_user` consent card: the tool, the denying
policy when one is named, the engine stage, and links to the policy and to the
engine's decisions (`v2/pages/chat/PolicyDenyCard.tsx`). There is no automatic
retry.
