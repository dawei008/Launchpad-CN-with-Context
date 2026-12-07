# Data Layer

REST API for programmatic query/retrieval. Thin Lambda adapter that forwards requests to the Context Manager via AgentCore Runtime.

## Endpoints

| Method | Path | Description |
|--------|------|-------------|
| POST | `/namespaces/{namespaceId}/query` | Unified NL query (tiered resolution) |
| POST | `/namespaces/{namespaceId}/translate` | NL-to-SPARQL translation only |
| POST | `/namespaces/{namespaceId}/kb/search` | Vector search (OpenSearch) |
| POST | `/namespaces/{namespaceId}/graph/traverse` | Graph traversal (Neptune) |
| GET  | `/namespaces/{namespaceId}/schema` | Schema discovery, returns queryable classes and properties |

## How it works

```
Console host → entry (JWT + Cedar, through the authorizer Lambda) → private API Gateway (IAM) → Lambda → AgentCore Runtime → Context Manager
```

The Lambda validates input, forwards the caller's access token to AgentCore via HTTPS, and returns the response. No business logic lives here.

## Auth

The token is the signed-in user's **access token** from the deployment's identity provider. The console's back end asks for it with the scope `coa-console`, so its `aud` contains `coa-console`. The entry accepts it from the console's host only and hands it to the Lambda. The ID token of the MCP proxy's client is refused here (`docs/cn/interfaces/idp.md`, "Who holds which token").

Cedar actions: `query` (query/translate/traverse), `searchDocuments` (kb/search), `viewNamespace` (schema).

## Errors

| Error | HTTP | Meaning |
|-------|------|---------|
| `QueryTranslationError` | 400 | NL-to-SPARQL failed |
| `DataSourceUnavailableError` | 502 | Backend unreachable/timeout |
| `StatementFailedError` | 422 | The engine was reached and refused a metric's statement (an unknown column or table, its syntax, a value it could not convert) |
| `AccessDeniedError` | 403 | SQL firewall deny |

## Dev

```bash
uv run ruff check packages/data-layer                    # lint
uv run mypy packages/data-layer/src --ignore-missing-imports  # type check
pnpm --filter coa-infra exec cdk deploy <prefix>-<env>-data-layer <prefix>-<env>-api -c resource_prefix=<prefix> -c env=<env> --require-approval=never  # deploy
```

## Related files

- `models/src/main/smithy/serve.smithy` — API contract (operations + shapes)
- `models/src/main/smithy/data-layer.smithy` — Service definition
- `infra/lib/stacks/services/data-layer-stack.ts` — CDK stack
- `packages/context-manager/src/coa_serve/main.py` — Action handlers
