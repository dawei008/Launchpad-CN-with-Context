"""结果和汇总，与 COA 12 项同一种格式。

每一项的记录器（``Item``）和脱敏器（``Masker``）就是 COA 验收脚本里的那两个类
（``coa/e2e-cn/lib/evidence.py``，只依赖标准库），按路径加载，不另抄一份：
``<证据目录>/<运行号>/itemNN/result.json`` 的每个字段、每次重跑留一个 ``attempt-NN`` 目录、
``pass`` / ``fail`` / ``not-run`` 三种结果、任何一部分没做就是 ``not-run``，都是同一段代码给出的。

``summarize`` 是这里自己的：COA 的那个把 12 项的标题写死在模块里。它产出的键与 COA 的相同，
``integration/tests/test_acceptance_summary.py`` 拿两边各写一份来比。
"""

from __future__ import annotations

import calendar
import contextlib
import importlib.util
import json
import pathlib
import time
from dataclasses import dataclass
from types import ModuleType
from typing import Any

from . import REPO

_SOURCE = REPO / "coa" / "e2e-cn" / "lib" / "evidence.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("lpcoa_acceptance_coa_evidence", _SOURCE)
    if spec is None or spec.loader is None or not _SOURCE.is_file():
        raise OSError(f"{_SOURCE} 不在：结果的格式取自它")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COA = _load()
Item = COA.Item
Masker = COA.Masker
skip = COA.skip
PASS, FAIL, NOT_RUN, STARTED = COA.PASS, COA.FAIL, COA.NOT_RUN, COA.STARTED

#: 汇总里除各项之外、由驱动记下的键（与 COA 的 run.py 相同）。
ROUND_KEYS = ("deployment", "steps", "left_behind")


@dataclass
class Run:
    """一轮运行：``Item`` 要的那几个属性。"""

    run_id: str
    evidence_dir: pathlib.Path  # <证据目录>/<运行号>
    base_url: str
    login: str = "unified sign-in (the platform's identity provider); the built-in administrator by the local form"
    tls: str = "ca"
    ns_language: str = "n/a"


class State:
    """一项交给下一项的值（成员的邮箱、Agent 的编号）。只放名字，不放密码。"""

    def __init__(self, run: Run) -> None:
        self.path = run.evidence_dir / "state.json"
        self.data: dict[str, Any] = {}
        if self.path.exists():
            with contextlib.suppress(ValueError):
                self.data = json.loads(self.path.read_text(encoding="utf-8"))

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        if value is None:
            self.data.pop(key, None)
        else:
            self.data[key] = value
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _seconds(attempt: dict[str, Any]) -> int | None:
    """一次尝试用了多久；还没结束的是 ``None``。"""
    if attempt.get("status") == STARTED or not (attempt.get("started") and attempt.get("finished")):
        return None
    try:
        began, ended = (time.strptime(attempt[key], "%Y-%m-%dT%H:%M:%SZ") for key in ("started", "finished"))
    except ValueError:
        return None
    return calendar.timegm(ended) - calendar.timegm(began)


def _missing(number: int, title: str) -> dict[str, Any]:
    return {
        "item": number,
        "title": title,
        "status": NOT_RUN,
        "reason": "no result for this item in the run directory",
        "attempts": 0,
        "outcome": "not run",
        "seconds": None,
        "evidence": None,
    }


def _row(number: int, result: dict[str, Any]) -> dict[str, Any]:
    attempts = result.get("attempts") or [{"attempt": 1, "status": result["status"]}]
    last = attempts[-1].get("attempt", len(attempts))
    if result["status"] == STARTED:
        outcome = f"attempt {last} of {len(attempts)} started and did not finish"
    else:
        outcome = f"{result['status']} on attempt {last} of {len(attempts)}"
    return {
        "item": result["item"],
        "title": result["title"],
        "status": result["status"],
        "reason": result["reason"],
        "attempts": len(attempts),
        "outcome": outcome,
        "seconds": _seconds(attempts[-1]),
        "evidence": f"item{number:02d}/{attempts[-1].get('dir') or ''}".rstrip("/"),
        "earlier_attempts": [f"attempt {a.get('attempt')}: {a.get('status')}" for a in attempts[:-1]],
        "attempt_times": [
            {
                "attempt": a.get("attempt"),
                "status": a.get("status"),
                "started": a.get("started"),
                "finished": a.get("finished") if a.get("status") != STARTED else None,
            }
            for a in attempts
        ],
        "highlights": result.get("highlights", {}),
        "recorded_not_judged": result.get("recorded_not_judged", [o["name"] for o in result.get("observations", [])]),
    }


def summarize(run: Run, titles: dict[int, str], expected: list[int] | None = None, extra: dict | None = None) -> dict:
    """写 ``summary.json`` 并返回它。

    每个期望的项一行；没有结果的记 ``not-run``。只有期望的项全部 ``pass``、期望之外也没有不通过的结果时
    ``ok`` 才为真。``extra`` 是驱动记下的这一轮的事（``ROUND_KEYS``）；之后重新生成汇总时，原有的留着。
    """
    expected = sorted(expected or titles)
    rows = []
    for number in expected:
        path = run.evidence_dir / f"item{number:02d}" / "result.json"
        if not path.exists():
            rows.append(_missing(number, titles.get(number, "")))
            continue
        rows.append(_row(number, json.loads(path.read_text(encoding="utf-8"))))
    present = sorted(int(p.parent.name[4:]) for p in run.evidence_dir.glob("item[0-9][0-9]/result.json"))
    outside = []
    for number in present:
        if number in expected:
            continue
        try:
            result = json.loads((run.evidence_dir / f"item{number:02d}" / "result.json").read_text(encoding="utf-8"))
            outside.append({"item": number, "status": result.get("status"), "reason": result.get("reason", "")})
        except ValueError:
            outside.append({"item": number, "status": "unreadable", "reason": "result.json could not be read"})
    kept: dict[str, Any] = {}
    previous = run.evidence_dir / "summary.json"
    if previous.exists():
        with contextlib.suppress(ValueError):
            old = json.loads(previous.read_text(encoding="utf-8"))
            kept = {key: value for key, value in old.items() if key in ROUND_KEYS}
    out = {
        "run_id": run.run_id,
        "base_url": run.base_url,
        "evidence_dir": str(run.evidence_dir),
        "expected_items": expected,
        "ok": all(row["status"] == PASS for row in rows) and not [o for o in outside if o["status"] != PASS],
        "not_run": [row["item"] for row in rows if row["status"] == NOT_RUN],
        "results_outside_the_expected_items": [o["item"] for o in outside],
        "not_passing_outside_the_expected_items": [o for o in outside if o["status"] != PASS],
        "items": rows,
        **kept,
        **{key: value for key, value in (extra or {}).items() if key in ROUND_KEYS},
        "generated": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    run.evidence_dir.mkdir(parents=True, exist_ok=True)
    (run.evidence_dir / "summary.json").write_text(
        json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return out


def expected_last_time(run: Run) -> list[int] | None:
    """这一轮盘上的 ``summary.json`` 针对的项；没有汇总、读不出来时是 ``None``。"""
    try:
        old = json.loads((run.evidence_dir / "summary.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    numbers = old.get("expected_items") if isinstance(old, dict) else None
    if not isinstance(numbers, list) or not numbers or not all(isinstance(number, int) for number in numbers):
        return None
    return sorted(numbers)


def verdict_line(summary: dict[str, Any]) -> str:
    """一行：这一轮过没过，没过是因为什么。"""
    if summary["ok"]:
        return f"ALL EXPECTED ITEMS PASS (expected: {summary['expected_items']})"
    parts = []
    failing = [row["item"] for row in summary["items"] if row["status"] not in (PASS, NOT_RUN)]
    if failing:
        parts.append(f"expected items not passing: {failing}")
    if summary["not_run"]:
        parts.append(f"expected but not run: {summary['not_run']}")
    outside = summary.get("not_passing_outside_the_expected_items") or []
    if outside:
        parts.append("not passing outside the expected items: " + ", ".join(f"item {o['item']} ({o['status']})" for o in outside))
    return f"RUN NOT OK (expected: {summary['expected_items']}) — " + "; ".join(parts)
