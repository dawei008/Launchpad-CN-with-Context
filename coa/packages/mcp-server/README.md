# MCP Server

- **Status**: In Progress

## Overview

Exposes Context Ontology Accelerator capabilities as 6 discoverable MCP tools for AI agents via Streamable HTTP
on AgentCore Runtime (`--protocol MCP`, port 8000).

**Architecture**: Thin protocol adapter on a separate AgentCore Runtime.
- Discovery tools (list_metrics, describe_schema) invoke backend Lambdas directly via `lambda:InvokeFunction`
- Execution tools (query, translate_sparql, rag_retrieval, graph_traversal) delegate to the Context Manager via its AgentCore HTTP invocations endpoint
- MCP server handles: MCP protocol framing, JWT extraction, pre-auth (Cedar), audit logging
- Context Manager handles: orchestration, data access (Neptune, Athena, OpenSearch, Bedrock)

The MCP server does NOT run the orchestrator in-process. It has minimal direct data access.
Needs DynamoDB (role resolution), Lambda invoke (discovery), and HTTPS egress (to invoke the CM).

## Tools

| Tool | Category | Description |
|------|----------|-------------|
| `list_metrics` | Discovery | List governed metric definitions (name, description, dimensions) |
| `describe_schema` | Discovery | Describe ontology classes, properties, and data source tables |
| `query` | Execution | End-to-end NL query with tiered resolution |
| `translate_sparql` | Execution | Translate NL to SPARQL using the published ontology |
| `rag_retrieval` | Execution | Retrieve semantically similar document chunks |
| `graph_traversal` | Execution | Traverse the semantic graph for entity relationships |

Every tool is published with the MCP tool annotations `readOnlyHint: true` and `openWorldHint: false`
(`coa_mcp.tools.READ_ONLY`; a service runtime's `list_data_domains` too): each one reads, and its domain is the
namespace's own data. Clients use `readOnlyHint` to decide whether a call needs a person's confirmation; a tool
without it is treated as one that writes. What the service records about a call (the audit line, the query trace
history, a service runtime's call counters) is not a change the tool makes. `destructiveHint` and
`idempotentHint` mean something only for a tool that is not read-only, so they are not set. A tool added here
that writes anything must not carry `READ_ONLY`.

## Running Locally

```bash
# Full mode (needs deployed metric-service + ontology-engine Lambdas + Context Manager)
SCL_AUTH_ENABLED=false \
CM_RUNTIME_ARN=arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/your_cm_runtime \
METRIC_SERVICE_LAMBDA_ARN=arn:aws:lambda:us-east-1:123456789012:function:coa-dev-metric-api \
ONTOLOGY_PROXY_LAMBDA_ARN=arn:aws:lambda:us-east-1:123456789012:function:coa-dev-ontology-api-proxy \
  uv run python -m coa_mcp

# Test with MCP Inspector
npx @modelcontextprotocol/inspector uv run python -m coa_mcp
```

## IDE Integration (Kiro / Claude Desktop)

Connect your IDE to the deployed MCP server using `mcp-proxy` as a stdio-to-streamable-http bridge.

### Prerequisites

- Node.js 18+ (the proxy runs on Node)
- `uvx` installed (`pip install uv`). The proxy spawns `uvx mcp-proxy` internally
- AWS credentials for this account on your default profile (any read-only role that can read SSM)
- Deployed `coa-dev-mcp` stack

### How it works

```
IDE (stdio) --> mcp-proxy (OIDC PKCE + Bearer ID token) --> HTTPS --> entry /agentcore/mcp/ --> AgentCore Runtime --> MCP Server
```

The `packages/mcp-proxy` bridge handles authentication itself, so there is no token
script. On first run it opens a browser for an OIDC PKCE login (no password
stored), caches a refresh token in `~/.scl/tokens.json`, and keeps you signed in
for 30 days. Each request is authenticated as **your own** identity, so
Cedar grants and the audit log reflect you, not a shared account. It
auto-discovers the runtime ARN, MCP client id, and issuer from SSM under the
deployment's resource prefix (default `/coa`).

In this build the proxy posts to the unified entry and never calls the runtime
itself. The entry verifies the ID token and signs the call to the runtime; the
runtime takes IAM inbound authentication and verifies the forwarded token again.
A client configured for the entry needs no AWS credentials and no SSM access.
The configuration is in `docs/cn/interfaces/entry.md` §11, and what the entry
checks is in §6 of the same document.

### Step 1: Build the proxy

`coa-mcp-proxy` is an in-repo package (not yet published), so build it from a
checkout and use the absolute path to the built entrypoint:

```bash
pnpm install          # from the repo root
cd packages/mcp-proxy
pnpm run build
# use the absolute path printed by:
echo "$PWD/dist/index.js"
```

Without a repo checkout, download the proxy source from the console's MCP Server page instead
(see `packages/mcp-proxy/README.md`).

### Step 2: Configure your IDE

Add to `.kiro/settings/mcp.json` (or Claude Desktop's `claude_desktop_config.json`),
pointing `command` at the `dist/index.js` path from Step 1:

```json
{
  "mcpServers": {
    "coa": {
      "command": "node",
      "args": ["/absolute/path/to/mcp-proxy/dist/index.js"],
      "env": {
        "AWS_REGION": "us-east-1",
        "RESOURCE_PREFIX": "coa"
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

Claude Code registers the server with one command instead of an edited file:

```bash
claude mcp add coa -- \
  env AWS_REGION=us-east-1 RESOURCE_PREFIX=coa \
  node /absolute/path/to/mcp-proxy/dist/index.js
```

Do **not** set `AWS_PROFILE` to a profile you don't have: the proxy uses the
default credential chain, and a bogus profile breaks SSM discovery.

### Step 3: Verify

Reconnect the `coa` server from the IDE's MCP panel (Kiro: Cmd+Shift+P →
"Reconnect MCP Servers"), or just invoke a tool. The first call opens a browser
for the login; after you sign in, `~/.scl/tokens.json` is written and the
tools become available. Ask the agent to run `list_metrics` for a namespace you
can access. A working setup returns the governed metrics.

### Token / session lifetime

The PKCE session refreshes silently for 30 days. If it lapses after long
inactivity, the next call reopens the browser login. To force a fresh login,
delete `~/.scl/tokens.json`.

See `packages/mcp-proxy/README.md` for the proxy's full option/override reference.

## Context Manager session affinity

Execution tools invoke the Context Manager with an
`X-Amzn-Bedrock-AgentCore-Runtime-Session-Id` derived from the caller and the
MCP session (`Mcp-Session-Id`), so every tool call of one MCP session reuses one
warm Context Manager microVM instead of cold-starting a new one per call. The id
is a hash: two users never share a Context Manager session, and the MCP session
id is not forwarded verbatim. It only routes the call; the Context Manager's
conversation memory is keyed separately (payload `sessionId`, streaming path
only), so tool calls stay independent requests.

| Variable | Default | Description |
|----------|---------|-------------|
| `SCL_CM_SESSION_SCOPE` | `mcp_session` | `mcp_session`: one Context Manager session per (caller, MCP session). `caller`: one per (caller, namespace), shared across that caller's MCP sessions — use it for clients that open a new MCP session per tool call. The MCP session is read from `Mcp-Session-Id`, else from the inbound `X-Amzn-Bedrock-AgentCore-Runtime-Session-Id`; a request with neither uses the `caller` key. |

A Context Manager session keeps answering from the runtime version it started
on until it goes idle (15 minutes by default) or reaches its maximum lifetime,
so after a Context Manager deploy an active MCP session keeps using the previous
version until then. Reconnect the MCP client (a new MCP session) to test a new
version.

A Context Manager session is one microVM, so the parallel tool calls of one MCP
session (or, with `caller`, of every MCP session of that caller on a namespace)
share its CPU and memory instead of each getting a microVM of its own. Warm
calls are much faster than cold ones, but a burst of heavy parallel calls on one
session runs slower than the same calls spread over separate sessions.

Parallel calls on a new MCP session can reach AgentCore while it is still
starting the session's microVM. AgentCore answers those with a
`RetryableConflictException`, which the server retries with backoff (about 4 s in
total) before it fails the tool call with `CM 409`. Retrying the call succeeds
once the session is warm.

## Auth Model

- **Inbound JWT**: Validated by AgentCore Runtime platform, and its signature is verified again here as defense in depth (`coa_mcp/auth/claims.py`).
  Signing keys are cached for 5 minutes; while the IdP's key endpoint is unreachable, an expired key set is
  used for up to an hour more (see "Token Validation" in `packages/control-plane/README.md`). No setting turns this off.
- **Authorization**: Cedar policies evaluated against the **delegating user** (not the agent)
- **Agent identity**: Logged for audit, never used for authorization decisions
- **Profile resolution**: User's grant resolved to `InvokeRequest.profile` before execution
- **Fail closed**: Empty/missing grant = DENY (not unrestricted access)

## Cedar Policy Configuration

Cedar evaluation is wired into the grant resolver. When `ROLES_TABLE_NAME` is set,
the server loads Cedar policies from DynamoDB and evaluates them before tool execution.

### Environment Variables

| Variable | Required | Description |
|----------|----------|-------------|
| `ROLES_TABLE_NAME` | Yes (prod) | DynamoDB table containing Cedar policies per role. When empty, Cedar evaluation is skipped (local dev). |
| `RRM_TABLE_NAME` | Yes (prod) | ResourceRoleMappings table for role resolution. |
| `AWS_REGION` | Yes | AWS region for DynamoDB access. |

### Tool to Cedar Action Mapping

The map is `TOOL_CEDAR_ACTION` in `src/coa_mcp/auth/grant_resolver.py`. "Every role" below is every
namespace role: data-analyst, ontology-analyst, data-steward, namespace-maintainer, namespace-owner
(and mcp-service-reader, the role seeded with a service identity).

| MCP Tool | Cedar Action | Roles the tool runs for | What a role without `viewOntology` gets |
|----------|-------------|-------------------------|------------------------------------------|
| `list_metrics` | `viewNamespace` | every role | the same |
| `describe_schema` | `viewOntology` | every role except data-analyst | refused (`action_denied`) |
| `query` | `query` | every role | the answer, without the generated SPARQL |
| `translate_sparql` | `query` | every role | runs, `sparqlQuery` emptied |
| `rag_retrieval` | `searchDocuments` | every role | the same |
| `graph_traversal` | `traverseGraph` | every role | runs, `entities` and `relationships` emptied |

`data-analyst` is the one role without `viewOntology` (schema-blind). `ontology-analyst` is the same role
with `viewOntology` added: for people who need all six tools with the ontology shown, read-only. Generated
SQL, source tables and metric SQL need `viewSource`, which neither holds
(`packages/control-plane/docs/authz-access-matrix.md`).

`query` answers every role through the same layers — a governed metric, the tables, the documents. A
question the tables cannot answer is answered from the documents for these roles too
(`packages/context-manager/README.md`, "When a generated statement is refused"). `CM 403` from `query`
means what it says: a table, column or metric outside the grant, or serve unable to decide.

The Playground/SSE path (context-manager) does not pass `cedar_action`, so Cedar evaluation does not apply to it. Every MCP tool passes one, and if `ROLES_TABLE_NAME` is unset the call is denied (fail closed).

For Cedar policy syntax and schema, see `libs/common/src/coa_authorization/seed/`.
