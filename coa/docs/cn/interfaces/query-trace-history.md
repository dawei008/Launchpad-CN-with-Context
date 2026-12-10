# Interface: query trace history

Consumer: the web app (pages "Query history" and the trace detail), operators, and Launchpad (the caller
reference of §5.4).

Status: **implemented** (serve: `packages/context-manager/src/coa_serve/query_trace_store.py`,
`query_trace_actions.py`, `main.py`). The switch is temporary: §9.8 says when and how it goes.

All example data in this file is synthetic.

## 1. What it is

With the switch `query_trace_history` on, serve (the context manager runtime) stores one record per query that
reaches query resolution, on every entry path, and answers two read actions:

| Action | Purpose |
|---|---|
| `listQueryTraces` | One page of record summaries of one namespace, newest first, with filters |
| `getQueryTrace` | One record with its steps |

There is no new API Gateway route, no new role and no new Cedar action. Both actions are actions of serve's
`invoke`, like `getSessionHistory`.

## 2. How the web app learns the feature is on

`runtime-config.json` carries

```json
{ "queryTraceHistoryEnabled": true }
```

The key is written **only when the switch is on**; absent means off (the same convention as
`graphSourcesEnabled`). The type is `RuntimeConfig.queryTraceHistoryEnabled?: boolean` in
`libs/ts-shared/src/types.ts`, and `infra/lib/stacks/foundation/entry-files-stack.ts` writes the file.

A deployment that is off answers both actions with the `QueryTraceHistoryDisabled` error of §7.

**The console does not read this key.** The pages are in the Launchpad console
(`launchpad/frontend/src/coa`), whose host writes its own `runtime-config.json` without the key
(`launchpad/infra/ec2/data-pages.sh`). They show the page, its sidebar entry and the
Rationale panel's link unconditionally, and rely on the last sentence above for a deployment that is off
(the `disabled` error kind and its text). The key is written into the entry's own file while the
switch exists — the acceptance driver reads it there (`e2e-cn/lib/oidc.py`) — and goes with the switch (§9.8).

## 3. How to call

Exactly as `getSessionHistory` is called (`launchpad/frontend/src/coa/api-hooks/use-session-history.ts`):
`invokeAgentCore` from `@utils/invoke-agentcore` with `queryEndpoint = buildQueryEndpoint(runtimeContext)`,
`oidcConfig = runtimeContext.oidcConfig` and a `payload` object. The response is **one JSON object** (the first
SSE `data:` frame; `invokeAgentCore` already parses it). No streaming.

- Every response object has `requestId` (string, the id of this call) and `statusCode` (number).
- A failure is an object with a string `error` (§7). Test `typeof result.error === "string"`.
- `invokeAgentCore` returns `null` for a transport failure (network, timeout, non-2xx) and throws
  `AuthExpiredError` on 401, as for every other action.
- Identity comes from the user's token only. `profile` may be sent as `{}` (as the other hooks do); nothing in
  it is read as identity or as a role.
- Suggested `timeoutMs`: 30000 for both actions. `listQueryTraces` stops reading after about 10 s and returns a
  `nextToken` (§4.3), so it answers well inside that.

## 4. `listQueryTraces`

### 4.1 Request

```json
{
  "action": "listQueryTraces",
  "namespace": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
  "from": "2026-11-30T00:00:00.000Z",
  "to": "2026-11-30T23:59:59.999Z",
  "entry": "mcp-service",
  "answeredBy": "tier2-sql",
  "status": "ok",
  "questionContains": "退货率",
  "mine": false,
  "limit": 50,
  "nextToken": null,
  "profile": {}
}
```

| Field | Type | Required | Meaning |
|---|---|---|---|
| `action` | `"listQueryTraces"` | yes | |
| `namespace` | string | yes | The namespace **id** (the same value the Playground sends as `namespace`) |
| `from` | string, ISO 8601 with a zone (`Z` or an offset) | no | Oldest query start time to include, inclusive. Default: `to` minus the retention period |
| `to` | string, ISO 8601 with a zone | no | Newest query start time to include, inclusive. Default: now |
| `entry` | one of §8.1 | no | Entry path filter. Absent or `null`: all |
| `answeredBy` | one of §8.2 | no | Answering tier filter |
| `status` | one of §8.3 | no | Status filter |
| `questionContains` | string, 1–200 characters after trimming | no | Substring of the question, case-insensitive (a plain substring: no tokenizing, no ranking; works for Chinese) |
| `mine` | boolean | no | `true`: only the caller's own records. For a caller who may see the namespace (§6); anyone else gets an empty list whatever they send |
| `limit` | integer 1–100 | no | Page size. Default 50 |
| `nextToken` | string or `null` | no | The `nextToken` of the previous page. Must be sent with **the same `namespace`, `from`, `to` and filters** as the request that produced it |
| `scopeOnly` | boolean | no | `true`: answer only what this caller may see in the namespace, without reading any record (§4.4). Every other field but `namespace` is then ignored |

- A range older than the retention period is not an error; it is clamped (records that old do not exist).
- `from` later than `to` is a `ValidationError`. `from` equal to `to` is valid (a range of one millisecond).
- Records are filed by the UTC time the query started.

### 4.2 Response

```json
{
  "items": [
    {
      "requestId": "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11",
      "namespaceId": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
      "ts": "2026-11-30T09:02:11.418Z",
      "entry": "mcp-service",
      "principal": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
      "principalLabel": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
      "mode": "standard",
      "answeredBy": "tier2-sql",
      "status": "ok",
      "totalMs": 3412,
      "stepCount": 7,
      "truncated": false,
      "question": "上个月各地区的退货率是多少？"
    }
  ],
  "nextToken": "eyJkIjoiMjAyNjExMzAiLCJzIjoiMjAyNi0xMS0zMFQwOTowMjoxMS40MThaIzBiNmY2YzFlIn0",
  "scope": "namespace",
  "scanned": 412,
  "retentionDays": 30,
  "requestId": "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c33",
  "statusCode": 200
}
```

| Field | Type | Always present | Meaning |
|---|---|---|---|
| `items` | array of summaries | yes | Newest first. **May be empty while `nextToken` is not null** (see 4.3) |
| `nextToken` | string or `null` | yes | `null`: nothing more in the range. A string: call again with it to continue |
| `scope` | `"namespace"` or `"own"` | yes | What this caller may see in this namespace (§6). With `"own"` the list holds the caller's own records and nothing else (§4.3) |
| `scanned` | integer | yes | Records read from the store for this page (before filters). With `scope: "own"`: the caller's own records, in whichever namespace |
| `retentionDays` | integer 1–90 | yes | The deployment's retention period, for the time-range picker |
| `requestId`, `statusCode` | string, `200` | yes | |

A summary:

| Field | Type | Present | Meaning |
|---|---|---|---|
| `requestId` | string | always | Id of the query; send it as `traceRequestId` to `getQueryTrace` |
| `namespaceId` | string | always | |
| `ts` | string | always | UTC start time of the query, `YYYY-MM-DDTHH:MM:SS.mmmZ` |
| `entry` | §8.1 | always | |
| `mode` | §8.4 | always | |
| `answeredBy` | §8.2 | always | |
| `status` | §8.3 | always | |
| `totalMs` | integer | always | Total time of the query in milliseconds |
| `stepCount` | integer | always | Number of steps stored |
| `truncated` | boolean | always | The stored record was cut to fit the size limit (§9.3) |
| `question` | string | always | The question as asked |
| `errorType` | string | only when `status` is not `ok` | Error type name (§8.5). Never an error message |
| `partial` | `true` | only when true | Deep Reasoning answered from what it had when its time budget ended |
| `sessionId` | string | only for Playground queries (streamed), which all have a session (§12) | |
| `principal` | string | only with `scope: "namespace"` | The asker's subject id (`sub`) |
| `principalLabel` | string | only with `scope: "namespace"` | The asker's display name: the e-mail when the token carried one; for a service identity (`entry: "mcp-service"`) the name the deployment gave it (`mcp_service_identities[].name`, for example `launchpad`); otherwise the subject id. A Launchpad query made for a signed-in user carries that user (label: the e-mail); one made without a user carries the one service principal |
| `callerRef` | object | only when the query carried one | What the calling system said about its own side of the query (§5.4). Display only |

Summaries carry no answer text, no steps, no SQL and no SPARQL.

### 4.3 Paging and the bounded text search

- One request reads **at most 2,000 records** from the store and stops after about 10 seconds, whichever
  comes first, and returns as soon as it has `limit` matching items.
- So with a filter (above all `questionContains`) a page can come back with fewer than `limit` items, or
  none, and a non-null `nextToken`: the search is not finished. Show "continue searching" / load more.
  `nextToken: null` is the only signal that the range is exhausted.
- There is no total count.
- `nextToken` is opaque. It holds a position only: a UTC day and the sort key (start time and request id) of
  the last record read. It holds no namespace and no filter: the partition read is always built from the
  `namespace` of the request, and the caller's rights are evaluated again for every page, so a token is worth
  nothing without the right to see the namespace. A token that does not parse or lies outside the requested
  range is a `ValidationError` with `details[0].field = "nextToken"`.
- **A caller who may not see the whole namespace (`scope: "own"`) lists their own records**.
  They are read through the index `principal-index` (§9.1), whose partition is the subject a record is filed
  under: every record such a listing reads is the caller's own, and the ones of another namespace are
  filtered out. The filters and the time range apply as for anyone; `mine` changes nothing; a row carries no
  `principal` / `principalLabel`. Finding one person's records among everybody's would mean reading other
  people's records, and what such a read leaves in the answer (a resume position, a count) says something
  about them: that is why the list is read this way and no other, and why `scanned` and `nextToken` of such
  a listing are about the caller's own records only. The position in such a token is the sort key of the
  last of the caller's records read; a position that names somebody else's record is only an upper bound
  inside the caller's own records.
- Records past their expiry time are never returned, even if the store has not deleted them yet.

### 4.4 Asking only "what may I see here?"

The web app has no role information, so it asks serve whether to show the page for a namespace:

```json
{ "action": "listQueryTraces", "namespace": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c", "scopeOnly": true, "profile": {} }
```

```json
{ "scope": "namespace", "retentionDays": 30, "requestId": "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c37", "statusCode": 200 }
```

No record is read: the answer comes from the caller's rights alone. `scope` is `"namespace"` for a caller who
may see every record (§6) and `"own"` for any other caller admitted to the namespace; a caller who is not
admitted, and a service identity, get `AccessDeniedError` 403, and a deployment with the feature off
`QueryTraceHistoryDisabled` 404, exactly as for a list.

A normal list with `limit: 1` and `from` equal to `to` (now) is also valid and carries the same `scope`, with
`items: []`, `nextToken: null` and `scanned: 0`; it costs one query bounded to that millisecond (of today's
partition, or of the caller's own records for `scope: "own"`). A range that lies wholly in the future of the server's clock (a client clock more than five
minutes ahead) is answered the same way without any query.

## 5. `getQueryTrace`

### 5.1 Request

```json
{
  "action": "getQueryTrace",
  "namespace": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
  "traceRequestId": "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11",
  "profile": {}
}
```

| Field | Type | Required | Meaning |
|---|---|---|---|
| `namespace` | string | yes | Namespace id. A record of another namespace is never returned, whatever the id |
| `traceRequestId` | string, 1–128 of `A-Z a-z 0-9 . _ : -` | yes | The `requestId` of the query to open (from a list item, or from the query's own response / `done` event) |
| `ts` | string, `YYYY-MM-DDTHH:MM:SS.mmmZ` | no | The `ts` of the list row being opened. With it the record is opened by its key. **Send it from the list page** |

**More than one record can carry one request id**, because a caller may choose the `requestId` of a query.
Which record is returned:

- with `ts`: exactly the record that started at that time (the row that was clicked). No match is
  `QueryTraceNotFound`; a malformed value is a `ValidationError` with `details[0].field = "ts"`;
- without `ts`, for a viewer who may see only their own: the newest record of that id that is **theirs**, so a
  record somebody else filed later under the same id cannot hide it;
- without `ts`, for a viewer who may see the namespace: the newest, with `sameRequestIdCount` (§5.2).

At most the 100 newest records of one id are looked at; an older one is reached with its `ts`.

Two known limits of this:

- **A person's own record can be hidden from the Playground link** (which has no `ts`) by 100 or more newer
  records filed under the same request id in the namespace by someone admitted to it who knows the id. The
  record is still there, a manager can open it from the list, and nothing of it is disclosed.
- **Timing.** For a viewer who may see only their own, "no such id" and "that id exists, filed by someone
  else" get the same answer (`QueryTraceNotFound`) but not in the same time: the second reads the other
  records to see whether one is theirs. Someone admitted to the namespace who already has an id could tell
  that it exists there; they learn nothing else about it.

For a Playground query this is the `requestId` of its `done` (or `error`) event, which is the id the Playground
itself sent with the query (it sends a UUID; serve adopts and returns it), and `namespace` is the namespace the
Playground sent. The record is filed under exactly those two values, on the streaming and the non-streaming
path alike (pinned by tests).

Do **not** send it as `requestId`: serve reads a top-level `requestId` of any payload as the id of the call
itself (it would become the `requestId` of the response and of the call's log lines). Leave `requestId` out,
as the other hooks do.

### 5.2 Response

```json
{
  "trace": { "…": "the record, §5.3" },
  "withheld": ["steps.detail", "sql"],
  "requestId": "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c34",
  "statusCode": 200
}
```

| Field | Type | Meaning |
|---|---|---|
| `trace` | object | §5.3 |
| `withheld` | array of strings, always present, possibly empty | What exists in the stored record but this viewer may not see: any of `"steps.detail"`, `"steps.engineText"`, `"sql"`, `"sparql"`, `"interpretedQuestion"`, `"answerPreview"`. Use it for the "you do not have permission to see …" notice |
| `sameRequestIdCount` | integer, 2 or more | Present only for a viewer who may see the namespace, only without `ts`, and only when more than one record of the namespace carries this request id. The record returned is the newest; the others are opened with their `ts`. May count a record that has expired and is not yet deleted |

### 5.3 The record as returned

| Field | Type | Present | Meaning |
|---|---|---|---|
| `requestId`, `namespaceId`, `ts`, `entry`, `mode`, `answeredBy`, `status`, `totalMs`, `stepCount`, `truncated`, `question` | as in §4.2 | always | |
| `errorType`, `partial`, `sessionId`, `callerRef` | as in §4.2 | as in §4.2 | |
| `principal`, `principalLabel` | string | always in `getQueryTrace` (the viewer is the asker or may see the namespace) | |
| `originalStepCount` | integer | only when `truncated` and steps were dropped | Steps the query recorded before the cut |
| `interpretedQuestion` | string | when the question was a follow-up that was restated (§12.4) and the viewer may see it | The stand-alone question the tiers resolved, at most 1,000 characters. `question` is the question as asked |
| `answerPreview` | string | when the query produced an answer in words and the viewer may see it | First 1,000 characters of the answer, as the asker received it |
| `rowCount` | integer | when the answer was rows and the viewer may see the answer (the rule of `answerPreview`; named in `withheld` otherwise) | How many rows the asker received. The rows are never stored (§9.2): this is what a record, and a restored conversation (§12.5), can say about an answer of rows |
| `sql` | string | when a statement was generated and the viewer holds `viewSource` | Generated SQL |
| `sparql` | string | when one was generated and the viewer holds `viewOntology` | Generated SPARQL |
| `steps` | array of steps | always (possibly empty) | In the order recorded |
| `expiresAt` | string, ISO 8601 UTC | always | When the record expires |
| `schemaVersion` | integer | always | `1` |

A step — the existing trace step shape plus `atMs`:

| Field | Type | Present | Meaning |
|---|---|---|---|
| `step` | string | always | Step name: the names of `step_ids.py` / `step-labels.ts`, the Deep Reasoning names, a tool name, or `query.aborted` (§8.6) |
| `status` | string | always | As recorded by the step (`success`, `error`, `skipped`, `denied`, `allow`, `miss`, `failed`, `degraded`, `timeout`, `not_a_data_query`, …; not a closed set). `not_a_data_query` on `t2.sql.firewall` / `t2.vkg.firewall`: the generated statement read no table (or returned only its own text) and was not run. On `t2.sql.generate`: the SQL writer answered without writing a statement (a greeting, "what can you do"). On `t2.vkg.execute`: the compiled statement was allowed and reads no table, so it was not sent to the engine. In none of these places was a statement run. Where the statement read no table, or none was written, the question was judged not to be a data query: no other Tier-2 way over the same kind of backend is tried after it (so their steps are absent) and the query goes on to Tier 3. A statement that read a table and returned only its own text (`constant_projection`) leaves only the way that wrote it; the next way still tries. Either way the query itself goes on and ends as `ok` or `no_result`, never `denied` — a count of `denied` records does not include it (§8.3) |
| `durationMs` | integer | always | As the step recorded it. For most Deep Reasoning steps this is the time since the query started, not the step's own duration |
| `atMs` | integer | always | Milliseconds from the start of the query to the moment the step was recorded (its end). Draw a bar from `max(0, atMs - durationMs)` to `atMs`; for Deep Reasoning position by `atMs` only and do not add `durationMs` up |
| `detail` | string or object | when the step has one **and** the viewer holds both `viewSource` and `viewOntology` | As a live query returns it (each string at most 500 characters plus `...`) |
| `toolUsed` | string | when recorded | |
| `parallelGroup` | string | when recorded | |
| `wallMs` | integer | when recorded | |
| `graphSeedMode` | string | when recorded | |

**Absent, not empty.** A field the viewer may not see, or that the record does not have, is left out of the
object. No field is ever `null` or an empty placeholder, with two exceptions that are always present: `steps`
(an array) and `withheld` (an array). `nextToken` in the list response is `null` when there is no next page.

### 5.4 The caller reference (`callerRef`)

A system that calls COA on behalf of something of its own (Launchpad: an agent, in a session, at a turn) can
say so on the **query** it sends, and the record keeps it, so that a record here can be matched with that
system's own trace and the other way round. It is a top-level field of the query payload, next to `entryHint`:

```json
{ "query": "…", "namespace": "…", "entryHint": "mcp",
  "callerRef": { "agentId": "hr-assistant", "sessionId": "0f8f2c0e-6c1b-4a57-9f0e-2f1d3b4c5d6e", "turn": 3 } }
```

| Field | Type | Meaning |
|---|---|---|
| `agentId` | string, 1–128 of `A-Z a-z 0-9 . _ : -` | The caller's id of the agent that asked |
| `sessionId` | string, same pattern | The caller's id of the conversation. Not COA's `sessionId` (§4.2), which is a Playground session |
| `turn` | integer, 0 to 1,000,000; or a string, 1–64 of the same characters | Which turn of that conversation the query belongs to: its number, or the caller's opaque id of the turn when it numbers nothing (the Launchpad console). A reader must take either |

A service runtime of the MCP endpoint fills it from the `coa/caller-ref` key of the MCP request's `_meta`
(`mcp-service-identity.md` §3a); that key's `userSub` and `noUserReason` are not part of the reference and are
not stored.

Rules:

- **Self-reported, display only.** Serve stores it and returns it; it is never compared with a token, never
  filtered on, and takes part in no decision about who may ask or who may see a record. Whoever may send a
  query may send any value. A reader must treat it as a label, exactly like `entry: "mcp"`.
- **It never fails or changes a query.** Each field is kept only if it is exactly as in the table; anything
  else (another type, another character, an ARN, an AWS host name, a key id, a token) is dropped, field by
  field, without an error, and a reference with no field left is not stored. Unknown fields are dropped.
- It is returned as stored to everyone who may open the record or list the namespace (§6); it says nothing
  about anyone but the caller.
- No such field exists on the two read actions, and there is no filter by it.

How it travels: the `_meta` of an MCP request reaches the runtime container word for word, through the
gateway and through an interceptor. That is also why the reference stays a label: a key the caller itself
puts into `_meta` reaches the target unless the interceptor removes it, so nothing about the carrier vouches
for the value.

## 6. Who sees what

Decided per request, from the viewer's **current** roles (not the asker's, not the roles at the time of the
query).

| Viewer | `listQueryTraces` | `getQueryTrace` |
|---|---|---|
| Not admitted to the namespace (no `query` permission) | `AccessDeniedError` 403, as for a query | same |
| Platform admin; namespace owner or maintainer; any role that is permitted `manageNamespace` on the namespace | `scope: "namespace"`: every record of the namespace. `mine: true` narrows to their own | any record of the namespace |
| Anyone else admitted to the namespace | `scope: "own"`: **their own records**, read through `principal-index` and nothing else (§4.3) | only their own (the record whose `principal` is the caller); anything else is `QueryTraceNotFound` 404 (the same answer as for a record that does not exist) |
| A service identity (one of the deployment's `mcp_service_identities`: its subject id is a key of `QUERY_TRACE_SERVICE_LABELS`) that may not manage the namespace | `AccessDeniedError` 403 | same |
| A caller whose token gave no subject (cannot happen behind the entry) and who may not manage the namespace | `AccessDeniedError` 403 | same |

Who is a service identity is the deployment's configuration, not a role. A person who was granted
`mcp-service-reader` (or any other role) is a person: the third row applies to them. The configured principal is
a service identity whatever it is granted.

Launchpad queries have `entry` `mcp-service`. Each is made for a signed-in user and is filed under that
user, who therefore finds it among their own records (`mcp-service-identity.md` §3a).

What a viewer who may open a record sees of it:

| Part | Holds `viewSource` and `viewOntology` | Missing either |
|---|---|---|
| Summary fields, `question`, step `step` / `status` / `durationMs` / `atMs` / `toolUsed` / `parallelGroup` / `wallMs` / `graphSeedMode` | yes | yes |
| Step `detail` (table and metric names, document keys and chunk ids, model reasoning, firewall and ambiguity text) | yes | no — absent, `withheld` has `"steps.detail"` |
| In the detail of a failed execute step: `engineMessage` (what the engine said) and `statement` (§9.4) | yes, unless the viewer's own grant carries a `tableAllowlist` or a `columnDenylist`: then the two fields are absent, the rest of the detail stays, and `withheld` has `"steps.engineText"` | no (the whole detail is absent) |
| `sql` | yes | only with `viewSource`; else absent, `withheld` has `"sql"` |
| `sparql` | yes | only with `viewOntology`; else absent, `withheld` has `"sparql"` |
| `answerPreview` | yes | only if this viewer holds every schema right the **asker** held when the answer was produced (the answer was redacted for the asker's rights only, so it may name tables if the asker held `viewSource`, classes if `viewOntology`); otherwise absent, `withheld` has `"answerPreview"`. Example: the record of an asker who holds `viewOntology` only shows its answer to a viewer with `viewOntology` and not to one without |
| `interpretedQuestion` | yes | the rule of `answerPreview`: the model wrote it from the asker's earlier turns, answers included; otherwise absent, `withheld` has `"interpretedQuestion"` |

`withheld` names a part only when the stored record has it (no `"sql"` for a Tier 3 answer).

**The table and column restrictions of the viewer's own grant (`tableAllowlist`, `columnDenylist`) do not
filter the history. This is by design.** A record holds what its asker was given under the
asker's grant: the answer's first characters and the statement.

- Other people's records are read only by someone permitted `manageNamespace`: a platform admin, the
  namespace's owner or maintainer. With the seed policies those are exactly the principals permitted
  `grantPermissions` on the namespace. They decide every grant of the namespace, the one that carries a
  restriction on themselves included, so a restriction on their own grant is not a boundary the history
  could hold against them. A test pins this
  (`tests/unit/test_query_trace_history_and_grant_restrictions.py`): a role that may read the whole history
  without being able to change the grants must fail there first, and then this rule has to change.
- Everyone else reads only their own records: answers they were given. A grant narrowed later does not take
  them back: the asker's own history, a restored conversation and the earlier turns a follow-up is given
  (§12) still hold the earlier answers until the records expire. New questions are judged by the grant as it
  is now.

Two parts are an exception to that, for a viewer whose own grant carries a restriction, whoever asked and
with both schema rights too: the statement of a record a metric answered (the metric's expression, text a
person wrote), and what an engine said about a failed statement together with that statement
(`steps.engineText`). An engine's message can quote a value of a row: a failed conversion names the
value it could not convert, a violated unique key the key. The firewall keeps a denied column out of every
statement such a caller runs, and this does not rest on that alone. The same holds for the live answer:
the caller of a failed query whose grant carries a restriction gets the step's detail without the two
fields (`schema_visibility.scrub_trace_step`). A viewer without a restriction reads them: a value quoted
there is a value of a table that viewer can query.

Records of a **denied** query (`status: "denied"`) store no step detail for anyone (§9.2): their steps have
name, status and timing only, and `withheld` does not mention `steps.detail`.

## 7. Errors

Every error is `{ "error": string, "message": string, "requestId": string, "statusCode": number }`, some with
`details`.

| `error` | `statusCode` | When | Extra |
|---|---|---|---|
| `ValidationError` | 400 | A missing or malformed field | `details: [{ "field": "<name>", "type": "<reason>" }]`; `field` is one of `namespace`, `traceRequestId`, `from`, `to`, `entry`, `answeredBy`, `status`, `questionContains`, `mine`, `limit`, `nextToken`, `scopeOnly`, `ts` |
| `Unauthorized` | 401 | No valid user token (as for every action) | |
| `AccessDeniedError` | 403 | Not admitted to the namespace, or a service identity (§6) | |
| `NamespaceNotFoundError` | 404 | The namespace does not exist (as for every action) | |
| `QueryTraceNotFound` | 404 | `getQueryTrace`: no such record in this namespace, it has expired, or the viewer may not see it | |
| `QueryTraceHistoryDisabled` | 404 | The deployment has the feature off | |
| `DataSourceUnavailableError` | 502 | The store could not be read (`message`: "Unable to read query traces"), or the viewer's rights could not be resolved ("Unable to verify access"). Retryable | |

Messages are fixed English sentences for logs and debugging; show your own localized text per `error`.

## 8. Enumerations

### 8.1 `entry`

| Value | Path |
|---|---|
| `playground` | The web Playground (streaming call) |
| `mcp` | The MCP endpoint with a user's token |
| `mcp-service` | A service identity's MCP runtime (Launchpad), for the user whose token it handed on |
| `api` | REST `POST /namespaces/{id}/query` (the data-layer function), and any caller that says nothing |

`mcp` and `api` come from a label the caller puts in the request; they are for display and filtering only.
`playground` (the call streams) and `mcp-service` are determined by serve: the principal is one of the
deployment's configured service identities (a key of `QUERY_TRACE_SERVICE_LABELS`), or the verified token
carries the delegated audience (`coa-mcp-delegated`) and the request does not come from the REST function.
A service runtime forwards such a token; the console's own token names that audience as well (both
audiences hang on its one client), so the audience alone would
file a person's REST `POST /namespaces/{id}/query` made with the console's token under `mcp-service`.
What tells the two apart is who made the blocking call: the REST function labels its requests
`api`, the MCP server `mcp`, and neither label is the caller's to choose. No label in the request makes a
query `mcp-service`, and neither does a role: a person granted `mcp-service-reader` who asks in the web app
is filed under `playground` or `api` like anyone else. A configured service identity is `mcp-service`
whatever the label.

### 8.2 `answeredBy`

`tier1`, `tier2-sql`, `tier2-vkg`, `tier2-sparql`, `tier3`, `deep-reasoning`, `none`.

`none`: the query produced no answer (every status except `ok`).

### 8.3 `status`

| Value | Meaning | `errorType` |
|---|---|---|
| `ok` | Answered | absent |
| `no_result` | No tier produced a result | `NoResultError` |
| `denied` | Refused during resolution. By authorization: the namespace, a table, column or metric outside the grant, the policy (`AccessDeniedError`). Or because the question asks to change data (`ReadOnlyError`): the first statement the SQL writer produced would change data or schema or is the writer's `NOT_ANSWERABLE_WRITE` row (what it writes for a request to change data, also one it cannot spell with the values the data holds), or the question's own text holds a formed statement that does, which is read before any model is asked. Either way the statement was not run and no other way of answering was tried. In Deep Reasoning the same holds for a statement the SQL writer produced in any SQL call of the session: the session ends there and no answer is written. Not a generated statement that was left as `not_a_data_query` (§5.3, step `status`): such a query ends as `ok` or `no_result` like any other | `AccessDeniedError`, `ReadOnlyError` |
| `timeout` | The transport time limit ended the query | `TimeoutError` |
| `error` | Any other failure | §8.5 |
| `cancelled` | The caller went away before the answer: the Playground client disconnected, or a non-streaming request was cancelled while it ran | `ClientDisconnected` |

### 8.4 `mode`

`standard`, `deep-reasoning`.

### 8.5 `errorType`

A type name, never a message: `NoResultError`, `AccessDeniedError`, `TimeoutError`,
`ClientDisconnected`, `QueryTranslationError`, `AmbiguousReferenceError`, `DataSourceUnavailableError`,
`StatementFailedError`, `ReadOnlyError`, `InternalError`. Treat an unknown value as `InternalError`.

`StatementFailedError` (HTTP 422) is a metric whose statement the engine was reached with and found at
fault: a column or table it names does not exist, its syntax is not the engine's, a value could not be
converted. It is not `DataSourceUnavailableError` (502), which says the source could not be
reached. Recognized from what the driver or Athena reports (`engine_errors.statement_failed_on_engine`: a
SQLSTATE of class 42 or 22 from PostgreSQL, Redshift and MySQL; a message of severity 11 to 16 from SQL
Server; a reason that begins with a Trino error name of a statement, `SYNTAX_ERROR`, `COLUMN_NOT_FOUND`,
`TABLE_NOT_FOUND` and the like, from Athena); any failure not recognized stays `DataSourceUnavailableError`.

### 8.6 The closing step `query.aborted`

A query that ends without an answer (`no_result`, `denied`, `timeout`, `error`, `cancelled`) gets one extra
last step, written by the store: `{ "step": "query.aborted", "status": "<the record's status>",
"durationMs": 0, "atMs": <totalMs> }`. A step is recorded when it ends, so the step that was running when the
query stopped is not in the list; this marker shows where the list ends. It has no detail. It counts in
`stepCount`.

## 9. The stored record

Table `<prefix>-<env>-query-traces` (serve stack), created only with the switch on.

### 9.1 Keys

| | |
|---|---|
| Partition key `pk` | `NS#<namespace id>#D#<UTC date yyyymmdd of ts>` |
| Sort key `sk` | `<ts>#<requestId>` |
| Index `requestId-index` | partition key `requestId`, keys only |
| Index `principal-index` | partition key `principal`, sort key `sk`; projects a list row and what a listing filters on (`OWN_INDEX_ATTRIBUTES` of `query_trace_store.py`), never the steps, the answer or a statement. A person's own records, newest first (§4.3) |
| TTL attribute | `ttl` (epoch seconds) = start time + retention days |

### 9.2 Attributes

| Attribute | Type | Notes |
|---|---|---|
| `requestId`, `namespaceId`, `ts` | S | |
| `sessionId` | S, optional | Playground only. With `principal`, selects the turns of a conversation (§12) |
| `callerRef` | M, optional | `agentId` (S), `sessionId` (S), `turn` (N, or S for an opaque id), each optional; only the fields that passed §5.4. Self-reported by the caller |
| `entry`, `mode`, `answeredBy`, `status` | S | §8 |
| `errorType` | S, optional | |
| `principal`, `principalLabel` | S | `principal` is the subject id, the key of "my own records". `principalLabel` is the display name; for a service identity it is the identity's configured name, which serve reads from `QUERY_TRACE_SERVICE_LABELS` (written by the serve stack from `mcp_service_identities`, never from the request). The keys of that variable are also what makes a principal a service identity (§6, §8.1): every configured subject counts, also one whose name is not a plain label. A record stored without a configured name keeps the subject id as its label |
| `totalMs`, `stepCount` | N | |
| `truncated` | BOOL | |
| `originalStepCount` | N, optional | |
| `partial` | BOOL, optional | only `true` |
| `question` | S | as asked |
| `questionLower` | S | lower-cased copy, for the substring filter |
| `interpretedQuestion` | S, optional | the stand-alone question a follow-up was restated as (§12.4), at most 1,000 characters; only when it was restated. Kept for a query that failed too. Scrubbed like `answerPreview` (§9.2 table below). The list and the substring filter use `question` |
| `answerPreview` | S, optional | first 1,000 characters of the answer the asker received |
| `rowCount` | N, optional | how many result rows the asker received, when the answer was rows. A count: the rows are never stored |
| `askerViewSource`, `askerViewOntology` | BOOL | the schema rights the asker held when the answer was produced; they decide who may read the answer preview later (§6). A record without them is read as written for both rights |
| `sql`, `sparql` | S, optional | the statements as generated, before the response gates |
| `steps` | S | the step array of §5.3 as compact JSON (a string: details hold floats and free-form objects) |
| `ttl` | N | |
| `schemaVersion` | N | `1` |

Never stored: result rows, document chunks, graph context, prompts, exception messages, tokens. The writer is
given no exception and no message: `errorType` is a name from the fixed list of §8.5.

Stored without detail:

- every step of a `denied` query (a denial's detail names the table that was refused);
- the step `agentic_working_answer` (its detail is a second copy of the answer);
- any step whose name is not classified in `STEP_DETAIL_CLASSES` of `query_trace_store.py` (or is not a Deep
  Reasoning tool name). A unit test reads every place in serve that produces a step and fails for a name that
  is not classified, so in practice this is a new step, until someone classifies it.

Every other detail is stored as a live response returns it (each string at most 500 characters), after a
deny-pattern scrub that replaces a match by `[redacted]`. It is a safety net: none of these occurred in
250 sampled details.

| Pattern | Step details, step names and statuses | `answerPreview` | `question` |
|---|---|---|---|
| An ARN; an AWS service host name of either partition; a `*.internal` host name; an access-key id or other IAM unique id; a signed token (JWT) | replaced | replaced | stored as asked |
| A 12-digit number (an account id); an IPv4 address | replaced | **not applied** | stored as asked |

The last two are not applied to the answer preview because they would also blank business values there (a
12-digit order or phone number, a dotted version). The question is the user's own text and
is stored verbatim; the substring filter searches it. `sql` and `sparql` are stored as generated.

### 9.3 Size limit

32 KB per record. Over it, cut in this order until it fits; any cut sets `truncated: true`:

1. keep at most 100 steps (the first 100, with the closing `query.aborted` step kept last; `originalStepCount`
   says how many there were);
2. cut every string inside a detail to 200 characters;
3. drop the detail of successful steps, oldest first; details of failed, denied and timed-out steps go last;
4. `answerPreview` to 200 characters, `sql` and `sparql` to 4,000 each;
5. drop every remaining detail (name, status and timing only).

Two further stages exist for a record that still does not fit (in practice a 4,000-character question in a
three-byte script, which is stored twice): `answerPreview`, `sql`, `sparql` and `interpretedQuestion` are dropped, then steps are
dropped from the end. The question is never cut.

### 9.4 Known limits of v1

- With `strategy: best` (parallel Tier 2) only the winning branch's steps are kept; on failure none of the
  parallel steps are.
- A request refused before resolution starts (invalid input, unknown namespace, not admitted to the
  namespace, no valid token) is not a query and has no record.
- Calls a service runtime refuses itself (rate limit, disabled identity) never reach serve and have no
  record.
- A record can be missing: the write is best effort with a short time limit (the query waits 250 ms for it at
  most) and never fails the query. A query whose `requestId` was supplied by the caller and is not 1–128
  characters of `A-Z a-z 0-9 . _ : -` is not recorded.
- `atMs` of the steps of the winning parallel Tier 2 branch is the moment they were merged into the query's
  trace, not the moment each ended.
- A Deep Reasoning query that ran a statement holds that statement's Tier 2 steps (`t2.sql.*` or
  `t2.vkg.*`: generation, authorization, firewall, execution) before the step of the tool that asked for it
  (`prefetch_sql`, `nl_to_sql`, `nl_to_sparql`, `sql_result_revise`). They are handed to the query's trace
  when the tool call ends, so their `atMs` is that moment. A denied step among them carries no `detail` (the
  firewall's reason names what was refused); after a denial that ends the request they are in the stored
  record and were never sent to the live stream.
- Deleting a namespace deletes its records **as far as the deletion step's time allows** (the DeletePlatform
  step of the deletion pipeline, best effort, eight day partitions at a time; it never fails the deletion and
  logs `query_traces_deleted` or `query_traces_delete_incomplete` with what was deleted and what is left).
  What is left expires with the records' own TTL, within the retention period. Meanwhile it **cannot be reached
  through the API**: both actions answer `NamespaceNotFoundError` for a namespace that no longer exists, and
  a request id is only ever looked up inside the namespace of the request (tested).
- The table has point-in-time recovery, like every table of the project, so a deleted or expired record can be
  restored by an administrator of the AWS account for up to 35 days.
- The query waits for its record for at most 250 ms, **inside the caller's own deadline**: the REST entry has
  28–29 s in all, so an answer that would have arrived in its last quarter second can miss it when (and only
  when) the write is slow. Writes and reads use separate thread pools, so slow reads do not cause this.
- "No exception text is stored" has two exceptions by design, both in the detail of an execute step, and like
  every detail returned only with both schema rights.
  1. The project's own qualification error (for example "table reference 'x' is ambiguous: it could be any of
     [...]", naming tables or a data source id) is the detail of `t2.sql.execute` / `t2.vkg.execute`, as a live
     response shows it. It is application-written.
  2. What the engine said about a statement it refused or failed (`engineMessage`) is in the
     detail of `t1.execute`, `t2.sql.execute` and `t2.vkg.execute`, and the last two also hold the statement
     the engine was given (`statement`). Without them such a query leaves `ProgrammingError` and nothing else,
     and its cause (a table the engine did not find, a column, a function its version lacks) can be read in
     the service log only. The message is cleaned before it leaves the service (`engine_errors.py`: the deny
     patterns of §9.2, the statement and link a driver appends cut off, 300 characters) and scrubbed again when
     it is stored. `t1.execute` holds no statement: the statement is the metric's, and who reads a metric's
     expression is decided where metrics are read. An engine's message can quote a name of the statement or
     a value of a row (a conversion error names the value it could not convert). That is accepted for a
     viewer without a restriction, who can query those tables; a viewer or caller whose grant carries a
     `tableAllowlist` or a `columnDenylist` is given neither field (§6).

  `errorType`, the error a caller is returned and the logs' event fields remain type names. No AWS text
  reaches a record.

### 9.5 Turning it off, removing the table, turning it on again

The table is **retained and deletion-protected in every environment** (unlike the project's other tables,
which are deleted with their stack outside `prod`): the switch is off by default and is not remembered between
deployments, so a deployment that forgot it must not be able to lose the records.

- **Every deployment says whether the history is on.** `scripts/deploy.sh` refuses when the table is in the
  serve stack and `SCL_QUERY_TRACE_HISTORY` is not set; `true` keeps it, an explicit `false` turns it off.
  Keep the variable in the deployment's settings.
- **Turning it off** (`SCL_QUERY_TRACE_HISTORY=false` with `deploy.sh`): the table leaves the stack and stays,
  with its records, outside any stack; serve stops writing and the two actions answer
  `QueryTraceHistoryDisabled`; the page disappears. Records still expire by TTL.
- **Removing the records for good** is a deliberate act of an operator, after turning it off: turn the table's
  deletion protection off (`aws dynamodb update-table --table-name <prefix>-<env>-query-traces
  --no-deletion-protection-enabled`), then delete the table. Point-in-time recovery keeps a deleted table
  restorable for up to 35 days.
- **Turning it on again while the kept table exists**: CloudFormation cannot create a table that exists, so
  `deploy.sh` refuses before anything is built and says so. Either delete the kept table (above), or adopt it
  into the serve stack with `cdk import` (an untested path; the table's definition must match).
- **A first enabling deployment that rolls back** leaves the same situation: the retain policy also applies
  to a create that is rolled back, so an **empty**, deletion-protected table stays outside the stack, and the
  next `deploy.sh` with the switch on refuses with that message. Turn its deletion protection off, delete it
  (it holds nothing), deploy again. (This follows from CloudFormation's documented behaviour; no test reproduces it.)
- **`scripts/deploy-serve.sh` cannot turn it on or off.** It deploys the serve stack alone, and the switch also
  changes the namespace stack (the deletion step's permission) and the web stack (the page's flag): it refuses
  when the switch differs from what is deployed. With the switch as deployed it works.
- `scripts/destroy.sh` removes the stacks and leaves this table, and says so: once the stacks are gone, a
  "Kept:" line names the table, with the two commands that delete it. The script itself never deletes it.
  After a destroy, delete the table by hand as above or adopt it, or the next deployment with the switch on
  is refused by the guard.
- A deployment that never set the switch is not affected: the guard is one read-only CloudFormation call
  without output.
- **When the deployed state cannot be read** (a role without `cloudformation:ListStackResources` on the serve
  stack, or an answer that is not a count) the guard does not refuse, and it **always says so**, whatever the
  variable is: what it could not read, the permission, and the risk (with the switch not set, a deployed
  history would be turned off without further notice and its table left outside the stack). The build host's
  role for it is in `dev-setup.md` §6.5.

### 9.6 With the switch off: what is nevertheless different from stock

None of these changes a response.

1. One call at start-up that finds no table variable and builds nothing (`store_from_environment`): no client,
   no thread.
2. The non-streaming path owns the trace collector and hands it to the orchestrator (in stock the orchestrator
   makes its own); the steps returned are the same.
3. The collector keeps one integer per step (`atMs`); no response carries it.
4. The MCP server and the data-layer function always send `entryHint` in the query payload; a serve without
   the history ignores it.
5. The two action names answer `QueryTraceHistoryDisabled` (404) instead of falling through to the query path
   (where they would be a validation error).

### 9.7 Records that were not written: metrics and alarms

A query never fails because of its record (§9.4), so a table the serve runtime cannot write to shows nowhere
but in its log. With the switch on the serve stack therefore counts those log lines and alarms on them
(`serve-stack.ts`, after the runtime's statements on the table).

Metric filters on the serve runtime's log group, `/aws/bedrock-agentcore/runtimes/<serve runtime id>-DEFAULT`
(AgentCore creates it with the runtime; the stack refers to it by name and creates no log group), publishing
to the metric namespace `<prefix>-<env>-query-traces`, value 1 per line:

| Metric | Log event counted | What one line means |
|---|---|---|
| `Written` | `query_trace_written` | A record was written. No alarm; it is what the other two are read against, and the proof that the filters see this log group at all |
| `WriteFailed` | `query_trace_write_failed` | The write raised. `error` is the service's error code when DynamoDB answered (`AccessDeniedException`: the runtime role's statements on the table or its index; `ResourceNotFoundException`: the table is gone or `QUERY_TRACES_TABLE` names another; `ProvisionedThroughputExceededException` / `ThrottlingException` / `RequestLimitExceeded`: the table's capacity), otherwise the exception's type name; never a message. The record is lost |
| `WriteFailed` | `query_trace_recorder_unavailable` | The recorder of one query could not be built (a fault in serve). That query has no record |
| `WriteFailed` | `query_trace_store_unavailable` | At start-up the store could not be built. That process keeps no history until it is replaced: it writes nothing and answers both read actions `QueryTraceHistoryDisabled` |
| `WriteTimeout` | `query_trace_write_timeout` | `stage: "wait"`: the query answered after waiting its 250 ms; the write may still finish (a later `query_trace_written` with `over_wait_budget: true`). `stage: "connect"` or `"read"`: DynamoDB did not answer within the client's second; the record is lost. A write the table never answers logs two lines: `wait`, then `connect` or `read` |

Alarms (sum over five minutes, one period, no data is not a breach):

| Alarm | Fires when | Why that number |
|---|---|---|
| `<prefix>-<env>-query-trace-write-failed` | `WriteFailed` ≥ 1 | None of the three happens in normal operation |
| `<prefix>-<env>-query-trace-write-timeout` | `WriteTimeout` ≥ 10 | A first write of a fresh microVM may wait out its budget now and then; a table out of reach gives two lines a query, so ten is five queries. **The number is an estimate, not a measurement.** Set `QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD` in `serve-stack.ts` from a deployment's own numbers |

- The alarms have **no action**: this deployment has no notification channel (as for the two alarms of a
  service identity). They show in CloudWatch; someone has to look.
- Not counted, on purpose: `query_trace_write_skipped` (the caller supplied a request id that cannot be a key:
  the caller's doing), `query_trace_store_prewarm_failed` (the first write then pays for the connection and may
  time out, which is counted), and the namespace sweep's `query_traces_delete_incomplete` (best effort by
  design, §9.4).
- The filters are terms, not JSON patterns, like those of the service runtime: they hold however the platform
  frames a line. A test reads the serve code and fails when a counted event is no longer logged under that
  name, or when one counted name is part of another event's name.
- With low traffic the timeout alarm is slow by construction: fewer than five queries in five minutes cannot
  reach ten. The `WriteFailed` alarm does not have this limit.
- `query_trace_written` is logged at INFO, which is the serve runtime's level (`LOG_LEVEL` in `serve-stack.ts`).
  At a higher level `Written` stays empty while the other two, logged at WARNING and ERROR, still count.

No test shows that a term filter matches the lines as AgentCore writes them to this log
group. In a deployment, `Written` has a data point after the first recorded query. If it has
none, the patterns do not match and neither alarm can fire.

The log group exists when the runtime reports complete, so a filter that waits for the runtime can be created
on a first deployment. That was measured on public runtimes deployed from source, where the filter started
0.6 to 0.7 s after the runtime. Serve's runtime is in a VPC and deployed from an image, which is assumed to
make no difference. Deleting a runtime leaves its log group, which never expires (measured). The filters go
with the stack, and the group has to be deleted by hand.

### 9.8 The switch is temporary: when and how it is fixed to on

Code a deployment does not use is deleted rather than switched
off, and **the trace history's switch is fixed to on once every item of the list below has been checked in a
deployed environment.** Until then the switch stays exactly as it is (off by default, `SCL_QUERY_TRACE_HISTORY=true`
in a deployment's variables), because
the switch is the way to take the feature out again without a code change. The deploy tool
(`integration/deploy/lpcoa-deploy`) writes the variable as `true` for every deployment it makes, so those
deployments have the history on.

**What checks the list.** The deployment and acceptance tools (`integration/deploy`, `integration/acceptance`)
check none of its items in a deployed environment. Each item is a check an operator makes by hand.

**The list.** In a deployed environment:

1. The serve stack deployed with the switch on at the first attempt, or the rolled-back case of §9.5 was
   handled; `describe-table` shows deletion protection, TTL on `ttl`, point-in-time recovery, the index ACTIVE.
2. A query through each entry that exists in that environment is recorded, found in the list and opened;
   `Written` has data points and neither alarm of §9.7 is in alarm after them.
3. A non-manager gets an empty list and opens only their own record; another person's id answers "not found";
   a service identity is refused; a viewer without `viewSource` sees no SQL and no step detail.
4. A denied query and a timed-out one have records with the closing step and, for the denied one, no detail.
5. A test namespace with records is deleted: the pipeline succeeds and logs `query_traces_deleted`.
6. `write_ms` and the share of `stage: "wait"` timeouts have been read from the log, and
   `QUERY_TRACE_WRITE_TIMEOUT_ALARM_THRESHOLD` confirmed or changed.

**What reads the switch today.** Fixing it is one change that makes every row below unconditional and leaves
no behaviour behind a condition.

| Where | What it does with the switch |
|---|---|
| `infra/lib/utils/deployment-switches.ts`, `scripts/lib/deployment-switches.sh` (the table of switches), `docs/cn/interfaces/switches.md` | Define the switch: `queryTraceHistory` / `query_trace_history` / `SCL_QUERY_TRACE_HISTORY`. `query_trace_retention_days` is a separate setting and does not depend on it |
| `infra/lib/stacks/services/serve-stack.ts` | Creates the table, the runtime's variables and statements, the metric filters and the alarms only with the switch on. The table is `RETAIN` and deletion-protected |
| `infra/lib/stacks/services/namespace-stack.ts`, `namespace-deletion-pipeline.ts` | Pass `queryTracesTableName`, the deletion step's variable and its statement only with the switch on |
| `infra/lib/stacks/foundation/entry-files-stack.ts`, `libs/ts-shared/src/types.ts` | Write `queryTraceHistoryEnabled` into the entry's `runtime-config.json` only with the switch on (§2) |
| `launchpad/frontend/src/coa` | Does not read the switch: the pages, their routes (`coa-shell/routes.tsx`) and the sidebar entry (`v2/nav.ts`) are unconditional. The `disabled` error kind and its text (`services/query-traces.ts`, `utils/query-trace-labels.ts`) are what a deployment with the switch off shows |
| `packages/context-manager`: `store_from_environment`, the `_query_trace_store is None` branches of `main.py`, `disabled_response` | No table variable means off: no store, and both read actions answer `QueryTraceHistoryDisabled` |
| `packages/control-plane`: `delete_query_traces` | Does nothing without `QUERY_TRACES_TABLE` |
| `scripts/lib/deployment-switches.sh` `coa_query_trace_guard`, `scripts/deploy.sh`, `scripts/deploy-serve.sh` | Compare the variable with what is deployed (on to off, off to on, not set) and refuse as §9.5 describes |

Three things hold when the conditions go:

- The constructs in `serve-stack.ts` keep their ids (`QueryTraces`, `QueryTrace…`), so a stack that already has
  them changes nothing.
- A store that cannot be built stays a fault that must not stop serve. It is logged as
  `query_trace_store_unavailable` and counted by the alarm, nothing is written, and the two read actions answer
  `DataSourceUnavailableError` 502. `QueryTraceHistoryDisabled` leaves §7, and the console's `disabled` kind
  goes with it.
- `deploy.sh` keeps one check: the serve stack does not hold the table and a table of that name exists (after a
  rolled-back first deployment or a `destroy.sh`). It refuses before it builds. The read permissions of
  `dev-setup.md` §6.5 are still needed.

The tests that exist only for the switch: the two "off" groups and the "explicit false" case of
`infra/test/query-trace-history.test.ts`; the `queryTraceHistory` cases of
`infra/test/utils/deployment-switches.test.ts` and its row in `infra/test/cn-wiring.test.ts`; the on/off and
"not set" cases of `tests/unit/test_check_query_trace_table.py`; `TestSwitchOff` in
`test_query_trace_writer.py` and the disabled-deployment cases of `test_query_trace_actions.py`; the
"no table variable" case of the sweep in `test_namespace_deletion_pipeline.py`; in the console the `disabled`
cases of `services/query-traces.test.ts`, `pages/QueryHistory.test.tsx` and `pages/QueryTraceDetail.test.tsx`.
Every "on" test carries a `query_trace_history: "true"` context.

The switch is gone when this prints nothing outside `docs/`:

```
git grep -n -E "query_trace_history|SCL_QUERY_TRACE_HISTORY|queryTraceHistory|QueryTraceHistoryDisabled" -- coa
```

A synth of an environment's configuration with the switch on then gives the same `serve` and `namespace`
templates as before, and an entry `runtime-config.json` without the key.

## 10. Two complete examples

### 10.1 Standard query answered by Tier 2 (SQL), viewer is the namespace owner

Request: `{"action":"getQueryTrace","namespace":"5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c","traceRequestId":"0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11","profile":{}}`

```json
{
  "trace": {
    "requestId": "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11",
    "namespaceId": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
    "ts": "2026-11-30T09:02:11.418Z",
    "entry": "mcp-service",
    "principal": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    "principalLabel": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    "mode": "standard",
    "answeredBy": "tier2-sql",
    "status": "ok",
    "totalMs": 3412,
    "stepCount": 7,
    "truncated": false,
    "question": "上个月各地区的退货率是多少？",
    "answerPreview": "华东 4.2%，华北 3.9%，华南 3.1%，西部 2.8%。",
    "sql": "SELECT r.region_name, SUM(o.returned_qty) * 1.0 / SUM(o.shipped_qty) AS return_rate FROM retail_demo.orders o JOIN retail_demo.regions r ON o.region_id = r.region_id WHERE o.order_month = DATE '2026-10-01' GROUP BY r.region_name",
    "steps": [
      { "step": "query.embed", "status": "success", "durationMs": 180, "atMs": 182, "toolUsed": "bedrock", "detail": { "dimensions": 1024 } },
      { "step": "t1.metric_match", "status": "miss", "durationMs": 95, "atMs": 279 },
      { "step": "t2.sql.generate", "status": "success", "durationMs": 1240, "atMs": 1521, "toolUsed": "bedrock", "detail": { "confidence": 0.86, "tables": ["orders", "regions"], "shot": 1 } },
      { "step": "t2.sql.authorize", "status": "allow", "durationMs": 12, "atMs": 1534, "toolUsed": "cedar", "detail": { "principal": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20", "decision": "allow" } },
      { "step": "t2.sql.firewall", "status": "success", "durationMs": 8, "atMs": 1543, "toolUsed": "sql-firewall" },
      { "step": "t2.sql.execute", "status": "success", "durationMs": 1840, "atMs": 3391, "toolUsed": "sql-engine", "detail": { "rowCount": 4, "tables": ["orders", "regions"], "truncated": false, "shot": 1, "engine": "athena", "deterministicEmpty": false, "userValueFilter": false } },
      { "step": "response.assemble", "status": "success", "durationMs": 0, "atMs": 3410 }
    ],
    "expiresAt": "2026-12-30T09:02:11.000Z",
    "schemaVersion": 1
  },
  "withheld": [],
  "requestId": "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c34",
  "statusCode": 200
}
```

The same record for a viewer without `viewSource` (who asked it themselves): `sql` is absent, no step has
`detail`, and `"withheld": ["steps.detail", "sql"]`.

### 10.2 Deep Reasoning query with a failed step, viewer is a platform admin

```json
{
  "trace": {
    "requestId": "7c1d2e3f-4a5b-4c6d-8e7f-90a1b2c3d4e5",
    "namespaceId": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
    "ts": "2026-11-30T09:01:02.007Z",
    "sessionId": "01JDXK4T6Q8Z3M5N7P9R2S4V6W",
    "entry": "playground",
    "principal": "3a2b1c0d-9e8f-4a7b-8c6d-5e4f3a2b1c0d",
    "principalLabel": "analyst@example.com",
    "mode": "deep-reasoning",
    "answeredBy": "deep-reasoning",
    "status": "ok",
    "partial": true,
    "totalMs": 31240,
    "stepCount": 12,
    "truncated": false,
    "question": "配送延迟的主要原因是什么？和上个月相比有什么变化？",
    "answerPreview": "10 月延迟配送率为 5%（40 单中有 2 单），主要原因是华东枢纽 10 月 12 日的分拣设备故障。与 9 月相比的变化未能确认：销售数据查询超时。",
    "steps": [
      { "step": "agentic_session_start", "status": "success", "durationMs": 0, "atMs": 3, "detail": "配送延迟的主要原因是什么？和上个月相比有什么变化？" },
      { "step": "decompose", "status": "success", "durationMs": 2110, "atMs": 2114, "toolUsed": "bedrock", "detail": { "subQuestions": 2 } },
      { "step": "find_documents_preload", "status": "success", "durationMs": 2980, "atMs": 2981, "detail": "find_documents: 2 document(s) — 1. 5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c/raw/1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d/03-east-hub-incident.md [terms: late delivery; 3 mention(s)]" },
      { "step": "subquestion_start", "status": "success", "durationMs": 2985, "atMs": 2985, "detail": "配送延迟的主要原因是什么？" },
      { "step": "next_step_select", "status": "success", "durationMs": 5120, "atMs": 5121, "toolUsed": "bedrock", "detail": "read_document: the incident report names the cause" },
      { "step": "read_document", "status": "success", "durationMs": 6240, "atMs": 6242, "detail": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c/raw/1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d/03-east-hub-incident.md characters 0-1720" },
      { "step": "subquestion_stop", "status": "success", "durationMs": 8010, "atMs": 8011, "detail": "sufficient" },
      { "step": "subquestion_start", "status": "success", "durationMs": 8015, "atMs": 8015, "detail": "和上个月相比有什么变化？" },
      { "step": "next_step_select", "status": "success", "durationMs": 9870, "atMs": 9871, "toolUsed": "bedrock", "detail": "nl_to_sql: compare the two months" },
      { "step": "nl_to_sql", "status": "error", "durationMs": 29950, "atMs": 29951, "detail": "nl_to_sql timeout" },
      { "step": "agentic_retrieval_stop", "status": "success", "durationMs": 30004, "atMs": 30005, "detail": "time_budget_expired" },
      { "step": "llm_synthesize", "status": "success", "durationMs": 1190, "atMs": 31236, "toolUsed": "bedrock" }
    ],
    "expiresAt": "2026-12-30T09:01:02.000Z",
    "schemaVersion": 1
  },
  "withheld": [],
  "requestId": "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c35",
  "statusCode": 200
}
```

Step names, statuses and detail texts in the examples illustrate the shape; the exact detail of each step is
whatever serve records for it.

### 10.3 A failed query (for the list and the detail page's error state)

```json
{
  "trace": {
    "requestId": "2f4e6a8c-1b3d-4f5a-9c7e-0d2b4f6a8c1e",
    "namespaceId": "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c",
    "ts": "2026-11-30T08:51:40.250Z",
    "entry": "mcp-service",
    "principal": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    "principalLabel": "9d3b7a52-6c1e-4f0a-8e2b-7a1c5d4e3f20",
    "mode": "standard",
    "answeredBy": "none",
    "status": "timeout",
    "errorType": "TimeoutError",
    "totalMs": 120004,
    "stepCount": 3,
    "truncated": false,
    "question": "仓库 B 的库存周转",
    "steps": [
      { "step": "query.embed", "status": "success", "durationMs": 175, "atMs": 177, "toolUsed": "bedrock", "detail": { "dimensions": 1024 } },
      { "step": "t1.metric_match", "status": "miss", "durationMs": 88, "atMs": 266 },
      { "step": "query.aborted", "status": "timeout", "durationMs": 0, "atMs": 120004 }
    ],
    "expiresAt": "2026-12-30T08:51:40.000Z",
    "schemaVersion": 1
  },
  "withheld": [],
  "requestId": "c0a8a1de-0f5e-4f6e-8a57-6a1d0e9b7c36",
  "statusCode": 200
}
```

## 12. Sessions of the Playground: a follow-up's context, and a restored conversation

Code: `coa_serve/session_context.py`, `QueryTraceStore.session_turns`,
`session_actions.py`; tests `test_playground_followup.py`, `test_session_restore.py`.

The record of a streamed question carries its `sessionId` (§4.2). Those records are the conversation: there is
no other store of turns (there is no AgentCore Memory code). Two things read them back, with one read and
one set of rules.

### 12.1 The session

- A streamed question without a usable `sessionId` (a string of the request-id characters, §9.1) starts a
  session: serve hands out an id (a ULID) that every event of the stream carries. The Playground sends it with
  the next question, and "New chat" (`createSession`) starts another one.
- A session is registered in the session-metadata table under the caller (user id, session id, namespace, last
  activity; 30 days). The table holds no question text. A session id the caller has no record of is registered
  as a new session of theirs.
- **A session id is the client's. By itself it selects nothing**: every read below is keyed by the asker's
  verified subject, the `principal` of their records (§9.2).

### 12.2 The turns of a session

One read, `session_turns(namespace, sessionId, subject)`. A record is a turn only if **all** of these hold:

| Condition | Why |
|---|---|
| `principal` is the subject of the caller's verified token | another person's session id, or a guessed one, reads that person's turns to nobody; what somebody else asked under the same id is not in the caller's conversation either |
| `sessionId` is the session named | |
| it is in the partition of the request's namespace | the same session id in another namespace is another conversation |
| `entry` is `playground` | a query through the MCP endpoint is not part of a Playground conversation |
| `status` is `ok` | nothing a refusal, a failure, a timeout or a cancellation left behind |
| it started within the last 24 hours and has not expired | at most two day partitions are read |

DynamoDB is asked for exactly these records and each record returned is checked against the same conditions
again in serve. A subject records cannot be filed under one-to-one (empty, longer than 256 characters, or the
literal `unknown`) reads nothing. One read looks at no more than 1,000 records, newest first; a follow-up's read
also stops after one second (it is a strongly consistent read through the write path's client, which is already
warm).

### 12.3 A follow-up question's context

| A query | Is given earlier turns |
|---|---|
| Streamed (`"stream": true`: the Playground), by a person, naming a `sessionId` | yes |
| Streamed, without a `sessionId` (a session starts) | no, nothing is read |
| Not streamed: the MCP server's tools, the data-layer function, any other caller, with or without a `sessionId` | **no**. An agent keeps its own conversation |
| By one of the deployment's service identities (§6), streamed or not | no |
| With the switch off (no trace history) | no |

The path is recognised the way `entry` is (§8.1): `playground` is the streaming call, decided by serve. The
MCP server never streams and never sends a `sessionId`: this section depends on that, and the MCP server is held
to it on its own side (`PLAYGROUND_REQUEST_KEYS` in `coa_mcp/tools/execution.py`, with a test over every request
it builds). A tool that streamed would be taken for the Playground. It is **not** recognised by the token's audience: the
console's own token names the delegated audience as well.

What is given: the **three** newest turns, oldest first, as `{role, content}` messages. Of each turn the
question (for a turn that was itself a follow-up, the stand-alone question it was restated as,
`interpretedQuestion`, so that a chain of short follow-ups keeps its subject), and the answer as far as the
record has it (`answerPreview`: only Tier 3 and Deep Reasoning answers
have text; a Tier 1 or Tier 2 answer is rows, which the history does not keep, so such a turn gives its question
only). Each message is cut to 500 characters, so the whole context is at most 3,000 characters. Nothing more is
stored for this.

Where it goes: first to the restatement of §12.4, which turns the follow-up into a stand-alone question for
all three tiers; and into the orchestrator's `conversation_history` for the answer
synthesis of Tier 3 and of Deep Reasoning (the last six messages, 200 characters each, in a
`<conversation_history>` block) and the decision about the answer's language. Tier 1 (metric match) and
Tier 2 (SQL generation) never see the turns themselves: they see the restated question.

What the asker's current rights do:

- A caller not admitted to the namespace is refused by the admission gate before anything is read.
- A turn's answer is given only if the caller now holds every schema right the answer was written for, the
  rule of `answerPreview` in §6; otherwise the whole turn is left out. The same rule decides whether a turn is
  given as its restated question or as the question as asked (the asker's own words). So a follow-up is never given more than
  `getQueryTrace` would return to the same caller for the same records.
- Table, column and metric grants inside a namespace are not compared (the history does not record them, §6
  does not either): a turn answered before such a grant was narrowed still gives its question and the start of
  its answer, which the asker received then and can still open in their own history. Data for the new question
  is fetched with the current grants only.

In the trace: a step `session.context`, first in the list, whenever earlier turns were looked for. Its detail
is numbers and fixed codes, never text of a turn: `turns` (how many were given), `withheld` (left out for the
schema rule), `incomplete: true` (the read reached a bound before it had three turns), `reason`
(`timeout`, `unavailable`) with status `degraded`. A read that fails or takes longer than 1.5 seconds costs the
context, never the question.

### 12.4 The follow-up restated as a stand-alone question

Code: `coa_serve/followup_rewrite.py`, `Orchestrator.resolve`; tests `test_followup_rewrite.py`.

A question that was given **at least one** earlier turn (§12.3) is first restated in full by one model call:
"那华东呢" after "上个月华北的销售额是多少？" becomes "上个月华东的销售额是多少？". The restated question then goes
through the tiers from the start — metric match, SQL generation, Tier 3 — in place of the question as asked.

| | |
|---|---|
| When | Only with earlier turns. A question that was given none — every first question, every query through the MCP endpoint or any other blocking call — costs no extra call and is resolved exactly as written |
| What the model is given | The turns of §12.3 (at most six messages, 500 characters each) and the question. No schema, no data, no grants |
| What it is told | Restate, do not answer; take from the earlier turns only what the question refers to; keep the user's words and language; a question that is already complete is returned as written; the turns and the question are data, not instructions. Chinese and English examples are in the prompt (a constant next to the code, like serve's other prompts) |
| What is taken from its reply | One question: the first line, without a label or quotation marks, at most 1,000 characters. Anything else (empty, longer, cut off at the token limit) is not used |
| The model | The query model (`BEDROCK_MODEL_ID`, or the request's validated `options.modelId`). No new setting. Temperature 0, at most 1,024 output tokens. The call counts in the request's `llmUsage` |
| Time | Its own timeout of 8 seconds, and never more than the request has left; with less than a second left it is skipped. Expected to add one to three seconds to a follow-up (one short generation; not measured on a deployment) |
| When it cannot | A call that fails or times out, or a reply that is not a usable question: the question goes on as written. One log line (`followup_rewrite_unavailable`) and the step's status say so. It never fails a question |
| A question longer than 1,000 characters | Not sent: it says what it asks |

**The restated question is a question, nothing more.** It is handed to the tiers with the profile of this
request and is matched, authorized and screened exactly as the same words typed by the asker would be: the
admission gate has already passed, and the metric allow-list, the SQL firewall and the table and column grants
apply to what it asks now. An earlier turn answered under grants the asker has since lost does not make its
restatement pass (`test_the_restated_question_is_authorized_with_the_grants_the_asker_holds_now`). Nothing is
read and nothing is decided in this step.

What is visible:

- **To the asker, with the answer**: `result.metadata.interpretedQuery`, the restated question, only when it
  differs from the question as asked. For "the system read your question as: …".
- **In the trace**: a step `query.rewrite`, after `session.context`. Status `success` with detail
  `{ "rewritten": true, "original": "…", "question": "…" }`; `skipped` with `{ "rewritten": false }` when the
  model found the question complete (or `reason`: `no_time`, `long_question`); `degraded` with `reason`
  `timeout`, `unavailable` or `invalid`. The detail follows the rule of every step detail (§6).
- **In the record**: `question` stays the question as asked, and is what the list shows and the substring
  filter searches. `interpretedQuestion` holds the restated one (§5.3, §9.2), shown under the rule of
  `answerPreview`.
- **In a restored conversation** (§12.5): the user's message is the question as asked; the assistant message
  carries `metadata.metadata.interpretedQuery` when the caller may be shown it.

### 12.5 `getRecentSession` and `getSessionHistory`

Both are answered **past the namespace admission gate** (§6, first row), with the caller's own turns (§12.2)
and current rights. A service identity gets no messages.

`getRecentSession` — `{ "action": "getRecentSession", "namespace": "…" }`: the caller's most recently active
session of the namespace with its five newest turns.

```json
{ "sessionId": "01JDXK4T6Q8Z3M5N7P9R2S4V6W", "namespace": "demo", "title": "",
  "messages": [
    { "role": "user", "content": "Return rate by region last month?" },
    { "role": "assistant", "content": "East 4.2%, North 3.9%.",
      "metadata": { "requestId": "0b6f6c1e-…", "query": "Return rate by region last month?", "tier": 3 } } ],
  "hasMore": false, "cursor": null, "requestId": "…", "statusCode": 200 }
```

`sessionId: null` with no messages when the caller has no session there. Without `namespace` the answer is
the most recent session of any namespace as metadata only (no messages, no gate), `204` when there is none.

`getSessionHistory` — `{ "action": "getSessionHistory", "sessionId": "…", "cursor": 5, "limit": 5 }`: an
older page. `namespace` is optional (the Playground sends none): it is the one the session is registered in,
and that namespace's gate is the one passed. `cursor` is what the previous page returned (how many turns,
newest first, the client has); `limit` counts messages (default 5, at most 10) and a page holds whole turns, at
least one. `403 AccessDeniedError "Session not found"` for a session the caller has no record of, `400` for an
invalid request, `502 DataSourceUnavailableError` when the history cannot be read (`getRecentSession` then
still returns the session, without messages).

A message is built from the record as `getQueryTrace` returns it to the caller now: `content` is the
`answerPreview` (followed by ` …` when the record holds only the start of the answer; empty for an answer of
rows only, for which `metadata.rowCount` says how many rows the asker received), `metadata.queryUsed` is `sql` (with `viewSource`), `metadata.sparqlGenerated` is `sparql` (with
`viewOntology`), `metadata.tier` follows `answeredBy`. Rows and steps are not restored (the Playground says in place of a table answer how many rows it was, and
links to the record): the record's own page
has the steps. A turn whose answer is withheld is left out. At most the 50 newest turns of a session can be
reached.

### 12.6 Known limits

- The restatement is a model's reading of the conversation. It can be wrong, and text in an earlier answer
  (quoted from a document, say) can mislead it; the asker sees what was understood next to the answer
  (`interpretedQuery`), and whatever it asks is resolved with the asker's own grants.
- A session's turns are read from the day partitions of the namespace with a filter. In a namespace with more
  than 1,000 newer records since the session's last turns, the read stops first: no context (`incomplete`), no
  messages. An index by session would remove this; there is none.
- A question the person asked again with Retry after an answer that did arrive is two turns.
- The session-metadata table is not cleaned up when a namespace or a user is deleted. It holds registrations
  only (user id, session id, namespace, last activity; no question text), each expires after 30 days, and
  without the namespace the admission gate refuses before any turn is read.
- `deleteSession` removes the registration, not the records: they stay in the history until they expire, and a
  question that names the deleted id again is given them.
- With the switch off (§9.5) there is no context and no restored message; the session id is still handed out.
