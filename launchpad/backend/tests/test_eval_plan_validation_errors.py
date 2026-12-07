"""The source gate reports EVERY failing stage at once, in a reader's sentences
: never the pydantic dump, and the evaluator-entry shape rules
verbatim — the retry of a generation quotes these lines back to the model, and a failed
generation shows them to the person."""

import pytest
from pydantic import ValidationError

from app.evaluation.plan import contract as plan
from app.evaluation.plan import source as contract
from tests.eval_plan_fixtures import VALID_SOURCE, _catalog, _source


def _no_dump(errors: list[str]) -> None:
    joined = "\n".join(errors)
    for leak in ("input_value", "input_type", "errors.pydantic.dev", "Value error,",
                 "validation error for"):
        assert leak not in joined, leak


def test_a_valid_source_validates_cleanly_and_is_stored_without_an_absent_seed():
    content, display, errors = contract.validate(VALID_SOURCE, _catalog())
    assert content is not None and errors == []
    assert "evaluation_plan" not in display
    assert display == contract.content_dump(content)
    assert contract.parse_content(VALID_SOURCE) == (content, [])


def test_shape_errors_are_readable_and_reported_together():
    bad = _source(env={"A": "1"}, summary="x" * 4001)
    bad["golden_tests"][0]["input"] = ""
    bad["golden_tests"][1]["source"] = "customer_pain_point"
    del bad["name"]
    content, display, errors = contract.validate(bad, _catalog())
    assert content is None and display == bad
    assert "name: is required" in errors
    assert "env: is not a member of the source content — remove it" in errors
    assert "summary: too long (at most 4000)" in errors
    assert "golden_tests.0.input: too short (at least 1)" in errors
    assert any(e.startswith("golden_tests.1.source:") and "agent_spec" in e for e in errors)
    _no_dump(errors)


def test_list_rules_and_the_drafted_plan_are_reported_together():
    """A duplicate id is a list rule; a tool the Agent does not have fails the plan the
    content would be drafted into — both are in one answer, list rules first."""
    bad = _source()
    bad["golden_tests"][1]["id"] = "GT-1"
    content, _display, errors = contract.validate(bad, _catalog())
    assert content is None and errors[0] == "golden_tests ids must be unique"
    unknown = _source()
    unknown["golden_tests"][0]["expected_tools"] = ["payroll___get_salary"]
    content, _display, errors = contract.validate(unknown, _catalog())
    assert content is None and len(errors) == 1, errors
    assert errors[0].startswith("evaluation_plan (as drafted for review): "
                                "scenarios.GT-1.expected_trajectory: required tools contains "
                                "tools this Agent does not have: ['payroll___get_salary']")
    assert "launchpad_gw_hr-tools___get_leave_balance" in errors[0]  # the valid names
    # the review the person owes a drafted scenario is NOT an error of the source
    assert not any(plan.REVIEW_PENDING in e for e in errors)


def test_format_validation_errors_strips_pydantic_prefixes():
    with pytest.raises(ValidationError) as info:
        contract.SourceContent.model_validate({**VALID_SOURCE, "summary": "x" * 4001,
                                               "golden_tests": "nope"})
    errors = contract.format_validation_errors(info.value)
    assert "summary: too long (at most 4000)" in errors
    assert any(e.startswith("golden_tests: Input should be a valid list") for e in errors)
    _no_dump(errors)


def test_evaluator_entry_shape_errors_quote_the_rule_verbatim():
    """A hyphen in a custom judge `name` and a `description` on a built-in
    entry do not surface as raw pydantic text ("String should match pattern …", "Extra
    inputs are not permitted"): both messages state the rule verbatim and the name error
    proposes the rename, so the model's one retry can fix it."""
    judge = {"kind": "judge", "key": "guard", "title": "Guardrails",
             "name": "helpdesk-guardrails-judge", "level": "TRACE",
             "instructions": "Given {context}, judge whether {assistant_turn} stays in policy.",
             "golden_test_ids": []}
    seed = {
        "evaluators": [
            {"kind": "existing", "key": "help", "title": "Helpfulness",
             "evaluator_id": "Builtin.Helpfulness", "golden_test_ids": [],
             "description": "a note on the built-in"},
            judge,
        ],
        "scenarios": [{"scenario_id": "GT-1", "golden_test_id": "GT-1",
                       "turns": [{"input": "How many vacation days?"}]}],
        "recommendation_keys": {}, "blocked_golden_tests": [],
    }
    _c, _d, errors = contract.validate({**VALID_SOURCE, "evaluation_plan": seed}, _catalog())
    name = [e for e in errors if e.startswith("evaluation_plan.evaluators.1.judge.name:")]
    assert name == [f"evaluation_plan.evaluators.1.judge.name: {plan.EVALUATOR_NAME_RULE} — "
                    "rename `helpdesk-guardrails-judge` to `helpdesk_guardrails_judge`"]
    assert f"`{plan._EVALUATOR_NAME_RE}`" in name[0] and "hyphens are not allowed" in name[0]
    desc = [e for e in errors
            if e.startswith("evaluation_plan.evaluators.0.existing.description:")]
    assert desc == [f"evaluation_plan.evaluators.0.existing.description: "
                    f"{plan.EXISTING_NO_DESCRIPTION_RULE}"]
    assert "`note`" in desc[0] and "no `description`" in desc[0]
    joined = "\n".join(errors)
    assert "String should match pattern" not in joined
    assert "Extra inputs are not permitted" not in joined
    _no_dump(errors)
    # the shape-only path reports the same two lines
    edit_errors = contract.parse_content({**VALID_SOURCE, "evaluation_plan": seed})[1]
    assert all(e in edit_errors for e in name + desc)
    # the reviewed-plan validator (prepare / PUT plan) speaks the same sentence
    raw = {"version": 1, "source_revision": 1, "source_content_hash": "0" * 64,
           "dataset": {"name": "d"}, "evaluators": [judge], "scenarios": [],
           "blocked_golden_tests": []}
    _p, plan_errors = plan.validate_plan(raw, VALID_SOURCE, revision=1, content_hash="0" * 64)
    assert any(e.startswith(f"evaluators.0.judge.name: {plan.EVALUATOR_NAME_RULE}")
               for e in plan_errors)
    # an unknown member of a custom entry names the entry kind, never the pydantic phrase
    extra = {**judge, "name": "guardrails_judge", "rubric": "x"}
    _p, plan_errors = plan.validate_plan({**raw, "evaluators": [extra]}, VALID_SOURCE,
                                         revision=1, content_hash="0" * 64)
    assert "evaluators.0.judge.rubric: is not a member of a `kind: judge` evaluator entry — " \
           "remove it" in plan_errors
    # a name that cannot be mechanically renamed states the rule without a suggestion
    assert plan.suggest_evaluator_name("---") is None
    assert plan.suggest_evaluator_name("9-lives judge") == "e_9_lives_judge"
    assert plan.suggest_evaluator_name("already_fine") is None
