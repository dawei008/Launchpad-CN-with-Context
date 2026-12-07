#!/usr/bin/env python3
"""两个产品共用的版本号：仓库根目录的 VERSION 是唯一来源。

    tools/release/version.py show     # 打印版本号
    tools/release/version.py check    # 核对"只有一个来源"，有不一致退出码 1
    tools/release/version.py sync     # 改了 VERSION 之后，把它写进所有副本

改版本号只有一种做法：改 VERSION，跑 sync，提交。

为什么还有副本：包管理器（pip、uv、hatchling、npm、pnpm）解析一个包时要在它的清单里读到写死的
`version`，读不了外部文件；锁文件里又记着本地包的版本。所以清单和锁文件里的版本号留着，但它们只是
VERSION 的副本：sync 写，check 守。运行时显示的版本不读这些副本，直接读 VERSION
（COA 的 infra/lib/stacks/foundation/entry-files-stack.ts，Launchpad 的 backend/app/core/version.py）。
根目录 README 页首的版本徽章是给人看的一份副本，同样由 sync 写、check 守。

check 核对四件事：
  1. VERSION 是 X.Y.Z（不带 v，不带后缀，主版本号至少是 1）。
  2. 仓库里没有第二个叫 VERSION 的文件。
  3. 每个副本（产品清单、锁文件里本地包的条目、根目录 README 的版本徽章）都等于 VERSION。
  4. 仓库里每一个声明了版本号的清单（pyproject.toml、package.json、Cargo.toml），要么是副本，
     要么列在 NOT_THE_PRODUCT_VERSION 里并写明它的版本号是什么的版本。新加的清单必须归到其中一边。

只读写这份检出里的文件，不访问网络，不调用包管理器。
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
VERSION_NAME = "VERSION"

# 不带 v、不带后缀：它要原样写进 PEP 621 和 npm 的清单，发布标签是 "v" 加上它。
VERSION_RE = re.compile(r"[1-9]\d*\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")

# 写着产品版本号的清单。显式列出，不做整棵树的遍历：夹具或临时目录里的清单不会被改写。
PRODUCT_MANIFEST_GLOBS = (
    "coa/pyproject.toml",
    "coa/package.json",
    "coa/infra/package.json",
    "coa/entry/pyproject.toml",
    "coa/libs/*/pyproject.toml",
    "coa/libs/*/package.json",
    "coa/packages/*/pyproject.toml",
    "coa/packages/*/package.json",
    "coa/libs/*/src/*/__init__.py",
    "coa/packages/*/src/*/__init__.py",
    "coa/packages/*/src/*/*/__init__.py",
    "launchpad/backend/pyproject.toml",
    "launchpad/infra/pyproject.toml",
    "launchpad/frontend/package.json",
    # 不是清单：仓库首页的版本徽章。只认根目录的这一份。
    "README.md",
)

# 生成的、第三方的、构建出来的目录：从不改写。
EXCLUDED_PARTS = frozenset(
    {"smithy-generated", "node_modules", ".venv", "venv", "dist", "build", "cdk.out", "__pycache__", ".git", "target"}
)

# uv 的锁文件：本地包（editable / virtual）的条目带着版本号。
UV_LOCKS = ("coa/uv.lock", "launchpad/backend/uv.lock", "launchpad/infra/uv.lock")
# npm 的锁文件：开头和 packages[""] 各记一次自己的版本号。
NPM_LOCKS = ("launchpad/frontend/package-lock.json",)

# 声明了版本号、但那不是产品版本号的清单，以及它是什么的版本。
NOT_THE_PRODUCT_VERSION = {
    "launchpad/frontend/vendor/coa-clients/control-plane/package.json": "Smithy 生成的客户端包，版本号是生成器写的",
    "launchpad/policy-engine/crates/lp-dogwood/Cargo.toml": "策略引擎的 crate，版本号进 Cargo.lock 和引擎的产物名，随引擎自己变",
    "launchpad/policy-engine/crates/lp-policy-engine/Cargo.toml": "策略引擎的 crate，版本号进 Cargo.lock 和引擎的产物名，随引擎自己变",
    "launchpad/tests/e2e/package.json": "端到端测试的工具包，不发布",
}

# 每种清单一个带三个分组的模式：第 2 组是版本号，第 1、3 组是它两边的原文，
# 替换时只动版本号，文件其余部分逐字节不变。
_PYPROJECT = re.compile(r"(^\[project\](?:[^\[]*?)^version\s*=\s*[\"'])([^\"']+)([\"'])", re.MULTILINE | re.DOTALL)
# 两个空格缩进的顶层键；嵌在别的对象里的 "version" 缩进更深，不会匹配。
_PACKAGE_JSON = re.compile(r"(^  \"version\"\s*:\s*\")([^\"]+)(\")", re.MULTILINE)
_DUNDER = re.compile(r"(^__version__(?:\s*:\s*str)?\s*=\s*[\"'])([^\"']+)([\"'])", re.MULTILINE)
# README 页首的静态徽章 `…/badge/版本-X.Y.Z-<颜色>`：版本号夹在两个连字符之间。
_README_BADGE = re.compile(r"(img\.shields\.io/badge/版本-)([^-\s)]+)(-)")
_CARGO = re.compile(r"(^\[package\](?:[^\[]*?)^version\s*=\s*\")([^\"]+)(\")", re.MULTILINE | re.DOTALL)
# 第 4 组是本地包的目录：生成出来的包（smithy-generated 下的）版本号是生成器写的，不是副本。
_UV_LOCAL = re.compile(
    r"(^\[\[package\]\]\nname = \"[^\"\n]+\"\nversion = \")([^\"\n]+)(\"\nsource = \{ (?:editable|virtual) = \"([^\"\n]+)\")",
    re.MULTILINE,
)
_NPM_LOCK_HEAD = re.compile(r"(\A\{\n  \"name\": \"[^\"\n]+\",\n  \"version\": \")([^\"\n]+)(\")")
_NPM_LOCK_SELF = re.compile(r"(\"packages\": \{\n    \"\": \{\n      \"name\": \"[^\"\n]+\",\n      \"version\": \")([^\"\n]+)(\")")


class VersionError(Exception):
    """VERSION 不在，或者内容不是一个版本号。"""


def read_version(root: Path = ROOT) -> str:
    """VERSION 的内容；不在或格式不对时抛 VersionError。"""
    path = root / VERSION_NAME
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError as error:
        raise VersionError(f"读不了 {path}：{error}") from error
    if not VERSION_RE.fullmatch(raw):
        raise VersionError(f"{path} 要写成 X.Y.Z（不带 v、不带后缀，主版本号至少是 1），现在是 {raw!r}")
    return raw


def pattern_for(path: Path) -> re.Pattern[str] | None:
    """这种清单的版本号模式；不认识的文件名返回 None。"""
    return {
        "pyproject.toml": _PYPROJECT,
        "package.json": _PACKAGE_JSON,
        "__init__.py": _DUNDER,
        "Cargo.toml": _CARGO,
        "README.md": _README_BADGE,
    }.get(path.name)


def declared_version(path: Path) -> str | None:
    """这份清单声明的版本号；没有声明返回 None。"""
    pattern = pattern_for(path)
    if pattern is None:
        return None
    match = pattern.search(path.read_text(encoding="utf-8"))
    return match.group(2) if match else None


def write_declared_version(path: Path, version: str) -> None:
    """把这份清单声明的版本号换成 version，其余字节不变。"""
    pattern = pattern_for(path)
    if pattern is None:
        return
    text = path.read_text(encoding="utf-8")
    path.write_text(pattern.sub(rf"\g<1>{version}\g<3>", text, count=1), encoding="utf-8")


def product_manifests(root: Path = ROOT) -> list[Path]:
    """声明了版本号的产品清单，按路径排序。没有 __version__ 的 __init__.py 不是清单，不会被加上这个属性。"""
    found: set[Path] = set()
    for pattern in PRODUCT_MANIFEST_GLOBS:
        for path in root.glob(pattern):
            if path.is_file() and EXCLUDED_PARTS.isdisjoint(path.relative_to(root).parts):
                found.add(path)
    return sorted(path for path in found if declared_version(path) is not None)


def missing_kinds(manifests: list[Path]) -> list[str]:
    """一个都没匹配到的清单种类：说明模式坏了或目录变了，副本会无声地变少。"""
    names = {path.name for path in manifests}
    return [kind for kind in ("pyproject.toml", "package.json", "__init__.py", "README.md") if kind not in names]


def _lock_patterns(rel: str) -> tuple[re.Pattern[str], ...]:
    return (_UV_LOCAL,) if rel in UV_LOCKS else (_NPM_LOCK_HEAD, _NPM_LOCK_SELF)


def _is_copy(match: re.Match[str]) -> bool:
    """这个锁文件条目是不是 VERSION 的副本：uv 的本地包里，生成目录下的不是。"""
    if match.re is not _UV_LOCAL:
        return True
    return EXCLUDED_PARTS.isdisjoint(Path(match.group(4)).parts)


def lock_versions(root: Path, rel: str) -> list[str]:
    """这份锁文件里本地包条目的版本号（uv：每个本地包一个；npm：两处）。"""
    text = (root / rel).read_text(encoding="utf-8")
    return [match.group(2) for pattern in _lock_patterns(rel) for match in pattern.finditer(text) if _is_copy(match)]


def write_lock_versions(root: Path, rel: str, version: str) -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    for pattern in _lock_patterns(rel):
        text = pattern.sub(lambda m: m.group(1) + version + m.group(3) if _is_copy(m) else m.group(0), text)
    path.write_text(text, encoding="utf-8")


def tracked(root: Path) -> list[str] | None:
    """git 跟踪的文件；这里不是 git 检出时返回 None。"""
    out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True)
    if out.returncode != 0:
        return None
    return [name for name in out.stdout.decode("utf-8", "surrogateescape").split("\0") if name]


def problems(root: Path = ROOT) -> list[str]:
    """"只有一个来源"不成立的地方，一条一行；空表示成立。"""
    try:
        version = read_version(root)
    except VersionError as error:
        return [str(error)]
    found: list[str] = []

    manifests = product_manifests(root)
    for kind in missing_kinds(manifests):
        if kind == "README.md":
            found.append("根目录的 README.md 里没有找到版本徽章（img.shields.io/badge/版本-X.Y.Z-…）：它是 VERSION 的副本，改了写法要跟着改 _README_BADGE")
        else:
            found.append(f"没有找到任何 {kind} 形式的产品清单：对照目录核对 PRODUCT_MANIFEST_GLOBS")
    for path in manifests:
        declared = declared_version(path)
        if declared != version:
            found.append(f"{path.relative_to(root)} 写的是 {declared}，VERSION 是 {version}（跑 tools/release/version.py sync）")

    for rel in (*UV_LOCKS, *NPM_LOCKS):
        if not (root / rel).is_file():
            found.append(f"锁文件 {rel} 不在：对照目录核对 UV_LOCKS、NPM_LOCKS")
            continue
        entries = lock_versions(root, rel)
        if not entries:
            found.append(f"锁文件 {rel} 里没有找到本地包的条目：模式对不上了")
        for entry in sorted(set(entries) - {version}):
            found.append(f"{rel} 里本地包的版本是 {entry}，VERSION 是 {version}（跑 tools/release/version.py sync）")

    names = tracked(root)
    if names is None:
        found.append(f"{root} 不是 git 检出，没法核对有没有第二个版本来源")
        return found
    product = {str(path.relative_to(root)) for path in manifests}
    for name in names:
        base = name.rsplit("/", 1)[-1]
        if base == VERSION_NAME and name != VERSION_NAME:
            found.append(f"{name}：版本号只有仓库根目录的 VERSION 一个来源，这个文件要删掉")
        if base not in ("pyproject.toml", "package.json", "Cargo.toml") or name in product:
            continue
        path = root / name
        if not path.is_file():
            continue
        declared = declared_version(path)
        if declared is not None and name not in NOT_THE_PRODUCT_VERSION:
            found.append(
                f"{name} 声明了版本号 {declared}，但既不是 VERSION 的副本，也没有列在 NOT_THE_PRODUCT_VERSION 里："
                "它是产品的一部分就加进 PRODUCT_MANIFEST_GLOBS，不是就写明它的版本号是什么的版本"
            )
    for name in sorted(set(NOT_THE_PRODUCT_VERSION) - set(names)):
        found.append(f"NOT_THE_PRODUCT_VERSION 里的 {name} 已经不在仓库里，把这一条删掉")
    return found


def sync(root: Path = ROOT) -> list[str]:
    """把 VERSION 写进每个副本；返回改了的文件（相对路径）。"""
    version = read_version(root)
    changed: list[str] = []
    for path in product_manifests(root):
        if declared_version(path) != version:
            write_declared_version(path, version)
            changed.append(str(path.relative_to(root)))
    for rel in (*UV_LOCKS, *NPM_LOCKS):
        if (root / rel).is_file() and set(lock_versions(root, rel)) - {version}:
            write_lock_versions(root, rel, version)
            changed.append(rel)
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=("show", "check", "sync"))
    parser.add_argument("--root", type=Path, default=ROOT, help="仓库的检出目录（默认是这份脚本所在的检出）")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    try:
        version = read_version(root)
    except VersionError as error:
        print(f"version: {error}", file=sys.stderr)
        return 1
    if args.command == "show":
        print(version)
        return 0
    if args.command == "sync":
        changed = sync(root)
        for rel in changed:
            print(f"  {rel} -> {version}")
        print(f"version: {version}，改了 {len(changed)} 个文件")
    found = problems(root)
    if found:
        print(f"version: VERSION 是 {version}，有 {len(found)} 处不一致：", file=sys.stderr)
        for line in found:
            print(f"  {line}", file=sys.stderr)
        return 1
    if args.command == "check":
        copies = len(product_manifests(root)) + len(UV_LOCKS) + len(NPM_LOCKS)
        print(f"version: {version}，{copies} 个副本一致，没有第二个来源")
    return 0


if __name__ == "__main__":
    sys.exit(main())
