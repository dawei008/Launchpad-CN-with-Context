"""Every refusal of the recommendation routes has console words in both languages.

A refusal reaches a person as the text of a toast or an alert. The backend's sentence is
English written for a log; the console says its own (``apiErrors.<code>`` in the two
catalogues, ``lib/api.ts`` ``localizedMessage``) when it has one, and the backend's
otherwise. This scan holds the two together: a code the routes can answer with and the
catalogues do not word fails here, so a new refusal is not left in English on a Chinese
page.
"""

from __future__ import annotations

import json
import pathlib
import re

import pytest

from app.evaluation import recommendations

BACKEND = pathlib.Path(__file__).resolve().parents[2]
LOCALES = BACKEND.parent / "frontend" / "src" / "locales"
HAN = re.compile(r"[一-鿿]")
PLACEHOLDER = re.compile(r"\{\{\s*(\w+)\s*\}\}")
RAISED = re.compile(r"(?:AppError|NotFoundError)\(\s*\"(recommendation\.[a-z_]+)\"")

# what a copy may name: members of the refusal's `detail` that are text or a number
NAMES = {
    "recommendation.evaluator_unknown": {"evaluator"},
    "recommendation.provider_disabled": {"provider"},
    "recommendation.kind_unsupported_by_provider": {"provider"},
}


def _codes() -> list[str]:
    """The codes raised under ``app/``: written out, and the one built per evaluator problem."""
    found: set[str] = set()
    for path in (BACKEND / "app").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        found.update(RAISED.findall(text))
    found.update(f"recommendation.evaluator_{problem}" for problem in recommendations._PROBLEM_TEXT)
    return sorted(found)


def _catalogue(language: str) -> dict[str, str]:
    return json.loads((LOCALES / language / "common.json").read_text(encoding="utf-8"))["apiErrors"]


def test_the_scan_finds_the_refusals():
    codes = _codes()
    assert len(codes) >= 25
    assert {"recommendation.not_found", "recommendation.version_moved",
            "recommendation.evaluator_ground_truth"} <= set(codes)


@pytest.mark.parametrize("code", _codes())
def test_a_refusal_is_worded_in_both_languages(code):
    chinese, english = _catalogue("zh-CN"), _catalogue("en")
    assert code in chinese, f"{code} has no Chinese words (apiErrors in zh-CN/common.json)"
    assert code in english, f"{code} has no English words (apiErrors in en/common.json)"
    assert HAN.search(chinese[code]), f"{code}: the Chinese copy is not Chinese"
    assert not HAN.search(english[code])
    # a name the answer does not carry would be printed as the placeholder itself
    per_evaluator = code.startswith("recommendation.evaluator_")
    allowed = NAMES.get(code, {"evaluator"} if per_evaluator else set())
    for copy in (chinese[code], english[code]):
        assert set(PLACEHOLDER.findall(copy)) <= allowed, code
