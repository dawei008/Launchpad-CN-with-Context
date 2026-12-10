"""scripts/host-update.sh, run for real — not `--dry-run`.

test_host_update_script.py reads the PLAN a dry run prints. A dry run fetches nothing, checks
nothing out and writes nothing, so it cannot test what only happens in a real run:
resolving a ref after the fetch, the detached checkout, the working tree after a rollback,
the files the script writes, and which root-run commands are really issued. This file runs
the script end to end against a local repository laid out like launchpad-coa-cn, whose
releases reach the host the way they do for real: as git bundles.

How, without root or a host:

- `unshare -r` gives the script uid 0 inside an unprivileged user namespace. This user's files
  appear owned by root there, so the checkout owner IS the caller and every `as_owner` /
  `as_owner_env` call runs directly — the script's own branch for that case. Nothing gains a
  real privilege; where user namespaces are unavailable the module is skipped with the reason.
- everything that would touch the machine or AWS is a logging fake on PATH (`uv`, `npm`,
  `systemctl`, `journalctl`, `curl`, `cdk`, `aws`, `make`, `sleep`); git is the real one.
- the env file, nginx site, systemd directory and owner home are scratch paths.
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest

LAUNCHPAD = Path(__file__).parents[2]
SCRIPT = LAUNCHPAD / "scripts" / "host-update.sh"
CDK_LIB = LAUNCHPAD / "infra" / "ec2" / "cdk-cli.sh"
NGINX_LIB = LAUNCHPAD / "infra" / "ec2" / "nginx-site.sh"
_PIN = re.search(r"^LAUNCHPAD_CDK_CLI_VERSION=(\S+)$", CDK_LIB.read_text(), re.M)
assert _PIN, "infra/ec2/cdk-cli.sh does not define LAUNCHPAD_CDK_CLI_VERSION"
CDK_PIN = _PIN.group(1)
# What the fake `aws` answers the preflight's one read of the host state stack (the
# environment of these hosts is v3): the permissions boundary the release's roles carry.
ROLE_BOUNDARY = "arn:aws-cn:iam::111122223333:policy/launchpad-role-boundary-v3"
STATE_STACK_ANSWER = (
    'if [ "$1 $2" = "cloudformation describe-stacks" ]; then '
    f'echo "{ROLE_BOUNDARY}"; exit 0; fi\n'
)


def _userns_available() -> bool:
    if shutil.which("unshare") is None:
        return False
    probe = subprocess.run(["unshare", "-r", "id", "-u"], capture_output=True, text=True)
    return probe.returncode == 0 and probe.stdout.strip() == "0"


pytestmark = pytest.mark.skipif(
    not _userns_available(),
    reason="`unshare -r` (an unprivileged user namespace) is not available here; the real "
           "run of host-update.sh needs uid 0",
)


# The policy engine as the script sees it: the version the checkout is written for, and the
# installer the checkout brings. The installer here is a stand-in for
# policy-engine/packaging/install.sh (which needs systemd and the host's network): it logs
# its arguments and puts the artifact's binary where this scratch host keeps its engine.
ENGINE_CARGO = "launchpad/policy-engine/crates/lp-policy-engine/Cargo.toml"
ENGINE_INSTALLER = """#!/usr/bin/env bash
set -euo pipefail
echo "install.sh $*" >> "$HOST_UPDATE_TEST_CALLS"
tarball=""
while [ $# -gt 0 ]; do
  case "$1" in --tarball) tarball="$2"; shift 2 ;; *) shift ;; esac
done
stage="$(mktemp -d)"
tar -C "$stage" --no-same-owner -xzf "$tarball"   # (uid 0 here is a user namespace's)
install -m 0755 "$stage/bin/launchpad-policy-engine" "$LAUNCHPAD_POLICY_ENGINE_INSTALLED"
rm -rf "$stage"
# as the real installer: the binary is in place before the key is fetched and the shards
# are restarted one by one — a failure there leaves the new file and the old processes
[ "${ENGINE_INSTALL_FAILS:-0}" = 0 ] || { echo "shard 0 did not become ready" >&2; exit 1; }
"""
ENGINE_KEY_URI = "s3://launchpad-artifacts-v3/policy/gateway/gw-0123456789/engine-key"


def _engine_cargo(version: str) -> str:
    return f'[package]\nname = "lp-policy-engine"\nversion = "{version}"\nedition = "2024"\n'


def _engine_binary(version: str) -> str:
    """What stands for an engine binary of `version` on a scratch host."""
    return ('#!/bin/bash\n[ "$1" = version ] || exit 2\n'
            f"""echo '{{"engine":"{version}","dogwood_local_engine":"1.1.1"}}'\n""")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _bundle(repository: Path, ref: str, into: Path) -> Path:
    """What `buildhost.py send-bundle` puts into the artifact bucket for `ref` (a tag or a
    branch of `repository`): the full bundle, named after its commit, and its checksum."""
    into.mkdir(parents=True, exist_ok=True)
    commit = _git(repository, "rev-parse", f"{ref}^{{commit}}")
    bundle = into / f"{commit}.bundle"
    _git(repository, "bundle", "create", str(bundle), ref)
    digest = hashlib.sha256(bundle.read_bytes()).hexdigest()
    Path(f"{bundle}.sha256").write_text(f"{digest}  {bundle.name}\n")
    return bundle


def _write(base: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)


@pytest.fixture(scope="module")
def origin(tmp_path_factory) -> dict:
    """The repository the operator has (`bare`), with four releases on `main`:
    v1.0.8 — the base; v1.0.9 (annotated) — only coa/ changed;
    v1.0.10 — Launchpad changed: backend, frontend, one CDK-owned file, and the policy engine
    (0.1.0 -> 0.2.0);
    v1.0.11 — only coa/ changed again."""
    base = tmp_path_factory.mktemp("origin")
    work = base / "work"
    _write(work, {
        "README.md": "launchpad-coa-cn\n",
        "coa/README.md": "coa 1.0.8\n",
        "launchpad/.gitignore": "data/\nfrontend/dist/\nfrontend/node_modules/\n",
        "launchpad/backend/uv.lock": "backend lock\n",
        "launchpad/backend/app.py": "VERSION = '1.0.8'\n",
        "launchpad/infra/uv.lock": "infra lock\n",
        "launchpad/infra/stacks/base_stack.py": "# stack 1.0.8\n",
        "launchpad/frontend/package.json": "{}\n",
        "launchpad/frontend/src/main.tsx": "// ui 1.0.8\n",
        ENGINE_CARGO: _engine_cargo("0.1.0"),
        "launchpad/policy-engine/packaging/install.sh": ENGINE_INSTALLER,
    })
    (work / "launchpad" / "infra" / "ec2").mkdir(parents=True)
    for lib in (CDK_LIB, NGINX_LIB):
        shutil.copy2(lib, work / "launchpad" / "infra" / "ec2" / lib.name)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "1.0.8")
    _git(work, "tag", "v1.0.8")
    (work / "coa/README.md").write_text("coa 1.0.9\n")
    _git(work, "commit", "-q", "-am", "1.0.9: coa only")
    _git(work, "tag", "-a", "v1.0.9", "-m", "annotated release tag")
    _write(work, {
        "launchpad/backend/app.py": "VERSION = '1.0.10'\n",
        "launchpad/frontend/src/main.tsx": "// ui 1.0.10\n",
        "launchpad/infra/stacks/base_stack.py": "# stack 1.0.10\n",
        ENGINE_CARGO: _engine_cargo("0.2.0"),   # … and its policy engine
    })
    _git(work, "commit", "-q", "-am", "1.0.10: launchpad")
    _git(work, "tag", "v1.0.10")
    (work / "coa/README.md").write_text("coa 1.0.11\n")
    _git(work, "commit", "-q", "-am", "1.0.11: coa only")
    _git(work, "tag", "v1.0.11")
    bare = base / "origin.git"
    _git(base, "clone", "-q", "--bare", str(work), str(bare))
    return {
        "bare": bare, "work": work,
        "v1.0.8": _git(work, "rev-parse", "v1.0.8"),
        "v1.0.9": _git(work, "rev-parse", "v1.0.9^{commit}"),
        "v1.0.10": _git(work, "rev-parse", "v1.0.10"),
        "v1.0.11": _git(work, "rev-parse", "v1.0.11"),
    }


class Host:
    """A scratch host: the checkout as the first boot leaves it (the bundle of one release
    fetched, detached HEAD, no remote), the copy of the script outside it, and the fakes."""

    def __init__(self, base: Path, origin: dict, at: str = "v1.0.8"):
        self.base, self.origin = base, origin
        self.top = base / "home" / "launchpad-coa-cn"
        self.top.mkdir(parents=True)
        _git(self.top, "init", "-q", "-b", "main")
        first = _bundle(origin["bare"], at, base / "first-boot")
        _git(self.top, "fetch", "-q", str(first), first.stem)
        _git(self.top, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach",
             first.stem)
        # /home/ubuntu/launchpad -> /home/ubuntu/launchpad-coa-cn/launchpad
        self.root = base / "home" / "launchpad"
        self.root.symlink_to(self.top / "launchpad")
        (self.root / "data").mkdir()
        self.calls_file = base / "calls"
        self.calls_file.write_text("")
        self.bin = base / "bin"
        self.bin.mkdir()
        self.cdk_version_file = base / "cdk-version"
        self.cdk_version_file.write_text(f"{CDK_PIN} (build fake)\n")
        for tool, body in {
            "uv": "exit 0",
            # `npm run build` makes dist/; a global install of the CDK CLI "installs" it
            "npm": ('if [ "$1" = run ]; then mkdir -p dist; fi\n'
                    'case "$*" in *"install --global"*aws-cdk@*) '
                    'echo "${@: -1}" | sed "s/aws-cdk@//; s/$/ (build fake)/" '
                    f'> "{self.cdk_version_file}";; esac\n'
                    "exit 0"),
            "systemctl": "exit 0", "journalctl": "exit 0", "curl": "exit 0", "make": "exit 0",
            "sleep": "exit 0",
            "cdk": f'if [ "$1" = --version ]; then cat "{self.cdk_version_file}"; fi; exit 0',
            "aws": f'{STATE_STACK_ANSWER}'
                   'if [ "$1 $2" = "ssm get-parameter" ]; then echo 33; fi; exit 0',
        }.items():
            self.fake(tool, body)
        self.env_file = base / "launchpad-env"
        self.env_file.write_text(
            "LAUNCHPAD_ENV_NAME=v3\nLAUNCHPAD_REGION=cn-northwest-1\nAWS_REGION=cn-northwest-1\n"
            "LAUNCHPAD_PUBLIC_BASE_URL=https://launchpad.internal:8443\n")
        # scratch paths, absent until a test writes them (never this machine's /etc): the
        # unit directory, and the entry CA the backend reads at every call
        self.ca_file = base / "entry-ca.pem"
        self.systemd = base / "no-systemd"
        # where this host's policy engine is installed — absent: a host without one
        self.engine = base / "opt" / "launchpad-policy-engine" / "bin" / "launchpad-policy-engine"
        self.engine_env = base / "etc" / "launchpad-policy-engine" / "engine.env"
        # copy-then-run (deploy.md §8.1): the executing file is never inside the checkout
        self.script = base / "host-update-copy.sh"
        shutil.copy2(SCRIPT, self.script)

    def fake(self, tool: str, body: str) -> None:
        path = self.bin / tool
        path.write_text(f'#!/bin/bash\necho "{tool} $*" >> "{self.calls_file}"\n{body}\n')
        path.chmod(0o755)

    def bundle(self, *flags: str) -> Path:
        """The bundle an operator would have sent for this update: of the tag or branch the
        flags name — of `main` for a commit id, and for a ref the repository does not have
        (a bundle that does not carry what was asked for)."""
        named = dict(zip(flags, flags[1:], strict=False))
        ref = named.get("--ref") or named.get("--branch") or "main"
        known = _git(self.origin["bare"], "for-each-ref", "--format=%(refname:short)").split()
        return _bundle(self.origin["bare"], ref if ref in known else "main",
                       self.base / "sent")

    def update(self, *flags: str, env: dict | None = None,
               umask: int | None = None) -> subprocess.CompletedProcess:
        if "--bundle" not in flags:
            flags = (*flags, "--bundle", str(self.bundle(*flags)))
        self.calls_file.write_text("")
        caller = (lambda: os.umask(umask)) if umask is not None else None
        home = self.base / "owner-home"
        home.mkdir(exist_ok=True)
        env = {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "UV": str(self.bin / "uv"),
            "LAUNCHPAD_ENV_FILE": str(self.env_file),
            "LAUNCHPAD_OWNER_HOME": str(home),
            "LAUNCHPAD_NGINX_SITE": str(self.base / "no-nginx" / "launchpad"),
            "LAUNCHPAD_SYSTEMD_DIR": str(self.systemd),
            "LAUNCHPAD_ENTRY_CA_FILE": str(self.ca_file),
            "LAUNCHPAD_POLICY_ENGINE_INSTALLED": str(self.engine),
            "LAUNCHPAD_POLICY_ENGINE_ENV": str(self.engine_env),
            "HOST_UPDATE_TEST_CALLS": str(self.calls_file),
            "LAUNCHPAD_HEALTH_TIMEOUT": "5",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
            **(env or {}),
        }
        return subprocess.run(
            ["unshare", "-r", "bash", str(self.script), "--root", str(self.root), *flags],
            env=env, capture_output=True, text=True, cwd=self.base, timeout=300, preexec_fn=caller,
        )

    def calls(self) -> list[str]:
        return self.calls_file.read_text().splitlines()

    def install_engine(self, version: str, shards: int | None = None) -> None:
        """The host as scripts/install_policy_host.sh left it: an engine of `version`."""
        self.engine.parent.mkdir(parents=True, exist_ok=True)
        self.engine.write_text(_engine_binary(version))
        self.engine.chmod(0o755)
        if shards is not None:
            self.engine_env.parent.mkdir(parents=True, exist_ok=True)
            self.engine_env.write_text(f"LP_ENGINE_SHARDS={shards}\n")
        # the hub's settings name the bucket and the gateway the engine key is kept under
        self.fake("uv", f'case "$*" in *engine-key*) echo "{ENGINE_KEY_URI}";; esac\nexit 0')

    def engine_version(self) -> str:
        out = subprocess.run([str(self.engine), "version"], capture_output=True, text=True)
        return json.loads(out.stdout)["engine"]

    def artifact(self, version: str, name: str | None = None) -> tuple[Path, str]:
        """An engine artifact of `version` as build-artifact.sh names and lays it out, and
        its sha256."""
        stage = self.base / f"artifact-{version}"
        (stage / "bin").mkdir(parents=True, exist_ok=True)
        (stage / "bin" / "launchpad-policy-engine").write_text(_engine_binary(version))
        (stage / "bin" / "launchpad-policy-engine").chmod(0o755)
        path = self.base / (name or f"launchpad-policy-engine-{version}-aarch64.tar.gz")
        with tarfile.open(path, "w:gz") as tar:
            tar.add(stage / "bin", arcname="bin")
        return path, hashlib.sha256(path.read_bytes()).hexdigest()

    def head(self) -> str:
        return _git(self.top, "rev-parse", "HEAD")

    def detached(self) -> bool:
        return subprocess.run(["git", "symbolic-ref", "-q", "HEAD"], cwd=self.top,
                              capture_output=True).returncode != 0

    def read(self, rel: str) -> str:
        return (self.root / rel).read_text()

    def build_info(self) -> dict:
        return json.loads(self.read("data/build-info.json"))

    def subtree(self, commit: str) -> str:
        return _git(self.top, "rev-parse", f"{commit}:launchpad")

    def backend_record(self) -> list[str] | None:
        """What the script recorded the backend as running — [the Launchpad subtree it was
        last restarted on, the digest of what it read when it started] — or None while
        nothing is recorded."""
        record = self.root / "data" / "backend-tree"
        return record.read_text().split() if record.exists() else None

    def backend_tree(self) -> str | None:
        record = self.backend_record()
        return record[0] if record else None

    def restarts(self) -> list[str]:
        return [call for call in self.calls() if call.startswith("systemctl restart")]


@pytest.fixture
def host(tmp_path, origin) -> Host:
    return Host(tmp_path, origin)


def _summary(out: subprocess.CompletedProcess) -> str:
    return next(line for line in out.stdout.splitlines() if line.startswith("══ host-update done"))


# ── a pinned host ─────────────────────────────────────────────────────────────────────────


def test_a_pinned_host_refuses_to_guess_its_target(host, origin):
    out = host.update()
    assert out.returncode == 1
    assert "pinned to a commit (detached HEAD)" in out.stderr and "--ref <tag|commit>" in out.stderr
    assert host.head() == origin["v1.0.8"]
    assert host.calls() == []                      # nothing ran, nothing was fetched


def test_the_repository_top_level_is_refused_before_anything_moves(host, origin):
    host.calls_file.write_text("")
    out = subprocess.run(
        ["unshare", "-r", "bash", str(host.script), "--root", str(host.top), "--ref", "v1.0.10",
         "--bundle", str(host.bundle("--ref", "v1.0.10"))],
        capture_output=True, text=True, cwd=host.base,
        env={"PATH": f"{host.bin}{os.pathsep}{os.environ['PATH']}",
             "LAUNCHPAD_ENV_FILE": str(host.env_file)})
    assert out.returncode == 1 and "is not the Launchpad root of a git checkout" in out.stderr
    assert host.head() == origin["v1.0.8"] and host.calls() == []


# ── forwards ──────────────────────────────────────────────────────────────────────────────


def test_ref_to_a_release_that_changed_launchpad(host, origin):
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.10"] and host.detached()
    assert host.read("backend/app.py") == "VERSION = '1.0.10'\n"
    assert "forward: v1.0.10 is ahead of the commit this host was on" in out.stdout
    assert "data/backend-tree" not in out.stdout             # a first-boot host has no record
    # Launchpad's four files (the engine's manifest among them), by their path under the
    # Launchpad root — coa/README.md changed in the same range and is not one of them
    assert f"{origin['v1.0.8']} -> {origin['v1.0.10']} (4 files)" in out.stdout
    # this host has no policy engine: the release's newer one is nothing to install
    assert "policy engine: none installed" in out.stdout
    calls = host.calls()
    assert "npm ci --no-audit --no-fund" in calls and "npm run build" in calls
    assert "systemctl restart launchpad-backend" in calls
    assert calls.index("npm run build") < calls.index("systemctl restart launchpad-backend")
    assert host.read("frontend/dist/.launchpad-build").strip() == origin["v1.0.10"]
    info = host.build_info()
    assert info["sha"] == origin["v1.0.10"] and info["ref"] == "v1.0.10" and info["branch"] == ""
    assert info["tree"] == host.subtree(origin["v1.0.10"])
    assert info["dist_built_from"] == origin["v1.0.10"]
    # the restarted backend answered: 1.0.10's code is on record as what it runs — a file
    # of its owner's only (the digest beside the tree is taken over a file of secrets)
    assert host.backend_tree() == host.subtree(origin["v1.0.10"])
    assert (host.root / "data" / "backend-tree").stat().st_mode & 0o777 == 0o600
    # the CDK-owned file is reported with its Launchpad-relative path and carried over
    assert "WARNING: CDK-owned files changed" in out.stderr
    assert host.read("data/cdk-pending") == (
        f"{origin['v1.0.8']}..{origin['v1.0.10']} infra/stacks/base_stack.py\n")
    assert "· ref v1.0.10 · cdk: pending (1 file — re-run with --with-cdk)" in _summary(out)
    # a plain update never looks at the CDK CLI or the bootstrap stack; its one AWS call
    # is the preflight's read of the state stack's permissions boundary
    assert not [c for c in calls if c.startswith("cdk ")]
    assert [c.split(" --")[0] for c in calls if c.startswith("aws ")] == [
        "aws cloudformation describe-stacks"]
    # ... so the next release, which only changed COA, is the same Launchpad to this host
    out = host.update("--ref", "v1.0.11")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == [] and "launchpad unchanged, not restarted" in _summary(out)


def test_what_the_update_writes_is_readable_by_others_whatever_the_callers_umask(host, origin):
    """Host commands may be started under umask 077: a checkout, a frontend build and
    Lambda packages made that way would be files only their owner can read."""
    out = host.update("--ref", "v1.0.10", umask=0o077)
    assert out.returncode == 0, out.stderr + out.stdout
    for written in ("backend/app.py", "frontend/dist/.launchpad-build"):   # by git, by the script
        assert (host.root / written).stat().st_mode & 0o777 == 0o644, written
    # the one file that is its owner's only stays so
    assert (host.root / "data" / "backend-tree").stat().st_mode & 0o777 == 0o600


def test_ref_to_a_release_that_only_changed_coa_does_not_restart(host, origin):
    # a host whose backend this script restarted on 1.0.8 (it built the bundle then, too)
    assert host.update("--ref", "v1.0.8").returncode == 0
    assert host.restarts() and host.backend_tree() == host.subtree(origin["v1.0.8"])
    stamp = host.root / "frontend" / "dist" / ".launchpad-build"
    assert stamp.read_text().strip() == origin["v1.0.8"]
    (host.root / "frontend" / "node_modules").mkdir()
    out = host.update("--ref", "v1.0.9")                 # an annotated tag
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.9"]               # peeled to its commit
    tree = host.subtree(origin["v1.0.9"])
    assert tree == host.subtree(origin["v1.0.8"])
    assert f"launchpad/ is identical in both commits (tree {tree})" in out.stdout
    calls = host.calls()
    assert not [c for c in calls if c.startswith(("systemctl restart", "npm ", "curl "))], calls
    assert stamp.read_text().strip() == origin["v1.0.8"]  # the bundle is the same bundle
    info = host.build_info()
    assert info["sha"] == origin["v1.0.9"] and info["tree"] == tree
    assert info["dist_built_from"] == origin["v1.0.8"]
    assert "· ref v1.0.9 · launchpad unchanged, not restarted · cdk: no changes" in _summary(out)
    assert host.backend_tree() == tree                    # still what the backend runs


# ── what the backend RUNS, not what this run moved ───────────────────────────────────────
# "The Launchpad subtree is the same in both commits" must not be read as "the
# backend already runs this code". It does not when an earlier update moved the code and
# ended without a restart: the next update, which only changed COA, must not skip the restart
# and report success with the old process still serving. The script records the
# subtree the backend was last restarted on (data/backend-tree, written once the restarted
# backend answered, removed as soon as the checkout holds other code) and skips the restart
# only when that record names the subtree on disk.


def _coa_only_update_restarts(host, origin, out) -> None:
    """`--ref v1.0.11` on a host whose code is 1.0.10 but whose backend is not: restarted."""
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.11"]
    tree = host.subtree(origin["v1.0.11"])
    assert tree == host.subtree(origin["v1.0.10"])        # the update itself moved no code
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert "curl -fsS -o /dev/null http://127.0.0.1:8000/api/health" in host.calls()
    assert (f"launchpad/ is identical in both commits (tree {tree}), but there is no record of "
            "the tree launchpad-backend was last restarted on (data/backend-tree)") in out.stdout
    assert "step 13 restarts" in out.stdout
    assert "launchpad unchanged" not in _summary(out)
    assert host.backend_tree() == tree


def test_a_coa_only_update_restarts_after_an_update_that_ended_with_no_restart(host, origin):
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    out = host.update("--ref", "v1.0.10", "--no-restart")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.read("backend/app.py") == "VERSION = '1.0.10'\n" and host.restarts() == []
    no_restart = out.stdout
    _coa_only_update_restarts(host, origin, host.update("--ref", "v1.0.11"))
    # the run that left the old process on new code said so
    assert ("skipped (--no-restart) — nothing records that launchpad-backend was restarted on "
            f"this code (tree {host.subtree(origin['v1.0.10'])}) and the configuration now on "
            "disk") in no_restart
    # and from here on a COA-only update is the same Launchpad again
    out = host.update("--ref", "v1.0.10")                       # back over the COA change
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == []
    assert "launchpad unchanged, not restarted" in _summary(out)


def test_a_coa_only_update_restarts_after_an_update_a_job_kept_from_restarting(host, origin):
    ledger = host.root / "data" / "launchpad.db"
    [job_id] = _real_ledger(ledger, [("deploy_agent", "succeeded")])
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    flip = host.base / "start-job.py"
    flip.write_text(
        "import sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        "db.execute(\"UPDATE jobs SET status = 'running' WHERE id = ?\", (sys.argv[2],))\n"
        "db.commit()\n")
    host.fake("uv", f'python3 -I "{flip}" "{ledger}" {job_id}\nexit 0')
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 3, out.stdout + out.stderr       # code moved, backend NOT restarted
    assert host.restarts() == [] and host.backend_tree() is None
    # the job finishes, and the next release — COA only — is what the operator runs
    _set_job(ledger, job_id, "succeeded")
    host.fake("uv", "exit 0")
    _coa_only_update_restarts(host, origin, host.update("--ref", "v1.0.11"))


def test_a_coa_only_update_restarts_after_an_update_that_failed_past_the_checkout(host, origin):
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    host.fake("uv", "exit 1")                                 # step 6, after the checkout moved
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1 and "uv sync --frozen failed" in out.stderr
    assert host.head() == origin["v1.0.10"] and host.restarts() == []
    assert host.backend_tree() is None
    host.fake("uv", "exit 0")
    _coa_only_update_restarts(host, origin, host.update("--ref", "v1.0.11"))


def test_the_record_does_not_survive_the_code_moving_away_and_back(host, origin):
    """1.0.8 → 1.0.10 → 1.0.8, neither restarted: the tree on disk is again the one the backend
    was started on, but the process ran while other code was on disk (anything it imported
    late came from there) — it is not known to run 1.0.8 any more."""
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    tree = host.subtree(origin["v1.0.8"])
    assert host.backend_tree() == tree
    assert host.update("--ref", "v1.0.10", "--no-restart").returncode == 0
    assert host.update("--ref", "v1.0.8", "--no-restart").returncode == 0
    assert host.backend_tree() is None
    out = host.update("--ref", "v1.0.9")                       # COA only, from 1.0.8
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert host.backend_tree() == tree


def test_a_host_with_no_record_restarts_once(host, origin):
    """A host without the record, as the first boot leaves it: nobody wrote down what its
    backend runs, so nothing is assumed."""
    assert host.backend_tree() is None
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 0, out.stderr + out.stdout
    tree = host.subtree(origin["v1.0.9"])
    assert (f"launchpad/ is identical in both commits (tree {tree}), but there is no record of "
            "the tree launchpad-backend was last restarted on (data/backend-tree)") in out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert host.backend_tree() == tree


def test_a_backend_that_never_answered_is_not_recorded_as_running_the_code(host, origin):
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    host.fake("curl", "exit 7")
    out = host.update("--ref", "v1.0.10", env={"LAUNCHPAD_HEALTH_TIMEOUT": "0"})
    assert out.returncode == 1 and "backend not healthy after 0s" in out.stderr
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert host.backend_tree() is None
    host.fake("curl", "exit 0")
    _coa_only_update_restarts(host, origin, host.update("--ref", "v1.0.11"))


def test_a_restart_that_does_not_come_up_leaves_no_record_of_the_same_code(host, origin):
    """A re-run in place moves no code; its restart still ends what was known about the
    process. One that never answers must not leave the earlier record saying it runs."""
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    assert host.backend_tree() == host.subtree(origin["v1.0.8"])
    host.fake("curl", "exit 7")
    out = host.update("--ref", "v1.0.8", env={"LAUNCHPAD_HEALTH_TIMEOUT": "0"})
    assert out.returncode == 1 and "backend not healthy after 0s" in out.stderr
    assert host.backend_tree() is None
    host.fake("curl", "exit 0")
    out = host.update("--ref", "v1.0.9")                       # COA only
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]


def test_the_record_goes_before_the_checkout_moves(host, origin):
    """An update that dies in the checkout itself (here: git cannot take its index lock) may
    or may not have moved files — the record is already gone by then, never left to be
    found beside other code."""
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    lock = Path(_git(host.top, "rev-parse", "--absolute-git-dir")) / "index.lock"
    lock.write_text("")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode != 0 and "index.lock" in out.stderr
    assert host.head() == origin["v1.0.8"] and host.restarts() == []
    assert host.backend_tree() is None
    lock.unlink()


def test_a_record_that_cannot_be_removed_stops_the_update_where_it_stands(host, origin):
    """Left beside other code, or across a restart, the record could later pass for what the
    backend runs: the update stops before the checkout, and before the restart."""
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    tree = host.subtree(origin["v1.0.8"])
    host.fake("rm", f'case "$*" in *backend-tree*) exit 1;; esac\nexec {shutil.which("rm")} "$@"')
    out = host.update("--ref", "v1.0.10")                      # would move the code
    assert out.returncode == 1 and "could not remove data/backend-tree" in out.stderr
    assert "this update moves the Launchpad code" in out.stdout
    assert host.head() == origin["v1.0.8"] and host.backend_tree() == tree
    assert not [c for c in host.calls() if c.startswith(("uv ", "npm ", "systemctl restart"))]
    out = host.update("--ref", "v1.0.8")                      # would restart in place
    assert out.returncode == 1 and "could not remove data/backend-tree" in out.stderr
    assert host.restarts() == [] and host.backend_tree() == tree


def test_a_record_that_cannot_be_written_is_a_warning_not_a_failed_update(host, origin):
    host.fake("tee", 'case "$*" in *backend-tree*) cat >/dev/null; exit 1;; esac\n'
                     f'exec {shutil.which("tee")} "$@"')
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert "WARNING: could not write data/backend-tree" in out.stderr
    assert host.backend_tree() is None and _summary(out)
    # the price is one restart at the next update, which only changed COA
    host.fake("tee", f'exec {shutil.which("tee")} "$@"')
    _coa_only_update_restarts(host, origin, host.update("--ref", "v1.0.11"))


# ── … and what it READ when it started ───────────────────────────────────────────────────
# The backend reads its environment file, config/launchpad.yaml and its systemd unit once,
# when it starts. An update that only changed COA but rewrote one of them (step 10 the
# config, step 12b the public origin, step 12c the unit) — or one made after somebody
# edited them — must restart all the same, or the old process keeps the old values. The
# record carries a digest of those files as they were at the restart; any
# difference restarts, whether it is there when the update begins or made by the update.


def _start_inputs(host) -> dict:
    """Give the host every file the backend reads at start, and name a change to each."""
    config = host.root / "config" / "launchpad.yaml"
    config.parent.mkdir(exist_ok=True)
    config.write_text("region: cn-northwest-1\n")
    host.ca_file.write_text("-----BEGIN CERTIFICATE-----\nCA one\n")
    host.systemd.mkdir(exist_ok=True)
    unit = host.systemd / "launchpad-backend.service"
    unit.write_text("[Service]\nExecStart=/usr/local/bin/uv run --frozen uvicorn app.main:app\n")
    dropin = host.systemd / "launchpad-backend.service.d" / "origin.conf"

    def add_dropin() -> None:
        dropin.parent.mkdir()
        dropin.write_text("[Service]\nEnvironment=LAUNCHPAD_PUBLIC_BASE_URL=https://x.example\n")

    def edit_env() -> None:
        with host.env_file.open("a") as fh:
            fh.write("LAUNCHPAD_DISPLAY_TIMEZONE=UTC\n")

    return {
        "env file": edit_env,
        "config": lambda: config.write_text("region: cn-north-1\n"),
        "unit": lambda: unit.write_text(unit.read_text() + "Environment=LAUNCHPAD_X=1\n"),
        "unit drop-in": add_dropin,
        "config removed": config.unlink,
    }


INPUTS_CHANGED = "what launchpad-backend reads when it starts is not what it was restarted with"
SINCE_RESTART = f"{INPUTS_CHANGED} — changed since that restart"
BY_THIS_UPDATE = f"{INPUTS_CHANGED} — changed by this update"


@pytest.mark.parametrize("what", ["env file", "config", "unit", "unit drop-in",
                                  "config removed"])
def test_a_coa_only_update_restarts_when_what_the_backend_reads_at_start_changed(
    host, origin, what
):
    change = _start_inputs(host)[what]
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8, with these
    before = host.backend_record()
    change()                                                  # by hand, between two updates
    out = host.update("--ref", "v1.0.9")                      # COA only
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert SINCE_RESTART in out.stdout and "launchpad unchanged" not in _summary(out)
    # the unit that starts is the one on disk — the one the record will describe
    calls = host.calls()
    assert calls.index("systemctl daemon-reload") < calls.index(
        "systemctl restart launchpad-backend")
    tree, started_with = before
    restarted_tree, restarted_with = host.backend_record()
    assert restarted_tree == tree and restarted_with != started_with
    # nothing changed since: the next COA-only move is the same backend again
    out = host.update("--ref", "v1.0.8")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == [] and "launchpad unchanged, not restarted" in _summary(out)
    assert host.backend_record() == [restarted_tree, restarted_with]


def test_a_coa_only_update_that_rewrites_the_public_origin_itself_restarts(host, origin):
    """Step 12b, in the same run: the address in the env file follows the instance's public
    IPv4 "before the restart" — and then there has to be one."""
    host.env_file.write_text(host.env_file.read_text().replace(
        "https://launchpad.internal:8443", "https://192.0.2.10:8443"))
    first = host.update("--ref", "v1.0.8", env={"LAUNCHPAD_PUBLIC_IP": "192.0.2.10"})
    assert first.returncode == 0 and host.restarts()
    out = host.update("--ref", "v1.0.9", env={"LAUNCHPAD_PUBLIC_IP": "192.0.2.77"})
    assert out.returncode == 0, out.stderr + out.stdout
    assert "https://192.0.2.10:8443 -> https://192.0.2.77:8443" in out.stdout
    assert "LAUNCHPAD_PUBLIC_BASE_URL=https://192.0.2.77:8443" in host.env_file.read_text()
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert BY_THIS_UPDATE in out.stdout and "launchpad unchanged" not in _summary(out)
    # the same address at the next COA-only move: nothing to restart for
    out = host.update("--ref", "v1.0.8", env={"LAUNCHPAD_PUBLIC_IP": "192.0.2.77"})
    assert out.returncode == 0 and host.restarts() == []


def test_a_coa_only_update_whose_bootstrap_rewrites_the_config_restarts(host, origin):
    """Step 10, in the same run: `bootstrap.py --skip-cdk` found a resource id that changed."""
    config = host.root / "config" / "launchpad.yaml"
    config.parent.mkdir()
    config.write_text("gateway_id: gw-1\n")
    assert host.update("--ref", "v1.0.8").returncode == 0 and host.restarts()
    host.fake("uv", f'case "$*" in *bootstrap.py*) echo "gateway_id: gw-2" > "{config}";; esac\n'
                    "exit 0")
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 0, out.stderr + out.stdout
    assert config.read_text() == "gateway_id: gw-2\n"
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert BY_THIS_UPDATE in out.stdout


def test_an_update_that_puts_back_what_the_record_says_still_restarts(host, origin):
    """The backend was started on other values than the record's — by the first boot of a
    new instance on the same data volume, by a reboot, by hand — and this update's step 12b
    happens to rewrite the env file back to the recorded content. Compared only after the
    rewrite, record and disk agree and the process that read the other address is left
    running: the files are compared before anything is rewritten, too."""
    host.env_file.write_text(host.env_file.read_text().replace(
        "https://launchpad.internal:8443", "https://192.0.2.10:8443"))
    first = host.update("--ref", "v1.0.8", env={"LAUNCHPAD_PUBLIC_IP": "192.0.2.10"})
    assert first.returncode == 0 and host.restarts()
    recorded = host.env_file.read_text()
    # another start, on another address (not this script's doing)
    host.env_file.write_text(recorded.replace("192.0.2.10", "198.51.100.7"))
    out = host.update("--ref", "v1.0.9", env={"LAUNCHPAD_PUBLIC_IP": "192.0.2.10"})
    assert out.returncode == 0, out.stderr + out.stdout
    assert "https://198.51.100.7:8443 -> https://192.0.2.10:8443" in out.stdout
    assert host.env_file.read_text() == recorded            # back to what the record says
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert SINCE_RESTART in out.stdout and "launchpad unchanged" not in _summary(out)


def test_a_replaced_entry_ca_needs_no_restart(host, origin):
    """The backend builds its TLS context from the CA file at every call to the provider
    (services/oidc.py): a replaced CA reaches the running process by itself."""
    host.ca_file.write_text("-----BEGIN CERTIFICATE-----\nCA one\n")
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    host.ca_file.write_text("-----BEGIN CERTIFICATE-----\nCA two\n")
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == [] and "launchpad unchanged, not restarted" in _summary(out)


def test_start_inputs_that_cannot_be_read_restart_and_record_nothing(host, origin):
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    (host.root / "config" / "launchpad.yaml").mkdir(parents=True)   # not a file to digest
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert "could not be read — nothing recorded" in out.stderr
    assert host.backend_record() is None and _summary(out)


def test_no_restart_over_changed_start_inputs_leaves_no_record(host, origin):
    change = _start_inputs(host)["env file"]
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    change()
    out = host.update("--ref", "v1.0.9", "--no-restart")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == [] and host.backend_record() is None
    assert SINCE_RESTART in out.stdout
    assert "skipped (--no-restart) — nothing records that launchpad-backend" in out.stdout
    out = host.update("--ref", "v1.0.8")                      # COA only, back
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]


def test_a_record_without_the_digest_of_what_the_backend_read_restarts(host, origin):
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    record = host.root / "data" / "backend-tree"
    record.write_text(host.backend_tree() + "\n")            # the tree alone
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.restarts() == ["systemctl restart launchpad-backend"]
    assert len(host.backend_record()) == 2


def test_a_dry_run_leaves_the_record_alone(host, origin):
    assert host.update("--ref", "v1.0.8").returncode == 0     # restarted on 1.0.8
    tree = host.subtree(origin["v1.0.8"])
    _git(host.top, "fetch", "-q", str(host.bundle("--ref", "v1.0.10")),
         "refs/tags/v1.0.10:refs/tags/v1.0.10")
    out = host.update("--ref", "v1.0.10", "--dry-run")
    assert out.returncode == 0, out.stderr + out.stdout
    plan = out.stdout
    # planned: removed before the checkout moves, written after the restart ...
    assert plan.index("rm -f data/backend-tree") < plan.index("checkout --detach")
    assert re.search(rf"\+ printf {host.subtree(origin['v1.0.10'])} [0-9a-f]{{64}} \| "
                     r"as_owner_env tee data/backend-tree", plan)
    assert host.backend_tree() == tree                        # ... and not done


def test_ref_to_a_full_commit_id(host, origin):
    out = host.update("--ref", origin["v1.0.10"])
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.10"] and host.detached()
    assert host.build_info()["ref"] == origin["v1.0.10"]


def test_branch_fast_forwards_a_pinned_host(host, origin):
    out = host.update("--branch", "main")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.11"]
    assert host.build_info()["branch"] == "main" and host.build_info()["ref"] == ""


# ── and back ──────────────────────────────────────────────────────────────────────────────


def _ledger(path: Path, rows: int) -> None:
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS agents (id INTEGER PRIMARY KEY, name TEXT)")
    db.executemany("INSERT INTO agents (name) VALUES (?)", [("a",)] * rows)
    db.commit()
    db.close()


def _rows(path: Path) -> int:
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT COUNT(*) FROM agents").fetchone()[0]
    finally:
        db.close()


def test_rollback_restores_the_code_and_says_what_it_cannot(host, origin):
    assert host.update("--ref", "v1.0.10").returncode == 0
    ledger = host.root / "data" / "launchpad.db"
    _ledger(ledger, 5)   # rows written by 1.0.10
    before = ledger.read_bytes()
    out = host.update("--ref", "v1.0.8")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.8"] and host.detached()
    assert host.read("backend/app.py") == "VERSION = '1.0.8'\n"
    assert host.read("infra/stacks/base_stack.py") == "# stack 1.0.8\n"
    assert "ROLLBACK: v1.0.8 is BEHIND the commit this host was on" in out.stdout
    assert ("data/launchpad.db keeps every row and schema change the newer version wrote"
            in out.stdout)
    # the ledger is left exactly as it was — and nothing copied it: a rollback is the code's
    assert ledger.read_bytes() == before and _rows(ledger) == 5
    assert "there is no copy of it from before: nothing backs the ledger up" in out.stdout
    assert list((host.root / "data").glob("launchpad.db.bak-*")) == []
    # the bundle built from 1.0.10's frontend/ is rebuilt for 1.0.8
    calls = host.calls()
    assert "npm run build" in calls and "systemctl restart launchpad-backend" in calls
    assert host.read("frontend/dist/.launchpad-build").strip() == origin["v1.0.8"]
    assert host.build_info()["sha"] == origin["v1.0.8"]
    # the stack file went back too, but only a --with-cdk run applies that
    assert "cdk: pending" in _summary(out)
    assert _git(host.root, "status", "--porcelain", "--untracked-files=no") == ""


def test_a_tag_the_bundle_has_on_another_commit_is_refused(tmp_path, origin):
    # an isolated repository: this test rewrites a tag
    bare = tmp_path / "moved.git"
    _git(tmp_path, "clone", "-q", "--bare", str(origin["bare"]), str(bare))
    (tmp_path / "h").mkdir()
    host = Host(tmp_path / "h", {**origin, "bare": bare})
    assert host.update("--ref", "v1.0.9").returncode == 0
    _git(bare, "tag", "-f", "v1.0.9", origin["v1.0.10"])   # "v1.0.9" now means other code
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 1
    assert "does not carry tag v1.0.9 (or git refused it, above)" in out.stderr
    assert "would clobber existing tag" in out.stderr
    assert host.head() == origin["v1.0.9"]                # still on what v1.0.9 WAS
    assert host.read("backend/app.py") == "VERSION = '1.0.8'\n"
    assert "systemctl restart launchpad-backend" not in host.calls()


def test_a_ref_the_bundle_does_not_carry_stops_before_anything_changes(host, origin):
    out = host.update("--ref", "v9.9.9")
    assert out.returncode == 1 and "does not carry tag v9.9.9" in out.stderr
    assert host.head() == origin["v1.0.8"]
    assert not (host.root / "data" / "build-info.json").exists()
    assert not [c for c in host.calls() if c.startswith(("uv ", "npm ", "systemctl "))]


# ── where the code comes from ─────────────────────────────────────────────────────────────


def test_the_bundle_is_copied_from_the_bucket_with_its_checksum(host, origin):
    sent = host.bundle("--ref", "v1.0.10")
    uri = f"s3://lpcoa-v3-artifacts-000000000000-cn-northwest-1/bundles/{sent.name}"
    host.fake("aws", f'{STATE_STACK_ANSWER}'
                     'if [ "$1 $2" = "s3 cp" ]; then\n'
                     f'  case "${{@: -2:1}}" in "{uri}") cp "{sent}" "${{@: -1}}" ;; '
                     f'"{uri}.sha256") cp "{sent}.sha256" "${{@: -1}}" ;; *) exit 1 ;; esac\n'
                     'fi\nexit 0')
    out = host.update("--ref", "v1.0.10", "--bundle", uri)
    assert out.returncode == 0, out.stdout + out.stderr
    assert host.head() == origin["v1.0.10"] and host.detached()
    copies = [c for c in host.calls() if c.startswith("aws s3 cp")]
    assert [c.split()[-2] for c in copies] == [uri, f"{uri}.sha256"]
    assert all("--region cn-northwest-1" in c and "--only-show-errors" in c for c in copies)
    assert f"4/14 fetch tag v1.0.10 from {uri}" in out.stdout


def test_a_bundle_that_is_not_in_the_bucket_stops_before_anything_changes(host, origin):
    uri = "s3://lpcoa-v3-artifacts-000000000000-cn-northwest-1/bundles/never-sent.bundle"
    host.fake("aws", f'{STATE_STACK_ANSWER}if [ "$1 $2" = "s3 cp" ]; then exit 1; fi\nexit 0')
    out = host.update("--ref", "v1.0.10", "--bundle", uri)
    assert out.returncode == 1
    assert f"could not copy {uri} (was it sent? platform/buildhost/buildhost.py send-bundle)" \
        in out.stderr
    assert host.head() == origin["v1.0.8"]
    assert not [c for c in host.calls() if c.startswith(("uv ", "npm ", "systemctl "))]


@pytest.mark.parametrize("damage", ["another digest", "no checksum", "empty checksum"])
def test_a_bundle_that_is_not_the_one_that_was_sent_is_never_read(host, origin, damage):
    sent = host.bundle("--ref", "v1.0.10")
    checksum = Path(f"{sent}.sha256")
    if damage == "another digest":
        checksum.write_text("0" * 64 + f"  {sent.name}\n")
    elif damage == "no checksum":
        checksum.unlink()
    else:
        checksum.write_text("")
    out = host.update("--ref", "v1.0.10", "--bundle", str(sent))
    assert out.returncode == 1 and "nothing was changed" in out.stderr
    assert ("the checksum beside it says" in out.stderr if damage == "another digest"
            else ".sha256 is" in out.stderr)
    assert host.head() == origin["v1.0.8"]
    # git never saw it: the tag it carries is not in the repository
    assert subprocess.run(["git", "rev-parse", "-q", "--verify", "refs/tags/v1.0.10"],
                          cwd=host.top, capture_output=True).returncode != 0


def test_uv_lock_drift_under_the_launchpad_prefix_is_discarded_for_real(host, origin):
    (host.root / "backend" / "uv.lock").write_text("rewritten by a host-side uv sync\n")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr + out.stdout
    assert "discarding uv.lock drift (the committed locks are" in out.stdout
    assert host.read("backend/uv.lock") == "backend lock\n"
    # ...while a real edit under launchpad/ still stops the update
    (host.root / "backend" / "app.py").write_text("hand edit\n")
    out = host.update("--ref", "v1.0.8")
    assert out.returncode == 1 and "local changes besides uv.lock drift" in out.stderr
    assert " M launchpad/backend/app.py" in out.stderr
    assert host.head() == origin["v1.0.10"]


# ── --with-cdk: the pinned CLI, the bootstrap stack read and never bootstrapped ───────────


def test_with_cdk_reads_the_bootstrap_stack_once_and_deploys_with_the_pinned_cli(host):
    out = host.update("--ref", "v1.0.10", "--with-cdk")
    assert out.returncode == 0, out.stderr + out.stdout
    calls = host.calls()
    # the preflight's read of the state stack aside, one read of the bootstrap stack
    aws = [c for c in calls if c.startswith("aws ")
           and not c.startswith("aws cloudformation describe-stacks ")]
    assert aws == ["aws ssm get-parameter --name /cdk-bootstrap/hnb659fds/version "
                   "--region cn-northwest-1 --query Parameter.Value --output text"]
    # `cdk` itself is only ever asked for its version; the deploy runs through `uv run`
    assert {c for c in calls if c.startswith("cdk ")} == {"cdk --version"}
    deploy = [c for c in calls if "cdk deploy" in c]
    assert deploy == ["uv run --frozen cdk deploy --all --require-approval never "
                      "--context env_name=v3"]
    assert not [c for c in calls if "bootstrap aws://" in c or "cdk bootstrap" in c]
    assert not [c for c in calls if "install --global" in c]   # already the pinned CLI
    assert calls.index(aws[0]) < calls.index(deploy[0]) < calls.index(
        "systemctl restart launchpad-backend")
    assert "cdk bootstrap stack: version 33" in out.stdout
    assert not (host.root / "data" / "cdk-pending").exists()
    assert "cdk: deployed (1 file)" in _summary(out)


def test_with_cdk_brings_a_host_with_another_cli_to_the_pin_first(host):
    host.cdk_version_file.write_text("2.9999.0 (build other)\n")
    out = host.update("--ref", "v1.0.10", "--with-cdk")
    assert out.returncode == 0, out.stderr + out.stdout
    calls = host.calls()
    install = f"npm install --global --no-audit --no-fund --cache /root/.npm aws-cdk@{CDK_PIN}"
    assert install in calls
    deploy = next(c for c in calls if "cdk deploy" in c)
    assert calls.index(install) < calls.index(deploy)
    assert f"cdk cli: 2.9999.0 -> {CDK_PIN}" in out.stdout
    assert host.cdk_version_file.read_text().startswith(CDK_PIN)


def test_with_cdk_stops_when_the_install_did_not_produce_the_pin(host):
    host.cdk_version_file.write_text("2.9999.0 (build other)\n")
    host.fake("npm", 'if [ "$1" = run ]; then mkdir -p dist; fi; exit 0')   # installs nothing
    out = host.update("--ref", "v1.0.10", "--with-cdk")
    assert out.returncode == 1
    assert f"the cdk on PATH is still not {CDK_PIN} after the install" in out.stderr
    assert not [c for c in host.calls() if "cdk deploy" in c]


@pytest.mark.parametrize(("aws_body", "said"), [
    ('echo "An error occurred (ParameterNotFound) when calling the GetParameter operation" >&2; '
     "exit 254", "cdk bootstrap stack: NOT FOUND"),
    ("echo 5", "cdk bootstrap stack: version 5, but the Launchpad stacks need 6 or newer"),
])
def test_with_cdk_never_bootstraps_a_missing_or_old_stack(host, aws_body, said):
    host.fake("aws", STATE_STACK_ANSWER + aws_body)
    out = host.update("--ref", "v1.0.10", "--with-cdk")
    assert out.returncode == 1
    assert said in out.stderr
    assert "A Launchpad host never runs `cdk bootstrap`" in out.stderr
    assert "the CDK bootstrap stack check failed for cn-northwest-1 — nothing was deployed" \
        in out.stderr
    calls = host.calls()
    assert not [c for c in calls if "cdk deploy" in c or "bootstrap aws://" in c]
    assert [c for c in calls if c.startswith("cdk ")] == []     # stopped before the CLI check
    assert "systemctl restart launchpad-backend" not in calls


# ── nothing copies the ledger; a run that stops says how far it got ───────────────────────


def test_an_update_takes_no_copy_of_the_ledger_and_installs_no_timer(host, origin):
    """The ledger has no backup (deploy.md §12.3): no copy beside it, nothing uploaded, no
    backup unit written."""
    ledger = host.root / "data" / "launchpad.db"
    _ledger(ledger, 3)
    before = ledger.read_bytes()
    systemd = host.base / "no-systemd"
    systemd.mkdir()
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.10"]
    assert ledger.read_bytes() == before
    assert sorted(p.name for p in (host.root / "data").glob("launchpad.db*")) == ["launchpad.db"]
    assert not [call for call in host.calls() if call.startswith("aws s3 ")]
    assert not [call for call in host.calls() if "host-backup" in call]
    assert list(systemd.iterdir()) == []
    assert "ledger backup" not in out.stdout and "backup timer" not in out.stdout
    assert "STOPPED" not in out.stderr


def _stopped(out: subprocess.CompletedProcess) -> dict[str, str]:
    """The stop report of a failed run: its headline and the three facts it states."""
    lines = out.stderr.splitlines()
    [at] = [i for i, line in enumerate(lines) if line.startswith("══ host-update STOPPED")]
    facts = {"headline": lines[at]}
    for line in lines[at + 1:]:
        key, _, said = line.strip().partition(":")
        if key in ("checkout", "ledger", "backend", "next"):
            facts[key] = said.strip()
    return facts


def test_a_run_that_stops_before_the_bootstrap_says_the_ledger_was_not_touched(host, origin):
    _ledger(host.root / "data" / "launchpad.db", 3)
    host.fake("npm", "exit 1")   # the console's dependencies cannot be installed
    out = host.update("--ref", "v1.0.10")
    assert out.returncode != 0
    said = _stopped(out)
    assert said["headline"].startswith(f"══ host-update STOPPED in step 6 (exit {out.returncode})")
    assert said["checkout"] == (
        f"moved, {origin['v1.0.8']} -> {origin['v1.0.10']} (the new code is on disk)")
    assert said["ledger"] == "not touched by this run"
    assert said["backend"].startswith("launchpad-backend was NOT restarted by this run")
    assert "run the same command again" in said["next"]
    assert "never the ledger" in out.stderr and "deploy.md §12.3" in out.stderr
    assert not [c for c in host.calls() if c.startswith("systemctl restart") or "bootstrap.py" in c]
    assert "══ host-update done" not in out.stdout


def test_a_run_that_stops_in_the_bootstrap_says_the_ledger_is_the_new_codes(host, origin):
    _ledger(host.root / "data" / "launchpad.db", 3)
    host.fake("uv", 'case "$*" in *bootstrap.py*) echo "stage failed" >&2; exit 1;; esac\n'
                    "exit 0")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode != 0
    said = _stopped(out)
    assert said["headline"].startswith("══ host-update STOPPED in step 10 ")
    assert said["checkout"].startswith(f"moved, {origin['v1.0.8']} -> {origin['v1.0.10']}")
    # the new code opened the ledger: said plainly, with no promise of a way back
    assert said["ledger"].startswith("OPENED BY THE NEW CODE in step 10")
    assert "there is no copy of what it was" in said["ledger"]
    assert said["backend"].startswith("launchpad-backend was NOT restarted by this run")
    assert not [c for c in host.calls() if c.startswith("systemctl restart")]
    assert list((host.root / "data").glob("launchpad.db.bak-*")) == []


def test_a_run_whose_backend_does_not_come_back_says_it_was_restarted(host, origin):
    _ledger(host.root / "data" / "launchpad.db", 3)
    host.fake("curl", "exit 7")   # /api/health never answers
    out = host.update("--ref", "v1.0.10")
    assert out.returncode != 0 and "backend not healthy after 5s" in out.stderr
    said = _stopped(out)
    assert said["headline"].startswith("══ host-update STOPPED in step 14 ")
    assert said["ledger"].startswith("OPENED BY THE NEW CODE in step 10")
    assert said["backend"].startswith("launchpad-backend was restarted on the new code")
    assert "systemctl restart launchpad-backend" in host.calls()


# ── jobs a restart would cut short ───────────────────────────────────────────────────────
# A restart can land in the middle of an automatic eval-worker repair. The script
# asks the ledger twice — in the preflight and right
# before the restart — and --interrupt-jobs is the explicit way past the answer.


def _real_ledger(path: Path, jobs: list[tuple[str, str]]) -> list[str]:
    """A ledger with the backend's own schema (the models, not a hand-written table): one
    agent and one job per (type, status). Returns the job ids."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.core.db import Base
    from app.models.ledger import Agent, Job

    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    ids = []
    with Session(engine) as db:
        agent = Agent(workspace_id="default", name="launchpad-eval-worker-v3", method="harness",
                      status="deploying", spec={})
        db.add(agent)
        db.flush()
        for kind, status in jobs:
            payload = {"agent_id": agent.id} if kind == "deploy_agent" else {}
            job = Job(workspace_id="default", type=kind, status=status, payload=payload)
            db.add(job)
            db.flush()
            ids.append(job.id)
        db.commit()
    engine.dispose()
    return ids


def _set_job(path: Path, job_id: str, status: str) -> None:
    db = sqlite3.connect(path)
    db.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, job_id))
    db.commit()
    db.close()


def _moved(host) -> list[str]:
    """The calls that change the host: none of them may appear in a refused update."""
    return [c for c in host.calls()
            if c.startswith(("uv ", "npm ", "aws ", "systemctl restart", "systemctl reload"))]


@pytest.mark.parametrize(("kind", "status"), [
    ("deploy_agent", "running"),        # a deploy or a repair, mid-stage
    ("deploy_agent", "queued"),         # accepted, its thread not started yet
    ("bootstrap_workspace", "running"),
    ("uninstall_system_agent", "running"),
])
def test_a_job_in_flight_stops_the_update_before_anything_changed(host, origin, kind, status):
    ledger = host.root / "data" / "launchpad.db"
    [job_id] = _real_ledger(ledger, [(kind, status)])
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "jobs in flight: 1" in out.stdout
    [line] = [x for x in out.stdout.splitlines() if f"job {job_id}" in x]
    assert line.strip().startswith(f"{kind} · {status}") and " · since 20" in line
    if kind == "deploy_agent":
        assert "· agent launchpad-eval-worker-v3 ·" in line   # which agent, by name
    assert "1 job in flight (listed above)" in out.stderr
    assert "nothing was changed" in out.stderr and "--interrupt-jobs" in out.stderr
    # stopped in the preflight: no fetch, no restart — and the stop report agrees
    assert "3/14 local changes" not in out.stdout
    assert host.head() == origin["v1.0.8"] and _moved(host) == []
    said = _stopped(out)
    assert said["headline"].startswith("══ host-update STOPPED in step 1 (exit 1)")
    assert said["checkout"] == "not moved (the update had not reached the fetch)"
    assert said["ledger"] == "not touched by this run"


def test_finished_jobs_and_short_cleanup_jobs_do_not_stop_an_update(host, origin):
    _real_ledger(host.root / "data" / "launchpad.db", [
        ("deploy_agent", "succeeded"), ("deploy_agent", "failed"),
        ("uninstall_system_agent", "succeeded"),
        # resumed from recorded checkpoints at the next start; not waited for — and a
        # type nothing resumes any more (an older ledger's knowledge-base cleanup)
        ("log_group_settle", "running"), ("kb_cleanup", "queued"),
    ])
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr + out.stdout
    assert out.stdout.count("jobs in flight: none") == 2     # the preflight, and before the restart
    assert "systemctl restart launchpad-backend" in host.calls()
    assert _summary(out)


def test_a_job_that_starts_while_the_update_runs_keeps_the_backend_from_restarting(host, origin):
    ledger = host.root / "data" / "launchpad.db"
    [job_id] = _real_ledger(ledger, [("deploy_agent", "succeeded")])
    # the repair starts during step 6 (the first `uv sync`): after the preflight's question
    flip = host.base / "start-job.py"
    flip.write_text(
        "import sqlite3, sys\n"
        "db = sqlite3.connect(sys.argv[1])\n"
        "db.execute(\"UPDATE jobs SET status = 'running' WHERE id = ?\", (sys.argv[2],))\n"
        "db.commit()\n")
    host.fake("uv", f'python3 -I "{flip}" "{ledger}" {job_id}\nexit 0')
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 3, out.stdout + out.stderr
    assert "jobs in flight: none" in out.stdout and "jobs in flight: 1" in out.stdout
    calls = host.calls()
    assert not [c for c in calls if c.startswith(("systemctl restart", "curl "))], calls
    # everything else of the update happened: the checkout moved, the bundle was built
    assert host.head() == origin["v1.0.10"] and "npm run build" in calls
    assert "NOT restarted — 1 job in flight (listed above)" in out.stderr
    assert "still runs the previous code" in out.stderr and "--interrupt-jobs" in out.stderr
    assert "══ host-update done" not in out.stdout
    [summary] = [x for x in out.stdout.splitlines() if x.startswith("══ host-update incomplete")]
    assert f"{origin['v1.0.8']} -> {origin['v1.0.10']}" in summary
    assert summary.endswith("· backend NOT restarted: 1 job in flight ══")
    assert "STOPPED" not in out.stderr   # exit 3 has its own summary: one account, not two
    # the job finishes; the same command again restarts (the checkout is already there)
    _set_job(ledger, job_id, "succeeded")
    host.fake("uv", "exit 0")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr + out.stdout
    assert "systemctl restart launchpad-backend" in host.calls()
    assert f"{origin['v1.0.10']} -> {origin['v1.0.10']}" in _summary(out)


def test_interrupt_jobs_updates_and_restarts_over_a_job_and_says_so(host, origin):
    [job_id] = _real_ledger(host.root / "data" / "launchpad.db", [("deploy_agent", "running")])
    out = host.update("--ref", "v1.0.10", "--interrupt-jobs")
    assert out.returncode == 0, out.stderr + out.stdout
    assert host.head() == origin["v1.0.10"]
    assert "systemctl restart launchpad-backend" in host.calls()
    # said both times it was asked, with the job named
    assert out.stderr.count("WARNING: --interrupt-jobs — the restart will cut 1 job short") == 2
    assert out.stdout.count(f"job {job_id}") == 2
    assert _summary(out)


def test_no_restart_asks_for_no_jobs(host, origin):
    _real_ledger(host.root / "data" / "launchpad.db", [("deploy_agent", "running")])
    out = host.update("--ref", "v1.0.10", "--no-restart")
    assert out.returncode == 0, out.stderr + out.stdout
    assert "jobs in flight: not asked (--no-restart interrupts nothing)" in out.stdout
    assert "jobs in flight: 1" not in out.stdout
    assert not [c for c in host.calls() if c.startswith("systemctl restart")]


def test_a_ledger_that_cannot_be_asked_is_not_read_as_no_jobs(host, origin):
    ledger = host.root / "data" / "launchpad.db"
    db = sqlite3.connect(ledger)     # a `jobs` table this script cannot read
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT)")
    db.commit()
    db.close()
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "the ledger could not be asked for jobs in flight" in out.stderr
    assert "no such column" in out.stderr and "nothing was changed" in out.stderr
    assert host.head() == origin["v1.0.8"] and _moved(host) == []
    # the explicit way past it
    out = host.update("--ref", "v1.0.10", "--interrupt-jobs")
    assert out.returncode == 0, out.stderr + out.stdout
    assert "going on without knowing" in out.stderr
    assert "systemctl restart launchpad-backend" in host.calls()


def test_the_guarded_job_types_are_the_backends_resumable_staged_jobs():
    """The three names in the script are job types the backend really writes and resumes at
    every start — which is what makes a `running` row of them a live job, not a leftover."""
    import inspect

    from app.deployer import pipeline
    from app.services import workspace_bootstrap
    from app.system_agents import uninstall

    declared = re.search(r"^GUARDED_JOB_TYPES=\(([^)]*)\)$", SCRIPT.read_text(), re.M)
    assert declared, "scripts/host-update.sh does not define GUARDED_JOB_TYPES"
    assert declared.group(1).split() == [
        "deploy_agent", workspace_bootstrap.JOB_TYPE, uninstall.JOB_TYPE]
    resume = inspect.getsource(pipeline.resume_pending_jobs)
    for starter in ('"deploy_agent": start_deploy_async', "workspace_bootstrap.JOB_TYPE:",
                    "system_uninstall.JOB_TYPE:"):
        assert starter in resume
    assert 'type="deploy_agent"' in inspect.getsource(pipeline.create_deployment)


# ── the policy engine moves with the code (an update that republished the ────
#    interceptor and left the engine alone would leave a new interceptor talking to the
#    engine of the release before)


def _engine_calls(host) -> list[str]:
    return [call for call in host.calls() if call.startswith("install.sh ")]


def test_a_release_with_a_newer_engine_is_refused_without_its_artifact(host, origin):
    host.install_engine("0.1.0")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1, out.stdout + out.stderr
    assert "policy engine on this host is 0.1.0" in out.stderr and "0.2.0" in out.stderr
    assert "--engine-artifact" in out.stderr and "--engine-sha256" in out.stderr
    # before the code moved: nothing was built, published or restarted
    assert host.head() == origin["v1.0.8"]
    assert _engine_calls(host) == [] and host.restarts() == []
    assert not [c for c in host.calls() if "bootstrap.py" in c or c.startswith("npm")]
    assert host.engine_version() == "0.1.0"


def test_the_engine_is_installed_before_the_interceptor_is_republished(host, origin):
    host.install_engine("0.1.0", shards=3)
    artifact, sha = host.artifact("0.2.0")
    out = host.update("--ref", "v1.0.10", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha)
    assert out.returncode == 0, out.stdout + out.stderr
    assert host.head() == origin["v1.0.10"] and host.engine_version() == "0.2.0"
    (installed,) = _engine_calls(host)
    # the checkout's own installer, the checked tarball, the key of this gateway, and the
    # number of shards this host already runs
    assert f"--sha256 {sha}" in installed and f"--key-s3-uri {ENGINE_KEY_URI}" in installed
    assert "--shards 3" in installed and "--region cn-northwest-1" in installed
    calls = host.calls()
    bootstrap = next(i for i, c in enumerate(calls) if "bootstrap.py --skip-cdk" in c)
    restart = next(i for i, c in enumerate(calls) if c.startswith("systemctl restart"))
    assert calls.index(installed) < bootstrap < restart, calls
    assert "9a/14 policy engine" in out.stdout
    assert "engine: 0.1.0 -> 0.2.0" in _summary(out)


def test_the_artifact_is_fetched_from_the_bucket_and_checked_before_the_code_moves(host, origin):
    host.install_engine("0.1.0")
    artifact, sha = host.artifact("0.2.0")
    uri = f"s3://launchpad-artifacts-v3/policy-engine/{origin['v1.0.10']}/{artifact.name}"
    host.fake("aws", f'{STATE_STACK_ANSWER}'
                     'if [ "$1 $2" = "ssm get-parameter" ]; then echo 33; fi\n'
                     f'if [ "$1 $2" = "s3 cp" ] && [ "${{@: -2:1}}" = "{uri}" ]; then '
                     f'cp "{artifact}" "${{@: -1}}"; fi\nexit 0')
    out = host.update("--ref", "v1.0.10", "--engine-artifact", uri, "--engine-sha256", sha)
    assert out.returncode == 0, out.stdout + out.stderr
    assert host.engine_version() == "0.2.0"
    (copy,) = [c for c in host.calls() if c.startswith("aws s3 cp") and uri in c]
    assert "--region cn-northwest-1" in copy and "--only-show-errors" in copy
    # another artifact than the one named: refused where the host still runs the old code
    other = Host(host.base / "other", origin)
    other.install_engine("0.1.0")
    out = other.update("--ref", "v1.0.10", "--engine-artifact", str(artifact),
                       "--engine-sha256", "0" * 64)
    assert out.returncode == 1 and "sha256" in out.stderr, out.stdout + out.stderr
    assert other.head() == origin["v1.0.8"] and other.engine_version() == "0.1.0"
    assert _engine_calls(other) == [] and other.restarts() == []


def test_an_artifact_of_another_version_is_refused_before_the_code_moves(host, origin):
    host.install_engine("0.1.0")
    artifact, sha = host.artifact("0.1.0")
    out = host.update("--ref", "v1.0.10", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha)
    assert out.returncode == 1, out.stdout + out.stderr
    assert "launchpad-policy-engine-0.2.0-aarch64.tar.gz" in out.stderr
    assert host.head() == origin["v1.0.8"] and _engine_calls(host) == []
    # the right name on another engine: the installed binary is asked what it is
    artifact, sha = host.artifact("0.1.5", name="launchpad-policy-engine-0.2.0-aarch64.tar.gz")
    out = host.update("--ref", "v1.0.10", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha)
    assert out.returncode == 1, out.stdout + out.stderr
    assert "reports 0.1.5" in out.stderr
    assert not [c for c in host.calls() if "bootstrap.py" in c] and host.restarts() == []
    # The installer finished, so the shards run what the artifact held and the file says
    # so: it is not replaced by the binary from before (that would report an engine the
    # shards no longer run). The next run, without an artifact, is refused on it.
    assert host.engine_version() == "0.1.5" and "put back" not in out.stderr
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1 and "--engine-artifact" in out.stderr, out.stdout + out.stderr
    assert not [c for c in host.calls() if "bootstrap.py" in c]


def test_a_wrong_artifact_over_a_newer_engine_is_not_hidden_by_the_old_file(host, origin):
    """A host on 0.2.0 handed an artifact named for 0.2.0 that holds
    0.1.0: the installer restarts the shards on 0.1.0. Were the 0.2.0 binary put back, the
    next run would read "0.2.0, unchanged" and publish the interceptor over them."""
    host.install_engine("0.2.0")
    host.update("--ref", "v1.0.10")
    artifact, sha = host.artifact("0.1.0", name="launchpad-policy-engine-0.2.0-aarch64.tar.gz")
    out = host.update("--ref", "v1.0.11", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha)
    assert out.returncode == 1 and "reports 0.1.0" in out.stderr, out.stdout + out.stderr
    assert host.engine_version() == "0.1.0"
    assert not [c for c in host.calls() if "bootstrap.py" in c] and host.restarts() == []
    out = host.update("--ref", "v1.0.11")
    assert out.returncode == 1 and "--engine-artifact" in out.stderr, out.stdout + out.stderr
    assert not [c for c in host.calls() if "bootstrap.py" in c] and host.restarts() == []


def test_an_engine_that_does_not_install_stops_the_update_before_the_interceptor(host, origin):
    host.install_engine("0.1.0")
    artifact, sha = host.artifact("0.2.0")
    out = host.update("--ref", "v1.0.10", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha, env={"ENGINE_INSTALL_FAILS": "1"})
    assert out.returncode != 0, out.stdout + out.stderr
    assert len(_engine_calls(host)) == 1
    assert not [c for c in host.calls() if "bootstrap.py" in c] and host.restarts() == []
    # the stop is reported like any other (the artifact's cleanup does not take its place)
    assert "host-update STOPPED in step" in out.stdout + out.stderr
    assert "was NOT restarted by this run" in out.stdout + out.stderr
    # The installer left the new binary in place and old shards running. The update puts
    # the previous binary back, so the file never says more than the shards were restarted
    # on — and the next run, without the artifact, is refused again instead of publishing
    # the interceptor over shards of the old engine
    assert host.engine_version() == "0.1.0"
    assert "put back" in out.stderr
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1 and "--engine-artifact" in out.stderr, out.stdout + out.stderr
    assert not [c for c in host.calls() if "bootstrap.py" in c] and host.restarts() == []


def test_an_update_that_does_not_change_the_engine_leaves_it_alone(host, origin):
    host.install_engine("0.1.0")
    out = host.update("--ref", "v1.0.9")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "policy engine: 0.1.0" in out.stdout and _engine_calls(host) == []
    assert "engine:" not in _summary(out)
    # a host on the newer engine already: the release it is written for needs no artifact
    host.install_engine("0.2.0")
    out = host.update("--ref", "v1.0.11")
    assert out.returncode == 0, out.stdout + out.stderr
    assert _engine_calls(host) == [] and host.engine_version() == "0.2.0"


def test_a_rollback_keeps_the_newer_engine_and_says_so(host, origin):
    """An engine serves the interceptor and the hub of an earlier release (it reads every
    request they send); the other way round is what this step exists to prevent."""
    host.install_engine("0.2.0")
    host.update("--ref", "v1.0.11")
    out = host.update("--ref", "v1.0.8")
    assert out.returncode == 0, out.stdout + out.stderr
    assert host.head() == origin["v1.0.8"] and host.engine_version() == "0.2.0"
    assert "policy engine: 0.2.0 stays" in out.stdout and _engine_calls(host) == []
    # … unless the operator hands over the artifact of that release. The EARLIER engine
    # goes in after the bootstrap has published the earlier interceptor: at no moment does
    # an interceptor run against an engine older than it was written for
    host.update("--ref", "v1.0.11")
    artifact, sha = host.artifact("0.1.0")
    out = host.update("--ref", "v1.0.8", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha)
    assert out.returncode == 0, out.stdout + out.stderr
    assert host.engine_version() == "0.1.0"
    (installed,) = _engine_calls(host)
    calls = host.calls()
    bootstrap = next(i for i, c in enumerate(calls) if "bootstrap.py --skip-cdk" in c)
    restart = next(i for i, c in enumerate(calls) if c.startswith("systemctl restart"))
    assert bootstrap < calls.index(installed) < restart, calls
    assert "10a/14 policy engine" in out.stdout and "engine: 0.2.0 -> 0.1.0" in _summary(out)


def test_a_bootstrap_that_fails_leaves_the_newer_engine_in_place(host, origin):
    host.install_engine("0.2.0")
    host.update("--ref", "v1.0.11")
    artifact, sha = host.artifact("0.1.0")
    host.fake("uv", f'case "$*" in *engine-key*) echo "{ENGINE_KEY_URI}";; '
                    '*bootstrap.py*) exit 1;; esac\nexit 0')
    scratch = host.base / "tmp"   # this run's own temporary directory
    scratch.mkdir()
    out = host.update("--ref", "v1.0.8", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha, env={"TMPDIR": str(scratch)})
    assert out.returncode != 0, out.stdout + out.stderr
    assert _engine_calls(host) == [] and host.engine_version() == "0.2.0"
    said = out.stdout + out.stderr
    assert "host-update STOPPED in step" in said and "OPENED BY THE NEW CODE" in said
    # the fetched artifact does not stay behind
    assert not list(scratch.glob("*/launchpad-policy-engine-*")), list(scratch.iterdir())


@pytest.mark.parametrize("version", ["0.2.0-rc1", "0.2", "v0.2.0", "0.2.0.1"])
def test_an_engine_whose_version_is_no_release_number_stops_the_update(host, origin, version):
    """`0.2.0-rc1` sorts after `0.2.0`: compared as it is, a pre-release would pass for the
    newer engine."""
    host.install_engine(version)
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1 and "release version" in out.stderr, out.stdout + out.stderr
    assert host.head() == origin["v1.0.8"] and host.restarts() == []


def test_a_host_without_an_engine_takes_no_artifact(host, origin):
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "policy engine: none installed" in out.stdout and _engine_calls(host) == []
    artifact, sha = host.artifact("0.2.0")
    out = host.update("--ref", "v1.0.11", "--engine-artifact", str(artifact),
                      "--engine-sha256", sha)
    assert out.returncode == 1 and "install_policy_host.sh" in out.stderr, out.stderr
    assert host.head() == origin["v1.0.10"]


@pytest.mark.parametrize("flags, said", [
    (("--engine-artifact", "/tmp/a.tar.gz"), "--engine-sha256"),
    (("--engine-sha256", "0" * 64), "--engine-artifact"),
    (("--engine-artifact", "/tmp/a.tar.gz", "--engine-sha256", "abc"), "64 hex"),
    (("--engine-artifact", "/tmp/a.tar.gz", "--engine-sha256", "G" * 64), "64 hex"),
])
def test_the_artifact_and_its_checksum_come_together(host, origin, flags, said):
    host.install_engine("0.1.0")
    out = host.update("--ref", "v1.0.10", *flags)
    assert out.returncode == 2 and said in out.stderr, out.stdout + out.stderr
    assert host.head() == origin["v1.0.8"] and host.calls() == []


def test_an_engine_that_does_not_say_its_version_stops_the_update(host, origin):
    host.install_engine("0.1.0")
    host.engine.write_text("#!/bin/bash\nexit 1\n")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1 and "version" in out.stderr, out.stdout + out.stderr
    assert host.head() == origin["v1.0.8"]


# ─── the permissions boundary the release's roles carry ────────────────────────────


def test_the_update_reads_the_state_stacks_permissions_boundary_before_anything_changes(
    host, origin,
):
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stderr
    assert ("role boundary: launchpad-role-boundary-v3 (the host state stack's; read only)"
            in out.stdout)
    [read] = [c for c in host.calls() if c.startswith("aws cloudformation")]
    assert "describe-stacks --stack-name launchpad-cn-host-state-v3" in read
    assert "--region cn-northwest-1" in read and "RoleBoundaryArn" in read
    # asked before the fetch and everything after it
    calls = host.calls()
    assert calls.index(read) < min(
        i for i, call in enumerate(calls) if call.startswith(("uv ", "npm ", "aws s3")))


NO_BOUNDARY = ("role boundary: launchpad-cn-host-state-v3 has no RoleBoundaryArn output naming "
               "this environment's permissions boundary\n")


@pytest.mark.parametrize(("answer", "said"), [
    # a state stack without the boundary: the query finds no such output
    ('if [ "$1 $2" = "cloudformation describe-stacks" ]; then echo None; exit 0; fi\n',
     NO_BOUNDARY),
    ('if [ "$1 $2" = "cloudformation describe-stacks" ]; then exit 0; fi\n',
     NO_BOUNDARY),
    # another environment's policy is not this one's
    ('if [ "$1 $2" = "cloudformation describe-stacks" ]; then '
     'echo "arn:aws-cn:iam::111122223333:policy/launchpad-role-boundary-zz"; exit 0; fi\n',
     NO_BOUNDARY),
    ('if [ "$1 $2" = "cloudformation describe-stacks" ]; then '
     'echo "An error occurred (ValidationError): Stack does not exist" >&2; exit 254; fi\n',
     "could not read the outputs of launchpad-cn-host-state-v3"),
])
def test_a_host_whose_state_stack_has_no_boundary_is_not_updated(host, origin, answer, said):
    """The new back end names the boundary in every CreateRole. Without the policy every
    new Agent fails at its role — so the update stops in the preflight, with the checkout,
    the ledger and the running back end untouched, and says what to do first."""
    before = host.head()
    host.fake("aws", answer + "exit 0")
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1
    assert said in out.stderr
    assert "nothing was changed" in out.stderr
    assert "host_stack_update.py apply --config C --state S --stack state" in out.stderr
    assert "role_boundary.py apply --env v3" in out.stderr
    assert host.head() == before
    assert not [c for c in host.calls() if c.startswith(("uv ", "npm ", "systemctl restart"))]


# ─── where the policy interceptor is attached ──────────────────────────────────────

INTERCEPTOR_ON = "policy_gateway_interceptor: true\n"
#: as `yaml.safe_dump` writes the two settings (the deployment and
#: scripts/host_interceptor_network.py both write the file that way)
INTERCEPTOR_NETWORK = (
    "policy_interceptor_security_group_id: sg-0cccccccccccccccc\n"
    "policy_interceptor_subnet_ids:\n- subnet-0aaaaaaaaaaaaaaaa\n- subnet-0bbbbbbbbbbbbbbbb\n"
)


def _settings(host, text: str) -> None:
    config = host.root / "config" / "launchpad.yaml"
    config.parent.mkdir(exist_ok=True)
    config.write_text("env_name: v3\n" + text + "region: cn-northwest-1\n")


@pytest.mark.parametrize(("settings", "missing"), [
    (INTERCEPTOR_ON, "policy_interceptor_subnet_ids and policy_interceptor_security_group_id"),
    (INTERCEPTOR_ON + "policy_interceptor_security_group_id: sg-0cccccccccccccccc\n",
     "policy_interceptor_subnet_ids"),
    (INTERCEPTOR_ON + "policy_interceptor_subnet_ids:\n- subnet-0aaaaaaaaaaaaaaaa\n"
     "- subnet-0bbbbbbbbbbbbbbbb\n", "policy_interceptor_security_group_id"),
    # one subnet is not the two the function runs in
    (INTERCEPTOR_ON + "policy_interceptor_security_group_id: sg-0cccccccccccccccc\n"
     "policy_interceptor_subnet_ids:\n- subnet-0aaaaaaaaaaaaaaaa\n",
     "policy_interceptor_subnet_ids"),
    # an empty list, as a host that never had the settings would not even write
    (INTERCEPTOR_ON + "policy_interceptor_security_group_id: ''\n"
     "policy_interceptor_subnet_ids: []\n",
     "policy_interceptor_subnet_ids and policy_interceptor_security_group_id"),
])
def test_a_host_that_does_not_say_where_its_interceptor_goes_is_not_updated(
    host, origin, settings, missing,
):
    """The interceptor is attached where two settings say; nothing is looked up by tag.
    On a host without the two settings the bootstrap would leave the function as it was
    last published, under a hub that moved on. The update stops in
    the preflight — checkout, ledger and the running back end untouched — and names the
    command that writes both from the host stack's outputs."""
    _settings(host, settings)
    before = host.head()
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 1, out.stdout + out.stderr
    assert f"interceptor network: config/launchpad.yaml does not name {missing}" in out.stderr
    assert "nothing was changed" in out.stderr
    assert "scripts/host_interceptor_network.py apply --config C --state S" in out.stderr
    assert host.head() == before
    assert not [c for c in host.calls() if c.startswith(("uv ", "npm ", "systemctl restart"))]


def test_a_host_that_names_both_is_updated_and_says_what_it_read(host, origin):
    _settings(host, INTERCEPTOR_ON + INTERCEPTOR_NETWORK)
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stdout + out.stderr
    assert ("interceptor network: subnet-0aaaaaaaaaaaaaaaa,subnet-0bbbbbbbbbbbbbbbb behind "
            "sg-0cccccccccccccccc (config/launchpad.yaml; read only)") in out.stdout
    assert host.head() == origin["v1.0.10"]


def test_the_two_settings_may_come_from_the_environment_file_too(host, origin):
    """`LAUNCHPAD_`-prefixed variables are settings like the file's: a host that names the
    network there is not sent away to write it a second time."""
    _settings(host, INTERCEPTOR_ON)
    out = host.update("--ref", "v1.0.10", env={
        "LAUNCHPAD_POLICY_INTERCEPTOR_SUBNET_IDS":
            '["subnet-0aaaaaaaaaaaaaaaa","subnet-0bbbbbbbbbbbbbbbb"]',
        "LAUNCHPAD_POLICY_INTERCEPTOR_SECURITY_GROUP_ID": "sg-0cccccccccccccccc",
    })
    assert out.returncode == 0, out.stdout + out.stderr
    assert "(the environment; read only)" in out.stdout


@pytest.mark.parametrize("settings", ["", "policy_gateway_interceptor: false\n"])
def test_a_host_without_the_interceptor_is_asked_for_no_network(host, origin, settings):
    _settings(host, settings)
    out = host.update("--ref", "v1.0.10")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "interceptor network: not asked (the policy interceptor is off on this host)" \
        in out.stdout
    assert host.head() == origin["v1.0.10"]
