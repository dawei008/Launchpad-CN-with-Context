# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""The judgment "not a data query" stops the other route: how far it reaches.

Checked by running it, on the harness of ``test_not_a_data_query``:

* the request that ends in an answer where the other route would end it with 403
  reads nothing more: its answer is what the same caller gets with Tier 3 pinned,
  and its stored record shows the judgment;
* how far the judgment reaches: three cases in which it is passed on a question
  that IS about the data, or is not passed on a greeting (availability, not
  access - recorded as they behave);
* what a source viewer's table-less statement may contain (the judgment
  changes nothing in the firewall);
* one thing that is no matter of the judgment: a PostgreSQL function that runs a query
  given as text must not pass the grant checks (the firewall refuses it).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from coa_serve.clients.base import ConverseResult, VectorClient, VectorHit
from coa_serve.query_trace_store import AnsweredBy, QueryTraceInput, Status, answered_by_of, build_record
from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.sql_firewall import StatementRefusal, UnsafeSQLError, statement_refusal
from coa_serve.tier2.strategy import StrategyOption, StructuredQueryTier

from .test_not_a_data_query import (
    DATA_SQL,
    DOCUMENT_ANSWER,
    NO_TABLE_SQL,
    NS,
    SCHEMA_BLIND_ROLES,
    _context,
    _executor,
    _firewall,
    _layered,
    _nl_result,
    _ontop,
    _profile,
    _request,
    _statuses,
    _vkg_client,
)

pytestmark = pytest.mark.unit

DENIED_COLUMN_SQL = "SELECT 'x' FROM customers WHERE ssn = '1'"
DENIED_COLUMN_GRANT = {"columnDenylist": {"customers": ["ssn"]}}
QUESTION = "what do we know about customers"


def _synthesis_input(parts) -> str:
    """Everything the synthesis model was handed, as text."""
    (call,) = parts["bedrock"].converse.await_args_list
    text = json.dumps({"args": [str(a) for a in call.args], "kwargs": call.kwargs}, default=str, sort_keys=True)
    # The prompt's per-call random marks (the tag suffix and the datamark token) differ
    # between two calls by design; everything else must be the same.
    marks = ((r"scl_context_([0-9a-f]{16})", "TAG"), (r"datamarked with the token '([0-9a-f]+)'", "MARK"))
    for pattern, stand_in in marks:
        found = re.search(pattern, text)
        assert found is not None, pattern
        text = text.replace(found.group(1), stand_in)
    return text


# ── 1. The request that does not end in 403 ─────────────────────────────────


class TestTheRequestThatUsedToBeDenied:
    """NL->SQL judged (its statement read no table). The VKG route is not asked, so it writes
    no statement on a denied column and the request does not end with 403."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_its_answer_is_what_the_same_caller_gets_with_tier3_pinned(self, role):
        orchestrator, parts = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=DENIED_COLUMN_SQL)
        request = _request(role, QUESTION)
        request.profile.update(DENIED_COLUMN_GRANT)
        response = await orchestrator.resolve(request)

        pinned_orchestrator, pinned_parts = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=DENIED_COLUMN_SQL)
        pinned_request = _request(role, QUESTION, tierOverride=3)
        pinned_request.profile.update(DENIED_COLUMN_GRANT)
        pinned = await pinned_orchestrator.resolve(pinned_request)

        # Same tier, same answer, and the synthesis model was handed the same text: the
        # documents of the namespace and the question. Tier 3 is this caller's to ask in any case.
        assert response.result.tier == pinned.result.tier == 3
        assert response.result.synthesized_answer == pinned.result.synthesized_answer == DOCUMENT_ANSWER
        assert _synthesis_input(parts) == _synthesis_input(pinned_parts)
        # Nothing was compiled or run on the way, in either.
        for used in (parts, pinned_parts):
            used["vkg_client"].translate.assert_not_awaited()
            used["executor"].execute.assert_not_awaited()
        # The statement on the denied column was never written, so its text is nowhere.
        assert "ssn" not in _synthesis_input(parts)

    @pytest.mark.asyncio
    async def test_its_stored_record_is_an_answered_query_that_still_shows_the_judgment(self):
        """What an administrator finds in the history: not under ``status = denied``
        (there was no denial), but the question, who asked, and the step that says why
        Tier 2 was left."""
        orchestrator, _ = _layered(nl_sql=NO_TABLE_SQL, vkg_sql=DENIED_COLUMN_SQL)
        request = _request("data-analyst", QUESTION)
        request.profile.update(DENIED_COLUMN_GRANT)
        response = await orchestrator.resolve(request)
        steps = [s.model_dump(by_alias=True, exclude_none=True, mode="json") for s in response.result.trace]

        record = build_record(
            QueryTraceInput(
                request_id="req-1",
                namespace_id=NS,
                started_at=datetime(2026, 12, 2, 9, 0, tzinfo=UTC),
                entry="playground",
                subject="u",
                subject_label="u@example.com",
                question=QUESTION,
                status=Status.OK.value,
                total_ms=900,
                steps=steps,
                answered_by=answered_by_of(response.result, steps),
                answer=response.result.synthesized_answer,
                asker_view_source=False,
                asker_view_ontology=False,
            )
        )

        assert record["status"] == "ok" and record["answeredBy"] == AnsweredBy.TIER3.value
        assert record["question"] == QUESTION and record["principal"] == "u"
        stored = json.loads(record["steps"]) if isinstance(record["steps"], str) else record["steps"]
        judged = [s for s in stored if s["step"] == "t2.sql.firewall"]
        assert [s["status"] for s in judged] == ["not_a_data_query"]
        assert not [s for s in stored if s["step"].startswith("t2.vkg.")]
        assert "denied" not in {s["status"] for s in stored}


# ── 2. How far the judgment reaches ─────────────────────────────────────────


def _real_writer(reply: str) -> SQLGenerator:
    """The real generator and its real reply parsing; only the model and the index are stand-ins."""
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


class TestHowFarTheJudgmentReaches:
    """Availability, not access. Each case is recorded as the code behaves: a writer that
    answers a data question in prose ends Tier 2, a yes-or-no statement over a table
    leaves the VKG route its turn, and a greeting answered with a word that opens a
    statement is a judgment all the same."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", ["namespace-owner", "data-analyst"])
    async def test_a_writer_that_answers_a_data_question_in_prose_ends_tier2(self, role):
        """ "Which year do you mean?" holds no statement, so it is the same judgment as a
        greeting. The VKG route, which has a query for the question, is not asked."""
        orchestrator, parts = _layered(nl_sql="", vkg_sql=DATA_SQL)
        declined = _nl_result("")
        declined.declined = True
        parts["generator"].generate.return_value = declined

        response = await orchestrator.resolve(_request(role, "list orders"))

        assert _statuses(response, "t2.sql.generate") == ["not_a_data_query"]
        parts["vkg_client"].translate.assert_not_awaited()
        assert response.result.tier == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("role", SCHEMA_BLIND_ROLES)
    async def test_a_yes_or_no_statement_over_a_table_leaves_the_vkg_route_its_turn(self, role):
        """ "Is there an order over 1000?" written as ``SELECT 'yes' ... FROM orders WHERE ...``
        reads a table of the grant; the schema-echo guard refuses its constant projection.
        That statement read a table, so it says nothing about the question: only the route
        that wrote it is left, and the VKG route answers from the table."""
        orchestrator, parts = _layered(
            nl_sql="SELECT 'yes' AS answer FROM orders WHERE amount > 1000 LIMIT 1", vkg_sql=DATA_SQL
        )

        response = await orchestrator.resolve(_request(role, "is there an order over 1000?"))

        assert _statuses(response, "t2.sql.firewall") == ["not_a_data_query"]
        parts["vkg_client"].translate.assert_awaited_once()
        assert response.result.tier == 2 and response.result.result_rows == [{"id": 1}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            "Hello! How can I help you with your data today?",
            "Hi! Please select a topic and I will look it up.",
        ],
    )
    async def test_a_greeting_answered_with_the_word_with_or_select_is_a_judgment_all_the_same(self, reply):
        """The reply parser takes everything from the first ``select`` / ``with`` as the
        statement. Without a code block, a piece of text that is no statement is prose:
        the writer wrote none, the judgment stands and the VKG route is not asked."""
        firewall = _firewall()
        executor = _executor()
        executor.resolve_target_dialect.return_value = "athena"
        executor.resolve_table_placements.return_value = {}
        executor.resolve_same_name_databases.return_value = {}
        nl_to_sql = NLtoSQLStrategy(
            sql_generator=_real_writer(reply),
            firewall=firewall,
            query_executor=executor,
            oss_ontology_index="idx",
            max_shots=1,
        )
        vkg_client = _vkg_client("SELECT 'hello' AS greeting")
        tier = StructuredQueryTier(strategies=[nl_to_sql, _ontop(vkg_client, executor, firewall)])
        context = _context(_profile("namespace-owner"))

        assert await tier.resolve("hello", NS, context, option=StrategyOption.NL_TO_SQL_FIRST) is None

        statuses = {s.step: s.status for s in context.trace.steps}
        assert statuses == {"t2.sql.generate": "not_a_data_query"}
        vkg_client.translate.assert_not_awaited()
        executor.execute.assert_not_awaited()


# ── 3. What a source viewer's table-less statement may hold ─────────────────


class TestATableLessStatementOfASourceViewer:
    """Such a statement written by NL->SQL still runs for a caller who holds ``viewSource``.
    What it may contain is the firewall's safety check, which the judgment does not change."""

    @pytest.mark.parametrize(
        "sql",
        [
            "SELECT pg_sleep(5)",
            "SELECT sleep(5)",
            "SELECT benchmark(100000000, md5('a'))",
            "SELECT pg_read_file('/etc/passwd')",
            "SELECT load_file('/etc/passwd')",
            "SELECT lo_import('/etc/passwd')",
            "SELECT dblink('host=x', 'select 1')",
            "SELECT * FROM TABLE(system.query(query => 'select 1'))",
            "SELECT 1; DROP TABLE orders",
        ],
    )
    def test_waiting_file_and_remote_functions_are_refused_for_everybody(self, sql):
        for role in ("namespace-owner", "data-analyst"):
            with pytest.raises(UnsafeSQLError):
                _firewall().evaluate(sql, _profile(role), namespace=NS)

    def test_the_clock_runs_for_a_source_viewer_only(self):
        """Allowed for the caller who may see the source, the schema-echo
        guard's ``no_table`` for everybody else."""
        allowed = _firewall().evaluate("SELECT CURRENT_DATE", _profile("namespace-owner"), namespace=NS)
        assert not allowed.denied
        refused = _firewall().evaluate("SELECT CURRENT_DATE", _profile("data-analyst"), namespace=NS)
        assert statement_refusal(refused) is StatementRefusal.NO_TABLE

    @pytest.mark.parametrize(
        "sql", ["SELECT version()", "SELECT current_user", "SELECT current_setting('data_directory')"]
    )
    def test_what_the_engine_says_about_itself_runs_for_nobody(self, sql):
        """A function that reports
        on the session or the server is on the block list for every caller,
        a source viewer included."""
        for role in ("namespace-owner", "data-analyst"):
            with pytest.raises(UnsafeSQLError):
                _firewall().evaluate(sql, _profile(role), namespace=NS)


# ── 4. Not a matter of the judgment ─────────────────────────────────────────


class TestAQueryGivenAsText:
    """PostgreSQL's ``query_to_xml`` (and ``table_to_xml`` / ``schema_to_xml`` /
    ``database_to_xml`` / ``cursor_to_xml``) runs a query, or reads a table, that is
    named in a string. The firewall reads tables and columns from the statement's tree,
    so what the string reads is checked by neither the grant checks nor the direct-JDBC
    executor's own re-validation (``validate(dialect="postgres")``). Not run against a real
    database here.

    So the family is on the block list for every caller, and a restricted grant may only call
    listed functions. Confirmed on a throwaway local PostgreSQL."""

    HIDDEN = "SELECT id, query_to_xml('select ssn from customers', true, false, '') AS x FROM orders"

    def test_it_does_not_pass_a_grant_that_denies_what_the_text_reads(self):
        grant = {"tableAllowlist": ["orders"], "columnDenylist": {"customers": ["ssn"]}}
        firewall = _firewall()
        try:
            result = firewall.evaluate(self.HIDDEN, _profile("data-analyst", **grant), namespace=NS)
        except UnsafeSQLError:
            return
        assert result.denied
