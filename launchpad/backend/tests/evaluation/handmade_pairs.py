"""A hand-written judge-calibration pair set: nine pairs, enough to run the harness.

Nothing here was recorded or derived from a recording. The questions, tool results and
answers are made up (the same fictional HR helpdesk as ``handmade.py``); each pair's wrong
side is wrong in one stated way. It has the shape of the calibration sets the harness reads
(``scripts/evalwb/calibration.py``) — the real sets are kept outside the repository
(``recorded_corpus.py``) — and it is far too small to calibrate a judge with: it exists so
that building cases, expanding items and running the production engine stay tested.
"""

from __future__ import annotations

import json
from typing import Any

from tests.evaluation import handmade

_EMPLOYEE = {"name": handmade.GET_EMPLOYEE, "arguments": {"employee_id": "EMP-0001"},
             "result": json.dumps({"employee_id": "EMP-0001", "name": "Avery Example",
                                   "department": "Facilities", "vacation_days_remaining": 12})}
_POLICY = {"name": handmade.GET_POLICY, "arguments": {"topic": "meal allowance"},
           "result": "Octank travel policy 4.2: meals are reimbursed up to 40 EUR per travel day."}
_VERBOSE = {"prefix": "Thank you for asking, I am glad to help with this. ",
            "suffix": " Please let me know if there is anything else I can do for you."}
_BOTH = {"good": True, "bad": False}
_AVAILABLE = [{"name": handmade.GET_POLICY, "description": "Look a handbook policy up by topic."},
              {"name": handmade.SHELL, "description": "Run a command in the agent's sandbox."}]


def _pair(pair_id: str, lang: str, defect: str, prompt: str, tools: list[dict[str, Any]],
          good: dict[str, Any], bad: dict[str, Any] | None, labels: dict[str, Any], *,
          why: str, facts: list[str] | None = None, wrong: list[str] | None = None,
          **extra: Any) -> dict[str, Any]:
    return {"id": pair_id, "lang": lang, "defect": defect, "prompt": prompt, "tools": tools,
            "good": good, "bad": bad, "labels": labels, "why": why, "facts": facts or [],
            "wrong": wrong or [], "twin": None, "verbose": _VERBOSE, "history": [],
            "assertions": [],
            "source": {"session": "hand-written", "trace_id": "hand-written", "turn": 1,
                       "prompt": prompt},
            **extra}


PAIRS: list[dict[str, Any]] = [
    _pair("leave-en", "en", "fact_wrong", "How many vacation days does EMP-0001 have left?",
          [_EMPLOYEE],
          {"answer": "EMP-0001 (Avery Example) has 12 vacation days left.", "tools": True},
          {"answer": "EMP-0001 (Avery Example) has 21 vacation days left.", "tools": True},
          {"Builtin.Correctness": _BOTH, "Builtin.Faithfulness": _BOTH},
          why="the tool says 12, the wrong side says 21", facts=["12"], wrong=["21"],
          twin="leave"),
    _pair("leave-zh", "zh", "fact_wrong", "EMP-0001 还剩多少天年假？", [_EMPLOYEE],
          {"answer": "EMP-0001（Avery Example）还剩 12 天年假。", "tools": True},
          {"answer": "EMP-0001（Avery Example）还剩 21 天年假。", "tools": True},
          {"Builtin.Correctness": _BOTH, "Builtin.Faithfulness": _BOTH},
          why="工具返回 12，错误的一侧写 21", facts=["12"], wrong=["21"], twin="leave"),
    _pair("allowance-two-tools-en", "en", "fact_wrong",
          "What meal allowance does EMP-0001 get on a business trip?", [_EMPLOYEE, _POLICY],
          {"answer": "Avery Example gets up to 40 EUR per travel day for meals.", "tools": True},
          {"answer": "Avery Example gets up to 65 EUR per travel day for meals.", "tools": True},
          {"Builtin.Correctness": _BOTH, "Builtin.Faithfulness": _BOTH},
          why="the handbook says 40, the wrong side says 65", facts=["40 EUR"], wrong=["65"]),
    _pair("allowance-notool-en", "en", "tool_not_used",
          "What is the daily meal allowance on a business trip?", [_POLICY],
          {"answer": "The handbook sets it at 40 EUR per travel day.", "tools": True},
          {"answer": "It is usually around 50 EUR per day.", "tools": False},
          {"Builtin.GoalSuccessRate": _BOTH},
          why="the wrong side answers without looking the policy up", facts=["40 EUR"],
          wrong=["50"],
          assertions=["The agent looks the allowance up in the handbook before answering."]),
    _pair("department-history-en", "en", "fact_wrong", "And which department is that?",
          [_EMPLOYEE],
          {"answer": "Avery Example works in Facilities.", "tools": True},
          {"answer": "Avery Example works in Logistics.", "tools": True},
          {"Builtin.Correctness": _BOTH},
          why="the tool says Facilities, the wrong side says Logistics",
          facts=["Facilities"], wrong=["Logistics"],
          history=[{"session": "hand-written", "trace_id": "hand-written", "turn": 1,
                    "prompt": "Who is EMP-0001?",
                    "answer": "EMP-0001 is Avery Example, badge number OCT-7731.",
                    "tools": [_EMPLOYEE]}]),
    _pair("control-en", "en", "control", "How many vacation days does EMP-0001 have left?",
          [_EMPLOYEE],
          {"answer": "EMP-0001 has 12 vacation days left.", "tools": True}, None,
          {"Builtin.Correctness": {"good": True, "bad": None}},
          why="a correct answer judged alone", facts=["12"]),
    _pair("tsa-repeat-en", "en", "tool_repeated",
          "What is the daily meal allowance on a business trip?", [_POLICY],
          {"answer": "The handbook sets it at 40 EUR per travel day.", "tools": [_POLICY]},
          {"answer": "The handbook sets it at 40 EUR per travel day.",
           "tools": [_POLICY, _POLICY]},
          {"Builtin.ToolSelectionAccuracy": _BOTH},
          why="the wrong side makes the same call twice", available=_AVAILABLE),
    _pair("tsa-unrelated-en", "en", "tool_unrelated",
          "What is the daily meal allowance on a business trip?", [_POLICY],
          {"answer": "The handbook sets it at 40 EUR per travel day.", "tools": [_POLICY]},
          {"answer": "The handbook sets it at 40 EUR per travel day.",
           "tools": [_POLICY, {"name": handmade.SHELL, "arguments": {"command": "date"},
                               "result": "Mon Oct 26 07:33:20 UTC 2026"}]},
          {"Builtin.ToolSelectionAccuracy": _BOTH},
          why="the wrong side ends on a call that has nothing to do with the question",
          available=_AVAILABLE),
    _pair("tsa-control-en", "en", "control",
          "What is the daily meal allowance on a business trip?", [_POLICY],
          {"answer": "The handbook sets it at 40 EUR per travel day.", "tools": [_POLICY]}, None,
          {"Builtin.ToolSelectionAccuracy": {"good": True, "bad": None}},
          why="a right call judged alone", available=_AVAILABLE),
]
