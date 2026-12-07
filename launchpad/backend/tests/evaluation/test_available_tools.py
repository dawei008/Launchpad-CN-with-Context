"""``available_tools`` lists every tool the agent had, with its description.

Global (create-evaluator): ``available_tools`` is "The set of available tool calls across each
turn, including tool ID, parameters, and description". A list of only the tools the agent
CALLED, by name, would keep ToolSelectionAccuracy from seeing a better tool the agent skipped
(an inflated score) and hand GoalSuccessRate / custom judges a tool list without descriptions.
The span records carry the full list: ``gen_ai.agent.tools`` on Strands' ``invoke_agent`` span,
``gen_ai.tool.definitions`` (OpenAI-style) and ``gen_ai.tool.description`` on each
``execute_tool`` span.
"""

import copy
import json

from strands_evals.types.trace import AgentInvocationSpan, ToolConfig

from app.services.strands_eval import engine_core, tool_catalog
from app.services.strands_eval import evaluators as ev
from tests.evaluation import corpus_support as cs
from tests.evaluation import handmade
from tests.evaluation.fakes import FakeModel


def _span(trace, name, attributes, op):
    return {"traceId": trace, "spanId": f"{trace}-{name}", "name": name,
            "attributes": {"gen_ai.operation.name": op, **attributes}}


def test_openai_style_definitions_carry_descriptions_and_parameters():
    spans = [_span("t1", "invoke_agent", {"gen_ai.tool.definitions": json.dumps([
        {"type": "function", "function": {"name": "weather", "description": "Forecast",
                                          "parameters": {"type": "object"}}},
        {"name": "calculator", "description": "Arithmetic"},
    ])}, "invoke_agent")]
    tools = {t.name: t for t in tool_catalog.build(spans).tools()}
    assert tools["weather"].description == "Forecast"
    assert tools["weather"].parameters == {"type": "object"}
    assert tools["calculator"].description == "Arithmetic"


def test_a_malformed_tool_list_is_ignored_not_fatal():
    spans = [_span("t1", "invoke_agent", {"gen_ai.agent.tools": "[not json"}, "invoke_agent")]
    assert not tool_catalog.build(spans)
    assert tool_catalog.build(spans).tools() == []


def test_the_session_list_is_merged_across_turns():
    spans = [
        _span("t1", "invoke_agent", {"gen_ai.agent.tools": json.dumps(["a", "b"])},
              "invoke_agent"),
        _span("t1", "b", {"gen_ai.tool.name": "b", "gen_ai.tool.description": "B tool"},
              "execute_tool"),
        _span("t2", "invoke_agent", {"gen_ai.agent.tools": json.dumps(["b"]),
                                     "gen_ai.tool.definitions": json.dumps(
                                         [{"name": "c", "parameters": {"type": "object"}}])},
              "invoke_agent"),
    ]
    by_name = {t.name: t for t in tool_catalog.build(spans).tools()}
    assert sorted(by_name) == ["a", "b", "c"]
    assert by_name["b"].description == "B tool"
    assert by_name["c"].parameters == {"type": "object"}


# ── a whole session: the hand-written one whose agent has three tools and calls one ──

SESSION = handmade.SAME_CALL_ID
SKIPPED = ["file_operations", handmade.GET_EMPLOYEE]


def _records(with_attributes: bool = True) -> list[dict]:
    records = copy.deepcopy(SESSION["records"])
    if not with_attributes:
        for x in records:
            for key in ("gen_ai.agent.tools", "gen_ai.tool.description"):
                x["record"].get("attributes", {}).pop(key, None)
    return records


def _data(records, mode="both"):
    return cs.provider_data(SESSION, records, mode)


def _agent_tools(data) -> list[list[ToolConfig]]:
    return [s.available_tools for t in data["trajectory"].traces for s in t.spans
            if isinstance(s, AgentInvocationSpan)]


def test_a_session_lists_every_agent_tool_not_only_the_called_ones():
    first, second = _agent_tools(_data(_records()))
    assert [t.name for t in first] == [t.name for t in second] == list(handmade.CATALOGUE)
    by_name = {t.name: t for t in first}
    assert by_name[handmade.SHELL].description == handmade.CATALOGUE[handmade.SHELL]
    assert by_name["file_operations"].description is None  # never called: no description


def test_without_span_attributes_the_called_tools_are_the_fallback():
    # no catalogue on the spans: the tools the session called, for every turn of it
    first, second = _agent_tools(_data(_records(with_attributes=False)))
    assert [t.name for t in first] == [t.name for t in second] == [handmade.SHELL]
    # no span records at all (runtime logs only): the tools the turn itself called
    first, second = _agent_tools(_data(_records(), mode="runtime_only"))
    assert [t.name for t in first] == [handmade.SHELL] and second == []


def test_tool_selection_accuracy_sees_the_tools_the_agent_skipped():
    data = _data(_records())
    case = engine_core.evaluation_data(SESSION["session_id"], data, None)
    judge = FakeModel(structured=[{"reasoning": "ok", "score": "Yes"}] * 4)
    ev.build({"id": "Builtin.ToolSelectionAccuracy"}, judge).evaluate(case)
    sent = json.dumps([c.get("messages") for c in judge.calls], ensure_ascii=False)
    assert "## Available tool-calls" in sent
    for skipped in SKIPPED:
        assert skipped in sent


def test_the_custom_judge_placeholder_renders_names_and_descriptions():
    from app.services.strands_eval import judge_placeholders as jp

    case = engine_core.evaluation_data(SESSION["session_id"], _data(_records()), None)
    rendered = jp.render_placeholders("{available_tools}", case)
    for name in handmade.CATALOGUE:
        assert name in rendered
    assert handmade.CATALOGUE[handmade.SHELL] in rendered
