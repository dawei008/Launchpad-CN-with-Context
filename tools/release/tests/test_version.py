"""版本号只有一个来源：仓库根目录的 VERSION（tools/release/version.py）。

前一半守的是这份检出本身：VERSION 在、没有第二个、每个副本都等于它、两个产品运行时读的是它。
后一半在临时目录里的一次性 git 仓库上跑，核对工具在各种"不止一个来源"的情形下都报得出来。
不访问网络，不调用包管理器。
"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]
TOOL = REPO / "tools" / "release" / "version.py"


def _load():
    spec = importlib.util.spec_from_file_location("release_version", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


V = _load()


# ---- 这份检出 ----


def test_the_repository_has_one_version_and_it_is_a_release_number():
    version = V.read_version()
    assert V.VERSION_RE.fullmatch(version)
    assert int(version.split(".")[0]) >= 1, "两个产品共用的版本号，主版本号至少是 1"


def test_the_checkout_has_a_single_source():
    assert V.problems() == []


def test_no_second_version_file_is_tracked():
    names = V.tracked(REPO)
    assert names is not None
    assert [name for name in names if name.rsplit("/", 1)[-1] == "VERSION"] == ["VERSION"]


def test_every_kind_of_manifest_is_found():
    """模式无声地什么都匹配不到，是这种工具真正会出的事。"""
    manifests = V.product_manifests()
    assert V.missing_kinds(manifests) == []
    relative = {str(path.relative_to(REPO)) for path in manifests}
    assert {"coa/pyproject.toml", "coa/infra/package.json", "coa/entry/pyproject.toml", "coa/libs/common/src/coa_common/__init__.py",
            "launchpad/backend/pyproject.toml", "launchpad/infra/pyproject.toml", "launchpad/frontend/package.json"} <= relative


def test_the_badge_on_the_front_page_is_a_copy():
    """首页写着版本号的只有页首的徽章，它等于 VERSION；正文里不抄。

    “版本和验证范围”一节写着部署做法适用于哪一版起的标签。它不随版本号走，
    里面的号会和徽章相同，所以数之前先去掉这一节。
    """
    readme = REPO / "README.md"
    assert readme in V.product_manifests()
    version = V.read_version()
    assert V.declared_version(readme) == version
    text = readme.read_text(encoding="utf-8")
    record = re.search(r"^## 版本和验证范围\n.*?(?=^## )", text, flags=re.MULTILINE | re.DOTALL)
    assert record, "首页要有“版本和验证范围”一节"
    assert text.replace(record.group(0), "").count(version) == 1, "版本号在首页只出现一次：徽章里"


def test_generated_and_vendored_trees_are_never_copies():
    for path in V.product_manifests():
        assert V.EXCLUDED_PARTS.isdisjoint(path.relative_to(REPO).parts)


@pytest.mark.parametrize("rel", [*V.UV_LOCKS, *V.NPM_LOCKS])
def test_the_lock_files_carry_the_same_number(rel: str):
    entries = V.lock_versions(REPO, rel)
    assert entries, f"{rel} 里没有找到本地包的条目"
    assert set(entries) == {V.read_version()}


def test_the_generated_packages_in_the_coa_lock_keep_their_own_number():
    """smithy-generated 下的两个包由生成器写版本号；把它们改成产品版本，下一次 uv lock 就对不上。"""
    text = (REPO / "coa" / "uv.lock").read_text(encoding="utf-8")
    generated = re.findall(r'^version = "([^"]+)"\nsource = \{ editable = "smithy-generated/', text, re.MULTILINE)
    assert generated and V.read_version() not in generated


def test_coa_reads_the_file_at_the_top_of_the_repository():
    """COA 显示的版本（runtime-config.json 的 version）取自仓库根目录的 VERSION，不是 coa/ 下的文件。"""
    stack = (REPO / "coa/infra/lib/stacks/foundation/entry-files-stack.ts").read_text(encoding="utf-8")
    assert 'fromRoot("..", "VERSION")' in stack
    assert not (REPO / "coa" / "VERSION").exists()
    assert not (REPO / "coa" / "scripts" / "sync_version.py").exists()
    serve = (REPO / "coa/scripts/deploy-serve.sh").read_text(encoding="utf-8")
    assert '"${REPO_ROOT}/../VERSION"' in serve and 'IMAGE_TAG="v${RELEASE_VERSION}-' in serve


def test_launchpad_reads_the_file_at_the_top_of_the_repository():
    """Launchpad 显示的版本（/api/health、接口文档）取自同一个文件；配置里没有 version 这一项。"""
    module = (REPO / "launchpad/backend/app/core/version.py").read_text(encoding="utf-8")
    assert 'VERSION_FILE = REPO_ROOT.parent / "VERSION"' in module
    config = (REPO / "launchpad/backend/app/core/config.py").read_text(encoding="utf-8")
    assert not re.search(r"^\s+version\s*:\s*str", config, re.MULTILINE)
    main = (REPO / "launchpad/backend/app/main.py").read_text(encoding="utf-8")
    assert "settings.version" not in main and main.count("PRODUCT_VERSION") >= 3


def test_the_cli_reports_the_version():
    out = subprocess.run([sys.executable, str(TOOL), "show"], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == V.read_version()
    out = subprocess.run([sys.executable, str(TOOL), "check"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


# ---- 模式只改该改的那一处 ----


def _write(directory: pathlib.Path, name: str, text: str) -> pathlib.Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_pyproject_rewrites_only_the_project_table(tmp_path):
    path = _write(tmp_path, "pyproject.toml",
                  '[project]\nname = "x"\nversion = "0.0.1"\n\n[tool.other]\nversion = "9.9.9"\n\n[build-system]\nrequires = ["hatchling"]\n')
    V.write_declared_version(path, "1.2.3")
    out = path.read_text(encoding="utf-8")
    assert 'version = "1.2.3"' in out and 'version = "9.9.9"' in out
    assert V.declared_version(path) == "1.2.3"


def test_package_json_rewrites_only_the_top_level_version(tmp_path):
    path = _write(tmp_path, "package.json", '{\n  "name": "x",\n  "version": "0.0.1",\n  "nested": {\n    "version": "8.8.8"\n  }\n}\n')
    V.write_declared_version(path, "1.2.3")
    out = path.read_text(encoding="utf-8")
    assert '  "version": "1.2.3"' in out and '"version": "8.8.8"' in out


@pytest.mark.parametrize("declaration", ['__version__ = "0.0.1"', '__version__: str = "0.0.1"'])
def test_dunder_version_with_and_without_annotation(tmp_path, declaration):
    path = _write(tmp_path, "__init__.py", f'"""Doc."""\n\n{declaration}\n')
    V.write_declared_version(path, "1.2.3")
    assert V.declared_version(path) == "1.2.3"


def test_an_init_without_a_version_is_not_a_manifest(tmp_path):
    assert V.declared_version(_write(tmp_path, "__init__.py", '"""Doc."""\n')) is None
    assert V.pattern_for(tmp_path / "setup.cfg") is None


@pytest.mark.parametrize("raw", ["v1.0.8", "1.0", "1.0.8.0", "not-a-version", "", "0.3.11", "1.0.8-rc1", "1.0.8+build.5", "01.0.8"])
def test_anything_but_a_bare_release_number_is_refused(tmp_path, raw):
    _write(tmp_path, "VERSION", f"{raw}\n")
    with pytest.raises(V.VersionError, match="要写成 X.Y.Z（不带 v、不带后缀，主版本号至少是 1）"):
        V.read_version(tmp_path)


@pytest.mark.parametrize("raw", ["1.0.8", "1.2.3", "12.0.34"])
def test_a_release_number_is_read_stripped(tmp_path, raw):
    _write(tmp_path, "VERSION", f"{raw}\n")
    assert V.read_version(tmp_path) == raw


def test_a_missing_version_file_is_an_error(tmp_path):
    with pytest.raises(V.VersionError):
        V.read_version(tmp_path)


# ---- 一次性仓库：每种"不止一个来源"都报得出来 ----

from conftest import _git  # noqa: E402  （一次性仓库的夹具 repo 在 conftest.py 里）


def _track(root: pathlib.Path) -> None:
    _git(root, "add", "-A")


def test_the_scratch_tree_is_consistent(repo):
    assert V.problems(repo) == []
    assert V.sync(repo) == []


def test_a_second_version_file_is_reported(repo):
    _write(repo, "coa/VERSION", "1.4.2\n")
    _track(repo)
    assert [line for line in V.problems(repo) if line.startswith("coa/VERSION")]


def test_a_manifest_that_drifted_is_reported_and_sync_fixes_it(repo):
    _write(repo, "launchpad/backend/pyproject.toml", '[project]\nname = "launchpad-backend"\nversion = "0.1.0"\n')
    found = V.problems(repo)
    assert len(found) == 1 and "launchpad/backend/pyproject.toml 写的是 0.1.0" in found[0]
    assert V.sync(repo) == ["launchpad/backend/pyproject.toml"]
    assert V.problems(repo) == []


def test_the_front_page_badge_that_drifted_is_reported_and_sync_changes_only_the_number(repo):
    readme = repo / "README.md"
    before = readme.read_text(encoding="utf-8")
    readme.write_text(before.replace("版本-1.4.2-", "版本-1.4.1-"), encoding="utf-8")
    found = V.problems(repo)
    assert len(found) == 1 and "README.md 写的是 1.4.1" in found[0]
    assert V.sync(repo) == ["README.md"]
    assert readme.read_text(encoding="utf-8") == before, "别的徽章和正文里别的版本号不动"
    assert V.problems(repo) == []


def test_a_front_page_without_the_badge_is_reported(repo):
    readme = repo / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8").replace("badge/版本-", "badge/release-"), encoding="utf-8")
    found = V.problems(repo)
    assert len(found) == 1 and "README.md 里没有找到版本徽章" in found[0]
    (repo / "README.md").unlink()
    assert any("README.md 里没有找到版本徽章" in line for line in V.problems(repo))


def test_only_the_front_page_is_read_for_a_badge(repo):
    _write(repo, "coa/README.md", "![版本](https://img.shields.io/badge/版本-0.3.11-2563eb)\n")
    _track(repo)
    assert V.problems(repo) == []
    assert V.sync(repo) == []


def test_a_lock_entry_that_drifted_is_reported_and_sync_fixes_it(repo):
    for rel in ("coa/uv.lock", "launchpad/frontend/package-lock.json"):
        path = repo / rel
        path.write_text(path.read_text(encoding="utf-8").replace("1.4.2", "1.4.1"), encoding="utf-8")
    found = V.problems(repo)
    assert {line.split(" ")[0] for line in found} == {"coa/uv.lock", "launchpad/frontend/package-lock.json"}
    assert sorted(V.sync(repo)) == ["coa/uv.lock", "launchpad/frontend/package-lock.json"]
    assert V.problems(repo) == []
    lock = json.loads((repo / "launchpad/frontend/package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == lock["packages"][""]["version"] == "1.4.2"
    assert lock["packages"]["node_modules/left-pad"]["version"] == "1.3.0", "别人的版本号不动"


def test_sync_leaves_third_party_and_generated_lock_entries_alone(repo):
    _write(repo, "VERSION", "2.0.0\n")
    changed = V.sync(repo)
    assert "coa/uv.lock" in changed and V.problems(repo) == []
    text = (repo / "coa/uv.lock").read_text(encoding="utf-8")
    assert 'name = "third-party"\nversion = "4.5.6"' in text
    assert 'name = "generated-server"\nversion = "0.0.1"' in text
    assert 'name = "coa"\nversion = "2.0.0"' in text
    assert (repo / "coa/libs/common/src/coa_common/other/__init__.py").read_text(encoding="utf-8") == '"""No version here."""\n'


def test_a_new_manifest_must_be_classified(repo):
    _write(repo, "launchpad/newthing/pyproject.toml", '[project]\nname = "newthing"\nversion = "0.0.1"\n')
    _track(repo)
    found = V.problems(repo)
    assert len(found) == 1 and found[0].startswith("launchpad/newthing/pyproject.toml 声明了版本号 0.0.1")


def test_a_manifest_without_a_version_needs_no_entry(repo):
    _write(repo, "launchpad/backend/app/layer/package.json", '{\n  "name": "layer",\n  "private": true\n}\n')
    _track(repo)
    assert V.problems(repo) == []


def test_a_stale_exemption_is_reported(repo):
    name = next(iter(V.NOT_THE_PRODUCT_VERSION))
    _git(repo, "rm", "-q", name)
    assert [line for line in V.problems(repo) if name in line and "已经不在仓库里" in line]


def test_a_missing_lock_file_is_reported(repo):
    (repo / "launchpad/infra/uv.lock").unlink()
    assert [line for line in V.problems(repo) if line.startswith("锁文件 launchpad/infra/uv.lock 不在")]


def test_outside_a_git_checkout_the_check_does_not_pass(repo, tmp_path):
    import shutil

    copy = tmp_path / "exported"
    shutil.copytree(repo, copy, ignore=shutil.ignore_patterns(".git"))
    env_git = subprocess.run(["git", "-C", str(copy), "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if env_git.returncode == 0:
        pytest.skip("临时目录本身在一个 git 仓库里")
    assert [line for line in V.problems(copy) if "不是 git 检出" in line]


def test_the_cli_exits_one_on_drift_and_zero_after_sync(repo):
    _write(repo, "VERSION", "1.5.0\n")
    check = subprocess.run([sys.executable, str(TOOL), "check", "--root", str(repo)], capture_output=True, text=True)
    assert check.returncode == 1 and "不一致" in check.stderr
    sync = subprocess.run([sys.executable, str(TOOL), "sync", "--root", str(repo)], capture_output=True, text=True)
    assert sync.returncode == 0, sync.stderr
    check = subprocess.run([sys.executable, str(TOOL), "check", "--root", str(repo)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr
