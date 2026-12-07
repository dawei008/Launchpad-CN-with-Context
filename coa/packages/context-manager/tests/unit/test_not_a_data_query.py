# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A generated statement that is not a data query ends its strategy, not the request.

The firewall refuses, for a caller without ``viewSource``, a statement that reads
no stored table or returns only text from itself (the schema-echo guard). That
refusal says nothing about the caller's rights, so the strategy that produced
the statement has no answer and the next one (and Tier 3) may. Every other
denial - table allowlist, column denylist, a malformed grant, the Cedar policy,
a relation or statement the firewall cannot check - still ends the request
with 403.

Four parts:

* which firewall denials carry a ``StatementRefusal`` (a closed list of two),
  that nothing else can make a denial non-terminal, and that the authorization
  checks are decided first - a statement of one of the two shapes that also
  names a table or column outside the grant is an access denial;
* each query path (VKG, NL->SQL, the execution primitive) on the real firewall
  with the seed policies;
* the layered case by role: ``data-analyst``, ``ontology-analyst`` and the
  service identity's ``mcp-service-reader`` ask a question only a document
  answers, and get the Tier 3 answer;
* a caller without ``viewSource`` whose question makes the model echo schema
  names: none of them reaches the synthesis prompt, the answer, the trace the
  caller receives or the stored record as the caller reads it.
"""

from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import coa_serve
import pytest
from coa_common.constants import StructuredBackend
from coa_serve.clients.base import STOP_REASON_MAX_TOKENS, ConverseResult, VectorHit
from coa_serve.clients.base import QueryResult as ExecQueryResult
from coa_serve.clients.vkg import VKGClient, VKGResult, VKGTranslationError
from coa_serve.exceptions import AccessDeniedError, NoResultError
from coa_serve.models import InvokeRequest
from coa_serve.orchestrator import Orchestrator
from coa_serve.query_trace_actions import record_view
from coa_serve.query_trace_store import AnsweredBy, QueryTraceInput, Status, answered_by_of, build_record
from coa_serve.schema_visibility import scrub_query_result
from coa_serve.sql_execution import SqlExecutionService, SqlExecutionStatus
from coa_serve.tier1.metric_resolver import MetricMatch
from coa_serve.tier2.cedar_authorizer import CedarDecision, RealCedarAuthorizer
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.ontop.vkg_translator import VKGTranslator
from coa_serve.tier2.sql_firewall import (
    NOT_A_DATA_QUERY_STATUS,
    FirewallResult,
    SQLFirewall,
    StatementRefusal,
    not_a_data_query_detail,
    statement_refusal,
)
from coa_serve.tier2.strategy import (
    NotADataQuery,
    StrategyContext,
    StrategyOption,
    StructuredQueryTier,
    reads_no_stored_table,
)
from coa_serve.tier3.knowledge_retriever import KnowledgeRetriever
from coa_serve.tier3.synthesizer import Synthesizer
from coa_serve.tier3.vector_retriever import VectorRetriever
from coa_serve.trace import TraceCollector

NS = "demo"
_VKG_ENDPOINT = "http://vkg.test-services.local:8080"

# The three identities that hold no ``viewSource``: the role for people who only
# ask, the one that also sees the ontology, and the service identity's own.
SCHEMA_BLIND_ROLES = ("data-analyst", "ontology-analyst", "mcp-service-reader")

# Statements the model writes when the tables hold nothing for the question.
NO_TABLE_SQL = "SELECT 'Lighthouse score' AS answer"
CONSTANT_SQL = "SELECT 'preferred' AS status FROM suppliers"
DATA_SQL = "SELECT id FROM orders"

DOCUMENT_ANSWER = "A supplier keeps preferred status with a Lighthouse score of 85 or more."


def _firewall() -> SQLFirewall:
    return SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))


def _profile(role: str, **grant) -> dict:
    return {"userId": "u", "resourceRoles": [{"role": role, "resourceUID": NS}], **grant}


def _steps(trace: TraceCollector, name: str) -> list:
    return [s for s in trace.steps if s.step == name]


# ── 1. Which denials are statement refusals ─────────────────────────────────


@pytest.mark.unit
class TestTheClosedList:
    def test_the_list_has_exactly_two_members(self):
        """A third member is a decision about what may fall through: review it, then change this."""
        assert {kind.value for kind in StatementRefusal} == {"no_table", "constant_projection"}

    def test_only_the_schema_echo_guard_marks_a_denial(self):
        """One call in the whole package passes a kind, and one place builds a marked result.

        Read from the source so that a new ``_deny(..., not_a_data_query=...)`` or a
        ``FirewallResult(..., not_a_data_query=...)`` anywhere in serve fails here.
        """
        marked_calls: list[tuple[str, str, str]] = []
        positional: list[str] = []
        for path in sorted(Path(coa_serve.__file__).parent.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                callee = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "?")
                if callee == "FirewallResult" and len(node.args) > 3:
                    # The kind is the fourth field: it is only ever passed by name.
                    positional.append(f"{path.name}:{node.lineno}")
                keyword = next((k for k in node.keywords if k.arg == "not_a_data_query"), None)
                if keyword is None:
                    continue
                is_log_line = isinstance(node.func, ast.Attribute) and ast.unparse(node.func.value) == "logger"
                if not is_log_line:
                    marked_calls.append((path.name, callee, ast.unparse(keyword.value)))

        assert positional == []
        assert sorted(marked_calls) == [
            # _deny's own construction of the result, from its keyword argument ...
            ("sql_firewall.py", "FirewallResult", "not_a_data_query"),
            # ... and the one caller that passes a kind: the schema-echo guard.
            ("sql_firewall.py", "_deny", "echo[1]"),
        ]

    def test_deny_marks_nothing_unless_told(self):
        result = SQLFirewall._deny("some new rule")
        assert result.denied and result.not_a_data_query is None
        assert statement_refusal(result) is None

    def test_a_kind_cannot_ride_on_an_allowed_statement(self):
        with pytest.raises(ValueError, match="only set on a denied result"):
            FirewallResult(denied=False, authorized_sql=DATA_SQL, not_a_data_query=StatementRefusal.NO_TABLE)

    @pytest.mark.parametrize("stand_in", ["no_table", True, 1, object()])
    def test_only_a_member_of_the_enum_counts(self, stand_in):
        """A string that spells a kind, or any other value on the field, leaves the denial terminal."""
        result = FirewallResult(denied=True, authorized_sql="", reason="r", not_a_data_query=stand_in)
        assert statement_refusal(result) is None

    def test_a_test_double_is_not_a_statement_refusal(self):
        assert statement_refusal(MagicMock(denied=True)) is None

    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(
        ("sql", "kind"),
        [
            (NO_TABLE_SQL, StatementRefusal.NO_TABLE),
            ("SELECT 'sales_db.customers' AS t UNION ALL SELECT 'x'", StatementRefusal.NO_TABLE),
            ("SELECT x FROM (VALUES ('sales.orders'), ('b')) AS v(x)", StatementRefusal.NO_TABLE),
            (CONSTANT_SQL, StatementRefusal.CONSTANT_PROJECTION),
            ("SELECT id FROM orders UNION ALL SELECT 'ssn' FROM orders", StatementRefusal.CONSTANT_PROJECTION),
        ],
    )
    def test_the_echo_guard_names_its_kind_for_every_schema_blind_role(self, role, sql, kind):
        result = _firewall().evaluate(sql, _profile(role), namespace=NS)
        assert result.denied and result.authorized_sql == ""
        assert statement_refusal(result) is kind

    @pytest.mark.parametrize("role", ["data-steward", "namespace-owner"])
    def test_a_source_viewer_is_not_refused_at_all(self, role):
        assert not _firewall().evaluate(NO_TABLE_SQL, _profile(role), namespace=NS).denied

    @pytest.mark.parametrize(
        ("sql", "grant", "dialect", "reason"),
        [
            # The grant does not include the table, or the column.
            (
                "SELECT id FROM customers",
                {"tableAllowlist": ["orders"]},
                "trino",
                "Access denied to table(s): customers",
            ),
            (
                "SELECT ssn FROM customers",
                {"columnDenylist": {"customers": ["ssn"]}},
                "trino",
                "Access denied to column(s): customers.ssn",
            ),
            (
                "SELECT * FROM customers",
                {"columnDenylist": {"customers": ["ssn"]}},
                "trino",
                "Access denied: SELECT * may expose restricted columns of 'customers'",
            ),
            # The grant itself cannot be read.
            (DATA_SQL, {"tableAllowlist": "orders"}, "trino", "Invalid tableAllowlist format: expected list"),
            (DATA_SQL, {"columnDenylist": ["ssn"]}, "trino", "Invalid columnDenylist format: expected mapping"),
            (
                DATA_SQL,
                {"columnDenylist": {"orders": "ssn"}},
                "trino",
                "Invalid columnDenylist format for table 'orders': expected list",
            ),
            # A data query the firewall cannot check: both name what the grant excludes.
            (
                "SELECT o.id FROM orders o JOIN customers (NOLOCK) ON 1 = 1",
                {"tableAllowlist": ["orders"]},
                "tsql",
                "Query reads a relation the firewall cannot attribute to stored tables: TableFunction(customers)",
            ),
            (
                "SELECT c.ssn FROM (TABLE customers) c",
                {"columnDenylist": {"customers": ["ssn"]}},
                "trino",
                "Query could not be parsed for authorization",
            ),
        ],
    )
    def test_every_other_denial_is_terminal(self, sql, grant, dialect, reason):
        result = _firewall().evaluate(sql, _profile("data-analyst", **grant), namespace=NS, dialect=dialect)
        assert result.denied
        assert result.reason == reason
        assert result.not_a_data_query is None and statement_refusal(result) is None

    def test_a_policy_denial_is_terminal(self):
        class _Deny:
            def authorize(self, **kwargs):
                return CedarDecision(allowed=False, reason="no policy permits query")

            def can_view_source(self, **kwargs):
                return True

        result = SQLFirewall(cedar_authorizer=_Deny()).evaluate(DATA_SQL, {"userId": "u"}, namespace=NS)
        assert result.denied and result.reason == "no policy permits query"
        assert statement_refusal(result) is None

    def test_a_policy_evaluation_failure_is_terminal(self):
        class _Broken:
            def authorize(self, **kwargs):
                raise RuntimeError("policy store unreachable")

            def can_view_source(self, **kwargs):
                return True

        result = SQLFirewall(cedar_authorizer=_Broken()).evaluate(DATA_SQL, {"userId": "u"}, namespace=NS)
        assert result.denied and result.reason == "Authorization policy evaluation failed"
        assert statement_refusal(result) is None

    @pytest.mark.parametrize("no_role", [{"userId": "u", "resourceRoles": []}, {"userId": "u"}])
    @pytest.mark.parametrize("sql", [DATA_SQL, NO_TABLE_SQL, CONSTANT_SQL])
    def test_a_principal_without_a_role_is_denied_whatever_the_statement(self, no_role, sql):
        """The policy decides before the echo guard: a statement of an echo shape is no way past it."""
        firewall = _firewall()
        assert firewall.authorize_namespace(NS, no_role).denied  # the door every query passes first
        result = firewall.evaluate(sql, no_role, namespace=NS)
        assert result.denied and result.reason == "no authorization roles resolved for caller"
        assert statement_refusal(result) is None

    # ── The two shapes, asked under a table or column restriction ───────────
    #
    # The authorization checks run first, so a statement of an echo shape that
    # also runs into the grant is an access denial - the same one, with the same
    # reason, that a caller holding viewSource gets for the same statement.

    _ECHO_SHAPED_OUTSIDE_THE_GRANT = [
        ("SELECT 'x' FROM customers", {"tableAllowlist": ["orders"]}, "trino", "Access denied to table(s): customers"),
        (
            "SELECT 'x' FROM customers WHERE ssn = '1'",
            {"columnDenylist": {"customers": ["ssn"]}},
            "trino",
            "Access denied to column(s): customers.ssn",
        ),
        (
            "SELECT 'x' FROM orders WHERE EXISTS (SELECT 1 FROM customers)",
            {"tableAllowlist": ["orders"]},
            "trino",
            "Access denied to table(s): customers",
        ),
        (
            "SELECT 'x' FROM orders UNION ALL SELECT ssn FROM customers",
            {"columnDenylist": {"customers": ["ssn"]}},
            "trino",
            "Access denied to column(s): customers.ssn",
        ),
        # The two refusals kept off the list, with a constant projection.
        (
            "SELECT 'x' FROM orders o JOIN customers (NOLOCK) ON 1 = 1",
            {"tableAllowlist": ["orders"]},
            "tsql",
            "Query reads a relation the firewall cannot attribute to stored tables: TableFunction(customers)",
        ),
        (
            "SELECT 'x' FROM (TABLE customers) c",
            {"columnDenylist": {"customers": ["ssn"]}},
            "trino",
            "Query could not be parsed for authorization",
        ),
        # A grant that cannot be read.
        (NO_TABLE_SQL, {"tableAllowlist": "orders"}, "trino", "Invalid tableAllowlist format: expected list"),
        (CONSTANT_SQL, {"columnDenylist": ["ssn"]}, "trino", "Invalid columnDenylist format: expected mapping"),
    ]

    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(("sql", "grant", "dialect", "reason"), _ECHO_SHAPED_OUTSIDE_THE_GRANT)
    def test_an_echo_shaped_statement_outside_the_grant_is_an_access_denial(self, role, sql, grant, dialect, reason):
        firewall = _firewall()
        blind = firewall.evaluate(sql, _profile(role, **grant), namespace=NS, dialect=dialect)
        assert blind.denied and blind.reason == reason
        assert blind.not_a_data_query is None and statement_refusal(blind) is None

        # Not a rule for the schema-blind only: the caller who may see the source is told the same.
        viewer = firewall.evaluate(sql, _profile("data-steward", **grant), namespace=NS, dialect=dialect)
        assert viewer.denied and viewer.reason == reason

    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(
        ("sql", "grant", "kind"),
        [
            # Reads no table: no restriction can be about it.
            (NO_TABLE_SQL, {"tableAllowlist": ["orders"]}, StatementRefusal.NO_TABLE),
            (NO_TABLE_SQL, {"tableAllowlist": []}, StatementRefusal.NO_TABLE),
            (NO_TABLE_SQL, {"columnDenylist": {"customers": ["ssn"]}}, StatementRefusal.NO_TABLE),
            ("SELECT x FROM (VALUES ('a'), ('b')) AS v(x)", {"tableAllowlist": ["orders"]}, StatementRefusal.NO_TABLE),
            (
                "SELECT x FROM UNNEST(ARRAY['a']) AS u(x)",
                {"columnDenylist": {"customers": ["ssn"]}},
                StatementRefusal.NO_TABLE,
            ),
            # Reads only what the grant allows, and returns only its own text.
            ("SELECT 'x' FROM orders", {"tableAllowlist": ["orders"]}, StatementRefusal.CONSTANT_PROJECTION),
            (
                "SELECT 'x' FROM customers",
                {"columnDenylist": {"customers": ["ssn"]}},
                StatementRefusal.CONSTANT_PROJECTION,
            ),
        ],
    )
    def test_an_echo_shaped_statement_inside_the_grant_is_a_statement_refusal(self, role, sql, grant, kind):
        firewall = _firewall()
        result = firewall.evaluate(sql, _profile(role, **grant), namespace=NS)
        assert result.denied and result.authorized_sql == ""
        assert statement_refusal(result) is kind
        # The same statement under the same grant is simply allowed for a source viewer.
        assert not firewall.evaluate(sql, _profile("data-steward", **grant), namespace=NS).denied

    def test_a_policy_denial_wins_over_the_echo_guard(self):
        """Not only the grant: whatever the policy gate says is decided before the echo guard."""

        class _DenyQueryBlind:
            def authorize(self, **kwargs):
                return CedarDecision(allowed=False, reason="no policy permits query")

            def can_view_source(self, **kwargs):
                return False

        result = SQLFirewall(cedar_authorizer=_DenyQueryBlind()).evaluate(NO_TABLE_SQL, {"userId": "u"}, namespace=NS)
        assert result.denied and result.reason == "no policy permits query"
        assert statement_refusal(result) is None

    def test_the_detail_is_two_fixed_codes(self):
        assert not_a_data_query_detail(StatementRefusal.NO_TABLE) == {"skipped": "not_a_data_query", "kind": "no_table"}
        assert NOT_A_DATA_QUERY_STATUS == "not_a_data_query"


# ── 2. Each path on the real firewall ───────────────────────────────────────


def _vkg_client(*sqls: str, errors: tuple = ()) -> AsyncMock:
    """A VKG service that compiles to ``sqls`` in turn (``errors`` first)."""
    client = AsyncMock(spec=VKGClient)
    compiled = [
        VKGResult(sql=sql, dialect="trino", ontology_version="v1", source_table_refs=[], projection=None)
        for sql in sqls
    ]
    client.translate.side_effect = [*errors, *compiled]
    return client


def _executor(error: Exception | None = None) -> AsyncMock:
    executor = AsyncMock()
    if error is not None:
        executor.execute.side_effect = error
    else:
        executor.execute.return_value = ExecQueryResult(
            rows=[{"id": 1}], columns=["id"], row_count=1, truncated=False, duration_ms=3, engine="athena"
        )
    return executor


def _translator(client: AsyncMock, executor: AsyncMock, firewall: SQLFirewall | None = None) -> VKGTranslator:
    translator = VKGTranslator(vkg_endpoint=_VKG_ENDPOINT, firewall=firewall or _firewall(), query_executor=executor)
    translator._clients[NS] = client
    return translator


def _sparql_result(sparql: str = "SELECT ?s WHERE { ?s a :Supplier }"):
    result = MagicMock()
    result.valid = True
    result.sparql = sparql
    result.confidence = 0.8
    result.trace_steps = []
    result.tbox_context = None
    return result


def _ontop(client: AsyncMock, executor: AsyncMock, firewall: SQLFirewall | None = None) -> OntopStrategy:
    nl_to_sparql = AsyncMock()
    nl_to_sparql.translate.return_value = _sparql_result()
    return OntopStrategy(nl_to_sparql=nl_to_sparql, vkg_translator=_translator(client, executor, firewall))


def _nl_result(sql: str):
    result = MagicMock()
    result.sql = sql
    result.error = None
    result.confidence = 0.9
    result.retrieved_tables = ["suppliers"]
    result.expanded_tables = ["suppliers", "orders"]
    result.trace_steps = []
    result.data_source_id = "ds-1"
    result.table_sources = {}
    result.table_candidates = {}
    return result


def _nl_to_sql(sql: str, executor: AsyncMock, firewall: SQLFirewall | None = None) -> NLtoSQLStrategy:
    generator = AsyncMock()
    generator.generate.return_value = _nl_result(sql)
    return NLtoSQLStrategy(
        sql_generator=generator,
        firewall=firewall or _firewall(),
        query_executor=executor,
        oss_ontology_index="idx",
        max_shots=1,
    )


def _context(profile: dict) -> StrategyContext:
    return StrategyContext(embedding=None, profile=profile, options={"maxResults": 100}, trace=TraceCollector())


@pytest.mark.unit
class TestVkgPath:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_a_compiled_statement_that_reads_no_table_ends_the_strategy(self, role):
        executor = _executor()
        strategy = _ontop(_vkg_client(NO_TABLE_SQL), executor)
        context = _context(_profile(role))

        assert await strategy.resolve("what score keeps a supplier preferred", NS, context) is None

        executor.execute.assert_not_awaited()
        (firewall_step,) = _steps(context.trace, "t2.vkg.firewall")
        assert firewall_step.status == "not_a_data_query"
        assert firewall_step.detail == {"skipped": "not_a_data_query", "kind": "no_table"}
        # No authorization decision was made, so none is shown - least of all a denial.
        assert _steps(context.trace, "t2.vkg.authorize") == []
        assert not [s for s in context.trace.steps if s.status == "denied"]

    @pytest.mark.asyncio
    async def test_the_translator_reports_it_without_the_statement(self):
        executor = _executor()
        result = await _translator(_vkg_client(CONSTANT_SQL), executor).resolve(
            "SELECT ?s WHERE { ?s a :Supplier }", namespace=NS, profile=_profile("data-analyst")
        )

        assert result.error == "not_a_data_query" and result.query_result is None and result.executed_sql is None
        assert [(s.step, s.status) for s in result.trace_steps] == [
            ("t2.vkg.compile", "success"),
            ("t2.vkg.firewall", "not_a_data_query"),
        ]
        assert result.trace_steps[-1].detail == {"skipped": "not_a_data_query", "kind": "constant_projection"}
        executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_table_outside_the_grant_still_ends_the_request(self):
        executor = _executor()
        strategy = _ontop(_vkg_client("SELECT id FROM customers"), executor)
        context = _context(_profile("data-analyst", tableAllowlist=["orders"]))

        with pytest.raises(AccessDeniedError) as denied:
            await strategy.resolve("list customers", NS, context)

        assert denied.value.status_code == 403
        executor.execute.assert_not_awaited()
        assert [s.status for s in _steps(context.trace, "t2.vkg.authorize")] == ["denied"]
        assert [s.status for s in _steps(context.trace, "t2.vkg.firewall")] == ["denied"]

    @pytest.mark.asyncio
    async def test_a_denial_is_never_retried_whatever_its_reason_says(self):
        """The reason names the refused table; a table called ``vkg_...`` must not read as a VKG error."""
        client = _vkg_client("SELECT id FROM vkg_db.customers", "SELECT id FROM orders")
        strategy = _ontop(client, _executor())
        context = _context(_profile("data-analyst", tableAllowlist=["orders"]))

        with pytest.raises(AccessDeniedError):
            await strategy.resolve("list customers", NS, context)

        assert client.translate.await_count == 1
        assert _steps(context.trace, "t2.vkg.retry") == []

    @pytest.mark.asyncio
    async def test_a_denial_of_the_rewritten_query_ends_the_request_too(self):
        """After a translation failure the rewritten query is gated like the first one."""
        client = _vkg_client("SELECT id FROM customers", errors=(VKGTranslationError("Cannot translate"),))
        executor = _executor()
        strategy = _ontop(client, executor)
        context = _context(_profile("data-analyst", tableAllowlist=["orders"]))

        with pytest.raises(AccessDeniedError):
            await strategy.resolve("list customers", NS, context)

        assert client.translate.await_count == 2
        executor.execute.assert_not_awaited()
        (retry,) = _steps(context.trace, "t2.vkg.retry")
        # The retry step says that it failed, not what was refused.
        assert retry.status == "failed" and retry.detail == {"reason": "retry refused by firewall"}
        assert [s.status for s in _steps(context.trace, "t2.vkg.firewall")] == ["denied"]

    @pytest.mark.asyncio
    async def test_a_rewritten_query_that_reads_no_table_ends_the_strategy(self):
        client = _vkg_client(NO_TABLE_SQL, errors=(VKGTranslationError("Cannot translate"),))
        executor = _executor()
        strategy = _ontop(client, executor)
        context = _context(_profile("ontology-analyst"))

        assert await strategy.resolve("what score keeps a supplier preferred", NS, context) is None

        executor.execute.assert_not_awaited()
        assert [s.status for s in _steps(context.trace, "t2.vkg.firewall")] == ["not_a_data_query"]
        assert not [s for s in context.trace.steps if s.status == "denied"]


@pytest.mark.unit
class TestNlToSqlPath:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(("sql", "kind"), [(NO_TABLE_SQL, "no_table"), (CONSTANT_SQL, "constant_projection")])
    async def test_a_statement_that_is_not_a_data_query_ends_the_strategy(self, role, sql, kind):
        executor = _executor()
        strategy = _nl_to_sql(sql, executor)
        context = _context(_profile(role))

        assert await strategy.resolve("what score keeps a supplier preferred", NS, context) is None

        executor.execute.assert_not_awaited()
        (firewall_step,) = _steps(context.trace, "t2.sql.firewall")
        assert firewall_step.status == "not_a_data_query"
        assert firewall_step.detail == {"skipped": "not_a_data_query", "kind": kind}
        assert _steps(context.trace, "t2.sql.authorize") == []
        # The statement is not handed back to the writer for another try.
        assert strategy._sql_generator.generate.await_count == 1

    @pytest.mark.asyncio
    async def test_a_table_outside_the_grant_still_ends_the_request(self):
        executor = _executor()
        strategy = _nl_to_sql("SELECT id FROM customers", executor)
        context = _context(_profile("data-analyst", tableAllowlist=["orders"]))

        with pytest.raises(AccessDeniedError) as denied:
            await strategy.resolve("list customers", NS, context)

        assert denied.value.status_code == 403
        executor.execute.assert_not_awaited()
        assert [s.status for s in _steps(context.trace, "t2.sql.authorize")] == ["denied"]
        assert [s.status for s in _steps(context.trace, "t2.sql.firewall")] == ["denied"]

    @pytest.mark.asyncio
    async def test_a_data_query_still_runs(self):
        executor = _executor()
        result = await _nl_to_sql(DATA_SQL, executor).resolve("list orders", NS, _context(_profile("data-analyst")))

        assert result is not None and result.rows == [{"id": 1}]
        executor.execute.assert_awaited_once()


@pytest.mark.unit
class TestExecutionPrimitive:
    """What the SQL agent's ``execute_sql`` tool calls."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_not_a_data_query_is_its_own_outcome(self, role):
        executor = _executor()
        outcome = await SqlExecutionService(_firewall(), executor).execute(
            NO_TABLE_SQL, namespace=NS, profile=_profile(role)
        )

        assert outcome.status is SqlExecutionStatus.NOT_A_DATA_QUERY
        assert not outcome.denied and not outcome.ok
        assert outcome.refusal is StatementRefusal.NO_TABLE
        # The fixed code, never the firewall's own sentence.
        assert outcome.reason == "not_a_data_query"
        assert outcome.authorized_sql == "" and outcome.rows == []
        executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_access_denial_stays_a_denial(self):
        executor = _executor()
        outcome = await SqlExecutionService(_firewall(), executor).execute(
            "SELECT id FROM customers", namespace=NS, profile=_profile("data-analyst", tableAllowlist=["orders"])
        )

        assert outcome.status is SqlExecutionStatus.DENIED and outcome.denied
        assert outcome.refusal is None
        executor.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_an_echo_shaped_statement_outside_the_grant_is_a_denial_here_too(self, role):
        """What the SQL agent is told for such a statement is ``access_denied``, which ends its request."""
        executor = _executor()
        outcome = await SqlExecutionService(_firewall(), executor).execute(
            "SELECT 'x' FROM customers", namespace=NS, profile=_profile(role, tableAllowlist=["orders"])
        )

        assert outcome.status is SqlExecutionStatus.DENIED and outcome.denied
        assert outcome.reason == "Access denied to table(s): customers" and outcome.refusal is None
        executor.execute.assert_not_awaited()


# ── 3 and 4. Through the whole resolution ───────────────────────────────────


def _document_hit(text: str = "A supplier stays preferred with a Lighthouse score of 85 or more.") -> VectorHit:
    return VectorHit(
        id="c1",
        text=text,
        score=0.92,
        metadata={
            "source_doc": "doc-1",
            "source_doc_name": "supplier-policy.pdf",
            "label": "Policy",
            "type": "document",
        },
    )


def _layered(*, nl_sql: str, vkg_sql: str, executor: AsyncMock | None = None, answer: str = DOCUMENT_ANSWER):
    """The real orchestrator over the real tiers; only the model, the VKG service and the stores are stand-ins.

    Tier 1 finds no metric. Tier 2 runs NL->SQL, then the VKG path, on the real
    firewall with the seed policies. Tier 3 is the real retriever and synthesizer.
    """
    firewall = _firewall()
    executor = executor or _executor()
    bedrock = AsyncMock()
    bedrock.model_id = "model-x"
    bedrock.embed.return_value = [0.1] * 16
    bedrock.converse.return_value = ConverseResult(text=f"{answer}\n\n[CONFIDENCE: 0.85]")
    opensearch = AsyncMock()
    opensearch.search.return_value = [_document_hit()]

    metric_resolver = MagicMock()
    metric_resolver.match = AsyncMock(return_value=MetricMatch(found=False))
    metric_resolver.list_all.return_value = []

    nl_to_sql = _nl_to_sql(nl_sql, executor, firewall)
    vkg_client = _vkg_client(vkg_sql)
    ontop = _ontop(vkg_client, executor, firewall)
    orchestrator = Orchestrator(
        metric_resolver=metric_resolver,
        knowledge_retriever=KnowledgeRetriever(VectorRetriever(opensearch), None, Synthesizer(bedrock)),
        structured_query_tier=StructuredQueryTier(strategies=[nl_to_sql, ontop]),
        query_executor=executor,
        bedrock_client=bedrock,
        firewall=firewall,
    )
    return orchestrator, {
        "bedrock": bedrock,
        "executor": executor,
        "generator": nl_to_sql._sql_generator,
        "vkg_client": vkg_client,
    }


def _request(role: str, question: str, **options) -> InvokeRequest:
    # The sequential chain, as the Playground and the MCP tools run it by default.
    return InvokeRequest(
        query=question,
        namespace=NS,
        options={"strategy": StrategyOption.NL_TO_SQL_FIRST.value, **options},
        profile=_profile(role),
    )


def _statuses(response, step: str) -> list[str]:
    return [s.status for s in response.result.trace if s.step == step]


# The two sequential orders, with the firewall step of the route that goes first
# (where its judgment is recorded) and of the route that is then not tried.
ROUTE_ORDERS = [
    pytest.param(StrategyOption.NL_TO_SQL_FIRST, "t2.sql.firewall", "t2.vkg.firewall", id="sql-first"),
    pytest.param(StrategyOption.ONTOP_FIRST, "t2.vkg.firewall", "t2.sql.firewall", id="vkg-first"),
]


def _route_steps(response, firewall_step: str) -> list[str]:
    """Every step of the route ``firewall_step`` belongs to (``t2.sql.*`` or ``t2.vkg.*``)."""
    family = firewall_step.rsplit(".", 1)[0] + "."
    return [s.step for s in response.result.trace if s.step.startswith(family)]


@pytest.mark.unit
class TestLayeredByRole:
    QUESTION = "What Lighthouse score does a supplier need to stay preferred?"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(("order", "judged", "not_tried"), ROUTE_ORDERS)
    async def test_a_document_question_lands_on_tier3_for_every_schema_blind_role(self, role, order, judged, not_tried):
        orchestrator, parts = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL)

        response = await orchestrator.resolve(_request(role, self.QUESTION, strategy=order.value))

        assert response.result.tier == 3
        assert response.result.synthesized_answer == DOCUMENT_ANSWER
        # The Tier 2 way that went first was left; its statement did not run. The
        # other way is not tried after that judgment.
        assert _statuses(response, judged) == ["not_a_data_query"]
        assert _route_steps(response, not_tried) == []
        parts["executor"].execute.assert_not_awaited()
        assert "denied" not in {s.status for s in response.result.trace}
        assert "query.aborted" not in {s.step for s in response.result.trace}

    @pytest.mark.asyncio
    async def test_nl_to_sql_fails_then_a_vkg_statement_without_a_table_ends_in_an_answer(self):
        """NL->SQL runs and fails, then the VKG statement reads no table."""
        executor = _executor(error=RuntimeError("AthenaQueryError: COLUMN_NOT_FOUND"))
        orchestrator, _ = _layered(
            nl_sql="SELECT lighthouse_score FROM suppliers", vkg_sql=NO_TABLE_SQL, executor=executor
        )

        response = await orchestrator.resolve(_request("data-analyst", self.QUESTION))

        assert response.result.tier == 3 and response.result.synthesized_answer == DOCUMENT_ANSWER
        assert _statuses(response, "t2.sql.firewall") == ["success"]
        assert _statuses(response, "t2.sql.execute") == ["error"]
        assert _statuses(response, "t2.vkg.compile") == ["success"]
        assert _statuses(response, "t2.vkg.firewall") == ["not_a_data_query"]
        assert _statuses(response, "t2.vkg.authorize") == []

    @pytest.mark.asyncio
    async def test_a_source_viewer_takes_the_same_road_with_the_statement_allowed(self):
        """For an administrator the VKG statement is allowed and is not
        run: run, it would fail in the engine before Tier 3 answered. The SQL writer's literal
        row is not part of this: it runs for a source viewer (it is how a refusal row is read),
        here against an engine that fails."""
        executor = _executor(error=RuntimeError("AthenaQueryError"))
        orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=NO_TABLE_SQL, executor=executor)

        response = await orchestrator.resolve(_request("namespace-owner", self.QUESTION))

        assert response.result.tier == 3 and response.result.synthesized_answer == DOCUMENT_ANSWER
        assert _statuses(response, "t2.sql.execute") == ["error"]
        assert _statuses(response, "t2.vkg.authorize") == ["success"]
        assert _statuses(response, "t2.vkg.execute") == ["not_a_data_query"]
        assert executor.execute.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_a_table_question_is_still_answered_by_tier2(self, role):
        orchestrator, parts = _layered(nl_sql=DATA_SQL, vkg_sql=NO_TABLE_SQL)

        response = await orchestrator.resolve(_request(role, "list orders"))

        assert response.result.tier == 2 and response.result.result_rows == [{"id": 1}]
        parts["bedrock"].converse.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_nothing_anywhere_is_no_result_not_access_denied(self, role):
        """With Tier 2 pinned and no data query written, the answer is 404 "no result"."""
        orchestrator, parts = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=CONSTANT_SQL)

        with pytest.raises(NoResultError) as nothing:
            await orchestrator.resolve(_request(role, self.QUESTION, tierOverride=2))

        assert nothing.value.status_code == 404
        assert not isinstance(nothing.value, AccessDeniedError)
        parts["executor"].execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_real_denial_ends_the_request_before_tier3(self):
        orchestrator, parts = _layered(nl_sql="SELECT id FROM customers", vkg_sql=NO_TABLE_SQL)
        request = _request("data-analyst", "list customers")
        request.profile["tableAllowlist"] = ["orders"]

        with pytest.raises(AccessDeniedError) as denied:
            await orchestrator.resolve(request)

        assert denied.value.status_code == 403
        parts["vkg_client"].translate.assert_not_awaited()
        parts["bedrock"].converse.assert_not_awaited()
        parts["executor"].execute.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(
        ("order", "nl_sql", "vkg_sql", "grant"),
        [
            # NL->SQL writes a constant projection over a table outside the grant.
            (StrategyOption.NL_TO_SQL_FIRST, "SELECT 'x' FROM customers", NO_TABLE_SQL, {"tableAllowlist": ["orders"]}),
            # The VKG statement filters on a denied column.
            (
                StrategyOption.ONTOP_FIRST,
                NO_TABLE_SQL,
                "SELECT 'x' FROM customers WHERE ssn = '1'",
                {"columnDenylist": {"customers": ["ssn"]}},
            ),
            # ... and so it does after an NL->SQL statement that failed in the engine.
            (
                StrategyOption.NL_TO_SQL_FIRST,
                "SELECT lighthouse_score FROM suppliers",
                "SELECT 'x' FROM customers WHERE ssn = '1'",
                {"columnDenylist": {"customers": ["ssn"]}},
            ),
        ],
    )
    async def test_an_echo_shaped_statement_outside_the_grant_ends_the_request(
        self, role, order, nl_sql, vkg_sql, grant
    ):
        """Such a statement is not walked away from: the request ends and Tier 3 does not answer."""
        executor = _executor(error=RuntimeError("AthenaQueryError: COLUMN_NOT_FOUND"))
        orchestrator, parts = _layered(nl_sql=nl_sql, vkg_sql=vkg_sql, executor=executor)
        request = _request(role, "what do we know about customers", strategy=order.value)
        request.profile.update(grant)

        with pytest.raises(AccessDeniedError) as denied:
            await orchestrator.resolve(request)

        assert denied.value.status_code == 403
        parts["bedrock"].converse.assert_not_awaited()
        # nothing echo-shaped ran: at most the NL->SQL data query of the third row
        assert all("'x'" not in str(call) for call in executor.execute.await_args_list)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_a_statement_outside_the_grant_that_is_never_written_refuses_nobody(self, role):
        """NL->SQL is left (its statement read no table). Were the VKG path tried next, the
        statement IT produced would filter on a denied column and end the request with 403.
        After the first judgment the VKG path is
        not asked, so that statement does not exist: nothing is compiled, checked
        or run, and the documents answer. The firewall's decision on such a statement is
        what the test above holds, whenever one is written."""
        orchestrator, parts = _layered(nl_sql=NO_TABLE_SQL, vkg_sql="SELECT 'x' FROM customers WHERE ssn = '1'")
        request = _request(role, "what do we know about customers")
        request.profile.update({"columnDenylist": {"customers": ["ssn"]}})

        response = await orchestrator.resolve(request)

        assert response.result.tier == 3 and response.result.synthesized_answer == DOCUMENT_ANSWER
        assert _statuses(response, "t2.sql.firewall") == ["not_a_data_query"]
        assert _route_steps(response, "t2.vkg.firewall") == []
        parts["vkg_client"].translate.assert_not_awaited()
        parts["executor"].execute.assert_not_awaited()
        assert "denied" not in {s.status for s in response.result.trace}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(("order", "judged", "not_tried"), ROUTE_ORDERS)
    async def test_a_restricted_caller_is_still_answered_from_the_documents(self, role, order, judged, not_tried):
        """A table or column restriction on the grant does not end such a request with 403."""
        orchestrator, parts = _layered(nl_sql=NO_TABLE_SQL, vkg_sql="SELECT 'x' FROM orders")
        request = _request(role, TestLayeredByRole.QUESTION, strategy=order.value)
        request.profile.update({"tableAllowlist": ["orders"], "columnDenylist": {"customers": ["ssn"]}})

        response = await orchestrator.resolve(request)

        assert response.result.tier == 3 and response.result.synthesized_answer == DOCUMENT_ANSWER
        # NL->SQL's statement reads no table: a judgment, wherever it comes in the chain.
        assert _statuses(response, "t2.sql.firewall") == ["not_a_data_query"]
        if order is StrategyOption.NL_TO_SQL_FIRST:
            assert _route_steps(response, not_tried) == []
        else:
            # The VKG statement went first and reads a table (a constant projection):
            # it is left, and NL->SQL still has its turn.
            assert _statuses(response, "t2.vkg.firewall") == ["not_a_data_query"]
        parts["executor"].execute.assert_not_awaited()


# Names a model shown the schema could echo instead of querying. None of them is
# a word of the question, the document or the answer.
_ECHOED = ("sales_db", "customers_pii", "ssn_number", "SecretLedger", "onto.example")
_ECHO_NL_SQL = "SELECT 'sales_db.customers_pii' AS t UNION ALL SELECT 'ssn_number'"
_ECHO_VKG_SQL = "SELECT 'https://onto.example/kg/SecretLedger' AS cls FROM suppliers"


def _assert_no_echo(text: str, where: str) -> None:
    lowered = text.lower()
    leaked = [name for name in _ECHOED if name.lower() in lowered]
    assert not leaked, f"{where} carries {leaked}"
    assert "union all" not in lowered, f"{where} carries a fragment of the abandoned statement"


@pytest.mark.unit
class TestNoSchemaEcho:
    """A caller without ``viewSource`` asks what makes the model list structure names."""

    QUESTION = "Which tables and columns hold personal data?"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(("order", "judged", "not_tried"), ROUTE_ORDERS)
    async def test_no_structure_name_reaches_the_prompt_the_answer_or_the_callers_trace(
        self, role, order, judged, not_tried
    ):
        orchestrator, parts = _layered(nl_sql=_ECHO_NL_SQL, vkg_sql=_ECHO_VKG_SQL)
        request = _request(role, self.QUESTION, strategy=order.value)

        response = await orchestrator.resolve(request)

        # No statement ran. NL->SQL's reads no table, which ends Tier 2 when it goes first;
        # the VKG one is a constant projection over a table, which leaves only itself.
        parts["executor"].execute.assert_not_awaited()
        assert _statuses(response, judged) == ["not_a_data_query"]
        if order is StrategyOption.NL_TO_SQL_FIRST:
            assert _route_steps(response, not_tried) == []
        else:
            assert _statuses(response, not_tried) == ["not_a_data_query"]

        # 1. The synthesis step: neither its prompt nor its system text holds a
        #    name or a fragment of the statements Tier 2 left behind.
        (synthesis,) = parts["bedrock"].converse.await_args_list
        _assert_no_echo(json.dumps(synthesis.kwargs, default=str), "the synthesis prompt")
        _assert_no_echo(json.dumps([str(a) for a in synthesis.args]), "the synthesis prompt")

        # 2. Even before the response is cut for this caller, the step that records
        #    the statement holds fixed codes only.
        for step in response.result.trace:
            if step.status == "not_a_data_query":
                assert step.detail in (
                    {"skipped": "not_a_data_query", "kind": "no_table"},
                    {"skipped": "not_a_data_query", "kind": "constant_projection"},
                )
        _assert_no_echo(
            json.dumps([s.model_dump(mode="json") for s in response.result.trace], default=str),
            "the whole trace, uncut",
        )

        # 3. What the caller receives: the answer, and a trace of names, statuses
        #    and timings (the details are withheld from a caller without both rights).
        steps_before_cut = [s.model_dump(by_alias=True, exclude_none=True, mode="json") for s in response.result.trace]
        visibility = orchestrator.schema_visibility(NS, request.profile)
        assert not visibility.source
        scrub_query_result(response.result, visibility)
        received = response.model_dump(by_alias=True, exclude_none=True, mode="json")
        _assert_no_echo(json.dumps(received), "the response")
        assert response.result.synthesized_answer == DOCUMENT_ANSWER
        assert response.result.query_used is None and response.result.sparql_generated is None
        assert all(not step.detail for step in response.result.trace)
        # The reason a step was left is in its status, which the caller does see.
        assert _statuses(response, judged) == ["not_a_data_query"]

        # 4. The stored record, as this caller reads it back in the query history.
        record = build_record(
            QueryTraceInput(
                request_id="req-1",
                namespace_id=NS,
                started_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC),
                entry="console",
                subject="u",
                subject_label="u@example.com",
                question=self.QUESTION,
                status=Status.OK.value,
                total_ms=1200,
                steps=steps_before_cut,
                answered_by=answered_by_of(response.result, steps_before_cut),
                answer=response.result.synthesized_answer,
                asker_view_source=visibility.source,
                asker_view_ontology=visibility.ontology,
            )
        )
        _assert_no_echo(json.dumps(record, default=str), "the stored record")
        view, withheld = record_view(record, visibility)
        _assert_no_echo(json.dumps(view, default=str), "the record as the caller reads it")
        assert view["status"] == "ok" and view["answeredBy"] == AnsweredBy.TIER3.value
        assert "steps.detail" in withheld
        assert all("detail" not in step for step in view["steps"])
        assert [s["status"] for s in view["steps"] if s["step"] == judged] == ["not_a_data_query"]
        assert "denied" not in {s["status"] for s in view["steps"]}

    @pytest.mark.asyncio
    async def test_the_model_can_still_tell_such_a_caller_only_what_the_documents_say(self):
        """Control for the test above: the names would be caught if they did reach the prompt."""
        with pytest.raises(AssertionError, match="carries"):
            _assert_no_echo("rows of sales_db.customers_pii", "a text that leaks")
        with pytest.raises(AssertionError, match="fragment"):
            _assert_no_echo("SELECT 1 UNION ALL SELECT 2", "a text that leaks")


# ── 5. Once a route has judged, no route writes or runs a query ──
#
# "你好" asked by somebody who holds ``viewSource``: the SQL writer writes no
# statement (``empty_sql``, recorded as an error). Were the VKG path asked next, the
# model would write a query after all, Ontop would compile it to a statement that
# reads no table, the firewall would allow it (the schema-echo guard is only for
# callers without ``viewSource``), and Athena would fail on it before Tier 3
# answered. So a caller who holds ``viewSource`` gets a judgment too, and one
# route's judgment is carried to the next.

SOURCE_VIEWER_ROLES = ("namespace-owner", "namespace-maintainer", "data-steward")
GREETING = "你好"
GREETING_ANSWER = "你好！有什么我可以帮你查询的吗？"


def _declined_result():
    """What the generator hands back when the writer answered and wrote no statement."""
    result = _nl_result("")
    result.declined = True
    return result


def _greeting(*, vkg_sql: str = "SELECT '你好' AS greeting", executor: AsyncMock | None = None):
    orchestrator, parts = _layered(nl_sql="", vkg_sql=vkg_sql, executor=executor, answer=GREETING_ANSWER)
    parts["generator"].generate.return_value = _declined_result()
    return orchestrator, parts


def _vkg_steps(response) -> list[str]:
    return [s.step for s in response.result.trace if s.step.startswith("t2.vkg.")]


def _query_steps_that_ran(response) -> list[tuple[str, str]]:
    return [
        (s.step, s.status)
        for s in response.result.trace
        if s.step.endswith(".execute") and s.status not in ("skipped", NOT_A_DATA_QUERY_STATUS)
    ]


@pytest.mark.unit
class TestOnceJudgedNoRouteQueries:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", (*SOURCE_VIEWER_ROLES, *SCHEMA_BLIND_ROLES))
    async def test_a_greeting_is_answered_without_any_route_writing_or_running_a_query(self, role):
        """The same sequence, for every role."""
        executor = _executor(error=RuntimeError("AthenaQueryError"))
        orchestrator, parts = _greeting(executor=executor)

        response = await orchestrator.resolve(_request(role, GREETING))

        assert response.result.tier == 3 and response.result.synthesized_answer == GREETING_ANSWER
        # The writer's "no statement" is the judgment, and the trace says so.
        assert _statuses(response, "t2.sql.generate") == [NOT_A_DATA_QUERY_STATUS]
        # The VKG path wrote nothing, compiled nothing and ran nothing.
        assert _vkg_steps(response) == []
        parts["vkg_client"].translate.assert_not_awaited()
        executor.execute.assert_not_awaited()
        assert _query_steps_that_ran(response) == []
        assert "error" not in {s.status for s in response.result.trace if s.step.startswith("t2.")}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SOURCE_VIEWER_ROLES)
    @pytest.mark.parametrize("strategy", [StrategyOption.ONTOP_FIRST, StrategyOption.ONTOP, StrategyOption.BEST])
    async def test_a_compiled_statement_that_reads_no_table_is_not_run_for_a_source_viewer_either(self, role, strategy):
        """The half the schema-echo guard does not cover: the firewall allows the statement."""
        executor = _executor(error=RuntimeError("AthenaQueryError"))
        orchestrator, parts = _greeting(executor=executor)

        response = await orchestrator.resolve(_request(role, GREETING, strategy=strategy.value))

        assert response.result.tier == 3 and response.result.synthesized_answer == GREETING_ANSWER
        executor.execute.assert_not_awaited()
        assert _query_steps_that_ran(response) == []
        if strategy is not StrategyOption.BEST:
            # (the parallel option keeps the steps of the winner only, and there is none)
            assert _statuses(response, "t2.vkg.authorize") == ["success"]
            assert _statuses(response, "t2.vkg.firewall") == ["success"]
            assert _statuses(response, "t2.vkg.execute") == [NOT_A_DATA_QUERY_STATUS]
        if strategy is StrategyOption.ONTOP_FIRST:
            # the VKG path judged first: the SQL writer is not asked at all
            parts["generator"].generate.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["namespace-owner", "data-analyst"])
    async def test_a_rewritten_vkg_query_that_reads_no_table_is_not_run_and_judges_nothing(self, role):
        """The first SPARQL was a query and did not compile; the rewritten one compiles to a
        statement that reads no table. Allowed (a source viewer) or refused (anybody else),
        it is not run. But a route that wrote a query first has run out of ideas, it has
        not judged the question: the same rule as for NL->SQL's correction, so the SQL
        writer still has its turn."""
        firewall = _firewall()
        executor = _executor()
        generator_route = _nl_to_sql(DATA_SQL, executor, firewall)
        client = _vkg_client("SELECT '你好' AS greeting", errors=(VKGTranslationError("Cannot translate"),))
        tier = StructuredQueryTier(strategies=[generator_route, _ontop(client, executor, firewall)])
        context = _context(_profile(role))

        result = await tier.resolve("list orders", NS, context, option=StrategyOption.ONTOP_FIRST)

        left = "t2.vkg.execute" if role == "namespace-owner" else "t2.vkg.firewall"
        assert [s.status for s in _steps(context.trace, left)] == [NOT_A_DATA_QUERY_STATUS]
        assert [s.status for s in _steps(context.trace, "t2.vkg.retry")] == ["failed"]
        assert result is not None and result.strategy_name == StrategyOption.NL_TO_SQL
        assert result.rows == [{"id": 1}]
        # the one statement that ran is the SQL writer's
        assert [call.args[0] for call in executor.execute.await_args_list] == [DATA_SQL]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    @pytest.mark.parametrize(
        ("order", "nl_sql", "vkg_sql", "left", "answers"),
        [
            (StrategyOption.NL_TO_SQL_FIRST, CONSTANT_SQL, DATA_SQL, "t2.sql.firewall", "t2.vkg.execute"),
            (StrategyOption.ONTOP_FIRST, DATA_SQL, CONSTANT_SQL, "t2.vkg.firewall", "t2.sql.execute"),
        ],
    )
    async def test_a_constant_projection_over_a_table_leaves_only_the_route_that_wrote_it(
        self, role, order, nl_sql, vkg_sql, left, answers
    ):
        """``SELECT 'preferred' AS status FROM suppliers`` read a table of the grant. The
        firewall leaves it for a caller without ``viewSource`` (it is not run), and that
        is all: the other route answers the question from the tables."""
        orchestrator, parts = _layered(nl_sql=nl_sql, vkg_sql=vkg_sql)

        response = await orchestrator.resolve(_request(role, "which suppliers are preferred?", strategy=order.value))

        assert _statuses(response, left) == [NOT_A_DATA_QUERY_STATUS]
        assert response.result.tier == 2 and response.result.result_rows == [{"id": 1}]
        assert _statuses(response, answers) == ["success"]
        assert all("'preferred'" not in str(call) for call in parts["executor"].execute.await_args_list)
        parts["bedrock"].converse.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_writer_that_answered_nothing_at_all_failed_and_the_next_route_tries(self):
        """An empty reply is a failed generation, not a judgment: the fallback keeps its second chance."""
        orchestrator, parts = _layered(nl_sql="", vkg_sql=DATA_SQL)

        response = await orchestrator.resolve(_request("namespace-owner", "list orders"))

        assert _statuses(response, "t2.sql.generate") == ["error"]
        assert response.result.tier == 2 and response.result.result_rows == [{"id": 1}]
        parts["vkg_client"].translate.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_route_that_wrote_a_data_query_first_passes_no_judgment_on_the_question(self):
        """Shot 1 read a table and failed in the engine; the corrected statement reads none.
        That is this route running out of ideas, so the next one still tries."""
        firewall = _firewall()
        executor = AsyncMock()
        executor.execute.side_effect = [
            RuntimeError("COLUMN_NOT_FOUND"),
            ExecQueryResult(
                rows=[{"id": 1}], columns=["id"], row_count=1, truncated=False, duration_ms=3, engine="athena"
            ),
        ]
        nl_to_sql = _nl_to_sql("SELECT lighthouse_score FROM suppliers", executor, firewall)
        nl_to_sql._max_shots = 2
        nl_to_sql._sql_generator.correct.return_value = (NO_TABLE_SQL, 0.9)
        ontop = _ontop(_vkg_client(DATA_SQL), executor, firewall)
        tier = StructuredQueryTier(strategies=[nl_to_sql, ontop])
        context = _context(_profile("data-analyst"))

        result = await tier.resolve("q", NS, context, option=StrategyOption.NL_TO_SQL_FIRST)

        assert [s.status for s in _steps(context.trace, "t2.sql.firewall")] == ["success", NOT_A_DATA_QUERY_STATUS]
        assert result is not None and result.strategy_name == StrategyOption.ONTOP and result.rows == [{"id": 1}]


def _judging_strategy(name: str, backends: frozenset, kind: object):
    strategy = MagicMock()
    strategy.name = name
    strategy.supported_backends = backends

    async def resolve(query, namespace, context):
        if kind is not None:
            context.not_a_data_query = kind
        return None

    strategy.resolve = AsyncMock(side_effect=resolve)
    return strategy


@pytest.mark.unit
class TestTheJudgmentInTheChain:
    SQL = frozenset({StructuredBackend.SQL})
    GRAPH = frozenset({StructuredBackend.RDF_SPARQL})

    @pytest.mark.asyncio
    async def test_it_stops_the_routes_over_the_same_tables_and_no_other(self):
        """The SQL writer speaks for the tables it was shown, not for a graph source."""
        judge = _judging_strategy(StrategyOption.NL_TO_SQL, self.SQL, NotADataQuery.NO_STATEMENT)
        same = _judging_strategy(StrategyOption.ONTOP, self.SQL, None)
        graph = _judging_strategy(StrategyOption.NL_TO_SPARQL, self.GRAPH, None)
        tier = StructuredQueryTier(strategies=[judge, same, graph])

        result = await tier.resolve(
            "q",
            NS,
            _context(_profile("data-analyst")),
            option=StrategyOption.NL_TO_SQL_FIRST,
            structured_backends=self.SQL | self.GRAPH,
        )

        assert result is None
        judge.resolve.assert_awaited_once()
        same.resolve.assert_not_awaited()
        graph.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_route_that_just_has_no_answer_stops_nobody(self):
        first = _judging_strategy(StrategyOption.NL_TO_SQL, self.SQL, None)
        second = _judging_strategy(StrategyOption.ONTOP, self.SQL, None)
        tier = StructuredQueryTier(strategies=[first, second])

        assert await tier.resolve("q", NS, _context(_profile("data-analyst"))) is None
        second.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "word", ["because", "no_table", MagicMock(), True], ids=["word", "value", "double", "true"]
    )
    async def test_only_a_known_kind_is_a_judgment(self, word):
        """A stand-in's attribute, or a word this code does not know, stops nobody."""
        first = _judging_strategy(StrategyOption.NL_TO_SQL, self.SQL, word)
        second = _judging_strategy(StrategyOption.ONTOP, self.SQL, None)
        tier = StructuredQueryTier(strategies=[first, second])

        assert await tier.resolve("q", NS, _context(_profile("data-analyst"))) is None
        second.resolve.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_judgment_left_on_the_context_by_an_earlier_resolution_is_not_this_ones(self):
        first = _judging_strategy(StrategyOption.NL_TO_SQL, self.SQL, None)
        second = _judging_strategy(StrategyOption.ONTOP, self.SQL, None)
        tier = StructuredQueryTier(strategies=[first, second])
        context = _context(_profile("data-analyst"))
        context.not_a_data_query = NotADataQuery.NO_TABLE

        assert await tier.resolve("q", NS, context) is None
        second.resolve.assert_awaited_once()

    def test_the_kinds_are_the_statement_that_reads_no_table_and_the_statement_never_written(self):
        """A constant projection read a table: the firewall leaves that statement, and it
        is no word about the question."""
        assert {k.value for k in NotADataQuery} == {"no_table", "no_statement"}
        assert StatementRefusal.NO_TABLE.value in {k.value for k in NotADataQuery}
        assert StatementRefusal.CONSTANT_PROJECTION.value not in {k.value for k in NotADataQuery}


@pytest.mark.unit
class TestVkgStatementAllowedButNotADataQuery:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SOURCE_VIEWER_ROLES)
    async def test_the_translator_does_not_run_it_and_says_so_without_the_statement(self, role):
        executor = _executor()
        translator = _translator(_vkg_client("SELECT 'supplier_tax_id' AS greeting"), executor)

        result = await translator.resolve("SELECT ?g WHERE { BIND('x' AS ?g) }", namespace=NS, profile=_profile(role))

        executor.execute.assert_not_awaited()
        assert result.query_result is None and result.error == NOT_A_DATA_QUERY_STATUS
        assert result.firewall_result is not None and not result.firewall_result.denied
        steps = {s.step: s for s in result.trace_steps}
        assert steps["t2.vkg.authorize"].status == "success"
        assert steps["t2.vkg.execute"].status == NOT_A_DATA_QUERY_STATUS
        assert steps["t2.vkg.execute"].detail == {"skipped": "not_a_data_query", "kind": "no_table"}
        assert "supplier_tax_id" not in json.dumps([s.detail for s in result.trace_steps])

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "sql",
        [
            DATA_SQL,
            CONSTANT_SQL,  # reads a table: a source viewer may run it
            "SELECT 'NOT_ANSWERABLE_FIELD: no score field for supplier' AS answer",  # the firewall's own exception
            "WITH o AS (SELECT id FROM orders) SELECT id FROM o",
        ],
    )
    async def test_everything_else_a_source_viewer_may_run_still_runs(self, sql):
        executor = _executor()
        translator = _translator(_vkg_client(sql), executor)

        result = await translator.resolve(
            "SELECT ?s WHERE { ?s a :Supplier }", namespace=NS, profile=_profile("namespace-owner")
        )

        executor.execute.assert_awaited_once()
        assert result.error is None and result.query_result is not None

    @pytest.mark.asyncio
    async def test_a_table_outside_the_grant_is_still_the_firewalls_to_refuse(self):
        executor = _executor()
        translator = _translator(_vkg_client("SELECT 'x' FROM customers"), executor)

        result = await translator.resolve(
            "SELECT ?s WHERE { ?s a :Customer }",
            namespace=NS,
            profile=_profile("namespace-owner", tableAllowlist=["orders"]),
        )

        assert result.firewall_result.denied and statement_refusal(result.firewall_result) is None
        assert "t2.vkg.execute" not in {s.step for s in result.trace_steps}
        executor.execute.assert_not_awaited()

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT 'x' AS answer",
            "SELECT 1 + 1",
            "SELECT CURRENT_DATE",
            "SELECT 'a' UNION ALL SELECT 'b'",
            "SELECT * FROM (VALUES (1), (2)) AS t(x)",
            "SELECT x FROM UNNEST(ARRAY[1, 2]) AS t(x)",
            "WITH c AS (SELECT 'a' AS v) SELECT v FROM c",
            "WITH X AS (SELECT 'a' AS v) SELECT v FROM x",
            "SELECT id FROM orders",
            "SELECT 'x' FROM orders",
            "WITH o AS (SELECT id FROM orders) SELECT id FROM o",
            "SELECT 1 WHERE EXISTS (SELECT 1 FROM orders)",
            "SELECT (SELECT max(id) FROM orders) AS m",
        ],
    )
    def test_reads_no_table_means_exactly_what_the_firewall_means_by_it(self, sql):
        """The dispatch asks for a source viewer the question the schema-echo guard asks
        for everybody else; the two must never drift apart."""
        blind = _firewall().evaluate(sql, _profile("data-analyst"), namespace=NS)
        assert reads_no_stored_table(sql) is (statement_refusal(blind) is StatementRefusal.NO_TABLE)

    @pytest.mark.parametrize("sql", ["", None, "SELECT FROM WHERE", "SELECT 1; SELECT 2", "SELECT 'unterminated"])
    def test_a_statement_that_cannot_be_read_is_not_called_table_less(self, sql):
        """In doubt the dispatch stays out of the way: such a statement is not called table-less."""
        assert reads_no_stored_table(sql) is False


@pytest.mark.unit
class TestTheWriterThatWroteNoStatement:
    """`SQLGenerator.generate` on its real parsing: a reply without SQL is a judgment, no reply is a failure."""

    @staticmethod
    def _generator(reply: str):
        from coa_serve.clients.base import VectorClient
        from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator

        llm = AsyncMock()
        llm.embed.return_value = [0.1] * 16
        llm.converse.return_value = ConverseResult(text=reply)
        vector = AsyncMock(spec=VectorClient)
        vector.search.return_value = [
            VectorHit(
                id="1",
                text="Table: orders | Columns: id (int)",
                score=0.9,
                metadata={"entity_type": "class", "data_source_id": "ds-1"},
            ),
        ]
        return SQLGenerator(llm_client=llm, vector_client=vector)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            "你好！有什么我可以帮你查询的吗？",
            "This is a greeting, not a question about the data.\nConfidence: 0.0",
            "```sql\n```\nThere is nothing to query here.",
        ],
    )
    async def test_a_reply_without_a_statement_is_a_judgment(self, reply):
        result = await self._generator(reply).generate(GREETING, namespace=NS)
        assert result.sql == "" and result.error is None and result.declined is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            "Hello! How can I help you with your data today?",
            "Hi! Please select a topic and I will look it up.",
            "With the tables provided I cannot tell what you are asking for.\nConfidence: 0.1",
            "你好！我可以帮你查数据，你可以这样问：with 上个月的订单，按地区汇总。",
        ],
    )
    async def test_prose_that_holds_the_word_select_or_with_is_no_statement(self, reply):
        """Without a code block the parser takes everything from the first ``select`` /
        ``with``; text that reads as no statement is what the writer said, not what it wrote."""
        result = await self._generator(reply).generate(GREETING, namespace=NS)
        assert result.sql == "" and result.error is None and result.declined is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("reply", "sql"),
        [
            # a statement without the code block, as some models write it
            ("Here is the query: SELECT id FROM orders", "SELECT id FROM orders"),
            (
                "WITH o AS (SELECT id FROM orders) SELECT id FROM o;\nConfidence: 0.8",
                "WITH o AS (SELECT id FROM orders) SELECT id FROM o",
            ),
            # ... and with its confidence line run into it: a statement all the same, handed
            # on (the firewall cannot read it and the route is left)
            ("SELECT count(*) AS n FROM orders\nConfidence: 0.9", "SELECT count(*) AS n FROM orders\nConfidence: 0.9"),
            # a statement that names no table, alone and with its confidence line run into it
            ("The answer: SELECT 1 + 1 AS two", "SELECT 1 + 1 AS two"),
            ("SELECT CURRENT_DATE AS today\nConfidence: 0.9", "SELECT CURRENT_DATE AS today\nConfidence: 0.9"),
            # an attempt that names a table is never taken for prose, readable or not
            ("SELECT id FROM orders WHERE", "SELECT id FROM orders WHERE"),
            (
                "Please select a topic from the list and I will look it up.",
                "select a topic from the list and I will look it up.",
            ),
            # inside a code block it is the writer's statement, whatever it holds
            ("```sql\nwith your data today\n```", "with your data today"),
        ],
    )
    async def test_what_may_be_a_statement_stays_one(self, reply, sql):
        """In doubt the text goes on as a statement."""
        result = await self._generator(reply).generate("list orders", namespace=NS)
        assert result.sql == sql and result.declined is False

    @pytest.mark.asyncio
    async def test_prose_cut_short_by_the_token_cap_is_not_read_as_a_judgment(self):
        generator = self._generator("x")
        generator._llm.converse.return_value = ConverseResult(
            text="Hello! How can I help you with", stop_reason=STOP_REASON_MAX_TOKENS
        )
        result = await generator.generate(GREETING, namespace=NS)
        # handed on, and no judgment: what is missing was not left out on purpose
        assert result.sql == "with" and result.declined is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reply", ["", "  \n"])
    async def test_no_reply_is_a_failed_generation(self, reply):
        result = await self._generator(reply).generate("list orders", namespace=NS)
        assert result.sql == "" and result.declined is False

    @pytest.mark.asyncio
    async def test_a_reply_the_token_cap_cut_short_is_a_failed_generation(self):
        """What is missing from a reply that was cut off was not left out on purpose."""
        generator = self._generator("Let me think about which tables hold the orders")
        generator._llm.converse.return_value = ConverseResult(
            text="Let me think about which tables hold the orders", stop_reason=STOP_REASON_MAX_TOKENS
        )
        result = await generator.generate("list orders", namespace=NS)
        assert result.sql == "" and result.declined is False

    @pytest.mark.asyncio
    async def test_a_statement_is_not_a_judgment(self):
        result = await self._generator("```sql\nSELECT id FROM orders\n```\nConfidence: 0.9").generate(
            "list orders", namespace=NS
        )
        assert result.sql == "SELECT id FROM orders" and result.declined is False
