# COA MCP Proxy

Stdio bridge for connecting AI coding assistants (Kiro, Claude Desktop, Cursor) to the COA AgentCore MCP Runtime.

Handles OIDC PKCE authentication automatically: browser login on first run, silent token refresh after that.

## How it works

```
IDE (stdio) → mcp-proxy (Streamable HTTP + Bearer JWT) → the deployment's entry → AgentCore MCP Runtime
```

1. Reads the three addresses of the deployment and the path of its CA certificate from its environment
   (`SCL_CLIENT_ID`, `SCL_ISSUER`, `SCL_RUNTIME_URL`, `SCL_CA_FILE`). No AWS credentials are involved
2. Authenticates via OIDC PKCE (opens browser, no stored passwords)
3. Caches refresh token in `~/.scl/tokens.json` (600 permissions)
4. Launches `mcp-proxy` to bridge stdio to Streamable HTTP with the JWT. The token is handed to the bridge in its
   environment (`API_ACCESS_TOKEN`), never on its command line: a command line is readable by every account of
   the machine (`ps`), a process's environment by its own account only

## Setup

### Prerequisites

- Node.js 18+
- [uv](https://docs.astral.sh/uv/) (for `uvx mcp-proxy`)
- The deployment's CA certificate, saved as a file (see "Configure your MCP client")
- No AWS credentials and no access to the AWS account

### Build

Both ways below produce `dist/index.js`. Use its absolute path in your MCP client config.

From a repo checkout (this package is part of the pnpm workspace):

```bash
pnpm install                              # from the repo root
pnpm --dir packages/mcp-proxy run build
```

From the source zip on the console's MCP Server page (no repo access needed):

```bash
unzip coa-mcp-proxy-src.zip
cd coa-mcp-proxy && npm install && npm run build
```

The zip omits the test toolchain; `tests/` is included for review only. Run the tests from a repo checkout with
`pnpm --dir packages/mcp-proxy test`.

In a repo checkout the build has one more step (`postbuild`, `scripts/pack-source.mjs`): it packs this source
into that zip and writes it with its checksum to `bundle/downloads/`, which the deployment publishes at the
entry's `/downloads/`. The step and its test are not part of the zip.

Use `npm run build`, not `npx tsc`: if TypeScript is not installed, `npx tsc` downloads an unrelated
npm package named `tsc` instead of failing.

### Configure your MCP client

A deployment of this distribution is reached through one self-built origin with a certificate from its own CA
(`https://<ENTRY_IP>:8443`). Give the proxy the three addresses and the CA certificate. The console's MCP Server
page shows this block with the values of your environment filled in; in Kiro it goes into `.kiro/settings/mcp.json`:

```json
{
  "mcpServers": {
    "coa": {
      "command": "node",
      "args": ["/absolute/path/to/coa-mcp-proxy/dist/index.js"],
      "env": {
        "SCL_CLIENT_ID": "coa-mcp-cli",
        "SCL_ISSUER": "https://<ENTRY_IP>:8443/idp/realms/<REALM>",
        "SCL_RUNTIME_URL": "https://<ENTRY_IP>:8443/agentcore/mcp/",
        "SCL_CA_FILE": "/absolute/path/to/coa-entry-ca.pem"
      },
      "autoApprove": [
        "list_metrics",
        "describe_schema",
        "query",
        "translate_sparql",
        "rag_retrieval",
        "graph_traversal"
      ]
    }
  }
}
```

`autoApprove` is optional: it lists the six tools, all of which only read. If the client reports
`spawn node ENOENT`, replace `"node"` with the full path from `which node`.

Get the CA certificate from your administrator, or download it from
`https://<ENTRY_IP>:8443/downloads/coa-entry-ca.pem` and compare its SHA-256 fingerprint
(`openssl x509 -in coa-entry-ca.pem -noout -fingerprint -sha256`) with the one your administrator
gives you before using it: a file fetched over a connection you cannot yet verify proves nothing by itself.

`SCL_CA_FILE` is used for the sign-in requests and is passed to the bridge (`mcp-proxy --verify-ssl <file>`).
Certificate verification is never switched off, and there is no option to do so. `NODE_EXTRA_CA_CERTS`
alone is not enough: it covers this Node process, not the bridge it starts.

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `SCL_CLIENT_ID` | The OIDC client ID of the MCP client | none |
| `SCL_ISSUER` | The OIDC issuer URL | none |
| `SCL_RUNTIME_URL` | The MCP address of the entry | none |
| `SCL_CA_FILE` | Path of a CA certificate (PEM) to trust in addition to the public roots | none |

With the first three set the proxy looks nothing up in SSM and never contacts AWS.

### Discovery from SSM (not for a deployment of this distribution)

The code keeps a second way to find its configuration, from the stock deployment this distribution derives
from: when `SCL_CLIENT_ID`, `SCL_ISSUER`, or both of `SCL_RUNTIME_ARN` and `SCL_RUNTIME_URL` are missing, it
reads the missing ones from SSM with the caller's AWS credentials (`/<RESOURCE_PREFIX>/mcp-client-id`,
`/<RESOURCE_PREFIX>/issuer`, `/<RESOURCE_PREFIX>/mcp/runtime-arn`) and, given only an ARN, calls the runtime at
its AgentCore address with the bearer token.

That way serves a deployment whose MCP runtime accepts a bearer token directly. **A deployment of this
distribution does not**: its runtime accepts only calls signed with AWS credentials, which the entry makes
after it has verified the token, so a proxy configured this way finds the parameters and is then refused by
the runtime. Use the four variables above.

| Variable | Description | Default |
|----------|-------------|---------|
| `AWS_REGION` | AWS region of the SSM lookup and of the runtime address built from an ARN | `us-east-1` |
| `AWS_PROFILE` | AWS profile for the SSM lookup | default credential chain |
| `RESOURCE_PREFIX` | Resource prefix of the deployment; builds the SSM prefix | none (required for discovery) |
| `SCL_PREFIX` | SSM parameter prefix | `/<RESOURCE_PREFIX>` |
| `SCL_RUNTIME_ARN` | Runtime ARN, instead of the SSM lookup | from SSM |

`RESOURCE_PREFIX` and `SCL_PREFIX` have no default: the proxy stops rather than read another deployment's
parameters.

### First Run

On first connection, the proxy opens your browser to the identity provider's login page. Sign in with your credentials. The sign-in is cached and lasts as long as your session at the identity provider: 24 hours without use, 30 days at most (`docs/cn/interfaces/idp.md`, "Token lifetimes and refresh").

### Token Refresh

The cached refresh token in `~/.scl/tokens.json` automatically renews the session. Once it has expired (24 hours without use, or 30 days after the sign-in), the browser login opens again.

To force re-login:

```bash
rm ~/.scl/tokens.json
```
