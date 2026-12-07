"""The first-boot checkout, run for real: the UserData stub's own commands against a
bundle of a local repository laid out like launchpad-coa-cn.

test_ec2_template.py reads the stub as text; this file EXECUTES the section of it that
takes the code — from `REPO=…` to just before `exec bash "$BODY"` — with the template's
substitutions filled in, `/home/ubuntu` pointed at a scratch directory, the two commands
that need root (`runuser`, `install -o ubuntu`) replaced by pass-through fakes and `aws s3
cp` by a copy out of a directory that stands for the artifact bucket. Nothing leaves the
machine.

Needs git >= 2.36 (`sparse-checkout set --no-cone`; a host has 2.43). An older git on PATH
skips the module with the reason.
"""

import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import test_ec2_template as template

MIN_GIT = (2, 36)


def _git_version() -> tuple[int, int]:
    if shutil.which("git") is None:
        return (0, 0)
    out = subprocess.run(["git", "--version"], capture_output=True, text=True).stdout
    match = re.search(r"(\d+)\.(\d+)", out)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


pytestmark = pytest.mark.skipif(
    _git_version() < MIN_GIT,
    reason=f"git {'.'.join(map(str, _git_version()))} on PATH; the host checkout needs "
           f">= {'.'.join(map(str, MIN_GIT))}",
)

# what a release of the integration repository looks like, reduced to one file per place
# the sparse rules care about
TREE = {
    "README.md": "launchpad-coa-cn\n",
    # the product version: the one file of the repository root a host needs — the backend
    # reads it at import and does not start without it
    "VERSION": "1.0.8\n",
    "coa/README.md": "coa\n",
    "coa/infra/app.ts": "// coa\n",
    "tools/check/gates.py": "#!/usr/bin/env python3\n",
    "docs/features.md": "features\n",
    "launchpad/Makefile": "bootstrap:\n",
    "launchpad/README.md": "launchpad\n",
    "launchpad/backend/pyproject.toml": "[project]\n",
    "launchpad/backend/app/main.py": "app = None\n",
    "launchpad/frontend/package.json": "{}\n",
    "launchpad/frontend/src/main.tsx": "export {}\n",
    "launchpad/vendor/wheels/README.md": "vendored\n",
    "launchpad/infra/app.py": "# cdk app\n",
    "launchpad/infra/ec2/bootstrap-host.sh": "#!/bin/bash\n",
    "launchpad/scripts/host-update.sh": "#!/bin/bash\n",
    "launchpad/samples/kb_docs/aurora-deck-overview.md": "# sample\n",
    "launchpad/config/deploy-cn.example.json": "{}\n",
    "launchpad/policy-engine/README.md": "engine\n",
    "launchpad/docs/architecture.md": "docs\n",
    "launchpad/tests/e2e/smoke.spec.ts": "// e2e\n",
}
ON_HOST = sorted(p for p in TREE
                 if p == "VERSION" or (
                     p.startswith("launchpad/")
                     and not p.startswith(("launchpad/docs/", "launchpad/tests/"))))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


BUCKET = "lpcoa-t1-artifacts-000000000000-cn-northwest-1"


def _send_bundle(work: Path, ref: str, bucket: Path) -> str:
    """What `buildhost.py send-bundle` leaves in the artifact bucket for a tag or a branch:
    `bundles/<commit>.bundle` (the whole history) and its checksum. → the commit."""
    commit = _git(work, "rev-parse", f"{ref}^{{commit}}")
    bundle = bucket / "bundles" / f"{commit}.bundle"
    bundle.parent.mkdir(parents=True, exist_ok=True)
    _git(work, "bundle", "create", str(bundle), ref)
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    Path(f"{bundle}.sha256").write_text(f"{digest}  {bundle.name}\n")
    return commit


@pytest.fixture(scope="module")
def remote(tmp_path_factory) -> dict:
    """The operator's repository with three commits — v1.0.8, v1.0.9 (annotated, COA-only
    change) and the tip of `main` (a Launchpad change) — and the artifact bucket with the
    bundle of each."""
    base = tmp_path_factory.mktemp("remote")
    work = base / "work"
    for rel, text in TREE.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_text(text)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "1.0.8")
    _git(work, "tag", "v1.0.8")
    (work / "coa/README.md").write_text("coa 1.0.9\n")
    _git(work, "commit", "-q", "-am", "1.0.9 (coa only)")
    _git(work, "tag", "-a", "v1.0.9", "-m", "annotated")
    (work / "launchpad/backend/app/main.py").write_text("app = 'next'\n")
    _git(work, "commit", "-q", "-am", "launchpad change")
    bucket = base / "bucket"
    return {
        "bucket": bucket, "work": work,
        "v1.0.8": _send_bundle(work, "v1.0.8", bucket),
        "v1.0.9": _send_bundle(work, "v1.0.9", bucket),
        "main": _send_bundle(work, "main", bucket),
    }


def _checkout_section(commit: str, home: Path) -> str:
    """The stub from `REPO=` up to (not including) `exec bash "$BODY"`, as CloudFormation
    would render it, with /home/ubuntu moved to `home`."""
    stub = template._user_data_text()
    section = stub[stub.index("REPO=/home/ubuntu/"):stub.index('exec bash "$BODY"')]
    section = (section.replace("${CodeBucket}", BUCKET).replace("${GitCommit}", commit)
               .replace("${!", "${"))
    assert "${Git" not in section and "${Code" not in section and "${AWS" not in section
    return "set -Eeuo pipefail\numask 022\n" + section.replace("/home/ubuntu", str(home))


def _fakes(base: Path, bucket: Path) -> Path:
    """`runuser -u ubuntu -- cmd…` → `cmd…`; `install … -o ubuntu -g ubuntu …` →
    `install …`; `aws s3 cp [options] s3://<the bucket>/<key> <file>` → a copy of
    `<bucket directory>/<key>`, and a failure for any other bucket or call."""
    fake = base / "fake-bin"
    fake.mkdir(exist_ok=True)
    (fake / "aws").write_text(
        '#!/bin/bash\n[ "$1 $2" = "s3 cp" ] || { echo "aws $*: not expected" >&2; exit 2; }\n'
        'source="${@: -2:1}"; target="${@: -1}"\n'
        f'case "$source" in s3://{BUCKET}/*) ;; *) echo "not this bucket" >&2; exit 1 ;; esac\n'
        f'exec cp "{bucket}/${{source#s3://{BUCKET}/}}" "$target"\n')
    (fake / "runuser").write_text(
        '#!/bin/bash\nwhile [ "$1" != "--" ]; do shift; done\nshift\nexec "$@"\n')
    (fake / "install").write_text(
        '#!/bin/bash\nargs=()\nwhile [ $# -gt 0 ]; do\n'
        '  case "$1" in -o|-g) shift 2 ;; *) args+=("$1"); shift ;; esac\ndone\n'
        'exec /usr/bin/install "${args[@]}"\n')
    for tool in ("runuser", "install", "aws"):
        (fake / tool).chmod(0o755)
    return fake


def _first_boot(
    tmp_path: Path, remote: dict, commit: str,
) -> tuple[subprocess.CompletedProcess, Path]:
    home = tmp_path / "home-ubuntu"
    home.mkdir(exist_ok=True)
    work = tmp_path / "tmp"
    work.mkdir(exist_ok=True)
    env = {**os.environ,
           "PATH": f"{_fakes(tmp_path, remote['bucket'])}{os.pathsep}{os.environ['PATH']}",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
           "GIT_TERMINAL_PROMPT": "0", "TMPDIR": str(work)}
    out = subprocess.run(
        ["bash", "-c", _checkout_section(commit, home) + 'echo "BODY=$BODY"\n'],
        env=env, capture_output=True, text=True, cwd=tmp_path, timeout=600,
    )
    return out, home


def _checked_out(repo: Path) -> list[str]:
    return sorted(str(p.relative_to(repo)) for p in repo.rglob("*")
                  if p.is_file() and ".git" not in p.relative_to(repo).parts)


@pytest.mark.parametrize("release", ["v1.0.8", "v1.0.9", "main"])
def test_first_boot_checks_out_launchpad_only_at_the_named_commit(tmp_path, remote, release):
    """The bundle of a tag, of an annotated tag and of a branch each land the host on the
    commit named, detached, with launchpad/ (minus its docs and tests) and nothing else."""
    expected = remote[release]
    out, home = _first_boot(tmp_path, remote, expected)
    assert out.returncode == 0, out.stderr
    repo = home / "launchpad-coa-cn"
    assert _git(repo, "rev-parse", "HEAD") == expected
    # pinned: no branch is checked out
    assert subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=repo,
                          capture_output=True).returncode != 0
    # exactly the Launchpad tree a host runs — nothing of coa/, tools/, docs/ or the
    # repository's own README, and not launchpad/docs or launchpad/tests
    assert _checked_out(repo) == ON_HOST
    assert sorted(p.name for p in repo.iterdir()) == [".git", "VERSION", "launchpad"]
    # the backend finds the product version where it looks: next to launchpad/
    assert (link_parent := home / "launchpad").resolve().parent == repo
    assert (link_parent.resolve().parent / "VERSION").read_text() == "1.0.8\n"
    # /home/ubuntu/launchpad is the Launchpad root, through the symlink
    link = home / "launchpad"
    assert link.is_symlink() and link.resolve() == (repo / "launchpad").resolve()
    assert out.stdout.strip().endswith(f"BODY={home}/launchpad/infra/ec2/bootstrap-host.sh")
    assert (link / "infra/ec2/bootstrap-host.sh").is_file()
    assert (link / "backend/app/main.py").read_text() == (
        "app = 'next'\n" if release == "main" else "app = None\n")
    # git, asked from the Launchpad root, knows where it is — what host-update.sh relies on
    assert _git(link, "rev-parse", "--show-prefix") == "launchpad/"
    assert _git(link, "rev-parse", "HEAD") == expected
    # the copy of the bundle is gone
    assert list((tmp_path / "tmp").iterdir()) == []


def test_first_boot_leaves_a_whole_repository_with_no_remote(tmp_path, remote):
    out, home = _first_boot(tmp_path, remote, remote["v1.0.9"])
    assert out.returncode == 0, out.stderr
    repo = home / "launchpad-coa-cn"
    # nothing to reach for later: no remote, and no object the history refers to is missing
    # (the sparse rules decide what is written to disk, not what the repository holds)
    assert _git(repo, "remote") == ""
    assert not (repo / ".git" / "shallow").exists()
    assert "?" not in _git(repo, "rev-list", "--objects", "--missing=print", "HEAD")
    assert _git(repo, "cat-file", "-t", f"HEAD:{'coa/README.md'}") == "blob"
    assert _git(repo, "merge-base", "--is-ancestor", remote["v1.0.8"], "HEAD") == ""


def test_a_host_pinned_at_first_boot_moves_to_another_release_and_back(tmp_path, remote):
    """The git half of `host-update.sh --ref --bundle`, on the checkout the stub really
    produces. Forward to a commit, on to a tag, back to the first one — each from the
    bundle that carries it, and the sparse rules hold throughout."""
    out, home = _first_boot(tmp_path, remote, remote["v1.0.8"])
    assert out.returncode == 0, out.stderr
    repo, root = home / "launchpad-coa-cn", home / "launchpad"
    script = (template.TEMPLATE_PATH.parents[2] / "scripts" / "host-update.sh").read_text()
    for needed in ('FETCH_REFSPEC="refs/tags/$REF:refs/tags/$REF"', 'FETCH_REFSPEC="$REF"',
                   'as_owner git fetch "$BUNDLE_FILE" "$FETCH_REFSPEC"',
                   'git -c advice.detachedHead=false checkout --detach "$NEW"'):
        assert needed in script   # the two commands replayed below are the script's own
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def move(release: str, ref: str, refspec: str) -> None:
        bundle = remote["bucket"] / "bundles" / f"{remote[release]}.bundle"
        subprocess.run(["git", "fetch", str(bundle), refspec], cwd=root, env=env, check=True,
                       capture_output=True)
        subprocess.run(["git", "-c", "advice.detachedHead=false", "checkout", "--detach", ref],
                       cwd=root, env=env, check=True, capture_output=True)

    # forward to the commit `main` is on, by its id (what `--ref <commit>` fetches)
    move("main", remote["main"], remote["main"])
    assert _git(root, "rev-parse", "HEAD") == remote["main"]
    assert (root / "backend/app/main.py").read_text() == "app = 'next'\n"
    assert _checked_out(repo) == ON_HOST
    assert _git(root, "diff", "--name-only", "--no-renames", "--relative",
                remote["v1.0.8"], remote["main"]) \
        == "backend/app/main.py"            # coa/README.md changed too: not a Launchpad file
    # the subtree tells a COA-only release from a Launchpad one
    tree = {ref: _git(root, "rev-parse", f"{remote[ref]}:launchpad")
            for ref in ("v1.0.8", "v1.0.9", "main")}
    move("v1.0.9", "refs/tags/v1.0.9", "refs/tags/v1.0.9:refs/tags/v1.0.9")
    assert tree["v1.0.8"] == tree["v1.0.9"] != tree["main"]
    # and back: a rollback is the same two commands with the older tag's bundle
    move("v1.0.8", "refs/tags/v1.0.8", "refs/tags/v1.0.8:refs/tags/v1.0.8")
    assert _git(root, "rev-parse", "HEAD") == remote["v1.0.8"]
    assert (root / "backend/app/main.py").read_text() == "app = None\n"
    assert _checked_out(repo) == ON_HOST
    assert _git(root, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_commit_whose_bundle_was_not_sent_fails_the_boot(tmp_path, remote):
    out, home = _first_boot(tmp_path, remote, "0" * 40)
    assert out.returncode == 1
    assert f"could not copy s3://{BUCKET}/bundles/{'0' * 40}.bundle: send the bundle first" \
        in out.stderr
    assert "BODY=" not in out.stdout                           # never reached the body
    assert not (home / "launchpad-coa-cn").exists() and not (home / "launchpad").exists()


def test_a_bundle_that_does_not_match_its_checksum_is_never_read(tmp_path, remote):
    bucket = tmp_path / "bucket"
    shutil.copytree(remote["bucket"], bucket)
    commit = remote["v1.0.8"]
    with (bucket / "bundles" / f"{commit}.bundle").open("ab") as damaged:
        damaged.write(b"x")
    out, home = _first_boot(tmp_path, {**remote, "bucket": bucket}, commit)
    assert out.returncode == 1
    assert "the checksum sent with it says" in out.stderr
    assert not (home / "launchpad-coa-cn").exists()


def test_a_bundle_filed_under_another_commit_does_not_pass_for_it(tmp_path, remote):
    """The key names the commit; the content decides. A bundle of v1.0.8 put where the
    bundle of another commit belongs (checksum and all) carries no such commit."""
    bucket = tmp_path / "bucket"
    (bucket / "bundles").mkdir(parents=True)
    wrong = "1" * 40
    source = remote["bucket"] / "bundles" / f"{remote['v1.0.8']}.bundle"
    shutil.copy(source, bucket / "bundles" / f"{wrong}.bundle")
    shutil.copy(f"{source}.sha256", bucket / "bundles" / f"{wrong}.bundle.sha256")
    out, home = _first_boot(tmp_path, {**remote, "bucket": bucket}, wrong)
    assert out.returncode != 0
    assert "BODY=" not in out.stdout and not (home / "launchpad").exists()


def test_root_can_read_the_commit_through_the_symlink_once_the_top_level_is_safe(
        tmp_path, remote):
    """scripts/install_policy_host.sh and scripts/verify_deployment_host.py run as root and
    ask the ubuntu-owned checkout for its commit with
    `git -c safe.directory=/home/ubuntu/launchpad -C /home/ubuntu/launchpad rev-parse HEAD`.
    git trusts a repository by its top level, and that path is a subdirectory of it —
    so the body lists the top level system-wide. Both halves are run here with git's own
    switch for "this repository belongs to someone else"."""
    out, home = _first_boot(tmp_path, remote, remote["v1.0.8"])
    assert out.returncode == 0, out.stderr
    link = home / "launchpad"
    system_config = tmp_path / "gitconfig-system"
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": str(system_config),
           "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1"}
    as_the_scripts_ask = ["git", "-c", f"safe.directory={link}", "-C", str(link),
                          "rev-parse", "HEAD"]
    refused = subprocess.run(as_the_scripts_ask, env=env, capture_output=True, text=True)
    assert refused.returncode != 0 and "dubious ownership" in refused.stderr
    assert str(home / "launchpad-coa-cn") in refused.stderr     # it is the TOP LEVEL git names

    # the body's own lines, with /home/ubuntu moved to the scratch home
    body = template._script_text()
    start = body.index("git config --system --get-all safe.directory")
    end = body.index("\n", body.index("|| git config --system --add safe.directory", start))
    lines = body[start:end].replace("/home/ubuntu", str(home))
    for _ in range(2):   # idempotent: a second run adds nothing
        done = subprocess.run(["bash", "-euo", "pipefail", "-c", lines], env=env,
                              capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
    listed = subprocess.run(["git", "config", "--system", "--get-all", "safe.directory"],
                            env=env, capture_output=True, text=True).stdout.split()
    assert listed == [str(home / "launchpad-coa-cn")]

    accepted = subprocess.run(as_the_scripts_ask, env=env, capture_output=True, text=True)
    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stdout.strip() == remote["v1.0.8"]
