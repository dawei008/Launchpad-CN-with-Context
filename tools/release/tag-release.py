#!/usr/bin/env python3
"""发布时钉住版本：给通过了整套门禁的 main 打发布标签 v<VERSION>。

    tools/release/tag-release.py              # 演练（默认）：核对，打印要打的标签和要钉的提交，什么都不动
    tools/release/tag-release.py --execute    # 核对通过后在本地打附注标签；不推送
    tools/release/tag-release.py --json       # 把"钉住的版本"打成 JSON（演练和执行都可以加）
    tools/release/tag-release.py --hotfix-of v1.0.8   # 热修：从接在 v1.0.8 上的热修分支打（见下）

只有下面每一条都成立才打：
  1. 当前检出在 main 分支上（热修是唯一的例外，见下）。
  2. 工作树干净：没有改动，也没有未跟踪的文件。
  3. 版本号只有一个来源，各个副本一致（tools/release/version.py check）。
  4. 门禁汇总（make verify 写的 summary.json）是这个提交的、整套都跑了、每一段都通过，
     并且那次是在干净的工作树上跑的。
  5. 标签 v<VERSION> 还不存在。标签不移动：已经指向这个提交就是"已经打过"，什么都不做；
     指向别的提交就拒绝，发新版本先改 VERSION。

热修（--hotfix-of <上一个发布标签>）：main 已经往前走了、而已发布的版本要单独修一处时，修复提交在一个
从上一个发布标签开出的分支上，不在 main 上。这时第 1 条换成下面几条，其余各条不变；不带这个参数时
只认 main。
  - 当前检出在一个分支上，并且不是 main（main 上的发布不带这个参数）。
  - <上一个发布标签> 是这个脚本打出来的那种标签：v 加 X.Y.Z 的附注标签，它指的提交里 VERSION 就是这个号。
  - HEAD 是它的后代，并且它是 HEAD 的历史里最新的发布标签（热修接在最近一次发布上，不接在更早的上）。
  - VERSION 比它大。

一个标签同时确定两个产品。它怎么对上两边的部署：
  - COA：部署脚本只从 SCL_EXPECT_COMMIT 指的那个提交、干净的检出部署。把标签指向的完整提交号
    填进去（下面打印的那一行）；标签和分支会移动，提交号不会。
  - Launchpad：主机用 scripts/host-update.sh --ref <标签> 挪到这个标签指的提交。
  - 构建主机：platform/buildhost/buildhost.py send-bundle --ref <标签> --commit <提交>，
    它核对标签此刻确实指向这个提交。
  - 部署变量文件（integration/deploy）：LPCOA_RELEASE_TAG 填标签，SCL_EXPECT_COMMIT 填提交号。

这个脚本从不推送标签，也不访问网络。标签推不推、什么时候推，由仓库的维护者定。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MAIN = "main"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(str(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


version_tool = _load("lpcoa_release_version", HERE / "version.py")
gates = _load("lpcoa_gates", ROOT / "tools" / "check" / "gates.py")


def git(repo: Path, *args: str) -> str | None:
    """git 的输出（去掉首尾空白）；命令失败返回 None。"""
    out = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return out.stdout.strip() if out.returncode == 0 else None


def summary_problems(summary: object, head: str) -> list[str]:
    """这份门禁汇总不能作为"这个提交通过了整套门禁"的依据的理由；空表示可以。"""
    if not isinstance(summary, dict):
        return ["门禁汇总不是一个 JSON 对象"]
    found: list[str] = []
    if summary.get("schema") != gates.SCHEMA:
        found.append(f"门禁汇总的格式版本是 {summary.get('schema')!r}，这个脚本认的是 {gates.SCHEMA}：重新跑 make verify")
    if summary.get("commit") != head:
        found.append(f"门禁汇总是提交 {str(summary.get('commit'))[:12]} 的，现在的提交是 {head[:12]}：在这个提交上重新跑 make verify")
    if summary.get("dirty") is not False:
        found.append("门禁是在有改动的工作树上跑的，跑的不是这个提交本身：在干净的工作树上重新跑 make verify")
    rows = summary.get("sections")
    statuses = {str(row.get("id")): str(row.get("status")) for row in rows if isinstance(row, dict)} if isinstance(rows, list) else {}
    wanted = [section.id for section in gates.sections()]
    not_passed = [f"{name}（{statuses.get(name, '没有这一段')}）" for name in wanted if statuses.get(name) != "passed"]
    if not_passed:
        found.append("这些段没有通过或没有跑：" + "、".join(not_passed) + "。发布要整套通过：make verify")
    elif summary.get("result") != "passed" or summary.get("complete") is not True:
        found.append("门禁汇总自己记的结论不是整套通过（result / complete），与各段的结果对不上：重新跑 make verify")
    return found


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _release_tag_version(tag: str) -> str | None:
    """发布标签名里的版本号（v 加 X.Y.Z）；不是这个写法返回 None。"""
    version = tag[1:] if tag.startswith("v") else ""
    return version if version_tool.VERSION_RE.fullmatch(version) else None


def hotfix_base(repo: Path, head: str, branch: str | None, version: str | None, base_tag: str) -> tuple[dict[str, object] | None, list[str]]:
    """热修的那条窄路：HEAD 能不能当作"接在发布标签 base_tag 上的热修"来打标签。

    返回（这次热修的事实，不能的理由）。只读：只问 git，不改任何东西。
    """
    problems: list[str] = []
    if branch is None:
        problems.append("当前是游离的 HEAD：热修标签从热修分支上打，先检出那个分支")
    elif branch == MAIN:
        problems.append(f"当前在 {MAIN} 上：{MAIN} 上的发布不带 --hotfix-of")

    base_version = _release_tag_version(base_tag)
    if base_version is None:
        return None, [*problems, f"--hotfix-of 给的 {base_tag!r} 不是发布标签的写法（v 加 X.Y.Z，例如 v1.0.8）"]
    base = git(repo, "rev-parse", "--verify", "-q", f"refs/tags/{base_tag}^{{commit}}")
    if base is None:
        return None, [*problems, f"这份检出里没有标签 {base_tag}：先把它取回来（git fetch origin tag {base_tag}）"]
    if git(repo, "cat-file", "-t", f"refs/tags/{base_tag}") != "tag":
        problems.append(f"{base_tag} 不是附注标签：发布标签都是这个脚本打的附注标签，它不是")
    recorded = git(repo, "show", f"{base}:{version_tool.VERSION_NAME}")
    if recorded != base_version:
        problems.append(f"{base_tag} 指的提交里 VERSION 是 {recorded or '读不到'}，不是 {base_version}：它不是那个版本的发布标签")

    if base == head or git(repo, "merge-base", "--is-ancestor", base, head) is None:
        problems.append(f"HEAD（{head[:12]}）不是 {base_tag}（{base[:12]}）的后代：热修分支要从 {base_tag} 开出来，上面有修复的提交")
    else:
        merged = git(repo, "tag", "--list", "v*", "--merged", head) or ""
        releases = [name for name in merged.split() if _release_tag_version(name) and
                    git(repo, "rev-parse", "--verify", "-q", f"refs/tags/{name}^{{commit}}") != head]
        newer = [name for name in releases if _version_key(name[1:]) > _version_key(base_version)]
        if newer:
            latest = max(newer, key=lambda name: _version_key(name[1:]))
            problems.append(f"HEAD 的历史里还有更新的发布标签 {latest}：热修接在最近一次发布上，--hotfix-of 应当是它，不是 {base_tag}")
    if version and _version_key(version) <= _version_key(base_version):
        problems.append(f"VERSION 是 {version}，不比 {base_tag} 大：热修也是一个新版本，先改 VERSION（再跑 make version-sync）")

    count = git(repo, "rev-list", "--count", f"{base}..{head}")
    files = git(repo, "diff", "--name-only", base, head)
    facts: dict[str, object] = {
        "of": base_tag, "of_commit": base, "branch": branch,
        "commits": int(count) if count and count.isdigit() else None,
        "files": len(files.splitlines()) if files is not None else None,
    }
    return facts, problems


def inspect(repo: Path, summary_path: Path, hotfix_of: str | None = None) -> tuple[dict[str, object], list[str]]:
    """核对。返回（钉住的版本，不能打标签的理由）；理由为空才可以打。

    hotfix_of 不给时只认 main；给了（上一个发布标签）走热修的那条窄路（hotfix_base）。
    """
    problems: list[str] = []
    head = git(repo, "rev-parse", "HEAD")
    if head is None:
        return {}, [f"{repo} 不是 git 检出，或者还没有提交"]

    branch = git(repo, "symbolic-ref", "--short", "-q", "HEAD")
    if hotfix_of is None and branch != MAIN:
        problems.append(f"当前在 {branch or '游离的 HEAD'} 上，发布标签只在 {MAIN} 上打"
                        "（接在上一个发布标签上的热修分支：加 --hotfix-of <那个标签>）")
    status = git(repo, "status", "--porcelain")
    if status is None or status:
        lines = (status or "").splitlines()
        problems.append(f"工作树不干净（{len(lines)} 处改动或未跟踪的文件，例如 {lines[0].strip() if lines else '?'}）")

    version = None
    try:
        version = version_tool.read_version(repo)
    except version_tool.VersionError as error:
        problems.append(str(error))
    else:
        drift = version_tool.problems(repo)
        if drift:
            problems.append(f"版本号有 {len(drift)} 处不一致（tools/release/version.py check），第一处：{drift[0]}")
    tag = f"v{version}" if version else None

    hotfix: dict[str, object] | None = None
    if hotfix_of is not None:
        hotfix, found = hotfix_base(repo, head, branch, version, hotfix_of)
        problems.extend(found)

    already = False
    if tag:
        if git(repo, "check-ref-format", f"refs/tags/{tag}") is None:
            problems.append(f"{tag} 不是合法的标签名")
        at = git(repo, "rev-parse", "--verify", "-q", f"refs/tags/{tag}^{{commit}}")
        if at == head:
            already = True
        elif at:
            problems.append(f"标签 {tag} 已经存在，指向另一个提交 {at[:12]}。标签不移动：发新版本先改 VERSION（再跑 make version-sync）")

    summary: object = None
    try:
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
    except OSError as error:
        problems.append(f"读不了门禁汇总 {summary_path}（{error.strerror or error}）：先在这个提交上跑 make verify")
    except ValueError:
        problems.append(f"门禁汇总 {summary_path} 不是合法的 JSON：重新跑 make verify")
    else:
        problems.extend(summary_problems(summary, head))

    pin = {
        "version": version,
        "tag": tag,
        "commit": head,
        "tree": git(repo, "rev-parse", "HEAD^{tree}"),
        "trees": {name: git(repo, "rev-parse", f"HEAD:{name}") for name in ("coa", "launchpad", "platform", "integration")},
        "gates": {"summary": str(summary_path),
                  "finished_utc": summary.get("finished_utc") if isinstance(summary, dict) else None},
        "already_tagged": already,
        # 热修才有：接在哪个发布标签上、从哪个分支打、比它多几个提交、动了几个文件。
        "hotfix": hotfix,
        # 两边部署各自要的那一项，名字就是部署变量文件里的名字。
        "variables": {"LPCOA_RELEASE_TAG": tag, "SCL_EXPECT_COMMIT": head},
    }
    return pin, problems


def tag_message(pin: dict[str, object]) -> str:
    trees = pin["trees"]
    assert isinstance(trees, dict)
    lines = [f"launchpad-coa-cn {pin['version']}", "", f"commit {pin['commit']}"]
    lines += [f"tree {name} {value}" for name, value in trees.items()]
    hotfix = pin.get("hotfix")
    if isinstance(hotfix, dict):
        lines.append(f"hotfix of {hotfix['of']} ({hotfix['of_commit']}), branch {hotfix['branch']}")
    gate = pin["gates"]
    assert isinstance(gate, dict)
    lines.append(f"gates passed, whole set, finished {gate.get('finished_utc')}")
    return "\n".join(lines) + "\n"


def render(pin: dict[str, object]) -> str:
    trees = pin["trees"]
    gate = pin["gates"]
    assert isinstance(trees, dict) and isinstance(gate, dict)
    tag, commit = pin["tag"], pin["commit"]
    hotfix = pin.get("hotfix")
    hotfix_lines = [
        f"  热修       接在 {hotfix['of']}（{str(hotfix['of_commit'])[:12]}）上，分支 {hotfix['branch']}："
        f"多 {hotfix['commits']} 个提交，动了 {hotfix['files']} 个文件",
    ] if isinstance(hotfix, dict) else []
    return "\n".join([
        f"  版本       {pin['version']}",
        f"  标签       {tag}  →  {commit}",
        *hotfix_lines,
        "  树         " + "  ".join(f"{name} {str(value)[:12]}" for name, value in trees.items()),
        f"  门禁汇总   {gate['summary']}（完成于 {gate['finished_utc']}）",
        "",
        "钉住这个版本（填进部署变量文件，integration/deploy/env.example.env 的那两项）：",
        f"  LPCOA_RELEASE_TAG='{tag}'",
        f"  SCL_EXPECT_COMMIT='{commit}'",
        "各处怎么用：",
        f"  COA 部署       SCL_EXPECT_COMMIT={commit}（coa/scripts/deploy.sh 只从这个提交的干净检出部署）",
        f"  构建主机       platform/buildhost/buildhost.py send-bundle … --ref {tag} --commit {commit}",
        f"  Launchpad 主机 scripts/host-update.sh --ref {tag}",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--execute", action="store_true", help="真的打标签（默认只演练）")
    parser.add_argument("--summary", type=Path, help="门禁汇总（默认 $GATES_OUT/summary.json，再默认 <仓库>/.gates/summary.json）")
    parser.add_argument("--json", action="store_true", help="把钉住的版本打成 JSON")
    parser.add_argument("--hotfix-of", metavar="TAG",
                        help="热修：当前分支接在发布标签 TAG 上（HEAD 是它的后代、VERSION 比它大）；不给时只认 main")
    parser.add_argument("--repo", type=Path, default=ROOT, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    summary_path = args.summary or Path(os.environ.get("GATES_OUT") or repo / ".gates") / "summary.json"

    pin, problems = inspect(repo, summary_path.resolve(), args.hotfix_of)
    if problems:
        print(f"tag-release: 不能打发布标签，{len(problems)} 条没有满足：", file=sys.stderr)
        for line in problems:
            print(f"  - {line}", file=sys.stderr)
        print("tag-release: 什么都没有改。", file=sys.stderr)
        return 1

    tag, commit = str(pin["tag"]), str(pin["commit"])
    created = False
    if args.execute and not pin["already_tagged"]:
        made = subprocess.run(["git", "-C", str(repo), "tag", "-a", tag, "-m", tag_message(pin), commit],
                              capture_output=True, text=True)
        if made.returncode != 0 or git(repo, "rev-parse", "--verify", "-q", f"refs/tags/{tag}^{{commit}}") != commit:
            print(f"tag-release: git tag 失败：{made.stderr.strip()}", file=sys.stderr)
            return 1
        created = True
    pin["created"] = created

    if args.json:
        print(json.dumps(pin, ensure_ascii=False, indent=2))
    else:
        if pin["already_tagged"]:
            print(f"tag-release: 标签 {tag} 已经在这个提交上，没有再打。")
        elif created:
            print(f"tag-release: 已在本地打了附注标签 {tag}。没有推送。")
        else:
            print("tag-release: 演练。每一条都满足，没有打标签；加 --execute 才打。")
        print(render(pin))
    return 0


if __name__ == "__main__":
    sys.exit(main())
