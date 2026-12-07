"""Stable codes for source / evaluation-plan validation errors.

Validation errors are reader's English sentences and stay that way on every surface —
the ledger, the retry note the generation hands the model, the API's
``validation_errors[]``. This module classifies a sentence into ``{code, params,
message}`` so that the console renders the known rules in the reader's language
(zh-CN / en) with the English sentence kept as the expandable detail
(``validation_error_details[]`` on a plan payload, ``error_detail.errors`` of a refused
generation).

The patterns mirror the f-strings of ``contract._routing_errors`` and the review-pending
sentence of ``contract.validate_plan``; ``tests/test_eval_plan_validation_codes.py`` builds
the real messages through those functions and fails when a sentence drifts away from its
pattern. A sentence no pattern knows keeps the generic code
``evaluation_plan.validation_error`` (the console shows it verbatim).
"""

from __future__ import annotations

import re
from typing import Any

GENERIC_CODE = "evaluation_plan.validation_error"
REFERENCE_MISSING = "evaluation_plan.reference_missing"
TRACE_TURN_MISSING_RESPONSE = "evaluation_plan.trace_turn_missing_response"
EVALUATOR_PARTIAL_ROUTING = "evaluation_plan.evaluator_partial_routing"
REVIEW_PENDING = "evaluation_plan.review_pending"

# The prefixes a plan rule carries: none on the evaluation-plan surface, ``evaluation_plan.``
# on a source's seed, ``evaluation_plan (as drafted for review): `` on the platform draft.
_PREFIX = r"(?:evaluation_plan\.|evaluation_plan \(as drafted for review\): )?"

_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (REFERENCE_MISSING, re.compile(
        _PREFIX + r"evaluators\.(?P<evaluator>[^:\s]+): scenario '(?P<scenario>[^']*)' has "
        r"no (?P<fields>[a-z_/]+) — a reference-driven evaluator is applied to every "
        r"session, so every scenario must carry it$")),
    (TRACE_TURN_MISSING_RESPONSE, re.compile(
        _PREFIX + r"evaluators\.(?P<evaluator>[^:\s]+): scenario '(?P<scenario>[^']*)' has "
        r"a turn without expected_response — a TRACE reference evaluator scores every "
        r"turn$")),
    (EVALUATOR_PARTIAL_ROUTING, re.compile(
        _PREFIX + r"evaluators\.(?P<evaluator>[^:\s]+): targets only (?P<golden_tests>\[.*\]) "
        r"but a dataset run applies every evaluator to every session — the platform cannot "
        r"route an AWS evaluator per golden test; map it to all golden tests "
        r"\(golden_test_ids: \[\]\) or block the golden tests it cannot cover$")),
    (REVIEW_PENDING, re.compile(
        r"scenarios need review before assets can be created: (?P<golden_tests>.+) "
        r"\(confirm each as typed turns — review_required: false — or block the golden "
        r"test\)$")),
)

def classify(message: str) -> dict[str, Any]:
    """``{code, params, message}`` for one validation sentence (``message`` verbatim)."""
    text = str(message)
    for code, pattern in _PATTERNS:
        m = pattern.match(text)
        if m is None:
            continue
        params: dict[str, Any] = dict(m.groupdict())
        if "fields" in params:
            params["fields"] = params["fields"].split("/")
        if code == REVIEW_PENDING:
            params["golden_tests"] = params["golden_tests"].split(", ")
        elif "golden_tests" in params:
            params["golden_tests"] = re.findall(r"'([^']*)'", params["golden_tests"])
        return {"code": code, "params": params, "message": text}
    return {"code": GENERIC_CODE, "params": {}, "message": text}


def details(errors: list[str] | None) -> list[dict[str, Any]]:
    return [classify(e) for e in errors or []]
