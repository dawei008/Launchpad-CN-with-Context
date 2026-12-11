# COA MCP Proxy

Stdio bridge for connecting AI assistants (Amazon Quick, Kiro, Claude Desktop, Cursor) to the COA AgentCore MCP Runtime.

Handles OIDC PKCE authentication automatically: browser login on first run, silent token renewal after that, also while a
client keeps the proxy running for days.

## How it works

```
IDE (stdio) → mcp-proxy bridge (Streamable HTTP, 127.0.0.1) → the proxy's forwarder (Bearer JWT, TLS) → the deployment's entry → AgentCore MCP Runtime
```

1. Reads the three addresses of the deployment and the path of its CA certificate from its environment
   (`SCL_CLIENT_ID`, `SCL_ISSUER`, `SCL_RUNTIME_URL`, `SCL_CA_FILE`). No AWS credentials are involved
2. Authenticates via OIDC PKCE (opens browser, no stored passwords)
3. Caches refresh token in `~/.scl/tokens.json` (600 permissions)
4. Starts a forwarder on `127.0.0.1` and launches `mcp-proxy` to bridge stdio to Streamable HTTP against it. The
   forwarder puts your current ID token on each request and sends the request on to the entry over TLS. It renews
   the token before it expires (see "Token Refresh")
5. Gives the bridge a secret made for this start, which only the forwarder accepts. The secret goes into the
   bridge's environment (`API_ACCESS_TOKEN`), never onto its command line: a command line is readable by every
   account of the machine (`ps`), a process's environment by its own account only. Your token stays in the
   proxy's own process

## Setup

### Prerequisites

- Node.js 18+
- [uv](https://docs.astral.sh/uv/) (for `uvx mcp-proxy`). The proxy looks for `uvx` in `~/.local/bin`,
  `/usr/local/bin`, `/opt/homebrew/bin`, `~/.cargo/bin` and every absolute directory of `PATH`. A relative entry
  such as `.` or `bin` is skipped: it would mean the client's working directory. When the proxy finds no `uvx`,
  it stops before the sign-in and lists where it looked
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

`SCL_CA_FILE` is used for the sign-in requests and for the forwarder's connection to the entry. The bridge
connects only to the forwarder on `127.0.0.1` and is given no certificate option. Certificate verification is
never switched off, and there is no option to do so. The proxy removes `NODE_TLS_REJECT_UNAUTHORIZED` from its
environment at start, and its own requests ask for verification explicitly.

### Amazon Quick

Use a local connector of the Amazon Quick desktop app. In the app, open **Customize** → **Connectors** →
**Create** → **Local connector**. The menu names are the ones in the
[AWS documentation](https://docs.aws.amazon.com/quick/latest/userguide/local-connectors.html) and may differ in
your version of Quick. Choose **Import** and enter the path of a file that holds the configuration above, or
choose **Local** and fill in **Command**, **Arguments** and the environment variables by hand. Quick's cloud
connectors cannot reach a deployment of this distribution. Three things differ from Kiro:

- Add `PATH` to `env`, for example `"PATH": "/opt/homebrew/bin:/usr/bin:/bin"`. Quick starts a local command
  with only part of its own environment, and `PATH` lets the proxy find `uvx`. If `which uvx` prints another
  directory, put that directory first.
- Set `command` to the path where node is installed, as `node -e "console.log(process.execPath)"` prints it.
  Under a version manager such as fnm or nvm, `which node` prints a path that is valid only in that terminal.
- Set **Timeout (seconds)** to 300. The first start waits while you sign in in the browser, and the default of
  30 seconds is too short.

The first time, and after a while without use, run the proxy once in a terminal before you open Quick, with the same
environment variables: `node /absolute/path/to/coa-mcp-proxy/dist/index.js`. It downloads the Python dependencies of
its bridge, which can take longer than Quick waits for a connector to start. When it prints `Authenticated.` and a
line with `200 OK`, press Ctrl+C. In mainland China, set `UV_INDEX_URL` to the address of the PyPI mirror you use, in
the terminal and in the connector's `env`.

If Quick says that the client session is not running, one of two things happened: the dependencies were still
downloading, or the proxy stopped after its sign-in expired. Close the connector and open it again. If that does not help, run the proxy
in a terminal as above and read what it prints.

Tell Quick the namespace id at the start of a chat. The tools take the id, not the name. The console's MCP Server
page shows the id and a message to start with.

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `SCL_CLIENT_ID` | The OIDC client ID of the MCP client | none |
| `SCL_ISSUER` | The OIDC issuer URL | none |
| `SCL_RUNTIME_URL` | The MCP address of the entry | none |
| `SCL_CA_FILE` | Path of a CA certificate (PEM) to trust in addition to the public roots | none |

The proxy stops at start when one of the first three is missing. It reads no other setting and never contacts AWS.

Some clients, such as the local connectors of a desktop app, start the proxy with only part of their own
environment. Without `HOME` the proxy still finds `~/.scl/tokens.json`, because Node reads the home directory from
the account. With a short `PATH` it still looks for `uvx` in the places listed under "Prerequisites".

### First Run

On first connection, the proxy opens your browser to the identity provider's login page. Sign in with your credentials. The sign-in is cached and lasts as long as your session at the identity provider: 24 hours without use, 30 days at most (`docs/cn/interfaces/idp.md`, "Token lifetimes and refresh").

### Token Refresh

The ID token lasts one hour. The forwarder renews it with the cached refresh token in `~/.scl/tokens.json` a minute
before it expires. It also renews it when the entry refuses it, for example after the computer slept past the
expiry, and then sends the request again. A client that keeps the proxy running stays connected without a restart.

The sign-in itself ends after 24 hours without use, or 30 days after you signed in. A tool call then fails with
"登录已过期，请重新连接这个连接器以重新登录。(Your sign-in has expired: reconnect this connector to sign in again.)".
Reconnect the connector or restart the client, and the proxy opens the browser login. If you sign in from another
client first, the running proxy reads the new cache file at its next renewal and goes on working.

Other failures also reach the client as a tool error, not as a time-out: an identity provider that does not answer
a renewal within 10 seconds, an entry that does not accept the connection within 10 seconds, and an error answer of
the entry. The connection stays open, and the next call is tried again. A renewal that starts in the last minute of
a token's life runs beside the request, so the request does not wait for it. The error a client sees names the kind
of failure, such as "the connection was refused", and no address. The details are on the proxy's stderr.

When the cache file cannot be written, for example on a full disk, the proxy goes on with the renewed token from
memory and says so on stderr. The next start may then open the browser login.

To force re-login:

```bash
rm ~/.scl/tokens.json
```
