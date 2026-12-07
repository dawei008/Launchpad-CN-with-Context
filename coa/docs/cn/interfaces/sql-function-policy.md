# Interface: which SQL functions a statement may call

Consumer: whoever grants access to a data domain, whoever registers a data source, and whoever changes
the firewall's lists. Code: `libs/common/src/coa_common/sql_safety.py` (the block list and the judgment
every checkpoint shares) and `libs/common/src/coa_common/sql_function_allowlist.py` (the list a
restricted grant may use).

Status: **implemented and tested against the real parser. The PostgreSQL behaviour the rules rest on was
confirmed on throwaway local PostgreSQL 15, 16 and 17 containers (made-up rows, a role holding only
`SELECT`). Redshift, MySQL and SQL Server were
not run.**

## 1. Why functions need a rule of their own

The SQL firewall decides what a statement reads from the statement's syntax tree: the tables in `FROM`, the
columns it names. A function can read something else, named in an argument:

```sql
SELECT id, query_to_xml('select ssn from customers', true, false, '') FROM orders
```

PostgreSQL runs the query in the string. The tree holds one table, `orders`, and one string literal. A
caller whose grant allows `orders` only, or denies `customers.ssn`, would read past the grant this way.
The same holds for every function whose argument is text that the function uses as a query, a table
name, a file name or a connection string.

## 2. The two rules

| Rule | Applies to | Decided by | A refusal is |
|---|---|---|---|
| **Block list**: a function known to read by text, to leave the database, to read the server's files or configuration, to report on the session or the server, to sleep, or to change server state | Every caller | `blocked_function_reason` | `UnsafeSQLError` ("unsafe": the statement is not run; a Tier 2 strategy is left and the next one tries) |
| **Allowlist**: only a listed function runs | A caller whose grant carries `tableAllowlist` (an empty list included) or a non-empty `columnDenylist` | `unlisted_function` | An access denial: HTTP 403, the request ends |

A block list cannot be complete: a database upgrade, an installed extension or a user-defined function adds
names nobody listed. That is acceptable for a caller who may read the whole data domain anyway, for whom
the list only has to keep the statement inside the database and off the server's own state. It is not
acceptable for a restricted caller, so for them the rule is turned around.

### 2.1 What is on the block list

By kind (the names are in `sql_safety.py`, grouped the same way):

| Kind | Examples |
|---|---|
| Runs a query given as text | `query_to_xml`, `query_to_xmlschema`, `cursor_to_xml`, `ts_stat`, `ts_rewrite`, `crosstab`, `connectby`, `xpath_table`, `dblink`, `aws_s3.query_export_to_s3`, `sp_executesql`, `OPENQUERY`, `OPENROWSET` |
| Reads a table, schema, database or stored object named as text | `table_to_xml`, `schema_to_xml`, `database_to_xml`, `pgrowlocks`, `pgstattuple`, `get_raw_page`, `lo_get`, `loread`, `pg_relation_size`, `pg_get_viewdef` |
| Reads or writes a file on the database host | `pg_read_file`, `pg_ls_dir`, `lo_import`, `lo_export`, `LOAD_FILE`, `fn_get_audit_file`, `fn_xe_file_target_read_file` |
| Opens a connection out of the database | `dblink_connect`, `http_get`, `aws_lambda.invoke`, `OPENDATASOURCE`, `xp_cmdshell`, `SYSTEM$SEND_EMAIL` |
| Reads the server's configuration or state | `current_setting`, every other `pg_*` function, MySQL `@@variable` |
| Reports on the session, the server or the catalog | `version()`, `current_user`, `current_database()`, `inet_server_addr()`, `has_table_privilege()`, `to_regclass()`, `col_description()`, MySQL `USER()` / `DATABASE()`, T-SQL `HOST_NAME()` / `SUSER_SNAME()` / `OBJECT_NAME()` / `SERVERPROPERTY()`; the sqlglot types `CurrentUser`, `CurrentSchema`, `CurrentVersion`, … |
| Sleeps or burns time | `pg_sleep`, `pg_sleep_for`, `pg_sleep_until`, `SLEEP`, `BENCHMARK` |
| Changes server or session state | `set_config`, `setseed`, `nextval`, `pg_terminate_backend`, advisory locks, `GET_LOCK`, MySQL replication and keyring functions |

Three things widen the list beyond single names:

- **Families by prefix**: `pg_`, `dblink`, `lo_`, `xp_`, `system$`, `has_`, `to_reg`, `txid_`, `suser_`, and MySQL's
  loadable-function families.
  `pg_` is every PostgreSQL and Redshift system function; none is needed to answer a data question, and each
  release adds more.
- **Schemas**: a call qualified by `aws_s3`, `aws_lambda`, `aws_ml`, `aws_bedrock`, `aws_comprehend`, `cron`,
  `net`, `pgtle`, `rds_tools` or an Oracle-style `utl_*` / `dbms_*` package is refused whatever its name.
- **A name the check cannot read**: PostgreSQL reads `U&"pg\005fread_file"` as `pg_read_file`. A function
  name that is not letters, digits, `_` and `$` is refused.

How the name is written does not matter: case, double quotes, backticks, brackets, a schema qualifier, and a
comment or a line break between the name and the parenthesis all give the same name. The name is compared as
the engine will receive it: sqlglot writes an unqualified function name in upper case, which turns the
dotless `ı` into `I` (`current_settıng` is sent as `CURRENT_SETTING`), so the name is folded the same way
first.

**The clock is not on the list.** `now()`, `current_date`, `current_timestamp`, `current_timezone()` and
their relatives answer "when", which data questions need.

**Session keywords without parentheses.** `user`, `session_user`, `current_schema`, `current_role`,
`system_user` and `current_catalog` are functions to PostgreSQL, Redshift and SQL Server when they are written
bare and unquoted; the parser reads such a word as a column, and in an Athena table `user` can be one. So
they are judged per engine, on the text written for it: an unquoted, unqualified keyword of that engine is
refused (`SessionKeyword(user)`); the same word in quotes, or qualified by a table, is a column. For Trino
the keywords are `current_user`, `current_catalog`, `current_schema` and `current_path`.

### 2.2 What is on the allowlist

Functions whose result depends on their arguments alone (and, for the date and random families, on the
clock or a random source): aggregates, window functions, arithmetic, strings, dates and times, JSON, arrays
and maps, type conversion, hashing, geometry.

Two lists, because the parser reads a call in one of two ways:

- `ALLOWED_TYPED_FUNCTIONS`: sqlglot node types such as `Upper` or `DateTrunc`. The type says what the
  function is in every dialect.
- `ALLOWED_PLAIN_FUNCTIONS`: names the parser keeps as written. The same name reaches every engine
  unchanged, so a name is listed only when it is a pure built-in, or does not exist, in each engine the
  product runs SQL on.

Not listed, and so refused for a restricted caller:

- any function on neither list, which includes every user-defined function;
- any call qualified by a schema (`reporting.net_revenue(...)`, even `pg_catalog.lower(...)`): the name then
  belongs to that schema, not to the engine's built-ins;
- `OPERATOR(schema.op)`, which calls whatever function that schema's operator stands for.

A restricted caller is also refused, in the same place:

- a **system catalog or metadata table**, when the grant has no `tableAllowlist` (with one, the list decides:
  such a relation runs only if the grant names it): a name beginning `pg_`, `stl_`, `stv_`, `svl_`, `svv_` or `svcs_`,
  a name in `information_schema`, `pg_catalog`, `sys`, `mysql`, `performance_schema` or the Trino catalog
  `system`, and a `$` metadata table such as `"orders$files"`. `pg_stats` holds sample values of every
  column the account can read; `$files` holds per-column minima and maxima. A metadata table of a table
  with denied columns (`"customers$files"` under `columnDenylist: {customers: ["ssn"]}`) is refused even when the
  `tableAllowlist` names it: it holds values of those columns. Here a metadata table is a name ending in `$` and a
  suffix of `_METADATA_TABLE_SUFFIXES` (`tier2/sql_firewall.py`); a listed `orders$2024` is a table of its own.

### 2.3 A row used as a value

**Under a column denylist, a table or its alias used as a value is refused, whatever reads it.** The row
holds every column, the denied ones included, so it does not matter what the function is called or whether
there is one:

| Form | Example |
|---|---|
| The alias handed to a function | `to_json(c)`, `any_function(c)`, `max(c)`, `coalesce(c, c)` |
| `t.*` in a call or a cast | `f(c.*)`, `count(c.*)`, `CAST(c.* AS text)`, `c.*::text` |
| A row constructor | `ROW(c.*)`, `ROW(c)`, `ARRAY[c]` |
| The row cast or turned into text | `CAST(c AS text)`, `c::text`, `c \|\| ''` |
| The row compared, sorted or grouped | `c = c`, `(c.*) = (d.*)`, `c IS NOT NULL`, `ORDER BY c`, `GROUP BY c` |
| The row itself, or a field of it in parentheses | `SELECT c`, `(c).ssn`, `(c).*` |
| The same through a subquery, a CTE, `LATERAL`, or a schema-qualified table name | `SELECT x.c FROM (SELECT c FROM customers c) x`, `to_json(public.customers)` |

A row the statement built itself is not the stored row: `to_json(x)` over
`(SELECT id, name FROM customers) x` holds the columns that SELECT named, and those were checked.

One form cannot be seen in the statement. **PostgreSQL runs `c.f` as `f(c)` when `f` is not a column of
`c`** and some function `f` accepts the row: `c.record_out`, `c.to_json`, `c.array_agg`, and any
user-defined function of the row type. To the parser `c.f` is a column named `f`; whether it is one is known
only to the database. Two lines:

1. **The PostgreSQL adapter asks the database.** Before it runs a statement it finds every name read
   through a stored table (`c.f`, `customers.f`, `public.customers.f`, `(c).f`; resolved as PostgreSQL
   resolves names: nearest enclosing SELECT, an alias hides the table name, a derived table or CTE is not a
   stored table), asks `pg_attribute` for the table's columns in the statement's own transaction and search
   path, and refuses a name that is not among them (`... is not a column of customers`). No function name is
   involved, so a user-defined function and next release's built-in are refused like `record_out`. This runs
   for every caller, because the adapter is not told the grant; a caller without a column restriction loses
   only the spelling (`f(c)` still works for them). A statement that qualifies no column asks nothing: a
   bare name is never run as a function of a row. Cost: one catalog query per table, about a millisecond.
2. **The firewall knows the built-in names** (`ROW_FUNCTION_COLUMN_NAMES`, 18 of them: every `pg_proc`
   entry of PostgreSQL 15 to 17 with one row-compatible argument that returned row content, plus `hstore`)
   and refuses one as a column of a table with denied columns. This is the second line, for a statement
   that does not pass through the PostgreSQL adapter.

A name written with its schema (`public.customers.f`) is bound by PostgreSQL to a FROM item that is that
relation and has no alias, at any enclosing level and however the item itself is written (`FROM customers`).
The adapter counts such an item when it is written without a schema or with the same one, and asks about the
relation the reference names.

Not covered: **Redshift**. By its documentation the notation cannot occur there (no composite types, no
row constructors, none of the row-reading built-ins), but this was **not verified on Redshift**, and neither
was the catalog query, so the Redshift adapter does not ask; on Redshift only the firewall's names apply.
Trino, Athena, MySQL and SQL Server resolve `alias.name` as a column only (by their documentation; not run).

**The arrow.** In a function's argument list the parser reads `profile -> 'ssn'` as a lambda whose
parameter is `profile`, while PostgreSQL and MySQL read a JSON column. A lambda's parameter name is
therefore also checked as a column, and as the row when it is a table's alias. The price: a real lambda
whose parameter is named like a denied column of a table in the statement is refused.

For every caller, on a directly connected PostgreSQL or Redshift source, a relation named `pg_*` (or one of
the Redshift families) without a schema is refused: those catalogs are on every session's search path, so a
bare name reaches them from inside any data domain.

## 3. Where the rules are applied

A statement written by the model (NL→SQL, the SQL agent), compiled by the VKG service, or stored as a
metric is Trino text. It is checked in up to three places, by the same functions:

| Place | What is checked | Block list | Allowlist |
|---|---|---|---|
| `SQLFirewall.evaluate` | The Trino text, with the caller's grant | yes | yes |
| The router (`CompositeQueryExecutor`), direct route only | The text sqlglot wrote for the engine (`postgres`, `redshift`, `mysql`, `tsql`), read in that dialect | yes | no |
| The executor (`SourceDBQueryExecutor`, `AthenaQueryExecutor`, `RedshiftDataAPIExecutor`) | The text it is about to run; the Redshift Data executor also checks the Redshift text it wrote | yes | no |
| The PostgreSQL adapter (`clients/db_adapters/postgres.py`) | Every name read through a stored table, against the table's real columns (§2.3) | n/a | n/a |
| Metric onboarding (`coa_metrics.validator.check_select_shape`) | The metric's expression in its declared dialect | yes | no; an advisory (`sql_restricted_callers`) says which functions a restricted caller could not use |

The allowlist is applied where the grant is known, which is the firewall. The router and the executors are
not handed the grant (not for tables and columns either); they apply the block list to the
text that actually runs, in the dialect it runs in. So a name the transpile changed is judged as changed.

That is sound only while every way to an executor passes through `SQLFirewall.evaluate` with the caller's
grant. `packages/context-manager/tests/unit/test_restricted_statements_pass_the_allowlist.py` pins it: the
places in `coa_serve` that call an executor are a closed, reviewed list; on each way in (Tier 1 metric SQL,
NL→SQL, NL→SQL with voting, the VKG path, the SQL agent's execution service) an unlisted function never
reaches the executor under a restricted grant and a listed statement reaches it only as the text the
firewall authorized; and what sqlglot writes for each engine from an allowed function is itself allowed
(one reviewed exception, T-SQL `PATINDEX`). A new caller of an executor, or a sqlglot upgrade that changes
a rendering, fails that file.

A blocked function is "unsafe", not a denial: the query path leaves the statement and the request may still
end with an answer from another path. So that the attempt is not lost, the firewall writes one log event per
attempt, `sql_firewall_blocked_function`, with the function's name and `restricted` (whether the caller's
grant restricts tables or columns). Count it with a log metric; none is created by the stacks.

## 4. Keeping the lists

**Adding a function to the allowlist.** Do it when a restricted caller's legitimate statement is refused
with `Function not available under a table or column restriction: <name>`. Before adding, check all of:

1. Its result depends on its arguments alone. No argument is used as a query, a table or object name, a file
   name, a URL or a connection string, in **any** engine that has a function of this name. Look the name up
   in the manuals of Trino, PostgreSQL, Redshift, MySQL and SQL Server, not only in the one the statement
   was written for.
2. It does not report on the session or the server, read a sequence, take a lock or wait.
3. It is not on the block list (`test_no_plain_name_is_blocked_in_any_dialect` fails if it is).

Then add the name to `ALLOWED_PLAIN_FUNCTIONS` (lower case) and a statement using it to the "everyday"
lists in `libs/common/tests/unit/test_sql_function_policy.py`.

**After a sqlglot upgrade.** `test_every_function_type_of_the_installed_sqlglot_has_been_looked_at` fails
when the new version adds or drops a function type. A new type is refused for restricted callers until it is
put on `ALLOWED_TYPED_FUNCTIONS` (pure) or `REVIEWED_REFUSED_TYPED_FUNCTIONS` (anything else). A function
that used to be kept as written and now has a type moves from the plain list's reach to the typed list's:
check that it is still allowed if it was, and still blocked if it was (`blocked_function_reason` also looks
at the names a typed node is known by).

**Adding to the block list.** Add the name to the group it belongs to in `_ALWAYS_BLOCKED_FUNCTIONS` (or to
an engine's own list for a state-changing function that exists only there) and a line to
`_READS_WHAT_ITS_TEXT_NAMES` in the same test file. Prefer a prefix or a schema when the engine has a
family.

**A new engine or a database upgrade.** Read the new version's function reference for functions of the
kinds in §2.1. For restricted callers nothing has to be done first: an unknown function is refused.
A lake connector that gains a metadata table (`"<table>$<name>"`) is different: add its suffix to
`_METADATA_TABLE_SUFFIXES`, or a grant that names that table in its `tableAllowlist` reads it past the column
denylist of `<table>`.

**Tables whose names read as system relations.** A business table called `pg_orders`, `stl_shipments` or
`orders$2024` is refused for every caller on a directly connected PostgreSQL / Redshift source unless the
statement names its schema (`public.pg_orders`), and for a caller holding only a column denylist however it
is written. The scan of a database source logs such tables
(`Discovered N table(s) whose names the query firewall reads as system relations`). Rename the table, or
give such callers a `tableAllowlist` that names it. A view of another name works once it is scanned and
approved, and for a caller with a `columnDenylist` once the grant has an entry for the view
(`column-restriction-names.md` §2a).

**After a PostgreSQL major upgrade.** Rerun the catalog query behind `ROW_FUNCTION_COLUMN_NAMES` on the new
version (every `pg_proc` entry with one argument, or VARIADIC, of type `record`, `anyelement`, `"any"`,
`anynonarray` or `anycompatible`; run each as `SELECT c.<name> FROM <table> c`) and add what returns row
content. The adapter's check does not depend on it; the firewall's second line does.

A data domain that needs its own scalar function for restricted callers has two options: list the name
(after the checks above, and only if the function is defined the same way in every source of every domain,
since the list is global), or expose the computation as a column of a view, scan and approve the view, and
grant it (a `columnDenylist` then needs an entry for the view: `column-restriction-names.md` §2a).

## 5. What the firewall cannot see, and what the data source must do

The firewall reads a statement. It does not read the database's catalog, so it cannot know:

- what a **view** reads. A `tableAllowlist` entry for a view grants whatever the view selects; a
  `columnDenylist` entry for a base table does not follow the column into a view over that table. A
  restricted caller reads a view only if the data domain scanned and approved it, and with a
  `columnDenylist` only if the grant has an entry for the view itself (`column-restriction-names.md` §2a);
- what a **synonym** or a **foreign / external table** points at. A restricted caller reads
  one only if the data domain scanned and approved it under that name;
- what a **user-defined function** or a user-defined operator does (refused for restricted callers, allowed
  for callers without a restriction);
- whether a **column name is really a column**. PostgreSQL runs `c.somefunc` as `somefunc(c)` for any
  function of one row argument, including user-defined ones. On a directly connected PostgreSQL source the
  adapter asks the database (§2.3). Elsewhere the firewall knows the built-in names only; on Redshift the
  notation was not verified either way.

- whether **two spellings of a name are one column**. The engine decides (Trino by case, MySQL and SQL
  Server by collation). The firewall compares folded names and, where an engine compares by collation,
  refuses a name it cannot compare: [`column-restriction-names.md`](column-restriction-names.md).

So the firewall is one layer, and the account COA connects with is another. For every data source:

1. **Give COA's database account the least it needs**: `SELECT` on the tables and views of the data domain
   and nothing else. No superuser, no `pg_read_server_files`, `pg_execute_server_program`,
   `pg_read_all_data`, `pg_read_all_stats` or `pg_monitor` (PostgreSQL); no `FILE`, `SUPER`, `PROCESS` or
   replication privileges (MySQL); no `sysadmin`, `ADMINISTER BULK OPERATIONS`, `VIEW SERVER STATE` or
   linked-server access (SQL Server).
2. **Do not install, or do not grant `EXECUTE` on, extensions that leave the database** for that account:
   `dblink`, `postgres_fdw`, `file_fdw`, `aws_s3`, `aws_lambda`, `aws_ml`, `pg_cron`, `http`, `pg_net`.
   Revoke `EXECUTE` from `PUBLIC` where an extension grants it.
3. **If a column must be hidden from some callers, do not rely on the denylist alone**: grant the account
   column-level `SELECT` without that column, or grant a view that leaves it out, when no caller of the
   domain may read it. The denylist is the per-caller rule on top.
4. **Keep the account out of other schemas.** Statistics views (`pg_stats`) show sample values of every
   column the account can read; an account that can read only its domain shows only its domain.
5. **Set a statement timeout on the account** (`ALTER ROLE ... SET statement_timeout`). The executor sets one
   per statement; the account's own is the backstop for a statement that only burns time.
