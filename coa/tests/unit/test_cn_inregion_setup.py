# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn-inregion-setup.sh: `make setup` on a host inside China.

It seeds the Gradle wrapper's cache from a mirror (checksum-verified, without editing
the tracked wrapper properties), runs `make setup` with package mirrors, puts back the
uv.lock that the mirror rewrote, and fails unless the tree is what git has.

Each test runs the script from a small git repository with stand-ins for `curl`,
`make` and the tools it looks for. Nothing reaches the network.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "cn-inregion-setup.sh"
_PINS = _ROOT / "scripts" / "lib" / "gradle-distribution-sha256.txt"
_WRAPPER = _ROOT / "models" / "gradle" / "wrapper" / "gradle-wrapper.properties"

_ZIP = b"not really a gradle distribution\n"
_ZIP_SHA = hashlib.sha256(_ZIP).hexdigest()
_URL = "https://services.gradle.org/distributions/gradle-9.9.9-bin.zip"
_LOCK = """version = 1

[[package]]
name = "attrs"
version = "25.3.0"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://files.pythonhosted.org/packages/attrs-25.3.0-py3-none-any.whl", hash = "sha256:bbb", size = 2 },
]
"""
# What `uv sync` does to the lock when it is given a mirror, and a record of the mirrors it was given.
_REWRITE = "s#https://pypi.org/simple#https://mirror.cn.example/simple#; s#https://files.pythonhosted.org#https://mirror.cn.example#"
_MAKEFILE = (
    "setup:\n"
    '\t@echo "UV_DEFAULT_INDEX=$$UV_DEFAULT_INDEX npm_config_registry=$$npm_config_registry"'
    ' "SCL_SETUP_UV_LOCK_REWRITE=$$SCL_SETUP_UV_LOCK_REWRITE" > setup-env.txt\n'
    '\t@test "$$FAKE_SETUP" != fail || exit 3\n'
    "\t@test \"$$FAKE_SETUP\" != real-change || sed -i 's/25.3.0/25.4.0/' uv.lock\n"
    f"\t@test \"$$FAKE_SETUP\" = keep || sed -i '{_REWRITE}' uv.lock\n"
    # What pnpm and uv do: the dependency is a link to a file of a cache outside the tree.
    '\t@test -z "$$FAKE_CACHE" || { mkdir -p node_modules/dep; ln "$$FAKE_CACHE/index.js" node_modules/dep/; }\n'
)


def _wrapper_hash(url: str) -> str:
    number = int(hashlib.md5(url.encode()).hexdigest(), 16)  # noqa: S324 - the wrapper's own directory naming
    digits, text = "0123456789abcdefghijklmnopqrstuvwxyz", ""
    while number:
        number, remainder = divmod(number, 36)
        text = digits[remainder] + text
    return text


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "models" / "gradle" / "wrapper").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "cn-inregion-setup.sh")
    shutil.copy(_ROOT / "scripts" / "lib" / "image-inputs.sh", root / "scripts" / "lib" / "image-inputs.sh")
    (root / "scripts" / "lib" / "gradle-distribution-sha256.txt").write_text(f"{_ZIP_SHA}  gradle-9.9.9-bin.zip\n")
    (root / "models" / "gradle" / "wrapper" / "gradle-wrapper.properties").write_text(
        "distributionUrl=" + _URL.replace("https:", "https\\:") + "\n"
    )
    (root / "uv.lock").write_text(_LOCK)
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (root / "Makefile").write_text(_MAKEFILE)
    (root / ".gitignore").write_text("setup-env.txt\n")
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial")
    return root


def _run(
    repo: Path,
    tmp_path: Path,
    *args: str,
    tools: tuple[str, ...] | None = None,
    served: bytes | None = _ZIP,
    **env: str,
) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir(exist_ok=True)
    for tool in tools if tools is not None else ("python3.12", "java", "node", "npm", "uv", "pnpm"):
        (bin_dir / tool).write_text("#!/bin/bash\nexit 0\n")
        (bin_dir / tool).chmod(0o755)
    served_file = tmp_path / "served.zip"
    if served is not None:
        served_file.write_bytes(served)
    # curl -fsSL --retry 2 -o <target> <url>: record the URL, hand out the prepared file.
    (bin_dir / "curl").write_text(
        "#!/bin/bash\n"
        'while [ $# -gt 0 ]; do case "$1" in -o) target="$2"; shift 2 ;; '
        'http*) url="$1"; shift ;; *) shift ;; esac; done\n'
        f'echo "$url" >> "{tmp_path}/curl.log"\n'
        f'[ -f "{served_file}" ] || exit 22\n'
        f'cp "{served_file}" "$target"\n'
    )
    (bin_dir / "curl").chmod(0o755)
    # Only the stand-ins and the system tools: a developer's own uv, pnpm or java must not be found.
    base = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "UV_", "PIP_", "npm_", "GRADLE_"))}
    return subprocess.run(
        ["bash", str(repo / "scripts" / "cn-inregion-setup.sh"), *args],
        env={
            **base,
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path / "home"),
            "GRADLE_USER_HOME": str(tmp_path / "gradle-home"),
            "TMPDIR": str(scratch),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def _dist_dir(tmp_path: Path) -> Path:
    return tmp_path / "gradle-home" / "wrapper" / "dists" / "gradle-9.9.9-bin" / _wrapper_hash(_URL)


def _status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True, check=True
    ).stdout


def test_the_whole_setup_leaves_the_tree_as_git_has_it(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    # The distribution is where the wrapper looks for it, from the default mirror.
    assert (_dist_dir(tmp_path) / "gradle-9.9.9-bin.zip").read_bytes() == _ZIP
    assert (tmp_path / "curl.log").read_text().split() == [
        "https://mirrors.cloud.tencent.com/gradle/gradle-9.9.9-bin.zip"
    ]
    # make setup ran with both mirrors ...
    assert (repo / "setup-env.txt").read_text().split() == [
        "UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple",
        "npm_config_registry=https://registry.npmmirror.com",
        "SCL_SETUP_UV_LOCK_REWRITE=mirror",
    ]
    # ... which rewrote the lock, and the lock is back.
    assert "uv.lock restored" in result.stdout
    assert (repo / "uv.lock").read_text() == _LOCK
    assert _status(repo) == ""
    assert "every tracked file that feeds a container image is what git has" in result.stdout
    assert "export SCL_IMAGE_PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple" in result.stdout
    assert "export SCL_BUNDLING_PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple" in result.stdout
    assert "export npm_config_registry=https://registry.npmmirror.com" in result.stdout
    # The variable uv itself reads is not suggested for the shell: a later `uv sync` would rewrite the lock.
    assert "export UV_DEFAULT_INDEX" not in result.stdout
    # The setup was told that the mirror may rewrite the lock (setup-dev.sh syncs with --locked
    # otherwise, which a mirror cannot satisfy); that too is for this one run, not for the shell.
    assert "SCL_SETUP_UV_LOCK_REWRITE" not in result.stdout
    # The tracked wrapper properties were not touched.
    assert "services.gradle.org" in (repo / "models/gradle/wrapper/gradle-wrapper.properties").read_text()


def test_the_lock_is_put_back_when_the_tree_is_a_subdirectory_of_its_repository(tmp_path: Path) -> None:
    """The layout of this repository: the tree is `coa/` of a larger one. The committed lock is then
    `HEAD:coa/uv.lock`; looked up as `HEAD:uv.lock` it is not found, and a lock that a mirror only
    rewrote would be reported as changed in what it pins and left modified."""
    outer = tmp_path / "outer"
    root = outer / "coa"
    (root / "scripts" / "lib").mkdir(parents=True)
    (root / "models" / "gradle" / "wrapper").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "cn-inregion-setup.sh")
    shutil.copy(_ROOT / "scripts" / "lib" / "image-inputs.sh", root / "scripts" / "lib" / "image-inputs.sh")
    (root / "scripts" / "lib" / "gradle-distribution-sha256.txt").write_text(f"{_ZIP_SHA}  gradle-9.9.9-bin.zip\n")
    (root / "models" / "gradle" / "wrapper" / "gradle-wrapper.properties").write_text(
        "distributionUrl=" + _URL.replace("https:", "https\\:") + "\n"
    )
    (root / "uv.lock").write_text(_LOCK)
    (root / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
    (root / "Makefile").write_text(_MAKEFILE)
    (outer / ".gitignore").write_text("setup-env.txt\n")
    (outer / "README.md").write_text("another product lives next to coa/\n")
    _git(outer, "init", "-q")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-q", "-m", "initial")

    result = _run(root, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "uv.lock restored" in result.stdout
    assert (root / "uv.lock").read_text() == _LOCK
    status = subprocess.run(["git", "-C", str(outer), "status", "--porcelain"], capture_output=True, text=True)
    assert status.stdout == ""


def test_the_mirrors_can_be_chosen(repo: Path, tmp_path: Path) -> None:
    result = _run(
        repo,
        tmp_path,
        SCL_SETUP_PYPI_MIRROR="https://mirrors.cn.example/pypi/simple",
        SCL_SETUP_NPM_REGISTRY="https://npm.cn.example",
        SCL_SETUP_GRADLE_DIST_BASE="https://mirrors.cn.example/gradle",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "curl.log").read_text().split() == ["https://mirrors.cn.example/gradle/gradle-9.9.9-bin.zip"]
    assert (repo / "setup-env.txt").read_text().split() == [
        "UV_DEFAULT_INDEX=https://mirrors.cn.example/pypi/simple",
        "npm_config_registry=https://npm.cn.example",
        "SCL_SETUP_UV_LOCK_REWRITE=mirror",
    ]


def test_a_mirror_copy_with_another_checksum_never_reaches_the_wrapper_cache(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path, served=b"something else entirely\n")

    assert result.returncode == 1
    assert "not the pinned " + _ZIP_SHA in result.stderr
    assert not (_dist_dir(tmp_path) / "gradle-9.9.9-bin.zip").exists()
    # Stopped before make setup: nothing was installed from anywhere.
    assert not (repo / "setup-env.txt").exists()


def test_a_distribution_without_a_pinned_checksum_is_refused(repo: Path, tmp_path: Path) -> None:
    (repo / "scripts" / "lib" / "gradle-distribution-sha256.txt").write_text("# nothing pinned\n")
    _git(repo, "commit", "-q", "-am", "no pins")
    result = _run(repo, tmp_path)

    assert result.returncode == 1
    assert "no pinned SHA-256 for gradle-9.9.9-bin.zip" in result.stderr
    assert not (tmp_path / "curl.log").exists()


def test_a_mirror_that_does_not_have_the_file_is_reported(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path, served=None)

    assert result.returncode == 1
    assert "could not fetch https://mirrors.cloud.tencent.com/gradle/gradle-9.9.9-bin.zip" in result.stderr
    assert "SCL_SETUP_GRADLE_DIST_BASE" in result.stderr


def test_a_distribution_already_in_the_cache_is_checked_and_not_fetched_again(repo: Path, tmp_path: Path) -> None:
    assert _run(repo, tmp_path, "--seed-gradle-only").returncode == 0
    (tmp_path / "curl.log").unlink()
    again = _run(repo, tmp_path, "--seed-gradle-only")
    assert again.returncode == 0 and "SHA-256 matches" in again.stdout
    assert not (tmp_path / "curl.log").exists()

    (_dist_dir(tmp_path) / "gradle-9.9.9-bin.zip").write_bytes(b"tampered\n")
    tampered = _run(repo, tmp_path, "--seed-gradle-only")
    assert tampered.returncode == 1
    assert "Move it away and run again" in tampered.stderr


def test_the_lock_is_put_back_even_when_make_setup_fails(repo: Path, tmp_path: Path) -> None:
    (repo / "Makefile").write_text(
        _MAKEFILE.replace('\t@test "$$FAKE_SETUP" != fail || exit 3\n', "")
        + '\t@test "$$FAKE_SETUP" != fail || exit 3\n'
    )
    _git(repo, "commit", "-q", "-am", "fail after the rewrite")
    result = _run(repo, tmp_path, FAKE_SETUP="fail")

    assert result.returncode == 1
    assert "make setup failed (exit 2)" in result.stderr
    assert (repo / "uv.lock").read_text() == _LOCK
    assert _status(repo) == ""


def test_a_lock_changed_in_more_than_its_addresses_is_left_alone_and_reported(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path, FAKE_SETUP="real-change")

    assert result.returncode == 1
    assert "differs from the committed lock in more than download addresses" in result.stderr
    assert "25.4.0" in (repo / "uv.lock").read_text()


def test_a_lock_whose_hash_changed_on_an_address_line_is_not_put_back(repo: Path, tmp_path: Path) -> None:
    """The mirror served another file than the pinned one. Restoring the lock would hide it."""
    makefile = repo / "Makefile"
    makefile.write_text(makefile.read_text() + "\t@sed -i 's/sha256:bbb/sha256:eee/' uv.lock\n")
    _git(repo, "commit", "-q", "-am", "a mirror that serves a different wheel")
    result = _run(repo, tmp_path)

    assert result.returncode == 1
    assert "differs from the committed lock in more than download addresses" in result.stderr
    assert "nothing installed from it should be trusted" in result.stderr
    assert "uv.lock restored" not in result.stdout
    lock = (repo / "uv.lock").read_text()
    assert "sha256:eee" in lock and "mirror.cn.example" in lock


def test_a_lock_that_also_lost_size_and_upload_time_is_put_back(repo: Path, tmp_path: Path) -> None:
    """The default mirror does not serve size and upload time for nine files of the real lock."""
    lock = repo / "uv.lock"
    lock.write_text(lock.read_text().replace("size = 2 }", 'size = 2, upload-time = "2025-03-13T11:10:21.14Z" }'))
    makefile = repo / "Makefile"
    makefile.write_text(
        makefile.read_text() + '\t@sed -i -E \'s/, size = [0-9]+(, upload-time = "[^"]*")?//\' uv.lock\n'
    )
    _git(repo, "commit", "-q", "-am", "a mirror that serves neither size nor upload time")
    committed = lock.read_text()
    assert "upload-time" in committed
    result = _run(repo, tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "uv.lock restored" in result.stdout
    assert "should be trusted" not in result.stderr
    assert lock.read_text() == committed
    assert _status(repo) == ""


def test_the_restore_says_that_everything_but_the_addresses_was_compared(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "every hash and version in it equals the committed lock's" in result.stdout
    # The copy taken before the setup is not left behind.
    assert not list((tmp_path / "scratch").glob("coa-uv-lock.*"))


def test_a_pnpm_lock_the_setup_modified_fails_the_run(repo: Path, tmp_path: Path) -> None:
    makefile = repo / "Makefile"
    makefile.write_text(makefile.read_text() + "\t@echo changed >> pnpm-lock.yaml\n")
    _git(repo, "commit", "-q", "-am", "a setup that rewrites the pnpm lock")
    result = _run(repo, tmp_path)

    assert result.returncode == 1
    assert "pnpm-lock.yaml was modified by the setup" in result.stderr


def test_it_refuses_to_start_on_a_tree_whose_image_inputs_are_already_modified(repo: Path, tmp_path: Path) -> None:
    (repo / "uv.lock").write_text(_LOCK.replace("25.3.0", "25.9.9"))
    result = _run(repo, tmp_path)

    assert result.returncode == 1
    assert "already modified" in result.stderr and "uv.lock" in result.stderr
    assert not (repo / "setup-env.txt").exists()
    assert not (tmp_path / "curl.log").exists()


def test_a_missing_tool_is_named_with_the_way_to_install_it_without_mise(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path, tools=("python3.12", "java", "node", "npm", "pnpm"))

    assert result.returncode == 1
    assert "missing: uv" in result.stderr
    assert "dnf install -y git python3.12" in result.stderr
    assert "registry.npmmirror.com" in result.stderr
    assert not (repo / "setup-env.txt").exists()


def test_check_mode_changes_nothing(repo: Path, tmp_path: Path) -> None:
    result = _run(repo, tmp_path, "--check")

    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "gradle-home").exists()
    assert not (repo / "setup-env.txt").exists()
    assert _status(repo) == ""

    (repo / "uv.lock").write_text(_LOCK.replace("https://pypi.org/simple", "https://mirror.cn.example/simple"))
    rewritten = _run(repo, tmp_path, "--check")
    assert rewritten.returncode == 1
    assert "differs from the committed file only in download addresses" in rewritten.stderr


def _mode(path: Path) -> int:
    return path.stat().st_mode & 0o777


@pytest.fixture
def cache_filled_under_077(tmp_path: Path) -> Path:
    """A package cache as an install under umask 077 leaves it: its files are 0600."""
    cache = tmp_path / "pnpm-store"
    cache.mkdir()
    (cache / "index.js").write_text("module.exports = 1;\n")
    (cache / "index.js").chmod(0o600)
    return cache


def test_a_cache_filled_under_umask_077_does_not_make_the_tree_unreadable(
    repo: Path, tmp_path: Path, cache_filled_under_077: Path
) -> None:
    """A new checkout, installed under 022, holds 0600 files linked from the build host's caches."""
    result = _run(repo, tmp_path, FAKE_CACHE=str(cache_filled_under_077))

    assert result.returncode == 0, result.stdout + result.stderr
    linked = repo / "node_modules" / "dep" / "index.js"
    assert linked.stat().st_ino == (cache_filled_under_077 / "index.js").stat().st_ino
    assert _mode(linked) == 0o644
    # The cache entry is the same file: the next checkout gets it readable without this step.
    assert _mode(cache_filled_under_077 / "index.js") == 0o644
    assert "gave other users read access to 1 file(s) and directories" in result.stdout
    assert "node_modules/dep/index.js" in result.stdout
    assert _run(repo, tmp_path, "--check").returncode == 0


def test_what_the_setup_writes_is_readable_whatever_the_callers_umask(repo: Path, tmp_path: Path) -> None:
    before = os.umask(0o077)
    try:
        result = _run(repo, tmp_path)
    finally:
        os.umask(before)

    assert result.returncode == 0, result.stdout + result.stderr
    assert _mode(repo / "setup-env.txt") == 0o644
    assert "other users can read every file and directory in the tree" in result.stdout


def test_check_mode_names_what_other_users_cannot_read_and_changes_nothing(repo: Path, tmp_path: Path) -> None:
    left = repo / "node_modules" / "dep"
    left.mkdir(parents=True)
    (left / "index.js").write_text("module.exports = 1;\n")
    (left / "index.js").chmod(0o600)
    left.chmod(0o700)

    result = _run(repo, tmp_path, "--check")

    assert result.returncode == 1
    assert "other users cannot read 2 file(s) or directories" in result.stderr
    assert "drwx------ node_modules/dep" in result.stderr
    assert "Run this script without --check" in result.stderr
    assert (_mode(left), _mode(left / "index.js")) == (0o700, 0o600)

    assert _run(repo, tmp_path).returncode == 0
    assert (_mode(left), _mode(left / "index.js")) == (0o755, 0o644)


def test_a_file_whose_mode_cannot_be_changed_stops_the_setup(repo: Path, tmp_path: Path) -> None:
    held = repo / "node_modules" / "dep"
    held.mkdir(parents=True)
    (held / "index.js").write_text("module.exports = 1;\n")
    (held / "index.js").chmod(0o600)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Another user's file: chmod is refused.
    (bin_dir / "chmod").write_text("#!/bin/bash\nexit 1\n")
    (bin_dir / "chmod").chmod(0o755)

    result = _run(repo, tmp_path)

    assert result.returncode == 1
    assert "Their modes could not be changed" in result.stderr
    assert "Nothing may be deployed from this tree" in result.stderr


def test_an_unknown_argument_is_a_usage_error(repo: Path, tmp_path: Path) -> None:
    assert _run(repo, tmp_path, "--everything").returncode == 2


def test_the_distribution_the_tracked_wrapper_asks_for_has_a_pinned_checksum() -> None:
    """A wrapper upgrade must come with its checksum, or the in-region setup stops at step 2."""
    url = next(
        line.split("=", 1)[1].replace("\\:", ":")
        for line in _WRAPPER.read_text().splitlines()
        if line.startswith("distributionUrl=")
    )
    pinned = {
        line.split()[1]: line.split()[0]
        for line in _PINS.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    }
    file = url.rsplit("/", 1)[1]
    assert file in pinned, f"{file} has no line in {_PINS.name}"
    assert len(pinned[file]) == 64 and set(pinned[file]) <= set("0123456789abcdef")
    assert url.startswith("https://services.gradle.org/distributions/"), "the tracked wrapper keeps the stock source"
