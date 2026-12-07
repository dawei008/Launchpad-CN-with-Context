"""各版本特有的一次性步骤：跟着版本走的清单，升级命令在四个关口逐条核对。

清单文件是 ``integration/deploy/upgrades/<版本>.json``，每个发布的版本一份——**没有一次性步骤的版本也要有
一份空的**，这样"这个版本没有特别要做的事"是有人写下来的结论，而不是没人想过。升级命令读的是目标标签
的检出里的文件；从 A 升到 C、中间隔着 B 时，B 和 C 的清单都要过。

每一条属于一个关口（``gate``）：

- ``start``    开始之前，什么都还没改
- ``coa``      COA 的两个阶段之前
- ``console``  控制台主机更新之前（COA 已经是新版）
- ``finish``   全部做完之后、关构建主机之前

有两种（``kind``）：

- ``confirm``  人在别处做完（或看过、同意）之后，用 ``--confirm <版本>:<id>`` 确认；确认记在状态文件里。
- ``check``    一条只读的命令（``run``，仓库里的相对路径加参数），退出码 0 才算过。

谁来维护：哪个改动需要一次性步骤，就由做那个改动的人在同一个 PR 里往**下一个版本**的文件里加一条；
发版的人打标签之前看一遍这份文件（``integration/deploy/upgrades/README.md``）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GATES = ("start", "coa", "console", "finish")
KINDS = ("confirm", "check")
DIRECTORY = "integration/deploy/upgrades"

_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,48}$")
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")
#: ``check`` 的命令里可以用的占位符。
PLACEHOLDERS = ("env_file", "work", "tag", "commit", "coa_prefix", "coa_env", "region")
_ITEM_KEYS = {"id", "gate", "kind", "title", "why", "how", "who", "run"}


#: 每次升级都有的一条：读过 COA 的只读差异。不属于任何版本的清单，id 留给它用。
DIFF_READ = "coa-diff-read"


class ConditionError(Exception):
    """清单文件缺了，或者写得不对。"""


@dataclass(frozen=True)
class Item:
    version: str
    id: str
    gate: str
    kind: str
    title: str
    why: str
    how: str
    who: str
    run: tuple[str, ...]

    @property
    def key(self) -> str:
        return f"{self.version}:{self.id}"


def version_tuple(version: str) -> tuple[int, ...]:
    if not _VERSION.fullmatch(version):
        raise ConditionError(f"{version!r} 不是 X.Y.Z")
    return tuple(int(part) for part in version.split("."))


def parse(version: str, data: Any, *, source: str) -> list[Item]:
    """一份清单文件的内容 → 条目。任何一处不对就整份拒绝，说明是哪一条的哪一项。"""
    if not isinstance(data, dict) or set(data) - {"version", "items", "notes"}:
        raise ConditionError(f"{source}：最外层只能有 version、items、notes")
    if data.get("version") != version:
        raise ConditionError(f"{source}：version 是 {data.get('version')!r}，文件名说的是 {version}")
    rows = data.get("items")
    if not isinstance(rows, list):
        raise ConditionError(f"{source}：items 要是一个列表（没有一次性步骤就写空列表）")
    items: list[Item] = []
    for index, row in enumerate(rows, start=1):
        where = f"{source} 第 {index} 条"
        if not isinstance(row, dict) or set(row) - _ITEM_KEYS:
            raise ConditionError(f"{where}：只能有 {'、'.join(sorted(_ITEM_KEYS))}")
        for key in ("id", "gate", "kind", "title", "why"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ConditionError(f"{where}：缺 {key}")
        if not _ID.fullmatch(row["id"]):
            raise ConditionError(f"{where}：id 只用小写字母、数字、连字符")
        if row["gate"] not in GATES:
            raise ConditionError(f"{where}：gate 只能是 {'、'.join(GATES)}")
        if row["kind"] not in KINDS:
            raise ConditionError(f"{where}：kind 只能是 {'、'.join(KINDS)}")
        run = row.get("run", [])
        if row["kind"] == "check":
            if not isinstance(run, list) or not run or not all(isinstance(part, str) and part for part in run):
                raise ConditionError(f"{where}：check 要有 run（命令和参数的列表）")
            first = Path(run[0])
            if first.is_absolute() or ".." in first.parts:
                raise ConditionError(f"{where}：run 的第一项要是仓库里的相对路径")
            unknown = sorted({name for part in run for name in _PLACEHOLDER.findall(part)} - set(PLACEHOLDERS))
            if unknown:
                raise ConditionError(f"{where}：run 里有不认识的占位符 {'、'.join(unknown)}")
        else:
            if run:
                raise ConditionError(f"{where}：confirm 不带 run")
            if not isinstance(row.get("how"), str) or not row["how"].strip():
                raise ConditionError(f"{where}：confirm 要有 how（人照着做什么、看什么）")
        for key in ("how", "who"):
            if key in row and not isinstance(row[key], str):
                raise ConditionError(f"{where}：{key} 要是文字")
        if row["id"] == DIFF_READ:
            raise ConditionError(f"{where}：id {DIFF_READ} 是每次升级都有的那一条（读差异）留用的")
        if any(item.id == row["id"] for item in items):
            raise ConditionError(f"{where}：id {row['id']} 重复了")
        items.append(
            Item(
                version=version, id=row["id"], gate=row["gate"], kind=row["kind"], title=row["title"].strip(),
                why=row["why"].strip(), how=row.get("how", "").strip(), who=row.get("who", "").strip(), run=tuple(run),
            )  # fmt: skip
        )
    return items


def load_version(repo: Path, version: str) -> list[Item]:
    path = repo / DIRECTORY / f"{version}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not carried(repo):
            raise ConditionError(
                f"这份检出里一份升级清单也没有（{DIRECTORY}/ 下没有 <版本>.json）：它带的是第一个版本，"
                f"没有更早的版本可以升到 {version}。部署 {version} 用 lpcoa-deploy up；升级从下一个版本起才有"
            ) from None
        raise ConditionError(
            f"没有 {DIRECTORY}/{version}.json：{version} 有没有一次性的升级步骤，没有人写下来过。"
            "没有就建一份 items 为空的文件（见同目录的 README.md）"
        ) from None
    except (OSError, ValueError) as error:
        raise ConditionError(f"读不了 {path}：{error}") from error
    return parse(version, data, source=f"{DIRECTORY}/{version}.json")


def carried(repo: Path) -> list[str]:
    """这份检出带着哪些版本的清单。一份也不带的，是第一个版本的检出：没有更早的版本要升上来。"""
    directory = repo / DIRECTORY
    if not directory.is_dir():
        return []
    return sorted((path.stem for path in directory.glob("*.json") if _VERSION.fullmatch(path.stem)), key=version_tuple)


def versions_between(repo: Path, previous: str, target: str) -> list[str]:
    """从 ``previous`` 升到 ``target`` 要过哪些版本的清单：(previous, target] 里的那些。

    ``target`` 自己必须有文件；中间的版本以目录里有的文件为准（一个从没发布过的版本号不会有文件）。
    """
    low, high = version_tuple(previous), version_tuple(target)
    if high < low:
        raise ConditionError(f"{target} 比现在部署的 {previous} 旧：升级命令不做回退")
    chosen = [v for v in carried(repo) if low < version_tuple(v) <= high]
    if high > low and target not in chosen:
        chosen.append(target)  # 没有文件：load_version 会说清楚
    return chosen


def collect(repo: Path, previous: str, target: str) -> list[Item]:
    items: list[Item] = []
    for version in versions_between(repo, previous, target):
        items.extend(load_version(repo, version))
    return items


def fill(run: tuple[str, ...], values: dict[str, str]) -> list[str]:
    return [_PLACEHOLDER.sub(lambda match: values[match.group(1)], part) for part in run]


def diff_read(target: str, log: str) -> Item:
    """每次升级都有的一条：人读过 ``coa-diff`` 那一步的差异。它在 ``coa`` 关口，和版本清单里的条目一起核对。"""
    return Item(
        version=target, id=DIFF_READ, gate="coa", kind="confirm",
        title="读过 COA 的只读差异（coa-diff 那一步的输出），对照这个版本的版本说明；也已经通知用户",
        why="部署脚本不判断差异该不该有。带数据的资源被替换或删除、专用 runtime 那一项消失，部署下去就来不及了",
        how=(
            f"差异的全文在 {log}，末尾列出了要对着版本说明读的行。下面任何一条出现而版本说明里没有写，就不要确认，先问清楚："
            "身份源的数据库、图数据库集群、搜索域、任何一张表或桶被替换或删除；负载均衡、弹性地址、证书或 CA 的资源有变化；"
            "运行时显示为替换而不是原地更新；专用 runtime 那一项消失。正常的升级里看到的是函数、任务定义、运行时的镜像地址变化"
        ),
        who="操作者", run=(),
    )  # fmt: skip
