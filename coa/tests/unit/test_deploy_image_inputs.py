# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/lib/image-inputs.sh: tracked files that feed the image assets must be what git has.

An image asset is named by a hash of its build context. `uv sync` with a package mirror
rewrites every download address in uv.lock, which five images have in their context: a
deploy from such a tree would rebuild and roll them for no change. The deploy scripts
refuse that one case and warn about any other modified image input.

Each test builds a small git repository; nothing reaches AWS or the network.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_LIB = _ROOT / "scripts" / "lib" / "image-inputs.sh"

_LOCK = """version = 1

[[package]]
name = "attrs"
version = "25.3.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://files.pythonhosted.org/packages/attrs-25.3.0.tar.gz", hash = "sha256:aaa", size = 1 }
wheels = [
    { url = "https://files.pythonhosted.org/packages/attrs-25.3.0-py3-none-any.whl", hash = "sha256:bbb", size = 2 },
]
"""


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "libs" / "common").mkdir(parents=True)
    (root / "docs").mkdir()
    (root / "uv.lock").write_text(_LOCK)
    (root / "libs" / "common" / "module.py").write_text("x = 1\n")
    (root / "docs" / "note.md").write_text("note\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


_SWITCHES = _ROOT / "scripts" / "lib" / "deployment-switches.sh"


def _check(root: Path, **env: str) -> subprocess.CompletedProcess[str]:
    base = {k: v for k, v in os.environ.items() if not k.startswith("SCL_")}
    script = f'set -euo pipefail; source "{_SWITCHES}"; source "{_LIB}"; coa_check_image_inputs "$1"'
    return subprocess.run(
        ["bash", "-c", script, "check", str(root)],
        env={**base, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _mirror_rewrite(root: Path) -> None:
    text = (root / "uv.lock").read_text()
    text = text.replace("https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple")
    text = text.replace("https://files.pythonhosted.org/packages", "https://pypi.tuna.tsinghua.edu.cn/packages")
    (root / "uv.lock").write_text(text)


def test_a_clean_tree_passes_silently(repo: Path) -> None:
    result = _check(repo)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


def test_a_lock_rewritten_by_a_package_mirror_is_refused_in_china_with_the_way_out(repo: Path) -> None:
    _mirror_rewrite(repo)
    result = _check(repo)

    assert result.returncode == 1
    assert "uv.lock differs from the committed file only in download addresses" in result.stderr
    assert f'git -C "{repo}" checkout -- uv.lock' in result.stderr
    assert "SCL_ALLOW_MODIFIED_IMAGE_INPUTS=true" in result.stderr


def test_the_rewritten_lock_can_be_deployed_on_purpose_and_says_what_follows(repo: Path) -> None:
    _mirror_rewrite(repo)
    result = _check(repo, SCL_ALLOW_MODIFIED_IMAGE_INPUTS="true")

    assert result.returncode == 0
    assert "uv.lock was rewritten by a package mirror" in result.stderr and "deploying anyway" in result.stderr
    assert "rebuilt and rolled" in result.stderr


# 2,369 lines of the real lock carry the hash on the same line as the URL. A line
# whose hash changed too is NOT an address change: the mirror served another file than the one pinned.
_HASH_ON_URL_LINE = [
    # (what to replace in the mirror-rewritten lock, with what)
    ('hash = "sha256:aaa"', 'hash = "sha256:ccc"'),  # sdist line: url and hash both differ
    ('hash = "sha256:bbb"', 'hash = "sha256:ddd"'),  # wheel line
    ('version = "25.3.0"', 'version = "25.3.1"'),
    # a file added, a file removed
    (
        "wheels = [\n",
        'wheels = [\n    { url = "https://pypi.tuna.tsinghua.edu.cn/packages/x.whl", hash = "sha256:fff" },\n',
    ),
    (
        '    { url = "https://pypi.tuna.tsinghua.edu.cn/packages/attrs-25.3.0-py3-none-any.whl", '
        'hash = "sha256:bbb", size = 2 },\n',
        "",
    ),
]


@pytest.mark.parametrize(("old", "new"), _HASH_ON_URL_LINE)
def test_a_changed_hash_or_version_or_another_set_of_files_is_never_called_an_address_change(
    repo: Path, old: str, new: str
) -> None:
    _mirror_rewrite(repo)
    lock = repo / "uv.lock"
    assert old in lock.read_text()
    lock.write_text(lock.read_text().replace(old, new))

    script = f'source "{_LIB}"; coa_uv_lock_only_index_rewrite "$1"'
    only_addresses = subprocess.run(["bash", "-c", script, "x", str(repo)], check=False)
    assert only_addresses.returncode == 1

    # So it is the general warning, in China too: someone changed the lock, and it says which file.
    result = _check(repo)
    assert result.returncode == 0
    assert "only in download addresses" not in result.stderr
    assert " M uv.lock" in result.stderr


# Measured: `UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple uv lock` (uv 0.13.9) on the
# real lock changes 2,606 lines; on nine of them the mirror also serves neither size nor upload time, so uv
# drops both fields. No hash differs. These are the files of the packages below.
_FILES_THE_MIRROR_DESCRIBES_LESS = re.compile(r"/(catalogue|defusedxml|Events|spacy[-_]loggers|typing_inspect)-[0-9]")
_SIZE_AND_TIME = re.compile(r', size = \d+, upload-time = "[^"]*"')


def _real_mirror_rewrite(lock: str) -> tuple[str, int]:
    """What the default mirror does to the repository's lock. The result is byte for byte the file `uv lock` writes
    with that mirror (no network here)."""
    lines, stripped = [], 0
    for line in lock.splitlines(keepends=True):
        line = line.replace("https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple")
        line = line.replace("https://files.pythonhosted.org/packages", "https://pypi.tuna.tsinghua.edu.cn/packages")
        if _FILES_THE_MIRROR_DESCRIBES_LESS.search(line):
            line, count = _SIZE_AND_TIME.subn("", line)
            stripped += count
        lines.append(line)
    return "".join(lines), stripped


def _only_addresses(root: Path) -> int:
    script = f'source "{_LIB}"; coa_uv_lock_only_index_rewrite "$1"'
    return subprocess.run(["bash", "-c", script, "x", str(root)], check=False).returncode


def test_the_real_lock_as_the_default_mirror_rewrites_it_is_refused_in_china(repo: Path) -> None:
    real = (_ROOT / "uv.lock").read_text()
    if "https://files.pythonhosted.org/packages" not in real:
        pytest.skip("this checkout's uv.lock is itself rewritten by a mirror")
    (repo / "uv.lock").write_text(real)
    _git(repo, "commit", "-q", "-am", "the real lock")
    rewritten, stripped = _real_mirror_rewrite(real)
    assert stripped >= 1, "no line of the real lock loses size and upload-time any more: measure the mirror again"
    assert rewritten.count("pypi.tuna.tsinghua.edu.cn") > 2000
    (repo / "uv.lock").write_text(rewritten)

    assert _only_addresses(repo) == 0
    refused = _check(repo)
    assert refused.returncode == 1
    assert "uv.lock differs from the committed file only in download addresses" in refused.stderr
    assert _check(repo, SCL_ALLOW_MODIFIED_IMAGE_INPUTS="true").returncode == 0

    # The same lock with one of its real hashes changed is not a mirror's rewrite.
    digest = re.search(r'hash = "sha256:([0-9a-f]{64})"', rewritten).group(1)  # type: ignore[union-attr]
    (repo / "uv.lock").write_text(rewritten.replace(digest, "0" * 64))
    assert _only_addresses(repo) == 1
    assert _check(repo).returncode == 0


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (", size = 1 }", " }"),  # the mirror serves no size for the sdist
        (', size = 2, upload-time = "2025-03-13T11:10:21.14Z" }', " }"),  # nor size and upload time for the wheel
        (', upload-time = "2025-03-13T11:10:21.14Z"', ""),
        # A size is not a pin: the hash on the same line is what a download is verified against.
        ("size = 2", "size = 3"),
    ],
)
def test_size_and_upload_time_are_not_what_the_lock_pins(repo: Path, old: str, new: str) -> None:
    lock = repo / "uv.lock"
    lock.write_text(lock.read_text().replace("size = 2 }", 'size = 2, upload-time = "2025-03-13T11:10:21.14Z" }'))
    _git(repo, "commit", "-q", "-am", "a lock with upload times, as the real one has")
    _mirror_rewrite(repo)
    assert old in lock.read_text()
    lock.write_text(lock.read_text().replace(old, new))

    assert _only_addresses(repo) == 0
    assert _check(repo).returncode == 1


def test_a_lock_that_only_lost_size_and_upload_time_is_not_an_unchanged_lock(repo: Path) -> None:
    """Without an address change it is still a modified lock that pins the same: refused like the rewrite."""
    lock = repo / "uv.lock"
    lock.write_text(lock.read_text().replace(", size = 2 }", " }"))
    assert _only_addresses(repo) == 0


def test_the_address_only_rewrite_is_recognised_whatever_else_is_on_the_line(repo: Path) -> None:
    _mirror_rewrite(repo)
    script = f'source "{_LIB}"; coa_uv_lock_only_index_rewrite "$1"'
    assert subprocess.run(["bash", "-c", script, "x", str(repo)], check=False).returncode == 0
    # An unchanged lock is not a rewrite.
    _git(repo, "checkout", "--", "uv.lock")
    assert subprocess.run(["bash", "-c", script, "x", str(repo)], check=False).returncode == 1


def test_a_lock_with_a_real_change_is_a_warning_not_a_refusal(repo: Path) -> None:
    """A changed version or checksum is a change someone made: a development deploy."""
    lock = repo / "uv.lock"
    lock.write_text(lock.read_text().replace('version = "25.3.0"', 'version = "25.4.0"'))
    result = _check(repo)

    assert result.returncode == 0
    assert "WARNING: tracked files that feed the container images differ" in result.stderr
    assert " M uv.lock" in result.stderr


def test_any_other_modified_image_input_is_named_in_a_warning(repo: Path) -> None:
    (repo / "libs" / "common" / "module.py").write_text("x = 2\n")
    result = _check(repo)

    assert result.returncode == 0
    assert "WARNING: tracked files that feed the container images differ" in result.stderr
    assert "libs/common/module.py" in result.stderr


def test_files_that_feed_no_image_and_untracked_files_are_not_its_business(repo: Path) -> None:
    (repo / "docs" / "note.md").write_text("changed\n")
    (repo / "libs" / "common" / "new_untracked.py").write_text("y = 1\n")
    result = _check(repo)
    assert (result.returncode, result.stderr) == (0, "")


def test_outside_a_git_work_tree_nothing_is_compared_and_nothing_is_said(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "uv.lock").write_text(_LOCK)
    result = _check(plain)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_both_deploy_scripts_run_the_check_before_they_install_build_or_synthesize(script: str) -> None:
    text = (_ROOT / "scripts" / script).read_text()
    check = text.index('coa_check_image_inputs "$REPO_ROOT" || exit 1')
    assert check < text.index("pnpm install --frozen-lockfile")
    assert check < text.index("cdk synth")
    assert text.index("coa_validate_switches") < check
