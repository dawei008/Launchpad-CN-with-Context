# Interface: an identity provider that is not deployed with the product

For the administrator of an OpenID Connect provider that a deployment signs its
users in at, and for the operator who deploys against it.

The identity provider deployed with the product (Keycloak, `idp.md`) is the default and the only one
the product brings. This document is the other case: `SCL_IDENTITY_PROVIDER=external`. Nothing of an
identity provider is then deployed (no service, database, initializer or directory function), and
what `idp.md` §2 to §2b creates by itself is set up by the provider's administrator from the list below.

**Status.** The verifiers were run against a provider
that is not Keycloak (Dex 2.41.1, a local container: `idp/scripts/run_other_provider.sh`); the synthesis
of the whole application was tested with such settings. **No deployment with an external provider has
been made**, and the deployment guide (`docs/deployment-guide/`) and the combined preflight
describe the bundled provider only.

## 1. What the provider's administrator sets up

| # | What | Details |
|---|---|---|
| 1 | **Console client** (confidential) | Authorization code with PKCE (S256), a client secret, refresh tokens. Redirect URI, exact: `<console origin>/api/auth/oidc/callback` (the identity stack's output `LaunchpadRedirectUri`). If the provider sends back-channel logout notices: `<console origin>/api/auth/oidc/backchannel-logout`. |
| 2 | **MCP command-line client** (public) | Authorization code with PKCE, no secret. Redirect URI, exact: `http://localhost:9876/oauth/callback`. No web origin. Its **ID token** is what the MCP endpoint accepts: `aud` must be this client's id. An hour's lifetime is what the proxy expects. It renews the token with the client's refresh token while it runs, so the provider issues one to this client; without one the person signs in again each time the token expires. |
| 3 | **Claims in every token** | `iss` (the issuer, to the letter), `sub` (stable for a person), `email`, `iat`, `exp`; signed with RS256, keys published at the `jwks_uri` of the discovery document. |
| 4 | **A group claim** | A claim whose value is the list of the person's groups (any name; `groups` is usual), and the name of the group whose members are COA administrators. Without it nobody is an administrator. |
| 5 | **Console token** (only for COA's pages in the console) | An **access token** issued to the console client (`azp` = its client id) whose `aud` contains an audience reserved for COA's pages, in JWT form, with `email`, and a lifetime (`exp` − `iat`) of **at most 900 seconds**. Tell the operator the audience, and the scope the console asks for to get it. The token must not be obtainable by the MCP client. |
| 6 | **`userinfo`** | For a token it issued: `200` while the account is enabled and the session alive, **`401`** once the account is disabled or the session ended. A provider whose `userinfo` cannot tell (it answers `200` until the token expires) must say so: see `onlineCheck` below. |
| 7 | **Addresses** | The issuer, the `jwks_uri` and the `userinfo_endpoint` are `https` on port 443 with a certificate from a public authority, reachable from the deployment's VPC through its NAT gateway. A private authority or another port is not supported in this version. |

Not on the list because the product does not use them with an external provider: a client for the
dedicated MCP service (client credentials), a delegated audience for agent calls, a directory API.
See §4.

## 2. What the administrator hands back: the provider file

A JSON file, no secret in it (`scripts/lib/cn_external_idp.py` refuses any other key):

```json
{
  "issuerUrl": "https://login.example.com/tenant-a",
  "consoleAudience": "urn:coa:console",
  "mcpClientId": "mcp-cli-7",
  "consoleClientId": "console-backend",
  "groupClaim": "groups",
  "adminGroup": "coa-admins"
}
```

| Key | Meaning |
|---|---|
| `issuerUrl` | The issuer exactly as it stands in a token's `iss`; no trailing `/`. |
| `consoleAudience` | Item 5's audience: what the API's authorizer, the serve runtime and the entry accept for a user of COA's pages. |
| `mcpClientId` | Item 2's client id. Must differ from `consoleAudience`. |
| `consoleClientId` | Optional. Item 1's client id (`azp` of the console token). **Without it the entry accepts no console token**: COA's pages in the console have no user. |
| `groupClaim`, `adminGroup` | Item 4: the claim's name, and the group mapped to `platform-admin`. |
| `onlineCheck` | Optional, `false`: the entry does not ask `userinfo` (item 6). A disabled person's console token is then good until it expires, fifteen minutes at most. Default: asked. |

The key address and the `userinfo` address are not in the file: they are read from the provider's
discovery document (`<issuer>/.well-known/openid-configuration`), whose `issuer` must equal `issuerUrl`.

The console client's secret is the console's, not COA's: it goes into the secret the Launchpad host
reads its login credentials from, in the document format the bundled provider's initializer writes
(`idp.md` §2a), created by hand.

## 3. Deploying against it

```bash
export SCL_IDENTITY_PROVIDER=external        # on every deploy from now on; unset means the bundled provider
scripts/cn_deploy_config.py --env <env> --external-provider provider.json --models models.json --write
scripts/deploy.sh <env> --phase 1            # network, eni-warm, identity (the entry alone)
scripts/deploy.sh <env> --phase 2
```

| Where | With `external` |
|---|---|
| `cn_deploy_config.py --external-provider` | Builds `oidcSettings` and `claimsMappings` from the file and the discovery document, **before** phase 1, and reads no stack. Two keys exist only here: `oidcSettings.userinfoUrl`, `oidcSettings.consoleAuthorizedParty`. |
| `cn_deploy_config.py --check`, `--check-addresses` (run by `deploy.sh`) | Compare what is stored with an external provider's shape instead of with the identity stack. **Both refuse a deploy that would change which kind of provider a deployed environment has**: the bundled one holds every account. |
| `preflight-deploy.sh` | Asks for no first administrator and probes no registry for the provider's image. |
| Synthesis (`identity_provider=external`) | Stops without `oidcSettings`. The identity stack has the entry, its certificates and the console's certificate; its outputs `IssuerUrl` and `LaunchpadRedirectUri` remain, `IdentityProvider=external` is added, and the seven outputs about the provider's functions, accounts and secrets are absent. Token verifiers reach the key address over HTTPS (443) instead of the key-only listener. |
| The entry | `ENTRY_IDP_ORIGIN` is not set: nothing exists under `/idp/` (404). `ENTRY_OIDC_USERINFO_URL` is the discovery document's; with `onlineCheck` false, `ENTRY_OIDC_ONLINE_CHECK=off` instead, and the entry logs `console_token_online_check_off` when it starts. |
| The combined preflight (`lpcoa-preflight`) | Refuses `SCL_IDENTITY_PROVIDER=external` with one line saying it covers the bundled provider only. |

## 4. What is different, and what is not available

| With the bundled provider | With an external one |
|---|---|
| Accounts, groups, password resets: the initializer function (`idp.md` §8) | The provider's own administration. The product has no part in it. |
| A disabled account is refused at once (the entry asks `userinfo`) | The same if item 6 holds; otherwise within fifteen minutes (`onlineCheck` false). |
| Dedicated MCP services (`mcp_service_identities`, `mcp-service-identity.md`) | **Not available**: the synthesis stops and says so. Their client, token endpoint and the audience of the user's token they verify are the bundled provider's. |
| The console gets the console token and the delegated token by itself | Only what the console's adapter for that provider can obtain; with the generic adapter neither (`launchpad/docs/cn/interfaces/users-and-ownership.md` §9): COA's pages show that the provider does not support them, and agent calls carry no user. `consoleClientId` and item 5 matter only once an adapter can obtain the token. |
| Console learns of a sign-out and of a disabled account from the provider | The console's side: `launchpad/docs/cn/interfaces/users-and-ownership.md` §9. |
| The entry's CA signs the provider's certificate | The provider's certificate is a public authority's. The entry's CA still signs the entry's and the console's certificates. |

Measured with Dex 2.41.1: its ID token passes the MCP rule and a cross-client token
(`audience:server:client_id:<audience>`, 15 minutes) passes the console rule, both by configuration
alone; its `groups` claim is read by the shared verifier. It has no client-credentials grant, no
end-session endpoint, no back-channel logout, no `auth_time`; its `userinfo` answers `200` for any token
it signed until the token expires and `403` (not `401`) for one it does not know, so with it
`onlineCheck` is `false`.

## 5. Not made configurable

The names of the `sub` and `email` claims, the fifteen-minute limit of the console token, the redirect
path of the console and of the MCP proxy, and RS256. A provider that needs another value needs a change
of code, with tests, not a setting.
