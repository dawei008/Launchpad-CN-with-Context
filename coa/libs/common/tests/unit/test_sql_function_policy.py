# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The function rules of the shared SQL policy, on statements parsed by the real sqlglot.

Two judgments, each made in one place:

* ``blocked_function_reason``: the call may not run for any caller;
* ``unlisted_function``: the call is not on the list a restricted grant may use.

And the relations and variables that reach past a data domain
(``dangerous_sql_ast_reason``, ``system_relation_name``).
"""

from __future__ import annotations

import pytest
import sqlglot
from coa_common import sql_function_allowlist as allowlist
from coa_common.sql_function_allowlist import (
    ALLOWED_PLAIN_FUNCTIONS,
    ALLOWED_TYPED_FUNCTIONS,
    REVIEWED_REFUSED_TYPED_FUNCTIONS,
    unlisted_function,
)
from coa_common.sql_safety import (
    ROW_FUNCTION_COLUMN_NAMES,
    UNREADABLE_FUNCTION_NAME,
    blocked_function_reason,
    dangerous_sql_ast_reason,
    dangerous_sql_functions,
    fold_function_name,
    sql_function_name,
    system_relation_name,
)
from sqlglot import exp

pytestmark = pytest.mark.unit

DIALECTS = ("trino", "postgres", "redshift", "mysql", "tsql", "snowflake", "bigquery", None)


def _functions(sql: str, dialect: str | None = "trino") -> list[exp.Expression]:
    return list(sqlglot.parse_one(sql, read=dialect).find_all(exp.Func))


def _blocked(sql: str, dialect: str | None = "trino") -> list[str]:
    return [reason for func in _functions(sql, dialect) if (reason := blocked_function_reason(func, dialect))]


def _unlisted(sql: str, dialect: str | None = "trino") -> list[str]:
    return [label for func in _functions(sql, dialect) if (label := unlisted_function(func))]


# ── blocked for every caller ────────────────────────────────────────────────

# One call per kind of thing the argument stands for. The arguments are what the
# function's manual page gives; none is run here.
_READS_WHAT_ITS_TEXT_NAMES = {
    # a query given as text
    "query_to_xml": "query_to_xml('select ssn from customers', true, false, '')",
    "query_to_xmlschema": "query_to_xmlschema('select ssn from customers', true, false, '')",
    "query_to_xml_and_xmlschema": "query_to_xml_and_xmlschema('select ssn from customers', true, false, '')",
    "cursor_to_xml": "cursor_to_xml('c', 10, true, false, '')",
    "cursor_to_xmlschema": "cursor_to_xmlschema('c', true, false, '')",
    "ts_stat": "ts_stat('select ssn_vector from customers')",
    "ts_rewrite": "ts_rewrite(q, 'select t, s from aliases')",
    "crosstab": "crosstab('select ssn, k, v from customers')",
    "connectby": "connectby('customers', 'id', 'parent', '1', 0)",
    "xpath_table": "xpath_table('id', 'doc', 'customers', '/a', 'true')",
    "dblink": "dblink('dbname=other', 'select ssn from customers')",
    "dblink_exec": "dblink_exec('c', 'select 1')",
    "dblink_open": "dblink_open('c', 'select ssn from customers')",
    "dblink_send_query": "dblink_send_query('c', 'select ssn from customers')",
    "query_export_to_s3": "query_export_to_s3('select ssn from customers', 'uri')",
    "sp_executesql": "sp_executesql('select ssn from customers')",
    "openquery": "openquery(linked, 'select ssn from customers')",
    "openrowset": "openrowset('SQLNCLI', 'srv', 'select ssn from customers')",
    # a table, a schema, a database or a stored object named as text
    "table_to_xml": "table_to_xml('customers', true, false, '')",
    "table_to_xmlschema": "table_to_xmlschema('customers', true, false, '')",
    "table_to_xml_and_xmlschema": "table_to_xml_and_xmlschema('customers', true, false, '')",
    "schema_to_xml": "schema_to_xml('public', true, false, '')",
    "schema_to_xmlschema": "schema_to_xmlschema('public', true, false, '')",
    "schema_to_xml_and_xmlschema": "schema_to_xml_and_xmlschema('public', true, false, '')",
    "database_to_xml": "database_to_xml(true, false, '')",
    "database_to_xmlschema": "database_to_xmlschema(true, false, '')",
    "database_to_xml_and_xmlschema": "database_to_xml_and_xmlschema(true, false, '')",
    "pg_relation_size": "pg_relation_size('customers')",
    "pg_get_viewdef": "pg_get_viewdef('customer_view')",
    "pg_stat_get_activity": "pg_stat_get_activity(1)",
    "pg_logical_slot_peek_changes": "pg_logical_slot_peek_changes('s', NULL, NULL)",
    "pgrowlocks": "pgrowlocks('customers')",
    "pgstattuple": "pgstattuple('customers')",
    "get_raw_page": "get_raw_page('customers', 0)",
    "lo_get": "lo_get(16400)",
    "loread": "loread(0, 100)",
    "table_import_from_s3": "table_import_from_s3('customers', '', '', 'uri')",
    # a file on the database host
    "pg_read_file": "pg_read_file('postgresql.conf')",
    "pg_read_binary_file": "pg_read_binary_file('postgresql.conf')",
    "pg_ls_dir": "pg_ls_dir('.')",
    "pg_ls_logdir": "pg_ls_logdir()",
    "pg_stat_file": "pg_stat_file('postgresql.conf')",
    "lo_import": "lo_import('/tmp/x')",
    "lo_export": "lo_export(16400, '/tmp/x')",
    "load_file": "load_file('/tmp/x')",
    "fn_get_audit_file": "fn_get_audit_file('x', NULL, NULL)",
    "fn_xe_file_target_read_file": "fn_xe_file_target_read_file('x', NULL, NULL, NULL)",
    "fn_trace_gettable": "fn_trace_gettable('x', 1)",
    "gen_dictionary_load": "gen_dictionary_load('/tmp/x', 'd')",
    "audit_log_read": "audit_log_read()",
    "keyring_key_fetch": "keyring_key_fetch('k')",
    # a connection out of the database
    "dblink_connect": "dblink_connect('dbname=other')",
    "http_get": "http_get('http://example.invalid/')",
    "http_post": "http_post('http://example.invalid/', '', '')",
    "xp_cmdshell": "xp_cmdshell('dir')",
    "xp_dirtree": "xp_dirtree('c')",
    "system$send_email": "system$send_email('i', 'a', 's', 'b')",
    # the server's configuration and state
    "current_setting": "current_setting('data_directory')",
    "pg_settings_get_flags": "pg_settings_get_flags('x')",
    "pg_backend_pid": "pg_backend_pid()",
    # sleep, or burn time
    "pg_sleep": "pg_sleep(5)",
    "pg_sleep_for": "pg_sleep_for('5 minutes')",
    "pg_sleep_until": "pg_sleep_until('tomorrow')",
    "sleep": "sleep(5)",
    "benchmark": "benchmark(100000000, md5('x'))",
    # change the server
    "pg_terminate_backend": "pg_terminate_backend(1)",
    "pg_reload_conf": "pg_reload_conf()",
    "pg_create_logical_replication_slot": "pg_create_logical_replication_slot('s', 'p')",
    "pg_stat_reset": "pg_stat_reset()",
    "group_replication_set_as_primary": "group_replication_set_as_primary('u')",
    "version_tokens_set": "version_tokens_set('a=b')",
}


class TestBlockedForEveryCaller:
    @pytest.mark.parametrize("name", sorted(_READS_WHAT_ITS_TEXT_NAMES))
    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_the_call_is_refused_in_every_dialect(self, name, dialect):
        sql = f"SELECT id, {_READS_WHAT_ITS_TEXT_NAMES[name]} FROM orders"
        try:
            reasons = _blocked(sql, dialect)
        except sqlglot.errors.SqlglotError:
            return  # the dialect cannot read the call at all, so the firewall refuses the statement
        assert reasons == [name]

    @pytest.mark.parametrize(
        ("dialect", "calls"),
        [
            (
                "postgres",
                ["setseed(0.5)", "set_config('a', 'b', false)", "nextval('s')", "gin_clean_pending_list('i')"],
            ),
            ("redshift", ["reboot_cluster()", "change_query_priority(1, 'low')", "current_aws_account()"]),
            ("redshift", ["default_iam_role()", "current_session_arn()", "get_mounted_role()"]),
            ("mysql", ["get_lock('a', 1)", "wait_until_sql_thread_after_gtids('x')", "last_insert_id()"]),
            ("tsql", ["object_definition(1)", "certprivatekey(1)", "pwdcompare('a', 'b')", "loginproperty('a', 'b')"]),
        ],
    )
    def test_engine_specific_names_are_refused_there_and_as_trino_text(self, dialect, calls):
        """The firewall reads every statement as Trino text first, where every engine's list applies."""
        for call in calls:
            for read in (dialect, "trino", None):
                assert _blocked(f"SELECT {call} FROM orders", read), (call, read)

    @pytest.mark.parametrize(
        "call",
        [
            "QUERY_TO_XML('select 1', true, false, '')",
            "Query_To_Xml('select 1', true, false, '')",
            "\"query_to_xml\"('select 1', true, false, '')",
            "\"QUERY_TO_XML\"('select 1', true, false, '')",
            "pg_catalog.query_to_xml('select 1', true, false, '')",
            "\"pg_catalog\".\"query_to_xml\"('select 1', true, false, '')",
            "a.b.query_to_xml('select 1', true, false, '')",
            "query_to_xml /* a comment */ ('select 1', true, false, '')",
            "query_to_xml\n\t('select 1', true, false, '')",
            "query_to_xml -- a comment\n ('select 1', true, false, '')",
            "query_to_xml(query => 'select 1')",
            "query_to_xml('select 1', true, false, '') OVER ()",
            "query_to_xml('select 1', true, false, '') FILTER (WHERE true)",
            "transform(ARRAY[1], x -> query_to_xml('select 1', true, false, ''))",
            "coalesce(NULL, lower(CAST(query_to_xml('select 1', true, false, '') AS varchar)))",
        ],
    )
    @pytest.mark.parametrize("dialect", ["trino", "postgres"])
    def test_how_the_name_is_written_does_not_matter(self, call, dialect):
        assert _blocked(f"SELECT id, {call} FROM orders", dialect) == ["query_to_xml"]

    @pytest.mark.parametrize("dialect", ["mysql"])
    def test_backticks_do_not_matter_either(self, dialect):
        assert _blocked("SELECT `load_file`('/tmp/x') FROM orders", dialect) == ["load_file"]

    def test_brackets_do_not_matter_either(self):
        assert _blocked("SELECT [xp_cmdshell]('dir') FROM orders", "tsql") == ["xp_cmdshell"]

    @pytest.mark.parametrize(
        "call",
        [
            # PostgreSQL reads this as the identifier pg_read_file; the parser sees another name.
            "U&\"pg\\005fread_file\"('postgresql.conf')",
            'U&"\\0070g_sleep"(5)',
            "\"pg_read_file \"('postgresql.conf')",
            "\"pg read file\"('postgresql.conf')",
            "\"pg_read_file'\"('postgresql.conf')",
        ],
    )
    @pytest.mark.parametrize("dialect", ["trino", "postgres"])
    def test_a_name_that_cannot_be_read_is_refused(self, call, dialect):
        assert UNREADABLE_FUNCTION_NAME in _blocked(f"SELECT {call} FROM orders", dialect)

    @pytest.mark.parametrize(
        ("written", "sent"),
        [
            ("current_sett\u0131ng", "current_setting"),  # dotless i
            ("load_f\u0131le", "load_file"),
            ("pg_\u017fleep", "pg_sleep"),  # long s
            ("ts_rewr\u0131te", "ts_rewrite"),
            ("PG_SLEEP", "pg_sleep"),
        ],
    )
    def test_a_name_is_judged_as_the_generator_will_write_it(self, written, sent):
        """sqlglot upper-cases an unqualified name, and ``upper()`` turns some letters into ASCII ones."""
        assert fold_function_name(written) == sent
        assert sqlglot.transpile(f"SELECT {written}(1) FROM orders", read="trino", write="postgres")[0].startswith(
            f"SELECT {sent.upper()}("
        )
        assert _blocked(f"SELECT {written}(1) FROM orders") == [sent]

    def test_full_width_letters_are_read_as_the_plain_name(self):
        """NFKC before the comparison: no engine runs the built-in for such a name, and neither does the check."""
        assert _blocked('SELECT "ｐｇ_ｓｌｅｅｐ"(5) FROM orders') == ["pg_sleep"]

    @pytest.mark.parametrize("schema", ["aws_s3", "aws_lambda", "aws_ml", "aws_bedrock", "cron", "net", "utl_file"])
    def test_a_call_into_a_schema_that_leaves_the_database_is_refused(self, schema):
        assert _blocked(f"SELECT {schema}.anything('x') FROM orders") == [f"{schema}.anything"]
        assert _blocked(f"SELECT \"{schema.upper()}\".anything('x') FROM orders") == [f"{schema}.anything"]

    def test_a_call_into_any_other_schema_is_not_refused_for_everybody(self):
        """A domain's own scalar function (``dbo.fiscal_year``) stays usable without a restriction."""
        assert _blocked("SELECT dbo.fiscal_year(order_date) FROM orders", "tsql") == []
        assert _blocked("SELECT reporting.net_revenue(id) FROM orders") == []

    def test_the_first_argument_of_a_typed_call_is_not_mistaken_for_its_name(self):
        """``LOWER('pg_sleep')`` is the function LOWER; its text is data."""
        assert _blocked("SELECT lower('pg_sleep'), upper('query_to_xml'), length('dblink') FROM orders") == []

    def test_a_typed_node_known_by_a_blocked_name_is_refused(self):
        """None is typed today; one that a later sqlglot gives a type must not slip out of the list."""

        class Sleep(exp.Func):
            _sql_names = ["SLEEP", "PG_SLEEP"]

        assert sql_function_name(Sleep()) is None
        assert blocked_function_reason(Sleep(), "mysql") == "pg_sleep"

    # Kept apart from the lists in the module on purpose: taking an entry out there must fail here.
    FAMILIES = (
        "asynchronous_connection_failover_", "audit_api_", "audit_log_", "dblink", "firewall_group_",
        "group_replication_", "has_", "keyring_", "lo_", "masking_dictionar", "mysql_firewall_", "pg_",
        "read_firewall_", "service_get_", "service_release_", "set_firewall_", "suser_", "system$", "to_reg", "txid_",
        "version_tokens_", "xp_",
    )  # fmt: skip
    SCHEMAS = (
        "aws_bedrock", "aws_comprehend", "aws_lambda", "aws_ml", "aws_s3", "cron", "dbms_pipe", "dbms_sql", "net",
        "pgtle", "rds_tools", "utl_file", "utl_http", "utl_smtp", "utl_tcp",
    )  # fmt: skip
    NAMES = (
        "benchmark", "connectby", "copy", "crosstab", "crosstab2", "crosstab3", "crosstab4", "crosstabn",
        "current_setting", "cursor_to_xml", "cursor_to_xmlschema", "database_to_xml",
        "database_to_xml_and_xmlschema", "database_to_xmlschema", "fn_dblog", "fn_dump_dblog", "fn_get_audit_file",
        "fn_get_audit_file_v2", "fn_trace_gettable", "fn_xe_file_target_read_file", "gen_dictionary_load",
        "get_raw_page", "http", "http_delete", "http_get", "http_head", "http_patch", "http_post", "http_put",
        "load_file", "loread", "lowrite", "opendatasource", "openquery", "openrowset", "pgrowlocks",
        "pgstatginindex", "pgstathashindex", "pgstatindex", "pgstattuple", "pgstattuple_approx",
        "postgres_fdw_disconnect", "postgres_fdw_disconnect_all", "postgres_fdw_get_connections",
        "query_export_to_s3", "query_to_xml", "query_to_xml_and_xmlschema", "query_to_xmlschema", "schema_to_xml",
        "schema_to_xml_and_xmlschema", "schema_to_xmlschema", "sleep", "sp_execute_external_script",
        "sp_executesql", "sp_invoke_external_rest_endpoint", "table_import_from_s3", "table_to_xml",
        "table_to_xml_and_xmlschema", "table_to_xmlschema", "ts_rewrite", "ts_stat", "xpath_table",
    )  # fmt: skip

    @pytest.mark.parametrize("prefix", FAMILIES)
    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_every_member_of_a_blocked_family_is_refused(self, prefix, dialect):
        """A name nobody has listed, of a family that is: the next release's function."""
        name = f"{prefix}added_later"
        assert _blocked(f"SELECT {name}(1) FROM orders", dialect) == [name]

    @pytest.mark.parametrize("schema", SCHEMAS)
    def test_every_blocked_schema_is_refused(self, schema):
        assert _blocked(f"SELECT {schema}.added_later(1) FROM orders") == [f"{schema}.added_later"]

    @pytest.mark.parametrize("dialect", DIALECTS)
    def test_no_name_has_been_taken_off_the_list(self, dialect):
        assert set(self.NAMES) - dangerous_sql_functions(dialect) == set()

    # ── who and where the session is: refused for every caller ─────────────────

    REPORTS = {
        "postgres": [
            "version()", "current_database()", "current_schemas(true)", "current_query()", "inet_server_addr()",
            "inet_server_port()", "inet_client_addr()", "has_table_privilege('customers', 'select')",
            "has_column_privilege('customers', 'ssn', 'select')", "has_schema_privilege('public', 'usage')",
            "row_security_active('customers')", "to_regclass('customers')", "to_regproc('lower')",
            "col_description(1, 1)", "obj_description(1)", "txid_current()", "currval('s')", "lastval()",
            "current_user", "current_catalog",
        ],
        "redshift": [
            "current_namespace()", "last_user_query_id()", "slice_num()",
            "user_is_member_of('a', 'b')", "role_is_member_of('a', 'b')", "has_assumerole_privilege('a', 'b', 'c')",
        ],
        "mysql": [
            "version()", "user()", "database()", "schema()", "connection_id()", "found_rows()", "row_count()",
            "current_role()", "icu_version()", "ps_current_thread_id()", "current_user",
        ],
        "tsql": [
            "HOST_NAME()", "HOST_ID()", "APP_NAME()", "SERVERPROPERTY('MachineName')", "CONNECTIONPROPERTY('a')",
            "DB_NAME()", "DB_ID()", "ORIGINAL_LOGIN()", "SUSER_SNAME()", "SUSER_NAME()", "SUSER_ID()", "USER_NAME()",
            "USER_ID()", "IS_MEMBER('a')", "IS_SRVROLEMEMBER('a')", "HAS_PERMS_BY_NAME('a', 'b', 'c')",
            "OBJECT_NAME(1)", "OBJECT_ID('customers')", "OBJECT_SCHEMA_NAME(1)", "SCHEMA_NAME()", "COL_NAME(1, 1)",
            "COL_LENGTH('customers', 'ssn')", "COLUMNPROPERTY(1, 'a', 'b')", "OBJECTPROPERTY(1, 'a')",
            "DATABASEPROPERTYEX('a', 'b')", "SESSION_CONTEXT(N'a')", "CONTEXT_INFO()", "TYPE_NAME(1)",
            "SCOPE_IDENTITY()", "XACT_STATE()", "CURRENT_USER",
        ],
        "trino": ["version()", "current_user", "current_catalog", "current_groups()"],
        "snowflake": ["current_account()", "current_region()", "current_role()", "current_warehouse()"],
    }  # fmt: skip

    @pytest.mark.parametrize(
        ("dialect", "call"), [(dialect, call) for dialect, calls in REPORTS.items() for call in calls]
    )
    def test_a_function_that_reports_on_the_session_or_the_server_is_refused(self, dialect, call):
        """In its own engine's reading, and as Trino text, which is what the firewall reads first."""
        sql = f"SELECT id, {call} FROM orders"
        for read in (dialect, "trino"):
            try:
                assert _blocked(sql, read), (call, read)
            except sqlglot.errors.SqlglotError:
                assert read == "trino"

    @pytest.mark.parametrize("dialect", ["trino", "postgres", "redshift", "mysql", "tsql"])
    @pytest.mark.parametrize(
        "call",
        [
            "current_date", "current_timestamp", "now()", "current_time", "localtimestamp",
            "CAST(current_timestamp AS date)", "extract(year FROM current_date)",
        ],
    )  # fmt: skip
    def test_the_clock_is_not_a_report_on_the_session(self, call, dialect):
        assert _blocked(f"SELECT id, {call} FROM orders", dialect) == []

    def test_the_clock_of_trino_and_tsql(self):
        assert _blocked("SELECT current_timezone(), date_add('day', 1, now()) FROM orders", "trino") == []
        assert _blocked("SELECT GETDATE(), SYSDATETIME() FROM orders", "tsql") == []

    def test_a_core_set_of_names_is_blocked_in_every_dialect(self):
        core = {
            "copy", "dblink", "dblink_connect", "dblink_connect_u", "dblink_disconnect", "dblink_exec",
            "lo_close", "lo_creat", "lo_create", "lo_export", "lo_from_bytea", "lo_import", "lo_open", "lo_put",
            "lo_truncate", "lo_truncate64", "lo_unlink", "lowrite", "pg_ls_dir", "pg_read_binary_file",
            "pg_read_file", "pg_sleep", "pg_stat_file",
        }  # fmt: skip
        for dialect in DIALECTS:
            assert core <= dangerous_sql_functions(dialect)

    def test_ordinary_functions_are_not_blocked(self):
        sql = (
            "SELECT date_trunc('month', created_at), count(*), sum(amount), max(lower(status)), "
            "coalesce(region, 'n/a'), CAST(id AS varchar), json_extract_scalar(payload, '$.a') "
            "FROM orders GROUP BY 1, 5, 6, 7"
        )
        for dialect in ("trino", "postgres"):
            assert _blocked(sql, dialect) == []


# ── the list a restricted grant may use ─────────────────────────────────────

_EVERYDAY = [
    "SELECT date_trunc('month', created_at) AS m, count(*) AS n, sum(amount) FROM orders GROUP BY 1",
    "SELECT status, avg(amount), min(amount), max(amount), stddev(amount) FROM orders GROUP BY status",
    "SELECT id, coalesce(region, 'n/a'), nullif(status, ''), CASE WHEN amount > 0 THEN 1 ELSE 0 END FROM orders",
    "SELECT lower(name), upper(name), trim(name), length(name), substr(name, 1, 3), replace(name, 'a', 'b') FROM t",
    "SELECT concat(a, '-', b), split_part(a, '-', 1), regexp_replace(a, '[0-9]', ''), strpos(a, 'x') FROM orders",
    "SELECT CAST(amount AS decimal(10, 2)), TRY_CAST(code AS integer), round(amount, 2), abs(amount) FROM orders",
    "SELECT date_add('day', 7, created_at), date_diff('day', created_at, shipped_at), year(created_at) FROM orders",
    "SELECT date_format(created_at, '%Y-%m'), date_parse(day, '%Y-%m-%d'), from_unixtime(ts) FROM orders",
    "SELECT current_date, current_timestamp, now(), extract(year FROM created_at) FROM orders",
    "SELECT row_number() OVER (PARTITION BY region ORDER BY amount DESC), rank() OVER (ORDER BY amount) FROM orders",
    "SELECT lag(amount) OVER (ORDER BY created_at), sum(amount) OVER (ORDER BY created_at) FROM orders",
    "SELECT approx_distinct(customer_id), approx_percentile(amount, 0.5), count_if(amount > 10) FROM orders",
    "SELECT array_agg(id), max_by(id, amount), min_by(id, amount), arbitrary(status) FROM orders",
    "SELECT json_extract_scalar(payload, '$.a'), json_extract(payload, '$.b'), cardinality(tags) FROM orders",
    "SELECT element_at(tags, 1), contains(tags, 'x'), array_join(tags, ','), transform(tags, t -> upper(t)) FROM t",
    "SELECT greatest(a, b), least(a, b), mod(a, 2), power(a, 2), sqrt(a), ln(a), floor(a), ceil(a) FROM orders",
    "SELECT if(amount > 0, 'pos', 'neg'), try(1 / amount), typeof(amount), format('%s', id) FROM orders",
    "SELECT listagg(name, ',') WITHIN GROUP (ORDER BY name), bool_or(flag), every(flag) FROM orders",
    "SELECT to_hex(md5(to_utf8(name))), url_decode(u), from_iso8601_date(d), at_timezone(ts, 'UTC') FROM orders",
    "SELECT id FROM orders WHERE EXISTS (SELECT 1 FROM orders o WHERE o.id = orders.id) AND amount BETWEEN 1 AND 2",
    "SELECT t.x FROM orders CROSS JOIN UNNEST(tags) AS t(x)",
]

_EVERYDAY_POSTGRES = [
    "SELECT to_char(created_at, 'YYYY-MM'), date_part('year', created_at), age(shipped_at, created_at) FROM orders",
    "SELECT string_agg(name, ','), percentile_cont(0.5) WITHIN GROUP (ORDER BY amount) FROM orders",
    "SELECT mode() WITHIN GROUP (ORDER BY status) FROM orders",
    "SELECT initcap(name), btrim(name), left(name, 2), right(name, 2), md5(name), to_date(d, 'YYYYMMDD') FROM orders",
    "SELECT jsonb_extract_path_text(payload, 'a'), jsonb_array_length(items), jsonb_build_object('a', id) FROM orders",
    "SELECT make_date(2024, 1, 1), to_timestamp(ts), width_bucket(amount, 0, 100, 10), trunc(amount) FROM orders",
    "SELECT array_length(tags, 1), array_to_string(tags, ','), string_to_array(csv, ',') FROM orders",
    "SELECT num_nulls(a, b), regexp_match(name, '^a'), quote_literal(name), timezone('UTC', ts) FROM orders",
]


class TestTheAllowlist:
    @pytest.mark.parametrize("sql", _EVERYDAY)
    def test_everyday_trino_statements_are_listed(self, sql):
        assert _unlisted(sql, "trino") == []
        assert _blocked(sql, "trino") == []

    @pytest.mark.parametrize("sql", _EVERYDAY + _EVERYDAY_POSTGRES)
    def test_everyday_postgres_statements_are_listed(self, sql):
        """The SQL writer may be asked for PostgreSQL; the firewall reads its text as Trino too."""
        for dialect in ("postgres", "trino"):
            try:
                assert _unlisted(sql, dialect) == []
            except sqlglot.errors.SqlglotError:
                assert dialect == "postgres"  # Trino-only syntax; nothing to list

    @pytest.mark.parametrize(
        ("call", "label"),
        [
            ("net_revenue(id)", "net_revenue"),
            ("export_rows('select ssn from customers')", "export_rows"),
            ("row_to_xml(id)", "row_to_xml"),
            ("reporting.net_revenue(id)", "reporting.net_revenue"),
            ("pg_catalog.lower(name)", "pg_catalog.lower"),
            ("a.b.lower(name)", "a.b.lower"),
            ("version()", "CurrentVersion"),
            ("current_user", "CurrentUser"),
            ("current_catalog", "CurrentCatalog"),
        ],
    )
    def test_anything_else_is_not(self, call, label):
        assert _unlisted(f"SELECT {call} FROM orders") == [label]

    @pytest.mark.parametrize("keyword", ["current_schema", "current_role", "session_user", "user"])
    def test_a_session_keyword_sqlglot_reads_as_a_column_is_not_judged_here(self, keyword):
        """Recorded as it behaves: written without parentheses these are column nodes to the parser.

        They report who the session is, not data. The column checks see them as
        a column of that name; nothing here sees a function.
        """
        assert _functions(f"SELECT {keyword} FROM orders") == []

    @pytest.mark.parametrize("name", sorted(_READS_WHAT_ITS_TEXT_NAMES))
    def test_no_blocked_call_is_listed(self, name):
        sql = f"SELECT id, {_READS_WHAT_ITS_TEXT_NAMES[name]} FROM orders"
        for dialect in ("trino", "postgres"):
            try:
                assert _unlisted(sql, dialect)
            except sqlglot.errors.SqlglotError:
                continue

    def test_a_name_that_cannot_be_read_is_not_listed(self):
        assert _unlisted('SELECT U&"lo\\0077er"(name) FROM orders') == [UNREADABLE_FUNCTION_NAME]

    def test_a_qualified_call_is_never_listed_even_under_a_listed_name(self):
        assert "lower" in ALLOWED_PLAIN_FUNCTIONS or "Lower" in ALLOWED_TYPED_FUNCTIONS
        assert _unlisted("SELECT reporting.lower(name) FROM orders") == ["reporting.lower"]

    def test_a_function_result_field_is_not_a_qualified_call(self):
        """``f(x).field`` reads a field of the result; the call itself is unqualified."""
        assert _unlisted("SELECT CAST(ROW(1, 2) AS ROW(a integer, b integer)).a FROM orders") == []


class TestTheListsThemselves:
    def test_no_plain_name_is_blocked_in_any_dialect(self):
        """A name on both lists would be refused for everybody and allowed for nobody: a mistake either way."""

        class Anonymous:
            parent = None

            def __init__(self, name: str) -> None:
                self.name = name

        clashes = {
            (name, dialect)
            for name in ALLOWED_PLAIN_FUNCTIONS
            for dialect in DIALECTS
            if blocked_function_reason(Anonymous(name), dialect) is not None
        }
        assert clashes == set()

    def test_plain_names_are_lower_case_identifiers(self):
        assert all(name == name.lower() and name.isidentifier() for name in ALLOWED_PLAIN_FUNCTIONS)

    def test_no_plain_name_reports_on_the_session_or_the_server(self):
        """Names that mean "who, where, which server" in some engine the product runs SQL on."""
        reports = {
            "version", "user", "current_user", "session_user", "system_user", "current_role", "current_database",
            "current_schema", "current_schemas", "current_catalog", "current_query", "database", "schema",
            "connection_id", "found_rows", "row_count", "last_insert_id", "inet_server_addr", "inet_server_port",
            "inet_client_addr", "inet_client_port", "host_name", "app_name", "db_name", "db_id", "object_id",
            "object_name", "schema_name", "suser_name", "suser_sname", "user_name", "serverproperty",
            "connectionproperty", "session_context", "context_info", "col_name", "col_length", "has_table_privilege",
            "has_column_privilege", "has_schema_privilege", "has_database_privilege", "to_regclass", "to_regproc",
            "obj_description", "col_description", "shobj_description", "currval", "lastval", "txid_current",
            "current_groups", "current_namespace", "current_user_id", "slice_num",
        }  # fmt: skip
        assert ALLOWED_PLAIN_FUNCTIONS.isdisjoint(reports)

    def test_no_row_function_column_name_is_missing_from_the_whole_row_check(self):
        """Each of these takes a whole row; all are listed functions, so the column form must be caught elsewhere."""
        assert {"to_json", "to_jsonb", "row_to_json"} <= ROW_FUNCTION_COLUMN_NAMES

    def test_the_two_typed_lists_do_not_overlap(self):
        assert ALLOWED_TYPED_FUNCTIONS.isdisjoint(REVIEWED_REFUSED_TYPED_FUNCTIONS)

    def test_every_function_type_of_the_installed_sqlglot_has_been_looked_at(self):
        """Fails after a sqlglot upgrade that adds a function type.

        A new type is refused for a restricted grant until somebody decides: put
        it on ``ALLOWED_TYPED_FUNCTIONS`` when its result depends on its
        arguments alone, on ``REVIEWED_REFUSED_TYPED_FUNCTIONS`` otherwise
        (``docs/cn/interfaces/sql-function-policy.md``).
        """

        def subclasses(cls: type) -> set[type]:
            found = set(cls.__subclasses__())
            return found | {deeper for sub in found for deeper in subclasses(sub)}

        installed = {cls.__name__ for cls in subclasses(exp.Func)} - {"AggFunc"}
        looked_at = ALLOWED_TYPED_FUNCTIONS | REVIEWED_REFUSED_TYPED_FUNCTIONS
        assert installed - looked_at == set(), "new sqlglot function types: decide and list them"
        assert looked_at - installed == set(), "listed types the installed sqlglot no longer has: remove them"

    @pytest.mark.parametrize(
        "kind",
        [
            "CurrentUser", "CurrentSchema", "CurrentDatabase", "CurrentCatalog", "SessionUser", "CurrentVersion",
            "ReadCSV", "ReadParquet", "Predict", "GenerateText", "VectorSearch", "ToFile", "Columns", "Apply",
            "Anonymous", "AnonymousAggFunc", "ParameterizedAgg", "CombinedAggFunc", "SafeFunc", "NetFunc",
            "JSONTable", "XMLTable", "OpenJSON", "NextValueFor", "ObjectId",
        ],
    )  # fmt: skip
    def test_types_that_must_stay_off_the_list(self, kind):
        assert kind not in ALLOWED_TYPED_FUNCTIONS
        assert kind in REVIEWED_REFUSED_TYPED_FUNCTIONS

    def test_the_module_exports_one_judgment(self):
        assert callable(allowlist.unlisted_function)


# ── relations and variables that reach past a data domain ───────────────────


def _reasons(sql: str, dialect: str) -> set[str]:
    parsed = sqlglot.parse_one(sql, read=dialect)
    return {reason for node in parsed.walk() if (reason := dangerous_sql_ast_reason(node, dialect, sql))}


class TestSystemRelationsAndVariables:
    @pytest.mark.parametrize("dialect", ["postgres", "redshift"])
    @pytest.mark.parametrize(
        ("sql", "relation"),
        [
            ("SELECT most_common_vals FROM pg_stats WHERE attname = 'ssn'", "pg_stats"),
            ("SELECT id, (SELECT max(setting) FROM pg_settings) FROM orders", "pg_settings"),
            ("SELECT * FROM orders o JOIN pg_stat_activity a ON true", "pg_stat_activity"),
            ("SELECT usename FROM pg_catalog.pg_user", "pg_user"),
            ('SELECT * FROM "pg_shadow"', "pg_shadow"),
            ("SELECT * FROM PG_CLASS", "pg_class"),
            ("WITH x AS (SELECT * FROM pg_tables) SELECT * FROM x", "pg_tables"),
            ("SELECT querytxt FROM stl_query", "stl_query"),
            ("SELECT * FROM svv_table_info", "svv_table_info"),
        ],
    )
    def test_a_catalog_reached_by_a_bare_name_is_refused_where_the_search_path_holds_it(self, sql, relation, dialect):
        assert _reasons(sql, dialect) == {f"SystemCatalog({relation})"}

    @pytest.mark.parametrize("dialect", ["trino", "mysql", "tsql"])
    def test_the_same_name_elsewhere_is_an_ordinary_table(self, dialect):
        """Athena, MySQL and SQL Server resolve a bare name in the source's own database only."""
        assert _reasons("SELECT * FROM pg_stats", dialect) == set()

    @pytest.mark.parametrize("dialect", ["postgres", "redshift"])
    def test_a_table_of_that_name_in_a_schema_of_the_source_is_not_a_catalog(self, dialect):
        assert _reasons("SELECT * FROM public.pg_orders_archive", dialect) == set()

    @pytest.mark.parametrize(
        ("sql", "dialect"),
        [
            ("SELECT @@version, id FROM orders", "mysql"),
            ("SELECT @@global.datadir FROM orders", "mysql"),
            ("SELECT @@version, id FROM orders", "trino"),
            ("SELECT @@SERVERNAME, id FROM orders", "tsql"),
        ],
    )
    def test_a_server_variable_is_refused(self, sql, dialect):
        assert _reasons(sql, dialect) & {"SystemVariable", "SessionParameter"}

    @pytest.mark.parametrize(
        ("dialect", "keyword"),
        [
            ("postgres", "user"), ("postgres", "session_user"), ("postgres", "current_schema"),
            ("postgres", "current_role"), ("postgres", "system_user"), ("postgres", "current_catalog"),
            ("redshift", "user"), ("redshift", "session_user"), ("redshift", "current_schema"),
            ("tsql", "user"), ("tsql", "session_user"), ("tsql", "system_user"),
            ("trino", "current_schema"), ("trino", "current_path"),
        ],
    )  # fmt: skip
    def test_a_session_keyword_without_parentheses_is_refused_on_the_text_for_its_engine(self, dialect, keyword):
        """Unquoted, the engine runs it as a function. sqlglot gives some a type of their own (refused as functions)."""
        for written in (keyword, keyword.upper()):
            sql = f"SELECT {written}, id FROM orders"
            typed = any(blocked_function_reason(f, dialect) for f in _functions(sql, dialect))
            assert typed or f"SessionKeyword({keyword})" in _reasons(sql, dialect)

    @pytest.mark.parametrize(
        ("dialect", "sql"),
        [
            # Quoted, it is a column of that name.
            ("postgres", 'SELECT "user", "current_schema" FROM orders'),
            ("tsql", "SELECT [user], [session_user] FROM orders"),
            ("mysql", "SELECT `user`, `current_user` FROM orders"),
            ("trino", 'SELECT "current_schema" FROM orders'),
            # Qualified, it is a column too.
            ("postgres", "SELECT o.user, o.session_user FROM orders o"),
            # Where the word is no keyword, it is an ordinary column: Athena tables do have a ``user`` column.
            ("trino", "SELECT user, session_user, system_user FROM orders"),
            ("mysql", "SELECT user, session_user FROM orders"),
        ],
    )
    def test_the_same_word_as_a_column_is_not_refused(self, dialect, sql):
        assert not any(reason.startswith("SessionKeyword") for reason in _reasons(sql, dialect))

    def test_a_trino_column_named_user_is_refused_once_it_is_written_for_postgresql(self):
        """The text PostgreSQL gets says ``user`` unquoted, which there is the session's account, not the column."""
        written = sqlglot.transpile("SELECT user, id FROM orders", read="trino", write="postgres")[0]
        assert "SessionKeyword(user)" in _reasons(written, "postgres")
        quoted = sqlglot.transpile('SELECT "user", id FROM orders', read="trino", write="postgres")[0]
        assert _reasons(quoted, "postgres") == set()

    def test_the_built_ins_postgresql_reads_a_row_through(self):
        """From the catalogs of PostgreSQL 15 to 17 (see ``ROW_FUNCTION_COLUMN_NAMES``); taking one out fails here."""
        assert {
            "any_value", "array_agg", "concat", "hash_record", "hstore", "json_agg", "json_agg_strict",
            "json_build_array", "jsonb_agg", "jsonb_agg_strict", "jsonb_build_array", "quote_literal", "quote_nullable",
            "record_out", "record_send", "row_to_json", "to_json", "to_jsonb",
        } <= ROW_FUNCTION_COLUMN_NAMES  # fmt: skip

    @pytest.mark.parametrize("sql", ["SELECT id FROM orders WHERE region = :region", "SELECT @x, id FROM orders"])
    def test_a_named_parameter_or_a_user_variable_is_not_a_server_variable(self, sql):
        assert _reasons(sql, "trino") == set()
        assert _reasons(sql, "mysql") == set()

    @pytest.mark.parametrize(
        ("name", "qualifiers", "expected"),
        [
            ("pg_stats", (), "pg_stats"),
            ("PG_STATS", ("", ""), "pg_stats"),
            ("columns", ("", "information_schema"), "information_schema.columns"),
            ("user", ("", "mysql"), "mysql.user"),
            ("objects", ("", "sys"), "sys.objects"),
            ("queries", ("system", "runtime"), "system.runtime.queries"),
            ("customers$files", (), "customers$files"),
            ("orders$partitions", ("awsdatacatalog", "sales"), "awsdatacatalog.sales.orders$partitions"),
            ("stv_recents", (), "stv_recents"),
            ("orders", (), None),
            ("orders", ("awsdatacatalog", "sales"), None),
            ("system_log", ("", "sales"), None),
            ("sys_user", (), None),
        ],
    )
    def test_which_names_are_system_or_metadata_relations(self, name, qualifiers, expected):
        assert system_relation_name(name, *qualifiers) == expected
