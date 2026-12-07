# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A caller whose grant lists the tables it may read is not given sampled values of any other table.

The sampled values of a table's categorical columns are data of that table. A
grant with a ``tableAllowlist`` says which tables' data the caller may have; the
firewall holds every statement to it. The prompt of a writer is held to it too:
with the values of every table of the data domain in it, a writer can copy what
its prompt holds into a string constant beside a table the caller may read, and
that statement names no table outside the list.

Each test drives the real path (the same stand-ins as
``test_denied_column_values_stay_out``: a writer that copies every sampled value
it was shown into the statement it writes, the real firewall, the real policy
decision) with a caller that may read ``orders`` only, and looks at what the
model was given, at the statement that ran and at the result.
"""

from __future__ import annotations

import contextlib
import json
from unittest.mock import AsyncMock

import pytest
from coa_serve.exceptions import AccessDeniedError
from coa_serve.tier2.identifier_rules import IdentifierComparison
from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.sampled_values import SampledValues, class_text

from . import strands_fake
from .test_denied_column_values_stay_out import (
    NS,
    OPEN,
    SECRET,
    _ask_nl_to_sql,
    _class_hit,
    _context,
    _CopyingWriter,
    _Executor,
    _firewall,
    _graph_client,
    _profile,
    _run_the_agent,
    _sparql_writer,
    _translator,
    _translator_for,
    _vector,
    _vkg_client,
)

pytestmark = pytest.mark.unit

# ``customers`` is outside the list: none of its sampled values may be shown, of any column.
OUTSIDE = [*SECRET, "Lyon", "Oslo"]
# ``orders`` is listed: its values are still shown.
INSIDE = ["shipped", "returned"]
assert sorted(OUTSIDE + INSIDE) == sorted(SECRET + OPEN)

ORDERS_ONLY = {"tableAllowlist": ["orders"]}
# The list spelled other ways the firewall also reads as the table ``orders``.
SPELLED_LISTS = {
    "as written": ["orders"],
    "upper case": ["ORDERS"],
    "quoted": ['"orders"'],
    "with blanks": [" orders "],
    "among others": ["payments", "orders", "refunds"],
}


def _assert_nothing_from_outside(text: str, where: str) -> None:
    found = [value for value in OUTSIDE if value in text]
    assert not found, f"{where} holds sampled values of a table outside the caller's list: {found}"


def _assert_the_listed_table_is_whole(text: str) -> None:
    """The cut is exact: the listed table keeps its values, and the other table keeps its column names."""
    assert all(value in text for value in INSIDE)
    assert "tier:string" in text and "ssn:string" in text and "city:string" in text


async def _prompt_shown(grant: dict) -> str:
    """What the NL->SQL writer is given, whether or not the statement it then writes is let through."""
    writer = _CopyingWriter()
    strategy = NLtoSQLStrategy(
        sql_generator=SQLGenerator(llm_client=writer.client, vector_client=_vector()),
        firewall=_firewall(),
        query_executor=_Executor(),
        oss_ontology_index="idx",
        max_shots=1,
    )
    # The copying writer reads ``orders``, which this grant may not list.
    with contextlib.suppress(AccessDeniedError):
        await strategy.resolve("which tiers are there?", NS, _context(grant))
    assert writer.prompts, "the writer was never asked: the test proves nothing"
    return writer.everything()


@pytest.fixture
def fake_strands():
    yield strands_fake
    strands_fake.uninstall_fake_strands()


class TestNlToSql:
    @pytest.mark.parametrize("spelling", sorted(SPELLED_LISTS))
    async def test_the_writer_is_not_shown_the_values_of_another_table_and_cannot_copy_them(self, spelling):
        writer, executor, result = await _ask_nl_to_sql({"tableAllowlist": SPELLED_LISTS[spelling]})

        _assert_nothing_from_outside(writer.everything(), "the writer's prompt")
        _assert_the_listed_table_is_whole(writer.everything())
        assert executor.ran, "the statement never ran: the test proves nothing"
        for sql in executor.ran:
            _assert_nothing_from_outside(sql, "the statement that ran")
            assert "shipped" in sql
        assert result is not None
        _assert_nothing_from_outside(json.dumps(result, default=str, ensure_ascii=False), "the result")

    async def test_with_voting_no_candidate_is_shown_them_either(self):
        writer, executor, _ = await _ask_nl_to_sql(ORDERS_ONLY, flatSqlVoteK=3)

        assert len(writer.prompts) >= 1
        _assert_nothing_from_outside(writer.everything(), "a candidate's prompt")
        for sql in executor.ran:
            _assert_nothing_from_outside(sql, "a candidate that ran")

    async def test_a_list_naming_both_tables_shows_both(self):
        """The contrast: what keeps the values out above is that the table is not listed."""
        writer, executor, _ = await _ask_nl_to_sql({"tableAllowlist": ["customers", "orders"]})

        assert all(value in writer.everything() for value in OUTSIDE + INSIDE)
        assert all(value in executor.ran[0] for value in OUTSIDE)

    async def test_a_list_and_a_denied_column_both_hold(self):
        prompt = await _prompt_shown({"tableAllowlist": ["customers"], "columnDenylist": {"customers": ["ssn"]}})

        assert all(value in prompt for value in ("gold", "silver", "vip", "Lyon", "Oslo"))
        assert not any(value in prompt for value in ("078-05-1120", "219-09-9999", *INSIDE))
        assert "ssn:string" in prompt and "state:string" in prompt

    async def test_an_entry_naming_a_database_does_not_cover_a_text_that_names_none(self):
        """``sales_db.orders`` is one table; the index does not say which database its ``orders`` is in.
        Which table's values these are cannot be told, so the caller is shown none."""
        prompt = await _prompt_shown({"tableAllowlist": ["sales_db.orders"]})

        assert not any(value in prompt for value in OUTSIDE + INSIDE)
        assert all(name in prompt for name in ("tier", "ssn", "city", "state"))  # every column is still named

    @pytest.mark.parametrize("how", [{"spans": False}, {"mapped": False}], ids=["no spans", "names are labels"])
    async def test_a_document_that_does_not_say_whose_values_it_holds_shows_none(self, how):
        """Written without spans, or its names are OWL labels and not the mapped table:
        nothing says the text describes the listed table. A caller with a list is shown no value."""
        writer, _, _ = await _ask_nl_to_sql(ORDERS_ONLY, **how)
        prompt = writer.everything()

        assert not any(value in prompt for value in OUTSIDE + INSIDE)
        assert all(name in prompt for name in ("tier", "ssn", "city", "state"))

    @pytest.mark.parametrize("allowlist", [[], "orders", [["orders"]], {"orders": True}], ids=repr)
    async def test_an_empty_or_malformed_list_shows_no_value_at_all(self, allowlist):
        """The firewall denies every query of such a grant; the prompt is held to the same."""
        prompt = await _prompt_shown({"tableAllowlist": allowlist})

        assert not any(value in prompt for value in OUTSIDE + INSIDE)
        assert all(name in prompt for name in ("tier", "ssn", "city", "state"))


class TestATableWhoseOwnNameHoldsADot:
    """The index names a table by its own name: ``archive.orders`` may be one table, not ``orders`` in ``archive``."""

    HIT = _class_hit("archive.orders", [("id", "integer", ()), ("state", "string", ("refunded-7731",))])

    def _shown(self, allowlist: list[str]) -> str:
        (scoped,) = SampledValues.for_grant({"tableAllowlist": allowlist}).scope([self.HIT])
        return class_text(scoped)

    def test_a_bare_entry_for_what_follows_the_dot_does_not_list_it(self):
        """The firewall refuses ``"archive.orders"`` under this list; its values are held to the same."""
        profile = _profile("namespace-owner", tableAllowlist=["orders"])
        how = {"namespace": NS, "identifier_comparison": IdentifierComparison.BY_CASE}
        assert not _firewall().evaluate("SELECT state FROM orders", profile, **how).denied
        assert _firewall().evaluate('SELECT state FROM "archive.orders"', profile, **how).denied

        shown = self._shown(["orders"])

        assert "refunded-7731" not in shown
        assert "state:string" in shown

    @pytest.mark.parametrize("entry", ["archive.orders", "ARCHIVE.Orders", '"archive".orders'])
    def test_an_entry_for_the_whole_name_lists_it(self, entry):
        """The firewall lets such an entry through under either reading of the name."""
        assert "refunded-7731" in self._shown([entry])


class TestTheSqlAgent:
    async def test_no_tool_answer_and_no_prefetched_schema_holds_the_values_of_another_table(self, fake_strands):
        shown = await _run_the_agent(ORDERS_ONLY, fake_strands)

        for where, text in shown.items():
            _assert_nothing_from_outside(text, where)
        _assert_the_listed_table_is_whole(shown["get_table_schema(customers)"] + shown["get_table_schema(orders)"])
        _assert_the_listed_table_is_whole(shown["the agent's prompt"])
        _assert_the_listed_table_is_whole(shown["the SQL writer's context"])


def _assert_the_tbox_holds_no_value(prompt: str) -> None:
    """The graph does not say which table a class is mapped to: no sampled value at all, every name."""
    assert not any(f'"{value}"' in prompt for value in OUTSIDE + INSIDE)
    assert all(name in prompt for name in ("Customers_tier", "Customers_ssn", "Customers_city", "Orders_state"))


class TestTheSparqlWriters:
    @pytest.mark.parametrize("allowlist", [["orders"], ["customers", "orders"], []], ids=repr)
    async def test_the_tbox_of_a_caller_with_a_table_list_holds_no_sampled_value(self, allowlist):
        llm, prompts = _sparql_writer()
        strategy = OntopStrategy(
            nl_to_sparql=_translator_for(_graph_client(), llm),
            vkg_translator=_translator(_vkg_client("SELECT count(*) AS n FROM orders"), AsyncMock(), _firewall()),
        )
        # The empty list: the statement is refused, after the writer was asked.
        with contextlib.suppress(AccessDeniedError):
            await strategy.resolve("which tiers are there?", NS, _context({"tableAllowlist": allowlist}))
        assert prompts, "the writer was never asked: the test proves nothing"

        _assert_the_tbox_holds_no_value("\n".join(prompts))

    async def test_the_translate_action_holds_the_writer_to_the_list(self, monkeypatch):
        from coa_serve import main

        llm, prompts = _sparql_writer()
        monkeypatch.setattr(main, "_nl_to_sparql", _translator_for(_graph_client(), llm))
        payload = {"query": "which tiers are there?", "namespace": NS}

        answer = await main._handle_translate(payload, "req-1", _profile("ontology-analyst", **ORDERS_ONLY))

        _assert_the_tbox_holds_no_value("\n".join(prompts))
        assert not any(value in json.dumps(answer, default=str) for value in OUTSIDE + INSIDE)


class TestTheGrantAsRead:
    """``SampledValues.for_grant``: the one place a grant becomes "which values may be shown"."""

    def test_no_restriction_shows_everything(self):
        assert SampledValues.for_grant({}).unrestricted
        assert SampledValues.for_grant(None).unrestricted
        assert SampledValues.for_grant({"tableAllowlist": None, "columnDenylist": None}).unrestricted

    @pytest.mark.parametrize(
        "grant",
        [
            {"tableAllowlist": ["orders"]},
            {"tableAllowlist": []},
            {"tableAllowlist": "orders"},
            {"tableAllowlist": ["orders"], "columnDenylist": {}},
        ],
        ids=repr,
    )
    def test_a_table_list_is_a_restriction(self, grant):
        assert not SampledValues.for_grant(grant).unrestricted
