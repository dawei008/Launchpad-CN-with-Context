"""状态文件：一次升级的每一步做到哪了。重跑时靠它跳过已通过的步骤、接上还在跑的作业。

一个环境的一次升级（一个标签）一份文件，放在仓库之外的工作目录里：``<工作目录>/upgrade-<标签>.json``。
每一步的全部输出另存在 ``<工作目录>/logs/<标签>/<步骤>.log``。两处都可能有地址和带账号的 ARN，不进提交。
"""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
from typing import Any

SCHEMA = 1

PASSED = "passed"
FAILED = "failed"
RUNNING = "running"
#: 这一步这次没有做，也不算通过：做它要的东西没有给（比如没有测试账户）。下次运行会再看一遍。
SKIPPED = "skipped"


class StateError(Exception):
    """状态文件读不了，或者记的是另一次运行（另一套环境、另一个标签）。"""


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class State:
    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path = path
        self.data = data

    # ---- 读和建 ----

    @classmethod
    def open(cls, path: Path, identity: dict[str, str]) -> State:
        """读已有的状态文件，或者建一份新的。已有的那份必须说的是同一个环境、同一个标签、同一个提交。"""
        if path.exists():
            state = cls.load(path)
            recorded = state.data.get("identity", {})
            mismatched = sorted(k for k, v in identity.items() if recorded.get(k) != v)
            if mismatched:
                different = "；".join(f"{k}：文件里是 {recorded.get(k, '没有')}，这一次是 {identity[k]}" for k in mismatched)
                raise StateError(
                    f"{path} 记的是另一次运行（{different}）。这个工作目录是那一次的："
                    "换一个工作目录；或者先看清那一次还要不要，不要了就把这份文件挪走再跑"
                )
            return state
        return cls(path, {"schema": SCHEMA, "identity": dict(identity), "created_at": now(), "steps": {}, "confirmations": {}})

    @classmethod
    def load(cls, path: Path) -> State:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise StateError(f"读不了状态文件 {path}：{error}") from error
        if not isinstance(data, dict) or data.get("schema") != SCHEMA or not isinstance(data.get("steps"), dict):
            raise StateError(f"{path} 不是本工具这一版的状态文件")
        data.setdefault("confirmations", {})
        return cls(path, data)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        descriptor = os.open(str(temporary), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(self.data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(str(temporary), str(self.path))

    # ---- 步骤 ----

    def step(self, step_id: str) -> dict[str, Any]:
        return self.data["steps"].setdefault(step_id, {"attempts": 0})

    def status(self, step_id: str) -> str | None:
        return self.data["steps"].get(step_id, {}).get("status")

    def begin(self, step_id: str) -> dict[str, Any]:
        """开始（或接着做）一步。上一次是失败的才算新的一次尝试；还在跑的是同一次。"""
        record = self.step(step_id)
        if record.get("status") != RUNNING:
            record["attempts"] = int(record.get("attempts", 0)) + 1
            record["started_at"] = now()
            record.pop("finished_at", None)
            record.pop("exit_code", None)
            record.pop("message", None)
            record.pop("job", None)
            record.pop("lost", None)
            record.pop("overridden", None)
            record.pop("by_hand", None)
        record["status"] = RUNNING
        self.save()
        return record

    def finish(self, step_id: str, *, passed: bool, exit_code: int | None = None, message: str | None = None) -> None:
        record = self.step(step_id)
        record["status"] = PASSED if passed else FAILED
        record["finished_at"] = now()
        if exit_code is not None:
            record["exit_code"] = exit_code
        if message:
            record["message"] = message
        self.save()

    def skipped(self, step_id: str, reason: str) -> None:
        """这一步这次没有做（不是失败，也不是通过）：记下为什么，汇总和 ``status`` 里看得出来。"""
        record = self.step(step_id)
        record["status"] = SKIPPED
        record["finished_at"] = now()
        record["message"] = reason
        self.save()

    def skipped_steps(self) -> list[tuple[str, str]]:
        """``(步骤, 为什么)``：这次运行里跳过、没有做的。"""
        return [(step_id, str(record.get("message") or "")) for step_id, record in self.data["steps"].items()
                if record.get("status") == SKIPPED]

    # ---- 只读核对的人工放行 ----

    def override(self, step_id: str, entry: dict[str, Any]) -> None:
        """这一步（只读的核对）没有通过，操作者带理由放行：按通过记，另记下放行的内容。"""
        record = self.step(step_id)
        record["status"] = PASSED
        record["finished_at"] = now()
        record["overridden"] = entry
        self.data.setdefault("overrides", []).append(entry)
        self.save()

    # ---- 由人手工完成的步骤 ----

    def by_hand(self, step_id: str, entry: dict[str, Any]) -> None:
        """这一步（会改东西的）工具做不了，由人手工做完：按通过记，另记下是谁、为什么。"""
        record = self.step(step_id)
        record["status"] = PASSED
        record["finished_at"] = now()
        record.pop("lost", None)
        record.pop("exit_code", None)
        record.pop("message", None)
        record["by_hand"] = entry
        self.data.setdefault("by_hand", []).append(entry)
        self.save()

    # ---- 人工确认 ----

    def confirm(self, key: str) -> None:
        self.data["confirmations"].setdefault(key, {"at": now()})
        self.save()

    def confirmed(self, key: str) -> bool:
        return key in self.data["confirmations"]

    # ---- 从零部署：这个工作目录建过哪些栈 ----

    def claim(self, group: str) -> None:
        """记下"这一组栈是这次部署要建的"。在建之前记：账号里有这一组的栈而这里没有记录，就是撞名。"""
        self.data.setdefault("claims", {}).setdefault(group, {"at": now()})
        self.save()

    def claimed(self, group: str) -> bool:
        return group in self.data.get("claims", {})

    # ---- 这次升级记下的值（上一个标签和提交、主机的实例号等） ----

    def remember(self, **facts: Any) -> None:
        self.data.setdefault("facts", {}).update(facts)
        self.save()

    def fact(self, name: str) -> Any:
        return self.data.get("facts", {}).get(name)
