# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Every place in serve that produces a trace step, and its classification for the stored trace.

The stored query trace keeps a step's detail only when the step's name is
classified in ``query_trace_store.STEP_DETAIL_CLASSES`` (or is a tool name).
This test reads the whole serve package and fails when

* a step is produced under a name that is not classified, or
* a step is produced under a name computed at run time, at a place this test
  does not know.

So a new producer cannot reach the trace table without someone deciding what
its detail holds. Until they do, the store drops that detail (fail closed).

To fix a failure: add the step name to ``STEP_DETAIL_CLASSES`` with the most
sensitive kind of content its detail can carry (``DetailClass``), or, for a
name computed at run time, add the place to ``DYNAMIC_SITES`` below with the
names it can produce.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

import coa_serve
import pytest
from coa_serve import query_trace_store as qts
from coa_serve.query_trace_store import (
    CLOSING_STEP,
    STEP_DETAIL_CLASSES,
    TOOL_STEP_NAMES,
    TOOL_STEP_PREFIX,
    DetailClass,
    QueryTraceInput,
    build_record,
    detail_class,
)
from coa_serve.step_ids import StepId
from coa_serve.tier2.ontop.nl_to_sparql import PipelineStep
from coa_serve.tier2.ontop.vkg_translator import Tier2Step

pytestmark = pytest.mark.unit

SERVE_SRC = Path(coa_serve.__file__).resolve().parent

# Enumerations whose members are step names.
STEP_ENUMS = {"StepId": StepId, "PipelineStep": PipelineStep, "Tier2Step": Tier2Step}

# A step re-recorded from one another producer already made (same name, same detail).
FORWARDED: frozenset[str] = frozenset()
_FAILED = frozenset({"t2.sql.failed", "t2.vkg.failed", "t2.sparql.failed"})
# A Deep Reasoning tool call, recorded under the tool's own name.
_TOOLS = "tools"

# Places that take a step's name from an expression, by (file, expression): what they can produce.
DYNAMIC_SITES: dict[tuple[str, str], frozenset[str] | str] = {
    # The collector itself: whatever it is handed.
    ("trace.py", "step"): FORWARDED,
    # The store: the copy of a step it writes, and its own closing marker (which has no detail).
    ("query_trace_store.py", "name"): FORWARDED,
    ("query_trace_store.py", "CLOSING_STEP"): FORWARDED,
    # Tier 2: an abandoned strategy, named by its family.
    ("tier2/strategy.py", "_failed_step_id(strategy.name)"): _FAILED,
    ("tier2/strategy.py", "_failed_step_id(r.strategy_name)"): _FAILED,
    # Tier 2: the winning parallel branch's steps, replayed into the request's collector.
    ("tier2/strategy.py", "step.step"): FORWARDED,
    # VKG: the translator's own steps, replayed.
    ("tier2/ontop/strategy.py", "ts.step"): FORWARDED,
    # NL to SPARQL: one helper records each pipeline stage under the stage's name.
    ("tier2/ontop/nl_to_sparql.py", "step_name"): frozenset(str(member) for member in PipelineStep),
    # Tier 3: the retrieval sources, each under its StepId; and their replays.
    ("tier3/knowledge_retriever.py", "source_name"): frozenset({"t3.vector_search", "t3.graph_traverse"}),
    ("tier3/knowledge_retriever.py", "step"): frozenset({"lexical_baseline_retrieve"}),
    ("tier3/knowledge_retriever.py", "vec_trace['step']"): FORWARDED,
    ("tier3/knowledge_retriever.py", "graph_trace['step']"): FORWARDED,
    ("tier3/knowledge_retriever.py", "s.get('step', 'unknown')"): FORWARDED,
    # Deep Reasoning: a tool call under the tool's name; the session's steps, returned as a result.
    ("tier3/agentic/controller.py", "decision.tool_name"): _TOOLS,
    ("tier3/agentic/retriever.py", "s.step"): FORWARDED,
}


@dataclass(frozen=True)
class Producer:
    """One place a step is made: where, how, and the expression that names it."""

    file: str
    line: int
    how: str  # record | TraceStep | dict
    name: str | None  # the step name when it can be read from the source
    expression: str  # the source of the name otherwise

    @property
    def where(self) -> str:
        return f"{self.file}:{self.line} ({self.how})"


def _name(node: ast.expr) -> tuple[str | None, str]:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value, repr(node.value)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in STEP_ENUMS:
        return str(STEP_ENUMS[node.value.id][node.attr]), ast.unparse(node)
    return None, ast.unparse(node)


def producers_in(source: str, file: str) -> list[Producer]:
    """Every step producer in one module: ``.record(...)``, ``TraceStep(...)`` and step dict literals."""
    found: list[Producer] = []
    for node in ast.walk(ast.parse(source)):
        step: ast.expr | None = None
        how = ""
        if isinstance(node, ast.Call):
            function = node.func
            called = function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")
            keyword = next((k.value for k in node.keywords if k.arg == "step"), None)
            if called == "record" and (node.args or keyword is not None):
                step, how = (keyword if keyword is not None else node.args[0]), "record"
            elif called == "TraceStep" and (node.args or keyword is not None):
                step, how = (keyword if keyword is not None else node.args[0]), "TraceStep"
            elif called == "dict" and keyword is not None:
                names = {k.arg for k in node.keywords}
                if "status" in names or "durationMs" in names:
                    step, how = keyword, "dict"
        elif isinstance(node, ast.Dict):
            keys = [k.value if isinstance(k, ast.Constant) else None for k in node.keys]
            if "step" in keys and ("status" in keys or "durationMs" in keys):
                step, how = node.values[keys.index("step")], "dict"
        if step is not None:
            name, expression = _name(step)
            found.append(Producer(file, node.lineno, how, name, expression))
    return found


def all_producers() -> list[Producer]:
    found: list[Producer] = []
    for path in sorted(SERVE_SRC.rglob("*.py")):
        found.extend(producers_in(path.read_text(encoding="utf-8"), path.relative_to(SERVE_SRC).as_posix()))
    return found


PRODUCERS = all_producers()


class TestTheScan:
    def test_it_finds_the_producers_it_is_meant_to(self):
        """A guard on the scan itself: an empty scan would pass everything below."""
        assert len(PRODUCERS) > 200
        files = {p.file for p in PRODUCERS}
        for expected in (
            "orchestrator.py",
            "tier2/nl_to_sql/strategy.py",
            "tier2/ontop/vkg_translator.py",
            "tier2/sparql/strategy.py",
            "tier3/knowledge_retriever.py",
            "tier3/agentic/controller.py",
            "tier3/agentic/retriever.py",
            "tier3/agentic/decompose.py",
            "lexical/baseline_retriever.py",
            "response_assembler.py",
        ):
            assert expected in files
        assert {p.how for p in PRODUCERS} == {"record", "TraceStep", "dict"}

    @pytest.mark.parametrize(
        ("source", "name", "expression"),
        [
            ('trace.record("brand_new_step", "success", 3, detail={"rows": rows})', "brand_new_step", None),
            ('trace.record(step="brand_new_step", status="ok", duration_ms=1)', "brand_new_step", None),
            ("self._trace.record(StepId.T1_EXECUTE, 'success', 3)", "t1.execute", None),
            (
                'steps.append({"step": "brand_new_step", "status": "success", "durationMs": 1, "detail": text})',
                "brand_new_step",
                None,
            ),
            ('x = {"step": "brand_new_step", "durationMs": 1}', "brand_new_step", None),
            ('TraceStep(step="brand_new_step", status="success")', "brand_new_step", None),
            (
                'steps.append(dict(step="brand_new_step", status="success", durationMs=1, detail=text))',
                "brand_new_step",
                None,
            ),
            ("steps.append(dict(step=tool.name, status='success'))", None, "tool.name"),
            ("trace.record(make_name(kind), 'success', 0)", None, "make_name(kind)"),
            ('steps.append({"step": tool.name, "status": "success"})', None, "tool.name"),
        ],
    )
    def test_a_new_producer_of_each_form_is_seen(self, source, name, expression):
        (producer,) = producers_in(source, "new_module.py")
        assert producer.name == name
        if expression is not None:
            assert producer.expression == expression

    def test_what_is_not_a_step_is_not_taken_for_one(self):
        assert producers_in('detail = {"step": 3, "loop": 1, "elapsed_ms": 9}', "x.py") == []
        assert producers_in("tracker.record()", "x.py") == []
        assert producers_in("row = dict(step=3, loop=1)", "x.py") == []


class TestEveryProducerIsClassified:
    def test_every_step_name_written_in_the_source_is_classified(self):
        unclassified = sorted(
            {f"{p.name!r} at {p.where}" for p in PRODUCERS if p.name is not None and detail_class(p.name) is None}
        )
        assert unclassified == [], (
            "Step names produced in serve without a classification for the stored query trace. "
            "Add each to STEP_DETAIL_CLASSES in query_trace_store.py (see this file's docstring)."
        )

    def test_every_step_name_computed_at_run_time_comes_from_a_known_place(self):
        unknown = sorted(
            {
                f"{p.expression} at {p.where}"
                for p in PRODUCERS
                if p.name is None and (p.file, p.expression) not in DYNAMIC_SITES
            }
        )
        assert unknown == [], (
            "Steps named by an expression at a place this test does not know. Add the place to "
            "DYNAMIC_SITES with the names it can produce, and classify those names."
        )

    def test_no_known_place_has_gone(self):
        present = {(p.file, p.expression) for p in PRODUCERS if p.name is None}
        assert sorted(set(DYNAMIC_SITES) - present) == []

    def test_the_names_those_places_produce_are_classified(self):
        for site, names in DYNAMIC_SITES.items():
            if names == _TOOLS:
                continue
            for name in names:
                assert detail_class(name) is not None, (site, name)

    @pytest.mark.parametrize("enum", list(STEP_ENUMS.values()), ids=list(STEP_ENUMS))
    def test_every_member_of_the_step_enumerations_is_classified(self, enum):
        assert sorted(str(member) for member in enum if detail_class(str(member)) is None) == []

    def test_the_tool_names_are_the_tools_serve_defines(self):
        """Deep Reasoning records a tool call under the tool's name (controller: ``decision.tool_name``)."""
        defined: set[str] = set()
        prefixed = False
        for path in sorted((SERVE_SRC / "tier3" / "agentic" / "tools").glob("*.py")):
            source = path.read_text(encoding="utf-8")
            prefixed = prefixed or f'f"{TOOL_STEP_PREFIX}{{' in source
            for node in ast.parse(source).body:
                if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
                    continue
                for target in node.targets:
                    if isinstance(target, ast.Name) and (target.id == "TOOL_NAME" or target.id.endswith("_TOOL")):
                        defined.add(node.value.value)
        assert defined == set(TOOL_STEP_NAMES)
        assert prefixed, "the retrieval strategy tools are no longer named strategy:<value>"
        for name in (*TOOL_STEP_NAMES, f"{TOOL_STEP_PREFIX}chunk_based_semantic"):
            assert detail_class(name) is DetailClass.TOOL_SUMMARY

    def test_no_classification_is_left_over(self):
        """A name in the table that nothing produces any more is a stale entry."""
        produced = {p.name for p in PRODUCERS if p.name is not None}
        for enum in STEP_ENUMS.values():
            produced |= {str(member) for member in enum}
        for names in DYNAMIC_SITES.values():
            if names != _TOOLS:
                produced |= set(names)
        assert sorted(set(STEP_DETAIL_CLASSES) - produced) == []

    def test_the_stores_own_closing_step_has_no_detail_to_classify(self):
        assert CLOSING_STEP not in STEP_DETAIL_CLASSES
        assert all(p.name != CLOSING_STEP for p in PRODUCERS)


class TestWhatTheClassDoes:
    """The table is not documentation only: it decides what is written."""

    @staticmethod
    def _stored_detail(step: str):
        import json
        from datetime import UTC, datetime

        item = build_record(
            QueryTraceInput(
                request_id="r-1",
                namespace_id="ns-1",
                started_at=datetime.now(UTC),
                entry="api",
                subject="u",
                subject_label="u",
                question="q",
                status="ok",
                total_ms=1,
                steps=[{"step": step, "status": "success", "durationMs": 1, "atMs": 1, "detail": "some detail text"}],
            )
        )
        return json.loads(item["steps"])[0].get("detail")

    @pytest.mark.parametrize("step", sorted(STEP_DETAIL_CLASSES))
    def test_a_classified_step_keeps_its_detail_unless_it_is_a_copy_of_the_answer(self, step):
        expected = None if STEP_DETAIL_CLASSES[step] is DetailClass.ANSWER_COPY else "some detail text"
        assert self._stored_detail(step) == expected

    @pytest.mark.parametrize(
        "step", ["t2.sql.execute", "t2.vkg.execute", "t2.vkg.retry", "t1.firewall", "t2.sql.firewall"]
    )
    def test_steps_that_can_carry_refusal_or_qualification_text_are_classed_as_such(self, step):
        """The one application-written error text a detail can hold.

        The project's own QualificationError text ("table reference 'x' is
        ambiguous: it could be any of [...]", naming tables or a data source id)
        reaches the detail of the execute steps. It is classed with the firewall's refusal reason: stored, and
        returned only to a viewer with both schema rights, like every detail.
        """
        assert STEP_DETAIL_CLASSES[step] is DetailClass.REFUSAL

    def test_the_only_answer_copy_is_the_working_answer(self):
        assert [s for s, c in STEP_DETAIL_CLASSES.items() if c is DetailClass.ANSWER_COPY] == ["agentic_working_answer"]

    @pytest.mark.parametrize("step", ["a_step_added_tomorrow", "strategy", "read_document2", ""])
    def test_an_unclassified_step_keeps_no_detail(self, step):
        assert self._stored_detail(step) is None

    def test_every_class_is_used(self):
        assert set(STEP_DETAIL_CLASSES.values()) | {DetailClass.TOOL_SUMMARY} == set(DetailClass)
        assert qts.detail_class("nl_to_sql") is DetailClass.TOOL_SUMMARY
