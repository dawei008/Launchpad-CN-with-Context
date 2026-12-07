"""The runtime tool names a generated plan is validated against
(``app/evaluation/plan/tool_catalog.py``): the snapshot of the Agent's own callables
(``evaluation/agent_tools``), the rules that hold a plan to it, and the names the
dataset finally stores. Pure — no network, no ledger."""

from copy import deepcopy

import pytest

from app.evaluation import agent_tools
from app.evaluation.plan import contract as plans
from app.evaluation.plan import tool_catalog
from tests.eval_plan_fixtures import AGENT_SPEC, FACTS, GATEWAY_TOOL, RUNTIME_TOOL

SUPPORT_TOOLS = {"skills", "kb_search", "kb_deep_search"}


def _scenario(*names):
    return plans.Scenario.model_validate({"scenario_id": "s1", "golden_test_id": "GT-1",
                                          "turns": [{"input": "q"}],
                                          "expected_trajectory": list(names)})


def _code(*checks):
    return plans.CodeEvaluator.model_validate({
        "kind": "code", "key": "tools", "title": "t", "name": "tools_rule",
        "level": "SESSION", "rules": {"version": 1, "checks": list(checks)}})


def test_the_gateway_alias_is_the_harness_one():
    from app.deployer.harness_local import GATEWAY_ALIAS

    assert agent_tools.GATEWAY_ALIAS == GATEWAY_ALIAS


def test_support_tool_names_are_the_ones_the_renderers_mount():
    from app.templates.kb_support import KB_DEEP_TOOL_NAME, KB_TOOL_NAME

    assert {KB_TOOL_NAME, KB_DEEP_TOOL_NAME} | {"skills"} == SUPPORT_TOOLS
    assert tool_catalog.support_tool_names(FACTS) == SUPPORT_TOOLS
    assert tool_catalog.support_tool_names({**FACTS, "knowledge_bases": []}) == {"skills"}
    # a generated runtime mounts the retrieval tools, never the Harness Skill loader
    assert tool_catalog.support_tool_names({**FACTS, "method": "zip_runtime"}) == {
        KB_TOOL_NAME, KB_DEEP_TOOL_NAME}
    # an Agent the platform did not render: nothing is guessed
    for method in ("byoc", "container", ""):
        assert tool_catalog.support_tool_names({**FACTS, "method": method}) == set()
    assert tool_catalog.support_tool_names({"name": "x"}) == set()


def test_the_snapshot_is_the_agents_own_catalogue_and_round_trips():
    snap = tool_catalog.snapshot(AGENT_SPEC)
    assert snap["method"] == "harness" and snap["open"] is False and snap["patterns"] == []
    assert set(snap["names"]) == {RUNTIME_TOOL} | SUPPORT_TOOLS
    assert snap["fetched_at"].endswith("+00:00")
    tools = tool_catalog.tools_of(snap)
    live = agent_tools.agent_tools(AGENT_SPEC)
    assert (tools.names, tools.patterns, tools.open) == (live.names, live.patterns, live.open)
    # an undeclared Gateway attachment and a remote MCP server are known by pattern only
    loose = tool_catalog.snapshot({"method": "harness", "tools": [
        {"type": "gateway", "name": "finance"}, {"type": "mcp", "name": "deepwiki"}]})
    assert loose["patterns"] == ["launchpad_gw_finance___*", "deepwiki_*"]
    assert tool_catalog.tools_of(loose).knows("launchpad_gw_finance___get_quote")
    # an Agent whose tools the platform does not render is OPEN, and so is no snapshot
    for spec in ({"method": "byoc"}, {}, None):
        assert tool_catalog.snapshot(spec)["open"] is True
    for missing in (None, {}, {"names": "x", "patterns": []}):
        assert tool_catalog.tools_of(missing).open is True


def test_a_harness_trajectory_resolves_declared_gateway_names_to_runtime_names():
    """the dataset stores the names the agent calls its tools by."""
    catalog = tool_catalog.snapshot(AGENT_SPEC)
    before = deepcopy(catalog)
    assert tool_catalog.resolve_trajectory([GATEWAY_TOOL], catalog) == [RUNTIME_TOOL]
    assert tool_catalog.resolve_trajectory([RUNTIME_TOOL], catalog) == [RUNTIME_TOOL]
    for names in ([GATEWAY_TOOL], [RUNTIME_TOOL]):
        assert tool_catalog.rule_catalog_errors([], FACTS, catalog,
                                                scenarios=[_scenario(*names)]) == []
    assert catalog == before


def test_a_generated_runtime_keeps_the_declared_gateway_names():
    spec = {"method": "zip_runtime", "tools": AGENT_SPEC["tools"]}
    catalog = tool_catalog.snapshot(spec)
    assert tool_catalog.resolve_trajectory([GATEWAY_TOOL], catalog) == [GATEWAY_TOOL]
    # the alias spelling is the Harness one: here it loses the prefix
    assert tool_catalog.resolve_trajectory([RUNTIME_TOOL], catalog) == [GATEWAY_TOOL]


def test_an_unknown_trajectory_name_is_refused_with_the_valid_names():
    catalog = tool_catalog.snapshot(AGENT_SPEC)
    errors = tool_catalog.rule_catalog_errors([], FACTS, catalog,
                                              scenarios=[_scenario("hr-tools___Nope")])
    assert len(errors) == 1 and "hr-tools___Nope" in errors[0]
    assert "scenarios.s1.expected_trajectory: required tools contains tools this Agent does " \
           "not have" in errors[0]
    assert RUNTIME_TOOL in errors[0] and "valid names" in errors[0]
    assert tool_catalog.resolve_trajectory(["hr-tools___Nope"], catalog) == ["hr-tools___Nope"]


@pytest.mark.parametrize("selector", ["gateway:hr-tools", "mcp:deepwiki", "builtin:browser"])
def test_an_attachment_selector_is_never_a_tool_name_even_on_an_open_catalogue(selector):
    for catalog in (tool_catalog.snapshot(AGENT_SPEC), tool_catalog.snapshot({"method": "byoc"})):
        errors = tool_catalog.rule_catalog_errors([], FACTS, catalog,
                                                  scenarios=[_scenario(selector)])
        assert len(errors) == 1 and "attachment selectors" in errors[0] and selector in errors[0]


def test_an_open_catalogue_refuses_no_name_and_rewrites_none():
    catalog = tool_catalog.snapshot({"method": "byoc"})
    rule = _code({"id": "need", "type": "tool_count", "tool": "anything_at_all", "min": 1})
    assert tool_catalog.rule_catalog_errors([rule], {"name": "x", "method": "byoc"}, catalog,
                                            scenarios=[_scenario("whatever")]) == []
    assert tool_catalog.resolve_trajectory(["whatever"], catalog) == ["whatever"]


def test_positive_code_rules_are_held_to_the_catalogue_and_prohibitions_are_not():
    catalog = tool_catalog.snapshot(AGENT_SPEC)
    ok = _code(
        {"id": "need", "type": "tool_count", "tool": GATEWAY_TOOL, "min": 1},
        {"id": "order", "type": "tool_sequence", "mode": "subsequence", "tools": [RUNTIME_TOOL]},
        # a prohibition may name a tool the Agent does not have: nothing is required of it
        {"id": "no_mail", "type": "tool_set", "forbidden": ["send_email"]},
        {"id": "no_pay", "type": "tool_count", "tool": "payroll___update", "max": 0},
    )
    assert tool_catalog.rule_catalog_errors([ok], FACTS, catalog) == []
    bad = _code({"id": "need", "type": "tool_count", "tool": "payroll___get", "min": 1})
    errors = tool_catalog.rule_catalog_errors([bad], FACTS, catalog)
    assert len(errors) == 1 and errors[0].startswith("evaluators.tools.rules.need: required tools")
    assert "payroll___get" in errors[0]


def test_an_allowlist_must_keep_the_mounted_skill_and_knowledge_base_tools():
    catalog = tool_catalog.snapshot(AGENT_SPEC)
    narrow = _code({"id": "only", "type": "tool_set", "allowed": [RUNTIME_TOOL]})
    errors = tool_catalog.rule_catalog_errors([narrow], FACTS, catalog)
    assert errors == ["evaluators.tools.rules.only: allowed omits mounted Skill/knowledge-base "
                      f"support tools: {sorted(SUPPORT_TOOLS)}"]
    full = _code({"id": "only", "type": "tool_set",
                  "allowed": [RUNTIME_TOOL, *sorted(SUPPORT_TOOLS)]})
    assert tool_catalog.rule_catalog_errors([full], FACTS, catalog) == []
    # judges, derived and existing entries carry no tool names
    judge = plans.JudgeEvaluator.model_validate({
        "kind": "judge", "key": "j", "title": "t", "name": "j_judge",
        "instructions": "Given {context}, is {assistant_turn} polite?"})
    assert tool_catalog.rule_catalog_errors([judge], FACTS, catalog) == []
