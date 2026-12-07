"""提交钩子（tools/check/hooks/pre-commit）、它的安装脚本，和扫描的 --staged 形式。

都在临时目录里的一次性 git 仓库上跑：不碰这份检出的配置和钩子目录，不访问网络。
会命中的值是在测试里拼出来的，不以完整的形式出现在这份文件里。
"""
from __future__ import annotations

import os
import pathlib
import shutil
import subprocess

import pytest

CHECK = pathlib.Path(__file__).resolve().parents[1]
REPO = CHECK.parents[1]

# 一个域名不是示例域名的邮箱：扫描把它算作命中。拼出来的，文件里没有完整的一个。
HIT = "zhang.wei" + "@" + "corp-internal" + ".cn"

ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
}


def git(cwd: pathlib.Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(cwd), *args], env=ENV, capture_output=True, text=True, check=check)


def run(cwd: pathlib.Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=cwd, env=ENV, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: pathlib.Path) -> pathlib.Path:
    """一个带着 tools/check 和 platform/guard 的一次性仓库，有一个提交。"""
    root = tmp_path / "repo"
    shutil.copytree(CHECK, root / "tools" / "check", ignore=shutil.ignore_patterns("__pycache__", "tests"))
    shutil.copytree(REPO / "platform" / "guard", root / "platform" / "guard", ignore=shutil.ignore_patterns("__pycache__", "tests"))
    (root / "notes.md").write_text("第一行\n", encoding="utf-8")
    git(root.parent, "init", "-q", "-b", "main", str(root))
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "first")
    return root


def scan_staged(root: pathlib.Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return run(root, "python3", "tools/check/scan-sensitive.py", "--staged", *extra)


def install(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
    return run(root, "bash", "tools/check/install-hooks.sh", *args)


# ---- --staged ----


def test_nothing_staged_passes(repo):
    out = scan_staged(repo)
    assert out.returncode == 0 and "扫了 0 个文本文件" in out.stdout


def test_a_staged_hit_fails_and_names_the_file_not_the_value(repo):
    (repo / "notes.md").write_text(f"联系 {HIT}\n", encoding="utf-8")
    git(repo, "add", "notes.md")
    out = scan_staged(repo)
    assert out.returncode == 1
    assert "notes.md" in out.stdout and HIT not in out.stdout + out.stderr
    assert "--show-context" in out.stdout


def test_it_reads_the_index_not_the_file_on_disk(repo):
    """只暂存了一部分时，扫的是要提交的那一部分。"""
    (repo / "notes.md").write_text(f"联系 {HIT}\n", encoding="utf-8")
    git(repo, "add", "notes.md")
    (repo / "notes.md").write_text("磁盘上已经改掉了\n", encoding="utf-8")      # 暂存区里还是带命中的那一版
    assert scan_staged(repo).returncode == 1

    git(repo, "add", "notes.md")                                                # 暂存干净的一版
    (repo / "notes.md").write_text(f"磁盘上又写回来 {HIT}\n", encoding="utf-8")  # 没暂存
    assert scan_staged(repo).returncode == 0


def test_unstaged_and_untracked_files_are_not_its_business(repo):
    (repo / "notes.md").write_text(f"{HIT}\n", encoding="utf-8")
    (repo / "new.txt").write_text(f"{HIT}\n", encoding="utf-8")
    assert scan_staged(repo).returncode == 0


def test_a_staged_deletion_and_a_binary_are_skipped(repo):
    (repo / "blob.bin").write_bytes(b"\0\1\2" + HIT.encode())
    git(repo, "add", "blob.bin")
    git(repo, "rm", "-q", "--cached", "notes.md")
    out = scan_staged(repo)
    assert out.returncode == 0 and "扫了 0 个文本文件（共 1 个文件）" in out.stdout


def test_a_renamed_file_is_scanned_under_its_new_name(repo):
    (repo / "notes.md").write_text(f"第一行\n第二行\n第三行 {HIT}\n", encoding="utf-8")
    git(repo, "add", "notes.md")
    git(repo, "mv", "notes.md", "moved.md")
    out = scan_staged(repo)
    assert out.returncode == 1 and "moved.md" in out.stdout


def test_staged_cannot_be_combined_with_paths(repo):
    assert scan_staged(repo, "notes.md").returncode == 2
    assert scan_staged(repo, "--walk", ".").returncode == 2


# ---- 钩子和安装 ----


def test_without_installing_nothing_runs(repo):
    assert install(repo, "--status").stdout.strip() == "install-hooks: 没装"
    (repo / "notes.md").write_text(f"{HIT}\n", encoding="utf-8")
    assert git(repo, "commit", "-q", "-am", "no hook", check=False).returncode == 0


def test_the_installed_hook_refuses_a_commit_with_a_hit_and_lets_a_clean_one_through(repo):
    assert install(repo).returncode == 0
    assert "已装" in install(repo, "--status").stdout

    (repo / "notes.md").write_text(f"联系 {HIT}\n", encoding="utf-8")
    refused = git(repo, "commit", "-am", "leak", check=False)
    assert refused.returncode != 0 and "未通过" in refused.stdout + refused.stderr
    assert git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "1"

    (repo / "notes.md").write_text("第二行\n", encoding="utf-8")
    assert git(repo, "commit", "-am", "clean", check=False).returncode == 0
    assert git(repo, "rev-list", "--count", "HEAD").stdout.strip() == "2"


def test_installing_puts_nothing_into_the_shared_hooks_directory(repo):
    shared = repo / ".git" / "hooks"
    before = sorted(path.name for path in shared.iterdir()) if shared.is_dir() else []
    assert install(repo).returncode == 0
    after = sorted(path.name for path in shared.iterdir()) if shared.is_dir() else []
    assert after == before
    assert git(repo, "config", "--get", "core.hooksPath").stdout.strip() == str(repo / "tools" / "check" / "hooks")


def test_it_applies_to_the_one_worktree_it_was_installed_in(repo, tmp_path):
    other = tmp_path / "other"
    git(repo, "worktree", "add", "-q", "-b", "side", str(other))
    assert install(other).returncode == 0

    assert git(other, "config", "--get", "core.hooksPath").stdout.strip() == str(other / "tools" / "check" / "hooks")
    assert git(repo, "config", "--get", "core.hooksPath", check=False).stdout.strip() == ""
    assert install(repo, "--status").stdout.strip() == "install-hooks: 没装"

    for tree, expected_refusal in ((other, True), (repo, False)):
        (tree / "notes.md").write_text(f"{HIT}\n", encoding="utf-8")
        result = git(tree, "commit", "-q", "-am", "x", check=False)
        assert (result.returncode != 0) is expected_refusal, tree


def test_installing_twice_changes_nothing_and_uninstall_removes_it(repo):
    assert install(repo).returncode == 0
    again = install(repo)
    assert again.returncode == 0 and "已经装好了" in again.stdout
    removed = install(repo, "--uninstall")
    assert removed.returncode == 0 and "已卸掉" in removed.stdout
    assert git(repo, "config", "--get", "core.hooksPath", check=False).stdout.strip() == ""
    (repo / "notes.md").write_text(f"{HIT}\n", encoding="utf-8")
    assert git(repo, "commit", "-q", "-am", "no hook any more", check=False).returncode == 0
    assert "什么都没改" in install(repo, "--uninstall").stdout


def test_a_hooks_path_someone_else_set_is_left_alone(repo, tmp_path):
    elsewhere = tmp_path / "their-hooks"
    elsewhere.mkdir()
    git(repo, "config", "core.hooksPath", str(elsewhere))
    out = install(repo)
    assert out.returncode == 1 and "不改它" in out.stderr
    assert git(repo, "config", "--get", "core.hooksPath").stdout.strip() == str(elsewhere)
    assert "指向别处" in install(repo, "--status").stdout
    assert "什么都没改" in install(repo, "--uninstall").stdout
    assert git(repo, "config", "--get", "core.hooksPath").stdout.strip() == str(elsewhere)


def test_the_hook_scans_what_a_commit_dash_a_would_commit(repo):
    """`git commit -a` 用的是临时的暂存区；钩子在里面读到的是这次要提交的内容。"""
    assert install(repo).returncode == 0
    (repo / "notes.md").write_text(f"{HIT}\n", encoding="utf-8")          # 没有 git add
    assert git(repo, "commit", "-q", "-am", "leak", check=False).returncode != 0


def test_the_shipped_hook_is_executable_and_only_scans():
    hook = CHECK / "hooks" / "pre-commit"
    assert os.access(hook, os.X_OK) and os.access(CHECK / "install-hooks.sh", os.X_OK)
    body = [line for line in hook.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]
    assert body == ['root="$(git rev-parse --show-toplevel)" || exit 1',
                    'exec python3 "$root/tools/check/scan-sensitive.py" --staged']
