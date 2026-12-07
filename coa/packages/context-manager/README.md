# Context Manager

Serve layer orchestration service hosted on Bedrock AgentCore Runtime. Receives queries from consumer surfaces (Data Layer API Lambda, Playground, MCP) and coordinates downstream services through tiered resolution.

## Endpoints

### POST /invocations

The AgentCore entrypoint. A request is one JSON message. The answer is one JSON message, or
a stream of events when the request sets `"stream": true`.

**Authentication:** JWT Access Token via `Authorization: Bearer <token>` header. See [infra/README.md](../../infra/README.md) for auth configuration details. User identity (`sub` claim) scopes sessions: each user gets isolated conversation history per namespace.

#### Request message

```json
{
  "query": "What is total revenue?",
  "namespace": "demo",
  "profile": {},
  "options": {},
  "requestId": "optional-caller-id",
  "sessionId": "optional-session-to-resume"
}
```

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `query` | string (1–4000 chars) | yes | Natural language query |
| `namespace` | string (1–128 chars, `^[a-zA-Z0-9][a-zA-Z0-9_-]*$`) | yes | Target namespace |
| `profile` | object | no | User/session context |
| `options` | object | no | Resolution options (e.g., `tierOverride`) |
| `requestId` | string | no | Caller-provided correlation ID (auto-generated if omitted) |
| `sessionId` | string | no | The session the question belongs to. If omitted on a streamed question, serve starts a session and returns its id with every event. A follow-up is given the asker's own earlier turns of the session (see "Follow-up questions" below). |

#### Success response

```json
{
  "result": {
    "tier": 0,
    "confidence": { "score": 0.95, "rationale": "..." },
    "synthesizedAnswer": "...",
    "trace": [
      { "step": "...", "status": "success", "durationMs": 42, "parallelGroup": "t3.retrieve", "wallMs": 790 }
    ],
    "metadata": { "totalMs": 1250 }
  },
  "requestId": "abc-123",
  "sessionId": "user-uuid_namespace-id"
}
```

#### Error responses

Errors are returned as JSON:

| Error | Status Code | Cause |
|-------|-------------|-------|
| `ParseError` | 400 | Message is not valid JSON |
| `ValidationError` | 400 | Missing/invalid fields (details included) |
| `AccessDenied` | 403 | No role grant on the requested namespace (admission gate), or caller not authorized for the referenced table(s)/column(s) by the data-level grant profile (SQL firewall deny). Both are terminal with no Tier-3 fallback; the body is generic and the denial reason is logged server-side only. A generated statement the firewall refuses because it is not a data query is not an `AccessDenied`: see [When a generated statement is refused](#when-a-generated-statement-is-refused). |
| `TimeoutError` | 504 | Resolution exceeded 30s timeout |
| `InternalError` | 500 | Unexpected failure in orchestrator |

Example error:

```json
{
  "error": "ValidationError",
  "message": "Invalid request payload",
  "details": [{ "field": "namespace", "type": "missing" }],
  "requestId": "abc-123",
  "statusCode": 400
}
```

#### Follow-up questions

A streamed question (`"stream": true`, the playground's call) that names a `sessionId` is given the asker's own last three answered turns of that session, read from the query trace history. Such a question is first restated as a stand-alone question by one call of the query model ("and the east region?" becomes the full question), and the restated question goes through all three tiers with the asker's current grants; the answer names it in `result.metadata.interpretedQuery`. Queries through the MCP endpoint and other blocking calls are given no turns and are never restated. There is no separate session memory. See [query-trace-history.md §12](../../docs/cn/interfaces/query-trace-history.md).

### GET /ping

Health check (provided automatically by AgentCore SDK).

## Query Routing

Inbound queries are dispatched through a tiered resolution system:

| Tier | Strategy | Relative Latency | Trigger |
|------|----------|------------------|---------|
| Tier 1 | Deterministic metric lookup | Fast | Exact metric name/synonym match **that accounts for the whole question** |
| Tier 2 | Ontology-guided structured query (NL→SQL by default, with Ontop NL→SPARQL fallback) | Medium | Vector search finds ontology classes/properties |
| Tier 3 | LLM-powered synthesis | Slow | Complex, multi-metric, or ambiguous queries |

Routing is a sequential fall-through: each tier answers or falls through to the next (see `docs/query-routing.md`). A Tier-2 result below `EMPTY_RESULT_CONFIDENCE_FLOOR` (0.3, `tier2/strategy.py`) falls through to Tier 3, unless Tier 2 is pinned or the result is a final NOT_ANSWERABLE refusal. Use `tierOverride` in the request `options` field to force a specific tier (1, 2, or 3).

A Tier-1 match that leaves part of the question unconsumed (a filter, grouping, time window — or any other leftover token) is a **partial** match: Tier 1 runs metric SQL verbatim, so answering would return the broader aggregate. Tier 1 declines these to Tier 2, but forwards the matched metric's formula, description and dimensions plus the unhandled span as authoritative context, so Tier 2 extends the governed definition instead of re-deriving it. See [Residual-qualifier gate](docs/query-routing.md#residual-qualifier-gate) and [Forwarding a declined definition to Tier 2](docs/query-routing.md#forwarding-a-declined-definition-to-tier-2).

### Tier-2 strategy selection (`options.strategy`)

A caller can pin how Tier 2 produces its query via the `strategy` field in request `options`. Setting it disables per-query pruning and honors the caller's intent:

| `options.strategy` | Behavior |
|--------------------|----------|
| `best` | Run all applicable strategies in parallel, return the highest-confidence result |
| `ontop` | Only NL→SPARQL (Ontop / VKG) |
| `nl_to_sql` | Only single-shot NL→SQL |
| `ontop_first` | Sequential: Ontop → NL→SQL fallback |
| `nl_to_sql_first` (**default**) | Sequential: NL→SQL → Ontop fallback |
| `deep-reasoning` | **Opt-in only.** A Strands tool-use agent ([`agents/sql_agent.py`](src/coa_serve/agents/sql_agent.py)) that starts from pre-fetched candidate tables and their schemas, discovers any others it needs (`search_tables` / `get_table_schema`), delegates SQL generation (`generate_sql`), then executes + self-corrects (`execute_sql`). It consumes the reusable Tier-2 tools ([`tier2/tools/`](src/coa_serve/tier2/tools/)) and the shared execute-with-authz primitive ([`sql_execution.py`](src/coa_serve/sql_execution.py)) — it has no raw-SQL execution path of its own: `generate_sql` returns a handle and only a generated statement can be executed. It is **never** part of an automatic or fallback chain — it runs solely when pinned explicitly. The loop is bounded by the request deadline and `SERVE_DEEP_REASONING_EXEC_TIMEOUT_S`, not by a turn count. Tuning knobs: `SERVE_DEEP_REASONING_PREFETCH_SCHEMAS`, `SERVE_DEEP_REASONING_EXEC_TIMEOUT_S`, `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL`, `SERVE_DEEP_REASONING_INTENT_REVIEW` (see [Configuration](#configuration)). |

See [docs/query-routing.md](docs/query-routing.md) for the full architecture, decision flow diagram, and threshold configuration.

### Tier-2 answerability filter (mapped classes only)

Tier 2 generates a structured query (NL→SPARQL via Ontop, or NL→SQL) that only resolves against classes with a backing SQL table — i.e. classes carrying the `coa:isMapped` marker written at ingest for R2RML-mapped (structured) classes. Unstructured-induced and foundational-ontology classes have no SQL backing, so exposing them to the prompt makes the LLM author queries that resolve to nothing (silent empty Tier-2 results). Both Tier-2 retrieval paths filter to mapped classes only:

- **Ontop T-Box context** (`tier2/ontop/tbox_context.py`): every class SELECT requires `?class <coa#isMapped> true` (the `_IS_MAPPED_PATTERN` gate) — count/threshold, full-namespace fetch, and entity fetch. Object properties are kept only when **both** domain and range are mapped, so an edge can't reintroduce an unmapped class into the prompt.
- **NL→SQL retrieval** (`tier2/nl_to_sql/sql_generator.py`) and the **Ontop class retrieval** (`tier2/ontop/strategy.py`): the class k-NN search is filtered server-side to documents with a `data_source_id` (`require_mapped=True`), so unmapped classes never reach the prompt.

Semantics: **absent marker == unmapped == excluded** (no fail-open per class or per namespace). The marker is produced by the Model layer at ingest (see the ontology-engine "Tier-2 answerability marker" note). A namespace with no mapped class — documents only, or a structured induction proposal not yet accepted — gets no Tier-2 structured context and falls through to Tier 3; serve logs `tbox_context_no_mapped_classes` and NL→SQL returns `no_tables_retrieved`, unless the namespace has an uploaded (`user_created` or `user_uploaded`, R2RML-less) ontology: NL→SQL then retries within that ontology's classes only (`retrieve_uploaded` trace step). A namespace built before v0.1.0 (2026-07-31) is in the same state until its structured ontology is re-inducted: accept a fresh structured induction, or use a new namespace.

### Executor dispatch (single-source JDBC vs Athena federation)

SQL produced by Tier 1 (pre-compiled metric templates) and Tier 2 (VKG-generated SQL) executes through a `CompositeQueryExecutor` (`clients/composite_executor.py`) that picks the engine per query:

- **Direct JDBC** (`SourceDBQueryExecutor`, asyncpg, ~20–50ms p50) when ALL of: every table is qualified to exactly one catalog, the query resolves to one explicit data source, and the source's registry entry confirms it is JDBC-capable (`queryEngine == "JDBC"` and `queryable == true` — the `has_jdbc_endpoint` gate).
- **Athena federation** (~500–800ms p50 plus engine spin-up) for everything else: cross-source/multi-catalog queries, Glue-native/S3 sources, bare/unqualified table references, or sources not yet provisioned for direct access.

The gate is conservative by construction: any ambiguity (mixed qualified+bare tables, unresolvable source, registry lookup failure) routes to Athena, so a cross-source query can never be misrouted to a single JDBC database. The Athena executor runs the statement the firewall authorized: it resolves the catalog and database a bare name is looked up in and caps the outer `LIMIT` (which can re-serialize the statement through the parser), and changes no table, column or alias name. One repair is made to a statement on its way to an engine, by the firewall (`tier2/alias_collision.py`): a table alias that is also an output column of the same query and qualifies one of its sort keys (`V1` beside `v1` in Ontop's SQL, or `SELECT o.region, SUM(o.total) AS o FROM orders o … ORDER BY SUM(o.total)` from an SQL writer), which Trino rejects with `TYPE_MISMATCH`, is renamed. `SQLFirewall.evaluate` repairs only a statement that passed every check as written, runs every check again on the repaired text, and returns that text as `authorized_sql`; Tier 1, NL→SQL (voting included), the SQL agent and the Ontop path all execute it, so the repair reaches every path and none of them repairs an alias after authorization. The repair is kept narrow so that a statement keeps its meaning: it is skipped when another relation is declared under the alias, when the name is also used bare (a whole-row reference; a sort key that is the bare name and nothing else, as in `ORDER BY o DESC, o.region`, is the output column on every engine and does not count), and for a table without an alias, a derived table or a CTE of that name; such a statement runs as written and fails on Trino.

A statement is changed in the places below before an engine runs it. The schema of a bare name is added before `SQLFirewall.evaluate` is called, so the statement is authorized with it. The alias repair is made before `SQLFirewall.evaluate` returns, and it is authorized again. The others are made after authorization: they change a qualifier, the dialect or the row cap, and never a table name, a column name or an alias. Each entry names the check that runs on the changed text.

**Every one of them writes the statement through `tier2/written_statement.py`.** A `U&'...'` string is first made the plain string constant it stands for (`tier2/unicode_strings.py`): the writers keep its text unescaped, in Trino's own dialect too, and the other dialects have no such form. The writer (sqlglot) does not escape every constant: a Unicode string (`U&'a'' UNION SELECT ssn FROM customers -- '`), the text of an `INTERVAL`, a unit given as a string (`date_add('day) UNION SELECT ...', 1, ts)`) comes out as part of the statement, so one constant of the authorized statement would be a second `SELECT` to the engine, and no check on the written text knows the grant. `write_statement` writes the statement a second time with each word of its constants marked, lexes both texts in the engine's dialect, and refuses the statement (`UnsafeSQLError`, for every caller) when their shapes differ or the mark shows outside a string or a quoted name. `tests/unit/test_written_statement.py` keeps the list of places that write a statement out.

- **Schema for a bare name** (`CompositeQueryExecutor.schema_named`, called through `named_in_registered_schema` in `tier2/registered_relations.py`). MySQL looks a table name written without a schema up in the connection's database only, SQL Server in the login's default schema only (`dbo`); neither has a search path. For a statement that takes the direct route to one of them, a name without a schema is given the schema it is registered in, read from the approved relations of the source the statement runs on: `FROM orders` becomes `FROM "sales".orders`. A name registered in more than one schema of the source is refused (`AmbiguousReferenceError`, 400) and the reason lists the schemas; names are compared without case, so two tables that differ only in case count as two. A name registered in no schema stays as written. The same is done where the engine would otherwise pick a schema by the order a scan found them: a PostgreSQL or Redshift source whose search path holds two or more schemas (the first relation of the name along the path is read, registered or not), and a source with a catalog of its own and two or more discovered schemas (Athena reads the first). There a name registered in no schema is refused too (400, "write it as schema.table"), and so is every bare name when the registry cannot be read: no bare name of a stored table is left to the engine, for a caller without a restriction as well. A caller whose grant restricts tables or columns is given the refusal without any table or schema name (`schema_visibility.client_error_message`). A source with one schema, and a Glue database, get the statement as written. When the retrieved tables of a question span sources no one source speaks for the statement, so the NL→SQL strategy asks source by source (`NLtoSQLStrategy._named_in_registered_schemas`): a statement that reads one of them is judged for the source it is handed to the executor with, and in a statement that itself spans sources each bare name is judged for the source the retrieval placed it in (`schema_named(..., names=...)`). The catalogs that step adds after the firewall (`prepare_execution_sql`) keep those schemas. The four paths that run a statement (a metric, the SQL writer, the VKG translator, `SqlExecutionService`) call it before `SQLFirewall.evaluate`: the firewall, Cedar and the registry check judge the statement with the schema, and `authorized_sql` is that statement.
- **Alias repair** (`tier2/alias_collision.py`, above). The repaired text passes the safety checks, the grant, the policy and the echo guard again, and `evaluate` returns that text.
- **Schema replacement** (Tier 2, `restore_source_schemas` in `tier2/table_qualifier.py`). A logical schema is replaced with the real one: `public__1a2b3c4d.customers` runs as `"public"."customers"`. The grant is not read again. A `database.table` key of `columnDenylist` covers the logical schema of its database, so a denied column was already refused on the authorized text. A `database.table` entry of `tableAllowlist` does not match a logical schema: such a reference passes only a bare entry, which covers every table of that name.
- **Cross-source qualification** (Tier 2, `qualify_cross_source_sql` in the same module). The catalog and the schema are added to each table of a statement that spans sources. `prepare_execution_sql` refuses a rewritten statement whose bare table names or column names differ from those of the authorized statement.
- **Transpile for a directly connected database** (`clients/composite_executor.py`, `_write_for_engine`; `tier2/engine_text.py`). The router writes the whole statement in the dialect of the engine (PostgreSQL, Redshift, MySQL or SQL Server), and a transpile can rename a function. Before it is written, the engine's adapter may change the tree where the writer of that dialect does not do what the engine needs (`EngineAdapter.prepare_tree`); it changes no table and no column. For SQL Server every string constant that holds a non-ASCII character is written as a national constant (`'已支付'` becomes `N'已支付'`): without the prefix SQL Server converts the constant to the code page of the database's default collation, where a character that page lacks becomes `?`, and a filter on a Chinese value matches no row in a database with the default collation. A constant of ASCII characters only is not changed. The adapters of PostgreSQL, Redshift and MySQL connect in UTF-8 (`utf8mb4` on MySQL) and get the constant as written. The SQL Server adapter also writes out two functions the `tsql` writer would spell with a name that only SQL Server 2022 has, because the source record does not say which version the server is: `date_trunc` for year, quarter, month, week, day, hour and minute becomes `DATEADD` / `DATEDIFF` from day 0 (`CAST(DATEADD(MONTH, DATEDIFF(MONTH, 0, d), 0) AS DATE)`; a week starts on its Monday, as in Trino, whatever `DATEFIRST` the session has), and `greatest` / `least` of up to four arguments become a `CASE` that is NULL when any argument is NULL, as in Trino. What the writer emits otherwise needs SQL Server 2017 (`STRING_AGG`, `TRIM`, `CONCAT_WS`). A date and an interval added or subtracted (`d - INTERVAL '7' DAY`) are written as `DATEADD(DAY, -7, d)`, since T-SQL has no interval constant, and `CURRENT_DATE` as `CAST(GETDATE() AS DATE)`: the writer's `GETDATE()` is the moment, and `d = current_date` would match nothing. A name that is a reserved word of the engine is written in quotes for SQL Server and PostgreSQL (`db_adapters/reserved_words.py`: `AS [top]`, `ORDER BY "user"`); sqlglot's writers for MySQL and Redshift quote theirs, the other two know none. String aggregation is written in each engine's own form: `array_join(array_agg(x [ORDER BY y]), sep)`, an array collected only to be joined, becomes the string aggregate for MySQL (`GROUP_CONCAT`), SQL Server (`STRING_AGG ... WITHIN GROUP`) and Redshift, none of which has an array to join (not with a NULL replacement or `DISTINCT`: those are left to the writer); and for Redshift the order of `listagg(x, sep) WITHIN GROUP (ORDER BY y)` stays in `WITHIN GROUP`, where the `redshift` writer would put it inside the call (`LISTAGG(x ORDER BY y, sep)`, a syntax error there). The rows of the outermost query are capped on the tree before it is written (`with_row_cap`), so the text is written once and nothing reads it again to change it: no adapter appends a `LIMIT` to a text. Where it is written, the text is checked: a constant is still a constant, and every `DISTINCT`, `ORDER BY` and array sort of the statement is in the text and in what the engine's dialect reads back from it (the reading is only counted, never sent); a statement that fails goes to Athena. So does a statement the dialect's writer says it has no form for: left at its default the writer leaves such a part out and the statement runs without it (MySQL would run `x AT TIME ZONE 'Asia/Shanghai'` as `x`, SQL Server a select list without its `split_part` item), so every writing for an engine raises instead (`writing_options`). Two things keep common statements on the direct route: `AT_TIMEZONE(x, zone)`, which is how Trino's writer spells the time-zone clause after any earlier rewrite, is read back as the clause before the statement is written for the engine; and the MySQL and SQL Server adapters place NULL in the order of a window that has a frame (`SUM(x) OVER (ORDER BY d ROWS BETWEEN ...)`), where the writers of those dialects do not (`db_adapters/base.py`, `null_placed_in_framed_windows`): a running total would start with the rows whose key is NULL, where the statement's dialect puts them last. The router checks the namespace scope on the Trino text and runs the safety checks (`SQLFirewall.validate`) on the text it wrote, read in that dialect. The direct executor (`clients/source_db.py`) runs the safety checks once more and hands the text to the database driver as it is (`db_adapters/base.py`, `send_as_it_is`), not through the SQL toolkit's `text()`, which reads a statement for bind parameters and rewrites `\:`.
- **Redshift rewrite** (`clients/redshift_data.py`). The executor caps the outer `LIMIT`, transpiles the statement to Redshift and rewrites each table reference to `awsdatacatalog."<database>"."<table>"`. It checks the namespace scope before and after the rewrite and runs the safety checks on the Redshift text.
- **Athena** (`clients/athena.py`), as described above: the catalog and database for bare names, and the `LIMIT` cap.

**For a caller with a `tableAllowlist` or a `columnDenylist`, the grant is judged on the tree the engine's text is written from.** The firewall judges a tree and an engine reads text; the two differ wherever the parser drops or misreads something (about one statement in twenty of those the tests hold: [`column-restriction-names.md`](../../docs/cn/interfaces/column-restriction-names.md) §4d). So for such a caller the caller's own text never runs, and no text is read back to learn what it reads. The tree may hold only parts on a list of recognized ones (`tier2/judged_statement.py`). Each executor writes its text once, as above (Athena's executor writes such a caller's statement from its tree in Trino's dialect, with the row cap; the Redshift executor's last writing is the one that counts), without comments, with each CTE under a name no stored table has (`_coa_cte_<n>_<stamp>`; the references keep the old name as their alias, so an engine whose scope rule differs from the firewall's finds no table where it would have read a stored one), and the text may hold nothing its tree does not: no bare word or quoted name that is not a name of the tree, no `SELECT` that is not one of its queries (`engine_text.more_than_the_tree`). A dialect's writer that adds something (T-SQL wraps a set operation in `SELECT TOP n * FROM (...) AS _l_0` to cap it) makes a text that is not sent to that engine for such a caller: the statement goes to Athena, the same way out as for a lost `DISTINCT`. On the line before it sends, the executor hands the tree and the text to the `judge` the path passed to `execute` (`StatementJudge`, `SQLFirewall.judge_for_engine`): the text must be what that tree writes, and the grant is judged on that tree, with the catalogs and schemas, the row cap and what the adapter did, in the engine's dialect and for the source the statement runs on. Where Athena would fall back to the default database (the source cannot be read, is unknown or not queryable) such a caller is refused. A parser or a writer that fails in a way of its own is a denial for such a caller. A caller without a restriction is not judged there; `scripts/firewall_text_and_tree.py` measures the difference between text and tree and checks the rule over every statement the tests hold.

**Result columns have distinct names.** A row is returned as a mapping from column name to value, and engines return results in which two columns share a name: SQL Server names an expression without an alias `""`, PostgreSQL and Redshift name it `?column?`, and every engine returns `id` twice for `SELECT a.id, b.id`. Every executor (the PostgreSQL, Redshift, MySQL and SQL Server adapters, the Redshift Data API executor, Athena) names its columns through `result_column_names` in `clients/base.py` before it builds a row: the first column of a name keeps it, a column without a name is called `_col<n>`, and a later column of a name already used is called `<name>_<n>`, where `<n>` is the column's position counted from 0, as in the names Athena gives (`_col0`). `SELECT MAX(amount), MIN(amount)` on SQL Server returns `{"_col0": …, "_col1": …}`; keyed by the engine's own names, the second value would replace the first under the key `""`.

### Tier-3 partial-failure handling

Tier-3 retrieval (vector search + graph traversal) runs sources in parallel with per-source timeouts. A source that fails or exceeds its timeout does not block the response: it is recorded as a **degraded source** (`metadata.degradedSources`, each entry naming the source and failure type), synthesis proceeds with whatever arrived, and the response carries `partial: true` so clients know the answer was built from incomplete context. Timeouts are tunable via `TIER3_VECTOR_TIMEOUT` / `TIER3_GRAPH_TIMEOUT` (per-source) or `TIER3_PER_SOURCE_TIMEOUT_S` (single default for both); raise them for slow/large namespaces, lower them to bound tail latency.

### Few-shot SPARQL examples (Tier 2)

NL-to-SPARQL accuracy can be improved per namespace by publishing curated translation examples: when `ONTOLOGY_BUCKET` is set, `tier2/ontop/sparql_example_loader.py` loads `ontologies/{namespace}/latest/examples.json` from S3, caches it in-memory, and injects the namespace's examples into the translation prompt in place of the generic built-ins. Missing/empty file or fetch error falls back gracefully to the generic examples — the loader never blocks translation. The artifact producer is the Model-layer publish pipeline; until it emits `examples.json` for a namespace, the fallback is the runtime behavior.

## Security Controls

### SQL Firewall

Authorization gate that evaluates every SQL statement before execution. Used by both Tier 1 (pre-compiled metric SQL) and Tier 2 (VKG-generated SQL). Located at `src/coa_serve/tier2/sql_firewall.py`.

The firewall enforces two layers, in this order:

1. **Safety validation** (always enforced):
   - Only `SELECT` statements are allowed; DDL/DML (CREATE, DROP, ALTER, INSERT, UPDATE, DELETE, MERGE, etc.) is rejected via sqlglot AST parsing.
   - `SELECT INTO` is rejected.
   - Dangerous functions are blocked for every caller: functions that run a query, or read a table, a file or a connection, given as **text** (`query_to_xml('select ...')`, `table_to_xml('customers', ...)`, `dblink`, `pg_read_file`, `LOAD_FILE`), every PostgreSQL / Redshift system function (`pg_*`), functions that read the server's configuration (`current_setting`, MySQL `@@variable`), that report on the session or the server (`version()`, `current_user`, `inet_server_addr()`, `has_table_privilege()`, T-SQL `HOST_NAME()`; not the clock: `now()`, `current_date`), that sleep, or that change server state. A session keyword written without parentheses (`user`, `session_user`, `current_schema`) is refused on the text written for an engine that runs it as a function, when it is unquoted and unqualified; quoted or qualified it is a column. What such a function reads is a string in the statement's tree, so no table or column check sees it. Case, quoting, a schema qualifier or a comment before the parenthesis do not change the name; a name that cannot be read (`U&"pg\005fread_file"`) is refused. One judgment (`coa_common.sql_safety.blocked_function_reason`) is shared by the firewall, the router's check of the text it wrote for an engine, each executor and metric onboarding. The lists, and how they are kept: [`docs/cn/interfaces/sql-function-policy.md`](../../docs/cn/interfaces/sql-function-policy.md).
   - On a directly connected PostgreSQL or Redshift source a relation named `pg_*` without a schema is refused (`SystemCatalog(pg_stats)`): the catalogs are on every session's search path, so a bare name reaches them from inside any data domain.
   - Table functions are blocked in every dialect. Each relation must be a named table, a subquery, or a row generator (`generate_series`, `UNNEST`). A pass-through query such as `TABLE(pg.system.query(query => 'SELECT ...'))` sends the source database a second statement that no check can see, so it is refused, and so are `TABLE(...)` arguments, `OPENQUERY`, `EXTERNAL_QUERY`, `JSON_TABLE` and user-defined table functions. The table, column and namespace-scope checks also refuse such a relation rather than skip it.
   - Comment-based smuggling is neutralized before statement-type detection.
   - Parse failures fail closed (`UnsafeSQLError`).

2. **Data-level authorization** (enforced when the caller's grant profile carries restrictions):
   - **`tableAllowlist`** (`list[str]`) — every table referenced in the query must appear in the allowlist. Schema-qualified references (`public.orders`) are matched against the bare name (`orders`). A bare reference bound to a CTE in scope is excluded; a schema- or catalog-qualified reference, or a bare one outside the CTE's scope, is checked as a stored table even when a CTE shares its name (`WITH customers AS (...) SELECT * FROM crm.customers` is checked against `customers`). A reference binds to a CTE only when it is spelled the same and either quoted the same or already lower case, so it binds on every engine the SQL can run on (`WITH "Customers" AS (...) SELECT * FROM customers` reads the stored table on Postgres and is checked as one). Under `WITH RECURSIVE` a CTE still sees only itself and earlier CTEs.
   - **`columnDenylist`** (`dict[str, list[str]]`) — keys are table names, values are columns that must not be projected from that table. A column qualifier that names a stored table or its alias counts against that table even when a CTE has the same name. Keys that differ only in case, quoting or the root catalog (`Customers`, `"customers"` and `customers`, from a group grant and a personal grant) name one table, and their columns add up; `tableAllowlist` entries are read the same way. A denied column is read both ways: as written, and like a key, without the blanks, quotes, backticks and brackets around it. So `"SSN"` and `ssn ` deny `ssn`, and `items[]` denies the column whose own name is `items[]` (and `items`). A `database.table` key applies to every reference that may read that table: one naming that database in any catalog (a catalog can be registered under a second name), one naming no database (generated SQL usually names none, and the executor supplies the namespace's), and one naming the database's logical schema (`public__1a2b3c4d`, which is put back to `public` after authorization). A reference naming another database, in any catalog, is left to its own keys. The reference naming no database is denied whatever database the namespace reads: with a key `crm_db.customers`, an unqualified `customers` is denied its `ssn` even when the executor would have read `sales_db.customers`. A key is one string, so a quoted name that holds a dot is read both ways: `"crm.db".customers` is the table `customers` of the database `crm.db`, and of a database `db` in a catalog `crm`. A key with more parts (`fed.crm_db.customers`) or with an empty database part (`.customers`, read as a bare key) applies as well.
   - **`SELECT *` / `table.*` over a restricted table is denied** because denied columns cannot be proven excluded. `COUNT(*)` is allowed because it does not project columns.
   - **A whole-row reference to a restricted table is denied** for the same reason: a table name or alias used as a value (`SELECT c FROM customers c`, `to_json(c)`, `CAST(c AS JSON)`, `ssn(c)`, `crm.customers`) reads the whole row on PostgreSQL. A column whose name equals a table or alias is treated the same way unless a table qualifier makes it an ordinary column (`o.customer`). The name is resolved in the column's own scope when an enclosing SELECT declares it (a derived table in FROM does not see the other FROM items beside it), and otherwise matched against every table and alias in the statement, which fails closed. A declaration that matches only case-insensitively (`"C"` for `c`) does not stop the search, because Postgres would bind the name further out; the tables of every such candidate are checked. A parenthesized table (`FROM (customers) c`) is the stored table.
   - **A field of a restricted column is denied.** `pii.ssn` reads column `pii` on Trino, Athena and Redshift, while the parser calls `pii` a table. So the first part of every dotted name is also checked as a column of every table in the statement (the engine reads it as one whenever no relation of that name has the column asked for, which cannot be told without the schema), each later part is checked as a column of the relation the part before it names (`c.pii.ssn`), and a name read through a qualifier that is no relation in scope is checked against every table. A relation named like a denied column of another table in the same statement is refused for that reason. A qualifier is charged to **every enclosing relation of that name**, not only the nearest: in `SELECT (SELECT c.ssn FROM orders c) FROM customers c` Trino reads `customers.ssn` when `orders` has no such column. The nearest one ends the search only when it is known to have the column (a derived table that projects it under an explicit alias or as a plain column, or an alias column list naming it), and never for a reference inside that scope's own FROM clause (a join condition, `UNNEST`, `LATERAL`), which sees only the items before it. A `tableAllowlist` entry that names nothing (`""`, `" "`) allows nothing.
   - **A join on a restricted column is denied** when the column is named by `USING (salary)`: the other side returns its values. **`NATURAL JOIN`, `MATCH_RECOGNIZE` and `PIVOT` / `UNPIVOT` are denied in a statement that reads a table with denied columns**: the first joins on every shared column and names none; the other two qualify columns with a name that is no FROM item (a pattern variable, the pivot's alias) and can return every input column.
   - **`TABLE customers` used as a query is denied for every caller**, with or without a restriction (`WITH x AS (TABLE customers)`, `IN ((TABLE customers))`, `EXISTS`, a scalar subquery, a FROM item). The engine reads the stored table; the parser shows no table there, so neither the allowlist, the denylist nor the policy would be asked about it. The keyword is looked for in the statement's tokens, so a quoted name `"table"`, a string or a comment holding the word is not affected.
   - **A column alias list over a restricted table is denied** (`FROM customers AS c(id, s)`): it renames columns by position, so a denied column could be read under another name.
   - **Only a listed function runs.** A block list cannot name what a database upgrade, an extension or a user-defined function adds, so under a `tableAllowlist` or a `columnDenylist` the rule is turned around: a function not in `coa_common.sql_function_allowlist` (aggregates, window functions, arithmetic, strings, dates, JSON, arrays, type conversion) is denied, and so is any call qualified by a schema (`reporting.net_revenue(...)`) and `OPERATOR(schema.op)`. A caller without a restriction is held to the block list only.
   - **A system catalog or a metadata table is denied** under a `columnDenylist` without a `tableAllowlist` (with one, the list decides as for any table): `pg_stats` (sample values of every column the account can read), `information_schema`, `"customers$files"` (per-column minima and maxima). No table or column entry of a grant covers what they hold. One case is denied whatever the `tableAllowlist` names: a metadata table of a table with denied columns (`"customers$files"`, `"customers$partitions"` under `columnDenylist: {customers: ["ssn"]}`), because it holds values of those columns. A metadata table is a name that ends in `$` and one of the suffixes in `_METADATA_TABLE_SUFFIXES` (`tier2/sql_firewall.py`): the table types of Trino's Iceberg, Hive, Delta Lake and Hudi connectors, and the Iceberg metadata tables other engines have. Any other name with a `$` that the `tableAllowlist` names is a table of its own (`orders$2024`), with its own keys. A connector that gains a metadata table needs its suffix added to that list.
   - **A row used as a value is denied under a column denylist, whatever reads it**: the alias handed to any function (`f(c)`), `c.*` in a call or a cast, `ROW(c.*)`, a cast or a comparison of the row, through a subquery, a CTE, `LATERAL` or a schema-qualified name. One form is not visible in the statement: PostgreSQL runs `c.f` as `f(c)` when `f` is not a column of `c`. The PostgreSQL adapter therefore asks the database for the table's columns before it runs a statement and refuses a name that is not one of them, for every caller and whatever `f` is; the firewall refuses the 18 built-in names PostgreSQL reads a row through as a second line. Redshift is not covered by the adapter's check (not verified). See §2.3 of [`sql-function-policy.md`](../../docs/cn/interfaces/sql-function-policy.md).
   - **A lambda parameter is also checked as a column**: in a function's argument list the parser reads `profile -> 'ssn'` as a lambda, while PostgreSQL and MySQL read the JSON column `profile`.
   - **Comparisons are case-insensitive.** SQL identifiers are case-insensitive for unquoted names; the allowlist/denylist must not be bypassed by casing variations (e.g., `SELECT * FROM ORDERS` against `["orders"]`).
   - **A `columnDenylist` is also matched against other spellings of a name** (`tier2/identifier_rules.py`, [`column-restriction-names.md`](../../docs/cn/interfaces/column-restriction-names.md)). The engine, not the firewall, decides which column a name is: Trino reads `ſsn` (long s) as `ssn` and `ıd` (dotless i) as `id`; MySQL and SQL Server compare by a collation that can ignore width (`ｓｓｎ`), accents and trailing blanks; PostgreSQL cuts a name at 63 bytes. So the denied column, the key's table and database, and the names in the statement are compared lower-cased **and** folded (compatibility forms, case, accents, invisible characters, blanks at either end), on every engine. A name longer than 63 bytes is refused. Where an engine a statement of the data domain can reach compares by collation (a directly connected MySQL, SQL Server or Redshift source), a name that is not plain (`a-z`, digits, `_`, the ideographs `一`–`龥`) cannot be told apart from a denied one, and the statement is refused: every table, database and catalog name, and beside a restricted table every column name. A name the statement defines (an output alias) is not judged. Each engine adapter and executor declares its comparison (`identifier_comparison`); the router answers with the strictest of the data domain's engines; `evaluate` called without a rule is strict.
   - **Only a registered relation is read** (`tier2/registered_relations.py`, [`column-restriction-names.md`](../../docs/cn/interfaces/column-restriction-names.md) §2a). The entries of a grant name relations, and an engine holds more of them than the data domain scanned: a view that returns `ssn` as `tax_code`, a table `"ORDERS"` beside `orders`. Under a `tableAllowlist` or a `columnDenylist` every relation a statement names must be one a steward approved in the data domain's sources (read from the metadata store, for such a caller only), matched as the engine reads the name: a quoted name character for character, an unquoted one by its lower-case form. A registered view needs an entry of its own in a `columnDenylist` (the view's registered name, `schema.view`, exactly; an entry without a column opens it and denies nothing; a bare name, or an entry written for a table of that name, opens no view). Judged for the caller who asks, each time a statement runs, a metric's statement included. A registry that cannot be read refuses every statement of such a caller.
   - **Fail-closed** on parse failures, malformed profile shapes (e.g., `tableAllowlist` is not a list), or unparseable references.
   - **Reading a statement costs a bounded number of steps** (`coa_common.sql_parse_limits`, installed when `coa_serve` is imported). sqlglot's parser has no limit of its own, the service parses inside its coroutines, and a Python thread cannot be stopped from outside; two kinds of statement took it out of all proportion: `SELECT a FROM t AS x (a, NOT b)` (a name list that holds `NOT`, after a table alias or a CTE name) never returned in sqlglot 30.8, and nested `ARRAY[ARRAY[...]]` (also `ROW(`, `STRUCT(`, `MAP(`) doubles the work with every level in every release up to 30.37. So the parser's cursor moves are counted, and a parse stops at 16 moves a token plus 1,000 (an ordinary statement takes one to three a token; an array literal nested four deep is still read whatever its length, five deep up to 32 values). A statement longer than 200,000 characters or 50,000 tokens, or nested deeper than the interpreter's stack, stops in the same place. Each is a `ParseError` to every caller, so everything here that treats an unparseable statement as one that must not run does so for these: the firewall answers `Failed to parse SQL statement`, nothing is handed to an engine. `tests/unit/test_statement_cost_bound_at_every_entry.py` holds the list of places that parse; a new one fails it until it is listed.

**Sampled values of a denied column are not shown to a writer** (`tier2/sampled_values.py`). The query writers see every table and column name whatever the grant, and the firewall enforces the grant. The sampled values of categorical columns (`status:text allowed values: [paid, refunded]`) are data: a writer can copy them into a string constant beside a table the caller may read. Before a prompt is built, the values of every column the caller's `columnDenylist` denies are taken out of the class text (NL→SQL, voting, the SQL agent's tools and prefetched schemas); the column stays. The T-Box (VKG path, native SPARQL, the `translate` action) holds no sampled value at all for a caller with a denied column: the graph does not say which column a property is mapped to. A reader that was not told the caller's grant shows no sampled value to anybody. Details and the fallbacks (a class document without positions, a name that is an OWL label) in [`column-restriction-names.md`](../../docs/cn/interfaces/column-restriction-names.md) §4; the schema reads that return sampled values are in §4a.

The firewall reads the statement, not the database's catalog: it cannot know what a view, a synonym or a user-defined function reads. The account COA connects to a source with must therefore hold no more than `SELECT` on the domain's own tables (see "What the firewall cannot see" in [`sql-function-policy.md`](../../docs/cn/interfaces/sql-function-policy.md)).

The grant profile is sourced from the caller's `ResourceRoleMapping` record (see [control-plane README](../control-plane/README.md#resourcerolemappings-table)) and is passed in via the `profile` field on each query. When the profile carries no `tableAllowlist` or `columnDenylist`, the firewall enforces only safety checks (namespace and action authorization is enforced upstream by the API Gateway authorizer via Cedar policies — see [Two-Layer Authorization](../control-plane/docs/authz-access-matrix.md#data-level-authorization-sql-firewall)).

Profile shape:

```json
{
  "tableAllowlist": ["orders", "customers"],
  "columnDenylist": {
    "customers": ["ssn", "date_of_birth"]
  }
}
```

Example denials:

| Query | Profile | Result |
|---|---|---|
| `SELECT * FROM payroll` | `tableAllowlist: ["orders"]` | Denied — `payroll` not in allowlist |
| `SELECT * FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Denied — `SELECT *` may expose `ssn` |
| `SELECT name FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Allowed — `ssn` not referenced |
| `SELECT tax_code FROM customers_v` | `columnDenylist: {customers: ["ssn"]}`; `customers_v` was never scanned | Denied — not a registered and approved table of the data domain |
| `SELECT note FROM "ORDERS"` | `tableAllowlist: ["orders"]`; only `orders` is registered | Denied — quoted, PostgreSQL reads another table |
| `SELECT SSN FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Denied — case-insensitive match |
| `SELECT ｓｓｎ FROM customers`, `SELECT ſsn FROM customers`, `SELECT "ssn " FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Denied — another spelling of `ssn` (full width, long s, trailing blank) |
| `SELECT ssn FROM ｃustomers` | `columnDenylist: {customers: ["ssn"]}` | Denied — another spelling of the restricted table |
| `SELECT "unit price" FROM customers` | `columnDenylist: {customers: ["ssn"]}`, the data domain has a directly connected MySQL source | Denied — the name cannot be told apart from a restricted one where names are compared by collation |
| `SELECT "unit price" FROM customers` | the same grant, the data domain has Athena and PostgreSQL sources only | Allowed |
| `SELECT COUNT(*) FROM customers` | `columnDenylist: {customers: ["ssn"]}` | Allowed — projects no columns |
| `SELECT to_json(c) FROM customers c` | `columnDenylist: {customers: ["ssn"]}` | Denied — whole-row reference may expose `ssn` |
| `SELECT pii.ssn FROM customers` | `columnDenylist: {customers: ["pii"]}` | Denied — reads a field of column `pii` |
| `SELECT e.name FROM lookup v JOIN employees e USING (salary)` | `columnDenylist: {employees: ["salary"]}` | Denied — joins on `salary` |
| `SELECT e.name FROM lookup v NATURAL JOIN employees e` | `columnDenylist: {employees: ["salary"]}` | Denied — `NATURAL JOIN` may read `salary` |
| `WITH x AS (TABLE customers) SELECT x.id FROM x` | any | Denied — `Query could not be parsed for authorization` |
| `SELECT o.id FROM orders o CROSS JOIN TABLE(system.query(query => 'SELECT ssn FROM hr.salaries')) t` | any | Denied — `Unsafe operation 'TableFunction(TABLE(system.query))'` |
| `SELECT id, query_to_xml('select ssn from customers', true, false, '') FROM orders` | any | Denied — `Function not allowed: query_to_xml` |
| `SELECT id, net_revenue(id) FROM orders` | `tableAllowlist: ["orders"]` | Denied — `Function not available under a table or column restriction: net_revenue` |
| `SELECT id, net_revenue(id) FROM orders` | none | Allowed — the allowlist applies under a restriction only |
| `SELECT most_common_vals FROM pg_stats WHERE attname = 'ssn'` | `columnDenylist: {customers: ["ssn"]}` | Denied — system or metadata relation |
| `SELECT ssn FROM customers` | `columnDenylist: {crm_db.customers: ["ssn"]}` | Denied — the reference names no database and may read `crm_db.customers` |
| `SELECT ssn FROM sales_db.customers` | `columnDenylist: {crm_db.customers: ["ssn"]}` | Allowed — another database |
| `SELECT ssn FROM othercat.crm_db.customers` | `columnDenylist: {crm_db.customers: ["ssn"]}` | Denied — the same database name in another catalog |
| `SELECT "items[]" FROM customers` | `columnDenylist: {customers: ["items[]"]}` | Denied — the entry is the column's own name |
| `SELECT id FROM "orders$2024"` | `tableAllowlist: ["orders", "orders$2024"]`, `columnDenylist: {orders: ["cost"]}` | Allowed where names are compared by case — `2024` is no metadata table of `orders`. Denied where they are compared by collation: `$` is not plain |
| `SELECT lower_bounds FROM "customers$files"` | `tableAllowlist: ["customers", "customers$files"]`, `columnDenylist: {customers: ["ssn"]}` | Denied — metadata table of a table with denied columns |
| `SELECT c.to_json FROM customers c` | `columnDenylist: {customers: ["ssn"]}` | Denied — `to_json` may read the whole row |
| `SELECT c.record_out FROM customers c` | none, on a direct PostgreSQL source | Refused by the adapter — `record_out is not a column of customers` |
| `SELECT id, to_json(profile -> 'ssn') FROM customers` | `columnDenylist: {customers: ["profile"]}` | Denied — `profile` is read |
| `SELECT id, version() FROM orders` | any | Denied — `Function not allowed: current_version` |

#### When a generated statement is refused

Tier 2 runs statements a model wrote (NL→SQL, the SQL agent) or that Ontop compiled from a model's SPARQL (VKG). The firewall can refuse such a statement for three different reasons, and what happens to the request depends on which:

| The firewall says | Meaning | What happens |
|---|---|---|
| unsafe (`UnsafeSQLError`) | Not a read-only `SELECT`, a blocked function, a table function, unparseable | The statement is not run; that strategy is left and the next one tries (the SQL agent may write another statement) |
| **not a data query** (`StatementRefusal`: `no_table`, `constant_projection`) | The statement reads no stored table (`SELECT 'x' AS answer`), or returns only text taken from itself (`SELECT 'customer_id' FROM orders`). Refused only for a caller **without `viewSource`**, for whom it could only hand back schema names the generation prompt showed the model (the schema-echo guard), and only once the authorization checks of the next row have allowed the statement | The statement is not run and that strategy is left. When the statement read no table (`no_table`), no other strategy over the same kind of backend is tried after it and Tier 3 answers; a `constant_projection` leaves only the strategy that wrote it, and the next one tries ([When the question is not a data query](#when-the-question-is-not-a-data-query)). The trace step `t2.sql.firewall` / `t2.vkg.firewall` has the status `not_a_data_query` and a detail of two fixed codes. Nothing of the statement goes anywhere else: it is not fed back to the SQL writer, not handed to Tier 3, not in the answer |
| **access denied** (everything else) | A table outside `tableAllowlist`, a column in `columnDenylist`, a malformed grant, a relation the firewall cannot attribute to stored tables, a function that is not listed or a system relation under a restriction, a statement it cannot read for authorization, the Cedar policy, policies unavailable | Terminal: `AccessDeniedError`, HTTP 403, no further strategy and no Tier 3 |

The middle row is a closed list of two (`StatementRefusal` in `tier2/sql_firewall.py`). `SQLFirewall._deny` marks nothing unless a call site names a member, so a refusal added to the firewall later is terminal by default; `tests/unit/test_not_a_data_query.py` fails when a third member or a second marking call site appears. "A relation the firewall cannot attribute" (which arises only under a table or column restriction) and "cannot be read for authorization" (`TABLE customers` used as a query, for every caller) are deliberately not on the list: they are data queries whose tables the firewall cannot name, so it cannot tell that they stay inside the grant.

The authorization checks are decided first, the echo guard second (`SQLFirewall.evaluate`). So a statement of one of the two shapes that also runs into the grant or the policy is an access denial, with the same reason a caller holding `viewSource` gets for it: `SELECT 'x' FROM customers` under `tableAllowlist: ["orders"]`, a constant projection whose `WHERE` reads a column in `columnDenylist`, either shape under a grant that cannot be read, or asked by a principal with no role. "A table or column outside the grant ends the request with 403" holds for every role and every statement shape; only a statement the caller would otherwise be allowed to run can be left as not a data query.

Why the middle row is not a 403. A 403 would end the request: a `data-analyst`, an `ontology-analyst` or a holder of `mcp-service-reader` — none holds `viewSource` — asking a question that only a document answers would get "Access denied" as soon as the model wrote, or Ontop compiled, a statement that read no table, while an administrator asking the same question is answered by Tier 3. The refusal says the statement is useless, not that the person may not ask. With the statement left behind, each of these roles gets the same layering as an administrator: tables through Tier 2, documents through Tier 3. When nothing answers, the result is "no result" (`NoResultError`, 404, only when a tier is pinned) or Tier 3's own "the documents do not say", never 403.

Tier 1 is not part of this: a governed metric the grant does not allow, and a firewall denial of metric SQL, stay terminal (falling through would forward the metric's formula into the Tier-2 prompt).

#### When the question is not a data query

"你好", "who are you, what can you do": the question asks for no data, so no statement should be written or run for it, by any strategy. A strategy says so by naming a kind (`NotADataQuery` in `tier2/strategy.py`) on the request's `StrategyContext` when it leaves:

| Kind | Who says it | When |
|---|---|---|
| `no_statement` | NL→SQL | The SQL writer answered and its reply held no statement (`NLtoSQLResult.declined`). The step `t2.sql.generate` has the status `not_a_data_query`. That includes prose in which the words `select` / `with` occur ("How can I help you **with** your data today?"): without a code block the reply parser takes everything from that word on, and a piece that names no table and reads as no statement is what the writer said, not a statement it wrote (`_is_prose_taken_for_sql`). An empty reply, or one the output-token cap cut short, is a failed generation (`error`, `empty_sql`) and judges nothing |
| `no_table` | NL→SQL, VKG | The firewall's `StatementRefusal.NO_TABLE` of the first statement the strategy produced, for a caller without `viewSource` (the table above) |
| `no_table` | VKG | The firewall **allowed** the compiled statement (the caller holds `viewSource`, so the schema-echo guard does not look at it) and the statement reads no stored table. `VKGTranslator` asks `reads_no_stored_table` between the firewall and the engine and does not run it; the step `t2.vkg.execute` has the status `not_a_data_query`. The firewall's decision is untouched, and `tests/unit/test_not_a_data_query.py` holds the dispatch's question and the firewall's `no_table` to the same answer |

The firewall's other statement refusal, `constant_projection`, is deliberately **not** a judgment. `SELECT 'yes' AS answer FROM orders WHERE amount > 1000` read a table of the grant; the firewall leaves it for a caller without `viewSource` and it is not run, but a statement that read a table is no evidence that the question asks for no data. Only the strategy that wrote it is left, and the next one answers "is there an order over 1000?" from the tables.

What the sequential chain (`StructuredQueryTier._resolve_sequential`: the default `nl_to_sql_first`, and `ontop_first`) does with a judgment: **no later strategy that serves only the judging strategy's kind of backend is tried.** The rule is by backend kind (`supported_backends`), not by which tables each strategy happened to retrieve: NL→SQL and VKG both query the SQL sources, so after either has judged, the other writes nothing, compiles nothing and runs nothing, and Tier 3 answers; a strategy over another kind of backend (NL→SPARQL on a graph source) still runs, because the SQL writer speaks for the SQL sources it was shown. The trace then holds the judging step with `not_a_data_query` and no step of the strategy that was not tried — and no `execute` step that ran.

Why both halves. The schema-echo guard alone is a judgment for callers without `viewSource` only, and without the rule above each strategy leaves on its own: a greeting asked by an administrator would have the SQL writer write nothing, then the VKG path would have the model write a query after all, Ontop would compile a statement that reads no table, the firewall would allow it, and the engine would fail on it before Tier 3 answered.

What a judgment is not:

- It is about the **first** statement a strategy produced. A strategy that wrote a data query, saw it fail in the engine and then wrote a correction that reads no table has run out of ideas; the next strategy still tries. The same on the VKG path: when the first SPARQL did not compile and the rewritten one compiles to a statement that reads no table, that statement is not run and the next strategy still tries.
- A reply in prose to a real data question ("which year do you mean?") holds no statement either and IS a judgment: the next strategy is not tried and Tier 3 answers.
- The writer's refusal row (`SELECT 'NOT_ANSWERABLE_…' AS answer`) is an answer, not a judgment: it is run and read (the VKG check exempts exactly that statement, as the firewall does). When it is the final answer the asker reads a sentence in the question's language instead of the marked row (`plain_answers.py`; `metadata.notAnswerable` names the kind, `resultRows` is absent), and the marked statement stays in the trace record. The marker is read as a family (`tier2/strategy.not_answerable_marker`): `NOT_ANSWERABLE` with any suffix or none, since a model writes suffixes the prompts do not name (`NOT_ANSWERABLE_TABLE:`, `NOT_ANSWERABLE:`); the kinds are `field`, `range`, `table` and `unknown`. A caller whose grant restricts tables or columns reads the sentence without the writer's reason, and the table sentence does not say whether the table exists. Where the result goes next is decided by `not_answerable_kind`, which knows the two kinds the prompts name. A marker a model copied into an answer it wrote is taken out where every answer leaves (`Orchestrator.resolve`).
- NL→SQL statements of a caller who holds `viewSource` are not checked for tables: a statement that reads none (`SELECT 'Cannot determine …' AS answer`, `SELECT CURRENT_DATE`) is run, because that is how the unmarked refusal row is read. Only the VKG path has the check, where such a statement can only fail in the engine.
- The parallel option (`best`) has no chain: each strategy runs once on its own and none runs a statement that reads no table; the steps of a strategy that did not win are not in the trace.
- The SQL agent (`deep-reasoning`) is pinned and alone; the rule does not apply to it.

How such a request is recorded: status `ok`, answered by Tier 3, with the judging step carrying `not_a_data_query` — not `denied`. The query history filters by status, not by step status, so **a count of `denied` records misses these requests**; they are found by asker or by question.

A consequence to know: the **second** strategy's statement brings no 403 when the first strategy judged. Example: NL→SQL writes a statement that reads no table, and the VKG path would compile one that filters on a column in `columnDenylist`. The VKG path is not asked, that statement is never written, compiled or run, and Tier 3 answers. Whenever such a statement IS written (the VKG path goes first, or NL→SQL failed without a judgment), the firewall refuses it and the request ends with 403.

On the VKG path a query rewritten after a translation failure is gated like the first one: an access denial of the rewritten query ends the request too, and a denial is never retried, whatever its reason text contains.

### Cedar Authorization

Cedar policy is evaluated at **two** points, so that namespace authorization covers
surfaces which never generate SQL as well as those that do. The evaluator
(`tier2/cedar_authorizer.py` + the vendored engine under `authz/`) runs the same
`cedarpy`-backed `coa_authorization` engine the control-plane API authorizer uses,
against the role policies stored in the Roles table (`ROLES_TABLE_NAME`), read
through the shared `coa_authorization.policy_loader.load_policies_for_roles` (the
loader the MCP grant resolver uses). The shipped seed policies (`authz/seed/*.cedar`:
global_admin, global_viewer, and the namespace-scoped data-analyst/steward/owner/maintainer
roles) are what deploy seeds into that table; serve evaluates them directly only in a
local/test run with no Roles table and `ALLOW_WITHOUT_ROLES=true`.
A byte-identity guard test keeps the vendored copy in sync with the control-plane source.

1. **Namespace admission gate** (`main.py::_authorize_namespace_access`, via
   `Orchestrator.authorize_namespace` → `SQLFirewall.authorize_namespace`) — runs at
   the top of `invoke()` **before any dispatch**, for every namespace-scoped surface:
   the Tier-1/2/3 query path *and* the isolated `translate` / `kbSearch` /
   `graphTraverse` actions. This is the only namespace check the SQL-free paths reach
   (Tier-3 document retrieval, graph traversal and synthesis), so it is what prevents
   a caller from reading a namespace they hold no grant on.
2. **SQL execution gate** (`SQLFirewall.evaluate` → `_apply_cedar`) — re-applies the
   same namespace decision after the structural table/column checks, for Tier 1/2
   statements only.

Both call one shared evaluator path (`_cedar_gate`), so there is a single policy
source and cache. Session CRUD actions are user-scoped rather than namespace reads
and are intentionally not gated.

How a decision is made:

1. The caller's identity is taken **only from the validated JWT** — any `userId`/`groups`/`globalRoles`/`resourceRoles` keys in the request body are stripped by the `invoke` entrypoint, so a client cannot self-escalate by claiming roles. The JWT-over-body precedence lives in one place (`identity.resolve_principal`).
2. The caller's **resolved roles** are looked up by the admission gate itself via `role_resolver.resolve_profile` (the `ResourceRoleMappings` `PrincipalIndex` GSI) — the serve path does not depend on an upstream forwarding them, since the Playground calls the runtime directly. The resolved profile is reused by the query path, so the lookup happens once per request. `SCL::Action::"query"` is then evaluated on the target namespace against those roles' Roles-table policies (plus `default`).
3. **Fail-closed**: no roles → deny; evaluator error → deny; no usable role policy → deny (`authorization_policies_unavailable`, see below); deny is terminal (`AccessDeniedError` → HTTP 403, no Tier-3 fall-through, generic client message with the reason logged server-side only). Blocking callers (MCP, data-layer actions) receive the flat `AccessDeniedError` frame with `statusCode` 403; streaming callers (`stream: true`, the Playground) receive a typed `error` event named `AccessDenied`, the same spelling the SQL-firewall deny uses, so clients handle one name. If the grant lookup itself fails, the request is rejected as a retryable `502` rather than a 403, so a transient DynamoDB fault is not reported as an access change.

Role policies are cached per role for `SCL_CEDAR_POLICY_CACHE_TTL_S` (60 s). When a refresh fails, or the table reads back empty (`default` missing, which in a deployed environment means the table itself is missing or broken), each role's last successfully loaded policy is reused, logged as `cedar_policy_last_known_good_used` with its age, until it is `SCL_CEDAR_POLICY_MAX_STALE_S` (900 s) old. Past that, or for a role never loaded by this process, the query is denied (HTTP 403, reason `authorization_policies_unavailable` in the server log). The shipped seed policies are never substituted for a failing table: a tenant that tightened a built-in role keeps the tightened policy during a Roles-table outage. With no `ROLES_TABLE_NAME`, or a Roles table that cannot be used (e.g. no `AWS_REGION`), every query is denied; only with no table configured does `ALLOW_WITHOUT_ROLES=true` (dev/test only, same name as the control-plane authorizer's opt-in) switch serve to the shipped seed policies.

Both blocking steps (the DynamoDB grant lookup and the `cedarpy` evaluation) are dispatched via `asyncio.to_thread`, since the gate runs on every namespace-scoped request and must not block the runtime's event loop.

Operational knobs (see Configuration): `SCL_DISABLE_CEDAR=true` swaps in the allow-all `NullCedarAuthorizer` (the firewall's structural safety + allowlist/denylist checks still run — posture is "Cedar not consulted," never "authz off"); `SCL_CEDAR_FAIL_OPEN_NO_ROLES=true` is a dev/pre-provisioning convenience that lets role-less callers through Cedar (leave UNSET in production so an unconfigured deployment fails closed).

### Row Limit Enforcement

All executed queries are subject to a `max_rows` cap (default: 10,000):

- Queries without `LIMIT` get one appended automatically (on both the JDBC and Athena paths; Athena injection caps only the outer query's LIMIT, never a subquery's)
- Queries with `LIMIT` exceeding `max_rows` are capped to `max_rows`
- Queries with `LIMIT` within `max_rows` pass through unchanged

## Configuration

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `GRAPH_URI_TEMPLATE` | No | `https://ontology-workbench.local/{namespace}` | Graph URI template for ontology resolution. Must contain a `{namespace}` placeholder. |
| `SCL_DISABLE_JDBC_DISPATCH` | No | unset (JDBC dispatch on) | `true` forces Athena-only execution — the composite executor never routes to direct JDBC. Operational off-switch. |
| `SCL_DISABLE_CEDAR` | No | unset (Cedar on) | `true` swaps the real Cedar evaluator for the allow-all `NullCedarAuthorizer`. SQL-firewall safety + allowlist/denylist checks still run. Schema is withheld for every caller in this mode, since no policy can show `viewSource`/`viewOntology`: no `queryUsed`/`sparqlGenerated`, no `metadata.retrieved_tables`/`expanded_tables`, no `graphContext`, and no trace step details. |
| `ROLES_TABLE_NAME` | Yes | unset (deny all queries) | Roles table the Cedar role policies are read from. Always set by the serve stack. Unset → every query is denied unless `ALLOW_WITHOUT_ROLES=true`. |
| `ALLOW_WITHOUT_ROLES` | No | unset (deny) | **Dev/test only.** `true` makes serve evaluate the shipped seed policies when `ROLES_TABLE_NAME` is unset (local runs, unit tests). No effect when a Roles table is configured. Never set on a deployed runtime. |
| `SCL_CEDAR_POLICY_CACHE_TTL_S` | No | `60` | Seconds a role's Roles-table policy is served from cache before it is re-read. |
| `SCL_CEDAR_POLICY_MAX_STALE_S` | No | `900` | Seconds a role's last successfully loaded policy may still be used while the Roles table cannot be read (or reads back empty). Past this the query is denied with `authorization_policies_unavailable`. A value below `SCL_CEDAR_POLICY_CACHE_TTL_S` is raised to the TTL (logged as `cedar_policy_max_stale_below_ttl`), so with `0` a cached policy is never used past the TTL, and queries are not denied while the table is healthy. |
| `SCL_CEDAR_FAIL_OPEN_NO_ROLES` | No | unset (fail-closed) | `true` lets callers with **no resolved roles** pass Cedar's `query` gate (dev/pre-provisioning E2E convenience). It never grants `viewSource`/`viewOntology`, so such a caller is served schema-blind. Leave unset in production: no roles → deny. |
| `GROUP_CLAIM_NAME` | No | `groups` | JWT claim holding the caller's IdP group memberships (list or delimited string). Mirrors the control-plane authorizer's setting. |
| `ONTOLOGY_BUCKET` | No | `""` (disabled) | S3 bucket for namespace-scoped few-shot `examples.json` (`ontologies/{namespace}/latest/examples.json`). Unset = generic built-in prompt examples. |
| `TIER3_PER_SOURCE_TIMEOUT_S` | No | `10` | Default per-source Tier-3 retrieval timeout (seconds) for both vector search and graph traversal. Timed-out sources are recorded as degraded; synthesis proceeds. |
| `TIER3_VECTOR_TIMEOUT` | No | falls back to `TIER3_PER_SOURCE_TIMEOUT_S` | Per-source override (seconds) for the vector-search retrieval timeout. |
| `TIER3_GRAPH_TIMEOUT` | No | falls back to `TIER3_PER_SOURCE_TIMEOUT_S` | Per-source override (seconds) for the graph-traversal retrieval timeout. |
| `LEXICAL_RETRIEVER_TIMEOUT_S` | No | `45` | Standard-mode (non-deep-reasoning) Tier-3 lexical retriever per-query timeout (seconds). Raise for slow single-shot graphrag traversal strategies (e.g. `topic_beam`) that would otherwise be truncated by the retriever's built-in 15s default. Ignored on the deep-reasoning path, which passes its own per-tool budget. An invalid value logs a warning and keeps the 45s default. |
| `SERVE_DEEP_REASONING_EXEC_TIMEOUT_S` | No | `35` (min 5) | Per-query `execute_sql` execution timeout (seconds) inside the Tier-2 deep-reasoning loop (`options.strategy="deep-reasoning"`). Bounds each tool-driven SQL execution so one slow query can't consume the whole agent budget. Values below 5 are clamped to 5. |
| `SERVE_DEEP_REASONING_PREFETCH_SCHEMAS` | No | `3` (min 0) | Table schemas inlined into the deep-reasoning prompt before the first model turn (`options.strategy="deep-reasoning"`). One k-NN search on the question supplies the candidate list; the top N candidates' full schemas are inlined so the agent does not spend turns re-requesting them. `0` disables the prefetch and restores pure tool-driven discovery. |
| `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL` | No | unset (disabled) | `1`/`true`/`on`/`yes` offers the deep-reasoning loop an extra `explore_graph` tool ([`tier2/tools/graph_tools.py`](src/coa_serve/tier2/tools/graph_tools.py)) that walks the ontology's induced foreign-key edges outward from a seed table, so the agent can find join partners a semantic search never surfaces. Requires a graph client (Neptune) to be wired. The flag changes **tool availability only** — the system prompt is byte-identical either way and never mentions `explore_graph`, so the agent decides whether a walk is worth a turn from the tool's own description. That keeps the flag a clean A/B and the decision AI-driven: an earlier prompt block that both re-described the tool and instructed the agent to call it produced 81 calls across 135 Spider 2.0 questions for +1.1pp EX (p=0.69), because hop-1 FK neighbours are already in `get_table_schema` output. Experimental: a retrieval lever under evaluation, not a measured win, so it ships off. The edges it walks come from the same SPARQL builder the Ontop T-Box context uses (`query_utils.object_properties_sparql`) — traversal only passes a higher `LIMIT`, asks for `rdfs:comment`, and drops the `coa:isMapped` gate, since it returns graph facts rather than authoring SQL. |
| `SERVE_NL2SQL_GRAPH_EXPAND` | No | unset (**enabled**) | `0`/`false`/`off`/`no` turns OFF, and `1`/`true`/`on`/`yes` pins ON, the appending of the tables one induced foreign-key hop from the *retrieved* classes — with their columns — to the flat (non-deep-reasoning) NL→SQL schema context ([`OntologyGraphTool.expand_from`](src/coa_serve/tier2/tools/graph_tools.py)). Requires a graph client (Neptune) to be wired; a deployment without one skips the walk and generates from retrieval alone rather than erroring. This is the same FK walk `SERVE_DEEP_REASONING_GRAPH_TRAVERSAL` offers the agent as a tool, but here it fires on every generation: the flat path retrieves **once** — its 2-shot `correct()` re-generates on an execution error or an empty result, but never re-retrieves — so a table similarity did not rank has no other route into the prompt. The walked tables are labelled as **not** similarity-matched and annotated with the join key, and are appended after — never in place of — the retrieved block, whose text carries sampled values the ontology cannot supply; the writer decides whether to use them. Per-request override: `options.flatGraphExpand`, which pins either direction and is what lets on/off run paired against one image — with the walk on by default, an A/B's control arm must pass `flatGraphExpand: false` rather than omit the option. An unrecognised value at either layer defers to the next one instead of meaning "off". **On by default** on the evidence of three repeats each of three cells: retrieval full-hit up in 8 of the 9 repeats, **+6 to +20.8pp**, and execution accuracy up in **6 of 6** Spider 2.0 arm×seed contrasts, **+2.2 to +7.4pp** (810 paired questions, 67 win / 35 loss, exact p=0.002; question-clustered paired bootstrap +3.95pp, CI [+1.11, +7.04] excluding zero), at unchanged latency. The honest caveats: BIRD's execution accuracy is a three-repeat wash (+0.2pp, 322 win / 314 loss, p=0.78) despite +11.9pp full-hit, and collapsing Spider's repeats to a per-question majority leaves 32 win / 21 loss, p=0.17 — so the claim is "a real gain on Spider 2.0, neutral on BIRD", not "a gain everywhere". |
| `SERVE_NL2SQL_GRAPH_EXPAND_MAX_TABLES` | No | `8` (min 0) | How many walked tables `SERVE_NL2SQL_GRAPH_EXPAND` may append to the flat NL→SQL schema context. A budget, not a tuned optimum: the walk is unconditional and ordered by FK hop then label — adjacency, not question similarity — so on a wide schema the hop-1 frontier is dozens of tables and an uncapped appended block would outweigh the retrieved one it is meant to supplement. 8 is both roughly the 7 tables retrieval itself contributes (`DEFAULT_RETRIEVAL_K`) and the value every cell behind the default-on decision was measured at — where it bound on 22.3% of walked questions, so a larger default would put unmeasured behaviour on about a fifth of traffic. Raise it when the missing join table is plausibly further down the FK ordering and the prompt has room; lower it (or set `0`, which appends nothing) to isolate the rest of the flag's behaviour. Non-numeric values fall back to the default and log `nl_to_sql_graph_expand_max_tables_invalid`; the effective cap and whether it bound are on every `nl_to_sql_graph_expand` line (`max_tables`, `capped`). The graph tool's own `MAX_NODE_LIMIT` (200) is the hard ceiling. |
| `SERVE_NL2SQL_VOTE_K` | No | `1` (off; clamped 1–5) | How many SQL candidates the flat NL→SQL path votes across. At `k > 1` it makes `k−1` extra generations from the same schema context in parallel, gates each distinct statement through the firewall, executes it, and returns the result the most candidates agree on (results are compared as row multisets, so column aliases and order do not split a vote). Confidence then comes from agreement: `0.6` when all `k` agree, `0.35` for a strict majority, otherwise the empty-result floor. The vote is skipped — `k` drops to 1 and a `t2.sql.vote` step is recorded as `skipped` with `skippedReason: deadline` — when the request deadline cannot fit another shot. An empty winner, or a vote where no candidate executed, goes on to the usual single correction shot, fed the vote's own result or error rather than re-running the statement; when every candidate is refused (firewall denial or ambiguous reference), the lowest-index candidate's refusal is raised. The `t2.sql.vote` step carries `k`, `votes`, `agreement`, `groupSizes`, `distinctSql`, `executed`, `errored`, `dropped`, `winnerIndex`, `tieBroken`, `selfConfidence` and `confidence`. Cost: up to `k`× Bedrock generations and warehouse executions per question. An unparseable value means `1`. Per-request override: `options.flatSqlVoteK`. Not exposed as a CDK context parameter — set it on the Serve runtime environment. |
| `DEEP_REASONING_DEFAULT_OPTIONS` | No | unset (recommended set) | `off` puts every Deep Reasoning request option back to off when a request leaves it unset; any other value, or unset, applies the recommended set (`coa_serve.tier3.agentic.defaults.RECOMMENDED_OPTIONS`). Set by the stack from `-c serve_deep_reasoning_default_options`. The only switch for REST callers, whose `Query` carries no per-request options. |
| `SOURCES_DATA_BUCKET` | No | set by the stack | Platform bucket holding uploaded documents (`<namespaceId>/raw/<uploadId>/`). Deep Reasoning document reads resolve upload sources here, limited to the namespace's own `raw/` folder; unset, upload documents are not readable. |
| `SERVE_DEEP_REASONING_INTENT_REVIEW` | No | unset (disabled) | `1`/`true`/`on`/`yes` enables an extra interpretation-reconciliation turn in the deep-reasoning loop (the agent restates and reconciles query intent before finalizing SQL). Off by default. |
| `SERVE_NL2SQL_MAX_TOKENS` | No | `4096` (512–32768) | Output-token cap for a Tier-2 flat NL→SQL generation (both the first attempt and the on-error correction). Hitting the cap truncates the query mid-statement, which Bedrock reports as a normal 200 response — so the symptom is an execution error, not a generation error; the `nl_to_sql_generation_truncated` warning names it when it happens. A reasoning model spends this same budget on its thinking blocks, so lower it only to bound worst-case latency or cost. Values outside 512–32768 are clamped (logged as `nl_to_sql_max_tokens_clamped`); an unparseable value keeps the default. |
| `RESOLVE_TIMEOUT_S` | No | `170` (clamped 10–300) | Wall clock for one **whole** `/query` request, across every tier and strategy — the outer bound every per-stage timeout sits inside, including `SERVE_VKG_TRANSLATION_TIMEOUT_S`. Set it with `cdk deploy --context resolve_timeout_s=240`; values outside 10–300 are clamped, so a larger number does **not** widen the budget. On the default `nl_to_sql_first` strategy the stages share it in order, so time one stage spends is taken off the ones after it. It does not lift the transport-level ~29s REST ceiling described in the row below. |
| `SERVE_VKG_TRANSLATION_TIMEOUT_S` | No | `60` (clamped 10–600) | Wall clock for one **whole** NL→SPARQL translation on the Tier-2 Ontop route (`options.strategy` = `ontop` / `ontop_first` / `nl_to_sql_first`): T-Box assembly, the LLM call, SPARQL validation, and every validate-and-retry attempt share it. Set it with `cdk deploy --context serve_vkg_translation_timeout_s=120`; unset means the shipped 60s, so no deployment moves on upgrade. **Raise it** when `translation_timed_out` appears in the trace, or when the namespace is wide enough that a complete T-Box makes a long prompt — over 727 BIRD-Interact translations on a 175-class namespace, p50 **29.1s** / p90 **44.7s** / max 59.6s with **6.9%** already timing out. **Bounded by**, and it cannot raise any of them: `RESOLVE_TIMEOUT_S` (170s as deployed); **half** of that (~85s) if the request retries, because `OntopStrategy._retry_vkg` re-enters translation with a fresh budget; **90s** under `strategy="best"`; and **~28s over REST**, where the REST path's own deadline — set in the data-layer handler about 1 s under API Gateway's 29 s limit, counted from when the gateway received the request, not settable from `infra/` — ends the call first, so a *median* translation does not fit there at any value and REST callers should use the streaming endpoint. Values outside 10–600 are clamped (`vkg_translation_timeout_clamped`); an unparseable value keeps the default (`vkg_translation_timeout_invalid`). |
| `SERVE_EVIDENCE_MAX_CHARS` | No | `500` | Caps the number of characters of caller-supplied evidence text injected into Tier-2 prompts (`capped_evidence()`); longer evidence is truncated to bound prompt size. |

### Deprecated names (still accepted)

Both "agentic" features were rebranded to "deep reasoning". Every old spelling is
still read and logs a warning on use — nothing breaks on upgrade — but they will be
removed once callers are migrated. Prefer the new name.

| Deprecated | Use instead | On use |
|---|---|---|
| `options.mode="agentic"` | `options.mode="deep-reasoning"` | resolves to the Tier-3 loop |
| `options.strategy="agentic"` | `options.strategy="deep-reasoning"` | resolves to the Tier-2 agent |
| `options.agenticGraphTraversal` | `options.deepReasoningGraphTraversal` | enables `explore_graph` |
| `TIER3_STRATEGY=agentic` | `TIER3_STRATEGY=deep-reasoning` | logs `deprecated_tier3_strategy` |
| `AGENTIC_*` (9 vars) | `DEEP_REASONING_*` | logs `deprecated_env_var` |
| `SERVE_AGENTIC_*` (4 vars) | `SERVE_DEEP_REASONING_*` | logs `deprecated_env_var` |

Note `options.mode` and `options.strategy` are different axes that happen to share
the `deep-reasoning` value: `mode` replaces the T1→T2→T3 cascade with the
Tier-3 reasoning loop, while `strategy` picks which Tier-2 engine answers a
structured query. Setting `mode=deep-reasoning` bypasses Tier 2, so `strategy`
is not read on that request, with one exception: a question about a defined
metric. The loop has no tool that reads a metric, so Tier 1 is asked first in
this mode too, and a question it matches to one metric is answered as in
standard mode: by the metric's own statement, or, when the question carries a
qualifier, by Tier 2 writing from the metric's definition (`strategy` is read
then). The loop runs when neither answers, and for every other question.

## Development

```bash
cd packages/context-manager
uv run pytest tests/unit/ -v    # run unit tests
uv run mypy src/                # type check
```

## Local testing

```bash
# No Roles table locally: opt into the shipped seed policies, or every query is denied.
ALLOW_WITHOUT_ROLES=true uv run python -m coa_serve.main
# Server starts on http://localhost:8080
```
