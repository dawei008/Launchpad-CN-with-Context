#!/usr/bin/env python3
"""从上游带来的文件：哪些改过，改过的有没有写明，新文件上的版权行。

仓库里有一部分文件来自 Context Ontology Accelerator（Apache-2.0）。那份许可的第 4 条 (b) 款要求：
改过的文件带一条显著的声明，说明它被改过。这个脚本拿一份上游基线（上游某个版本的每个文件的路径和
git blob 哈希，tools/release/upstream/ 下）和工作树比，做四件事：

    list      数一数：与上游一字不差的、改过的、改过而且带着声明的、没有许可头只能列进清单的
    mark      给改过的、带许可头的文件在许可头下面加一行声明（默认只演练；--apply 才写；--sample N 看效果）
    sync      重写 MODIFICATIONS.md（没有许可头、加不了声明的那些文件的清单），并把"待声明清单"里已经
              不成立的条目划掉。待声明清单只减不增：新改了一个上游文件，要做的是给它加声明
    check     门禁用：改过的上游文件要么带着声明，要么在待声明清单里；两份清单不过期
    holder    我们新写的文件里照上游格式抄来的版权行：列出来，或者换成给定的权利人（--apply 才写）
    baseline  从一份上游的本地检出重新生成基线（换上游版本时用）

声明是固定的一句英文（NOTICE_TEXT），不带权利人的名字，也不带产品名。

只用标准库；不联网。比的是工作树里的文件，所以在没有 git 的导出副本里也能跑（holder 在那里靠遍历目录）。
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

BASELINE = "tools/release/upstream/coa-v0.3.11.tsv"
PENDING = "tools/release/upstream/notice-pending.txt"
LISTING = "MODIFICATIONS.md"

# 我们的路径前缀 → 上游的路径前缀。靠前的先认：控制台里的网页，测试在 __tests__/ 下（上游在 tests/），src/ 摊平了。
MAPPING: tuple[tuple[str, str], ...] = (
    ("launchpad/frontend/src/coa/__tests__/", "packages/web-app/tests/"),
    ("launchpad/frontend/src/coa/", "packages/web-app/src/"),
    ("launchpad/frontend/src/coa/", "packages/web-app/"),
    ("launchpad/frontend/vendor/coa-shared/", "libs/ts-shared/src/"),
    ("coa/", ""),
)
# 可能有上游文件的目录（holder 只在这里面找新文件）
ROOTS: tuple[str, ...] = ("coa/", "launchpad/frontend/src/coa/", "launchpad/frontend/vendor/")

NOTICE_TEXT = "Modified from the upstream original. See NOTICE at the repository root."
SPDX = re.compile(r"SPDX-License-Identifier:[ \t]*[\w.+-]+(?:[ \t]+(?:AND|OR|WITH)[ \t]+[\w.+-]+)*")
# 许可头只在文件开头找这么多行（上游的头在第 1 到 3 行；再往下的是别人的许可文本，不是头）
HEADER_LINES = 10
# 行注释的记号；块注释的开和关
LINE_COMMENTS = {"#", "//", "*", "--", ";", "@rem", "REM"}
BLOCKS = {"/*": "*/", "<!--": "-->", "{/*": "*/}"}

# 上游的版权行（新文件里照格式抄来的就是这一句）
UPSTREAM_COPYRIGHT = re.compile(r"Copyright (?:\(c\) )?(?:\d{4}(?:-\d{4})? )?Amazon\.com, Inc\. or its affiliates\.(?: All Rights Reserved\.)?")

_SKIP_DIRS = {".git", "node_modules", ".venv", "__pycache__", "cdk.out", "dist", "build", "target",
              ".ruff_cache", ".pytest_cache", ".mypy_cache", ".nx", ".gradle"}


class UsageError(Exception):
    """命令没法做下去：基线不在、参数不对。"""


# ---------------------------------------------------------------- 基线和比对

@dataclass
class Baseline:
    meta: dict[str, str]
    blobs: dict[str, str]              # 上游路径 → blob 哈希


def read_baseline(path: Path) -> Baseline:
    if not path.is_file():
        raise UsageError(f"没有上游基线 {path}")
    meta: dict[str, str] = {}
    blobs: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.startswith("#"):
            key, _, value = line[1:].partition(":")
            if value.strip():
                meta[key.strip()] = value.strip()
            continue
        if not line.strip():
            continue
        sha, tab, name = line.partition("\t")
        if not tab or not re.fullmatch(r"[0-9a-f]{40}", sha) or not name:
            raise UsageError(f"{path}:{number} 不是「哈希<TAB>路径」")
        blobs[name] = sha
    return Baseline(meta, blobs)


def blob_hash(path: Path) -> str:
    """git 给这个文件算的 blob 哈希（符号链接算的是它指向的路径）。"""
    data = os.readlink(path).encode() if path.is_symlink() else path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # noqa: S324 - git 的对象哈希，不是安全用途


def pair_with_upstream(root: Path, baseline: Baseline) -> dict[str, str]:
    """我们的路径 → 它对应的上游路径（只列工作树里有的）。同一个文件被两条规则点到时，靠前的规则说了算。"""
    pairs: dict[str, str] = {}
    for ours, theirs in MAPPING:
        for name in baseline.blobs:
            if not name.startswith(theirs):
                continue
            path = ours + name[len(theirs):]
            if path not in pairs and os.path.lexists(root / path):
                pairs[path] = name
    return pairs


@dataclass
class Header:
    index: int                         # SPDX 那一行是第几行（从 0 数）
    notice: list[str] | None           # 加声明之后，SPDX 那一行要换成的行；None 是这种写法不认识


def find_header(lines: list[str]) -> Header | None:
    """lines 带行尾。文件开头没有 SPDX 标识的，就是没有许可头。"""
    for index, line in enumerate(lines[:HEADER_LINES]):
        match = SPDX.search(line)
        if match is None:
            continue
        body, ending = (line[:-2], "\r\n") if line.endswith("\r\n") else (line[:-1], "\n") if line.endswith("\n") else (line, "\n")
        prefix, suffix = body[:match.start()], body[match.end():]
        opener, closer = prefix.strip(), suffix.strip()
        indent = prefix[:len(prefix) - len(prefix.lstrip())]
        if not closer and (opener in LINE_COMMENTS or (not opener and _inside_block(lines[:index]))):
            return Header(index, [body + ending, prefix + NOTICE_TEXT + ending])
        if closer and BLOCKS.get(opener) == closer:                       # 一行一个块注释：再写一个
            return Header(index, [body + ending, prefix + NOTICE_TEXT + suffix + ending])
        if closer in BLOCKS.values() and (opener in ("", "*")) and _inside_block(lines[:index]):
            # 块注释在这一行收尾：把收尾挪到声明后面
            return Header(index, [body[:match.end()] + ending, (prefix if opener else indent) + NOTICE_TEXT + suffix + ending])
        return Header(index, None)
    return None


def _inside_block(before: list[str]) -> bool:
    text = "".join(before)
    return any(text.rfind(opener) > text.rfind(closer) for opener, closer in BLOCKS.items() if opener in text)


def has_notice(lines: list[str]) -> bool:
    return any(NOTICE_TEXT in line for line in lines[:HEADER_LINES + 2])


def read_lines(path: Path) -> list[str] | None:
    """文本文件的各行（带行尾）；不是 UTF-8 文本的返回 None。"""
    if path.is_symlink():
        return None
    data = path.read_bytes()
    if b"\0" in data:
        return None
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


@dataclass
class Inventory:
    baseline: Baseline
    pairs: dict[str, str]
    identical: list[str] = field(default_factory=list)
    marked: list[str] = field(default_factory=list)        # 改过，带许可头，已有声明
    unmarked: list[str] = field(default_factory=list)      # 改过，带许可头，还没有声明，脚本能加
    odd: list[str] = field(default_factory=list)           # 改过，带许可头，还没有声明，头的写法脚本不认识
    bare: list[str] = field(default_factory=list)          # 改过，没有许可头（或不是文本）：进 MODIFICATIONS.md

    @property
    def modified(self) -> list[str]:
        return sorted(self.marked + self.unmarked + self.odd + self.bare)

    @property
    def owing(self) -> list[str]:
        return sorted(self.unmarked + self.odd)


def take_inventory(root: Path, baseline: Baseline | None = None) -> Inventory:
    baseline = baseline or read_baseline(root / BASELINE)
    inventory = Inventory(baseline, pair_with_upstream(root, baseline))
    for path, name in sorted(inventory.pairs.items()):
        if blob_hash(root / path) == baseline.blobs[name]:
            inventory.identical.append(path)
            continue
        lines = read_lines(root / path)
        header = find_header(lines) if lines is not None else None
        if lines is None or header is None:
            inventory.bare.append(path)
        elif has_notice(lines):
            inventory.marked.append(path)
        elif header.notice is None:
            inventory.odd.append(path)
        else:
            inventory.unmarked.append(path)
    return inventory


# ---------------------------------------------------------------- 加声明

def with_notice(lines: list[str]) -> list[str] | None:
    """加了声明之后的各行；已经有声明、没有许可头、头的写法不认识的，返回 None。"""
    header = find_header(lines)
    if header is None or header.notice is None or has_notice(lines):
        return None
    return lines[:header.index] + header.notice + lines[header.index + 1:]


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_bytes("".join(lines).encode("utf-8"))        # 不经过换行转换：行尾保持原样


def _sample(paths: list[str], number: int, root: Path) -> list[str]:
    """抽样：先让每种头的写法各出一个，剩下的在清单里等距取。"""
    seen: dict[tuple[str, int], str] = {}
    for path in paths:
        lines = read_lines(root / path) or []
        header = find_header(lines)
        if header is not None:
            shape = SPDX.sub("", lines[header.index]).strip()
            seen.setdefault((shape, header.index), path)
    chosen = list(seen.values())[:number]
    rest = [path for path in paths if path not in chosen]
    need = number - len(chosen)
    if need > 0 and rest:
        step = max(len(rest) // need, 1)
        chosen += rest[step // 2::step][:need]
    return sorted(chosen)


# ---------------------------------------------------------------- 两份清单

def read_pending(root: Path) -> list[str]:
    path = root / PENDING
    if not path.is_file():
        return []
    return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]


def pending_text(paths: list[str]) -> str:
    head = ("# 改过的上游文件里还没有加声明的（一行一个路径）。\n"
            "# 这份清单只减不增：tools/release/upstream-files.py mark --apply 加完声明会把条目划掉；\n"
            "# 新改了一个上游文件，要做的是给它加声明（mark --apply <路径>），不是往这里添一行。\n"
            "# 清单不空的时候，改过的上游文件并没有都带着声明，公开副本导不出去。\n")
    return head + "".join(path + "\n" for path in sorted(paths))


def listing_text(inventory: Inventory) -> str:
    meta = inventory.baseline.meta
    name, rev, url = meta.get("name", "the upstream project"), meta.get("rev", ""), meta.get("url", "")
    lines = [
        "# Modified upstream files",
        "",
        f"Part of this repository comes from {name}{' ' + rev if rev else ''}" + (f" ({url})" if url else "") + ".",
        "A file taken from it and changed here carries this line under its license header:",
        "",
        f"    {NOTICE_TEXT}",
        "",
        "The files below were changed as well, but have no license header to put that line under",
        "(JSON, lock files, Markdown, configuration and the like). This list is their notice.",
        "It is generated by `tools/release/upstream-files.py sync`; do not edit it by hand.",
        "",
    ]
    lines += [f"- `{path}`" for path in sorted(inventory.bare)]
    return "\n".join(lines) + "\n"


def problems(root: Path, inventory: Inventory) -> list[str]:
    """门禁要报的事。空的就是都对。"""
    found: list[str] = []
    pending = read_pending(root)
    owing = set(inventory.owing)
    for path in sorted(owing - set(pending)):
        found.append(f"改过的上游文件没有声明：{path}（运行 tools/release/upstream-files.py mark --apply {path}）")
    for path in sorted(set(pending) - owing):
        found.append(f"待声明清单里的条目已经不成立：{path}（运行 tools/release/upstream-files.py sync）")
    if len(pending) != len(set(pending)):
        found.append(f"{PENDING} 里有重复的条目")
    listing = root / LISTING
    if not listing.is_file() or listing.read_text(encoding="utf-8") != listing_text(inventory):
        found.append(f"{LISTING} 与现在的文件对不上（运行 tools/release/upstream-files.py sync）")
    return found


# ---------------------------------------------------------------- 新文件上的版权行

def tracked_files(root: Path) -> list[str]:
    """ROOTS 下的文件。有 git 就问 git，没有（导出的副本）就遍历目录。"""
    done = subprocess.run(["git", "-C", str(root), "ls-files", "-z", "--", *ROOTS], capture_output=True, check=False)
    if done.returncode == 0 and done.stdout:
        return sorted(name for name in done.stdout.decode("utf-8").split("\0") if name)
    names: list[str] = []
    for top in ROOTS:
        for directory, subdirs, files in os.walk(root / top):
            subdirs[:] = [name for name in subdirs if name not in _SKIP_DIRS]
            names += [str((Path(directory) / name).relative_to(root)) for name in files]
    return sorted(names)


def new_files_with_upstream_copyright(root: Path, inventory: Inventory) -> list[str]:
    found = []
    for path in tracked_files(root):
        if path in inventory.pairs:
            continue
        lines = read_lines(root / path)
        if lines and any(UPSTREAM_COPYRIGHT.search(line) for line in lines[:HEADER_LINES]):
            found.append(path)
    return found


def with_holder(lines: list[str], copyright_line: str) -> list[str] | None:
    for index, line in enumerate(lines[:HEADER_LINES]):
        if UPSTREAM_COPYRIGHT.search(line):
            return lines[:index] + [UPSTREAM_COPYRIGHT.sub(lambda _: copyright_line, line, count=1)] + lines[index + 1:]
    return None


# ---------------------------------------------------------------- 命令

def cmd_list(args: argparse.Namespace) -> int:
    inventory = take_inventory(args.root)
    meta = inventory.baseline.meta
    print(f"上游基线：{meta.get('name', '?')} {meta.get('rev', '?')}（{len(inventory.baseline.blobs)} 个文件），工作树里对得上的 {len(inventory.pairs)} 个")
    print(f"  与上游一字不差      {len(inventory.identical):5d}")
    print(f"  改过                {len(inventory.modified):5d}")
    print(f"    带许可头，已有声明  {len(inventory.marked):5d}")
    print(f"    带许可头，没有声明  {len(inventory.unmarked):5d}")
    print(f"    头的写法不认识      {len(inventory.odd):5d}")
    print(f"    没有许可头          {len(inventory.bare):5d}（列在 {LISTING}）")
    groups = {"modified": inventory.modified, "identical": inventory.identical, "marked": inventory.marked,
              "unmarked": inventory.unmarked, "odd": inventory.odd, "bare": inventory.bare}
    if args.show:
        for path in groups[args.show]:
            print(path)
    return 0


def cmd_mark(args: argparse.Namespace) -> int:
    root = args.root
    inventory = take_inventory(root)
    wanted = inventory.unmarked
    if args.paths:
        named = [os.path.relpath(os.path.abspath(path), root) for path in args.paths]
        strangers = [path for path in named if path not in inventory.modified]
        if strangers:
            raise UsageError("不是改过的上游文件：" + "、".join(strangers[:5]))
        wanted = [path for path in named if path in inventory.unmarked]
    if args.sample:
        for path in _sample(wanted, args.sample, root):
            before = read_lines(root / path) or []
            after = with_notice(before) or before
            sys.stdout.writelines(difflib.unified_diff(before, after, f"a/{path}", f"b/{path}", n=2))
        return 0
    changed = 0
    for path in wanted:
        after = with_notice(read_lines(root / path) or [])
        if after is None:
            continue
        changed += 1
        if args.apply:
            _write_lines(root / path, after)
    verb = "加了声明" if args.apply else "会加声明（演练，没有写；--apply 才写）"
    print(f"{verb}：{changed} 个文件。已有声明的 {len(inventory.marked)} 个，没有许可头的 {len(inventory.bare)} 个（在 {LISTING} 里）。")
    for path in inventory.odd:
        print(f"  头的写法不认识，要手工加一行：{path}")
    if args.apply:
        _sync(root)
    return 0


def _sync(root: Path, seed: bool = False) -> None:
    inventory = take_inventory(root)
    owing = set(inventory.owing)
    before = read_pending(root)
    after = sorted(owing) if seed else [path for path in before if path in owing]
    (root / PENDING).parent.mkdir(parents=True, exist_ok=True)
    (root / PENDING).write_text(pending_text(after), encoding="utf-8")
    (root / LISTING).write_text(listing_text(inventory), encoding="utf-8")
    print(f"{PENDING}：{len(before)} 条 → {len(after)} 条；{LISTING}：{len(inventory.bare)} 个文件。")


def cmd_sync(args: argparse.Namespace) -> int:
    _sync(args.root, seed=args.seed_pending)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    inventory = take_inventory(args.root)
    found = problems(args.root, inventory)
    for line in found[:args.top]:
        print(line)
    if len(found) > args.top:
        print(f"……还有 {len(found) - args.top} 条")
    pending = len(read_pending(args.root))
    print(f"upstream-files check：改过的上游文件 {len(inventory.modified)} 个，带声明 {len(inventory.marked)} 个，"
          f"待声明 {pending} 个，列在 {LISTING} 的 {len(inventory.bare)} 个；" + ("有 %d 处不对" % len(found) if found else "通过"))
    return 1 if found else 0


def cmd_holder(args: argparse.Namespace) -> int:
    root = args.root
    paths = new_files_with_upstream_copyright(root, take_inventory(root))
    if args.holder is None:
        for path in paths:
            print(path)
        print(f"新文件里带着上游版权行的：{len(paths)} 个", file=sys.stderr)
        return 0
    holder = args.holder.strip()
    if not holder or "\n" in holder or "待定" in holder or "<" in holder:
        raise UsageError("--holder 要一个真的名字（一行，不是占位）")
    line = f"Copyright {args.year} {holder}" if args.year else f"Copyright {holder}"
    changed = 0
    for path in paths:
        after = with_holder(read_lines(root / path) or [], line)
        if after is None:
            continue
        changed += 1
        if args.apply:
            _write_lines(root / path, after)
    verb = "换了版权行" if args.apply else "会换版权行（演练，没有写；--apply 才写）"
    print(f"{verb}：{changed} 个文件 → 「{line}」。上游的文件（改过的和没改的）不动。")
    return 0


def cmd_baseline(args: argparse.Namespace) -> int:
    source = Path(args.source)
    commit = subprocess.run(["git", "-C", str(source), "rev-parse", f"{args.rev}^{{commit}}"], capture_output=True, text=True, check=False)
    if commit.returncode != 0:
        raise UsageError(f"{source} 里没有 {args.rev}")
    listed = subprocess.run(["git", "-C", str(source), "ls-tree", "-r", "-z", commit.stdout.strip()], capture_output=True, check=True)
    rows = []
    for record in listed.stdout.decode("utf-8").split("\0"):
        if not record:
            continue
        info, name = record.split("\t", 1)
        _, kind, sha = info.split()
        if kind != "blob":
            continue                                             # 子模块没有内容可比
        if "\t" in name or "\n" in name:
            raise UsageError(f"上游路径里有制表符或换行，基线写不下：{name!r}")
        rows.append((name, sha))
    target = args.root / (args.out or BASELINE)
    target.parent.mkdir(parents=True, exist_ok=True)
    head = (f"# name: {args.name}\n# url: {args.url}\n# rev: {args.rev}\n# commit: {commit.stdout.strip()}\n"
            "# 每行：git blob 哈希 <TAB> 上游路径。tools/release/upstream-files.py baseline 生成，不要手改。\n")
    target.write_text(head + "".join(f"{sha}\t{name}\n" for name, sha in sorted(rows)), encoding="utf-8")
    print(f"{target.relative_to(args.root)}：{len(rows)} 个文件，{args.rev} = {commit.stdout.strip()[:12]}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--root", type=Path, default=REPO, help="仓库根（默认是这个脚本所在的仓库）")
    commands = parser.add_subparsers(dest="command", required=True)

    sub = commands.add_parser("list", help="数一数")
    sub.add_argument("--show", choices=("modified", "identical", "marked", "unmarked", "odd", "bare"), help="把这一类的路径打出来")
    sub.set_defaults(run=cmd_list)

    sub = commands.add_parser("mark", help="给改过的上游文件加声明")
    sub.add_argument("paths", nargs="*", help="只处理这些文件（默认是全部还没有声明的）")
    sub.add_argument("--apply", action="store_true", help="真的写")
    sub.add_argument("--sample", type=int, metavar="N", help="不写，打出 N 个文件加声明前后的差别")
    sub.set_defaults(run=cmd_mark)

    sub = commands.add_parser("sync", help=f"重写 {LISTING}，划掉待声明清单里不成立的条目")
    sub.add_argument("--seed-pending", action="store_true", help="把现在所有没有声明的文件写进待声明清单（只在第一次建清单时用）")
    sub.set_defaults(run=cmd_sync)

    sub = commands.add_parser("check", help="门禁：改过的上游文件都有声明或在待声明清单里")
    sub.add_argument("--top", type=int, default=20, help="最多打出多少条")
    sub.set_defaults(run=cmd_check)

    sub = commands.add_parser("holder", help="新文件里照上游格式抄来的版权行")
    sub.add_argument("--holder", help="权利人的名字；不给就只列文件")
    sub.add_argument("--year", help="年份（可不给）")
    sub.add_argument("--apply", action="store_true", help="真的写")
    sub.set_defaults(run=cmd_holder)

    sub = commands.add_parser("baseline", help="从上游的本地检出重新生成基线")
    sub.add_argument("--from", dest="source", required=True, help="上游仓库的本地检出")
    sub.add_argument("--rev", required=True, help="上游的标签或提交")
    sub.add_argument("--name", required=True, help="上游项目的名字")
    sub.add_argument("--url", required=True, help="上游仓库的地址")
    sub.add_argument("--out", help=f"写到哪（默认 {BASELINE}）")
    sub.set_defaults(run=cmd_baseline)

    args = parser.parse_args(argv)
    args.root = args.root.resolve()
    try:
        return args.run(args)
    except UsageError as error:
        print(f"upstream-files：{error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
