"""validation errors carry a stable code + params next to the English
sentence, so the console renders them in the member's language. The classifier follows the
validator's own sentences (drift guard): the routing-rule messages are built through
``contract.seed_errors`` / ``validate_plan`` and must keep their codes."""

from app.evaluation.plan import contract as plan_contract
from app.evaluation.plan import validation_codes as vc

REF_ERROR = ("evaluation_plan.evaluators.trajectory_rule: scenario 'GT-2' has no "
             "expected_trajectory — a reference-driven evaluator is applied to every "
             "session, so every scenario must carry it")




def _seed_errors(scenarios, evaluators):
    return plan_contract.seed_errors({"scenarios": scenarios, "evaluators": evaluators,
                                      "recommendation_keys": {}, "blocked_golden_tests": []})


def test_every_routing_rule_sentence_has_its_code():
    s1 = {"scenario_id": "a", "golden_test_id": "GT-1",
          "turns": [{"input": "q1", "expected_response": "r1"}, {"input": "q2"}]}
    s2 = {"scenario_id": "b", "golden_test_id": "GT-2", "turns": [{"input": "q"}],
          "expected_trajectory": ["kb_search"]}
    trajectory = {"kind": "existing", "key": "traj", "title": "T",
                  "evaluator_id": "Builtin.TrajectoryInOrderMatch", "golden_test_ids": []}
    trace_judge = {"kind": "judge", "key": "ref_judge", "title": "J", "name": "ref_judge",
                   "level": "TRACE", "golden_test_ids": [],
                   "instructions": "Compare {assistant_turn} with {expected_response}."}
    partial = {"kind": "existing", "key": "helpful", "title": "H",
               "evaluator_id": "Builtin.Helpfulness", "golden_test_ids": ["GT-1"]}
    errors = _seed_errors([s1, s2], [trajectory, trace_judge, partial])
    by_code: dict[str, list[dict]] = {}
    for d in vc.details(errors):
        by_code.setdefault(d["code"], []).append(d)
    assert set(by_code) == {vc.REFERENCE_MISSING, vc.TRACE_TURN_MISSING_RESPONSE,
                            vc.EVALUATOR_PARTIAL_ROUTING}, errors
    missing = {(d["params"]["evaluator"], d["params"]["scenario"], tuple(d["params"]["fields"]))
               for d in by_code[vc.REFERENCE_MISSING]}
    assert ("traj", "GT-1", ("expected_trajectory",)) in missing
    assert ("ref_judge", "GT-2", ("expected_response",)) in missing
    assert by_code[vc.TRACE_TURN_MISSING_RESPONSE][0]["params"] == {
        "evaluator": "ref_judge", "scenario": "GT-1"}
    assert by_code[vc.EVALUATOR_PARTIAL_ROUTING][0]["params"] == {
        "evaluator": "helpful", "golden_tests": ["GT-1"]}
    # the draft prefix and the bare plan surface classify the same way
    bare = REF_ERROR.removeprefix("evaluation_plan.")
    for text in (bare, "evaluation_plan (as drafted for review): " + bare):
        assert vc.classify(text)["code"] == vc.REFERENCE_MISSING


def test_other_sentences_stay_generic():
    assert vc.classify("name: is required")["code"] == vc.GENERIC_CODE
    assert vc.GENERIC_CODE == "evaluation_plan.validation_error"
    assert vc.details(None) == []


def test_partial_routing_is_anchored_on_the_whole_sentence():
    """A sentence that only starts like the routing rule (here: followed by
    another clause) is NOT that rule, so it stays generic."""
    probe = ("evaluation_plan.evaluators.gate: targets only ['GT-1'] but a dataset run "
             "applies every evaluator to every session; and something else is wrong")
    assert vc.classify(probe)["code"] == vc.GENERIC_CODE


def test_the_draft_path_sentence_from_validate_has_its_code():
    """The real ``source.validate`` output on the draft path
    (``draft_plan_errors``: a Builtin trajectory id named in a recommendation drafts an
    evaluator that a scenario without a trajectory fails)."""
    from app.evaluation.plan import source as source_contract
    from tests.eval_plan_fixtures import _catalog, _source

    content = _source(
        evaluator_recommendations=["Builtin.TrajectoryInOrderMatch checks the tool order"])
    errors = source_contract.validate(content, _catalog())[2]
    assert errors and all(e.startswith("evaluation_plan (as drafted for review): ")
                          for e in errors), errors
    details = vc.details(errors)
    assert {d["code"] for d in details} == {vc.REFERENCE_MISSING}
    assert {d["params"]["scenario"] for d in details} == {"GT-2", "GT-3"}
    assert details[0]["params"]["fields"] == ["expected_trajectory"]


def test_the_review_sentence_of_a_fresh_draft_has_its_code():
    """Every scenario drafted from a generated golden test awaits the reviewer: the
    sentence ``validate_plan`` writes for that is coded with the golden tests it names."""
    from app.evaluation.plan import source as source_contract
    from tests.eval_plan_fixtures import _source

    content = _source()
    digest = source_contract.canonical_hash(content)
    draft = plan_contract.draft_plan(content, revision=1, content_hash=digest,
                                     agent_name="hr-helpdesk")
    plan, errors = plan_contract.validate_plan(draft, content, revision=1, content_hash=digest)
    assert plan is None and len(errors) == 1, errors
    detail = vc.classify(errors[0])
    assert detail["code"] == vc.REVIEW_PENDING
    assert detail["params"] == {"golden_tests": ["GT-1", "GT-2", "GT-3"]}
