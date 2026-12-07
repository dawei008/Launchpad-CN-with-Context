# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""What the script tests need to run a deploy script: a named deployment and a release checkout.

No script has a default prefix or environment, a frozen live environment is refused, and a
deploy script runs only from a clean checkout of the commit named in ``SCL_EXPECT_COMMIT``
(``scripts/lib/deploy_target.py``, tested in ``test_deploy_target.py`` and
``test_script_targets.py``). The tests that run a script for another reason name a
deployment that is not frozen (``PREFIX``; the environment stays each test's own argument)
and, for a deploy script, turn the copy they run from into such a checkout.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

# The prefix the script tests deploy under. Not `coa`: that one is frozen.
PREFIX = "coa3"

# The repository's one list of frozen environments and its reader (platform/guard at the
# top of the checkout): every script with a deployment asks it through scripts/lib/deploy_target.py.
GUARD_DIR = _ROOT.parent / "platform" / "guard"
GUARD_FILES = ("frozen-environments.json", "frozen_guard.py")


def copy_ignore_rules(top: Path, product: Path) -> None:
    """Give a copied checkout the repository's own ignore rules (the top-level file and the product's).

    What the clean-checkout check sees depends on them: git does not list a file they ignore.
    """
    shutil.copy(_ROOT.parent / ".gitignore", top / ".gitignore")
    product.mkdir(parents=True, exist_ok=True)
    shutil.copy(_ROOT / ".gitignore", product / ".gitignore")


def copy_platform_guard(top: Path) -> Path:
    """Copy ``platform/guard`` under ``top``, the top of a copied checkout; return the copy."""
    target = top / "platform" / "guard"
    target.mkdir(parents=True, exist_ok=True)
    for name in GUARD_FILES:
        shutil.copy(GUARD_DIR / name, target / name)
    return target


def copy_version(top: Path) -> Path:
    """Copy the repository's ``VERSION`` (shared by both products) under ``top``; return the copy."""
    return Path(shutil.copy(_ROOT.parent / "VERSION", top / "VERSION"))


# The files of scripts/lib every script with a deployment needs next to it.
LIB_FILES = (
    "deploy_target.py",
    "kept_resources.py",
    "retained_resources.py",
    # cn_deploy_config.py's two halves: the identity provider deployed with the product, and one that is not.
    "cn_bundled_idp.py",
    "cn_external_idp.py",
)


def copy_guard(lib_dir: Path) -> None:
    """Copy the deployment guard into a copied ``scripts/lib``, and the list it asks to where it looks.

    ``lib_dir`` is ``<product>/scripts/lib``; the list goes next to ``<product>``, as in the checkout.
    """
    lib_dir.mkdir(parents=True, exist_ok=True)
    for name in LIB_FILES:
        shutil.copy(_ROOT / "scripts" / "lib" / name, lib_dir / name)
    copy_platform_guard(lib_dir.parents[2])
    copy_version(lib_dir.parents[2])


def release_commit(repo: Path) -> str:
    """Make ``repo`` a clean git checkout of one commit holding everything in it; return the commit id."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
        ).stdout.strip()

    if not (repo / ".git").exists():
        git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "--allow-empty", "-m", "release")
    return git("rev-parse", "HEAD")


def release_checkout(tmp_path: Path, *more: str) -> tuple[Path, str]:
    """A release checkout holding a copy of ``scripts/``: (the product directory, the commit id).

    ``more`` names further top-level directories to copy (``connectors``). The repository's
    top is one level above the product directory, as in the real one. For a test that runs
    a deploy script as it is: the working tree the tests run in is neither clean nor at a
    known commit.
    """
    top = tmp_path / "checkout"
    product = top / _ROOT.name
    leftovers = shutil.ignore_patterns("__pycache__", "node_modules", "target", "cdk.out")
    for name in ("scripts", *more):
        shutil.copytree(_ROOT / name, product / name, ignore=leftovers)
    copy_platform_guard(top)
    copy_ignore_rules(top, product)
    return product, release_commit(top)
