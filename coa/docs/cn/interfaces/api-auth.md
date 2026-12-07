# Interface: API authentication through the entry, and downloads by ticket

This is the backend half; the entry's side is `entry.md` §14.

The stacks always deploy it this way. A Lambda whose handler does not point at the wrapper, with
`COA_DOWNLOAD_DELIVERY` unset, runs the stock code path; no stack creates one.

`<ACCOUNT_ID>` stands for the account, `<p>` for the partition (`aws-cn`).

## 1. The two flows in one picture

```text
browser ──HTTPS──▶ entry ──(1) lambda:Invoke──▶ authorizer Lambda (stock, unchanged)
                     │◀── policy + context ──────┘
                     │
                     └─(2) SigV4 "execute-api" + X-Coa-Authorizer-Context + X-Coa-User-Authorization
                            ▼
                     private REST API (every method AWS_IAM) ──▶ integration Lambda
                                                                  handler = coa_common.api_auth_wrapper.handler
                                                                  └─ checks requestContext.identity, restores
                                                                     requestContext.authorizer and Authorization,
                                                                     calls the stock handler (unchanged)

download:  API response carries "/files/<ticket>" instead of a presigned GET URL
browser ──GET /files/<ticket> + Authorization──▶ entry ──▶ S3 (ticket record, claim marker, object; header-signed)
```

## 2. Request headers from the entry to the API

Both headers are required on every request the entry sends to a Lambda-backed method. The entry sets them itself;
it never forwards a client-supplied copy (add both names to the entry's "never forwarded from a client" list,
together with their underscore spellings). The entry SHOULD include both in the SigV4 signed headers.

| Header | Value | Limit |
|---|---|---|
| `X-Coa-Authorizer-Context` | the envelope of §2.1, encoded per §2.2 | value ≤ **8192 bytes** |
| `X-Coa-User-Authorization` | the browser's `Authorization` header value, verbatim (`Bearer <token>`) | value ≤ **8192 bytes** |

Why a second header: under `AWS_IAM` the `Authorization` header is the SigV4 value and API Gateway does not deliver
it to the Lambda. Handlers read the user's bearer token from `headers.Authorization`
(`coa_data_layer.handler._get_bearer_token` forwards it to the serve runtime and to the ontology proxy), so the
wrapper puts it back.

Why 8192: one header of 16 000 bytes and two of 8 000 bytes arrive intact, and a header of 20 000 is refused
(413 `HTTP header is larger than 20480 bytes.`); whether 20 480 counts one header or the whole block is not known. Two headers of at most 8 192 bytes plus the session token (about 1.3 KB) and the rest stay under
20 480 in either reading.

Header names arrive with the caller's casing; the wrapper reads them case-insensitively. Each must have exactly one
value: at most one key spelling in `headers`, at most one key spelling with one value in `multiValueHeaders`,
present in at least one of the two maps, and equal where both carry it. (API Gateway fills both maps; a hand-built
event with only one of them is accepted.)

### 2.1 The envelope

A JSON object, UTF-8, with exactly these members:

```json
{
  "principalId": "alice@example.com",
  "context": {"userId": "alice@example.com", "sub": "9f1c…", "email": "alice@example.com",
              "groups": "analysts,stewards", "globalRoles": "", "tokenType": "jwt"},
  "route": {"httpMethod": "GET",
            "resource": "/namespaces/{namespaceId}/metrics",
            "pathParameters": {"namespaceId": "0b6f5c0e-…"}},
  "integrationLatency": 12
}
```

| Member | Type | Meaning |
|---|---|---|
| `principalId` | non-empty string | `principalId` of the authorizer's response |
| `context` | object, every value a string | the authorizer's `context`, verbatim (all keys; today `userId`, `sub`, `email`, `groups`, `globalRoles`, `tokenType`, and per route `agentIdentity`, `canViewSource`, `canViewOntology`, `viewSourceNamespaces`). The key `principalId` is not allowed inside it |
| `route.httpMethod` | string, upper case | the method the authorizer was asked about |
| `route.resource` | string | the API resource template the authorizer was asked about |
| `route.pathParameters` | object, every value a string (`{}` when the route has none) | the path parameters the authorizer was asked about, **still percent-encoded**, as API Gateway delivers them (`api_proxy_handler._forward` relies on that) |
| `integrationLatency` | optional non-negative integer | milliseconds the authorizer call took; restored as `requestContext.authorizer.integrationLatency` (the data-layer handler reports it) |

Unknown members, a missing member or a wrong type make the envelope malformed.

`route` is what makes the entry's decision and API Gateway's dispatch the same request. The entry has to match
the request path against the API's resource templates to ask the authorizer at all (the authorizer maps
`httpMethod` + `resource` + `pathParameters` to a Cedar action and resource). The wrapper compares `route` with
`event.httpMethod`, `event.resource` and `event.pathParameters` as API Gateway computed them and refuses on any
difference, so a route the entry matched differently from API Gateway fails closed instead of running a handler
under a decision made for another action or namespace.

### 2.2 Encoding

```text
value   = scheme "." payload
scheme  = "v1"    payload = base64url(JSON bytes), no padding
        | "v1z"   payload = base64url(zlib-compress(JSON bytes)), no padding      (RFC 1950, as Python zlib.compress)
```

Rules for the entry:

1. Serialize the envelope compactly (no insignificant white space). Use `v1` if the value is ≤ 8192 bytes.
2. Otherwise use `v1z`. If that value is ≤ 8192 bytes, send it.
3. Otherwise **do not send the request**: answer the browser `403 {"message":"Authorization context too large"}`
   and log it. Never truncate a member: `groups` and `viewSourceNamespaces` decide what a handler shows.

Rules for the wrapper: a value longer than 8192 bytes, an unknown scheme, invalid base64url, a decompressed size
over 65 536 bytes, invalid UTF-8/JSON or a malformed envelope is refused (§5).

The same encoder and decoder are in `coa_common.api_auth_wrapper` (`encode_authorizer_context`,
`decode_authorizer_context`); the entry is not a member of the uv workspace, so it re-implements the encoder —
`libs/common/tests/unit/test_api_auth_wrapper.py` has the vectors.

## 3. What the entry does for `/api/<rest>` (requirements on the other half)

1. Match method and path against the API's routes (the merged control-plane and data-layer OpenAPI documents that
   `ApiStack` deploys; literal segments win over `{parameter}` segments, as in API Gateway). No match → 404 without
   calling anything. `GET /health` and `OPTIONS` are not Lambda-backed (mock integrations): sign and forward them
   without the two headers.
2. Invoke the authorizer Lambda (`{prefix}-{env}-authorizer`, `RequestResponse`) with a REQUEST-authorizer event:
   `type: "REQUEST"`, `methodArn: arn:<p>:execute-api:<region>:<ACCOUNT_ID>:<api-id>/<stage>/<METHOD>/<path without
   leading slash>`, `httpMethod`, `resource`, `path`, `pathParameters` (percent-encoded segments),
   `queryStringParameters`, `headers: {"Authorization": <the browser's value>}`. The handler reads `methodArn`,
   `headers.Authorization`, `httpMethod`, `resource`, `pathParameters` (`authorization/handler.py`).
3. Allowed means all of: no `FunctionError`; `policyDocument.Statement` is one statement with `Effect: "Allow"` and
   `Action: "execute-api:Invoke"`, whose `Resource` (a string or a list; `*` and `?` are wildcards) covers the
   `methodArn` the authorizer was asked about, and which carries no `Condition` and no `NotResource`; `principalId`
   is a non-empty string. (The entry's side is `entry.md` §14.1 step 3; the stock authorizer
   returns `<api>/<stage>/*`, which covers every method.) Otherwise answer 403
   `{"Message":"User is not authorized to access this resource with an explicit deny"}` (the stock gateway response)
   — 401 when there is no `Authorization` header at all, 500 when the invocation itself failed. Never call the API.
   Two further refusals before the API is called:
   - the browser's `Authorization` value is longer than 8192 bytes → **431**
     `{"message":"Request header too large"}`; the authorizer is not invoked;
   - the authorizer's `context` has a value that is not a string (today every value is one) → **403**
     `{"message":"Forbidden"}` and an error log. The entry does not stringify: API Gateway's own conversion rules
     are not something to re-create by guessing, and the wrapper refuses a non-string value anyway.
4. Do not cache authorizer results across requests (stock: `resultTtlInSeconds: 0`; the handlers rely on per-request
   `canViewSource` / `canViewOntology`).
5. Build the envelope from that response and the route of step 1 and send the request as §3.1 says.

### 3.1 What the entry forwards to the API — the one rule

This replaces "`Authorization` and the other end-to-end headers pass through" in `entry.md` §2 for `/api/`.

| Part | Rule |
|---|---|
| Method | as received |
| Path and query string | the raw path after `/api`, byte for byte, appended to the invoke URL. The query string is forwarded with one change and is part of the SigV4 canonical request: a space is sent as `%20` (a `+` the client wrote for a space included) and a literal plus as `%2B`, and what is signed is the canonical query, each name and value decoded once, encoded once, sorted (`entry.md` §14.1). Path parameters in the envelope are the raw segments (§4.2) |
| Body | the bytes as received (the entry's 10 MiB cap stays); its SHA-256 is the signed payload hash |
| `Authorization` | **never forwarded as `Authorization`**: that header is the entry's SigV4 value. The browser's value travels only in `X-Coa-User-Authorization` |
| `X-Coa-Authorizer-Context`, `X-Coa-User-Authorization` | set by the entry; a client-supplied copy (any case, underscore spelling included) is dropped |
| `Content-Type` | forwarded as received (`api_proxy_handler._forward` reads it; a JSON body without it is still JSON to the handlers) |
| `Accept` | forwarded as received (without it a binary response would come back base64) |
| `User-Agent` | forwarded as received; **if the client sent none the entry sends `coa-entry`** — the API's web ACL blocks requests without one (§6.3) |
| `X-Forwarded-For` | written by the entry: the client address the entry saw, nothing from the client |
| Other end-to-end request headers | pass through as in `entry.md` §2, minus that section's never-forwarded list |
| `Host`, `Content-Length`, `X-Amz-*` | the entry's own (signing) |
| Signed headers | at least `host`, `x-amz-date`, `x-amz-security-token`; SHOULD include the two `X-Coa-…` headers |

The response (status, headers, body) goes back as `entry.md` §2 says. The entry does not retry a request it has
sent: API Gateway answers 500 for a throttled Lambda, and a retried non-idempotent call could run twice.

## 4. The wrapper

Module `coa_common.api_auth_wrapper` (`libs/common/src/coa_common/api_auth_wrapper.py`), Lambda handler string
`coa_common.api_auth_wrapper.handler`. It loads the stock handler named by an environment variable and calls it
with the restored event and the untouched Lambda context; the handler's return value is passed through unchanged.

The stock handler's module is imported during the Lambda init phase, as in a stock deployment (an error it raises
on import is an init error, as in stock). At invocation the checks run first: a refused request never reaches the
stock handler, and is refused with 403 even when the target handler variable is wrong.

### 4.1 Environment variables

| Variable | Values | Meaning |
|---|---|---|
| `COA_API_AUTH_MODE` | `entry-iam`, `off` | `entry-iam`: enforce §4.2. `off`: call the target handler with the event untouched. **Unset, empty or any other value: every invocation is refused with 500** — a Lambda whose handler is the wrapper must say which mode it is in |
| `COA_API_AUTH_TARGET_HANDLER` | `package.module.function` | the stock handler, in the Lambda handler-string form (table in §6). Missing or not importable → 500 |
| `COA_API_AUTH_ENTRY_ROLE_ARN` | `arn:<p>:iam::<ACCOUNT_ID>:role/[path/]<name>` | the entry task role. Required in `entry-iam` mode |
| `COA_API_AUTH_ENTRY_ROLE_ID` | `AROA…` (the role's unique id, `Fn::GetAtt Role.RoleId`) | optional second check: when set, `requestContext.identity.caller` must be `<this id>:<session>` |
| `COA_API_AUTH_DIRECT_INVOKE` | `deny` (default), `allow` | what to do with an event that did not come through API Gateway (§4.3) |

No region or partition is read to choose a behaviour: the partition and account of the allowed caller come
from `COA_API_AUTH_ENTRY_ROLE_ARN`.

### 4.2 Checks in `entry-iam` mode, in this order

**How the wrapper tells the two kinds of event apart.** An event *came through API Gateway* when
`event.requestContext` is an object that has the key `identity` **or** the key `apiId` — the key's presence
decides, whatever its value (null included). Every other event is a *direct invocation* (§4.3). Nothing else is
consulted: not the body, the headers, the query string, the path or path parameters, the stage variables, nor any
other top-level key, and not the environment of the request.

Why a request through API Gateway cannot pass for a direct one: with a Lambda proxy integration API Gateway builds
`requestContext` itself and always writes both keys. What a
caller of the API controls reaches the Lambda only as *values* of `body`, `headers`, `multiValueHeaders`,
`queryStringParameters`, `multiValueQueryStringParameters`, `path`, `pathParameters`, and as a few echoed values
inside `requestContext` (`identity.userAgent`, `domainName`, `path`); it cannot add or remove a key of
`requestContext`. `test_api_auth_wrapper.py` puts a look-alike of a direct event into each of those fields (and
into stage variables and top-level keys), from a caller that is not the entry and with direct invocation allowed,
and requires a 403 each time. The tests prove the wrapper reads only the two keys; that API Gateway always writes
them is the proxy event format, observed in Ningxia — it holds only while every Lambda-backed method stays a
**proxy** integration (a custom integration with a mapping template could build any event; the stacks must not add one).

For such an event:

1. `requestContext.authorizer` must be absent (under `AWS_IAM` it is; a present one means the method is not
   configured as this contract assumes).
2. `requestContext.identity.userArn` must be `arn:<p>:sts::<ACCOUNT_ID>:assumed-role/<name>/<session>` with the
   partition, account and role name of `COA_API_AUTH_ENTRY_ROLE_ARN` (the IAM path is not part of the STS form)
   and a non-empty session. The whole string is never compared: the session name changes per task. With
   `COA_API_AUTH_ENTRY_ROLE_ID` set, `identity.caller` must also start with `<id>:`. A null or missing `userArn`
   (a method left at `NONE`) is refused.
3. Both headers of §2 present exactly once, within their limits; the envelope decodes (§2.2).
4. `route` equals the event's `httpMethod`, `resource` and `pathParameters` (null counts as `{}`).

Nothing else in the event is evidence. In particular `x-amzn-vpce-id`, `x-amzn-vpc-id` and every other header are
caller-controlled and are not read for any decision.

Then the handler receives a copy of the event in which:

- `requestContext.authorizer` = the envelope's `context` plus `principalId` (and `integrationLatency` if sent) —
  the shape API Gateway gives a handler behind the stock Lambda authorizer;
- `headers.Authorization` and `multiValueHeaders.Authorization` carry the value of `X-Coa-User-Authorization`
  (any other spelling of `authorization` is removed);
- `X-Coa-Authorizer-Context`, `X-Coa-User-Authorization` and `x-amz-security-token` are removed from `headers`
  and `multiValueHeaders` (the stock event has none of them, and the last is the entry's session token).

**Logging.** The wrapper logs one line per refusal: a reason code, the Lambda request id, the event's
`httpMethod` and `resource`, and for a caller mismatch the role name it saw. It never logs
`X-Coa-Authorizer-Context`, `X-Coa-User-Authorization`, `x-amz-security-token`, any other header, the decoded
envelope or the event — neither name nor value. `test_neither_header_value_is_logged_on_any_path` and
`test_nothing_secret_is_logged` capture log records, stdout and stderr on the allowed path and on each kind of
refusal and search them for the values.

**Percent-escapes in path parameters.** `route.pathParameters` is compared byte for byte with what API Gateway
delivers. The entry therefore takes each parameter value as the raw path segment it received: no decoding, no
re-encoding, no change of case in `%2F`/`%2f`, no dot-segment handling. An ontology IRI travels as one segment with
encoded slashes (`…/ontologies/http%3A%2F%2Fexample.org%2Fo/download`); `entry-contract.md` forwards encoded
slashes under `/api/` unchanged. If the entry and API Gateway differ in any way — one decodes, one splits the
segment at the slash and so matches another resource — the wrapper refuses the request (`route_mismatch`); tests
cover each such difference. What API Gateway itself does with `%2F` inside a path segment of a private REST API in
Ningxia has not been measured (§9).

### 4.3 Events that did not come through API Gateway

Three of the eight integration Lambdas are also invoked directly (`lambda:InvokeFunction`) by other COA components,
with hand-built events that have no `requestContext.identity` (§6). Such an event is passed to the handler
**untouched** when `COA_API_AUTH_DIRECT_INVOKE=allow`, and refused (403) otherwise.

This is not a weakening. A principal that may invoke the function directly writes the whole event, including any
`requestContext.identity` it likes, so no check on the event can constrain it; it is trusted through IAM exactly as
in stock (where it can equally write `requestContext.authorizer`). The wrapper's checks bind the API Gateway path
only, and `deny` on the five Lambdas without direct callers is a guard against wiring surprises, not a control.
What keeps direct invocation closed is the function's resource policy and the identity policies of the account —
unchanged from stock.

## 5. Error responses of the wrapper

All in the Lambda proxy shape, `Content-Type: application/json`, `Cache-Control: no-store`.

| Case | Status | Body | Log reason code |
|---|---|---|---|
| Came through API Gateway, no usable IAM identity | 403 | `{"message":"Forbidden"}` | `no_iam_identity` |
| Caller is not the entry role (name, account, partition or role id) | 403 | same | `caller_not_entry` |
| `requestContext.authorizer` already present | 403 | same | `unexpected_authorizer` |
| Context header missing, duplicated, too long or malformed | 403 | same | `context_missing`, `context_duplicated`, `context_too_large`, `context_malformed` |
| User-authorization header missing, duplicated or too long | 403 | same | `user_authorization_missing`, `user_authorization_duplicated`, `user_authorization_too_large` |
| `route` differs from the event | 403 | same | `route_mismatch` |
| Not from API Gateway and `COA_API_AUTH_DIRECT_INVOKE` is not `allow` | 403 | same | `direct_invoke_denied` |
| Mode unset/unknown, target handler unset/unloadable, entry role ARN unset/unparsable, direct-invoke value unknown | 500 | `{"message":"Internal server error"}` | `misconfigured` (with the variable's name) |
| An unexpected error inside the checks (a defect) | 500 | same | `api_auth_internal_error` with the exception's type only — never its message, which could quote the event. The stock handler is not called |

The body never says which check failed. Limits and behaviours that are not the wrapper's: a throttled
Lambda reaches the entry as 500, a Lambda error as 502, an integration over 29 s as 504, a header over the limit
as 413.

## 6. What the stacks wire

No new switch is needed: the wrapper and the download code only see the environment variables.

### 6.1 Per integration Lambda

Set `handler: "coa_common.api_auth_wrapper.handler"` and the environment of §4.1. All eight bundles contain
`coa_common` (`Paths.commonLib` is in `srcDirs`). The 501 stub (`{prefix}-{env}-api-not-implemented`, inline code, returns 501 for everything) is not wrapped.

| Function (`{prefix}-{env}-…`) | Stack file | `COA_API_AUTH_TARGET_HANDLER` | Also invoked directly by | `COA_API_AUTH_DIRECT_INVOKE` |
|---|---|---|---|---|
| `namespace-api` | `namespace-stack.ts` | `coa_control_plane.namespace.namespace_api_handler.handler` | — | `deny` |
| `roles-api` | `namespace-stack.ts` | `coa_control_plane.roles.namespace_roles_handler.handler` | — | `deny` |
| `platform-roles-api` | `namespace-stack.ts` | `coa_control_plane.roles.list_platform_roles_handler.handler` | — | `deny` |
| `grants-api` | `namespace-stack.ts` | `coa_control_plane.grants.grants_handler.handler` | — | `deny` |
| `sources-api` | `sources-stack.ts` | `coa_sources.api.sources_handler.handler` | deletion pipeline (`delete_sources`), ontology-engine task (column fetch), EventBridge Scheduler (`{"scheduledRescan": true, …}`) | `allow` |
| `metric-api` | `metric-service-stack.ts` | `coa_metrics.api.metric_api_handler.handler` | deletion pipeline (`delete_metrics`), MCP runtime (`list_metrics`) | `allow` |
| `ontology-api-proxy` | `ontology-stack.ts` | `coa_ontology.api_proxy_handler.handler` | data-layer Lambda (`DescribeSchema`), MCP runtime (`describe_schema`) | `allow` |
| `data-layer-api` | `data-layer-stack.ts` | `coa_data_layer.handler.handler` | — | `deny` |

Every one of them: `COA_API_AUTH_MODE=entry-iam`, `COA_API_AUTH_ENTRY_ROLE_ARN=<entry task role ARN>`, and, where it
can be resolved across the two deployment phases, `COA_API_AUTH_ENTRY_ROLE_ID`.

### 6.2 API and IAM

| Item | Value |
|---|---|
| Method authorization | `AWS_IAM` on every method; no Lambda authorizer attached (the wrapper refuses an event that carries `requestContext.authorizer`) |
| Integration type | every Lambda-backed method stays a Lambda **proxy** integration (`aws_proxy`), all 87. The wrapper's rule for "came through API Gateway" (§4.2) depends on it |
| Resource policy | Allow the entry role; Deny unless `aws:SourceVpce` is the endpoint; Deny unless `aws:PrincipalArn` is the entry role |
| Entry task role | `execute-api:Invoke` on the API (the resource policy's Allow suffices in the same account; an identity statement is harmless); **`lambda:InvokeFunction` on the authorizer function** (`{prefix}-{env}-authorizer`); the S3 statements of §7.5 |
| Authorizer Lambda | unchanged code and environment. It stays in the VPC; the entry reaches it through the `lambda` interface endpoint or NAT. API Gateway has no role to invoke it: no method carries a Lambda authorizer |
| `binaryMediaTypes` | none in stock; keep it that way. With a binary media type the request body reaches the Lambda base64-encoded and the usable size drops from about 6 MB to about 4.6 MB |
| Access-log format | the access log's `$context.authorizer.principalId` is empty under `AWS_IAM`; the user is in the entry's access log; `$context.identity.userArn` can be logged instead |

### 6.3 Web ACL and request bodies — unverified

Facts from the code (`infra/lib/stacks/services/api-stack.ts`, the `ApiWafResource` block, created when no
`webAclId` prop is passed): a REGIONAL web ACL with a custom query-string size rule, the managed rule group
`AWSManagedRulesCommonRuleSet` (vendor `AWS`, no override; `SizeRestrictions_QUERYSTRING` and the rules named by
the switch `api_waf_excluded_rules` are excluded), and a rate limit per caller address. The group's
`SizeRestrictions_BODY` rule therefore stays in force unless that switch names it: it blocks request bodies over
8 KB (8,192 bytes; AWS's page for the rule group). The group's other body rules (cross-site scripting, local file
inclusion and similar patterns in the body) are active as well.

Not verified: whether a deployment really blocks such bodies, and how the rule group behaves on a private API in
Ningxia (what is known is that a regional web ACL attaches and evaluates endpoint traffic).

#### Routes whose request body can exceed 8 KB in normal use

All "read from code, not measured": the bound is what the model or the handler allows, the last column is a
judgement of ordinary use, and no request was sent. `M` = `models/src/main/smithy/`. Sizes are of the JSON body in
UTF-8; Chinese text takes three bytes per character, so a bound in characters is up to three times that in bytes.
Uploads by presigned PUT go to S3 and do not pass the API. MCP and Playground traffic goes to the AgentCore
runtimes through the entry, not through this API, so long prompts and history are not subject to this ACL.

| Route | What makes the body large (code reference) | Bound | Over 8 KB in normal use? |
|---|---|---|---|
| `POST …/proposals/update` | inline `ontologyTurtle`, `r2rmlTurtle` (`ontology-engine/…/proposals.py`, plain strings, no length check); also grounding overrides, up to 1000 choices of up to 1024 + 2048 characters (`proposals.py`) | none in code | **yes, routinely**: an edited ontology or mapping is tens of KB to MB. The web app can use `…/upload-url` + presigned PUT instead; whether it always does for small edits was not checked |
| `POST …/import-osi` (inline `content`) | the OSI YAML inline (`M/metric-service.smithy`, `metric-service/…/import_osi.py`) | 5 242 880 characters | **yes** for any real file; `import-osi/upload-url` + `s3Key` is the alternative |
| `POST …/metrics`, `PUT …/metrics/{name}` | description 10 000, AI-context instructions 10 000, up to 1000 synonyms × 2048, 1000 examples × 4096, 1000 concept IRIs × 2048, SQL per dialect (`metric-service/…/contract.py`, `M/metric-service.smithy`) | megabytes in theory | **sometimes**: a metric with a long SQL expression, a few examples and a Chinese description passes 8 KB |
| `PATCH …/tables/{tableId}/metadata`, `PATCH …/columns/{columnName}/metadata`, `PUT …/sources/{sourceId}/metadata` | `MetadataOverrides`: description up to 65 536, up to 1000 terms × 1024 for each of synonyms, glossary terms, tags (`M/unified-sources.smithy`) | megabytes in theory | **sometimes**: a pasted data-dictionary description; ordinary edits are small |
| `PATCH …/tables/{tableId}/keys` | up to 1000 foreign keys, primary key of up to 2000 column names (`M/unified-sources.smithy`); no count check in the handler | hundreds of KB | **sometimes**: a wide fact table with some tens of foreign keys |
| `POST …/proposals/{proposalId}/compile-constraints` | `constraint_config` capped once serialized, `custom_turtle` a plain string without a check (`proposals.py`) | 64 KB + unbounded | **yes** for a wide schema: the config has an entry per constrained column |
| `POST …/proposals/{proposalId}/validate` | `shacl_shapes_turtle`, `competency_questions`, no length checks (`proposals.py`) | none in code | **sometimes**: custom SHACL shapes |
| `POST …/grants`, `POST /grants` | table allow-list, column deny-list, allowed metrics: up to 1000 entries each (`M/grant.smithy`) | hundreds of KB | **sometimes**: a grant restricted to a long table list |
| `POST …/sources/upload-urls` | up to 100 file descriptors, each a name of up to 1024 and a content type of up to 256 characters (`M/unified-sources.smithy`) | about 130 KB | **sometimes**: a folder of some dozens of documents in one call |
| `POST …/bulk-delete-metrics` | up to 2000 names (`contract.py`) | about 500 KB | **sometimes**: deleting a few hundred metrics by name |
| `POST …/proposals/reject` | list of proposal ids, no count bound in code | none | rarely |
| `POST …/query`, `/translate`, `/kb/search` | the question, up to 4000 characters (`M/serve.smithy`), plus bounded options | about 12 KB if all Chinese | rarely: only a question near the limit written in Chinese |
| `POST …/sources`, `POST /namespaces`, `PUT /namespaces/{namespaceId}`, reviews, schedules, the remaining `POST`s | bounded fields of at most a few KB | under 8 KB | no |

If the rule blocks them, the options are to exclude `SizeRestrictions_BODY` (set it to count) and keep API
Gateway's own 10 MB limit, or to scope the exclusion to these paths as the stock code does for query strings.
A check on a real deployment should send one body of about 100 KB on the first two routes.

#### What the entry adds, and whether it counts

The entry adds two request **headers**, `X-Coa-Authorizer-Context` and `X-Coa-User-Authorization` (up to 8192
bytes each), and no body. From the rule group's definition (AWS WAF Developer Guide, "Baseline rule groups", Core
rule set, read): the size rules are one per request component — `SizeRestrictions_BODY` "request
bodies that are over 8 KB (8,192 bytes)", `SizeRestrictions_QUERYSTRING` "URI query strings that are over 2,048
bytes", `SizeRestrictions_Cookie_HEADER` "cookie headers that are over 10,240 bytes", `SizeRestrictions_URIPATH`
"URI paths that are over 1,024 bytes". There is no size rule for other headers, and the body rule inspects the
body only. So the two headers do not count toward the 8 KB body rule and no rule of this group limits their size.
Confirmed from the definition; not measured.

Three other rules of the same definition that the China deployment should know about (read, not measured):

- `SizeRestrictions_URIPATH`, 1024 bytes: an ontology IRI travels percent-encoded in the path, where every `:`,
  `/` and `#` costs three bytes; a long IRI can pass 1024 bytes. Same in stock.
- `GenericRFI_BODY` and `GenericRFI_QUERYARGUMENTS` look for URLs "that contain IPv4 addresses". In China the
  entry's own origin is `https://<IP>:8443`, so a body or query value that carries that origin (a redirect or
  callback address, a source URL pointing at an IP) may match. Whether any API request does carry it was not
  checked.
- The body rules other than the size rule inspect only the first 16 KB of the body for API Gateway (the default
  inspection limit) and continue past it.

Three more facts about this web ACL:

- `SizeRestrictions_BODY` blocks "request bodies that are over 8 KB (8,192 bytes)" (AWS's page for
  `AWSManagedRulesCommonRuleSet`). This is **inherited stock behaviour**: a stock deployment
  already refuses API bodies above 8 KB unless `api_web_acl_id` supplies another ACL.
- `RateLimitPerIp` aggregates on the forwarded address (`aggregateKeyType: "FORWARDED_IP"` on `X-Forwarded-For`,
  2000 per 5 minutes). Behind the entry every request arrives from the entry's address, so a rule keyed on the
  source address would give all users one budget. The entry writes the caller's address into `X-Forwarded-For`
  and drops a client's copy; a request whose header is not an address is treated as over the limit.
- `NoUserAgent_HEADER` (same rule group) blocks a request without `User-Agent`. The entry therefore always sends one
  (§3.1).

### 6.4 Downloads

| Component | Environment | IAM |
|---|---|---|
| ontology-engine task (catalog, validation) | `COA_DOWNLOAD_DELIVERY=entry-ticket` | has `grantReadWrite` on the artifacts bucket already; nothing to add |
| `metric-api` Lambda | `COA_DOWNLOAD_DELIVERY=entry-ticket` | has `s3:PutObject` on `<osi-bucket>/*` already; nothing to add |
| Both buckets | lifecycle rule on prefix `download-tickets/`: expire current versions after 1 day; on the versioned artifacts bucket also expire non-current versions after 1 day **and remove expired object delete markers** (otherwise every expired record and claim leaves a delete marker behind) | — |
| Both buckets | nobody except the two minters and the entry role may hold `s3:PutObject` under `download-tickets/` | — |
| Entry | bucket names per §7.4 | §7.5 |

## 7. Downloads by one-time ticket

### 7.1 Which responses change

With `COA_DOWNLOAD_DELIVERY=entry-ticket` the field that carries a presigned GET URL in stock carries a
**download reference** instead: the string `/files/<ticket>`, a path on the entry's origin. Field names, the other
fields and the expiry fields do not change. `COA_DOWNLOAD_DELIVERY` unset or `presigned` is stock; any other value
raises at the call (the request fails with 500 rather than returning a URL of the wrong kind).

| API operation | Field | Minted in | Ticket lifetime |
|---|---|---|---|
| `GET /namespaces/{namespaceId}/proposals/{proposalId}` | `ontology_url`, `r2rml_url` | `dynamo_store.presign_proposal_artifact` | 3600 s |
| same | `matches_url` | `dynamo_store.presign_proposal_matches` | 3600 s |
| same | `constraints_url` | `dynamo_store.presign_proposal_constraints` | 3600 s |
| `GET /namespaces/{namespaceId}/ontologies/{ontologyId}/download` | `downloadUrl` (`expiresInSeconds` unchanged) | `dynamo_store.write_and_presign_ontology_download` | 3600 s |
| `GET /namespaces/{namespaceId}/export-osi?format=s3` | `downloadUrl` (`expiresIn` unchanged) | `export_osi._write_to_s3` | 900 s |

The lifetime is the `ExpiresIn` of the presigned URL the ticket replaces, so the expiry fields stay true. Uploads
(presigned PUT) are unchanged.

One server-side reader of a download URL exists in the same service: the validation router fetches the ontology
through `GET …/download` and then the URL. In `entry-ticket` mode it reads the object it was just told about
straight from S3 instead (`validation/routers/validate.py`); it does not go through the entry.

### 7.2 Ticket and record

```text
ticket     = store "." secret
store      = "ontology" | "metric"                  which bucket; the entry maps it, the client cannot name a bucket
secret     = 43 characters of base64url             32 random bytes (secrets.token_urlsafe(32))
reference  = "/files/" ticket
```

Minting writes one object to the **same bucket as the file**:

```text
key   download-tickets/<sha256 hex of the secret>.json            (the secret itself is never stored)
body  {"v": 1, "store": "ontology", "key": "proposals/<ns>/<proposal>/latest/ontology.ttl",
       "exp": 1795000000, "sub": null,
       "authz": {"httpMethod": "GET", "resource": "/namespaces/{namespaceId}/proposals/{proposalId}",
                 "pathParameters": {"namespaceId": "<ns>", "proposalId": "<proposal>"}}}
```

| Member | Meaning |
|---|---|
| `key` | the object to serve; its shape depends on the operation (table below) |
| `exp` | Unix seconds; the ticket is dead at `now >= exp`. At most 3600 s after minting |
| `authz` | the API operation whose response carried the reference, in the form the authorizer takes (§3 step 2): one of the three operations below. Every path parameter is one percent-encoded segment, as API Gateway would deliver it (`urllib.parse.quote(value, safe="")`) |
| `sub` | the OIDC subject the ticket was minted for, or null. Set by `metric-api` when the request came through the API (it has the authorizer context). Null from the ontology engine: that service sits behind the proxy Lambda and never sees the caller. Also null when `metric-api` is invoked directly (the MCP runtime), where there is no authorizer `sub`; such a caller cannot reach `/files/` with a user token of its own anyway |

#### When a record is a ticket

The redeemer honours a record only if **all** of the following hold; otherwise the answer is 404, the authorizer is
not asked and nothing is claimed. The minter applies the same rule before writing (`_valid_target` in
`coa_common/download_tickets.py`), so the rule constrains whoever can write under the prefix, not only the two
minters. The entry re-implements it; `libs/common/tests/data/api_auth_vectors.json` has valid and invalid records
with the expected outcome (§7.6).

1. The object is at most 16 384 bytes, UTF-8, and parses as a JSON object.
2. Its members are exactly `v`, `store`, `key`, `exp`, `sub`, `authz` — none missing, none extra.
3. `v` is the integer 1 (not `true`, not `"1"`). `store` is a string equal to the ticket's store.
4. `exp` is an integer (not a boolean, not a string) and at most `now + 3600 + 300`: a ticket never lives longer
   than 3600 s, and 300 s is the tolerated clock difference between minter and entry.
5. `sub` is null or a non-empty string.
6. `authz` is an object with exactly `httpMethod`, `resource`, `pathParameters`; `pathParameters` is an object whose
   values are all strings.
7. `key` is a string without control characters (U+0000–U+001F, U+007F) and without an empty, `.` or `..` segment
   when split at `/`.
8. `(store, authz.httpMethod, authz.resource)` is one of the rows below, `key` matches that row's pattern in full,
   and `authz.pathParameters` has **exactly** the row's parameters with the values the key dictates:

| `store` | `httpMethod` `resource` | `key` (each `<…>` is one or more characters other than `/`) | `pathParameters` must equal |
|---|---|---|---|
| `ontology` | `GET` `/namespaces/{namespaceId}/proposals/{proposalId}` | `proposals/<ns>/<proposal>/<v1>/<file>` or `proposals/<ns>/<proposal>/<v1>/<v2>/<file>`, `<file>` ending in `.ttl` or `.json` | `namespaceId` = quote(`<ns>`), `proposalId` = quote(`<proposal>`) |
| `ontology` | `GET` `/namespaces/{namespaceId}/ontologies/{ontologyId}/download` | `downloads/<ns>/<id>.ttl` | `namespaceId` = quote(`<ns>`), `ontologyId` = `<id>` as it stands (the key already holds the percent-encoded IRI) |
| `metric` | `GET` `/namespaces/{namespaceId}/export-osi` | `<ns>/exports/<export>/metrics.osi.yaml` | `namespaceId` = quote(`<ns>`) |

   `quote(x)` is the percent-encoding of `x` as one path segment (unreserved characters `A–Z a–z 0–9 - . _ ~` stay,
   everything else, `/` included, becomes `%XX` with upper-case hex).

Why rule 8 is this tight: the authorizer permits some operations without regard to the namespace: `GET
/system-health`, `/namespaces` and `/roles` (`list`) to every principal that holds a role anywhere, and `GET
/principals/me/grants` (`viewOwnGrants`) to every signed-in user. A record that could name any operation, or pair an
allowed operation with another namespace's object, would let any such user redeem it. With the list, a record can only say
"whoever may read this proposal / download this ontology / export this namespace's metrics may fetch this object of
that same proposal / ontology / namespace". Still true: nobody but the two minters and the entry may hold
`s3:PutObject` under `download-tickets/`.

What the two objects contain: the record is exactly the six members above; the claim marker is
`{"usedAt": <unix seconds>}`. Neither holds a credential, a bearer token, a presigned URL or the ticket's secret
(the object key is the secret's SHA-256), so reading or listing the prefix yields nothing that can be redeemed.
`sub` is an opaque OIDC subject, not an e-mail address.

**What a leaked ticket is worth.** A ticket is single-use and lives as long as the presigned URL it replaces:
3600 s for the four ontology-store sites, 900 s for the OSI export (never more than 3600 s; the redeemer refuses a
record that says otherwise). Ontology tickets carry no `sub`. Someone else who obtains one
must still be signed in and pass the authorizer for the operation that returned it, so the ticket gives another
signed-in user nothing beyond what that user is already authorized for: a user allowed to read that proposal or
download that ontology could have asked the API for the same file; a user not allowed is refused with 403 and the
ticket stays intact for its owner. What a leak can do is spend the ticket first — the owner's download then gets
410 and the web app asks the API again. A stock presigned URL, by comparison, can be used by anyone, signed in or
not, any number of times for its lifetime.

Who mints: the code that presigns in stock, with the S3 client and permissions it already has
(`coa_common.download_tickets.mint_download_ticket`). No secret is shared between the minters and the entry; what a
minter may do is bounded by its `s3:PutObject` on the bucket, which it has in stock.

### 7.3 Redemption (entry route `GET /files/<ticket>`)

The request must carry the user's `Authorization: Bearer …` (the web app fetches download URLs with `fetch`, so it
adds the header when the URL starts with `/files/`). `/files/<ticket>` is in the routing table of
`entry-contract.md`.

Before the steps:

| Request | Answer |
|---|---|
| Method other than `GET` — `HEAD` and `OPTIONS` included | **405** with `Allow: GET`; nothing is read, asked or claimed. A `HEAD` must never spend a ticket |
| No `Authorization` header, or one that is not `Bearer <non-empty>` | **401** `{"message":"Unauthorized"}`; nothing is read or claimed |
| `Authorization` value longer than 8192 bytes | **431** `{"message":"Request header too large"}` |
| A query string, or anything after the ticket in the path | **404** |
| `Range` (or `If-Range`) header | ignored: the answer is `200` with the whole object, never `206`. Resuming is not supported |
| Self-test failed or not yet run (below) | **503** `{"message":"Downloads are not available"}` |

**Start-up self-test (the entry, once per store before it serves `/files/`, repeated when a bucket name changes).**
`PutObject download-tickets/self-test-<random>.used` with `If-None-Match: *` must succeed, and the same request
again must fail with 412 (or 409). If the second write succeeds, or either answer is anything else, the store does
not enforce the condition single use rests on: the entry logs an error, answers 503 on `/files/` for that store and
retries the self-test periodically. Without this nothing at run time would notice a store that ignores the
condition. The two-request test object falls under the lifecycle rule.

Steps, in this order (reference implementation: `coa_common.download_tickets.redeem_download_ticket`):

1. Syntax of the ticket (§7.2) and a known store, else **404**.
2. `GetObject` the record (read at most 16 385 bytes); absent, or not a ticket by the eight rules of §7.2 "When a
   record is a ticket" → **404**.
3. `now >= exp` → **410**.
4. Authorize the user for `authz` exactly as for an `/api/` request (§3 steps 2–3) with the bearer token of this
   request. The authorizer event is built from the record alone: `httpMethod`, `resource` and `pathParameters` are
   the record's `authz` members unchanged; `path` is `resource` with each `{name}` replaced by
   `pathParameters[name]` as it stands (the values are already percent-encoded; no further encoding);
   `methodArn` is `arn:<p>:execute-api:<region>:<ACCOUNT_ID>:<api-id>/<stage>/<httpMethod><path>`;
   `queryStringParameters` is null; `headers` is `{"Authorization": <this request's value>}`. (The authorizer reads
   `methodArn` only to echo it into the policy; `path` is not read.) No route matching is needed: rule 8 of §7.2
   has already limited `resource` to three templates. Not allowed → **403**. This is the re-check: a user who has lost access to the namespace, or never had
   it, cannot redeem, whoever the ticket was minted for.
5. `sub` not null and different from the `sub` in the authorizer's context → **403**.
6. Claim: `PutObject download-tickets/<sha256>.used` with `If-None-Match: *`. `412 PreconditionFailed` (or
   `409 ConditionalRequestConflict`) → **410**: the ticket has been used. The conditional write is what makes use
   single and atomic, also across entry tasks and restarts. Evidence: S3 in Ningxia honours `If-None-Match: *` on a
   **presigned** PUT from a browser origin (200 for a new key, 412 for an existing one). The claim here
   is a header-signed SDK `PutObject` from the entry's role, against a versioned bucket for the ontology store;
   that form has not been tried against S3 and is a check for a real deployment (§9). moto honours it on both kinds of bucket.
7. `GetObject` the file with header-signed SigV4 and stream it with **exactly** these headers
   (`coa_common.download_tickets.download_response_headers` is the reference; nothing else stored on the object is
   passed through, in particular not its `Content-Disposition`):

   | Header | Value |
   |---|---|
   | `Content-Type` | the object's stored type with parameters dropped and lower-cased, **if** it is `text/turtle`, `application/json` or `application/x-yaml`; otherwise `application/octet-stream` |
   | `Content-Disposition` | `attachment` — always |
   | `X-Content-Type-Options` | `nosniff` |
   | `Content-Security-Policy` | `sandbox; default-src 'none'` |
   | `Cache-Control` | `no-store` |
   | `Content-Length` | the object's size |

   Why: the file is served from the entry's own origin, the one that holds every user's token. Proposal artifacts
   are uploaded by the browser with a presigned PUT whose `Content-Type` is deliberately unsigned, so a namespace
   editor chooses the stored type. In stock that object comes from S3's origin; here a stored `text/html` passed
   through would be a document of the entry's origin. The web app must treat the response as data (text or JSON to
   parse, or a blob to save) and must not open it in a frame, a window or a blob URL it navigates to.

The claim comes after authorization so that a stolen ticket cannot be burnt by someone who may not use it. It comes
before the read, so a download that breaks half-way has spent the ticket: the client asks the API again for a new
reference. A ticket not redeemed simply expires.

If the object is missing at step 7 (`NoSuchKey` after a successful claim — the file was deleted or replaced between
minting and redemption): **404** `{"message":"Not found"}` and an error log; the ticket stays spent. Any other S3
error at step 2, 6 or 7 is **502**, never 404 or 410: a permission problem is not a bad ticket.

Body of a refusal in steps 1–7: `{"message": "<Not found | Download link expired or already used | Forbidden>"}`
(404 / 410 / 403); the 401, 405, 431, 502 and 503 answers are as given above. No refusal says which check failed.

### 7.4 What the entry needs to know

Bucket names per store, read at run time like the other back-end addresses (the buckets belong to phase 2):

| SSM parameter | Value |
|---|---|
| `/{prefix}/{env}/entry/download-bucket-ontology` | the ontology artifacts bucket name |
| `/{prefix}/{env}/entry/download-bucket-metric` | the metric OSI bucket name |
| `/{prefix}/{env}/entry/authorizer-function-arn` | the authorizer Lambda (also needed for §3) |

A missing parameter makes `/files/<store>.…` (or `/api/`) answer 503, as the existing parameters do.

### 7.5 IAM of the redeemer (entry task role)

| Statement | Resource |
|---|---|
| `s3:GetObject` | `<artifacts-bucket>/proposals/*`, `<artifacts-bucket>/downloads/*`, `<osi-bucket>/*/exports/*`, and `download-tickets/*` in both |
| `s3:PutObject` | `download-tickets/*` in both buckets |
| `s3:ListBucket` with `s3:prefix` like `download-tickets/*` | both buckets — without it a missing record is `403 AccessDenied` instead of `404 NoSuchKey`, and the entry cannot tell a bad ticket from a permission error |
| `lambda:InvokeFunction` | the authorizer function |

Both buckets use S3-managed encryption; no KMS statement is needed.

### 7.6 Test vectors

`libs/common/tests/data/api_auth_vectors.json`, consumed by `libs/common/tests/unit/test_api_auth_vectors.py` and
by the entry's tests (`entry/tests/test_shared_vectors.py`; the file says how to run each case):

- `context_header`: 4 valid values with their envelopes (three the encoder must reproduce byte for byte, one
  compressed) and 39 invalid ones;
- `ticket_records`: 84 cases — records with the expected status (200 / 403 / 404 / 410), the object key to serve,
  whether the authorizer is asked, and for the valid ones the authorizer request of step 4;
- `download_response_headers`: stored type → served type, and the fixed headers.

## 9. Checks on a real deployment (nothing here was run against AWS)

| # | Check | Expected | If not |
|---|---|---|---|
| 1 | Header-signed `PutObject` with `If-None-Match: *` from the entry role: new key, then the same key again; on the versioned artifacts bucket and on the OSI bucket | 200, then 412 `PreconditionFailed` | single use is not enforced: stop serving `/files/` and report |
| 2 | One `/api/` request whose path parameter holds `%2F` (an ontology IRI) | handler reached; `pathParameters` still percent-encoded | 403 `route_mismatch` in the Lambda's log means the entry and API Gateway disagree on the encoding or on the matched resource: fix the entry's matching, not the wrapper |
| 3 | The event of a real request: `requestContext` has `identity` and `apiId`; `identity.userArn` is the entry task role in STS form; `identity.caller` starts with the role id | as described in §4.2 | adjust the role variables; the wrapper refuses meanwhile |
| 4 | A header sent with both limits at 8192 bytes plus a normal session token | 200 | 413 from the front end: lower the two limits together in the entry and the wrapper |
| 5 | A request from a second role with `execute-api:Invoke` | 403 from the resource policy; with the Deny removed in a test stage, 403 from the wrapper (`caller_not_entry`) | — |
| 6 | Lifecycle rule on `download-tickets/` present on both buckets; a redeemed ticket's two objects gone after a day | — | records accumulate |
| 7 | Two **simultaneous** claims of one ticket (two entry requests released together, both buckets) | exactly one 200; the other 410 | single use is not atomic under concurrency: stop serving `/files/` and report |
| 8 | The entry's start-up self-test (§7.3) passes on both buckets; with the condition stripped in a test, `/files/` answers 503 | — | — |
| 9 | A proposal artifact uploaded with `Content-Type: text/html`, then fetched through `/files/` | `application/octet-stream`, `Content-Disposition: attachment`, the sandbox policy | — |
| 10 | Fifty requests from two browsers at once | neither is rate-limited by the other's traffic (the rate rule keys on the forwarded address) | fix the web ACL (§6.3) |

## 10. Known limits

- Each `GET …/proposals/{proposalId}` mints up to four tickets (four small `PutObject`s); the web app polls that
  operation. The lifecycle rule of §6.4 keeps the prefix small.
- Non-browser API clients receive a reference, not a URL; to follow it they resolve it against the entry origin
  and send the bearer token.
- An ontology IRI in an `/api/` path is one segment with encoded slashes; see "Percent-escapes in path parameters"
  in §4.2 and check 2 in §9.
