# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A failed statement says what failed, to the people who may see it.

A step that says only ``t2.sql.execute: error ProgrammingError`` does not tell a
steward that the engine said ``Invalid object name 'orders'``. So the execute
step's detail carries the engine's words and the statement. A step's detail
reaches a caller who holds ``viewSource`` and ``viewOntology`` and nobody else.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest
from coa_serve.engine_errors import (
    athena_statement_error,
    engine_error_detail,
    engine_message,
    statement_failed_on_engine,
)
from coa_serve.models import ConfidenceScore, QueryResult, TraceStep
from coa_serve.query_trace_actions import record_view
from coa_serve.query_trace_store import REDACTED
from coa_serve.schema_visibility import (
    FULL_VISIBILITY,
    NO_VISIBILITY,
    SchemaVisibility,
    resolve_schema_visibility,
    scrub_query_result,
    scrub_trace,
    scrub_trace_step,
)
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.sql_firewall import FirewallResult
from coa_serve.trace import TraceCollector

from .test_nl_to_sql_strategy import _make_context, _make_nl_to_sql_result

pytestmark = pytest.mark.unit


class ProgrammingError(Exception):
    """Shaped like a driver's: python-tds raises ``(message, code)``, PyMySQL ``(code, message)``."""


class WrappedBySqlToolkit(Exception):
    """Shaped like SQLAlchemy's ``DBAPIError``: the driver's error in ``orig``, the statement appended to the text."""

    def __init__(self, orig: BaseException, statement: str) -> None:
        super().__init__(
            f"({type(orig).__module__}.{type(orig).__name__}) {orig.args}\n[SQL: {statement}]\n"
            "(Background on this error at: https://sqlalche.me/e/20/f405)"
        )
        self.orig = orig


class TestWhatTheEngineSaid:
    def test_sql_server_driver(self):
        assert (
            engine_message(ProgrammingError("Invalid object name 'orders'.", None)) == "Invalid object name 'orders'."
        )

    def test_mysql_driver_wrapped_by_the_sql_toolkit(self):
        wrapped = WrappedBySqlToolkit(
            ProgrammingError(1146, "Table 'shop.customers' doesn't exist"), "SELECT name FROM customers LIMIT 1001"
        )
        assert engine_message(wrapped) == "Table 'shop.customers' doesn't exist"

    def test_the_text_a_toolkit_appends_is_left_out(self):
        error = RuntimeError('relation "orders" does not exist\n[SQL: SELECT secret FROM orders]\n(Background on ...)')
        assert engine_message(error) == 'relation "orders" does not exist'

    def test_an_error_without_arguments_gives_its_text_or_nothing(self):
        assert engine_message(TimeoutError()) == ""
        assert engine_message(ValueError("timeout_seconds must be 1-300")) == "timeout_seconds must be 1-300"

    def test_account_ids_arns_and_addresses_are_replaced(self):
        said = engine_message(
            RuntimeError(
                "Access denied for arn:aws-cn:iam::123456789012:role/reader "
                "on db.cluster-abc.cn-northwest-1.rds.amazonaws.com.cn at 10.1.2.3"
            )
        )
        assert "123456789012" not in said and "10.1.2.3" not in said and "arn:aws-cn" not in said
        assert REDACTED in said

    def test_a_long_text_is_cut(self):
        said = engine_message(RuntimeError("x " * 500))
        assert len(said) <= 303 and said.endswith("...")


class TestTheDetail:
    def test_carries_the_type_the_engine_s_words_and_the_statement(self):
        detail = engine_error_detail(
            ProgrammingError("Invalid object name 'orders'.", None), statement="SELECT 1 FROM orders", shot=2
        )
        assert detail == {
            "error": "ProgrammingError",
            "shot": 2,
            "engineMessage": "Invalid object name 'orders'.",
            "statement": "SELECT 1 FROM orders",
        }

    def test_without_a_statement_there_is_no_statement(self):
        detail = engine_error_detail(ProgrammingError("Invalid column name 'x'.", None), timeoutSeconds=35)
        assert detail == {
            "error": "ProgrammingError",
            "timeoutSeconds": 35,
            "engineMessage": "Invalid column name 'x'.",
        }

    def test_a_long_statement_is_cut(self):
        detail = engine_error_detail(RuntimeError("boom"), statement="SELECT " + "a, " * 2000)
        assert len(detail["statement"]) <= 2003 and detail["statement"].endswith("...")

    @pytest.mark.parametrize(
        "visibility",
        [NO_VISIBILITY, SchemaVisibility(source=True, ontology=False), SchemaVisibility(source=False, ontology=True)],
    )
    def test_reaches_no_caller_who_lacks_one_of_the_two_rights(self, visibility):
        step = TraceStep(
            step="t2.sql.execute",
            status="error",
            duration_ms=3,
            detail=engine_error_detail(ProgrammingError("Invalid object name 'orders'.", None), statement="SELECT 1"),
        )
        assert scrub_trace_step(step, visibility).detail is None
        assert scrub_trace_step(step, FULL_VISIBILITY).detail["engineMessage"] == "Invalid object name 'orders'."


class TestTheSqlWriterPath:
    async def test_a_statement_the_engine_refused_is_recorded_with_what_the_engine_said(self):
        statement = "SELECT SUM(amount) AS total FROM orders"
        sql_generator, firewall, query_executor = AsyncMock(), AsyncMock(), AsyncMock()
        sql_generator.generate.return_value = _make_nl_to_sql_result(sql=statement)
        sql_generator.correct.return_value = None
        firewall.evaluate = lambda sql, *a, **k: FirewallResult(denied=False, authorized_sql=sql, reason=None)
        query_executor.execute.side_effect = ProgrammingError("Invalid object name 'orders'.", None)
        strategy = NLtoSQLStrategy(
            sql_generator=sql_generator,
            firewall=firewall,
            query_executor=query_executor,
            oss_ontology_index="test-index",
        )
        context = _make_context()

        await strategy.resolve("total paid", "ns1", context)

        failed = [s for s in context.trace.steps if s.step == "t2.sql.execute" and s.status == "error"]
        assert failed and failed[0].detail["error"] == "ProgrammingError"
        assert failed[0].detail["engineMessage"] == "Invalid object name 'orders'."
        assert failed[0].detail["statement"] == statement


def test_the_collector_keeps_the_detail_as_recorded():
    trace = TraceCollector()
    trace.record(
        "t1.execute", "error", 5, detail=engine_error_detail(ProgrammingError("Invalid column name 'x'.", 207))
    )
    assert trace.steps[0].detail == {"error": "ProgrammingError", "engineMessage": "Invalid column name 'x'."}


# ── A caller whose grant restricts tables or columns ────────────────────────
#
# What an engine says can quote a value of a row (a failed conversion names the value,
# a violated unique key the key). The firewall keeps a denied column out of every
# statement such a caller runs; these fields do not rest on that alone. A data steward
# with a column denylist holds both schema rights and is still given neither field.

_FAILED_STEP_DETAIL = {
    "error": "DataError",
    "shot": 1,
    "engineMessage": "Conversion failed when converting the nvarchar value '6222 0000 1111' to data type int.",
    "statement": 'SELECT SUM(amount) AS total FROM "sales".orders',
}
_RESTRICTED_STEWARD = {
    "userId": "steward",
    "resourceRoles": [{"role": "data-steward", "resourceUID": "demo"}],
    "columnDenylist": {"orders": ["card_no"]},
}


class _BothRights:
    """A firewall stand-in whose Cedar answers allow both schema rights, as for a data steward."""

    def can_view_source(self, namespace, profile):
        return True

    def can_view_ontology(self, namespace, profile):
        return True


class TestACallerWhoseGrantRestrictsData:
    def test_the_request_s_visibility_carries_the_restriction(self):
        restricted = resolve_schema_visibility(_BothRights(), "demo", _RESTRICTED_STEWARD)
        unrestricted = resolve_schema_visibility(
            _BothRights(), "demo", {k: v for k, v in _RESTRICTED_STEWARD.items() if k != "columnDenylist"}
        )
        with_allowlist = resolve_schema_visibility(_BothRights(), "demo", {"userId": "u", "tableAllowlist": ["orders"]})

        assert restricted.full and restricted.restricted
        assert unrestricted.full and not unrestricted.restricted
        assert with_allowlist.restricted

    @pytest.mark.parametrize("as_dict", [False, True], ids=["step", "dict"])
    def test_a_live_step_reaches_a_restricted_steward_without_the_engine_s_words_and_the_statement(self, as_dict):
        step = TraceStep(step="t2.sql.execute", status="error", duration_ms=3, detail=dict(_FAILED_STEP_DETAIL))
        given = step.model_dump() if as_dict else step
        vis = resolve_schema_visibility(_BothRights(), "demo", _RESTRICTED_STEWARD)

        seen = scrub_trace_step(given, vis)

        detail = seen["detail"] if as_dict else seen.detail
        assert detail == {"error": "DataError", "shot": 1}
        # The step the service keeps is not changed: the history stores the whole detail.
        assert step.detail == _FAILED_STEP_DETAIL

    def test_the_final_answer_s_trace_is_cleaned_the_same_way(self):
        ok = TraceStep(step="t2.sql.generate", status="success", duration_ms=1, detail={"tables": ["orders"]})
        failed = TraceStep(step="t2.sql.execute", status="error", duration_ms=3, detail=dict(_FAILED_STEP_DETAIL))
        vis = resolve_schema_visibility(_BothRights(), "demo", _RESTRICTED_STEWARD)

        assert [s.detail for s in scrub_trace([ok, failed], vis)] == [
            {"tables": ["orders"]},
            {"error": "DataError", "shot": 1},
        ]
        assert scrub_trace([ok, failed], FULL_VISIBILITY)[1].detail == _FAILED_STEP_DETAIL

    def test_the_query_history_gives_a_restricted_viewer_neither_field_whoever_asked(self):
        item = {
            "namespaceId": "demo",
            "ts": "2026-12-04T00:00:00.000Z#r1",
            "status": "error",
            "question": "total paid",
            "steps": json.dumps(
                [
                    {"step": "t2.sql.generate", "status": "success", "durationMs": 1, "detail": {"tables": ["orders"]}},
                    {"step": "t2.sql.execute", "status": "error", "durationMs": 3, "detail": _FAILED_STEP_DETAIL},
                ]
            ),
        }

        view, withheld = record_view(item, FULL_VISIBILITY, restricted=True)
        whole, nothing_withheld = record_view(item, FULL_VISIBILITY, restricted=False)

        assert view["steps"][1]["detail"] == {"error": "DataError", "shot": 1}
        assert view["steps"][0]["detail"] == {"tables": ["orders"]}
        assert withheld == ["steps.engineText"]
        assert "6222" not in json.dumps(view, ensure_ascii=False)
        assert whole["steps"][1]["detail"] == _FAILED_STEP_DETAIL
        assert nothing_withheld == []

    def test_a_record_without_such_a_step_withholds_nothing_from_a_restricted_viewer(self):
        item = {
            "namespaceId": "demo",
            "ts": "2026-12-04T00:00:00.000Z#r2",
            "status": "ok",
            "question": "q",
            "steps": json.dumps([{"step": "t2.sql.execute", "status": "success", "detail": {"rowCount": 1}}]),
        }
        view, withheld = record_view(item, FULL_VISIBILITY, restricted=True)
        assert view["steps"][0]["detail"] == {"rowCount": 1}
        assert withheld == []

    def test_the_answer_returned_to_a_restricted_steward_has_the_step_without_the_two_fields(self):
        result = QueryResult(
            tier=3,
            confidence=ConfidenceScore(score=0.2),
            synthesizedAnswer="No data could be retrieved.",
            trace=[TraceStep(step="t2.sql.execute", status="error", duration_ms=3, detail=dict(_FAILED_STEP_DETAIL))],
        )
        vis = resolve_schema_visibility(_BothRights(), "demo", _RESTRICTED_STEWARD)

        scrub_query_result(result, vis)

        assert result.trace[0].detail == {"error": "DataError", "shot": 1}
        assert "6222" not in result.model_dump_json()


# ── The statement is at fault, or the data source is not there ──────────────
#
# A metric whose expression names a column the table does not have must not answer
# 502 DataSourceUnavailableError, which reads as "the database cannot be reached, try
# later": the engine was reached. Exception shapes below are the ones the real drivers
# raise on PostgreSQL 17, MySQL 8.4 and SQL Server 2019 (tests/engines).


class _Wrapped(Exception):
    """The SQL toolkit's wrapper: the driver's error, with its SQLSTATE, in ``orig``."""

    def __init__(self, sqlstate, *args):
        super().__init__("(driver) wrapped")
        self.orig = Exception(*args)
        self.orig.sqlstate = sqlstate


def _sql_server_error(number, severity, message):
    error = ProgrammingError(message, None)
    error.number, error.severity = number, severity
    return error


class TestStatementAtFaultOrSourceNotThere:
    @pytest.mark.parametrize(
        "error",
        [
            _Wrapped("42703", "<class 'asyncpg.exceptions.UndefinedColumnError'>: column \"nope\" does not exist"),
            _Wrapped("42P01", "<class 'asyncpg.exceptions.UndefinedTableError'>: relation \"t\" does not exist"),
            _Wrapped("22012", "<class 'asyncpg.exceptions.DivisionByZeroError'>: division by zero"),
            _Wrapped("42S22", 1054, "Unknown column 'nope' in 'field list'"),
            _Wrapped("42S02", 1146, "Table 'shop.t' doesn't exist"),
            _Wrapped("42000", 1064, "You have an error in your SQL syntax"),
            _sql_server_error(207, 16, "Invalid column name 'nope'."),
            _sql_server_error(208, 16, "Invalid object name 't'."),
            _sql_server_error(195, 15, "'DATETRUNC' is not a recognized built-in function name."),
            _sql_server_error(245, 16, "Conversion failed when converting the nvarchar value 'x' to data type int."),
        ],
        ids=lambda e: str(getattr(getattr(e, "orig", e), "sqlstate", None) or getattr(e, "number", "")),
    )
    def test_what_an_engine_says_about_a_wrong_statement(self, error):
        assert statement_failed_on_engine(error)

    @pytest.mark.parametrize(
        "error",
        [
            TimeoutError("timed out"),
            ConnectionRefusedError("connection refused"),
            OSError("Name or service not known"),
            _Wrapped("08006", "connection failure"),
            _Wrapped("57014", "canceling statement due to statement timeout"),
            _Wrapped("53300", "too many connections"),
            _Wrapped(None, 2003, "Can't connect to MySQL server"),
            _sql_server_error(9002, 17, "The transaction log for database is full."),
            _sql_server_error(233, 20, "connection closed"),
            RuntimeError("anything this function does not know"),
            AssertionError(),
        ],
        ids=lambda e: (
            type(e).__name__ + str(getattr(getattr(e, "orig", e), "sqlstate", "") or getattr(e, "number", ""))
        ),
    )
    def test_anything_else_is_not_called_the_statement_s_fault(self, error):
        assert not statement_failed_on_engine(error)

    @pytest.mark.parametrize(
        ("reason", "expected"),
        [
            ("SYNTAX_ERROR: line 1:8: Column 'nope' cannot be resolved", True),
            ("COLUMN_NOT_FOUND: line 1:8: Column 'nope' cannot be resolved", True),
            ("TABLE_NOT_FOUND: line 1:15: Table 'awsdatacatalog.sales.t' does not exist", True),
            ("FUNCTION_NOT_FOUND: line 1:8: Function 'nope' not registered", True),
            ("GENERIC_INTERNAL_ERROR: connector failed", False),
            ("Insufficient permissions to execute the query.", False),
            ("Query exhausted resources at this scale factor", False),
            ("Unknown error", False),
            (None, False),
        ],
    )
    def test_the_reason_athena_gives(self, reason, expected):
        assert athena_statement_error(reason) is expected

    def test_the_driver_s_class_name_is_not_part_of_what_the_engine_said(self):
        error = _Wrapped("42703", "<class 'asyncpg.exceptions.UndefinedColumnError'>: column \"nope\" does not exist")
        assert engine_message(error) == 'column "nope" does not exist'
