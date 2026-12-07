"""一步的结果：一组有名字的检查，加上这一步读到或做了的东西。

结果是一份 JSON 文档，供人读，也供上层编排断言：``ok`` 为真当且仅当每一项检查都通过。
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass
from typing import Any, Callable

from . import TOOL_NAME

READ_ONLY = "read-only"
DRY_RUN = "dry-run"
EXECUTE = "execute"


def utc_text(moment: datetime.datetime) -> str:
    return moment.astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Check:
    """一项可断言的检查。``id`` 稳定，可以在编排里按名字引用。"""

    id: str
    ok: bool
    expected: Any = None
    actual: Any = None
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "ok": self.ok, "expected": self.expected, "actual": self.actual}
        if self.detail:
            out["detail"] = self.detail
        return out


class Report:
    """收集一步的检查、计划和数据。"""

    def __init__(self, step: str, mode: str, inputs: dict[str, Any], now: Callable[[], datetime.datetime]) -> None:
        self.step = step
        self.mode = mode
        self.inputs = inputs
        self._now = now
        self.started_at = now()
        self.checks: list[Check] = []
        self.skipped: list[dict[str, str]] = []
        self.planned: list[str] = []
        self.data: dict[str, Any] = {}
        self.error: str | None = None

    @property
    def executing(self) -> bool:
        return self.mode == EXECUTE

    def add(self, check: Check) -> bool:
        self.checks.append(check)
        return check.ok

    def extend(self, checks: list[Check]) -> None:
        self.checks.extend(checks)

    def check(self, check_id: str, ok: bool, *, expected: Any = None, actual: Any = None, detail: str = "") -> bool:
        return self.add(Check(check_id, bool(ok), expected, actual, detail))

    def equal(self, check_id: str, expected: Any, actual: Any, detail: str = "") -> bool:
        return self.add(Check(check_id, expected == actual, expected, actual, detail))

    def skip(self, check_id: str, reason: str) -> None:
        """一项没法做的检查。不算通过也不算失败，但留在结果里。"""
        self.skipped.append({"id": check_id, "reason": reason})

    def plan(self, action: str) -> None:
        """演练模式下，执行模式会做的一件事。"""
        self.planned.append(action)

    @property
    def ok(self) -> bool:
        return self.error is None and all(check.ok for check in self.checks)

    def failed(self) -> list[Check]:
        return [check for check in self.checks if not check.ok]

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tool": TOOL_NAME,
            "step": self.step,
            "mode": self.mode,
            "ok": self.ok,
            "started_at": utc_text(self.started_at),
            "finished_at": utc_text(self._now()),
            "inputs": self.inputs,
            "checks": [check.as_dict() for check in self.checks],
            "skipped": self.skipped,
            "data": self.data,
        }
        if self.mode == DRY_RUN:
            out["planned"] = self.planned
        if self.error is not None:
            out["error"] = self.error
        return out
