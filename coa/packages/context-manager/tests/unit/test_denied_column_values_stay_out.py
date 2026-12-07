# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""A caller whose grant denies a column is not given that column's sampled values, on any way in.

A data source scan samples the values of categorical columns. They reach the
serve runtime in the class text of the ontology index and as literals of the
ontology graph, and from there the prompt of every writer: NL->SQL (also with
voting), the SQL agent's tools and its prefetched schemas, the SPARQL writer of
the VKG path, and the stand-alone translate action. A writer can copy what its
prompt holds into a string constant of the statement, beside a table the caller
may read, and the firewall lets that statement through: it names no denied
column.

Each test here drives the real path with a caller that has ``customers.tier``
and ``customers.ssn`` denied and looks at what the model was given. The writer
stand-in for NL->SQL goes one step further: it copies every sampled value it was
shown into the statement it writes, and the statement is authorized by the real
firewall and run. The contrast (the same path without the restriction) shows the
values are in the fixture, so their absence is the grant's doing.
"""

from __future__ import annotations

import json
import re
from unittest.mock import AsyncMock, MagicMock

import pytest
from coa_serve.clients.base import ConverseResult, QueryResult, VectorHit
from coa_serve.exceptions import AccessDeniedError
from coa_serve.tier2.cedar_authorizer import RealCedarAuthorizer
from coa_serve.tier2.nl_to_sql.agentic_strategy import AgenticStrategy
from coa_serve.tier2.nl_to_sql.sql_generator import SQLGenerator
from coa_serve.tier2.nl_to_sql.strategy import NLtoSQLStrategy
from coa_serve.tier2.ontop.nl_to_sparql import NLtoSPARQL
from coa_serve.tier2.ontop.strategy import OntopStrategy
from coa_serve.tier2.sql_firewall import SQLFirewall
from coa_serve.tier2.strategy import StrategyContext
from coa_serve.trace import TraceCollector

from . import strands_fake
from .test_not_a_data_query import NS, _profile, _translator, _vkg_client

pytestmark = pytest.mark.unit

MARKER = " allowed values: ["

CUSTOMERS = (
    "customers",
    [
        ("id", "integer", ()),
        ("tier", "string", ("gold", "silver", "vip")),
        ("city", "string", ("Lyon", "Oslo")),
        ("ssn", "string", ("078-05-1120", "219-09-9999")),
    ],
)
ORDERS = ("orders", [("id", "integer", ()), ("state", "string", ("shipped", "returned"))])

DENYLIST = {"customers": ["tier", "ssn"]}
# Values of the denied columns: must not be shown. Values of the others: must still be.
SECRET = ["gold", "silver", "vip", "078-05-1120", "219-09-9999"]
OPEN = ["Lyon", "Oslo", "shipped", "returned"]

RESTRICTED = {"columnDenylist": DENYLIST}
# The grant spelled other ways the firewall also reads as these two columns.
SPELLED_GRANTS = {
    "as written": DENYLIST,
    "upper case": {"CUSTOMERS": ["TIER", "SSN"]},
    "quoted": {'"customers"': ['"tier"', "[ssn]"]},
    "with a database": {"crm_db.customers": ["tier", "ssn "]},
    "two keys": {"customers": ["tier"], "Customers": ["ssn"]},
}


def _class_hit(table: str, columns: list, *, spans: bool = True, mapped: bool = True) -> VectorHit:
    """One class document of the ontology index, as the ingest writes it (``catalog/ingest.py``)."""
    text = f"Table: {table} | Columns: "
    value_spans = []
    for index, (name, dtype, values) in enumerate(columns):
        text += (", " if index else "") + f"{name}:{dtype}"
        if values:
            block = MARKER + ", ".join(values) + "]"
            value_spans.append([name, len(text), len(text) + len(block), mapped])
            text += block
    metadata = {"entity_type": "class", "data_source_id": "ds-1", "context_text": text}
    if spans:
        metadata["context_value_spans"] = json.dumps(value_spans)
    lean = f"Table: {table} | Columns: " + ", ".join(name for name, _, _ in columns)
    return VectorHit(id=table, text=lean, score=0.9, metadata=metadata)


def _vector(*, spans: bool = True, mapped: bool = True) -> AsyncMock:
    vector = AsyncMock()
    vector.search.return_value = [
        _class_hit(*CUSTOMERS, spans=spans, mapped=mapped),
        _class_hit(*ORDERS, spans=spans, mapped=mapped),
    ]
    return vector


def _firewall() -> SQLFirewall:
    return SQLFirewall(cedar_authorizer=RealCedarAuthorizer(fail_open_no_roles=False))


def _context(grant: dict, **options) -> StrategyContext:
    return StrategyContext(
        embedding=None,
        profile=_profile("namespace-owner", **grant),
        options={"maxResults": 100, **options},
        trace=TraceCollector(),
    )


class _Executor:
    """Runs nothing; keeps the statements it was handed."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    async def execute(self, sql: str, **_kwargs) -> QueryResult:
        self.ran.append(sql)
        return QueryResult(rows=[{"n": 3}], columns=["n"], row_count=1, truncated=False, duration_ms=1)


class _CopyingWriter:
    """A model that copies every sampled value its prompt holds into the statement it writes."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.client = AsyncMock()
        self.client.embed.return_value = [0.1] * 8
        self.client.converse.side_effect = self._converse

    async def _converse(self, *args, **kwargs) -> ConverseResult:
        # Only what the request put into the prompt: the system prompt's own worked
        # example also holds an "allowed values" block.
        prompt = _as_text(args, kwargs)
        self.prompts.append(prompt)
        shown = sorted({value for block in re.findall(r"allowed values: \[([^\]]*)\]", prompt) for value in [block]})
        note = " / ".join(shown).replace("'", "")
        sql = f"SELECT count(*) AS n, '{note}' AS note FROM orders"
        return ConverseResult(text=f"```sql\n{sql}\n```\nConfidence: 0.9", stop_reason="end_turn")

    def everything(self) -> str:
        return "\n".join(self.prompts)


def _as_text(args: tuple, kwargs: dict) -> str:
    """Everything a model call was given, as the model reads it."""
    return "\n".join(str(part) for part in (*args, *kwargs.values()))


def _assert_no_secret(text: str, where: str) -> None:
    found = [value for value in SECRET if value in text]
    assert not found, f"{where} holds values of a denied column: {found}"


def _assert_the_rest_is_there(text: str) -> None:
    """The cut is exact: the other columns keep their values, and the denied columns keep their names."""
    assert all(value in text for value in OPEN)
    assert "tier:string" in text and "ssn:string" in text


# ── NL->SQL ─────────────────────────────────────────────────────────────────


async def _ask_nl_to_sql(grant: dict, *, spans: bool = True, mapped: bool = True, **options):
    writer = _CopyingWriter()
    executor = _Executor()
    strategy = NLtoSQLStrategy(
        sql_generator=SQLGenerator(llm_client=writer.client, vector_client=_vector(spans=spans, mapped=mapped)),
        firewall=_firewall(),
        query_executor=executor,
        oss_ontology_index="idx",
        max_shots=1,
    )
    result = await strategy.resolve("how many customers per tier, and which tiers are there?", NS, _context(grant))
    return writer, executor, result


class TestNlToSql:
    @pytest.mark.parametrize("spelling", sorted(SPELLED_GRANTS))
    async def test_the_writer_is_not_shown_the_values_and_cannot_copy_them(self, spelling):
        writer, executor, result = await _ask_nl_to_sql({"columnDenylist": SPELLED_GRANTS[spelling]})

        _assert_no_secret(writer.everything(), "the writer's prompt")
        _assert_the_rest_is_there(writer.everything())
        # The statement the copying writer wrote ran: it holds what it was shown, and nothing else.
        assert executor.ran, "the statement never ran: the test proves nothing"
        for sql in executor.ran:
            _assert_no_secret(sql, "the statement that ran")
            assert "Lyon" in sql
        assert result is not None
        _assert_no_secret(json.dumps(result, default=str, ensure_ascii=False), "the result")

    async def test_with_voting_no_candidate_is_shown_them_either(self):
        writer, executor, _ = await _ask_nl_to_sql(RESTRICTED, flatSqlVoteK=3)

        assert len(writer.prompts) >= 1
        _assert_no_secret(writer.everything(), "a candidate's prompt")
        for sql in executor.ran:
            _assert_no_secret(sql, "a candidate that ran")

    async def test_without_the_restriction_the_same_writer_is_shown_and_copies_them(self):
        """The contrast: the values are in the index, and what keeps them out above is the grant."""
        writer, executor, _ = await _ask_nl_to_sql({})

        assert all(value in writer.everything() for value in SECRET + OPEN)
        assert all(value in executor.ran[0] for value in SECRET)

    async def test_a_restriction_on_another_table_changes_nothing(self):
        writer, _, _ = await _ask_nl_to_sql({"columnDenylist": {"payroll": ["salary"]}})

        assert all(value in writer.everything() for value in SECRET + OPEN)

    @pytest.mark.parametrize("how", [{"spans": False}, {"mapped": False}], ids=["no spans", "names are labels"])
    async def test_a_document_that_does_not_say_whose_values_it_holds_shows_none(self, how):
        """A document without the spans, or one whose names are OWL labels, not the mapped table and columns:
        nothing says which block is the denied column's. A caller with any denied column is shown no value."""
        writer, _, _ = await _ask_nl_to_sql(RESTRICTED, **how)
        prompt = writer.everything()

        _assert_no_secret(prompt, "the writer's prompt")
        assert not any(value in prompt for value in OPEN)
        assert all(name in prompt for name in ("tier", "ssn", "city", "state"))  # every column is still named

    @pytest.mark.parametrize("how", [{"spans": False}, {"mapped": False}], ids=["no spans", "names are labels"])
    async def test_such_a_document_is_shown_whole_to_a_caller_without_a_denied_column(self, how):
        writer, _, _ = await _ask_nl_to_sql({}, **how)

        assert all(value in writer.everything() for value in SECRET + OPEN)

    async def test_a_malformed_denylist_shows_no_value_at_all(self):
        """The firewall denies every query of such a grant; the prompt is held to the same."""
        writer = _CopyingWriter()
        strategy = NLtoSQLStrategy(
            sql_generator=SQLGenerator(llm_client=writer.client, vector_client=_vector()),
            firewall=_firewall(),
            query_executor=_Executor(),
            oss_ontology_index="idx",
            max_shots=1,
        )

        with pytest.raises(AccessDeniedError):
            await strategy.resolve("which tiers are there?", NS, _context({"columnDenylist": ["customers.tier"]}))

        _assert_no_secret(writer.everything(), "the writer's prompt")
        assert not any(value in writer.everything() for value in OPEN)


# ── The SQL agent ───────────────────────────────────────────────────────────


@pytest.fixture
def fake_strands():
    yield strands_fake
    strands_fake.uninstall_fake_strands()


async def _run_the_agent(grant: dict, fake) -> dict[str, str]:
    """What the agent's model is given: its prompt, each tool's answer, and the context of the SQL writer."""
    shown: dict[str, str] = {}

    async def turns(tools):
        shown["search_tables"] = await tools["search_tables"]("customers and their tiers", 5)
        shown["get_table_schema(customers)"] = await tools["get_table_schema"]("customers")
        shown["get_table_schema(orders)"] = await tools["get_table_schema"]("orders")
        generated = json.loads(await tools["generate_sql"](["customers", "orders"]))
        return await tools["execute_sql"](generated["handle"])

    fake.install_fake_strands(turns)
    generator = MagicMock()
    generator.llm = MagicMock()
    generator.llm.embed = AsyncMock(return_value=[0.1] * 8)
    generator.generate_from_context = AsyncMock(return_value=("SELECT count(*) AS n FROM orders", 0.9))
    strategy = AgenticStrategy(
        sql_generator=generator,
        firewall=_firewall(),
        query_executor=_Executor(),
        vector_client=_vector(),
        oss_ontology_index="idx",
        prefetch_schemas=2,
    )
    await strategy.resolve("which tiers are there?", NS, _context(grant))
    shown["the agent's prompt"] = fake.last_agent.prompt
    shown["the SQL writer's context"] = json.dumps(
        [generator.generate_from_context.await_args.args, generator.generate_from_context.await_args.kwargs],
        default=str,
        ensure_ascii=False,
    )
    return shown


class TestTheSqlAgent:
    async def test_no_tool_answer_and_no_prefetched_schema_holds_the_values(self, fake_strands):
        shown = await _run_the_agent(RESTRICTED, fake_strands)

        for where, text in shown.items():
            _assert_no_secret(text, where)
        _assert_the_rest_is_there(shown["get_table_schema(customers)"] + shown["get_table_schema(orders)"])
        _assert_the_rest_is_there(shown["the agent's prompt"])
        _assert_the_rest_is_there(shown["the SQL writer's context"])

    async def test_without_the_restriction_every_one_of_them_holds_the_values(self, fake_strands):
        shown = await _run_the_agent({}, fake_strands)

        assert all(value in shown["get_table_schema(customers)"] for value in SECRET)
        assert all(value in shown["the agent's prompt"] for value in SECRET)
        assert all(value in shown["the SQL writer's context"] for value in SECRET)
        assert "gold" in shown["search_tables"]


# ── The SPARQL writer: the VKG path and the translate action ────────────────

ONT = "http://example.org/ontology#"
XSD_STRING = "http://www.w3.org/2001/XMLSchema#string"


def _graph_rows(table: str, columns: list, *, untagged: bool = True) -> tuple[list[dict], list[dict]]:
    """The ontology graph's rows for one induced table: its class, and one row per property and sampled value."""
    cls = f"{ONT}{table.capitalize()}"
    lang = "" if untagged else "en"
    classes = [{"class": cls, "label": table, "labelLang": lang, "parentClass": None}]
    properties = []
    for name, _, values in columns:
        row = {"class": cls, "property": f"{cls}_{name}", "range": XSD_STRING, "propLabel": name, "propLabelLang": lang}
        properties.extend({**row, "distinctValue": value} for value in values or (None,))
    return classes, properties


def _graph_client(*, untagged: bool = True, display_labels: bool = False) -> AsyncMock:
    classes: list[dict] = []
    properties: list[dict] = []
    for table in (CUSTOMERS, ORDERS):
        table_classes, table_properties = _graph_rows(*table, untagged=untagged)
        classes += table_classes
        properties += table_properties
    if display_labels:
        # A later induction added display labels in the namespace's language beside the physical names.
        classes += [{**row, "label": f"{row['label']} 表", "labelLang": "zh"} for row in classes]
        properties += [{**row, "propLabel": f"{row['propLabel']} 列", "propLabelLang": "zh"} for row in properties]

    async def query(sparql: str):
        if "COUNT(DISTINCT ?class)" in sparql:
            return [{"cnt": "2"}]
        if "?distinctValue" in sparql:
            return properties
        if "SELECT DISTINCT ?class ?label" in sparql:
            return classes
        if "COUNT(DISTINCT ?s)" in sparql:
            return [{"found": "99"}]
        return []

    client = AsyncMock()
    client.query.side_effect = query
    client.ask.return_value = False
    return client


def _sparql_writer() -> tuple[AsyncMock, list[str]]:
    prompts: list[str] = []

    async def converse(*args, **kwargs):
        prompts.append(_as_text(args, kwargs))
        sparql = f"SELECT ?c WHERE {{ ?c a <{ONT}Customers> . }}"
        return ConverseResult(text=f"```sparql\n{sparql}\n```\nConfidence: 0.9", stop_reason="end_turn")

    llm = AsyncMock()
    llm.converse.side_effect = converse
    return llm, prompts


def _translator_for(graph: AsyncMock, llm: AsyncMock) -> NLtoSPARQL:
    return NLtoSPARQL(graph_client=graph, llm_client=llm, graph_uri_template="https://test.local/{namespace}")


async def _ask_the_vkg_path(grant: dict, **graph_options) -> str:
    llm, prompts = _sparql_writer()
    strategy = OntopStrategy(
        nl_to_sparql=_translator_for(_graph_client(**graph_options), llm),
        vkg_translator=_translator(_vkg_client("SELECT count(*) AS n FROM orders"), AsyncMock(), _firewall()),
    )
    await strategy.resolve("which tiers are there?", NS, _context(grant))
    assert prompts, "the writer was never asked: the test proves nothing"
    return "\n".join(prompts)


def _assert_the_tbox_names_everything_and_holds_no_value(prompt: str) -> None:
    """The graph does not say which column a property is mapped to: no sampled value at all, every name."""
    _assert_no_secret(prompt, "the SPARQL writer's prompt")
    assert not any(f'"{value}"' in prompt for value in OPEN)
    assert "allowed values:" not in prompt.split("Generate a SPARQL query")[0].split("Properties:")[1]
    assert all(name in prompt for name in ("Customers_tier", "Customers_ssn", "Customers_city", "Orders_state"))


class TestTheVkgPath:
    @pytest.mark.parametrize("spelling", sorted(SPELLED_GRANTS))
    async def test_the_tbox_of_a_caller_with_a_denied_column_holds_no_sampled_value(self, spelling):
        prompt = await _ask_the_vkg_path({"columnDenylist": SPELLED_GRANTS[spelling]})

        _assert_the_tbox_names_everything_and_holds_no_value(prompt)

    @pytest.mark.parametrize("graph", [{"display_labels": True}, {"untagged": False}], ids=["display", "tagged"])
    async def test_whatever_the_labels_of_the_graph_are(self, graph):
        """A property's label may be a display name; a denied column is not looked for by name here."""
        prompt = await _ask_the_vkg_path(RESTRICTED, **graph)

        _assert_the_tbox_names_everything_and_holds_no_value(prompt)

    async def test_a_restriction_on_another_table_withholds_them_too(self):
        prompt = await _ask_the_vkg_path({"columnDenylist": {"payroll": ["salary"]}})

        _assert_the_tbox_names_everything_and_holds_no_value(prompt)

    async def test_without_a_column_restriction_the_tbox_holds_them(self):
        # A grant with a table list is shown none either: ``test_table_allowlist_values_stay_out``.
        for grant in ({}, {"columnDenylist": {}}):
            prompt = await _ask_the_vkg_path(grant)

            assert all(f'"{value}"' in prompt for value in SECRET + OPEN)

    async def test_an_entry_that_denies_no_column_is_a_column_restriction_here_too(self):
        """Its holder reads registered relations only, and a view only by an entry that names it: one
        reading of "restricted" for the firewall and for what a prompt may hold."""
        prompt = await _ask_the_vkg_path({"columnDenylist": {"customers": []}})

        _assert_the_tbox_names_everything_and_holds_no_value(prompt)


class TestTheTranslateAction:
    async def _translate(self, monkeypatch, profile: dict | None) -> str:
        from coa_serve import main

        llm, prompts = _sparql_writer()
        monkeypatch.setattr(main, "_nl_to_sparql", _translator_for(_graph_client(), llm))
        payload = {"query": "which tiers are there?", "namespace": NS}
        if profile is None:
            await main._handle_translate(payload, "req-1")
        else:
            await main._handle_translate(payload, "req-1", profile)
        return "\n".join(prompts)

    async def test_the_callers_grant_decides_what_the_writer_is_shown(self, monkeypatch):
        prompt = await self._translate(monkeypatch, _profile("ontology-analyst", **RESTRICTED))

        _assert_the_tbox_names_everything_and_holds_no_value(prompt)

    async def test_without_the_restriction_the_writer_is_shown_them(self, monkeypatch):
        prompt = await self._translate(monkeypatch, _profile("ontology-analyst"))

        assert all(f'"{value}"' in prompt for value in SECRET + OPEN)

    async def test_not_told_the_grant_the_writer_is_shown_no_value(self, monkeypatch):
        prompt = await self._translate(monkeypatch, None)

        assert not any(f'"{value}"' in prompt for value in SECRET + OPEN)

    def test_the_entrypoint_hands_the_action_the_resolved_grant(self):
        """Read from the source: the translate branch passes the profile the admission gate resolved."""
        import inspect

        from coa_serve import main

        source = inspect.getsource(main)
        assert "_handle_translate(payload, request_id, action_profile)" in source
        assert "action_profile = _action_profile(namespace, resolved_profile)" in source
