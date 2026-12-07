"""发布标签（tools/release/tag-release.py）：只在干净的 main 上、门禁汇总为整套通过时才打；默认演练；从不推送。

唯一的例外是热修（--hotfix-of）：从接在上一个发布标签上的分支打，文件的最后一节。

在临时目录里的一次性仓库上跑（conftest.py 的 repo 夹具），不碰这份检出的标签，不访问网络。
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import subprocess
import sys

import pytest
from conftest import REPO, SCRATCH_VERSION, V, _git, load

TOOL = REPO / "tools" / "release" / "tag-release.py"
G = load("gates_for_tag_tests", "tools/check/gates.py")
TAG = f"v{SCRATCH_VERSION}"


def git_out(repo: pathlib.Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


def head(repo: pathlib.Path) -> str:
    return git_out(repo, "rev-parse", "HEAD")


def tags(repo: pathlib.Path) -> list[str]:
    return git_out(repo, "tag", "--list").split()


def passing_summary(repo: pathlib.Path, **changes: object) -> dict[str, object]:
    """一份"这个提交整套通过"的汇总，形状与 gates.py 写的相同。"""
    order = [section.id for section in G.sections()]
    summary: dict[str, object] = {
        "schema": G.SCHEMA, "result": "passed", "complete": True, "version": SCRATCH_VERSION,
        "commit": head(repo), "dirty": False, "dirty_after": False, "finished_utc": "2026-11-30T12:00:00Z",
        "selected": order, "sections": [{"id": name, "status": "passed", "rc": 0} for name in order],
    }
    summary.update(changes)
    return summary


def write_summary(path: pathlib.Path, summary: object) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(summary), encoding="utf-8")
    return path


@pytest.fixture
def summary(repo: pathlib.Path, tmp_path: pathlib.Path) -> pathlib.Path:
    return write_summary(tmp_path / "out" / "summary.json", passing_summary(repo))


def tag_release(repo: pathlib.Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    environment = {key: value for key, value in os.environ.items() if key != "GATES_OUT"}
    environment.update(GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid", **(env or {}))
    return subprocess.run([sys.executable, str(TOOL), "--repo", str(repo), *args],
                          capture_output=True, text=True, env=environment)


# ---- 默认是演练 ----


def test_the_default_is_a_rehearsal_that_changes_nothing(repo, summary):
    out = tag_release(repo, "--summary", str(summary))
    assert out.returncode == 0, out.stderr
    assert "演练" in out.stdout and tags(repo) == []
    assert f"LPCOA_RELEASE_TAG='{TAG}'" in out.stdout
    assert f"SCL_EXPECT_COMMIT='{head(repo)}'" in out.stdout
    assert f"host-update.sh --ref {TAG}" in out.stdout
    assert f"--ref {TAG} --commit {head(repo)}" in out.stdout


def test_execute_makes_an_annotated_tag_on_this_commit_and_pushes_nothing(repo, summary, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "origin", "main")

    out = tag_release(repo, "--summary", str(summary), "--execute")
    assert out.returncode == 0, out.stderr
    assert "没有推送" in out.stdout and tags(repo) == [TAG]
    assert git_out(repo, "cat-file", "-t", TAG) == "tag", "附注标签，不是轻量标签"
    assert git_out(repo, "rev-parse", f"{TAG}^{{commit}}") == head(repo)      # 两边部署都是这样取提交的
    message = git_out(repo, "tag", "-l", "--format=%(contents)", TAG)
    assert SCRATCH_VERSION in message and head(repo) in message and "tree coa " in message
    assert git_out(remote, "tag", "--list") == "", "远程上不应当出现这个标签"


def test_tagging_twice_is_a_no_op(repo, summary):
    assert tag_release(repo, "--summary", str(summary), "--execute").returncode == 0
    before = git_out(repo, "rev-parse", TAG)
    again = tag_release(repo, "--summary", str(summary), "--execute")
    assert again.returncode == 0 and "已经在这个提交上" in again.stdout
    assert git_out(repo, "rev-parse", TAG) == before and tags(repo) == [TAG]


def test_json_carries_what_each_deployment_pins(repo, summary):
    out = tag_release(repo, "--summary", str(summary), "--json")
    pin = json.loads(out.stdout)
    assert pin["variables"] == {"LPCOA_RELEASE_TAG": TAG, "SCL_EXPECT_COMMIT": head(repo)}
    assert pin["version"] == SCRATCH_VERSION and pin["created"] is False and pin["already_tagged"] is False
    assert re.fullmatch(r"[0-9a-f]{40}", pin["commit"])                        # 预检要的是 40 位的提交号
    assert set(pin["trees"]) == {"coa", "launchpad", "platform", "integration"}
    assert pin["trees"]["coa"] == git_out(repo, "rev-parse", "HEAD:coa")


def test_the_summary_is_found_where_make_verify_writes_it(repo):
    write_summary(repo / ".gates" / "summary.json", passing_summary(repo))    # .gates/ 被忽略，工作树仍然干净
    assert tag_release(repo).returncode == 0
    elsewhere = repo.parent / "elsewhere"
    write_summary(elsewhere / "summary.json", passing_summary(repo, commit="0" * 40))
    refused = tag_release(repo, env={"GATES_OUT": str(elsewhere)})
    assert refused.returncode == 1 and "门禁汇总是提交 000000000000 的" in refused.stderr


# ---- 每一条不满足都拒绝，而且什么都不改 ----


def refused(repo: pathlib.Path, summary: pathlib.Path, fragment: str) -> None:
    for extra in ((), ("--execute",)):
        out = tag_release(repo, "--summary", str(summary), *extra)
        assert out.returncode == 1, out.stdout
        assert fragment in out.stderr, out.stderr
        assert "什么都没有改" in out.stderr and tags(repo) == []


def test_not_on_main(repo, summary):
    _git(repo, "checkout", "-q", "-b", "feature")
    refused(repo, summary, "发布标签只在 main 上打")


def test_a_detached_head_is_not_main(repo, summary):
    _git(repo, "checkout", "-q", "--detach")
    refused(repo, summary, "游离的 HEAD")


def test_a_modified_file(repo, summary):
    (repo / "coa" / "package.json").write_text('{\n  "name": "coa",\n  "version": "1.4.2",\n  "x": 1\n}\n', encoding="utf-8")
    refused(repo, summary, "工作树不干净")


def test_an_untracked_file(repo, summary):
    (repo / "stray.txt").write_text("x\n", encoding="utf-8")
    refused(repo, summary, "工作树不干净")


def test_no_summary(repo, tmp_path):
    refused(repo, tmp_path / "nowhere" / "summary.json", "读不了门禁汇总")


def test_a_summary_that_is_not_json(repo, tmp_path):
    path = tmp_path / "out" / "summary.json"
    path.parent.mkdir()
    path.write_text("not json", encoding="utf-8")
    refused(repo, path, "不是合法的 JSON")


def test_a_summary_of_another_commit(repo, summary):
    (repo / "notes.md").write_text("later\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one more")
    refused(repo, summary, "在这个提交上重新跑 make verify")


@pytest.mark.parametrize("status", ["failed", "blocked", "not-run"])
def test_a_section_that_did_not_pass(repo, tmp_path, status):
    data = passing_summary(repo)
    data["sections"][-1] = {"id": "lp-verify", "status": status}               # type: ignore[index]
    refused(repo, write_summary(tmp_path / "out" / "summary.json", data), f"lp-verify（{status}）")


def test_a_section_missing_from_the_summary(repo, tmp_path):
    data = passing_summary(repo)
    data["sections"] = [row for row in data["sections"] if row["id"] != "coa-synth"]   # type: ignore[union-attr]
    refused(repo, write_summary(tmp_path / "out" / "summary.json", data), "coa-synth（没有这一段）")


def test_gates_that_ran_on_a_changed_tree(repo, tmp_path):
    refused(repo, write_summary(tmp_path / "out" / "summary.json", passing_summary(repo, dirty=True)), "有改动的工作树上跑的")


def test_a_summary_whose_own_verdict_disagrees(repo, tmp_path):
    refused(repo, write_summary(tmp_path / "out" / "summary.json", passing_summary(repo, complete=False)), "对不上")


def test_a_summary_of_another_format(repo, tmp_path):
    refused(repo, write_summary(tmp_path / "out" / "summary.json", passing_summary(repo, schema=0)), "格式版本")


def test_copies_of_the_version_that_drifted(repo, tmp_path):
    (repo / "VERSION").write_text("1.5.0\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "bump without sync")
    refused(repo, write_summary(tmp_path / "out" / "summary.json", passing_summary(repo)), "版本号有")


def test_the_tag_exists_on_another_commit(repo, tmp_path):
    _git(repo, "tag", TAG)
    (repo / "notes.md").write_text("later\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "after the release")
    path = write_summary(tmp_path / "out" / "summary.json", passing_summary(repo))
    for extra in ((), ("--execute",)):
        out = tag_release(repo, "--summary", str(path), *extra)
        assert out.returncode == 1 and "标签不移动" in out.stderr
    assert git_out(repo, "rev-parse", f"{TAG}^{{commit}}") != head(repo), "已有的标签没有被挪动"


def test_every_unmet_condition_is_listed_at_once(repo, tmp_path):
    _git(repo, "checkout", "-q", "-b", "feature")
    (repo / "stray.txt").write_text("x\n", encoding="utf-8")
    out = tag_release(repo, "--summary", str(tmp_path / "none.json"))
    assert out.returncode == 1 and "3 条没有满足" in out.stderr


# ---- 与真的门禁汇总对得上 ----


def test_a_summary_written_by_the_gate_runner_is_accepted(repo):
    """gates.summarize 写出来的"整套通过"，这边认；少一段或有一段失败，这边不认。"""
    tool = load("tag_release_for_tests", "tools/release/tag-release.py")
    order = [section.id for section in G.sections()]
    results = [{"id": name, "title": name, "status": "passed", "rc": 0, "seconds": 1.0} for name in order]
    state = {"commit": head(repo), "dirty": False}
    whole = G.summarize(state, order, results, queue=None, started="a", finished="b", dirty_after=False, pruned=[], version="1.4.2")
    assert whole["result"] == "passed" and whole["complete"] is True
    assert tool.summary_problems(json.loads(json.dumps(whole)), head(repo)) == []

    partial = G.summarize(state, order[:5], results[:5], queue=None, started="a", finished="b", dirty_after=False, pruned=[], version="1.4.2")
    assert partial["result"] == "passed" and partial["complete"] is False
    assert tool.summary_problems(json.loads(json.dumps(partial)), head(repo))

    results[3] = {**results[3], "status": "failed", "rc": 1}
    red = G.summarize(state, order, results, queue=None, started="a", finished="b", dirty_after=False, pruned=[], version="1.4.2")
    assert red["result"] == "failed"
    assert tool.summary_problems(json.loads(json.dumps(red)), head(repo))


def test_the_script_has_no_way_to_push():
    """脚本用到的 git 子命令是固定的一小组：除了 tag（列出、打一个附注标签）都只读，没有 push、fetch、checkout。"""
    source = TOOL.read_text(encoding="utf-8")
    commands = set(re.findall(r'git\(repo, "([a-z-]+)"', source)) | set(re.findall(r'"-C", str\(repo\), "([a-z-]+)"', source))
    assert commands == {"rev-parse", "symbolic-ref", "status", "check-ref-format", "tag",
                        # 热修的那条路：都是只读的
                        "cat-file", "show", "merge-base", "rev-list", "diff"}
    assert re.findall(r'"tag", "(-[a-z-]+)"', source) == ["--list", "-a"], "tag 只有两种用法：列出、打附注标签"


# ---- 热修：从接在上一个发布标签上的分支打（--hotfix-of） ----

HOTFIX_VERSION = "1.4.3"
HOTFIX_TAG = f"v{HOTFIX_VERSION}"
HOTFIX_BRANCH = "hotfix-1.4.2-one-fix"


def commit_file(repo: pathlib.Path, name: str, text: str, message: str) -> None:
    (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def set_version(repo: pathlib.Path, version: str) -> None:
    """改 VERSION 并写进每个副本，提交：发一个版本时版本工具做的事。"""
    (repo / "VERSION").write_text(version + "\n", encoding="utf-8")
    assert V.sync(repo)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", f"version {version}")


def released(repo: pathlib.Path, tmp_path: pathlib.Path) -> None:
    """main 上发了 1.4.2（这个脚本打的附注标签），之后 main 又往前走了一个提交。"""
    path = write_summary(tmp_path / "release" / "summary.json", passing_summary(repo))
    out = tag_release(repo, "--summary", str(path), "--execute")
    assert out.returncode == 0, out.stderr
    commit_file(repo, "next.md", "the next release, not in the hotfix\n", "main moves on")


def hotfix_branch(repo: pathlib.Path, tmp_path: pathlib.Path, *, version: str | None = HOTFIX_VERSION) -> pathlib.Path:
    """从 v1.4.2 开出热修分支：一个修复提交，再（默认）一个版本提交。返回这个头的整套通过的汇总。"""
    _git(repo, "checkout", "-q", "-b", HOTFIX_BRANCH, TAG)
    commit_file(repo, "fix.md", "the one fix\n", "the fix")
    if version is not None:
        set_version(repo, version)
    return write_summary(tmp_path / "hotfix" / "summary.json", passing_summary(repo))


def hotfix_refused(repo: pathlib.Path, summary: pathlib.Path, fragment: str, *, base: str = TAG, before: list[str] | None = None) -> None:
    kept = tags(repo) if before is None else before
    for extra in ((), ("--execute",)):
        out = tag_release(repo, "--summary", str(summary), "--hotfix-of", base, *extra)
        assert out.returncode == 1, out.stdout
        assert fragment in out.stderr, out.stderr
        assert "什么都没有改" in out.stderr and tags(repo) == kept


def test_a_hotfix_branch_is_rehearsed_and_then_tagged(repo, tmp_path):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    rehearsal = tag_release(repo, "--summary", str(path), "--hotfix-of", TAG)
    assert rehearsal.returncode == 0, rehearsal.stderr
    assert "演练" in rehearsal.stdout and f"接在 {TAG}" in rehearsal.stdout and HOTFIX_BRANCH in rehearsal.stdout
    assert "多 2 个提交" in rehearsal.stdout and tags(repo) == [TAG]

    out = tag_release(repo, "--summary", str(path), "--hotfix-of", TAG, "--execute", "--json")
    assert out.returncode == 0, out.stderr
    pin = json.loads(out.stdout)
    assert pin["tag"] == HOTFIX_TAG and pin["commit"] == head(repo) and pin["created"] is True
    assert pin["hotfix"]["of"] == TAG and pin["hotfix"]["branch"] == HOTFIX_BRANCH and pin["hotfix"]["commits"] == 2
    assert pin["hotfix"]["of_commit"] == git_out(repo, "rev-parse", f"{TAG}^{{commit}}")
    assert pin["variables"] == {"LPCOA_RELEASE_TAG": HOTFIX_TAG, "SCL_EXPECT_COMMIT": head(repo)}
    assert git_out(repo, "cat-file", "-t", HOTFIX_TAG) == "tag"
    assert git_out(repo, "rev-parse", f"{HOTFIX_TAG}^{{commit}}") == head(repo)
    message = git_out(repo, "tag", "-l", "--format=%(contents)", HOTFIX_TAG)
    assert f"hotfix of {TAG} ({pin['hotfix']['of_commit']}), branch {HOTFIX_BRANCH}" in message
    assert git_out(repo, "rev-parse", f"{TAG}^{{commit}}") != head(repo), "上一个标签没有被挪动"

    again = tag_release(repo, "--summary", str(path), "--hotfix-of", TAG, "--execute")
    assert again.returncode == 0 and "已经在这个提交上" in again.stdout


def test_a_hotfix_branch_without_the_option_is_still_refused(repo, tmp_path):
    """不带 --hotfix-of 时什么都没变：只认 main。"""
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    for extra in ((), ("--execute",)):
        out = tag_release(repo, "--summary", str(path), *extra)
        assert out.returncode == 1 and "发布标签只在 main 上打" in out.stderr and "--hotfix-of" in out.stderr
    assert tags(repo) == [TAG]


def test_main_is_not_tagged_through_the_hotfix_path(repo, tmp_path):
    released(repo, tmp_path)
    set_version(repo, HOTFIX_VERSION)
    path = write_summary(tmp_path / "hotfix" / "summary.json", passing_summary(repo))
    hotfix_refused(repo, path, "main 上的发布不带 --hotfix-of")


def test_a_detached_head_is_not_a_hotfix_branch(repo, tmp_path):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    _git(repo, "checkout", "-q", "--detach")
    hotfix_refused(repo, path, "游离的 HEAD")


def test_the_hotfix_must_descend_from_the_named_release(repo, tmp_path):
    """分支开在发布之前的提交上：上面再有提交，也不是那个发布的热修。"""
    before = head(repo)
    commit_file(repo, "later.md", "released with 1.4.2\n", "what 1.4.2 also has")
    released(repo, tmp_path)
    _git(repo, "checkout", "-q", "-b", HOTFIX_BRANCH, before)
    commit_file(repo, "fix.md", "the one fix\n", "the fix")
    set_version(repo, HOTFIX_VERSION)
    path = write_summary(tmp_path / "hotfix" / "summary.json", passing_summary(repo))
    hotfix_refused(repo, path, f"不是 {TAG}")


def test_the_release_commit_itself_is_not_a_hotfix(repo, tmp_path):
    released(repo, tmp_path)
    _git(repo, "checkout", "-q", "-b", HOTFIX_BRANCH, TAG)
    path = write_summary(tmp_path / "hotfix" / "summary.json", passing_summary(repo))
    hotfix_refused(repo, path, "的后代")


def test_a_hotfix_needs_a_version_of_its_own(repo, tmp_path):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path, version=None)
    hotfix_refused(repo, path, f"不比 {TAG} 大")


def test_a_hotfix_version_below_the_release_is_refused(repo, tmp_path):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path, version="1.4.1")
    hotfix_refused(repo, path, f"VERSION 是 1.4.1，不比 {TAG} 大")


@pytest.mark.parametrize("base", ["main", "1.4.2", "v1.4", "v1.4.2-rc1", "v1.4.2.1", ""])
def test_the_named_release_must_be_written_as_a_release_tag(repo, tmp_path, base):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    hotfix_refused(repo, path, "不是发布标签的写法（v 加 X.Y.Z，例如 v1.0.8）", base=base)


def test_the_named_release_must_exist(repo, tmp_path):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    hotfix_refused(repo, path, "没有标签 v1.4.0", base="v1.4.0")


def test_a_lightweight_tag_is_not_a_release(repo, tmp_path):
    """发布标签是这个脚本打的附注标签；随手打的轻量标签不算。"""
    _git(repo, "tag", TAG)
    commit_file(repo, "next.md", "main moves on\n", "main moves on")
    path = hotfix_branch(repo, tmp_path)
    hotfix_refused(repo, path, "不是附注标签")


def test_a_tag_whose_commit_says_another_version_is_not_that_release(repo, tmp_path):
    _git(repo, "tag", "-a", "v1.4.0", "-m", "not what this commit is")
    _git(repo, "checkout", "-q", "-b", HOTFIX_BRANCH)
    commit_file(repo, "fix.md", "the one fix\n", "the fix")
    set_version(repo, HOTFIX_VERSION)
    path = write_summary(tmp_path / "hotfix" / "summary.json", passing_summary(repo))
    hotfix_refused(repo, path, "指的提交里 VERSION 是 1.4.2，不是 1.4.0", base="v1.4.0")


def test_a_hotfix_goes_on_the_latest_release_in_its_history(repo, tmp_path):
    """历史里有 1.4.2 和更早的 1.4.1：说自己是 1.4.1 的热修不行。"""
    _git(repo, "checkout", "-q", "--detach")
    _git(repo, "branch", "-q", "-D", "main")
    _git(repo, "checkout", "-q", "--orphan", "main")
    set_version(repo, "1.4.1")
    older = write_summary(tmp_path / "older" / "summary.json", passing_summary(repo))
    assert tag_release(repo, "--summary", str(older), "--execute").returncode == 0
    set_version(repo, SCRATCH_VERSION)
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    hotfix_refused(repo, path, f"更新的发布标签 {TAG}", base="v1.4.1")
    assert tag_release(repo, "--summary", str(path), "--hotfix-of", TAG).returncode == 0


@pytest.mark.parametrize("spoil", ["dirty", "summary-of-another-commit", "failed-section", "no-summary", "drift"])
def test_the_other_conditions_hold_for_a_hotfix_too(repo, tmp_path, spoil):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    fragment = {"dirty": "工作树不干净", "summary-of-another-commit": "门禁汇总是提交", "failed-section": "没有通过或没有跑",
                "no-summary": "读不了门禁汇总", "drift": "不一致"}[spoil]
    if spoil == "dirty":
        (repo / "stray.txt").write_text("x\n", encoding="utf-8")
    elif spoil == "summary-of-another-commit":
        write_summary(path, passing_summary(repo, commit=git_out(repo, "rev-parse", "HEAD~1")))
    elif spoil == "failed-section":
        rows = [{"id": name, "status": "failed" if name == "lp-verify" else "passed"} for name in [s.id for s in G.sections()]]
        write_summary(path, passing_summary(repo, sections=rows, result="failed"))
    elif spoil == "no-summary":
        path = tmp_path / "none.json"
    else:
        (repo / "launchpad/backend/pyproject.toml").write_text('[project]\nname = "launchpad-backend"\nversion = "1.4.2"\n', encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "a copy left behind")
        write_summary(path, passing_summary(repo))
    hotfix_refused(repo, path, fragment)


def test_the_hotfix_tag_that_exists_elsewhere_is_not_moved(repo, tmp_path):
    released(repo, tmp_path)
    path = hotfix_branch(repo, tmp_path)
    _git(repo, "tag", HOTFIX_TAG, TAG)
    hotfix_refused(repo, path, "标签不移动")
    assert git_out(repo, "rev-parse", f"{HOTFIX_TAG}^{{commit}}") == git_out(repo, "rev-parse", f"{TAG}^{{commit}}")
