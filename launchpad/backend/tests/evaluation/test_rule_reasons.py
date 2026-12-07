"""The reasons the evaluation engine writes itself, without a judge.

A built-in judge's reason is the model's own text. A few rows are decided by a rule and
their reason is a fixed English sentence of the engine: an empty answer (two sentences)
and the tool-trajectory matchers (three shapes). The console says them in its language
(``frontend/src/v2/ruleReasons.ts``) by recognising the sentence — the engine's text is
the code, so the worker bundle, stored results and old workers need no change.

``tests/fixtures/rule_reasons.json`` is what the engine writes today, frozen for the
console's vitest (``v2/ruleReasons.test.ts`` reads it). A sentence that changes here, or a
new reason written by code, fails below until the fixture and the console follow.
"""

import ast
import json
from pathlib import Path

from strands_evals.types.evaluation import EvaluationData

import app.services.strands_eval as engine
from app.services.strands_eval import evaluators as ev

FIXTURE = Path(__file__).parents[1] / "fixtures" / "rule_reasons.json"
EXACT, IN_ORDER, ANY_ORDER = (
    "Builtin.TrajectoryExactOrderMatch", "Builtin.TrajectoryInOrderMatch",
    "Builtin.TrajectoryAnyOrderMatch",
)


def _trajectory(evaluator_id, actual, expected) -> str:
    (out,) = ev.build({"id": evaluator_id}, None).evaluate(
        EvaluationData(input="q", actual_trajectory=actual, expected_trajectory=expected))
    return out.reason


def written_by_the_engine() -> dict[str, str]:
    return {
        "empty_answer_bottom": ev.empty_answer_row("Builtin.Correctness").reason,
        "empty_answer_not_judged": ev.empty_answer_row("Builtin.Faithfulness").reason,
        "no_expected_trajectory": _trajectory(EXACT, ["kb_search"], None),
        "trajectory_matched_exact": _trajectory(
            EXACT, ["kb_search", "send_mail"], ["kb_search", "send_mail"]),
        "trajectory_matched_in_order": _trajectory(
            IN_ORDER, ["lookup"], ["kb_search", "send_mail"]),
        "trajectory_matched_any_order": _trajectory(ANY_ORDER, [], ["kb_search"]),
        "trajectory_none_expected": _trajectory(EXACT, ["kb_search"], []),
        "trajectory_none_expected_none_called": _trajectory(ANY_ORDER, [], []),
    }


def test_the_fixture_is_what_the_engine_writes():
    frozen = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert frozen["reasons"] == written_by_the_engine()


def test_no_other_reason_is_written_by_code():
    """Every ``reason=`` in the engine whose value is a literal or an f-string — a sentence
    the code writes, not what a judge or a member's evaluator returned — is one of the
    four sites the fixture covers. A fifth needs its words in the console first."""
    sites: list[str] = []
    for path in sorted(Path(engine.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                value = keyword.value
                literal = isinstance(value, ast.JoinedStr | ast.IfExp) or (
                    isinstance(value, ast.Constant) and isinstance(value.value, str))
                if keyword.arg == "reason" and literal:
                    sites.append(f"{path.name}:{value.lineno}")
    assert len(sites) == 4 and {s.split(":")[0] for s in sites} == {"evaluators.py"}, sites
