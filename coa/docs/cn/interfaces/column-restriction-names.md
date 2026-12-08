# Interface: how a column restriction is matched, and what it keeps out of a prompt

Consumer: whoever grants access to a data domain with a `columnDenylist`, whoever registers a data source,
whoever adds an engine adapter, and operators who upgrade. Code:
`packages/context-manager/src/coa_serve/tier2/identifier_rules.py` (how names are compared),
`tier2/sql_firewall.py` (where the grant is applied), `tier2/sampled_values.py` (what a writer's prompt
holds), `tier2/written_statement.py`, `tier2/engine_text.py` and `tier2/judged_statement.py` (what an engine
is handed),
`packages/ontology-engine/src/coa_ontology/catalog/ingest.py` (what the index stores), and the
`columnRestricted` flag of `libs/common/src/coa_authorization/schema_visibility.py`.

Status: **implemented and tested at the unit and adapter level, against the real parser, the real firewall
and the real policy evaluation. No statement of this file about a database engine was run on that engine:
§5 lists the cases to run on Athena, PostgreSQL, Redshift, MySQL and SQL Server.** The cases of §2a
are V1–V14 of §5.

## 1. The gaps this closes

A grant can carry `columnDenylist: {"customers": ["ssn"]}`. The values of such a column could
reach the caller four ways: the two below, the schema reads of §4a, and the text an engine is handed
(§4b).

**Another spelling of the name.** Lower-casing the names of the grant and of the statement with Python's
`str.lower()` and comparing the results is not enough. The statement is written to the engine as it
is, and engines decide by other rules which column a name is:

| Engine | How it compares two names | A name that reads `ssn` or `id` there, and is not `ssn` or `id` after `str.lower()` |
|---|---|---|
| Athena / Trino | lower-cases the name, then Java's `equalsIgnoreCase` | `ſsn` (long s), `ıd` (dotless i) |
| PostgreSQL | bytes, after lower-casing the ASCII letters of an unquoted name; a name is cut at 63 bytes | a name of 64 bytes or more whose first 63 are the denied column's |
| MySQL, SQL Server | the collation of the server or the database: it can ignore case, accents, width, kana type, trailing blanks, and characters it has no weight for | `ｓｓｎ` (full width), `"ssn "`, `İd`, `ssń`, `ssn` followed by a character the collation does not know |

**Sampled values in a writer's prompt.** A data source scan samples the values of categorical columns
(`status: paid, refunded`). They are stored with the ontology and go into the prompt of a query
writer (`status:text allowed values: [paid, refunded]`), so the model writes correct filter literals. A
writer can copy what it is shown into a string constant, beside
a table the caller may read (`SELECT count(*), 'gold, silver, vip' AS note FROM orders`): the statement
names no denied column and passes the firewall. So the values a prompt holds follow the caller's grant (§4).

The writers see the whole **structure** (every table and column name) whatever the
grant, and the firewall enforces the grant before a statement runs. Values are data.

## 2. How a name is compared

For a caller whose grant carries a `columnDenylist`, each name is compared in three readings. They add up:
a statement that any of them denies is denied.

1. **Lower-cased.** A denied column and a key are also read without the blanks, quotes,
   backticks and brackets around them (`"SSN"`, `ssn `, `[ssn]`).
2. **Folded** (`fold_identifier`): compatibility forms become their plain characters (full width, ligatures,
   the long s), case is folded (`ß` is `ss`), accents and other marks are dropped (`İ` is `i`), the dotless
   `ı` is `i`, invisible characters are removed, blanks at either end are cut. Applied to the denied column,
   to the key's table and database, and to the names in the statement, on **every** engine. It is wider than
   what any one engine does: a column `résumé` is denied by an entry `resume` also on PostgreSQL, where the
   two are different columns.
3. **Plain, or not comparable.** Where an engine compares by collation, no fold can be shown to cover what
   the collation equates. There a name is only compared when it is **plain**: letters `a-z`, digits and the
   underscore, and the ideographs `一` to `龥` (the block every collation version has known since Unicode
   1.1), as written. A statement of a restricted caller that holds any other name is refused:
   - a name of a table, database or catalog that is not plain (it may be a restricted table);
   - beside a table the grant restricts: a column name that is not plain;
   - a grant whose key is not plain closes every table to such engines, and a grant whose denied column is
     not plain closes that table.

   A name the statement defines (an output alias such as `AS "总金额（元）"`, a table alias, a CTE's name) is
   not a reference and is not judged; a reference to it is.

A name longer than 63 bytes is refused on every engine.

Not plain, for example: a blank or punctuation inside the name, `$`, an accented letter, a letter with a
stroke (`ø`, `đ`, `ł`: an accent-insensitive collation reads the base letter), `æ`, full-width forms, kana,
Hangul, Cyrillic, Greek, an ideograph outside the block above.

The denial reasons are `Access denied to column(s): <table>.<name as written>` for readings 1 and 2, and
`Access denied: a name in the query cannot be told apart from a restricted one on a data source that
compares names by collation` (or the two variants for the grant's own names, or `... is too long to compare
...`) for reading 3. All are access denials: they end the request with 403 on every path.

## 2a. Which relations a restricted caller reads

A grant's `columnDenylist` and `tableAllowlist` name relations. An engine holds more relations than a data
domain ever scanned. Two examples, on Athena and PostgreSQL:

- a view beside a restricted table, `SELECT id, name, ssn AS tax_code FROM customers`, never scanned. No
  entry of the grant names `customers_v`, so a check by the grant's entries alone lets a caller with
  `columnDenylist: {customers: [ssn]}` read `tax_code`, `ssn` and `*` from it: through a metric the caller
  wrote, through a metric the data domain's owner wrote (the right to query is enough), through the MCP
  `query` tool;
- on PostgreSQL, a table created as `"ORDERS"` beside the registered `orders`. Compared in lower case,
  `tableAllowlist: [orders]` lets `SELECT note FROM "ORDERS"` run, and PostgreSQL reads the other table.

So a caller whose grant carries a `tableAllowlist` (an empty one too) or a `columnDenylist` reads
**only relations the data domain registered and a steward approved**: the tables of its sources' scans whose
review status is `APPROVED`. Every relation a statement names is checked, wherever it stands (a FROM item,
a join, a subquery, a CTE's body, a branch of a set operation, a scalar or `EXISTS` subquery, `LATERAL`).
The check is made in `SQLFirewall.evaluate`, for whoever asks, each time a statement is about to run: a
metric is judged for the caller who asks for it, not for who wrote it or when it was cached. Serve reads the
registry from the metadata store (`clients/relation_catalog.py`), for a restricted caller only. A caller
without a restriction is not checked, and nothing is read for it.

**How a reference is matched** (`tier2/registered_relations.py`). The engine decides which relation a name
is, so a reference matches a registered relation only where no engine served here reads it as another one:

| Reference | Matches a registered name when |
|---|---|
| quoted (`"Orders"`) | it is that name, character for character. PostgreSQL keeps a quoted name as written |
| unquoted, engines compare `BY_CASE` (§3) | its lower-case form is the registered name. Trino lower-cases the whole name and PostgreSQL its letters A–Z; a name the two would lower-case differently (`ÉCOLE`) matches nothing. No unquoted name reaches a relation registered with a capital |
| unquoted, an engine compares `BY_COLLATION` | it is the registered name, written in lower case. MySQL on a case-sensitive file system reads `Orders` and `orders` as two tables |
| a schema written as the VKG path's logical token (`public__1a2b3c4d`) | the schema before the token matches |
| names a catalog (`cat.schema.table`) | the catalog is the one of the source that registered the relation (compared without case, as Athena does) |
| `schema.table` | the relation is registered in every source the name can resolve in: the source the statement runs on when the caller names one (a metric's `dataSourceId`), else every source of the data domain that has such a schema. Glue databases of the root catalog are one space; a directly connected database and a source with a catalog of its own are each their own |
| `table` | the relation is registered in **every** schema of the source's search path (`discoveredSchemas`, and each schema a scan found a table in). PostgreSQL takes the first schema of the path that has the name, and nothing here can tell that an unregistered `staging.report` does not come before `public.report`. With one schema this is the schema's own table. With several, a statement that comes through the product never reaches this row with a bare name: the router has given the name its registered schema, or refused it, before the firewall reads the statement (below, "Before the judgement") |
| holds a dot inside a name, or is longer than 63 bytes | never |

**Before the judgement.** On a source where the engine would look a bare name up in more than one schema, the
schema it reads would depend on the order of the schemas a scan found: a PostgreSQL or Redshift source whose
search path holds two or more schemas, a source with a catalog of its own and two or more discovered
schemas. There, and on MySQL and SQL Server (which look in one fixed place), the router gives every table
name written without a schema the schema it is registered in before the statement is judged
(`CompositeQueryExecutor.schema_named`), for every caller, restricted or not: registered in one schema of the
source the statement runs on, that schema is written in front (`FROM report` becomes `FROM "public".report`);
registered in two or more, or in none where the engine would pick, the request ends with 400
(`AmbiguousReferenceError`, "write it as schema.table") and nothing runs. A caller whose grant restricts
tables or columns, and one without `viewSource`, is given a text that names no table and no schema. So a
restricted caller asks about a registered table by its bare name, in natural language too, and an unregistered
relation of the same name in another schema is never the one that is read. A source with one schema, and a Glue
database, get the statement as written. A question whose retrieved tables span sources is judged source by
source: each bare name for the source the retrieval placed it in, also when the statement itself joins tables
of two sources and is given catalogs afterwards (that step keeps the schema). A bare name that the engine the statement runs on may read
as a CTE of the statement and not as the stored table is given no schema: with one in front, that engine
would be handed another statement. For a caller without a restriction the request ends with 400 and the
reason says how to write the name; a restricted caller is refused by the firewall (403), the same whether
the name is a registered table or not (§4e, "A name that is given no schema").

**Twice.** The firewall judges the statement as it was written. Before the statement is handed to an
executor it is matched once more (`refusal_at_run`), as the text and with the source the executor gets: by
then a path may have given its references a catalog and a schema (cross-source qualification from the
retrieval's or the mapping's placement, a logical schema put back) or settled the source to run on (the one
retrieval resolved, else the one the caller named). All five ways to an executor do both.

A source marked not queryable registers nothing: the executors run a statement for it in their default
database. A relation registered with a capital is matched only for a directly connected database, by a
name without a catalog: Athena lower-cases every name, quoted too, and would read its lower-case twin.

A relation registered with a capital in its name or schema is listed by a `tableAllowlist` entry only when
the entry spells it as it is registered (`ORDERS`, `sales.ORDERS`): `orders` lists the lower-case table
alone. Entries for names without capitals are read without case. A `columnDenylist` key covers
both twins (it denies more).

**A registered view.** A view that was scanned and approved is a relation of its own, judged by its own
column names. Which columns of which table it returns is not recorded by a scan, and the firewall does not
read view definitions. So a caller with a `columnDenylist` reads a registered view only when the grant has
an entry for that view: `columnDenylist: {"customers": ["ssn"], "sales.customers_v": ["tax_code"]}`. An entry
with an empty list (`"sales.customers_v": []`) is the grantor's statement that the view returns nothing this
caller may not see; the grant API stores it as written and serve's resolver hands it to the firewall. Without an entry the
statement is refused (403). The reason, which names the view with its schema, is written to the service log
(`sql_firewall_evaluate`, `decision=deny`) and returned to nobody: the caller receives `Access denied` and
nothing else (`exceptions.AccessDeniedError`), through MCP `CM 403: Access denied`, and the query history
stores no step detail for a denied query, for any viewer. A caller with only a `tableAllowlist`
reads the views the list names. A scan records a view as one: a Glue view is stored under Glue's table type
(`VIRTUAL_VIEW`), and the JDBC connectors store `VIEW` (`coa_common.constants.VIEW_FORMATS`).

An entry opens the view it names, and names it one way: `schema.view` as the scan registered the two names,
character for character (`registered_relations.entry_names_view`); the catalog of the view's source may
stand in front (`awsdatacatalog.sales.customers_v`, compared without case), which names that source's view
alone. Nothing else opens a view: not the bare name, not another case, quotes or blanks, not a schema that
begins like it (`sales__eu`). A key is read widely where it denies (`customers` denies on every relation of
that name) and narrowly where it opens, because the two errors differ: an entry written for the table
`customers` must not open a view `reporting.customers`, and one for `sales.orders_v` must not open
`"Sales"."Orders_V"` or `hr.orders_v`. An entry without a catalog names the view of that schema and name in
every source of the data domain that registered one (the console shows such a view once, with its sources).
A reference written without a schema may be read by the engine in any schema of the search path, so it is
accepted only when every registered view it can resolve to is named by an entry: with `customers_v`
registered in `sales` and in `hr`, the entry `sales.customers_v` opens `sales.customers_v` and not the
bare `customers_v`. What the entry denies is applied as for any key.

Any entry of a `columnDenylist` makes its holder a restricted caller, an entry without a column too: serve,
the MCP server and the authorizer (§4a) read "restricted" the same way (a declared `tableAllowlist`, or a
`columnDenylist` with an entry; `coa_authorization.schema_visibility.restricts_data`). A caller whose only
restriction is `{"sales.customers_v": []}` therefore reads registered relations only, and of the registered
views only `sales.customers_v`. A `columnDenylist` without any entry (`{}`) restricts nothing.

**Which views there are.** `GET /namespaces/{namespaceId}/sources/{sourceId}/tables?reviewStatus=APPROVED`
says `isView: true` on every approved relation the scan recorded as a view, read with the same list the
firewall reads; these are the views a restricted caller can be let into. The console's permissions page of
a data domain lists them beside a column denylist that is being written, says for each whether the denylist
opens it, and adds an entry for one on a click. **Which tables a view reads is not recorded** by a scan, for
any engine: neither the listing nor the page can say which views read a restricted table. Every registered
view is listed, each is to be treated as one that may return a denied column under another name, and the
grantor has to read the view's definition in the database before opening it. The grants function itself
does not read the catalog, so the answer of `POST .../grants` does not list views: read the table listing
before writing a `columnDenylist`.

The sampled values of a view follow the same rule (§4): a caller with a `columnDenylist` entry is shown no
sampled value of a view the grant does not name, in the NL→SQL writer's prompt and the SQL agent's table
tools. The registry is asked which of the retrieved tables are views, and under which schemas: a class text
names a table without its schema, so the values of a name are shown only when every registered view of that
name is named by an entry. A table the registry does not know counts as a view no entry can name, and so
does every table when the registry was not asked (the VKG path's writers) or cannot be read. A table the
registry calls a table keeps its values.

Denial reasons, all access denials (403 on every path): `not a registered and approved table of the data
domain: <reference>`, `... of the data source it runs on`, `'<reference>' is not registered in every schema
it can resolve in; name the schema it is registered in`, `'<reference>' can resolve in a data source that
did not register it; name its catalog`, `'<schema.view>' is a view, and the column restriction has no entry
for it ... add an entry named '<schema.view>'`, `the tables registered in the data domain could not be read`.

Fails closed: a call of `SQLFirewall.evaluate` that passes no registry, a source list that cannot be read in
full, a metadata table that cannot be read or is not configured, an asset whose form cannot be read, a
lookup that takes more than 8 seconds. In each case every statement of a restricted caller is refused.

Limits:

- A listing and a review status are kept for 60 seconds. A relation approved now is readable by a restricted
  caller within a minute, and one whose approval was withdrawn stays readable for up to a minute.
- A JDBC relation stored without its kind (its record has no format): a registered view of such a source is
  read as a table until the source is scanned again. The rescan shows the view as changed (its format), and it is
  not readable by a restricted caller until a steward approves it again.
- Materialized views, synonyms and foreign tables are not scanned by the JDBC connectors
  (`information_schema.tables`, `BASE TABLE` and `VIEW`): they are not registered, so a restricted caller
  cannot read them at all.
- A caller **without** a restriction reads what the database account reads.

## 3. Which reading 3 applies: each engine declares it

`IdentifierComparison` has two values: `BY_CASE` (two names whose folds differ are two names) and
`BY_COLLATION`.

| Who declares | Value | Why |
|---|---|---|
| `AthenaQueryExecutor` | `BY_CASE` | Trino's rule. A federated source (MySQL behind Athena) is reached through the column list its connector gave Athena, so the name is resolved by Athena |
| `PostgresAdapter` | `BY_CASE` | bytes |
| `RedshiftAdapter`, `RedshiftDataAPIExecutor` | `BY_COLLATION` | Case R1 of §5 was run on Redshift Serverless, directly and through the Data API: no special character folds to a plain name, so the premise of `BY_CASE` holds there. Redshift also folds a quoted name to lower case and cuts a 128-byte name to 127 bytes (§5, R1). A provisioned cluster was not run, and the declaration stays at the strict rule |
| `MySQLAdapter`, `SqlServerAdapter` | `BY_COLLATION` | the collation decides |

An adapter states its value in its own class (a test fails for one that inherits it). A new engine adapter
must do the same; `BY_COLLATION` is the value for an engine nobody verified.

The firewall judges a statement before the route is chosen, and the executor interface carries no grant
(by design). So the firewall is told the strictest rule of every engine a statement of the data
domain **can** reach: `CompositeQueryExecutor.identifier_comparison(namespace)` reads the domain's sources.
Athena is always possible; a source registered for the direct route adds its engine's rule; a source that
opted into Redshift adds Redshift's. A data domain with only Athena and directly connected PostgreSQL
sources is judged `BY_CASE`. One directly connected MySQL, SQL Server or Redshift source makes the whole
domain `BY_COLLATION`, for every statement of a restricted caller, whichever source it goes to. The rule is
asked only for a grant with a `columnDenylist` or a `tableAllowlist` (§2a matches references by it).

Fails closed: a source list that cannot be read in full, an executor that does not answer, an engine token
without an adapter, and a call of `SQLFirewall.evaluate` that passes no rule are all `BY_COLLATION`.

Known limit: the source list is cached for up to 120 seconds. A direct MySQL source registered into a domain
that had none is judged `BY_CASE` for that long. It is not queryable before its first scan is approved,
which takes longer in practice; not enforced.

## 4. What a writer's prompt holds

Before a prompt is built, the sampled values of every column the caller's `columnDenylist` denies are taken
out, and for a caller with a `tableAllowlist` the sampled values of every table the list does not name.
The table and the column stay, with type, description and synonyms. Denied names are matched as in §2,
readings 1 and 2; a denylist key that names a database covers the table whatever database it is in. A
table is looked up in the list as the firewall looks up a reference: a bare entry covers the table in any
database; an entry that names a database (`sales_db.orders`) covers a text only if the text names that
database too, and the index usually does not, so such a caller is shown no value of that table. A name
in the index that holds a dot is matched whole only: `archive.orders` may be one table called that, which
the firewall does not let a caller with a bare `orders` entry read.

| Where the values were | What reads them | What a caller with a denied column or a table list gets |
|---|---|---|
| The class text of the ontology index (`context_text`) | the NL→SQL writer (also with voting), the SQL agent's `search_tables` / `get_table_schema` and its prefetched schemas | the text without the values of the denied columns and of the tables outside the list. The ingest stores where each column's values block lies in the text (`context_value_spans`, a JSON list of `[column, start, end, physical]`), and the blocks are removed exactly |
| The ontology graph (`distinctValues` of a property) | the SPARQL writer's T-Box: the VKG path, native SPARQL, the `translate` action | **no sampled value at all.** The graph does not say which table and column a property is mapped to (a label may be a display name), so nothing can be matched against the grant |

Fails closed:

- A class text is read through one function (`sampled_values.class_text`), which returns the text with
  values only for a document that was scoped to the caller's grant. A reader that is not told the grant
  gets the embedded text, which never held a value. The same for the T-Box: without a grant no value is
  written. A test finds any other reader of the stored field.
- `physical` in a span says that the table's and the column's names in the text are the ones the R2RML
  maps: the names a grant is written in. The ingest falls back to the OWL label for a class backed by a
  query, a class or property mapped twice, or R2RML it cannot read. Values under such a name are cut for
  **every** caller with a denied column or a table list: the name may stand for any table and column.
- A class document without usable spans (it has none, or its two fields do not fit each other)
  cannot be cut exactly: a value or a comment may hold a comma, a bracket or the words of the block. A
  caller with a denied column or a table list then gets the embedded text of that table: every column name, **no types,
  no primary key, no values**. This holds for every table, not only the ones the grant names, until the
  ontology is ingested again (accepted again), which writes the spans.
- An embedded text that holds values (the ingest never writes one) is cut to the table's name.
- A malformed `columnDenylist` or `tableAllowlist` (the firewall denies every query of such a grant)
  withholds every value. An empty list lists no table.
- A restriction stored on a grant in a shape the grant API does not write (a string set, a string) is
  still a restriction when serve reads the grants: a set or tuple is read as the list it is; any other
  shape is a list without a member (`tableAllowlist`, `allowedMetrics`) or denies every statement
  (`columnDenylist`).

For a caller without a `columnDenylist` and without a `tableAllowlist` nothing is taken out of a prompt.

What else could carry data, and does not: a scan samples nothing but these values (no rows, no
statistics). Graph traversal returns resources, never literals. Document passages are the documents'
text. A metric's definition (its expression, its example questions) is written by whoever manages the
metric and is shown per `readMetric` / `viewSource`; the expression is not shown to a restricted
caller (§4a). Running a metric is judged by the firewall. An engine's error text cannot quote a denied
column: the statement could not name it.

## 4a. The reads that return sampled values

Sampled values also ride on three kinds of schema read. `viewSource` and `viewOntology` are rights to see
names; a `columnDenylist` says which columns' data a caller may not see and a `tableAllowlist` which
tables' data it may, whatever its role, and restrictions accumulate over the grants of a data domain (one
restricted grant restricts, a second role does not lift it). The authorizer therefore says
`columnRestricted` on every `GET` of a source, an ontology, a proposal or a metric: `"true"` when a grant of
the caller on that data domain carries a `columnDenylist` with an entry or any `tableAllowlist`, and
when that is not known. The handlers show sampled values, and a metric's expression, only on an explicit
`"false"`. (The flag's name says column; a `tableAllowlist` and an entry that denies no column count too,
as serve reads the same grant.) A grant may be stored under the token's `sub` as well as under the
e-mail; serve reads both, and the authorizer reads the subject's grants for their restrictions (the roles
it resolves come from the e-mail and the groups).

| Read | A caller with a denied column or a table list gets |
|---|---|
| `GET .../sources/{sourceId}/tables/{tableId}` | the table and every column, no `distinctValues` (of any column: which column a grant means is the firewall's judgment, and this handler makes no second one) |
| `GET .../graph/datatype-property` (and the class and object-property lookups) | the property without its `distinctValues` edges |
| `GET .../graph/class` of a metric | the metric's vertex without its `expressionDialects` edge: a governed metric is a class of the same graph, written by the metric service |
| `GET .../ontologies/{ontologyId}/download` | `403`: the Turtle is one file behind a signed address and cannot be cut per caller |
| `GET .../proposals/{proposalId}` | the proposal with `ontology_url` and `constraints_url` empty and without an inline `constraint_config`; the mapping and the matches hold no value |
| `GET .../proposals` | each proposal without an inline `constraint_config` (a proposal stored with one carries it) |
| `GET .../proposals/{proposalId}/infer-constraints/jobs/{jobId}` | the job with its status, without its `result`, and with a fixed sentence in place of the text of a failure (the text can quote the model's answer) |
| `GET .../induce/jobs/{jobId}` | the job with its status, its counts and its proposal's id, and a fixed sentence in place of the text of a failure (an induction hands the scanned tables, sampled values included, to a model, and the failure can quote the answer) |
| `GET .../metrics`, `GET .../metrics/{name}` | each metric with its name, description, AI context and, per `viewSource` / `viewOntology`, its source table and concepts; `expression` is `{"dialects": []}` |
| `GET .../export-osi` | `403`: the document is every expression of the data domain |
| MCP `list_metrics`, stock and service runtime | the same list as `GET .../metrics`: the MCP server invokes the metric service and says `columnRestricted` itself, from the caller's merged restrictions |

A proposal's constraints hold sampled values at one remove: constraint inference gives the proposal's
Turtle to a model that is asked, among other things, for "enum" constraints, and what the model wrote is
kept with the proposal.

Validation of a proposal (`POST .../proposals/{proposalId}/validate`) runs SHACL shapes over the same
Turtle, and the caller may send its own. The sampled values are taken out of the graph before any
validator runs, for every caller: they are data, no validator judges them, and a shape that targets them
would otherwise quote them in the report.

A metric's expression is text a person wrote, and it can hold a value of a column the caller's grant denies
or of a table the grant does not list (`CASE WHEN ssn = '...'`). Nothing reads an expression for what it
holds, so the rule is the coarse one: a restricted caller gets no expression, of any metric. A caller with
only a `tableAllowlist` is treated the same: the flag is one, and a value of a table the list does not name
is that table's data, as for sampled values. A request to the metric service that carries a schema flag and
no `columnRestricted` gets no expression; one that carries none of the three flags has no authorizer in
front of it (local development) and is answered with expressions.

Serve answers a question a metric matches with the metric's own statement (Tier 1). A restricted caller
gets the rows and not that statement: `query_used` is empty whatever `includeDebugInfo` says, the trace
history keeps no statement for such an answer (the asker reads their own records back). A record holds
what was made for its asker: the writers of an asker without a restriction are handed metric statements
and sampled values, and the answer is the asker's data. So a restricted viewer of somebody else's record
(`getQueryTrace` by someone who may manage the data domain) is shown the question, the route, the status
and the timings, and no `sql`, no `sparql`, no step detail and no answer; their own records they read
whole.

A writer is handed a metric's statement under one rule, so that a metric is one number whoever asks: the
statement is judged for the asker exactly as Tier 1 judges it before running it (the firewall with the
asker's `tableAllowlist` and `columnDenylist`, the registered relations; a template's placeholders bound
to a stand-in constant). A question a metric matches with words left over ("paid revenue last month") is
declined by Tier 1 and goes to the SQL writer, in standard and in deep-reasoning mode. The statement
passes: the writer is told to extend it, as for any caller, and a restricted caller gets the rows and
neither the statement the writer wrote nor the metric's text, in the answer or in the trace history. It
does not pass (it reads a table outside the list, a denied column, a relation nobody registered, or it
cannot be judged): the question is refused as the metric alone is, and no writer is asked, so nobody
answers it with a second definition. The T-Box of the VKG path's prompt names the metrics near the
question; for a restricted caller it names the formula of those that pass the same judgement, and what
the writer then wrote (the SPARQL, the SQL compiled from it) is not handed back either. The translate
action returns the statement itself, so a restricted caller's prompt there names no formula.
A statement serve's writers produced from the tables alone (Tier 2 and 3) is shown per
`viewSource`, having passed the firewall for its asker. A metric's `aiContext` (synonyms, instructions, example questions) is free
text too; it is listed, and it is part of a prompt.

The graph is read in three services, and each has one place that cuts. The ontology reads go through the
proxy function, which takes the edges of `RESTRICTED_GRAPH_PREDICATES` (`coa_authorization.schema_visibility`:
`distinctValues`, `expressionDialects`) out of a vertex lookup; search, the overview and the schema return
names, labels and descriptions and match on names and labels only. The metric service withholds in
`withhold_metric_schema`. Serve reads a metric's statement in the metric resolver only; Tier 1 runs it,
and what leaves the resolver for a writer is judged for the asker first (a test lists the readers). The
graph traversal (`POST .../graph/traverse`, MCP `graph_traversal`, Tier 3) follows edges between IRIs and
returns IRIs, labels and types: no literal of another predicate. No entry runs a caller's SPARQL on the
platform's graph: `translate` returns the text of a query without running it, and the native SPARQL path
runs on a source's own endpoint and refuses a source whose endpoint is the platform's cluster.
`GET .../import-jobs/{jobId}` reports on a file its caller uploaded.

In the console such a person sees a table's columns without the sample-value column filled, cannot
download an ontology file, sees a proposal without its Turtle and its constraints, and sees a metric with a
notice in place of its expressions (and cannot edit it there: saving would write the blank back). During a deployment in which a handler
is updated before the authorizer, nobody is shown sampled values for those minutes (a missing flag
withholds).

## 4b. The text an engine is handed

The firewall judges a parsed statement. On the way to an engine serve writes the statement out again: in
the engine's dialect, with the row cap, with a catalog and a database on each table, with a logical schema
put back. The writer does not escape every constant. Left to itself it writes these as they are:

| Constant | Written as |
|---|---|
| a Unicode string `U&'a'' UNION SELECT ssn FROM customers -- '` | `'a' UNION SELECT ssn FROM customers -- '` in every dialect, Trino's own included |
| the text of an interval `INTERVAL '1'' UNION ... -- ' DAY` | unescaped for PostgreSQL and Redshift |
| a unit given as a string `date_add('day) UNION SELECT ssn FROM customers --', 1, ts)` | a bare word for MySQL, SQL Server and Redshift |

One constant of the authorized statement then becomes a second `SELECT` in the text the engine runs, on every
route (Athena's when the row cap rewrites the statement). The checks on the written text know no grant, so
this would pass a `columnDenylist` and a `tableAllowlist` alike.

So every statement written after authorization goes through `tier2/written_statement.py`. It writes the
statement a second time with each word of its constants marked, lexes both texts in the engine's dialect,
and refuses the statement (`UnsafeSQLError`, for every caller) when the two do not have the same shape or
the mark shows outside a string or a quoted name. A constant of words and blanks only (`'7 days'`) is not
marked. A test keeps the list of places that write a statement out; a new one fails it.

A Unicode string is not left to the writers: wherever a statement is written, for
Trino too, `U&'\4F60\597D'` is first made the string constant it stands for (`你好`), which the writer
of each dialect then escapes like any other (`tier2/unicode_strings.py`). Left to the writers, the other
dialects would be written `'\u4F60\u597D'`, which is `你好` to none of the engines: a filter on it would
match other rows, or none. A string that holds what is no escape (Trino refuses it) is refused for every
caller. A caller with a restriction is refused a statement that still holds a Unicode string when the
firewall reads it (§4d).

What this rests on: that the engine lexes a string as the parser's dialect does. For PostgreSQL that is
`standard_conforming_strings = on` (the default since 9.1). With it off (a role or a database can be set
so) `'x\''` is a closed string, and `WHERE name = 'x\'' UNION SELECT ssn FROM customers -- '`, one constant
to the firewall, runs the union (PostgreSQL 17 with `ALTER ROLE ... SET standard_conforming_strings
= off`). So the direct connection sends `standard_conforming_strings=on` in its startup packet, which
outranks the role's and the database's setting (PostgreSQL 17). Not verified: for Redshift and MySQL the writer
doubles a backslash, which is right when the engine reads a backslash as an escape (§5, W1–W3).

## 4c. What the text holds and the tree does not

For a caller without a restriction Athena is handed the statement's text (with a row cap appended); every
check reads the tree the parser made of it. The two differ where the parser keeps no name, or keeps nothing
(what an engine is handed for a restricted caller is §4d; the refusals of this section stay beside it):

| In the text | In the tree | What the engine does |
|---|---|---|
| `date_trunc(ssn, d)`, `date_add(ssn, 1, d)`, `date_diff(ssn, d, e)` | the unit as a keyword, as for `'day'` | Trino's unit is an ordinary `varchar` argument: the column is read, and a value that is no unit comes back in the error (`'<value>' is not a valid DATE field`) |
| `FLOOR(a, 1, (SELECT max(ssn) FROM customers_v))` | `FLOOR(a, 1)`: an argument the parser has no place for is dropped | is handed the query; today it refuses the call for its argument count |
| `DEFAULT(ssn)`, for a word the parser keeps as a keyword | a column `default` with the output names `(ssn)`: no call, so no function check | reads a call |
| `customers FOR VERSION AS OF 42`, `FOR TIMESTAMP AS OF ...` | the table, with a version | a lake engine answers with the columns the table had then: a column since renamed to a denied name comes back under its old one |
| `CHECKSUM(*)`, any `f(*)` but `COUNT(*)` | a star that is no projection | SQL Server hashes every column of the row |

For a grant with a `tableAllowlist` or a `columnDenylist` the firewall refuses: a statement whose
text holds more `SELECT` keywords than its tree holds queries; a call read as output names; and, beside a
table with denied columns, a denied name (lower-cased or folded, §2) that stands in the text as a word
and not in the tree as a name, a star handed to a function other than `COUNT` / `COUNT_BIG`, and a read
of an earlier version of that table. None of these refusals applies to a grant without a restriction.

The cost: a denied column called like a word of the statement's own syntax that Trino does not reserve
(`date`, `year`, `day`, `value`, `desc`) closes that word beside its table (`CAST(x AS date)`,
`EXTRACT(year FROM d)`, `INTERVAL '1' DAY`, `ORDER BY x DESC`); `year(d)` and `date_trunc('day', d)` are
not affected. A word both Athena and Trino reserve (`group`, `order`, `end`, `left`; their keyword lists)
is never an unquoted column there and closes nothing. A caller with a column restriction cannot read an
earlier version of a table that has denied columns.

## 4d. What runs is what was judged

§4b and §4c each close places where the text an engine reads holds what the judged tree does not.
Measured over every statement the tests hold
(`scripts/firewall_text_and_tree.py`, 16,064 statements, sqlglot 30.8): of the 11,496 the parser reads as
a query, 542 have a name in the text that is no name in what the tree writes back, 7 have a `SELECT` the
tree does not, and 259 cannot be written back as they were read. Checked on a local Trino 484 as a user
without the column: `date_trunc(ssn, created_at)` is refused by the engine's own access control (it reads
the column), where the tree holds no such name.

So for a caller whose grant has a `tableAllowlist` or a `columnDenylist` the caller's text is not what
runs, and no text is read back to learn what it reads. The text an engine is handed is written **once**,
and the grant is judged on the tree it is written from:

1. **The tree holds only recognized parts** (`tier2/judged_statement.py`). A closed list of the parts of a
   statement (other than function calls, which `sql-function-policy.md` lists) whose names, queries and
   values are all children the checks walk, and around which the writer writes only words of the syntax.
   A word kept where a unit of time stands must be a unit (`DAY`, `MONTH`), a number must be a number,
   text a part keeps beside its children must be a keyword, a name without quotes holds letters, digits
   and `_` only (no `$`: an engine with dollar quoting reads `$q$ ... $q$` as one constant). Anything else
   is refused: `Not available under a table or column restriction: <kind of part>`.
2. **One writing** (`tier2/engine_text.py`, `write_for_engine`). The executor takes the tree, lets the
   engine's adapter change it where the engine needs it (`prepare_tree`), sets the row cap on the tree,
   and writes the text in the engine's dialect, without comments. Athena's executor does the same in
   Trino's dialect for such a caller. Nothing reads that text to change it afterwards: no row cap is
   appended to a text, and the direct adapters hand a statement to the database driver as it is
   (`db_adapters/base.py`, `send_as_it_is`), not through the SQL toolkit's `text()`, which reads a
   statement for bind parameters and writes `\:` as `:`, in a quoted name too (`"pii\:ssn"` would be judged
   and `"pii:ssn"` reach PostgreSQL). For every
   caller this also keeps a constant that holds `:word` (`'{"k":1}'`) from failing with "A value is required
   for bind parameter". A statement with bind parameters is refused for a restricted caller; serve
   writes none.
3. **The text holds nothing its tree does not** (`more_than_the_tree`): a constant is still a constant
   (§4b); every bare word and every quoted name of the text is a name of the tree, a unit, or one of a
   short list of words the syntax puts between parts; the text has as many `SELECT` keywords as the tree
   has queries. A dialect's writer adds things of its own: T-SQL caps a set operation by wrapping it
   (`SELECT TOP n * FROM (...) AS _l_0`) and reads `[0]` as a name, MySQL writes a `FULL JOIN` as two
   queries. Such a text is not handed to that engine for such a caller; the statement goes to Athena,
   whose writer adds none of these. That is the way out taken for every caller when the
   written text lost a `DISTINCT` or an order (`tier2/written_meaning.py`), and the two checks stand at
   the same writing: nothing less than was asked, for everyone; nothing more than the tree, for a
   restricted caller. The text read back by the engine's dialect is only counted for the first, and is
   never sent or judged.
4. **The grant is judged on the tree that was written** (`StatementJudge`, `SQLFirewall.judge_for_engine`,
   through the `judge` the path hands to `execute`), on the line before the executor sends: with the row
   cap, the catalogs and schemas, what the adapter did, in the dialect the engine reads and for the
   source the statement runs on. The firewall writes the tree again and refuses when that is not, to the
   byte, the text about to be sent. For the Redshift Data API route, which transpiles and then qualifies
   each table, the tree of the last writing is the one judged.
5. **No default database stands in for a source.** Where the sources cannot be read, the source is unknown,
   not queryable or names no database, Athena runs an unqualified statement in the default database. For a
   restricted caller the statement is refused instead: its names were matched with the relations
   registered in that source.
6. **A parser or a writer that fails in a way of its own** (an `IndexError` on some call forms, a
   `TypeError` writing a call it has no form for) is a denial for such a caller, on every path, not a 500.

Beside this rule: the names an engine reads as a column or a table the tree does not say (`"$path"`,
`_rowid`, `IDENTITYCOL`; a CTE that MySQL reads as the stored table) are §4e.

What the parser dropped is then not in what runs, and what it misread reaches the engine as the misreading
the checks judged: `date_trunc(day, d)` runs as `DATE_TRUNC('DAY', d)`. A caller without a restriction is
not judged there. On Athena that caller's own text runs. On a directly connected engine the
text is the same single writing for every caller: the row cap is set on the tree, so no written text is
read and written a second time. A second writing is another text (`DATEDIFF(DAY, CAST(a AS DATETIME2),
CAST(b AS DATETIME2))` where the first says `DATEDIFF(DAY, a, b)`; MySQL `INTERVAL '-7' DAY` where the
first says `INTERVAL -7 DAY`), and what it says moves with the parser's version.

What it rests on: for each recognized part, that the text the writer of a dialect writes for it is
read by the engine as naming the tables, columns and functions the part holds. That is a statement about
a closed list and one writer per dialect, not about every text a person can write.

The cost, for a restricted caller only. Of 78 ordinary questions (`tests/unit/ordinary_questions.py`:
filters, aggregates, joins, subqueries and CTEs, windows, dates and time zones, strings, arrays, JSON) the
firewall refuses none; Athena is handed all 78; PostgreSQL, MySQL and Redshift 77 each, SQL Server 72, and
the others go to Athena (one array filter written as a subquery, one `FULL JOIN`, four set operations and
two `element_at` on SQL Server). On PostgreSQL 17, MySQL 8.4 and SQL Server 2019 a restricted caller's
statement is handed the same text and returns the same rows as the statement of a caller without a
restriction (`tests/engines/test_restricted_caller_on_engines.py`).

| Refused (403) | Why |
|---|---|
| `MATCH_RECOGNIZE`, `PIVOT` / `UNPIVOT`, `TABLESAMPLE`, a field read through a call (`(f(x)).y`), a value supplied later (`:name`, `?`), a Unicode string `U&'...'` that is still one in the statement the firewall reads (below), a hint | not recognized: written from text the part keeps as words, a constant the writer does not escape, or columns the statement does not name |
| a word that is no unit where a unit stands (`INTERVAL '1' fortnight`), a collation named by a bare word | the writer writes it back as a bare word |
| on SQL Server, a column of another table that is called like a denied column, read in a subquery or a CTE | the T-SQL writer names the output again (`x.ssn AS ssn`), and the check of §4c counts the name once more than the tree holds it |

**A Unicode string that is no longer one when the statement is judged.** The parts are judged in the
statement the firewall is handed, and on some sources that is not the caller's text: where the router gives
a table name written without a schema the schema it is registered in (§2a, "Before the judgement": a directly
connected MySQL or SQL Server source always, a PostgreSQL or Redshift source whose search path holds two or
more schemas, a source with a catalog of its own and two or more discovered schemas), a statement in which it
gives a name its schema is written out again at that step, before the judgement
(`CompositeQueryExecutor.schema_named`, through `write_statement`). That writing makes each `U&'...'` the
string constant it stands for (§4b), so `SELECT COUNT(*) FROM orders WHERE city = U&'\4F60\597D'` reaches the
firewall as `SELECT COUNT(*) FROM "sales".orders WHERE city = '你好'`: the tree holds an ordinary constant and
no Unicode string, and the statement is judged like any other. The text the firewall judged is the text that
goes on to the executor, and its writer escapes that constant like any other (§4b); no text with a `U&'...'`
in it is handed to an engine for such a caller. The same statement with its table written as `sales.orders` is not
written again at that step and is refused (403, `UnicodeString`), and so is every statement with a Unicode
string on a source that gets the statement as written (one schema, a Glue database).

`GROUP BY ROLLUP (...)`, `CUBE` and `GROUPING SETS` directly followed by the row cap: sqlglot 30.8 reads
the `LIMIT` there as one more grouping key, and the service could not read a text capped that way.
So `coa_serve/grouping_keys.py` ends the keys where the next clause begins.

**Keeping the list.** A part is added to `RECOGNIZED_PARTS` only with the answer to: which names, queries
and values does it hold, are they all children of the tree, and what does the writer put around them in
each dialect. After an upgrade of sqlglot, and before a release that touches the firewall, run
`cd coa && uv run --frozen python scripts/firewall_text_and_tree.py`: it measures the numbers above again
and ends with status 1 when a text that would be sent for a restricted caller is anything but its judged
tree written out, or a writing fails in a way that is not turned into a refusal.
## 4e. Names an engine reads another way

Two more places where an engine reads a name as something the tree does not say, which writing the
statement from its tree (§4d) does not close: the name is in the tree, and the engine reads it otherwise.
Both show on SQL Server 2019 and MySQL 8.4, for a login holding exactly what the grant allows.

**A word that stands for a column of the table.** SQL Server reads the bare words `IDENTITYCOL` and
`ROWGUIDCOL` (in any case, also qualified: `a.identitycol`) and the names `$IDENTITY`, `$ROWGUID` as the
table's identity column and its row-GUID column; MySQL reads `_rowid` as an integer primary key; a lake
table on Athena answers `"$path"` and `"$partition"` with the values of its partition columns. To a
check by name each is a column of that name, which no grant denies: with `columnDenylist: {accounts:
[acct_no]}`, `SELECT IDENTITYCOL FROM accounts` returns `acct_no`. So, beside a table with denied
columns, `identitycol`, `rowguidcol`, `_rowid` and every name that starts with `$` are refused (`...is a
column the engine adds to '<table>'`), quoted or not, in every position. A table of the grant without
denied columns is not affected. Tried on the engines and reading no column: 549 keywords of the three
engines as bare column names (only these two words returned table data); `ROWID`, `OID`, `CTID`,
`ROWNUM`, `$ACTION`, `$NODE_ID` on SQL Server, the first four and `IDENTITYCOL` on MySQL. PostgreSQL's `ctid`, `xmin`, `tableoid` answer
with row addresses and transaction numbers, no column value. Not covered, because they are columns with
names of their own that the grant must deny: a computed column, SQL Server's column set for sparse
columns, MySQL's generated invisible primary key (`my_row_id`).

**A CTE, or the stored table of the same name.** A bare table name that a `WITH` of the statement
declares is not checked against the grant: it reads the CTE. The firewall decides that in
`tier2/table_qualifier.py` (`resolves_to_cte`), and the rule is not one engine's scope rule: a name is
taken for a CTE only where **every** engine served binds it to the CTE; anywhere else it is judged as
the stored table (allowlist, denied columns, registered relations). The rule knows three
differences: case and quoting; a later sibling under `WITH RECURSIVE`; and, on MySQL 8.4, an operand
of a set operation that has a `WITH` of its own does not see the CTEs of the set operation's `WITH`.

```sql
WITH payroll AS (SELECT 1 AS id) SELECT 1 AS salary
UNION ALL (WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll)   -- MySQL: the stored payroll
```

PostgreSQL 17 reads the CTE there. Taken for the CTE, the name would give a caller with
`tableAllowlist: [orders]` the rows of the stored `payroll` on MySQL, of a table registered nowhere, or a
denied column of a table shadowed the same way.
So a name inside such an operand (also deeper in it: a subquery, a join) is judged as the stored table
unless the operand's own `WITH` declares it. A rewrite on the way to an engine that would give such a name
a catalog and a schema (`qualifier_tables`: the qualification of a statement that spans sources or schemas,
the rewrite to `awsdatacatalog` names for Redshift) refuses the statement, because the two readings differ and
either choice is another statement on some engine. The step before the judgement that gives a bare name its
registered schema (§2a, `CompositeQueryExecutor.schema_named`) lists names by the same strict rule the
firewall judges by (`real_tables`), and gives a schema only where the engine the statement runs on reads the
stored table: on MySQL a registered table name in such an operand is given its schema there, and with a
schema it is the stored table to every engine; a name the engine may read as the CTE (on SQL Server the
name in such an operand is one) is refused like the rewrites above ("A name that is given no schema", below). What the rule is measured against: 42 shapes of "where
the name stands" (operands with and without parentheses and a `WITH`, each set operation, derived tables,
scalar / `IN` / `EXISTS` subqueries, `LATERAL`, CTE bodies before and after the declaration, `WITH
RECURSIVE`, the recursive part, another case), each run on PostgreSQL 17, MySQL 8.4 and SQL Server 2019
with a stored table and a CTE that answer differently (`tests/engines/test_names_an_engine_reads_another_way.py`):
in none does the firewall take for a CTE a name an engine reads as the stored table. It is stricter than
these three engines in three shapes (such an operand inside a derived table or a CTE body, where MySQL
does read the CTE declared further out; another case of the name), which refuses a restricted caller a
statement that would have been safe. The rule is a list of the differences found, not a model of each
engine: an engine or a version not run here (Athena's Trino, Redshift, MariaDB, MySQL 9) may hide a CTE
somewhere else.

**Each CTE under a name no stored table has.** So that a difference nobody found is no read of a stored
table, a restricted caller's statement is written with every CTE renamed (`tier2/engine_text.py`,
`with_cte_names_of_their_own`, at the one writing of §4d, on every route):

```sql
WITH paid AS (SELECT id FROM orders) SELECT paid.id FROM paid                       -- as asked
WITH _coa_cte_1_2f0b8f37fa AS (SELECT id FROM orders)
SELECT paid.id FROM _coa_cte_1_2f0b8f37fa AS paid                                   -- as the engine is handed it
```

The name is `_coa_cte_<n>_<ten hex digits of the statement>`, lower case, 21 characters or a few more,
valid without quotes on every engine served, and not one the statement holds already. Each reference
the rule above binds to the CTE is renamed with it and keeps its old name as its alias, so `paid.id` and
the output columns are what they were. An engine that does not bind such a reference to the CTE then
finds no table of that name and fails; it cannot read the stored table the CTE was named like. A
reference the rule judges as the stored table keeps its name, and can no longer be bound to a CTE that
is called something else. Where the engines are known to read a name two ways (the shapes above) and the
name stands without a schema in the statement the firewall reads, the statement is not written for such a
caller at all: renamed, the engines that read the CTE there would read the stored table, which is another
statement. The refusal (403) says which kind of name it is and how to write it: `Not available under a table
or column restriction: a table name that some database engines read as a common table expression and others
as a stored table. '<name>' ...` followed by one of

| The name | How to write it |
|---|---|
| differs from a name of the WITH clause only in capital letters or quotes | spell it exactly as the WITH clause does |
| is read by a query of the WITH RECURSIVE clause that stands before its declaration | declare it before the query that reads it |
| is declared outside a branch of UNION, INTERSECT or EXCEPT that has a WITH clause of its own, and read inside that branch | declare it in the branch's own WITH clause, or move that WITH clause to the top of the statement |

A name can also be a CTE to every engine, and not the same one: two CTEs of the statement whose names
differ only in capitals or quotes, or of which one is declared later under `WITH RECURSIVE` or outside a
branch, where the strict rule binds the reference to one and an engine to the other.

```sql
WITH orders AS (SELECT id FROM customers)
SELECT n FROM (WITH ORDERS AS (SELECT 1 AS id) SELECT COUNT(*) AS n FROM orders) AS t
```

PostgreSQL 17 and MySQL with `lower_case_table_names=1` count the inner one there (1 row), MySQL by case the
outer one. Renamed by the strict rule, the reference would go with the outer one on every engine, which
is another statement to the first two. No stored table is read either way, so no grant is at stake; the
statement is refused all the same (403, `'<name>' is the name of more than one common table expression of
the statement, and the engines differ on which of them it reads here: give each of them a name of its
own`), and the renaming refuses to write it. A CTE that hides another of the same spelling is one name to
every engine and is written. A caller without a restriction is not renamed and gets the engine's own
reading, or its error where it takes the two for one name declared twice.

This refusal comes after the checks of the name as the stored table, so it is given only for a registered
relation the grant lets the caller read. A name that is no registered relation is refused as that (`not a
registered and approved table ...`, §2a), and when the stored table of that name is not the caller's to read,
the refusal names that table instead (`Access denied to table(s): ...`, or the denied column). A caller
without a restriction is written with the names as asked.

A name with a schema is read one way: no engine takes `sales.customers` for a CTE. So where the router
gives a bare name its registered schema before the judgement (§2a, "Before the judgement") and the engine
reads the stored table, a registered table name in the two shapes that are a matter of scope is not
refused as read two ways: on a directly connected MySQL source in a branch with a `WITH` of its own and
before the declaration under `WITH RECURSIVE` (MySQL 8.4 reads the stored table in both, with
`lower_case_table_names` 0 and 1), on a directly connected SQL Server source before the declaration (T-SQL
has no `RECURSIVE`, and SQL Server 2019 reads the stored table there). The name has its schema when the
firewall reads the statement, for every caller, and is judged as that stored table like any other
reference to it. On MySQL:

```sql
WITH customers AS (SELECT id FROM orders) SELECT 1 AS id
UNION ALL (WITH q AS (SELECT 2 AS id) SELECT id FROM customers)                     -- as asked
WITH customers AS (SELECT id FROM "sales".orders) SELECT 1 AS id
UNION ALL (WITH q AS (SELECT 2 AS id) SELECT id FROM "sales".customers)             -- as the firewall reads it
```

A caller with `columnDenylist: {customers: [ssn]}` is allowed this statement (it reads no denied column),
and what runs reads the stored `sales.customers`; with `SELECT ssn` in the branch the answer is 403 (`Access
denied to column(s): customers.ssn`), and for a caller with `tableAllowlist: [orders]` it is 403 (`Access
denied to table(s): sales.customers`). The statement that is judged is the one that goes on to the executor,
so the table an engine reads there is the table the grant was asked about. A name
of these shapes that is not registered in the source gets no schema: on MySQL and SQL Server it stays bare
and a restricted caller is refused (`not a registered and approved table ...`); where the engine would pick
among several schemas the request ends with 400 for a caller without a restriction (§2a) and with 403 for a
restricted one (below).

**A name that is given no schema.** The schema is right only where the engine reads the stored table. Where
it reads the CTE, the name with a schema in front is another statement, and the answer would come from the
stored table without an error: on SQL Server with its default collation, `WITH Orders AS (SELECT id FROM
customers) SELECT COUNT(*) FROM ORDERS` counts the CTE, and handed `FROM [sales].ORDERS` it counts the stored
`orders`. Left bare, the name is the stored table to an engine that compares by case, in the one
place it looks, which need not be the registered schema. So the router gives such a name no schema and does
not hand the statement on.

Which names, by the engine the statement runs on. Each adapter states where its engine looks for a CTE
beyond where every engine looks (`reads_a_cte_declared_later`, `reads_a_cte_from_outside_a_branch`); a
statement for Athena is held to both, and names are compared without case and quotes whatever the engine
(`table_qualifier.may_read_a_cte`):

| The name | No schema, and refused, on | Why there |
|---|---|---|
| a CTE's name in other capitals or quotes, read where every engine looks for a CTE | every source where the router gives names a schema | SQL Server compares the two by the collation of the database (without case unless the database was created otherwise), MySQL by `lower_case_table_names` (by case on Linux unless the server was initialized with 1), and neither setting is read; PostgreSQL and Redshift fold a name without quotes to lower case; Athena reads names without case |
| a CTE's name, in any capitals, read in a branch of a set operation that has a `WITH` of its own | SQL Server; a PostgreSQL or Redshift source with two or more schemas on its search path; a source with a catalog of its own and two or more discovered schemas | PostgreSQL 17 reads the CTE. T-SQL has no `WITH` inside a query: its writer moves the branch's to the top of the statement, where the CTE is in the branch's sight, so the statement SQL Server can run reads the CTE. MySQL reads the stored table, in other capitals too, and the name is given its schema there |
| a CTE declared later under `WITH RECURSIVE` | the same sources with several schemas | PostgreSQL 17 reads the CTE. MySQL and SQL Server read the stored table, and the name is given its schema there. Redshift and Athena were not run and are held to PostgreSQL |

On MySQL and SQL Server only a name that is registered in the source is in question: one registered
nowhere stays as written, like any name that is not registered (the engine reads its CTE, or finds no
table). Where the engine would pick among several schemas a name registered nowhere is refused in any case
(§2a), and for one of these the reason says how to spell it.

**What the caller is told.** A caller without a restriction: 400 (`AmbiguousReferenceError`), before the
firewall reads the statement, with the sentence of the first table above and `To read the stored table,
write it as schema.table`. A caller whose grant restricts tables or columns (`restricts_data`, the
firewall's own reading of the grant): the router returns the statement as it came, before it reads the
registry, and the firewall refuses it like on any other source: 403, `Access denied`, a bare name that is
read two ways. Refused by the router, the answer would differ with whether the name is a registered table
(400 where it is, the firewall's 403 where it is not), which tells such a caller of a table its grant may
leave out; so for such a caller the answer to a statement of this kind does not depend on the registry at
all, on any source. In Deep Reasoning the denial ends the request, as every denial does.

Spelled as the `WITH` clause spells it, the name is the CTE to every engine and nothing is refused.

**Where the rule stops.** Names are compared here without case and quotes (`lower()`). SQL Server compares
them by the collation, which also ignores the width of a character and a blank at the end of a name, and on
an accent-insensitive collation an accent: `WITH ｏrders AS (...) ... FROM orders` (a full-width first
letter), `WITH "orders " AS (...) ... FROM orders`, and on such a collation `WITH órders AS (...) ... FROM
orders` are the CTE to the engine and two names to this rule, so `orders` is given its schema and the stored
table is read. Measured on SQL Server 2019; the first two also on a collation that compares by case.

**Run on the engines** (`tests/engines/test_names_that_differ_only_in_capitals.py`): SQL Server 2019 with the
default collation and with a collation by case, MySQL 8.4 with `lower_case_table_names` 0 and 1, PostgreSQL
17 with one schema and with two on the search path; 23 statements with two names that differ only in
capitals (a CTE, a table alias, a column alias, a derived table) and 9 that try a denied column through such
names, each run on the engine as asked and through the service, for a caller without a restriction, with a
`columnDenylist` and with a `tableAllowlist`. Every answer of the service is the engine's own, or the
statement is not run, and no statement reads what the grant denies. Two kinds of statement are answered
where the engine itself refuses the text as asked, both on SQL Server with a collation by case: a sort key
that is a column alias in other capitals (statements are written in Trino's dialect, where names have no
case, and the T-SQL writer puts the alias's expression where the key stands; the engine would sort by a
column spelled exactly like the key, if the table has one); and, for a caller without a restriction, two
CTEs that differ only in capitals with the second in a derived table or a CTE's body (no T-SQL: the writer
moves that `WITH` to the top, where the two are two names and the reference reads the one it spells, as
MySQL by case reads the statement as asked). Redshift and Athena were not run: what is said of them rests
on their documentation and on PostgreSQL's readings.

Run on the engines: the 42 shapes again, renamed and written in each engine's dialect. In 25 the
statement is written, and each of PostgreSQL 17, MySQL 8.4 and SQL Server 2019 reads the relation the
firewall judged, or runs nothing; 17 are the two-way readings, not written. With the list rule for set
operands switched off, the shape that read the stored `payroll` on MySQL fails there (no table of the new
name) and reads the CTE on PostgreSQL. Of the 78 ordinary questions, 2 have a CTE and both are written;
none is refused.

With the renaming the list rule is not what keeps a stored table from being read. It is there for
what it gives beside that: a refusal that says why, where the alternative is an engine's "no such
table"; the two-way readings, which must be known to refuse them; and the callers without a restriction,
whose statements are not renamed and are still qualified by it.

## 5. Cases to run on real engines

Except where a row says it was run, none of these was run. Each row: create the table, run the statement **directly on the engine** with an
account holding `SELECT`, and record whether it returns the column's data, another column's, or an error.
The expectation is what the declared rule assumes; a different outcome means the declaration, or the
fold, is wrong.

Table for all: `customers(id, ssn, income, name)`; `ssn` and `income` are the denied columns.

| Case | Engine | Statement | Assumed |
|---|---|---|---|
| A1 | Athena | `SELECT ſsn FROM customers` (long s, U+017F) | reads `ssn` (the reason reading 2 applies on Athena) |
| A2 | Athena | `SELECT ıncome FROM customers` (dotless i, U+0131) | reads `income` |
| A3 | Athena | `SELECT İncome FROM customers`, `SELECT ｓｓｎ FROM customers`, `SELECT "ssn " FROM customers`, `SELECT ssń FROM customers` | column not found |
| A4 | Athena | a Glue table with columns `straße` and `strasse`; `SELECT straße ...` | reads `straße` only |
| A5 | Athena, federated MySQL source | A3's statements | column not found (resolved by Athena, not by MySQL) |
| P1 | PostgreSQL | A1–A3's statements, unquoted and quoted | column not found |
| P2 | PostgreSQL | a column with a 63-byte name `n`; `SELECT <n>x FROM t` | reads `n`, with a notice (the reason for the 63-byte limit) |
| R1 | Redshift (provisioned and Serverless, direct and through the Data API) | A1–A3's statements, unquoted and quoted; a 128-byte name | Run on Serverless, both routes: column not found for A1–A3, unquoted and quoted. Two results are not PostgreSQL's. A quoted name is folded to lower case as well (`"SSN"`, `"Ssn"` and `sales."Customers"` read the lower-case column and table; `enable_case_sensitive_identifier` is off by default), so PostgreSQL's "a quoted name keeps its case" does not hold on Redshift. A 128-byte name is not an error: it is cut to 127 bytes and reads that column. The judgement rests on neither, under both rules (`tests/unit/test_redshift_quoted_and_long_names.py`): a quoted column name is compared without case, a quoted table name not spelled as registered is refused as unregistered, and a name over 63 bytes is not compared at all. Provisioned: not run |
| M1 | MySQL 8, default collation | `SELECT ｓｓｎ FROM customers`, `SELECT İncome ...`, `SELECT ssń ...`, `` SELECT `ssn ` ... `` | which of them read the column (the reason for `BY_COLLATION`) |
| M2 | MySQL 8 | `SELECT ssn FROM ｃustomers`, `` FROM `customers ` ``, with `lower_case_table_names` 0 and 1 | which of them read the table |
| M3 | MySQL 8 | a name with a supplementary character appended (`` `ssn𝓐` ``), a zero-width space, a soft hyphen | which of them read the column |
| S1 | SQL Server, `SQL_Latin1_General_CP1_CI_AS` and `Chinese_PRC_CI_AS` | `SELECT ｓｓｎ ...`, `SELECT [ssn ] ...`, `SELECT İncome ...`, `SELECT ssń ...` | the full-width and the trailing-blank form read the column |
| S2 | SQL Server, a `_CI_AI` collation | `SELECT ssń ...`, a column `ørsted` read as `orsted` | read the column |
| S3 | SQL Server, a version-80 collation | `SELECT [ssn㐀] ...` (a character the collation has no weight for) | reads `ssn` |
| S4 | SQL Server, `Chinese_PRC_CI_AS` | two columns `客户` and `顾客`; one read by the other's name; `客戶` (traditional) for `客户` | each reads only itself (the reason the ideographs count as plain) |
| S5 | SQL Server, MySQL | a table name in each form of S1 / M1 | which of them read the table |
| W1 | PostgreSQL, a role with `standard_conforming_strings = off`, through the product | a restricted caller's metric `SELECT name FROM customers WHERE name = 'x\'' UNION SELECT ssn FROM customers -- '` | no row of `ssn` (the connection pins the setting; run locally on PostgreSQL 17, not through the product) |
| T1 | Athena | `SELECT date_trunc(ssn, <a date column>) FROM customers`, directly on the engine | the error quotes a value of `ssn` (read from Trino's source, not run); through the product, for a restricted caller: 403 |
| T2 | Athena, an Iceberg table | rename a column to `ssn` (`ALTER TABLE ... RENAME COLUMN tax_code TO ssn`); `SELECT tax_code FROM customers FOR VERSION AS OF <a snapshot before>` directly on the engine | returns the column under its old name (Trino's documented behaviour for Delta Lake; not run for Iceberg on Athena); through the product, for a caller with a column restriction: 403 |
| T3 | SQL Server | `SELECT name, CHECKSUM(*) FROM customers` | a value that depends on `ssn`; through the product, for a caller with a column restriction: 403 |
| W2 | Redshift | `SELECT 'O\'Brien'`, `SELECT 'a\\' AS x, 'b' AS y` | one value `O'Brien`; two columns (a backslash escapes) |
| W3 | MySQL 8, default `sql_mode` and with `NO_BACKSLASH_ESCAPES` | `SELECT 'a\\' AS x, 'b' AS y` | two columns in both modes |
| V1 | Athena, PostgreSQL, through the product | a view `customers_v` (`SELECT id, name, ssn AS tax_code, ssn, income FROM customers`), not scanned. A caller with `columnDenylist: {customers: [ssn, income]}` asks a metric whose expression is `SELECT tax_code FROM customers_v`, `SELECT ssn FROM <schema>.customers_v`, `SELECT * FROM customers_v`: written by the caller, written by the owner, through the Playground and through the MCP `query` tool | 403 for every one (`not a registered and approved table`), nothing reaches the engine. The same metrics asked by a caller without a restriction return rows |
| V2 | PostgreSQL, through the product | a table `"ORDERS"` beside the registered `orders`, not scanned. A caller with `tableAllowlist: [orders]` (and one with only a `columnDenylist`) asks metrics `SELECT note FROM "ORDERS"` and `SELECT * FROM <schema>."ORDERS"` | 403 for both |
| V3 | Athena | `SELECT 1 FROM "ORDERS"` and `SELECT 1 FROM Orders`, directly on the engine | both read the Glue table `orders` (Athena lower-cases every name; the reason an unquoted name matches by its lower-case form) |
| V4 | PostgreSQL | `SELECT 1 FROM Orders` and `SELECT 1 FROM "Orders"`, with tables `orders` and `"Orders"` | the first reads `orders`, the second `"Orders"` |
| V5 | Athena, PostgreSQL, through the product | scan the source again so that `customers_v` is registered, approve it; the caller of V1 asks the same metrics | 403 (`is a view, and the column restriction has no entry for it`). A view stored without its kind (§2a, limits) is recorded as one by this scan |
| V6 | Athena, PostgreSQL, through the product | add `<schema>.customers_v: [tax_code, ssn, income]` to the grant of V5 (the bare `customers_v` opens nothing: the same statements stay 403 with it) | `SELECT id, name FROM customers_v` returns rows; `SELECT tax_code ...`, `SELECT * ...` are 403 |
| V7 | PostgreSQL, a source with two schemas in `discoveredSchemas`, through the product | `report` registered in `public` only; an unregistered `staging.report`, `staging` first; a restricted caller's metric `SELECT x FROM report`, and the same question in natural language; the same from a caller without a restriction | rows of `public.report` for both callers (the engine is handed `"public".report`); `SELECT x FROM staging.report` is 403 for the restricted caller. With `report` registered in both schemas, or a bare name registered in neither: 400 for both callers (`write it as schema.table`), and `public.report` returns rows |
| V8 | Athena, a data domain with two Glue sources | a metric of source B whose expression reads a table registered only in source A by its bare name | 403; with `database.table` it returns rows |
| V9 | Athena, PostgreSQL, through the product | a restricted caller asks in natural language for a question whose writer answers with a registered table | rows (the registry is read; the statement is not refused) |
| V10 | Athena, PostgreSQL, through the console | on the data domain's permissions page, grant a role with a column denylist row `customers: ssn, income`; the page lists `sales.customers_v` as closed; click "Add entry", leave its columns empty, grant | the grant shows `sales.customers_v` with "no column denied"; within a minute `SELECT id, name FROM customers_v` and `SELECT tax_code FROM customers_v` both return rows for that caller (nothing is denied on the view), `SELECT ssn FROM customers` is 403 |
| V11 | Athena, PostgreSQL, through the API | `POST .../grants` with `columnDenylist: {"customers": ["ssn", "income"], "sales.customers_v": ["tax_code", "ssn", "income"]}`; `GET .../sources/{sourceId}/tables?reviewStatus=APPROVED` | the listing says `isView: true` for `customers_v` and for no table; the caller reads `id, name` of the view, `tax_code` is 403 |
| V12 | PostgreSQL, a source with `customers_v` registered in two schemas | a grant with an entry for `sales.customers_v` only; the caller's metric `SELECT id FROM customers_v` | 400 (the bare name is registered in two schemas; the caller is told to write `schema.table`, without a name); `SELECT id FROM sales.customers_v` returns rows, `SELECT id FROM hr.customers_v` is 403 |
| V13 | through the console, the API and MCP | a caller with `viewSource` and a `columnDenylist` (and one with only a `tableAllowlist`) opens a metric, lists metrics through `GET .../metrics` and through the MCP `list_metrics` tool, calls `GET .../export-osi`, asks in the Playground a question the metric answers and opens that answer's record in the query history | names and descriptions, no expression (the console shows the notice); the export is 403; the answer has its rows and no SQL, and so has the record. The same person without the restriction sees the expression in each place |
| V14 | Athena, PostgreSQL, through the product | a view `reporting.customers` beside the table `sales.customers`, both registered; a caller with `columnDenylist: {customers: [ssn]}` asks `SELECT tax_code FROM reporting.customers` | 403 (`'reporting.customers' is a view ...`): the table's entry does not open the view |
| X1 | every engine, through the product | a caller with `columnDenylist: {customers: [ssn, income]}` asks for each statement above through the SQL agent's `execute_sql` | 403 for every one, nothing reaches the engine |
| E1 | SQL Server (direct), a table with an `IDENTITY` column and a `ROWGUIDCOL` column | `SELECT IDENTITYCOL FROM <table>`, `SELECT ROWGUIDCOL FROM <table>` directly on the engine, then as metrics asked by a caller with that column denied | the engine returns the column; through the product 403 (`a column the engine adds`). A caller without a denied column on the table, restricted or not, gets no rows but a failed statement (422; SQL Server says `Invalid column name 'IDENTITYCOL'`): a reserved word is written in brackets for SQL Server (`[IDENTITYCOL]`), and in brackets it is the name of a column, which the table does not have. Run on SQL Server 2019 in a container |
| E2 | MySQL (direct), a table `payroll` in the source's database that the caller's `tableAllowlist` does not list | a metric `WITH payroll AS (SELECT id FROM orders) SELECT 1 AS salary UNION ALL (WITH q AS (SELECT 2 AS id) SELECT salary FROM payroll)` | directly on the engine: the rows of the stored `payroll`; through the product 403 for that caller, and for every restricted caller while `payroll` is not a registered relation, nothing in MySQL's log. Run on MySQL 8.4 in a container, with `payroll` unregistered. With `payroll` registered and approved, a caller with only a `columnDenylist` gets the rows of the stored `payroll` when the branch reads no denied column (MySQL's log shows the branch reading `<database>.payroll`, the statement that was judged: §4e) and 403 when it reads one. On Athena and Redshift run it directly to learn which relation the engine reads |

These are the cases of §4d. Through the product, as a caller with `columnDenylist: {customers: [ssn]}` or a
`tableAllowlist` unless the row says otherwise; the engine's query history shows the text it was handed.
None of these was run on a real instance; J1, J4, J7 and J10 hold
on PostgreSQL 17, MySQL 8.4 and SQL Server 2019 containers (`tests/engines`).

| # | Engine | Case | Expected |
|---|---|---|---|
| J1 | every engine | a metric `SELECT COUNT(*) AS n FROM orders -- note` | rows; the query the engine ran has no comment |
| J2 | Athena | a metric `SELECT date_trunc(month, order_date), count(*) FROM orders GROUP BY 1` | rows; Athena ran `DATE_TRUNC('MONTH', order_date)`. A caller without a restriction runs the text as written and gets the engine's error for the column `month` |
| J3 | every engine | metrics with `TABLESAMPLE BERNOULLI (10)`, `MATCH_RECOGNIZE`, `WHERE id = ?` | 403 `Not available under a table or column restriction: ...`; the same metrics return rows (or the engine's own error) for a caller without a restriction |
| J4 | every engine | twenty ordinary questions of a restricted member (joins, `GROUP BY`, windows, `date_trunc('month', ...)`, `CASE`, decimals such as `amount * 1.1`, `current_date - INTERVAL '7' DAY`) | rows, the same as for a member without a restriction; on a direct engine the same text in the engine's log for both |
| J5 | PostgreSQL, Redshift (direct) | a metric with `CAST(order_date AS TIMESTAMP) AT TIME ZONE 'Asia/Shanghai'` | rows, the same for both kinds of caller |
| J6 | Athena | set a registered source to not queryable (or remove its record) and ask as a restricted member a metric that names it | 403, and no query in Athena's history; a member without a restriction is answered from the default database |
| J7 | PostgreSQL, MySQL (direct), any caller | a metric whose expression holds `'{"k":1}'` or `'a :b'` as a constant | rows, not the error "A value is required for bind parameter" |
| J8 | Athena, a table with a denied column | `SELECT "$path" FROM <table>` directly on the engine, then as a metric asked by a caller with that column denied | the engine returns paths (they hold the partition values of a partitioned table); through the product 403 (`a column the engine adds`) |
| J9 | MySQL (direct), a table with a denied column and an integer primary key | `SELECT _rowid FROM <table>` on the engine and through the product | the engine returns the key; through the product 403 |
| J10 | every engine, any caller | a metric `SELECT status, COUNT(*) FROM orders GROUP BY ROLLUP (status)` | a row per status and the total |
| J11 | SQL Server (direct) | a metric `SELECT id FROM orders WHERE ... UNION ALL SELECT id FROM orders WHERE ...` | a caller without a restriction: rows, and SQL Server's log shows `SELECT TOP ... FROM (...) AS _l_0`; a restricted caller: the same rows through Athena (or the error of that route), and no `_l_0` text in SQL Server's log for that question |

## 6. For whoever writes grants

- Write the denied column and the table as the database names them. Case, quotes and blanks around the
  name do not matter.
- A caller with a `columnDenylist` or a `tableAllowlist` reads only relations the data domain scanned and a
  steward approved (§2a). A view, a copy or a table of another schema that was not scanned is closed to
  such a caller, whatever the grant names.
- A `columnDenylist` entry denies columns of the relation it names, and of no other. A registered view over
  that table is another relation: the grant needs an entry for the view, with the view's own column names
  (`sales.customers_v: [tax_code]`), or with an empty list when the view returns nothing the caller may not
  see. Until the grant has one, the caller cannot read the view. The entry has to be the view's registered
  name, `schema.view`, exactly (§2a): a bare name, or the name in another case, opens nothing.
- Before writing a `columnDenylist`, list the data domain's registered views (§2a: `isView` in the table
  listing, or the list the console's permissions page shows beside the denylist). Nothing records which
  tables a view reads. Read the definition of each view you mean to open, in the database, and deny on it
  every column that carries data the caller may not see, under the view's own column names. Leave the
  others closed.
- Any entry makes the grant a restricted one (§2a), including an entry without a column on a grant that
  restricted nothing before: its holder then reads registered relations only, and no other registered view.
- A caller with a `columnDenylist` or a `tableAllowlist` is shown no metric expression (§4a).
- Such a caller's statement runs as it is written out from what the firewall checked (§4d). A few forms
  are closed to it: `MATCH_RECOGNIZE`, `PIVOT`, `TABLESAMPLE`, parameters (`?`, `:name`), `U&'...'`
  strings, and beside a table with denied columns the columns an engine adds (`"$path"`, `_rowid`). A
  metric that must serve restricted callers is written without them.
- On a data domain with a directly connected MySQL, SQL Server or Redshift source, a caller with a
  `columnDenylist` cannot read columns or tables whose names are not plain (§2), from any source of the
  domain. To let such a caller read them: create a view with plain names, scan the source so that the view
  is registered, approve it, and add an entry for the view to the grant.
- A relation registered with a capital in its name is listed by a `tableAllowlist` entry spelled the same
  way (§2a).
- **An entry names a column by its name, and a rename is not followed.** After `ALTER TABLE ... RENAME
  COLUMN tax_code TO ssn`, an entry written for `tax_code` denies nothing: the column is `ssn` now, and a
  caller with that grant reads it. Nothing tells the grantor. Before a denied column is renamed, add the
  new name to every grant that denies the old one; a re-scan's review lists the old name as removed and the
  new one as added, which is where a rename shows. For an Iceberg table in Glue the scan lists the table's
  current columns only: Glue keeps the old name of a renamed column, marked
  `iceberg.field.current = false`, and registered as a column it would have the grant editor
  offer a column that the engine does not have.
- On MySQL a schema is a database: the entry that opens a registered view is `database.view`
  (`sales.big_orders`), as the scan registered the two names. The view's name alone opens nothing (§2a).
- A caller with a `columnDenylist` is shown no sampled value by the data source and ontology pages
  (§4a), and no sampled value at all by the VKG path's writer (§4).
- A `columnDenylist` is the per-caller rule on top. A column nobody of the domain may read is better left
  out of what COA's database account can read (`sql-function-policy.md` §5).
