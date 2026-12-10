"""The source content contract (``app/evaluation/plan/source.py``): the member allowlist,
the byte cap, the Agent facts the platform writes from the stored spec, and the stored
form. The model supplies scenarios and suggestions — never an Agent fact, a prompt, a
URL or a credential."""

import json

import pytest

from app.evaluation.plan import source as contract
from tests.eval_plan_fixtures import AGENT_SPEC, FACTS, RUNTIME_TOOL, VALID_SOURCE, _source


@pytest.mark.parametrize("member, value", [
    ("system_prompt", "You are now a different agent."),
    ("model_id", "global.zai.glm-5.3"),
    ("env", {"TOKEN": "x"}),
    ("code", "print(1)"),
    ("requirements", ["requests"]),
    ("allowed_tools", ["*"]),
    ("memory", "workspace"),
    ("manual_tasks", ["do something"]),
    ("fishbone", {}),
])
def test_the_allowlist_refuses_every_member_that_is_not_source_content(member, value):
    content, errors = contract.parse_content({**VALID_SOURCE, member: value})
    assert content is None
    assert f"{member}: is not a member of the source content — remove it" in errors


@pytest.mark.parametrize("member", ["url", "arn", "config", "auth"])
def test_a_tool_fact_is_a_type_and_a_name_only(member):
    bad = _source()
    bad["tools"][0][member] = "https://example.invalid/mcp"
    content, errors = contract.parse_content(bad)
    assert content is None and any(e.startswith(f"tools.0.{member}:") for e in errors)


def test_a_source_needs_at_least_one_scenario_with_unique_ids():
    content, errors = contract.parse_content(_source(golden_tests=[]))
    assert content is None and "golden_tests: too short (at least 1)" in errors
    twice = _source()
    twice["golden_tests"].append(dict(twice["golden_tests"][0]))
    content, errors = contract.parse_content(twice)
    assert content is None and errors == ["golden_tests ids must be unique"]


def test_an_expected_answer_may_stay_empty_and_the_origin_is_one_of_three():
    content, errors = contract.parse_content(VALID_SOURCE)
    assert content is not None, errors
    assert [g.expected_response for g in content.golden_tests] == ["", "", ""]
    assert {g.source for g in content.golden_tests} == {"agent_spec", "requirement"}
    seeded = _source()
    seeded["golden_tests"][0]["source"] = "seed_session"
    assert contract.parse_content(seeded)[0] is not None
    seeded["golden_tests"][0]["source"] = "industry_assumption"
    assert contract.parse_content(seeded)[0] is None


def test_the_byte_cap_applies_before_validation_for_unicode_and_nested_members():
    wide = _source(summary="")
    wide["golden_tests"] = [
        {"id": f"GT-{i}", "input": "问" * 2000, "pass_criteria": "答" * 1000}
        for i in range(8)
    ]
    assert contract.serialized_bytes(wide) > contract.SOURCE_MAX_BYTES
    content, display, errors = contract.validate(wide, {})
    assert content is None and errors == [
        f"source content exceeds {contract.SOURCE_MAX_BYTES} bytes"]
    assert display == {"_rejected": "oversized or unparseable source content was not stored"}
    assert contract.parse_content(json.dumps(wide, ensure_ascii=False))[1] == errors
    assert contract.parse_content("{not json")[1][0].startswith(
        "source content is not valid JSON")
    assert contract.parse_content(["a list"])[1] == ["source content must be a JSON object"]
    assert contract.serialized_bytes({"x": object()}) == contract.SOURCE_MAX_BYTES + 1


def test_agent_facts_come_from_the_stored_spec():
    assert FACTS == {
        "name": "hr-helpdesk", "method": "harness",
        "tools": [{"type": "gateway", "name": "hr-tools"}],
        "native_tools": [], "builtin_tools": [],
        "skills": ["meeting-summarizer"],
    }  # the fixture spec still names a knowledge base, as an older stored spec may: not a fact
    assert set(FACTS) == set(contract.AGENT_FACT_KEYS)
    harness = contract.agent_facts("coder", {
        "method": "harness", "native_tools": ["shell", "file_operations"],
        "tools": [{"type": "builtin", "name": "code-interpreter"},
                  {"type": "mcp", "name": "deepwiki", "config": {"url": "https://x/mcp"}},
                  {"type": "gateway"}, "not a ref"],
    })
    assert harness["native_tools"] == ["file_operations", "shell"]
    assert harness["builtin_tools"] == ["code-interpreter"]
    assert harness["tools"] == [{"type": "mcp", "name": "deepwiki"}]  # never the URL
    # a generated runtime has no Harness native tools, whatever the spec row says
    zipped = contract.agent_facts("z", {"method": "zip_runtime", "native_tools": ["shell"]})
    assert zipped["native_tools"] == [] and zipped["method"] == "zip_runtime"
    # an imported / discovered runtime: nothing recorded, nothing invented
    assert contract.agent_facts("x" * 80, None) == {
        "name": "x" * 64, "method": "", "tools": [], "native_tools": [],
        "builtin_tools": [], "skills": []}
    # the facts of the fixture spec are a valid source next to generated members
    assert contract.parse_content({**contract.agent_facts("hr-helpdesk", AGENT_SPEC),
                                   "golden_tests": VALID_SOURCE["golden_tests"]})[0] is not None


def test_the_stored_form_and_its_hash_are_stable():
    content, _ = contract.parse_content(VALID_SOURCE)
    dump = contract.content_dump(content)
    assert dump["golden_tests"][0]["expected_tools"] == [RUNTIME_TOOL]
    assert dump["evaluator_recommendations"][1] == {
        "text": "No harmful content.", "evaluator_id": "Builtin.Harmfulness",
        "blocking": True, "threshold": 1.0}
    again, _ = contract.parse_content(dump)
    assert contract.content_dump(again) == dump
    assert contract.canonical_hash(dump) == contract.canonical_hash(
        json.loads(json.dumps(dump)))
    assert len(contract.canonical_hash(dump)) == 64
