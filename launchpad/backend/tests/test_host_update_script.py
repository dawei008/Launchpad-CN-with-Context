"""scripts/host-update.sh: syntax, shellcheck, and the dry-run plan.

The script is exercised from a copy inside a scratch git repository (it resolves its
checkout from its own location), so nothing here touches this checkout, the network,
systemd or AWS. The scratch repository has the layout a host has: the repository is
launchpad-coa-cn, Launchpad is its `launchpad/` subdirectory next to `coa/`, and the
checkout the script updates — what `scratch_repo` returns — is that subdirectory.
every dry run also points LAUNCHPAD_OWNER_HOME at a scratch home outside the
repo, so the ownership scan never reads the live ~/.cache/uv — on a shared dev box a
concurrent `uv` creates `.tmpXXXX` entries there mid-test.
"""

import getpass
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts" / "host-update.sh"
NGINX_LIB = Path(__file__).parents[2] / "infra" / "ec2" / "nginx-site.sh"
CDK_LIB = Path(__file__).parents[2] / "infra" / "ec2" / "cdk-cli.sh"
_PIN = re.search(r"^LAUNCHPAD_CDK_CLI_VERSION=(\S+)$", CDK_LIB.read_text(), re.M)
assert _PIN, "infra/ec2/cdk-cli.sh does not define LAUNCHPAD_CDK_CLI_VERSION"
CDK_PIN = _PIN.group(1)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout


@pytest.fixture
def scratch_repo(tmp_path: Path) -> Path:
    """The Launchpad checkout of a scratch launchpad-coa-cn repository: `<top>/launchpad`,
    with a `coa/` tree beside it. Everything the tests stage around it (owner home, nginx
    site, systemd dir, env files) lives in `_scratch(repo)`, outside the repository."""
    top = tmp_path / "launchpad-coa-cn"
    repo = top / "launchpad"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPT, repo / "scripts" / "host-update.sh")
    (repo / "infra" / "ec2").mkdir(parents=True)
    shutil.copy2(NGINX_LIB, repo / "infra" / "ec2" / "nginx-site.sh")  # step 12
    shutil.copy2(CDK_LIB, repo / "infra" / "ec2" / "cdk-cli.sh")       # step 9
    for rel in ("backend/uv.lock", "infra/uv.lock", "frontend/package.json", "README.md"):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(f"{rel}\n")
    (top / "coa").mkdir()
    (top / "coa" / "README.md").write_text("coa\n")
    (top / "README.md").write_text("launchpad-coa-cn\n")
    _git(top, "init", "-q", "-b", "release/stable")
    _git(top, "add", "-A")
    _git(top, "commit", "-q", "-m", "base")
    return repo


def _top(repo: Path) -> Path:
    """The repository's top level — the parent of the Launchpad checkout."""
    return repo.parent


def _scratch(repo: Path) -> Path:
    """The per-test directory OUTSIDE the scratch repository."""
    return _top(repo).parent


def _fake_bin(base: Path, cdk_version: str | None = CDK_PIN) -> Path:
    """A directory to put first on PATH: its `cdk` answers `--version` with `cdk_version`
    (None = no cdk at all on that directory), so step 9 never depends on — or runs — the
    dev box's own CDK CLI."""
    bin_dir = base / f"bin-{cdk_version or 'none'}"
    bin_dir.mkdir(exist_ok=True)
    if cdk_version:
        cdk = bin_dir / "cdk"
        cdk.write_text(f'#!/bin/sh\necho "{cdk_version} (build test)"\n')
        cdk.chmod(0o755)
    return bin_dir


def _owner_home(base: Path) -> Path:
    """The scratch owner home every dry run scans instead of the live one."""
    home = base / "home"
    home.mkdir(exist_ok=True)
    return home


def _nginx_site_path(repo: Path) -> Path:
    return _scratch(repo) / "etc-nginx" / "launchpad"


def _systemd_dir(repo: Path) -> Path:
    return _scratch(repo) / "etc-systemd"


# The host's own environment: the script refuses to run without a named one that owns its
# domain (an empty LAUNCHPAD_ENV_NAME would mean the names without a suffix).
NAMED_HOST = {"LAUNCHPAD_ENV_NAME": "t1"}
#: where a host's code comes from: a git bundle in the environment's artifact bucket. Every
#: update names one; a dry run prints it and copies nothing
BUNDLE = ("s3://lpcoa-t1-artifacts-000000000000-cn-northwest-1/bundles/"
          "0123456789abcdef0123456789abcdef01234567.bundle")


def _dry_run(repo: Path, *flags: str, env: dict | None = None) -> subprocess.CompletedProcess:
    run_env = {**os.environ, "LAUNCHPAD_ENV_FILE": str(repo / "no-such-env"), "UV": "/bin/true",
               "LAUNCHPAD_OWNER_HOME": str(_owner_home(_scratch(repo))),
               # step 9: the pinned CDK CLI is "installed" unless a test says otherwise
               "PATH": f"{_fake_bin(_scratch(repo))}{os.pathsep}{os.environ['PATH']}",
               # never look at a real /etc/nginx — a test that wants the nginx step
               # exercised writes this scratch site file first (see _nginx_site)
               "LAUNCHPAD_NGINX_SITE": str(_nginx_site_path(repo)),
               # step 12c reads the backend unit + drop-ins — never the real ones
               "LAUNCHPAD_SYSTEMD_DIR": str(_systemd_dir(repo)),
               # step 9a: never this machine's policy engine — a test that wants one writes
               # it here first (see _engine)
               "LAUNCHPAD_POLICY_ENGINE_INSTALLED": str(_engine_path(repo)),
               "LAUNCHPAD_POLICY_ENGINE_ENV": str(_scratch(repo) / "engine.env"),
               # step 14a: never this machine's chat channel — a test that wants one writes
               # its settings file here first
               "LAUNCHPAD_FEISHU_ETC": str(_scratch(repo) / "etc-feishu")}
    for key in (
        "LAUNCHPAD_CDK_CONTEXT", "LAUNCHPAD_ENV_NAME", "LAUNCHPAD_CONSOLE_ENTRY",
    ):
        run_env.pop(key, None)
    run_env.update(NAMED_HOST)
    run_env.update(env or {})
    return subprocess.run(
        ["bash", str(repo / "scripts" / "host-update.sh"), "--dry-run",
         *(() if "--bundle" in flags else ("--bundle", BUNDLE)), *flags],
        cwd=repo, env=run_env, capture_output=True, text=True,
    )


def _engine_path(repo: Path) -> Path:
    return _scratch(repo) / "opt-engine" / "launchpad-policy-engine"


def _engine(repo: Path, installed: str, written_for: str) -> None:
    """A policy engine of version `installed` on the scratch host, and a checkout whose
    HEAD is written for `written_for`."""
    path = _engine_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"""#!/bin/bash\necho '{{"engine":"{installed}"}}'\n""")
    path.chmod(0o755)
    cargo = repo / "policy-engine" / "crates" / "lp-policy-engine" / "Cargo.toml"
    cargo.parent.mkdir(parents=True, exist_ok=True)
    cargo.write_text(f'[package]\nname = "lp-policy-engine"\nversion = "{written_for}"\n')
    _git(_top(repo), "add", "-A")
    _git(_top(repo), "commit", "-q", "--allow-empty", "-m", f"engine {written_for}")


def test_the_plan_installs_the_engine_before_the_bootstrap(scratch_repo):
    """Step 9a: the interceptor the bootstrap republishes must find the
    engine it was written for. The real run is in test_host_update_real_run.py."""
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "policy engine: none installed" in out.stdout
    plan = out.stdout
    engine_step = plan.index("9a/14 policy engine")
    assert plan.index("9/14 cdk") < engine_step < plan.index("10/14 bootstrap")
    step = plan[plan.index("9a/14 policy engine"):plan.index("10/14 bootstrap")]
    assert "skipped — no policy engine on this host" in step

    _engine(scratch_repo, installed="0.1.0", written_for="0.2.0")
    out = _dry_run(scratch_repo)
    assert out.returncode == 1, out.stdout
    assert "policy engine on this host is 0.1.0" in out.stderr and "--engine-artifact" in out.stderr
    assert "6/14" not in out.stdout   # refused in step 5: the plan goes no further

    uri = "s3://launchpad-artifacts-t1/policy-engine/abc/launchpad-policy-engine-0.2.0-aarch64.tar.gz"
    out = _dry_run(scratch_repo, "--engine-artifact", uri, "--engine-sha256", "ab" * 32)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "step 9a installs launchpad-policy-engine-0.2.0-aarch64.tar.gz" in plan
    assert "(dry run: the artifact is not fetched or checked)" in plan
    step = plan[plan.index("9a/14 policy engine"):plan.index("10/14 bootstrap")]
    (install,) = _plan_lines(step)
    assert "policy-engine/packaging/install.sh --tarball" in install
    assert f"--sha256 {'ab' * 32}" in install
    assert plan.index(install) < plan.index("bootstrap.py --skip-cdk")

    out = _dry_run(scratch_repo, "--engine-artifact", uri.replace("0.2.0", "0.3.0"),
                   "--engine-sha256", "ab" * 32)
    assert out.returncode == 1 and "launchpad-policy-engine-0.2.0-aarch64.tar.gz" in out.stderr

    # a ref this repository has not fetched yet: what it is written for is not known, and
    # the plan says so instead of answering for the commit the host is on
    for flags in ((), ("--engine-artifact", uri, "--engine-sha256", "ab" * 32)):
        out = _dry_run(scratch_repo, "--ref", "v9.9.9", *flags)
        assert out.returncode == 0, out.stderr
        assert "policy engine: not planned" in out.stdout and "v9.9.9" in out.stdout
        step = out.stdout[out.stdout.index("9a/14 policy engine"):out.stdout.index("10/14")]
        assert "not planned (step 5)" in step and "no policy engine" not in step
        assert "installs launchpad-policy-engine" not in out.stdout

    _engine(scratch_repo, installed="0.2.0", written_for="0.2.0")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "policy engine: 0.2.0 on this host" in out.stdout and "unchanged" in out.stdout


def test_script_parses_and_passes_shellcheck():
    subprocess.run(["bash", "-n", str(SCRIPT)], check=True)
    assert os.access(SCRIPT, os.X_OK), "scripts/host-update.sh must be executable"
    if shutil.which("shellcheck") is None:
        pytest.skip("shellcheck not installed")
    subprocess.run(["shellcheck", "-S", "warning", str(SCRIPT)], check=True)


def test_help_names_the_opt_in_flags():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert out.returncode == 0
    for flag in ("--with-cdk", "--verify", "--dry-run", "--branch", "--no-restart",
                 "--ref <tag|commit>", "--bundle <s3-uri|file>", "--interrupt-jobs"):
        assert flag in out.stdout


def test_default_plan_is_code_only_from_the_bundle_and_skip_cdk(scratch_repo):
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    # the branch comes out of the bundle into origin/<branch>; fast-forward only
    assert f"4/14 fetch branch release/stable from {BUNDLE}" in plan
    assert (f"git fetch {BUNDLE} "
            "+refs/heads/release/stable:refs/remotes/origin/release/stable") in plan
    assert "(dry run: the bundle is not copied or checked)" in plan
    assert "git merge --ff-only origin/release/stable" in plan
    # the committed lock is installed, never rewritten
    assert plan.count("/bin/true sync --frozen") == 2
    # bootstrap never deploys; cdk is opt-in
    assert "bootstrap.py --skip-cdk" in plan
    assert "cdk deploy" not in plan
    assert "--check-memory-admin" not in plan   # the precondition is cdk-only
    assert "pass --with-cdk" in plan
    assert "systemctl restart launchpad-backend" in plan
    # the first run installs the frontend deps and builds (no node_modules / dist yet)
    assert "npm ci" in plan and "npm run build" in plan


def test_with_cdk_runs_an_explicit_deploy_with_the_env_context(scratch_repo):
    out = _dry_run(
        scratch_repo, "--with-cdk",
        env={"LAUNCHPAD_CDK_CONTEXT": "env_name=t1,opensearch_version=OpenSearch_2.19",
             "LAUNCHPAD_ENV_NAME": "t1", "LAUNCHPAD_REGION": "cn-northwest-1"},
    )
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    cdk_line = next(line for line in plan.splitlines() if "cdk deploy --all" in line)
    assert "--require-approval never" in cdk_line
    assert "--context env_name=t1" in cdk_line
    assert "--context opensearch_version=OpenSearch_2.19" in cdk_line
    assert "CDK_DEFAULT_REGION=cn-northwest-1" in cdk_line
    # order: cdk before bootstrap before restart
    assert plan.index("cdk deploy") < plan.index("bootstrap.py --skip-cdk") < plan.index(
        "systemctl restart"
    )
    # the memory-admin precondition runs as the owner, inside step 9, BEFORE
    # the deploy — and only with --with-cdk
    step9 = plan[plan.index("9/14 cdk"):plan.index("10/14 bootstrap")]
    check = "run --frozen python ../scripts/bootstrap.py --check-memory-admin"
    assert check in step9
    assert "memory-admin precondition (scripts/bootstrap.py --check-memory-admin)" in step9
    assert step9.index(check) < step9.index("cdk deploy --all")
    assert plan.count(check) == 1


def test_with_cdk_adds_env_name_from_the_setting_when_the_context_lacks_it(scratch_repo):
    out = _dry_run(scratch_repo, "--with-cdk", env={"LAUNCHPAD_ENV_NAME": "t2"})
    assert out.returncode == 0, out.stderr
    assert "--context env_name=t2" in out.stdout


def test_with_cdk_refuses_a_conflicting_env_name(scratch_repo):
    out = _dry_run(
        scratch_repo, "--with-cdk",
        env={"LAUNCHPAD_CDK_CONTEXT": "env_name=t1", "LAUNCHPAD_ENV_NAME": "t2"},
    )
    assert out.returncode != 0
    assert "make the two agree" in out.stderr


@pytest.mark.parametrize("context", ["", "env_name=t2", "opensearch_version=OpenSearch_2.19"])
def test_with_cdk_always_names_the_environment(scratch_repo, context):
    """`env_name` is passed on every deploy, exactly once: the CDK app refuses to
    synthesize without it (there are no unsuffixed stacks to fall back to)."""
    out = _dry_run(
        scratch_repo, "--with-cdk",
        env={"LAUNCHPAD_ENV_NAME": "t2", "LAUNCHPAD_CDK_CONTEXT": context},
    )
    assert out.returncode == 0, out.stderr
    deploy = next(line for line in out.stdout.splitlines() if "cdk deploy --all" in line)
    assert deploy.count("--context env_name=t2") == 1


@pytest.mark.parametrize(("env", "reason"), [
    ({"LAUNCHPAD_ENV_NAME": ""}, "LAUNCHPAD_ENV_NAME is empty"),
    ({"LAUNCHPAD_ENV_NAME": "default"}, "is a frozen environment"),
    ({"LAUNCHPAD_ENV_NAME": "kb"}, "is a reserved environment name"),
    ({"LAUNCHPAD_ENV_NAME": "T1"}, "is not an environment name"),
    ({"LAUNCHPAD_ENV_NAME": "abcd"}, "is not an environment name"),
])
@pytest.mark.parametrize("flags", [(), ("--with-cdk",)])
def test_a_host_without_a_named_environment_is_refused_in_preflight(
    scratch_repo, env, reason, flags,
):
    """No environment name would mean the names without a suffix: the update stops before
    the fetch, the build, cdk and the bootstrap, dry run included."""
    out = _dry_run(scratch_repo, *flags, env=env)
    assert out.returncode == 1
    assert reason in out.stderr
    assert "+ " not in out.stdout          # no command was planned or run
    assert "2/14" not in out.stdout        # died in step 1


def test_the_environment_comes_from_the_host_env_file(scratch_repo):
    """The real path: the name is read from /etc/launchpad/env, not from the caller."""
    env_file = scratch_repo / "host-env"
    env_file.write_text("LAUNCHPAD_ENV_NAME=v3\n")
    out = _dry_run(
        scratch_repo, "--with-cdk",
        env={"LAUNCHPAD_ENV_FILE": str(env_file), "LAUNCHPAD_ENV_NAME": ""},
    )
    assert out.returncode == 0, out.stderr
    assert "env_name=v3" in out.stdout
    env_file.write_text("LAUNCHPAD_REGION=cn-northwest-1\n")   # a host file without a name
    out = _dry_run(
        scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env_file), "LAUNCHPAD_ENV_NAME": ""},
    )
    assert out.returncode == 1 and "LAUNCHPAD_ENV_NAME is empty" in out.stderr


RETIRE_SWITCH = "LAUNCHPAD_RETIRE_REPLAY_PARTITIONS"


@pytest.mark.parametrize("line", [
    f"{RETIRE_SWITCH}=delete", f"export {RETIRE_SWITCH}=delete", f"  {RETIRE_SWITCH}=delete",
    f"\texport   {RETIRE_SWITCH}='delete'", f"{RETIRE_SWITCH}=", f"{RETIRE_SWITCH}=list",
])
def test_an_env_file_that_keeps_the_retire_switch_is_refused_in_preflight(scratch_repo, line):
    """The switch that makes the bootstrap DELETE the shared replay partitions is given on
    one command line. The env file is loaded with `set -a` and step 10 keeps the
    environment, so a line there would make every update delete; the bootstrap runs as the
    checkout owner and cannot read that root-only file, so the refusal is here — before
    anything is fetched, built or called, dry run included, whatever the value."""
    env_file = scratch_repo / "host-env"
    env_file.write_text(f"LAUNCHPAD_ENV_NAME=v3\n{line}\nLAUNCHPAD_REGION=cn-northwest-1\n")
    out = _dry_run(scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env_file)})
    assert out.returncode == 1
    assert f"{env_file} sets {RETIRE_SWITCH} — remove that line" in out.stderr
    assert "in front of this command" in out.stderr
    assert "+ " not in out.stdout and "2/14" not in out.stdout   # died in step 1
    # the same file with the caller ALSO giving the switch: still refused
    out = _dry_run(scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env_file),
                                      RETIRE_SWITCH: "delete"})
    assert out.returncode == 1 and "remove that line" in out.stderr


@pytest.mark.parametrize("line", [
    f"# {RETIRE_SWITCH}=delete", f"#{RETIRE_SWITCH}=delete", f"X_{RETIRE_SWITCH}=delete",
    f"NOTE='{RETIRE_SWITCH}=delete is given on the command line'", f"{RETIRE_SWITCH}_OLD=1",
])
def test_an_env_file_that_only_mentions_the_switch_is_not_refused(scratch_repo, line):
    env_file = scratch_repo / "host-env"
    env_file.write_text(f"LAUNCHPAD_ENV_NAME=v3\n{line}\n")
    out = _dry_run(scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env_file)})
    assert out.returncode == 0, out.stderr


def test_the_retire_switch_on_the_command_line_reaches_the_bootstrap_step(scratch_repo):
    """The one supported way: in front of the command, with a clean env file. The script
    does nothing with it itself — step 10 is planned as always, run with the caller's
    environment (`runuser -m`)."""
    env_file = scratch_repo / "host-env"
    env_file.write_text("LAUNCHPAD_ENV_NAME=v3\n")
    out = _dry_run(scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env_file),
                                      RETIRE_SWITCH: "delete"})
    assert out.returncode == 0, out.stderr
    (step,) = [line for line in out.stdout.splitlines() if "scripts/bootstrap.py --skip-cdk"
               in line and line.lstrip().startswith("+ ")]
    assert "runuser -u " in step and " -m -- " in step


def test_uv_lock_drift_is_discarded_but_real_edits_abort(scratch_repo):
    (scratch_repo / "backend" / "uv.lock").write_text("rewritten by a host-side uv sync\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "git checkout -- backend/uv.lock infra/uv.lock" in out.stdout

    (scratch_repo / "README.md").write_text("a real local edit\n")
    out = _dry_run(scratch_repo)
    assert out.returncode != 0
    assert "local changes besides uv.lock drift" in out.stderr
    assert "README.md" in out.stderr


def test_no_restart_stops_after_bootstrap(scratch_repo):
    out = _dry_run(scratch_repo, "--no-restart")
    assert out.returncode == 0, out.stderr
    assert "bootstrap.py --skip-cdk" in out.stdout
    assert "systemctl restart" not in out.stdout


def test_a_dry_run_reports_a_job_in_flight_the_way_the_real_run_refuses(scratch_repo):
    """The question is read-only, so the plan asks it too: a dry run on a host with a deploy
    or repair in flight says what the real run would say, and plans nothing after it. (The
    real runs, the second question before the restart and --interrupt-jobs are in
    test_host_update_real_run.py.)"""
    import sqlite3

    (scratch_repo / "data").mkdir()
    db = sqlite3.connect(scratch_repo / "data" / "launchpad.db")
    db.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT)")
    db.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, type TEXT, status TEXT, payload TEXT,"
               " created_at TEXT)")
    db.execute("INSERT INTO agents VALUES ('a1', 'launchpad-eval-worker-v3')")
    db.execute("INSERT INTO jobs VALUES ('j1', 'deploy_agent', 'running',"
               " '{\"agent_id\": \"a1\"}', '2026-12-01 09:46:42.000000')")
    db.commit()
    db.close()
    out = _dry_run(scratch_repo)
    assert out.returncode == 1
    assert ("deploy_agent · running · agent launchpad-eval-worker-v3 · job j1 · "
            "since 2026-12-01 09:46:42 UTC") in out.stdout
    assert "1 job in flight (listed above)" in out.stderr and "--interrupt-jobs" in out.stderr
    assert "3/14 local changes" not in out.stdout and "systemctl restart" not in out.stdout
    # --no-restart interrupts nothing, so it is not asked
    out = _dry_run(scratch_repo, "--no-restart")
    assert "jobs in flight: not asked" in out.stdout and "1 job in flight" not in out.stderr


def test_unknown_option_is_refused():
    out = subprocess.run(["bash", str(SCRIPT), "--bogus"], capture_output=True, text=True)
    assert out.returncode == 2
    assert "unknown option" in out.stderr


def test_every_git_invocation_runs_as_the_checkout_owner():
    # a bare `git rev-parse` as root on the ubuntu-owned checkout dies with
    # "dubious ownership"; every git call must go through as_owner.
    import re

    text = SCRIPT.read_text(encoding="utf-8")
    offenders = []
    for n, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0]
        for m in re.finditer(r"(?<![\w/.-])git\s+(?!-C\b)", code):
            prefix = code[: m.start()]
            inside_string = prefix.count('"') % 2 == 1  # "git fetch failed …" messages
            if inside_string or "as_owner" in prefix:
                continue
            offenders.append(f"{n}: {line.strip()}")
    assert not offenders, "\n".join(offenders)


# ── dist/ is rebuilt from what it was BUILT FROM, not from the ff range ──
# A fast-forward range without a frontend/ change does not say dist/ is current: built
# from an OLDER commit by hand, it would be kept ("frontend unchanged — keeping dist/")
# and the restart would serve a stale UI. `npm run build` stamps the built commit into
# frontend/dist/.launchpad-build; the step rebuilds whenever the stamp is
# missing, names an unknown commit, or frontend/ differs between that commit and HEAD.

STAMP = Path("frontend/dist/.launchpad-build")


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").strip()


def _dist(repo: Path, stamp: str | None) -> None:
    (repo / "frontend" / "dist").mkdir(parents=True, exist_ok=True)
    (repo / "frontend" / "dist" / "index.html").write_text("<html/>\n")
    if stamp is not None:
        (repo / STAMP).write_text(stamp + "\n")


def _commit(repo: Path, rel: str, text: str) -> str:
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text(text)
    _git(repo, "add", rel)  # only the touched path — never the scratch dist/ itself
    _git(repo, "commit", "-q", "-m", f"touch {rel}")
    return _head(repo)


def test_dist_without_a_build_stamp_is_rebuilt(scratch_repo):
    _dist(scratch_repo, stamp=None)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "npm run build" in out.stdout
    assert "no .launchpad-build stamp" in out.stdout


def test_dist_built_from_head_is_kept(scratch_repo):
    head = _head(scratch_repo)
    _dist(scratch_repo, stamp=head)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "npm run build" not in out.stdout
    assert "keeping dist/" in out.stdout
    assert head[:8] in out.stdout  # the decision names what dist was built from


def test_dist_built_from_an_older_frontend_is_rebuilt_even_without_a_frontend_ff_change(
    scratch_repo,
):
    old = _head(scratch_repo)
    _dist(scratch_repo, stamp=old)
    new = _commit(scratch_repo, "frontend/src/App.tsx", "export const v = 2;\n")
    # The host is already AT the new commit (the pull happened earlier, or dist/ was
    # restored by hand): the fast-forward range of THIS run is empty.
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "npm run build" in out.stdout
    assert f"built from {old[:8]}" in out.stdout and new[:8] in out.stdout


def test_dist_built_from_an_older_commit_is_kept_when_frontend_did_not_change(scratch_repo):
    old = _head(scratch_repo)
    _dist(scratch_repo, stamp=old)
    _commit(scratch_repo, "backend/app/main.py", "print('backend only')\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "npm run build" not in out.stdout
    assert "keeping dist/" in out.stdout


def test_dist_stamped_with_an_unknown_commit_is_rebuilt(scratch_repo):
    _dist(scratch_repo, stamp="deadbeef" * 5)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "npm run build" in out.stdout
    assert "unknown" in out.stdout


def test_full_forces_the_rebuild_even_when_the_stamp_matches_head(scratch_repo):
    _dist(scratch_repo, stamp=_head(scratch_repo))
    out = _dry_run(scratch_repo, "--full")
    assert out.returncode == 0, out.stderr
    assert "npm run build" in out.stdout


def test_a_build_writes_the_stamp_after_npm_run_build(scratch_repo):
    out = _dry_run(scratch_repo)  # no dist/ yet → builds
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert plan.index("npm run build") < plan.index(".launchpad-build")
    assert f"{_head(scratch_repo)} | as_owner_env tee frontend/dist/.launchpad-build" in plan


def test_every_update_writes_the_build_info_the_health_route_serves(scratch_repo):
    """`data/build-info.json` {sha, built_at, branch, dist_built_from} follows the
    build decision on EVERY run (rebuilt or kept), as the owner, before the restart — what
    `GET /api/health` serves as `build` so a demo's `recorded_version` can be checked off
    the console."""
    head = _head(scratch_repo)
    # (a) no dist yet → rebuild, then the info file names HEAD twice (sha = dist_built_from)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    [line] = [ln for ln in plan.splitlines() if "as_owner_env tee data/build-info.json" in ln]
    assert plan.index(".launchpad-build") < plan.index("data/build-info.json") < plan.index("13/14")
    assert f'"sha": "{head}"' in line and f'"dist_built_from": "{head}"' in line
    assert '"branch": "' in line and '"built_at": "20' in line  # an ISO-8601 UTC timestamp
    assert line.strip().startswith("+ printf ")  # a dry run only prints the write
    # (b) a dist/ kept from an older commit → still written, naming what dist was built from
    older = _git(scratch_repo, "rev-parse", "HEAD~1") if _has_parent(scratch_repo) else head
    dist = scratch_repo / "frontend" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / ".launchpad-build").write_text(older + "\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    [line] = [ln for ln in out.stdout.splitlines() if "data/build-info.json" in ln]
    kept = "keeping dist/" in out.stdout  # frontend/ unchanged since `older`
    assert f'"sha": "{head}"' in line
    assert f'"dist_built_from": "{older if kept else head}"' in line


def _has_parent(repo: Path) -> bool:
    return subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD~1"], cwd=repo,
                          capture_output=True).returncode == 0


# ── root-owned files after a host update ───────────────────────────────────
# A step run as root leaves what it writes root-owned — backend/.venv (step 6),
# frontend/dist (step 7), backend/app/**/__pycache__, the agent build dirs — and the
# backend (User=ubuntu) then fails on such a file with PermissionError. Root is used
# for systemctl and the env file only; every writer runs as the checkout owner through
# as_owner_env, step 11 only asserts, and --fix-ownership repairs a host once.

WRITER_PREFIX = f"+ runuser -u {getpass.getuser()} -m -- "


def _plan_lines(plan: str) -> list[str]:
    return [line.strip() for line in plan.splitlines() if line.strip().startswith("+ ")]


def test_every_step_that_writes_under_the_checkout_runs_as_the_owner(scratch_repo):
    out = _dry_run(scratch_repo, "--with-cdk", "--verify", env={"LAUNCHPAD_ENV_NAME": "t1"})
    assert out.returncode == 0, out.stderr
    lines = _plan_lines(out.stdout)
    assert lines.count(f"{WRITER_PREFIX}/bin/true sync --frozen") == 2            # step 6
    assert f"{WRITER_PREFIX}npm ci --no-audit --no-fund" in lines                   # step 6
    assert f"{WRITER_PREFIX}npm run build" in lines                                 # step 7
    stamp = f"+ printf {_head(scratch_repo)} | as_owner_env tee frontend/dist/.launchpad-build"
    assert stamp in lines
    assert any(line.startswith(f"{WRITER_PREFIX}env -u AWS_REGION") and line.endswith("make verify")
               for line in lines)                                                   # step 8
    assert any(line.startswith(f"{WRITER_PREFIX}env CDK_DEFAULT_REGION=") and "cdk deploy" in line
               for line in lines)                                                   # step 9
    bootstrap = "/bin/true run --frozen python ../scripts/bootstrap.py --skip-cdk"
    assert f"{WRITER_PREFIX}{bootstrap}" in lines
    # no chown is issued when nothing is stray (the safety net chowns only affected paths)
    assert not any("chown" in line for line in lines)
    # the only commands NOT run as the owner are the ones that need root — and the two
    # reads that write nothing: the state stack's permissions boundary (preflight) and the
    # account's CDK bootstrap stack version (step 9)
    others = [line for line in lines if not line.startswith(WRITER_PREFIX)
              and "as_owner git" not in line and "as_owner timeout" not in line
              and not line.startswith("+ printf ")]
    assert len(others) == 4, others
    assert others[0] == "+ require_role_boundary"
    assert others[1].startswith("+ require_cdk_toolkit ")
    assert others[2:] == ["+ systemctl daemon-reload", "+ systemctl restart launchpad-backend"]


def test_no_bare_writer_survives_in_the_script_source():
    import re

    text = SCRIPT.read_text(encoding="utf-8")
    offenders = []
    for n, line in enumerate(text.splitlines(), 1):
        code = re.sub(r'"[^"]*"', '""', line.split("#", 1)[0])  # drop quoted prose
        # a bare `run <writer>` statement (root-run) — writers go through as_owner_env
        writer = re.search(r"(^|[;&(]\s*|\s)run\s+(\"\$UV\"|npm|cp|env|make|tee)\b", code)
        if writer and "as_owner_env" not in code:
            offenders.append(f"{n}: {line.strip()}")
    assert offenders == [], "\n".join(offenders)


def test_ownership_check_runs_after_the_bootstrap_and_before_the_restart(scratch_repo):
    (scratch_repo / "data").mkdir()
    (scratch_repo / "config").mkdir()
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert plan.index("bootstrap.py --skip-cdk") < plan.index("11/14 ownership check") < plan.index(
        "systemctl restart launchpad-backend"
    )
    # everything in the scratch checkout is owned by the test user: clean, no warning
    assert f"all files owned by {getpass.getuser()}" in plan
    assert "WARNING" not in out.stderr + plan
    check = next(line for line in plan.splitlines() if "11/14 ownership check" in line)
    for path in ("backend/.venv", "infra/.venv", "data", "frontend/dist"):
        assert path in check, path


def test_fix_ownership_repairs_in_preflight_before_anything_runs_as_the_owner(scratch_repo):
    out = _dry_run(scratch_repo, "--fix-ownership")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "ownership: 0 path(s) repaired" in plan  # nothing stray in the scratch repo
    assert plan.index("--fix-ownership: repairing") < plan.index("sync --frozen")


def test_help_names_fix_ownership():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "--fix-ownership" in out.stdout


# ── the owner-run caches live under the asserted tree ──────────────────
# A root-run update leaves root-owned entries in ubuntu's ~/.cache/uv and ~/.npm; the
# owner-run bootstrap then dies at its first cache write ("Failed to write to the client
# cache … Permission denied").


def test_owner_run_steps_use_the_pinned_caches_under_data(scratch_repo):
    out = _dry_run(scratch_repo, "--verify")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    note = "UV_CACHE_DIR=data/.uv-cache npm_config_cache=data/.npm-cache"
    for step in ("6/14 dependencies", "7/14 frontend build", "10/14 bootstrap"):
        line = next(ln for ln in plan.splitlines() if step in ln)
        assert note in line, line
    # the pin is an exported environment variable runuser -m carries — never VAR=value on
    # a writer's command line (which /proc/<pid>/cmdline would expose like any other)
    for line in _plan_lines(plan):
        assert "UV_CACHE_DIR=" not in line and "npm_config_cache=" not in line, line


def test_pinned_caches_are_exported_after_the_env_file_and_before_any_writer():
    text = SCRIPT.read_text(encoding="utf-8")
    lines = text.splitlines()
    uv_idx = lines.index('export UV_CACHE_DIR="$ROOT/data/.uv-cache"')
    npm_idx = lines.index('export npm_config_cache="$ROOT/data/.npm-cache"')
    env_idx = next(i for i, ln in enumerate(lines) if ln.strip() == '. "$ENV_FILE"')
    owner_env_idx = next(i for i, ln in enumerate(lines) if ln.startswith("as_owner_env() {"))
    # exported after the host env file is sourced (so the $ROOT value wins on every host,
    # including one whose /etc/launchpad/env lacks the pin) and before as_owner_env exists
    assert env_idx < uv_idx < owner_env_idx and env_idx < npm_idx < owner_env_idx
    # the same two keys bootstrap-host.sh writes into /etc/launchpad/env on a cold host
    body = (SCRIPT.parents[1] / "infra" / "ec2" / "bootstrap-host.sh").read_text(encoding="utf-8")
    assert "printf 'UV_CACHE_DIR=%s\\n' /home/ubuntu/launchpad/data/.uv-cache" in body
    assert "printf 'npm_config_cache=%s\\n' /home/ubuntu/launchpad/data/.npm-cache" in body
    gitignore = (SCRIPT.parents[1] / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "data/.uv-cache/" in gitignore and "data/.npm-cache/" in gitignore


def test_ownership_check_covers_the_owners_default_cache_dirs(scratch_repo):
    (scratch_repo / "data").mkdir()
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    check = next(line for line in plan.splitlines() if "11/14 ownership check" in line)
    home = _owner_home(_scratch(scratch_repo))  # the fixture's scratch home, never the live one
    for path in (f"{home}/.cache/uv", f"{home}/.cache/npm", f"{home}/.npm"):
        assert path in check, (path, check)
    assert ".uv-cache" in check and ".npm-cache" in check
    # and the same three dirs are what --fix-ownership / the stray scan walk
    text = SCRIPT.read_text(encoding="utf-8")
    assert (
        'OWNER_HOME_PATHS=("$OWNER_HOME/.cache/uv" "$OWNER_HOME/.cache/npm" "$OWNER_HOME/.npm")'
    ) in text
    stray = text[text.index("stray_files() {"):text.index("restore_ownership() {")]
    assert '"${OWNER_HOME_PATHS[@]}"' in stray
    restore = text[text.index("restore_ownership() {"):text.index("assert_ownership() {")]
    assert '"${OWNER_HOME_PATHS[@]}"' in restore
    # shallow scan: a mature uv cache has millions of files (over 100 s to walk);
    # root-run tools create whole top-level entries, and the repair chowns the whole dir
    assert 'OWNER_HOME_SCAN_DEPTH=3' in text
    assert stray.count('-maxdepth "$OWNER_HOME_SCAN_DEPTH"') == 1
    assert restore.count('-maxdepth "$OWNER_HOME_SCAN_DEPTH"') == 1


# ── the stray scan must survive a cache other processes are writing to ────
# A concurrent `uv sync` creates `.tmpXXXX` entries in ~/.cache/uv; a scan that counts
# them dies in preflight with "files under the checkout are not owned by ubuntu …
# --fix-ownership". So the tests scan a scratch home (LAUNCHPAD_OWNER_HOME), and the scan
# itself ignores a `.tmp*` entry younger than 60 s and stat's every candidate again
# before counting it.


def _settle_strays(paths: list[str], owner_uid: int) -> list[str]:
    """Run the script's settle_strays filter alone, as the given owner uid (no privilege needed:
    with another user's uid every file the test owns looks like a stray)."""
    text = SCRIPT.read_text(encoding="utf-8")
    start = text.index("settle_strays() {")
    fn = text[start:text.index("\n}\n", start) + 3]
    out = subprocess.run(
        ["bash", "-c", f"set -Eeuo pipefail; OWNER_UID={owner_uid}; {fn}\nsettle_strays"],
        input="".join(f"{p}\n" for p in paths), capture_output=True, text=True, check=True,
    )
    return out.stdout.splitlines()


FOREIGN_UID = 0 if os.getuid() != 0 else 65534


def test_settle_strays_drops_young_tmp_entries_and_vanished_paths_but_keeps_real_strays(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    young = cache / ".tmpAbCd"          # a concurrent uv/npm is still writing it
    young.write_text("")
    old = cache / ".tmpStale"            # a .tmp* left behind long ago is a real stray
    old.write_text("")
    import time
    stale = time.time() - 120
    os.utime(old, (stale, stale))
    plain = cache / "wheels-v7"          # any name, wrong owner
    plain.mkdir()
    vanished = cache / ".tmpGone"        # find saw it; it is gone by the time we stat it
    assert not vanished.exists()
    kept = _settle_strays([str(young), str(old), str(plain), str(vanished)], FOREIGN_UID)
    assert kept == [str(old), str(plain)], kept


def test_settle_strays_recheck_drops_a_candidate_the_owner_now_owns(tmp_path):
    # the recheck compares uids again: a file chowned (or a false candidate) is not reported
    f = tmp_path / "wheels-v7"
    f.mkdir()
    assert _settle_strays([str(f)], os.getuid()) == []
    assert _settle_strays([str(f)], FOREIGN_UID) == [str(f)]


def test_a_young_tmp_entry_in_the_owner_cache_does_not_abort_or_warn(scratch_repo):
    home = _owner_home(_scratch(scratch_repo))
    for rel in (".cache/uv/.tmpAbCd/part", ".npm/_cacache/.tmpX"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("")
    (scratch_repo / "data").mkdir()
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert f"all files owned by {getpass.getuser()}" in out.stdout
    assert "WARNING" not in out.stderr + out.stdout and "--fix-ownership" not in out.stderr
    out = _dry_run(scratch_repo, "--fix-ownership")
    assert out.returncode == 0, out.stderr
    assert "ownership: 0 path(s) repaired" in out.stdout


def test_every_dry_run_scans_the_scratch_owner_home_never_the_live_one(scratch_repo):
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    home = _owner_home(_scratch(scratch_repo))
    check = next(line for line in out.stdout.splitlines() if "11/14 ownership check" in line)
    assert f"{home}/.cache/uv" in check and f"{home}/.npm" in check
    live = os.path.expanduser("~")
    assert f"{live}/.cache" not in out.stdout + out.stderr
    copy = _copy_outside(scratch_repo)
    out = _dry_run_copy(copy, copy.parent, "--root", str(scratch_repo))
    assert out.returncode == 0, out.stderr
    assert f"{live}/.cache" not in out.stdout + out.stderr


def test_owner_home_override_is_documented_and_the_scan_routes_through_the_settle_filter():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "LAUNCHPAD_OWNER_HOME" in out.stdout
    text = SCRIPT.read_text(encoding="utf-8")
    lines = text.splitlines()
    override = next(i for i, ln in enumerate(lines) if 'OWNER_HOME="$LAUNCHPAD_OWNER_HOME"' in ln)
    home_export = next(i for i, ln in enumerate(lines) if ln.startswith('export HOME="$OWNER_HOME'))
    assert override < home_export
    assert "STRAY_TRANSIENT_MAX_AGE=60" in text
    stray = text[text.index("stray_files() {"):text.index("restore_ownership() {")]
    restore = text[text.index("restore_ownership() {"):text.index("assert_ownership() {")]
    assert stray.count("find_strays ") == 2 and "find " not in stray   # every walk is filtered
    assert restore.count("find_strays ") == 2 and "find " not in restore
    finder = text[text.index("find_strays() {"):text.index("stray_files() {")]
    assert "| settle_strays" in finder
    deploy_md = SCRIPT.parents[1] / "docs" / "cn" / "interfaces" / "deploy.md"
    deploy = deploy_md.read_text(encoding="utf-8")
    assert "LAUNCHPAD_OWNER_HOME" in deploy


# ── run a NEW copy of the script from OUTSIDE the checkout ──────────────
# A fast-forward must never rewrite the executing file, so the operator runs a copy from
# outside the checkout — where ROOT cannot be derived from the script's own path ("/ is
# not a git checkout"). `--root <checkout>` and `LAUNCHPAD_ROOT` name the checkout; the
# flag wins; the default is the script's own path.


def _copy_outside(scratch_repo: Path) -> Path:
    """A copy of the script in a sibling directory that is NOT a git checkout."""
    outside = _scratch(scratch_repo) / "root"
    outside.mkdir(exist_ok=True)
    copy = outside / "host-update-abc123.sh"
    shutil.copy2(SCRIPT, copy)
    return copy


def _dry_run_copy(copy: Path, cwd: Path, *flags: str, env: dict | None = None):
    run_env = {**os.environ, "LAUNCHPAD_ENV_FILE": str(cwd / "no-such-env"), "UV": "/bin/true",
               "LAUNCHPAD_OWNER_HOME": str(_owner_home(cwd.parent)),
               # steps 12c and 13 read the backend unit + drop-ins — never the real ones
               "LAUNCHPAD_SYSTEMD_DIR": str(cwd.parent / "etc-systemd"),
               "LAUNCHPAD_POLICY_ENGINE_INSTALLED": str(cwd.parent / "no-engine"),
               "LAUNCHPAD_POLICY_ENGINE_ENV": str(cwd.parent / "no-engine.env")}
    for key in ("LAUNCHPAD_CDK_CONTEXT", "LAUNCHPAD_ENV_NAME", "LAUNCHPAD_ROOT"):
        run_env.pop(key, None)
    run_env.update(NAMED_HOST)
    run_env.update(env or {})
    return subprocess.run(
        ["bash", str(copy), "--dry-run", "--bundle", BUNDLE, *flags], cwd=cwd, env=run_env,
        capture_output=True, text=True,
    )


def test_a_copy_outside_the_checkout_fails_in_preflight_with_the_root_hint(scratch_repo):
    copy = _copy_outside(scratch_repo)
    out = _dry_run_copy(copy, copy.parent)
    assert out.returncode == 1
    assert "is not a git checkout" in out.stderr
    assert "--root <checkout>" in out.stderr and "LAUNCHPAD_ROOT" in out.stderr
    assert "3/14 local changes" not in out.stdout  # died in step 1, nothing else ran


def test_root_flag_points_a_copy_run_from_another_cwd_at_the_checkout(scratch_repo):
    copy = _copy_outside(scratch_repo)
    out = _dry_run_copy(copy, copy.parent, "--root", str(scratch_repo),
                        "--branch", "release/stable")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"1/14 preflight ({scratch_repo.resolve()} · from --root)" in plan
    assert "git merge --ff-only origin/release/stable" in plan
    assert "bootstrap.py --skip-cdk" in plan
    assert "systemctl restart launchpad-backend" in plan
    assert "a fast-forward may rewrite it" not in plan  # the copy lives outside the checkout


def test_launchpad_root_env_is_the_fallback_for_a_copy(scratch_repo):
    copy = _copy_outside(scratch_repo)
    out = _dry_run_copy(copy, copy.parent, env={"LAUNCHPAD_ROOT": str(scratch_repo)})
    assert out.returncode == 0, out.stderr
    assert f"1/14 preflight ({scratch_repo.resolve()} · from LAUNCHPAD_ROOT)" in out.stdout


def test_root_flag_wins_over_the_env_override(scratch_repo, tmp_path):
    copy = _copy_outside(scratch_repo)
    decoy = tmp_path / "decoy"
    decoy.mkdir()  # a directory but not a checkout — would fail if it were used
    out = _dry_run_copy(copy, copy.parent, "--root", str(scratch_repo),
                        env={"LAUNCHPAD_ROOT": str(decoy)})
    assert out.returncode == 0, out.stderr
    assert "from --root" in out.stdout and str(decoy) not in out.stdout


def test_default_root_is_still_the_scripts_own_checkout(scratch_repo):
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert f"1/14 preflight ({scratch_repo.resolve()} · from script location)" in out.stdout


def test_root_flag_refuses_a_missing_directory_and_an_empty_value(scratch_repo):
    copy = _copy_outside(scratch_repo)
    out = _dry_run_copy(copy, copy.parent, "--root", str(scratch_repo / "nope"))
    assert out.returncode == 1 and "is not a directory" in out.stderr
    out = _dry_run_copy(copy, copy.parent, "--root")
    assert out.returncode == 2 and "--root needs a value" in out.stderr


def test_help_names_root_and_the_env_override():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert out.returncode == 0
    assert "--root <checkout>" in out.stdout and "LAUNCHPAD_ROOT" in out.stdout


# ── step 12 re-renders the nginx site from infra/ec2/nginx-site.sh ───────────────
# A tab open across a host update asks for a hashed chunk that is gone: nginx must not
# answer index.html (200, text/html) for it, or the page fails to load. The rule lives in
# ONE file both bootstrap-host.sh and host-update.sh
# render; the update step installs + reloads nginx only when the rendered site differs.

OLD_SITE_TLS = """server {
  listen 8443 ssl default_server;
    ssl_certificate /etc/nginx/launchpad-tls/cert.pem;
    ssl_certificate_key /etc/nginx/launchpad-tls/key.pem;
  client_max_body_size 64m;
  location ~ ^/(api|v1)/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_http_version 1.1;
    proxy_buffering off;
    proxy_read_timeout 3600s;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto https;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
  }
  location / {
    root /home/ubuntu/launchpad/frontend/dist;
    try_files $uri /index.html;
  }
}
"""


def _render_site(repo: Path, tls: str, port: str) -> str:
    """What the shared function renders for this scratch checkout (dist = <repo>/frontend/dist)."""
    return subprocess.run(
        ["bash", "-c", '. "$1" && render_nginx_site "$2" "$3" "$4" 8000', "_",
         str(repo / "infra" / "ec2" / "nginx-site.sh"), tls, port, str(repo / "frontend" / "dist")],
        check=True, capture_output=True, text=True,
    ).stdout


def _nginx_site(repo: Path, text: str) -> Path:
    site = _nginx_site_path(repo)
    site.parent.mkdir(parents=True, exist_ok=True)
    site.write_text(text)
    return site


def _nginx_lines(plan: str) -> list[str]:
    return [line for line in _plan_lines(plan) if "nginx" in line]


def test_nginx_step_is_skipped_on_a_host_without_a_site_file(scratch_repo):
    out = _dry_run(scratch_repo)  # the default scratch env names a site that does not exist
    assert out.returncode == 0, out.stderr
    assert "12/14 nginx site" in out.stdout
    assert "not an nginx host" in out.stdout
    assert _nginx_lines(out.stdout) == []


def test_a_checkout_without_the_site_renderer_stops_the_update(scratch_repo):
    _git(scratch_repo, "rm", "-q", "infra/ec2/nginx-site.sh")
    _git(scratch_repo, "commit", "-q", "-m", "a tree without the renderer")
    _nginx_site(scratch_repo, OLD_SITE_TLS)
    out = _dry_run(scratch_repo)
    assert out.returncode == 1
    assert "no infra/ec2/nginx-site.sh in this checkout" in out.stderr
    assert _nginx_lines(out.stdout) == []
    assert "+ systemctl restart launchpad-backend" not in _plan_lines(out.stdout)


def test_nginx_site_that_matches_the_rendering_is_not_reloaded(scratch_repo):
    _nginx_site(scratch_repo, _render_site(scratch_repo, "true", "8443"))
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "rendered for tls=true port=8443" in out.stdout   # TLS + port read from the live site
    assert "unchanged — nginx not reloaded" in out.stdout
    assert _nginx_lines(out.stdout) == []
    assert "systemctl reload nginx" not in out.stdout
    # the plain-http variant too
    _nginx_site(scratch_repo, _render_site(scratch_repo, "false", "80"))
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "rendered for tls=false port=80" in out.stdout and "unchanged" in out.stdout


def test_nginx_site_predating_the_assets_rule_is_rerendered_and_reloaded(scratch_repo):
    site = _nginx_site(scratch_repo, OLD_SITE_TLS)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "rendered for tls=true port=8443" in plan
    assert "site differs from the rendered template" in plan
    # the printed diff shows the operator what changes: the new /assets/ rule and headers
    assert "+  location /assets/ {" in plan
    assert '+    add_header Cache-Control "public, max-age=31536000, immutable";' in plan
    assert "+    try_files $uri =404;" in plan
    # root-run, in order: test the CURRENT config (a pre-existing failure skips the
    # step instead of being blamed on the rendering), keep the previous file, install, test,
    # reload — all before the restart
    lines = _plan_lines(plan)
    tests = [i for i, line in enumerate(lines) if line == "+ nginx -t"]
    assert len(tests) == 2, lines
    i_precheck, i_test = tests
    i_prev = lines.index(f"+ install -m 0644 {site} {site}.prev")
    # the rendering is a `mktemp` file: under $TMPDIR when set, /tmp otherwise
    rendered = f"+ install -m 0644 {tempfile.gettempdir()}/"
    i_install = next(i for i, line in enumerate(lines)
                     if line.startswith(rendered) and line.endswith(f" {site}"))
    i_reload = lines.index("+ systemctl reload nginx")
    i_restart = lines.index("+ systemctl restart launchpad-backend")
    assert i_precheck < i_prev < i_install < i_test < i_reload < i_restart
    assert plan.index("checking the CURRENT nginx config") < plan.index(f"{site}.prev")
    assert plan.index("bootstrap.py --skip-cdk") < plan.index("12/14 nginx site")
    # the dry run never touched the site itself
    assert site.read_text() == OLD_SITE_TLS and not (site.parent / "launchpad.prev").exists()


def test_nginx_site_without_a_listen_line_is_left_alone_with_a_warning(scratch_repo):
    _nginx_site(scratch_repo, "server {\n  # hand-edited\n}\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "no recognisable 'listen <port>' line" in out.stderr
    assert _nginx_lines(out.stdout) == []


def test_bootstrap_and_host_update_render_the_site_from_the_same_file():
    body = (Path(__file__).parents[2] / "infra" / "ec2" / "bootstrap-host.sh").read_text()
    assert "nginx-site.sh" in body and "render_nginx_site " in body
    assert "cat >/etc/nginx/sites-available/launchpad" not in body   # no second copy of the rules
    script = SCRIPT.read_text(encoding="utf-8")
    assert 'NGINX_LIB="$ROOT/infra/ec2/nginx-site.sh"' in script
    assert "try_files" not in script   # host-update inlines nothing
    # the whole refresh lives in the lib (unit-tested with fake binaries in
    # infra/tests/test_nginx_site.py); host-update only passes its `run` hook
    assert 'refresh_nginx_site "$NGINX_SITE" "$ROOT/frontend/dist" run' in script
    assert 'render_nginx_site "' not in script and "run nginx -t" not in script
    assert "LAUNCHPAD_BACKEND_PORT" not in script   # nothing reads it


# ── CDK-owned changes are reported when --with-cdk is missing ───────────────
# An update to a tip that changed backend/lambdas/memory_extractor/handler.py leaves the
# deployed extractor Lambda on the OLD code unless step 9 runs: the handler is a CDK asset
# of launchpad-memory[-env], step 9 runs only with --with-cdk, and nothing else redeploys
# Lambda code. The script diffs <old>..<new> against CDK_PATHS (the one list of CDK-owned
# paths) and, without the flag, warns on stdout AND stderr, names it in step 9 and in the
# summary (`cdk: pending (<n> files …)`) — rc stays 0. A dry run plans against the fetched tip.


def _fetched_tip(repo: Path, files: dict[str, str]) -> tuple[str, str]:
    """Commit `files` as the tip a fetch left in origin/release/stable, then move the
    checkout back to the previous HEAD: the next run sees <old> -> <tip>."""
    old = _head(repo)
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
        _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", "incoming")
    new = _head(repo)
    _git(repo, "update-ref", "refs/remotes/origin/release/stable", new)
    _git(repo, "reset", "-q", "--hard", old)
    return old, new


def _summary(plan: str) -> str:
    return next(line for line in plan.splitlines() if line.startswith("══ host-update done"))


def _cdk_paths_from_script() -> list[str]:
    text = SCRIPT.read_text(encoding="utf-8")
    block = text[text.index("CDK_PATHS=(") + len("CDK_PATHS=("):]
    block = block[: block.index(")")]
    return [tok for tok in block.split() if tok and not tok.startswith("#")]


def test_changed_lambda_without_with_cdk_warns_on_both_streams_and_in_the_summary(scratch_repo):
    old, new = _fetched_tip(
        scratch_repo, {"backend/lambdas/memory_extractor/handler.py": "def handler(): ...\n"}
    )
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr          # never an abort — the rest is valid
    plan = out.stdout
    assert f"{old} -> {new} (1 files)" in plan        # the dry run planned against the tip
    assert "planning against the fetched origin/release/stable tip" in plan
    head = (f"WARNING: CDK-owned files changed in {old}..{new} but --with-cdk was not given"
            " — these are NOT applied:")
    for stream in (plan, out.stderr):
        assert head in stream, stream
        assert "    backend/lambdas/memory_extractor/handler.py" in stream
        assert 're-run with --with-cdk (deploy.md §8.1 "CDK-owned paths and --with-cdk")' in stream
    # step 9 repeats it and still names the flag; step 10 (bootstrap) and the restart run
    step9 = plan[plan.index("9/14 cdk"):plan.index("10/14 bootstrap")]
    assert "1 CDK-owned file changed" in step9 and "NOT applied (WARNING in step 5)" in step9
    assert "pass --with-cdk" in step9 and "cdk deploy" not in step9
    assert "bootstrap.py --skip-cdk" in plan and "systemctl restart launchpad-backend" in plan
    assert "cdk: pending (1 file — re-run with --with-cdk)" in _summary(plan)
    assert "cdk deployed" not in plan


def test_several_cdk_owned_files_are_all_listed_and_counted(scratch_repo):
    files = {
        "infra/stacks/memory_stack.py": "class LaunchpadMemoryStack: ...\n",
        "infra/uv.lock": "a new lock\n",
        "backend/lambdas/memory_extractor/handler.py": "def handler(): ...\n",
        "backend/app/main.py": "print('not cdk-owned')\n",
    }
    _fetched_tip(scratch_repo, files)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    warning = out.stderr[out.stderr.index("WARNING: CDK-owned"):]
    for rel in ("infra/stacks/memory_stack.py", "infra/uv.lock",
                "backend/lambdas/memory_extractor/handler.py"):
        assert f"    {rel}\n" in warning
    assert "backend/app/main.py" not in warning
    assert "cdk: pending (3 files — re-run with --with-cdk)" in _summary(out.stdout)


def test_host_side_infra_changes_are_not_cdk_owned_and_do_not_warn(scratch_repo):
    _fetched_tip(scratch_repo, {
        "infra/ec2/bootstrap-host.sh": "#!/usr/bin/env bash\necho host script\n",
        "infra/ec2/launchpad-cn-ec2.yaml": "Resources: {}\n",
        "infra/spoke/launchpad-workspace-role.yaml": "Resources: {}\n",
        "infra/tests/test_stack.py": "def test_x(): ...\n",
        "backend/app/main.py": "print('code only')\n",
    })
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "WARNING" not in out.stdout + out.stderr
    assert "cdk: no CDK-owned changes" in out.stdout
    assert "cdk: no changes" in _summary(out.stdout)
    assert "pass --with-cdk" in out.stdout            # step 9 still names the opt-in


def test_with_cdk_names_the_changed_files_before_deploying(scratch_repo):
    _fetched_tip(scratch_repo, {
        "backend/lambdas/memory_extractor/handler.py": "def handler(): ...\n",
        "infra/stacks/base_stack.py": "class LaunchpadBaseStack: ...\n",
    })
    out = _dry_run(scratch_repo, "--with-cdk", env={"LAUNCHPAD_ENV_NAME": "t1"})
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "WARNING" not in plan + out.stderr
    assert "cdk: 2 CDK-owned files changed — step 9 deploys" in plan   # step 5
    line = "cdk: 2 CDK-owned files changed — deploying"
    assert plan.index(line) < plan.index("cdk deploy --all")            # step 9, before the deploy
    assert "cdk: deployed (2 files)" in _summary(plan)


def test_with_cdk_and_no_cdk_owned_changes_prints_the_no_op_line_and_still_deploys(scratch_repo):
    _fetched_tip(scratch_repo, {"backend/app/main.py": "print('code only')\n"})
    out = _dry_run(scratch_repo, "--with-cdk")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "cdk: no CDK-owned changes — deploy is a no-op" in plan
    assert "cdk deploy --all" in plan                 # drift is still applied
    assert "cdk: deployed (no CDK-owned changes)" in _summary(plan)


def test_dry_run_ignores_a_stale_origin_ref_that_is_not_a_fast_forward_of_head(scratch_repo):
    # origin/<branch> BEHIND HEAD (a stale ref the dry run did not fetch) must not produce a
    # reverse diff: the plan is HEAD -> HEAD, and nothing is reported as changed
    base = _head(scratch_repo)
    _git(scratch_repo, "update-ref", "refs/remotes/origin/release/stable", base)
    head = _commit(scratch_repo, "backend/lambdas/memory_extractor/handler.py", "x\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert f"{head} -> {head} (0 files)" in out.stdout
    assert "planning against" not in out.stdout
    assert "WARNING" not in out.stdout + out.stderr
    assert "cdk: no changes" in _summary(out.stdout)


def test_cdk_paths_cover_every_asset_the_stacks_package_and_nothing_host_side():
    root = SCRIPT.parents[1]
    paths = _cdk_paths_from_script()
    assert paths == [
        "infra/app.py", "infra/cdk.json", "infra/pyproject.toml", "infra/uv.lock",
        "infra/stacks", "backend/lambdas",
    ]
    for rel in paths:
        assert (root / rel).exists(), rel
    # every Code.from_asset(...) directory in the CDK app resolves under a CDK-owned path
    import re

    assets: list[Path] = []
    for stack in sorted((root / "infra" / "stacks").glob("*.py")):
        text = stack.read_text(encoding="utf-8")
        if "LAMBDA_DIR" in text and "from_asset(str(LAMBDA_DIR)" in text:
            assets.append(root / "backend" / "lambdas" / "memory_extractor")
        # the extractor is the one asset the stacks package: another `from_asset` needs its
        # directory in CDK_PATHS and a line here
        others = [m.group(0) for m in re.finditer(r"from_asset\([^\n]*", text)
                  if "from_asset(str(LAMBDA_DIR)" not in m.group(0)]
        assert others == [], (stack.name, others)
    assert len(assets) == 1, assets
    owned = [root / rel for rel in paths]
    for asset in assets:
        assert asset.is_dir(), asset
        assert any(asset == o or o in asset.parents for o in owned), asset
    # host-side infra/ is deliberately NOT in the list (applied by other paths — §8.2)
    for rel in ("infra/ec2", "infra/spoke", "infra/tests", "infra"):
        assert rel not in paths, rel
    # deploy.md §8.1 mirrors the list under the paragraph the warning points at
    deploy = (root / "docs" / "cn" / "interfaces" / "deploy.md").read_text(encoding="utf-8")
    heading = "**CDK-owned paths and --with-cdk.**"   # what the WARNING points at
    assert heading in deploy
    para = deploy[deploy.index(heading):]
    para = para[: para.index("\n\n**")] if "\n\n**" in para else para
    for rel in paths:
        assert f"`{rel}" in para, rel
    assert "cdk: pending" in deploy


def test_help_describes_the_cdk_owned_detection():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert out.returncode == 0
    assert "CDK_PATHS" in out.stdout and "cdk: pending" in out.stdout


# ─── step 12b, the public origin ────────────────────────────────────────────
# /etc/launchpad/env caches LAUNCHPAD_PUBLIC_BASE_URL=<scheme>://<ip>:<port> from the first
# boot (bootstrap-host.sh). An in-place stack update can re-assign the public IPv4 while the
# file keeps the old one, so this step rewrites the cached line from IMDSv2 public-ipv4 —
# which reports the Elastic IP once associated — whenever the host part is an IPv4 literal
# that differs.


def _env_file(repo: Path, origin: str) -> Path:
    env = _scratch(repo) / "launchpad-env"
    env.write_text(f"LAUNCHPAD_PUBLIC_BASE_URL={origin}\n")
    return env


def _origin_run(repo: Path, env: Path, public_ip: str) -> subprocess.CompletedProcess:
    # LAUNCHPAD_PUBLIC_IP stands in for the IMDS probe; an empty value falls through to the
    # probe, which is pointed at the discard port so it fails fast and hermetically.
    return _dry_run(repo, env={"LAUNCHPAD_ENV_FILE": str(env), "LAUNCHPAD_PUBLIC_IP": public_ip,
                               "LAUNCHPAD_IMDS_ENDPOINT": "http://127.0.0.1:9"})


def test_public_origin_step_rewrites_an_ipv4_origin_that_drifted_from_imds(scratch_repo):
    env = _env_file(scratch_repo, "https://198.51.100.30:8443")
    out = _origin_run(scratch_repo, env, "203.0.113.2")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    # between the nginx refresh and the restart, so the restarted backend sees the new value
    assert plan.index("12/14 nginx site") < plan.index("12b/14 public origin") < plan.index(
        "13/14 restart"
    )
    assert "https://198.51.100.30:8443 -> https://203.0.113.2:8443" in plan
    assert ("+ sed -i s|^LAUNCHPAD_PUBLIC_BASE_URL=.*|LAUNCHPAD_PUBLIC_BASE_URL="
            f"https://203.0.113.2:8443| {env}") in plan
    assert "https://203.0.113.2:8443/auth/return" in plan   # the 3LO return URL to re-register
    assert env.read_text() == "LAUNCHPAD_PUBLIC_BASE_URL=https://198.51.100.30:8443\n"  # dry run


def test_public_origin_step_leaves_a_matching_or_hostname_origin_alone(scratch_repo):
    env = _env_file(scratch_repo, "https://203.0.113.2:8443")
    out = _origin_run(scratch_repo, env, "203.0.113.2")
    assert out.returncode == 0, out.stderr
    assert "unchanged — https://203.0.113.2:8443 matches IMDS public-ipv4" in out.stdout
    assert "sed -i" not in out.stdout
    # an operator-set hostname (DNS / reverse proxy / ICP-filed domain, deploy.md §3) is
    # never rewritten, whatever IMDS says
    env = _env_file(scratch_repo, "https://console.corp.example:8443")
    out = _origin_run(scratch_repo, env, "203.0.113.2")
    assert out.returncode == 0, out.stderr
    assert ("kept — https://console.corp.example:8443: host is not an IPv4 literal"
            in out.stdout)
    assert "sed -i" not in out.stdout


def test_public_origin_step_is_skipped_without_an_env_file_or_a_public_ip(scratch_repo):
    out = _dry_run(scratch_repo)   # the default harness: no env file -> no probe at all
    assert out.returncode == 0, out.stderr
    assert "12b/14 public origin" in out.stdout
    assert "skipped — no readable" in out.stdout
    # an env file without the line (origin set through a systemd drop-in, prod runbook)
    env = _scratch(scratch_repo) / "launchpad-env"
    env.write_text("LAUNCHPAD_RUN_MODE=prod\n")
    out = _origin_run(scratch_repo, env, "203.0.113.2")
    assert "has no LAUNCHPAD_PUBLIC_BASE_URL line" in out.stdout
    # off EC2 / no public address: the probe is empty and the value is kept
    env = _env_file(scratch_repo, "http://10.44.0.12:8443")
    out = _origin_run(scratch_repo, env, "")
    assert out.returncode == 0, out.stderr
    assert "skipped — IMDS reports no public IPv4" in out.stdout
    assert env.read_text() == "LAUNCHPAD_PUBLIC_BASE_URL=http://10.44.0.12:8443\n"


def _refresh_public_base_url(env_file: Path, public_ip: str) -> str:
    """Run the script's refresh function alone, for real (DRY_RUN=0), against a scratch file."""
    text = SCRIPT.read_text(encoding="utf-8")
    fns = ""
    for header in ("\nrun() {", "\nimds_public_ipv4() {", "\nrefresh_public_base_url() {"):
        start = text.index(header)
        fns += text[start:text.index("\n}\n", start) + 3]
    out = subprocess.run(
        ["bash", "-c",
         f"set -Eeuo pipefail; DRY_RUN=0; LAUNCHPAD_PUBLIC_IP={public_ip}; "
         f"IMDS_ENDPOINT=http://127.0.0.1:9; {fns}\nrefresh_public_base_url \"$1\"",
         "_", str(env_file)],
        capture_output=True, text=True, check=True,
    )
    return out.stdout


def test_refresh_public_base_url_rewrites_only_that_line_keeping_scheme_port_and_mode(tmp_path):
    env = tmp_path / "env"
    env.write_text(
        "AWS_BEARER_TOKEN_BEDROCK=not-a-real-key\n"
        "LAUNCHPAD_PUBLIC_BASE_URL=http://198.51.100.30:8443\n"
        "LAUNCHPAD_RUN_MODE=prod\n"
    )
    env.chmod(0o600)
    out = _refresh_public_base_url(env, "203.0.113.2")
    assert "http://198.51.100.30:8443 -> http://203.0.113.2:8443" in out
    assert env.read_text() == (
        "AWS_BEARER_TOKEN_BEDROCK=not-a-real-key\n"
        "LAUNCHPAD_PUBLIC_BASE_URL=http://203.0.113.2:8443\n"
        "LAUNCHPAD_RUN_MODE=prod\n"
    )
    assert (env.stat().st_mode & 0o777) == 0o600   # sed -i keeps the secrets file's mode
    # idempotent: a second run is a no-op
    assert "unchanged" in _refresh_public_base_url(env, "203.0.113.2")


def test_public_nlb_origin_survives_a_host_update(scratch_repo):
    env = _env_file(scratch_repo, "https://198.51.100.74:8443")
    env.write_text(env.read_text() + "LAUNCHPAD_CONSOLE_ENTRY=public_nlb\n")
    before = env.read_text()
    out = _origin_run(scratch_repo, env, "203.0.113.2")
    assert out.returncode == 0, out.stderr
    assert "public_nlb" in out.stdout
    assert "https://203.0.113.2:8443/auth/return" not in out.stdout
    # Run the actual mutation path too: this must remain a no-op, not just a dry-run claim.
    assert "public_nlb" in _refresh_public_base_url(env, "203.0.113.2")
    assert env.read_text() == before


def test_explicit_direct_entry_still_refreshes_the_host_address(tmp_path):
    env = tmp_path / "env"
    env.write_text(
        "LAUNCHPAD_CONSOLE_ENTRY=direct\n"
        "LAUNCHPAD_PUBLIC_BASE_URL=https://198.51.100.30:8443\n"
    )
    _refresh_public_base_url(env, "203.0.113.2")
    assert env.read_text() == (
        "LAUNCHPAD_CONSOLE_ENTRY=direct\n"
        "LAUNCHPAD_PUBLIC_BASE_URL=https://203.0.113.2:8443\n"
    )


def test_help_names_the_public_origin_knobs():
    out = subprocess.run(["bash", str(SCRIPT), "--help"], capture_output=True, text=True)
    assert out.returncode == 0
    assert "LAUNCHPAD_PUBLIC_IP" in out.stdout and "LAUNCHPAD_IMDS_ENDPOINT" in out.stdout
    assert "12b" in out.stdout


# ── a CDK change a plain update skipped stays pending until --with-cdk ─────────
# A CDK change a plain update skips (`cdk: pending`) is not in the NEXT plain update's
# <old>..<new>: that run alone would say "cdk: no changes" while the stack still drifts.
# The script records what a plain update skipped in data/cdk-pending, reports it on EVERY
# update until a --with-cdk run applies it, and only that successful run clears it.

PENDING = "data/cdk-pending"


def _pending(repo: Path, *lines: str) -> Path:
    path = repo / PENDING
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def test_a_skipped_cdk_change_is_recorded_for_the_next_updates(scratch_repo):
    old, new = _fetched_tip(scratch_repo, {"infra/stacks/base_stack.py": "class Base: ...\n"})
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    record = next(line for line in out.stdout.splitlines() if PENDING in line and "+ " in line)
    assert f"{old}..{new} infra/stacks/base_stack.py" in record
    assert "cdk: pending (1 file — re-run with --with-cdk)" in _summary(out.stdout)


def test_a_carried_pending_change_is_reported_even_when_this_range_has_none(scratch_repo):
    _pending(scratch_repo, "aaaa111..bbbb222 infra/stacks/base_stack.py")
    _fetched_tip(scratch_repo, {"backend/app/main.py": "print('code only')\n"})
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    head = ("WARNING: CDK-owned changes skipped by an earlier plain update are still NOT applied"
            f" ({PENDING}):")
    for stream in (out.stdout, out.stderr):
        assert head in stream, stream
        assert "    aaaa111..bbbb222 infra/stacks/base_stack.py" in stream
    step9 = out.stdout[out.stdout.index("9/14 cdk"):out.stdout.index("10/14 bootstrap")]
    assert "1 carried CDK-owned file still NOT applied (data/cdk-pending); pass" in step9
    assert "cdk: pending (1 carried file — re-run with --with-cdk)" in _summary(out.stdout)
    assert "cdk: no changes" not in _summary(out.stdout)


def test_new_and_carried_pending_changes_add_up(scratch_repo):
    _pending(scratch_repo, "aaaa111..bbbb222 infra/stacks/base_stack.py")
    _fetched_tip(scratch_repo, {"backend/lambdas/memory_extractor/handler.py": "x = 1\n"})
    out = _dry_run(scratch_repo)
    assert "cdk: pending (1 file + 1 carried file — re-run with --with-cdk)" in _summary(out.stdout)


def test_only_a_with_cdk_run_clears_the_marker_after_the_deploy(scratch_repo):
    _pending(scratch_repo, "aaaa111..bbbb222 infra/stacks/base_stack.py")
    _fetched_tip(scratch_repo, {"backend/app/main.py": "print('code only')\n"})
    out = _dry_run(scratch_repo, "--with-cdk", env={"LAUNCHPAD_ENV_NAME": "t1"})
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "step 9 applies 1 carried CDK-owned file" in plan
    clear = next(line for line in plan.splitlines() if "rm -f" in line and PENDING in line)
    assert plan.index("cdk deploy --all") < plan.index(clear)   # cleared only after the deploy
    assert "cdk: deployed (no CDK-owned changes; 1 carried file applied)" in _summary(plan)
    assert "WARNING" not in plan + out.stderr
    # a plain run never clears it
    plain = _dry_run(scratch_repo)
    assert not any("rm -f" in line and PENDING in line for line in plain.stdout.splitlines())


# ── no `uv run` on a host re-locks against the env's CN index mirror ──────────
# A plain `uv run` re-locks first: on a host it rewrites the `source = { registry = … }`
# lines of backend/uv.lock (and of infra/uv.lock in a --with-cdk run) from pypi.org to the
# UV_DEFAULT_INDEX mirror and leaves the lock modified. `--frozen` (and UV_FROZEN=1) never
# touches the lock but also never checks it, so a stale lock is caught by
# scripts/uv_lock_fresh.py instead.

FRESH = Path(__file__).parents[2] / "scripts" / "uv_lock_fresh.py"


def test_every_uv_run_in_the_script_is_frozen():
    import re

    text = SCRIPT.read_text(encoding="utf-8")
    runs = re.findall(r'"\$UV" run\b[^\n]*', text)
    # step 5 the engine key's place (9a); step 9: the precondition + cdk deploy; step 10
    # bootstrap
    assert len(runs) == 4, runs
    assert all(r.startswith('"$UV" run --frozen ') for r in runs), runs
    assert '"$UV" sync --frozen' in text   # step 6


def test_with_cdk_plan_runs_the_precondition_deploy_and_bootstrap_frozen(scratch_repo):
    out = _dry_run(scratch_repo, "--with-cdk", env={"LAUNCHPAD_ENV_NAME": "t1"})
    assert out.returncode == 0, out.stderr
    uv_lines = [line for line in _plan_lines(out.stdout) if "/bin/true run" in line]
    assert len(uv_lines) == 3, uv_lines
    assert all("/bin/true run --frozen " in line for line in uv_lines), uv_lines


def _unit(repo: Path, exec_start: str, *, dropin: bool = True) -> Path:
    d = _systemd_dir(repo)
    if dropin:
        path = d / "launchpad-backend.service.d" / "10-execstart.conf"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"[Service]\nExecStart=\nExecStart={exec_start}\n")
    else:
        d.mkdir(parents=True, exist_ok=True)
        path = d / "launchpad-backend.service"
        path.write_text(f"[Service]\nUser=ubuntu\nExecStart={exec_start}\nRestart=on-failure\n")
    return path


UNFROZEN = ("/usr/local/bin/uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 "
            "--proxy-headers --forwarded-allow-ips=127.0.0.1")


def test_uv_frozen_step_plans_the_env_line_and_the_execstart_before_the_restart(scratch_repo):
    env = _scratch(scratch_repo) / "launchpad-env"
    env.write_text("UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple\n")
    dropin = _unit(scratch_repo, UNFROZEN)
    out = _dry_run(scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env),
                                      "LAUNCHPAD_PUBLIC_IP": "",
                                      "LAUNCHPAD_IMDS_ENDPOINT": "http://127.0.0.1:9"})
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert plan.index("12b/14 public origin") < plan.index("12c/14 uv frozen") < plan.index(
        "13/14 restart"
    )
    step = plan[plan.index("12c/14 uv frozen"):plan.index("13/14 restart")]
    assert f"env: + UV_FROZEN=1 ({env})" in step
    assert f"unit: {dropin}: uv run uvicorn -> uv run --frozen uvicorn" in step
    assert "+ systemctl daemon-reload" in step
    # a dry run writes nothing
    assert env.read_text() == "UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple\n"
    assert f"ExecStart={UNFROZEN}\n" in dropin.read_text()


def test_uv_frozen_step_is_a_no_op_on_a_host_already_frozen(scratch_repo):
    env = _scratch(scratch_repo) / "launchpad-env"
    env.write_text("UV_FROZEN=1\n")
    _unit(scratch_repo, UNFROZEN.replace("uv run uvicorn", "uv run --frozen uvicorn"))
    out = _dry_run(scratch_repo, env={"LAUNCHPAD_ENV_FILE": str(env), "LAUNCHPAD_PUBLIC_IP": "",
                                      "LAUNCHPAD_IMDS_ENDPOINT": "http://127.0.0.1:9"})
    assert out.returncode == 0, out.stderr
    step = out.stdout[out.stdout.index("12c/14 uv frozen"):out.stdout.index("13/14 restart")]
    assert "env: unchanged — UV_FROZEN=1" in step
    assert "unit: unchanged — ExecStart already runs `uv run --frozen uvicorn`" in step
    assert "+ " not in step   # nothing to run


def _ensure_env(env_file: Path) -> subprocess.CompletedProcess:
    """Run the step's env function for real (DRY_RUN=0) against a scratch file."""
    text = SCRIPT.read_text(encoding="utf-8")
    fns = ""
    for header in ("\nrun() {", "\nensure_uv_frozen_env() {"):
        start = text.index(header)
        fns += text[start:text.index("\n}\n", start) + 3]
    return subprocess.run(
        ["bash", "-c", f'set -Eeuo pipefail; DRY_RUN=0; {fns}\nensure_uv_frozen_env "$1"',
         "_", str(env_file)],
        capture_output=True, text=True, check=True,
    )


def test_ensure_uv_frozen_env_appends_once_keeping_the_mode_and_a_missing_newline(tmp_path):
    env = tmp_path / "env"
    env.write_text("AWS_BEARER_TOKEN_BEDROCK=not-a-real-key\nLAUNCHPAD_RUN_MODE=prod")  # no \n
    env.chmod(0o600)
    out = _ensure_env(env)
    assert "env: + UV_FROZEN=1" in out.stdout
    assert env.read_text() == (
        "AWS_BEARER_TOKEN_BEDROCK=not-a-real-key\nLAUNCHPAD_RUN_MODE=prod\nUV_FROZEN=1\n"
    )
    assert (env.stat().st_mode & 0o777) == 0o600
    # idempotent: the second run changes nothing
    assert "env: unchanged — UV_FROZEN=1" in _ensure_env(env).stdout
    assert env.read_text().count("UV_FROZEN=") == 1
    # an operator's UV_FROZEN=0 is corrected in place, not duplicated
    env.write_text("UV_FROZEN=0\nLAUNCHPAD_RUN_MODE=prod\n")
    assert "env: UV_FROZEN=0 -> 1" in _ensure_env(env).stdout
    assert env.read_text() == "UV_FROZEN=1\nLAUNCHPAD_RUN_MODE=prod\n"


def test_a_line_an_operator_added_for_another_identity_provider_survives_the_update(
        tmp_path, monkeypatch):
    """The host scripts write no `LAUNCHPAD_OIDC_PROVIDER` (the bundled provider is the
    default and needs none). Whoever connects another provider adds the line by hand; the
    update's two rewrites of the file must leave it — that is all the default path owes
    a future provider."""
    env = tmp_path / "env"
    added = "LAUNCHPAD_OIDC_PROVIDER=generic\n"
    env.write_text("LAUNCHPAD_PUBLIC_BASE_URL=https://198.51.100.30:8443\n" + added)
    _refresh_public_base_url(env, "203.0.113.2")
    _ensure_env(env)
    assert env.read_text() == (
        "LAUNCHPAD_PUBLIC_BASE_URL=https://203.0.113.2:8443\n" + added + "UV_FROZEN=1\n")
    # … and it is the name the back end reads the adapter from
    from app.core.config import Settings

    monkeypatch.setenv(*added.strip().split("="))
    assert Settings().oidc_provider == "generic"
    monkeypatch.delenv("LAUNCHPAD_OIDC_PROVIDER")
    assert Settings().oidc_provider == "keycloak"


def _ensure_unit(systemd_dir: Path) -> subprocess.CompletedProcess:
    text = SCRIPT.read_text(encoding="utf-8")
    fns = ""
    for header in ("\nrun() {", "\nensure_uv_frozen_unit() {"):
        start = text.index(header)
        fns += text[start:text.index("\n}\n", start) + 3]
    return subprocess.run(
        ["bash", "-c",
         f'set -Eeuo pipefail; DRY_RUN=0; SYSTEMD_DIR="$1"; '
         f'systemctl() {{ echo "systemctl $*"; }}; {fns}\nensure_uv_frozen_unit launchpad-backend',
         "_", str(systemd_dir)],
        capture_output=True, text=True, check=True,
    )


@pytest.mark.parametrize("dropin", [True, False], ids=["drop-in", "unit-file"])
def test_ensure_uv_frozen_unit_rewrites_only_the_execstart_and_reloads_once(scratch_repo, dropin):
    path = _unit(scratch_repo, UNFROZEN, dropin=dropin)
    before = path.read_text()
    out = _ensure_unit(_systemd_dir(scratch_repo))
    assert out.stdout.count("systemctl daemon-reload") == 1
    assert path.read_text() == before.replace("uv run uvicorn", "uv run --frozen uvicorn")
    assert "ExecStart=\n" in path.read_text() or not dropin   # the reset line is kept
    # idempotent: the second run neither edits nor reloads
    again = _ensure_unit(_systemd_dir(scratch_repo))
    assert "unchanged" in again.stdout and "daemon-reload" not in again.stdout
    assert path.read_text().count("--frozen") == 1


def test_ensure_uv_frozen_unit_leaves_a_unit_without_uv_run_alone(scratch_repo):
    path = _unit(scratch_repo, "/home/ubuntu/launchpad/backend/.venv/bin/uvicorn app.main:app")
    before = path.read_text()
    out = _ensure_unit(_systemd_dir(scratch_repo))
    assert "unit: skipped — no ExecStart running `uv run uvicorn`" in out.stdout
    assert "daemon-reload" not in out.stdout
    assert path.read_text() == before


def _project(base: Path, deps: list[str], locked: list[dict], *, registry: str) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "pyproject.toml").write_text(
        '[project]\nname = "launchpad-backend"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
        "dependencies = [" + ", ".join(f'"{d}"' for d in deps) + "]\n"
        '\n[dependency-groups]\ndev = ["pytest>=8.0"]\n'
    )
    dist = ", ".join(
        f'{{ name = "{e["name"]}", specifier = "{e["specifier"]}" }}' for e in locked
    )
    (base / "uv.lock").write_text(
        'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n\n'
        '[[package]]\nname = "fastapi"\nversion = "0.115.0"\n'
        f'source = {{ registry = "{registry}" }}\n\n'
        '[[package]]\nname = "launchpad-backend"\nversion = "0.1.0"\n'
        'source = { editable = "." }\n\n'
        f"[package.metadata]\nrequires-dist = [{dist}]\n\n"
        '[package.metadata.requires-dev]\ndev = [{ name = "pytest", specifier = ">=8.0" }]\n'
    )
    return base


def _fresh(project: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["python3", "-I", str(FRESH), str(project)],
                          capture_output=True, text=True)


def test_lock_freshness_accepts_the_committed_locks_and_a_mirror_rewritten_one(tmp_path):
    root = Path(__file__).parents[2]
    for project in ("backend", "infra"):
        out = _fresh(root / project)
        assert out.returncode == 0, out.stderr
        assert "matches pyproject.toml" in out.stdout
    # the index-mirror drift itself (registry URLs only) is NOT staleness
    locked = [{"name": "fastapi", "specifier": ">=0.115,<1"}]
    mirror = _project(tmp_path / "mirror", ["fastapi>=0.115, <1"], locked,
                      registry="https://pypi.tuna.tsinghua.edu.cn/simple")
    assert _fresh(mirror).returncode == 0


def test_lock_freshness_fails_loudly_on_a_dependency_the_lock_does_not_record(tmp_path):
    locked = [{"name": "fastapi", "specifier": ">=0.115,<1"}]
    stale = _project(tmp_path / "stale", ["fastapi>=0.115,<1", "six>=1"], locked,
                     registry="https://pypi.org/simple")
    out = _fresh(stale)
    assert out.returncode == 2
    assert "uv.lock is STALE" in out.stderr and "six" in out.stderr
    # a changed specifier is stale too
    bumped = _project(tmp_path / "bumped", ["fastapi>=0.120,<1"], locked,
                      registry="https://pypi.org/simple")
    assert _fresh(bumped).returncode == 2


def test_a_stale_lock_aborts_the_update_in_step_6_before_any_sync(scratch_repo):
    (scratch_repo / "scripts" / "uv_lock_fresh.py").write_text(FRESH.read_text())
    locked = [{"name": "fastapi", "specifier": ">=0.115,<1"}]
    _project(scratch_repo / "backend", ["fastapi>=0.115,<1", "six>=1"], locked,
             registry="https://pypi.org/simple")
    _git(scratch_repo, "add", "-A")
    _git(scratch_repo, "commit", "-q", "-m", "stale lock")
    out = _dry_run(scratch_repo)
    assert out.returncode != 0
    assert "the committed uv.lock is stale against pyproject.toml — run" in out.stderr
    assert "backend/uv.lock is STALE" in out.stderr
    assert not any("sync --frozen" in line for line in _plan_lines(out.stdout))


# ── The integration repository: Launchpad is `launchpad/`, a subdirectory ─────────────────
# The repository is launchpad-coa-cn; a host checks out only its launchpad/ subdirectory and
# /home/ubuntu/launchpad is a symlink to it. The repository root is not the Launchpad
# root: there is no "$ROOT/.git", and unless told otherwise `git diff --name-only` and
# `git status --porcelain` name paths with a `launchpad/` prefix that none of the script's
# checks (the uv.lock drift rule among them) would match. Every test above already runs in
# that layout (the fixture); these pin what is specific to it.


def _commit_outside_launchpad(repo: Path, text: str = "coa change\n") -> str:
    """A commit that touches only coa/ — what a COA release looks like to this host."""
    top = _top(repo)
    with (top / "coa" / "README.md").open("a") as fh:
        fh.write(text)
    _git(top, "add", "coa/README.md")
    _git(top, "commit", "-q", "-m", "coa only")
    return _head(repo)


def _incoming(repo: Path, new: str, old: str) -> None:
    """Leave `new` as the tip a fetch put in origin/release/stable, the checkout at `old`."""
    _git(repo, "update-ref", "refs/remotes/origin/release/stable", new)
    _git(repo, "reset", "-q", "--hard", old)


def _stamped_dist(repo: Path, sha: str) -> None:
    dist = repo / "frontend" / "dist"
    dist.mkdir(parents=True, exist_ok=True)
    (dist / ".launchpad-build").write_text(sha + "\n")
    (repo / "frontend" / "node_modules").mkdir(exist_ok=True)


def _subtree(repo: Path, commit: str) -> str:
    return _git(repo, "rev-parse", f"{commit}:launchpad").strip()


RECORD_WRITE = re.compile(
    r"^\+ printf ([0-9a-f]{40}) ([0-9a-f]{64}) \| as_owner_env tee data/backend-tree$")


def _planned_record(plan: str) -> tuple[str, str] | None:
    """(tree, digest of the start inputs) a plan says step 14 will record, if it says so."""
    found = [RECORD_WRITE.match(line) for line in _plan_lines(plan)]
    found = [match for match in found if match]
    assert len(found) <= 1, found
    return (found[0].group(1), found[0].group(2)) if found else None


def _restarted_on(repo: Path, tree: str, inputs: str | None = None) -> Path:
    """The record step 14 of an earlier real update left: the Launchpad subtree the backend
    was last restarted on and the digest of what it read when it started (a dry run writes
    nothing, so the tests stage it). The digest is the script's own, for the files as they
    stand now — what a restart at this moment would record."""
    if inputs is None:
        plan = _dry_run(repo)
        assert plan.returncode == 0, plan.stderr
        inputs = _planned_record(plan.stdout)[1]
    record = repo / "data" / "backend-tree"
    record.parent.mkdir(exist_ok=True)
    record.write_text(f"{tree} {inputs}".strip() + "\n")
    return record


def test_preflight_names_the_subdirectory_the_checkout_is(scratch_repo):
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "subdir=launchpad/" in out.stdout
    assert f"1/14 preflight ({scratch_repo.resolve()} · from script location)" in out.stdout


def test_the_repository_top_level_is_refused_as_the_checkout(scratch_repo):
    # the easy mistake: --root /home/ubuntu/launchpad-coa-cn instead of …/launchpad. It IS a
    # git checkout, so only the Launchpad marker stops it — in step 1, before the ledger
    # copy, the fetch and the checkout move
    copy = _copy_outside(scratch_repo)
    out = _dry_run_copy(copy, copy.parent, "--root", str(_top(scratch_repo)))
    assert out.returncode == 1
    assert "is not the Launchpad root of a git checkout" in out.stderr
    assert "launchpad/ subdirectory" in out.stderr and "--root <checkout>" in out.stderr
    assert "3/14 local changes" not in out.stdout and "git fetch" not in out.stdout


def test_a_symlink_to_the_subdirectory_is_the_checkout_a_host_has(scratch_repo):
    # /home/ubuntu/launchpad -> /home/ubuntu/launchpad-coa-cn/launchpad: `.git` is found from
    # the physical path, every path the plan prints keeps the symlink's name (the systemd
    # unit, the nginx site and the env file's cache dirs are written with it), and the owner
    # is the directory's — the link itself may belong to someone else (`stat -L`)
    link = _scratch(scratch_repo) / "launchpad"
    link.symlink_to(scratch_repo)
    copy = _copy_outside(scratch_repo)
    _nginx_site(scratch_repo, OLD_SITE_TLS)
    out = _dry_run_copy(copy, copy.parent, "--root", str(link),
                        env={"LAUNCHPAD_NGINX_SITE": str(_nginx_site_path(scratch_repo))})
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"1/14 preflight ({link} · from --root)" in plan
    assert f"owner={getpass.getuser()} " in plan and "subdir=launchpad/" in plan
    assert f"dist={link}/frontend/dist" in plan          # step 12 renders for the link path
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'OWNER="$(stat -L -c %U "$ROOT")"' in text and 'stat -L -c %u "$ROOT"' in text
    assert '[ -e "$ROOT/.git" ]' not in text


def test_a_local_change_outside_launchpad_is_not_this_scripts_business(scratch_repo):
    # a host checks nothing out there; the rule is about the Launchpad tree
    (_top(scratch_repo) / "coa" / "README.md").write_text("edited\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "local changes besides uv.lock drift" not in out.stderr
    step3 = out.stdout[out.stdout.index("3/14 local changes"):out.stdout.index("4/14 fetch")]
    assert "clean" in step3


def test_an_update_that_only_changed_coa_is_not_a_new_launchpad_version(scratch_repo):
    """The repository's commit id moves when COA is released. To this host that is the same
    Launchpad — same subtree id, and the one its backend was restarted on — so nothing is
    rebuilt and the backend is NOT restarted; build-info still records the commit the
    checkout is on, with the subtree beside it."""
    old = _head(scratch_repo)
    _stamped_dist(scratch_repo, old)
    record = _restarted_on(scratch_repo, _subtree(scratch_repo, old))
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    assert _subtree(scratch_repo, old) == _subtree(scratch_repo, new)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"{old} -> {new} (0 files)" in plan           # --relative: coa/ is not listed
    assert f"launchpad/ is identical in both commits (tree {_subtree(scratch_repo, new)})" in plan
    assert "frontend deps unchanged" in plan and "keeping dist/" in plan
    assert not [c for c in _plan_lines(plan) if "npm ci" in c or "npm run build" in c]
    assert "cdk: no CDK-owned changes" in plan
    step13 = plan[plan.index("13/14 restart"):plan.index("14/14 health")]
    assert "skipped — launchpad/ is identical" in step13
    assert "launchpad-backend was last restarted on that tree, with what it reads when it " \
        "starts unchanged since" in step13
    # a dry run cannot know what steps 9–12c would rewrite, and says so
    assert ("(dry run: nothing was changed, so this is the plan as the files stand — the real "
            "run restarts if steps 9–12c change the env file, the config or the unit)") in step13
    assert "systemctl restart" not in plan
    # the record stands: nothing plans to remove or rewrite it
    assert "data/backend-tree" not in "\n".join(_plan_lines(plan)) and record.exists()
    [info] = [ln for ln in plan.splitlines() if "as_owner_env tee data/build-info.json" in ln]
    assert f'"sha": "{new}"' in info and f'"dist_built_from": "{old}"' in info
    assert f'"tree": "{_subtree(scratch_repo, new)}"' in info
    assert _summary(plan).endswith(
        "· branch release/stable · launchpad unchanged, not restarted · cdk: no changes ══")


@pytest.mark.parametrize("recorded", [None, "0" * 40, ""])
def test_a_coa_only_update_restarts_unless_the_backend_is_known_to_run_this_code(
    scratch_repo, recorded
):
    """"Same subtree in both commits" says what THIS run moved, not what the backend
    runs: an earlier update that moved the code and ended without a restart leaves no record
    (or, on a host somebody moved by hand, a record of other code) — and then it restarts."""
    old = _head(scratch_repo)
    _stamped_dist(scratch_repo, old)
    if recorded is not None:
        _restarted_on(scratch_repo, recorded)
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    tree = _subtree(scratch_repo, new)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert (f"launchpad/ is identical in both commits (tree {tree}), but there is no record of "
            "the tree launchpad-backend was last restarted on (data/backend-tree)") in plan
    assert "frontend deps unchanged" in plan and "keeping dist/" in plan   # nothing is rebuilt
    lines = _plan_lines(plan)
    assert "+ systemctl restart launchpad-backend" in lines
    # the restarted backend's code is what gets recorded — after the restart
    assert _planned_record(plan)[0] == tree
    write = next(i for i, line in enumerate(lines) if RECORD_WRITE.match(line))
    assert lines.index("+ systemctl restart launchpad-backend") < write
    # a record of other code is removed before anything else moves
    drop = f"{WRITER_PREFIX}rm -f data/backend-tree"
    assert (drop in lines) == (recorded is not None)
    assert "launchpad unchanged" not in _summary(plan)


def _change_env_file(repo: Path) -> None:
    (repo / "no-such-env").write_text("LAUNCHPAD_DISPLAY_TIMEZONE=UTC\n")


def _change_config(repo: Path) -> None:
    (repo / "config").mkdir()
    (repo / "config" / "launchpad.yaml").write_text("region: cn-north-1\n")


def _change_unit(repo: Path) -> None:
    _systemd_dir(repo).mkdir(parents=True, exist_ok=True)
    (_systemd_dir(repo) / "launchpad-backend.service").write_text(
        "[Service]\nExecStart=/usr/local/bin/uv run --frozen uvicorn app.main:app\n")


def _change_unit_dropin(repo: Path) -> None:
    dropin = _systemd_dir(repo) / "launchpad-backend.service.d"
    dropin.mkdir(parents=True)
    (dropin / "origin.conf").write_text("[Service]\nEnvironment=LAUNCHPAD_X=1\n")


@pytest.mark.parametrize("change", [_change_env_file, _change_config, _change_unit,
                                    _change_unit_dropin])
def test_a_coa_only_update_restarts_when_what_the_backend_reads_at_start_changed(
    scratch_repo, change
):
    """The same code restarted on another env file, config or unit is not the backend that
    is running: the record carries a digest of those files as they were at the restart, and
    a difference restarts. It is looked for before this run rewrites anything (here) and
    again in step 13, for what steps 9–12c changed (the real runs)."""
    old = _head(scratch_repo)
    _stamped_dist(scratch_repo, old)
    tree = _subtree(scratch_repo, old)
    record = _restarted_on(scratch_repo, tree)
    started_with = record.read_text().split()[1]
    change(scratch_repo)
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    step5 = plan[plan.index("5/14 fast-forward"):plan.index("6/14 dependencies")]
    assert (f"launchpad/ is identical in both commits (tree {tree}), but there is no record of "
            "the tree launchpad-backend was last restarted on (data/backend-tree): it was "
            "removed above") in step5
    assert ("what launchpad-backend reads when it starts is not what it was restarted with — "
            "changed since that restart") in step5
    lines = _plan_lines(plan)
    # before the code moves, and long before the steps that may rewrite those files
    assert lines.index(f"{WRITER_PREFIX}rm -f data/backend-tree") < lines.index(
        "+ as_owner git merge --ff-only origin/release/stable")
    assert lines.index("+ systemctl daemon-reload") + 1 == lines.index(
        "+ systemctl restart launchpad-backend")
    planned = _planned_record(plan)
    assert planned[0] == tree and planned[1] != started_with
    assert "launchpad unchanged" not in _summary(plan)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of any mode")
def test_a_start_input_that_cannot_be_read_is_not_known(scratch_repo):
    """Not being able to tell is not "unchanged": the record goes and the backend restarts;
    nothing is recorded for a restart whose inputs could not be read either."""
    old = _head(scratch_repo)
    _change_config(scratch_repo)
    _restarted_on(scratch_repo, _subtree(scratch_repo, old))
    (scratch_repo / "config" / "launchpad.yaml").chmod(0)
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    lines = _plan_lines(out.stdout)
    assert lines.index(f"{WRITER_PREFIX}rm -f data/backend-tree") < lines.index(
        "+ systemctl restart launchpad-backend")
    assert _planned_record(out.stdout) is None
    (scratch_repo / "config" / "launchpad.yaml").chmod(0o644)
    assert "launchpad unchanged" not in _summary(out.stdout)


def test_the_digest_does_not_depend_on_how_the_checkout_was_named(scratch_repo, tmp_path):
    """The same host reached through the symlink (/home/ubuntu/launchpad) or by its physical
    path is the same host: a different spelling of --root must not look like a change."""
    _change_config(scratch_repo)
    link = tmp_path / "launchpad-link"
    link.symlink_to(scratch_repo)
    direct = _dry_run(scratch_repo)
    linked = _dry_run(scratch_repo, "--root", str(link))
    assert direct.returncode == 0 and linked.returncode == 0, direct.stderr + linked.stderr
    assert _planned_record(direct.stdout) == _planned_record(linked.stdout) is not None


def _has_locale(name: str) -> bool:
    listed = subprocess.run(["locale", "-a"], capture_output=True, text=True).stdout.split()
    return name.lower().replace("-", "") in {x.lower().replace("-", "") for x in listed}


@pytest.mark.skipif(not _has_locale("en_US.utf8"), reason="needs the en_US.utf8 locale")
def test_the_digest_does_not_depend_on_the_callers_locale(scratch_repo):
    """Drop-ins are listed by a glob, which sorts by the locale: `B.conf` before `a.conf` in
    C, after it in en_US. An operator's ssh session and an SSM command do not share one."""
    dropins = _systemd_dir(scratch_repo) / "launchpad-backend.service.d"
    dropins.mkdir(parents=True)
    for name in ("B.conf", "a.conf"):
        (dropins / name).write_text(f"[Service]\nEnvironment=X_{name[0]}=1\n")
    in_c = _dry_run(scratch_repo, env={"LC_ALL": "C"})
    in_en = _dry_run(scratch_repo, env={"LC_ALL": "en_US.utf8"})
    assert in_c.returncode == 0 and in_en.returncode == 0, in_c.stderr + in_en.stderr
    assert _planned_record(in_c.stdout) == _planned_record(in_en.stdout) is not None


def test_the_first_boot_forgets_what_an_earlier_instance_recorded_about_its_backend():
    """`data/` is on a volume that outlives the instance. A new instance starts a backend of
    its own on its own checkout, so before the unit starts the first boot removes what the
    previous one wrote down about its process: the commit it ran (`/api/health` would serve
    it ahead of the dist stamp) and what it was last restarted on (the update would skip a
    restart by it)."""
    body = (SCRIPT.parents[1] / "infra" / "ec2" / "bootstrap-host.sh").read_text(encoding="utf-8")
    forget = 'rm -f "$LEDGER_DIR/build-info.json" "$LEDGER_DIR/backend-tree"\n'
    assert body.count(forget) == 1
    assert body.index('LEDGER_DIR="$(readlink -f /home/ubuntu/launchpad)/data"') \
        < body.index(forget) < body.index("systemctl enable --now launchpad-backend")
    # the names are the ones the update and the health route use
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'BACKEND_TREE_FILE="data/backend-tree"' in text
    assert 'BUILD_INFO="data/build-info.json"' in text


def test_a_record_of_the_tree_alone_restarts(scratch_repo):
    old = _head(scratch_repo)
    _restarted_on(scratch_repo, _subtree(scratch_repo, old), inputs="")
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "+ systemctl restart launchpad-backend" in _plan_lines(out.stdout)
    assert "launchpad unchanged" not in _summary(out.stdout)


def test_the_digest_names_no_content_of_what_the_backend_reads(scratch_repo):
    """The env file holds secrets: the plan and the record carry one combined digest —
    never a line of the file, never a digest of it alone."""
    import hashlib

    env_file = scratch_repo / "no-such-env"
    env_file.write_text("LAUNCHPAD_ADMIN_PASSWORD=not-a-real-one-just-a-test-value\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "not-a-real-one-just-a-test-value" not in out.stdout + out.stderr
    assert hashlib.sha256(env_file.read_bytes()).hexdigest() not in out.stdout + out.stderr
    assert _planned_record(out.stdout)


def test_a_launchpad_change_removes_the_record_of_what_the_backend_runs(scratch_repo):
    """The record names the code on disk only while that code has not moved: a run that
    moves it removes the record in step 5, and only a restart that answers writes it again."""
    old = _head(scratch_repo)
    _restarted_on(scratch_repo, _subtree(scratch_repo, old))
    new = _commit(scratch_repo, "backend/app.py", "print('new')\n")
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo, "--no-restart")
    assert out.returncode == 0, out.stderr
    lines = _plan_lines(out.stdout)
    # removed before the code moves: an update that dies in between leaves no record
    drop = lines.index(f"{WRITER_PREFIX}rm -f data/backend-tree")
    assert drop < lines.index("+ as_owner git merge --ff-only origin/release/stable")
    assert lines.count(f"{WRITER_PREFIX}rm -f data/backend-tree") == 1
    assert not [line for line in lines if "tee data/backend-tree" in line]
    # said for what it is: the record named the code on disk, and this run moves that code
    assert (f"this update moves the Launchpad code (tree {_subtree(scratch_repo, old)} -> "
            f"{_subtree(scratch_repo, new)}, {new[:8]}) — data/backend-tree") in out.stdout
    assert "last restarted on other code" not in out.stdout
    step13 = out.stdout[out.stdout.index("13/14 restart"):out.stdout.index("14/14 health")]
    assert ("skipped (--no-restart) — nothing records that launchpad-backend was restarted on "
            f"this code (tree {_subtree(scratch_repo, new)})") in step13


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of any mode")
def test_a_record_that_cannot_be_read_is_not_known(scratch_repo):
    old = _head(scratch_repo)
    record = _restarted_on(scratch_repo, _subtree(scratch_repo, old))
    record.chmod(0)
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    lines = _plan_lines(out.stdout)
    assert f"{WRITER_PREFIX}rm -f data/backend-tree" in lines
    assert "+ systemctl restart launchpad-backend" in lines
    assert ("data/backend-tree cannot be read as a record of a restart (a tree and a digest) — "
            "data/backend-tree (tree unreadable) is removed") in out.stdout


@pytest.mark.parametrize("flags", [(), ("--ref", "v9.9.9")])
def test_a_record_of_other_code_is_removed_even_when_nothing_restarts(scratch_repo, flags):
    """The record, while it exists, names the code on disk — whatever the run goes on to do
    (here nothing: --no-restart; with a ref a dry run has not fetched, it plans in place)."""
    _restarted_on(scratch_repo, "0" * 40)
    out = _dry_run(scratch_repo, "--no-restart", *flags)
    assert out.returncode == 0, out.stderr
    assert _plan_lines(out.stdout).count(f"{WRITER_PREFIX}rm -f data/backend-tree") == 1
    assert "skipped (--no-restart) — nothing records that launchpad-backend" in out.stdout


def test_a_record_naming_the_incoming_code_is_removed_when_the_disk_held_other_code(scratch_repo):
    """Back to the code the backend was once restarted on (an update interrupted between
    the checkout and the removal leaves such a record): the process ran while other code
    was on disk, so the record is not believed just because it names where this run lands."""
    old = _head(scratch_repo)
    new = _commit(scratch_repo, "backend/app.py", "print('new')\n")
    _restarted_on(scratch_repo, _subtree(scratch_repo, new))
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo, "--no-restart")
    assert out.returncode == 0, out.stderr
    assert f"{WRITER_PREFIX}rm -f data/backend-tree" in _plan_lines(out.stdout)
    assert "skipped (--no-restart) — nothing records that launchpad-backend" in out.stdout


def test_a_launchpad_change_in_the_same_range_still_restarts(scratch_repo):
    old = _head(scratch_repo)
    _stamped_dist(scratch_repo, old)
    _restarted_on(scratch_repo, _subtree(scratch_repo, old))
    _commit_outside_launchpad(scratch_repo)
    new = _commit(scratch_repo, "backend/app.py", "print('new')\n")
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"{old} -> {new} (1 files)" in plan           # backend/app.py — not coa/README.md
    assert "identical in both commits" not in plan
    assert "systemctl restart launchpad-backend" in plan
    assert "launchpad unchanged" not in _summary(plan)


def test_rerunning_on_the_same_commit_still_restarts(scratch_repo):
    # "unchanged" is about a run that MOVED the commit; a re-run in place is the operator
    # asking for the idempotent repair and the restart — also on a host whose
    # backend is known to run this very code
    tree = _subtree(scratch_repo, _head(scratch_repo))
    _restarted_on(scratch_repo, tree)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    assert "identical in both commits" not in out.stdout
    # the restart ends what was known about the process: the record goes first and comes
    # back only when the new process answers
    lines = _plan_lines(out.stdout)
    restart = lines.index("+ systemctl restart launchpad-backend")
    assert lines.index(f"{WRITER_PREFIX}rm -f data/backend-tree") < restart
    assert _planned_record(out.stdout)[0] == tree
    assert restart < next(i for i, line in enumerate(lines) if RECORD_WRITE.match(line))


def test_full_overrides_the_unchanged_subtree_shortcut(scratch_repo):
    old = _head(scratch_repo)
    _restarted_on(scratch_repo, _subtree(scratch_repo, old))
    new = _commit_outside_launchpad(scratch_repo)
    _incoming(scratch_repo, new, old)
    out = _dry_run(scratch_repo, "--full")
    assert out.returncode == 0, out.stderr
    assert "npm run build" in out.stdout and "systemctl restart launchpad-backend" in out.stdout


# ── --ref <tag|commit>: move a host to exactly one commit, forwards or back ───────────────
# A host created from the EC2 template is pinned to a commit (detached HEAD). `--ref` names
# the next one — a release tag or a full commit id — and a rollback is the same command with
# an older ref. A dry run fetches nothing, so the tests stage the refs in the scratch
# repository and read the plan.


def _release(repo: Path, tag: str, rel: str, text: str) -> str:
    sha = _commit(repo, rel, text)
    _git(repo, "tag", tag, sha)
    return sha


def test_ref_tag_fetches_that_tag_and_checks_out_its_commit_detached(scratch_repo):
    old = _head(scratch_repo)
    new = _release(scratch_repo, "v1.0.9", "backend/app.py", "print('1.0.9')\n")
    _git(scratch_repo, "checkout", "-q", "--detach", old)
    out = _dry_run(scratch_repo, "--ref", "v1.0.9")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert "ref=v1.0.9 (tag)" in plan
    # the explicit, non-forced refspec: a tag the bundle has elsewhere is refused by git
    assert f"git fetch {BUNDLE} refs/tags/v1.0.9:refs/tags/v1.0.9" in plan
    assert "+refs/tags" not in plan and "--force" not in plan
    assert f"git -c advice.detachedHead=false checkout --detach {new}" in plan
    assert "git merge" not in plan and "--prune" not in plan
    assert "forward: v1.0.9 is ahead" in plan
    assert f"{old} -> {new} (1 files)" in plan
    [info] = [ln for ln in plan.splitlines() if "as_owner_env tee data/build-info.json" in ln]
    assert f'"sha": "{new}"' in info and '"ref": "v1.0.9"' in info and '"branch": ""' in info
    assert "systemctl restart launchpad-backend" in plan
    assert f"· {old} -> {new} · ref v1.0.9 · cdk:" in _summary(plan)


def test_ref_to_an_older_tag_is_a_rollback_and_says_what_does_not_go_back(scratch_repo):
    base = _head(scratch_repo)
    _git(scratch_repo, "tag", "v1.0.8", base)
    _stamped_dist(scratch_repo, base)
    _commit(scratch_repo, "frontend/src/main.tsx", "new ui\n")
    newer = _commit(scratch_repo, "infra/stacks/base_stack.py", "# newer stack\n")
    _git(scratch_repo, "tag", "v1.1.0", newer)
    (scratch_repo / "frontend" / "dist" / ".launchpad-build").write_text(newer + "\n")
    _git(scratch_repo, "checkout", "-q", "--detach", newer)
    out = _dry_run(scratch_repo, "--ref", "v1.0.8")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"git -c advice.detachedHead=false checkout --detach {base}" in plan
    step5 = plan[plan.index("5/14 check out tag v1.0.8"):plan.index("6/14 dependencies")]
    assert "ROLLBACK: v1.0.8 is BEHIND the commit this host was on" in step5
    assert "data/launchpad.db keeps every row and schema change the newer version wrote" in step5
    assert "AWS resources the newer version created or changed stay" in step5
    assert f"{newer} -> {base} (2 files)" in step5
    # the CDK-owned file that differs is reported exactly as on a forward update
    assert "WARNING: CDK-owned files changed" in step5 and "infra/stacks/base_stack.py" in step5
    assert "cdk: pending (1 file" in _summary(plan)
    # the bundle built from the newer frontend/ is rebuilt for the older one
    assert "frontend/ changed since" in plan and "npm run build" in plan
    # a rollback is not a restore: the step says there is no copy of the ledger to go back to
    assert "there is no copy of it from before: nothing backs the ledger up" in step5
    assert "ledger backup" not in plan and ".bak-" not in plan
    assert "systemctl restart launchpad-backend" in plan


def test_ref_commit_fetches_the_commit_itself(scratch_repo):
    old = _head(scratch_repo)
    new = _commit(scratch_repo, "backend/app.py", "print('pinned')\n")
    _git(scratch_repo, "checkout", "-q", "--detach", old)
    out = _dry_run(scratch_repo, "--ref", new)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"ref={new} (commit)" in plan
    assert f"git fetch {BUNDLE} {new}" in plan
    assert f"git -c advice.detachedHead=false checkout --detach {new}" in plan
    assert f'"ref": "{new}"' in plan


def test_ref_already_checked_out_is_a_rerun_in_place(scratch_repo):
    _git(scratch_repo, "tag", "v1.0.8")
    out = _dry_run(scratch_repo, "--ref", "v1.0.8")
    assert out.returncode == 0, out.stderr
    assert f"already at {_head(scratch_repo)}" in out.stdout
    assert "ROLLBACK" not in out.stdout and "forward:" not in out.stdout
    assert "systemctl restart launchpad-backend" in out.stdout


def test_ref_a_dry_run_cannot_resolve_says_so_and_plans_no_change(scratch_repo):
    head = _head(scratch_repo)
    out = _dry_run(scratch_repo, "--ref", "v9.9.9")
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert f"git fetch {BUNDLE} refs/tags/v9.9.9:refs/tags/v9.9.9" in plan
    assert ("tag v9.9.9 is not in this repository yet — the real run fetches it from the "
            "bundle") in plan
    assert "checkout --detach v9.9.9" in plan
    assert f"{head} -> {head} (0 files)" in plan
    # the real run never guesses: after the fetch the ref must resolve
    text = SCRIPT.read_text(encoding="utf-8")
    assert ('[ "$DRY_RUN" = 1 ] || die "$REF_KIND $REF did not resolve to a commit '
            'after the fetch"') in text


@pytest.mark.parametrize("ref", ["bad..name", "with space", "-x", "ends.lock"])
def test_ref_that_is_neither_a_full_commit_id_nor_a_tag_name_is_refused(scratch_repo, ref):
    out = _dry_run(scratch_repo, "--ref", ref)
    assert out.returncode != 0
    assert "neither a full 40-character commit id nor a valid tag name" in out.stderr
    assert "git fetch" not in out.stdout and "3/14 local changes" not in out.stdout


def test_an_abbreviated_commit_id_is_treated_as_a_tag_name_never_guessed(scratch_repo):
    # a bundle is not asked for an abbreviated id; asking for it as a tag fails there, loudly
    short = _head(scratch_repo)[:12]
    out = _dry_run(scratch_repo, "--ref", short)
    assert out.returncode == 0, out.stderr
    assert f"ref={short} (tag)" in out.stdout
    assert f"git fetch {BUNDLE} refs/tags/{short}:refs/tags/{short}" in out.stdout


def test_an_update_without_a_bundle_is_refused_before_anything_is_read(scratch_repo):
    # a host has no remote: without the bundle there is nothing to fetch from
    out = subprocess.run(
        ["bash", str(scratch_repo / "scripts" / "host-update.sh"), "--dry-run", "--ref", "v1.0.8"],
        cwd=scratch_repo, capture_output=True, text=True)
    assert out.returncode == 2
    assert "--bundle s3://<artifact bucket>/bundles/<commit>.bundle" in out.stderr
    assert out.stdout == ""
    out = subprocess.run(["bash", str(SCRIPT), "--bundle"], capture_output=True, text=True)
    assert out.returncode == 2 and "--bundle needs a value" in out.stderr


def test_the_script_names_no_git_server_and_no_key_for_one():
    text = SCRIPT.read_text(encoding="utf-8")
    for word in ("github", "GIT_SSH_COMMAND", "known_hosts", "id_ed25519", "deploy key",
                 "fetch origin", "fetch --prune"):
        assert word not in text, word


def test_ref_and_branch_together_are_refused():
    out = subprocess.run(["bash", str(SCRIPT), "--ref", "v1.0.8", "--branch", "main"],
                         capture_output=True, text=True)
    assert out.returncode == 2
    assert "--ref and --branch are two different updates" in out.stderr
    out = subprocess.run(["bash", str(SCRIPT), "--ref"], capture_output=True, text=True)
    assert out.returncode == 2 and "--ref needs a value" in out.stderr


def test_a_pinned_host_must_be_told_its_target(scratch_repo):
    # the first boot leaves a detached HEAD; "the checked-out branch" does not exist
    _git(scratch_repo, "checkout", "-q", "--detach")
    out = _dry_run(scratch_repo)
    assert out.returncode == 1
    assert "pinned to a commit (detached HEAD)" in out.stderr
    assert "--ref <tag|commit>" in out.stderr and "--branch <name>" in out.stderr
    assert "3/14 local changes" not in out.stdout
    # either flag is an answer
    assert _dry_run(scratch_repo, "--branch", "release/stable").returncode == 0
    _git(scratch_repo, "tag", "v1.0.8")
    assert _dry_run(scratch_repo, "--ref", "v1.0.8").returncode == 0


# ── The CDK CLI is pinned and the account's bootstrap stack is only read ─────────────────
# infra/ec2/cdk-cli.sh (unit-tested in infra/tests/test_cdk_cli.py) holds the pin and the
# read-only check; this file pins how step 9 uses it. `cdk bootstrap` upgrades the stack the
# whole account shares whenever the CLI running it is newer — a host never runs it.


def _step9(plan: str) -> str:
    return plan[plan.index("9/14 cdk"):plan.index("10/14 bootstrap")]


def test_with_cdk_reads_the_bootstrap_stack_and_never_bootstraps(scratch_repo):
    out = _dry_run(scratch_repo, "--with-cdk",
                   env={"LAUNCHPAD_ENV_NAME": "t1", "LAUNCHPAD_REGION": "cn-northwest-1"})
    assert out.returncode == 0, out.stderr
    step9 = _step9(out.stdout)
    # a dry run prints the check instead of calling AWS
    assert "+ require_cdk_toolkit cn-northwest-1" in step9
    assert step9.index("require_cdk_toolkit") < step9.index("--check-memory-admin") < step9.index(
        "cdk deploy --all")
    assert f"cdk cli: {CDK_PIN} (the version pinned in infra/ec2/cdk-cli.sh)" in step9
    assert "npm install --global" not in out.stdout      # already the pinned CLI
    commands = _plan_lines(out.stdout)
    assert not [c for c in commands if "cdk bootstrap" in c or " bootstrap aws://" in c]
    # and nowhere in the script is `cdk bootstrap` a command: only prose names it
    for n, line in enumerate(SCRIPT.read_text(encoding="utf-8").splitlines(), 1):
        code = line.split("#", 1)[0]
        if "cdk bootstrap" in code:
            assert code.lstrip().startswith("echo "), f"{n}: {line.strip()}"


def test_with_cdk_installs_the_pinned_cli_when_the_host_has_another(scratch_repo):
    other = _fake_bin(_scratch(scratch_repo), "2.9999.0")
    out = _dry_run(scratch_repo, "--with-cdk",
                   env={"LAUNCHPAD_ENV_NAME": "t1",
                        "PATH": f"{other}{os.pathsep}{os.environ['PATH']}"})
    assert out.returncode == 0, out.stderr
    step9 = _step9(out.stdout)
    assert f"cdk cli: 2.9999.0 -> {CDK_PIN} (the pin in infra/ec2/cdk-cli.sh)" in step9
    install = (f"+ npm install --global --no-audit --no-fund --cache /root/.npm "
               f"aws-cdk@{CDK_PIN}")
    assert install in step9
    # as root (a global install) with root's own cache — never the owner's cache under data/
    assert f"{WRITER_PREFIX}npm install --global" not in step9
    assert step9.index(install) < step9.index("cdk deploy --all")
    assert "aws-cdk@latest" not in out.stdout
    # the real run re-checks what landed before it deploys
    text = SCRIPT.read_text(encoding="utf-8")
    assert 'require_cdk_cli || die "the cdk on PATH is still not $LAUNCHPAD_CDK_CLI_VERSION' in text


def test_a_plain_update_touches_neither_the_cli_nor_the_bootstrap_stack(scratch_repo):
    other = _fake_bin(_scratch(scratch_repo), "2.9999.0")
    out = _dry_run(scratch_repo, env={"PATH": f"{other}{os.pathsep}{os.environ['PATH']}"})
    assert out.returncode == 0, out.stderr
    assert "require_cdk_toolkit" not in out.stdout
    assert "npm install --global" not in out.stdout and "cdk cli:" not in out.stdout


def test_with_cdk_needs_the_pin_file_in_the_checkout(scratch_repo):
    _git(scratch_repo, "rm", "-q", "infra/ec2/cdk-cli.sh")
    _git(scratch_repo, "commit", "-q", "-m", "no pin file")
    out = _dry_run(scratch_repo, "--with-cdk", env={"LAUNCHPAD_ENV_NAME": "t1"})
    assert out.returncode == 1
    assert "no infra/ec2/cdk-cli.sh in this checkout" in out.stderr
    assert "cdk deploy" not in out.stdout


# ── 12a. console certificate (the entry CA's, renewed in Secrets Manager) ──────────────
TLS_REFRESH_LIB = SCRIPT.parents[1] / "infra" / "ec2" / "entry-tls-refresh.sh"


def _cert_run(repo: Path, env_file: Path, tls_dir: Path) -> subprocess.CompletedProcess:
    return _dry_run(repo, "--branch", "main", env={
        "LAUNCHPAD_ENV_FILE": str(env_file), "LAUNCHPAD_TLS_DIR": str(tls_dir)})


def test_certificate_step_plans_the_fetch_between_the_nginx_site_and_the_origin(scratch_repo):
    shutil.copy2(TLS_REFRESH_LIB, scratch_repo / "infra" / "ec2" / "entry-tls-refresh.sh")
    boot_env = _scratch(scratch_repo) / "service.env"
    boot_env.write_text(
        "LAUNCHPAD_REGION=cn-northwest-1\n"
        "LAUNCHPAD_CONSOLE_TLS_SECRET=coa3-v3-entry/launchpad-tls\n", encoding="utf-8")
    tls_dir = _scratch(scratch_repo) / "tls"
    out = _cert_run(scratch_repo, boot_env, tls_dir)
    assert out.returncode == 0, out.stderr
    plan = out.stdout
    assert plan.index("12/14 nginx site") < plan.index("12a/14 console certificate") < plan.index(
        "12b/14 public origin")
    assert ("entry-tls-cert.sh --secret coa3-v3-entry/launchpad-tls --region cn-northwest-1 "
            f"--out-dir {tls_dir}") in plan
    step = plan[plan.index("12a/14"):plan.index("12b/14")]
    assert "+ bash " in step                      # --dry-run prints the fetch, runs nothing
    assert "nginx not reloaded" in step and not tls_dir.exists()


def test_certificate_step_follows_a_replaced_entry_ca_after_the_certificate(scratch_repo):
    """The CA's own certificate is fetched AFTER the certificate it issued (it is only
    installed once the console serves a certificate of its), to the copy the backend and
    nginx trust."""
    for name in ("entry-tls-refresh.sh", "entry-ca-cert.sh"):
        shutil.copy2(TLS_REFRESH_LIB.with_name(name), scratch_repo / "infra" / "ec2" / name)
    boot_env = _scratch(scratch_repo) / "service.env"
    boot_env.write_text(
        "LAUNCHPAD_REGION=cn-northwest-1\n"
        "LAUNCHPAD_CONSOLE_TLS_SECRET=coa3-v3-entry/launchpad-tls\n"
        "LAUNCHPAD_ENTRY_CA_PARAMETER=/coa3/v3/entry/ca-certificate\n", encoding="utf-8")
    tls_dir, ca_file = _scratch(scratch_repo) / "tls", _scratch(scratch_repo) / "entry-ca.pem"
    out = _dry_run(scratch_repo, "--branch", "main", env={
        "LAUNCHPAD_ENV_FILE": str(boot_env), "LAUNCHPAD_TLS_DIR": str(tls_dir),
        "LAUNCHPAD_ENTRY_CA_FILE": str(ca_file)})
    assert out.returncode == 0, out.stderr
    step = out.stdout[out.stdout.index("12a/14"):out.stdout.index("12b/14")]
    assert step.index("entry-tls-cert.sh --secret") < step.index("entry-ca-cert.sh --parameter")
    assert ("entry-ca-cert.sh --parameter /coa3/v3/entry/ca-certificate --region cn-northwest-1 "
            f"--out {ca_file} --served-cert {tls_dir}/cert.pem") in step
    assert "entry CA unchanged — nginx not reloaded" in step and not ca_file.exists()
    # the default is the file first boot wrote and the site names
    script = SCRIPT.read_text(encoding="utf-8")
    site = TLS_REFRESH_LIB.with_name("nginx-site.sh").read_text(encoding="utf-8")
    default = 'ENTRY_CA_FILE="${LAUNCHPAD_ENTRY_CA_FILE:-/etc/ssl/launchpad-entry-ca.pem}"'
    assert f"\nNGINX_{default}\n" in site and f"\n{default}\n" in script


def test_certificate_step_of_a_checkout_without_the_ca_function_still_runs(scratch_repo):
    """An update to a commit whose library has no CA function: it has the one function."""
    library = TLS_REFRESH_LIB.read_text(encoding="utf-8")
    older = library[:library.index("# Follow a replaced entry CA")] + library[
        library.index("# SHA-256 of the certificate file"):]
    assert "refresh_entry_ca()" not in older and "refresh_entry_tls_cert()" in older
    (scratch_repo / "infra" / "ec2" / "entry-tls-refresh.sh").write_text(older, encoding="utf-8")
    boot_env = _scratch(scratch_repo) / "service.env"
    boot_env.write_text(
        "LAUNCHPAD_REGION=cn-northwest-1\n"
        "LAUNCHPAD_CONSOLE_TLS_SECRET=coa3-v3-entry/launchpad-tls\n"
        "LAUNCHPAD_ENTRY_CA_PARAMETER=/coa3/v3/entry/ca-certificate\n", encoding="utf-8")
    out = _cert_run(scratch_repo, boot_env, _scratch(scratch_repo) / "tls")
    assert out.returncode == 0, out.stderr
    step = out.stdout[out.stdout.index("12a/14"):out.stdout.index("12b/14")]
    assert "entry-tls-cert.sh --secret" in step and "entry-ca-cert.sh" not in step


@pytest.mark.parametrize("content,said", [
    (None, "no readable"),                                      # no service env file at all
    ("LAUNCHPAD_REGION=cn-northwest-1\n", "own self-signed certificate"),  # no secret named
])
def test_certificate_step_is_skipped_on_a_host_without_an_entry_certificate(
    scratch_repo, content, said,
):
    shutil.copy2(TLS_REFRESH_LIB, scratch_repo / "infra" / "ec2" / "entry-tls-refresh.sh")
    boot_env = _scratch(scratch_repo) / "service.env"
    if content is not None:
        boot_env.write_text(content, encoding="utf-8")
    out = _cert_run(scratch_repo, boot_env, _scratch(scratch_repo) / "tls")
    assert out.returncode == 0, out.stderr
    step = out.stdout[out.stdout.index("12a/14"):out.stdout.index("12b/14")]
    assert said in step and "entry-tls-cert.sh --secret" not in step


def test_certificate_step_is_skipped_by_a_checkout_without_the_library(scratch_repo):
    out = _cert_run(scratch_repo, _scratch(scratch_repo) / "none", _scratch(scratch_repo) / "tls")
    assert out.returncode == 0, out.stderr
    assert "skipped — no infra/ec2/entry-tls-refresh.sh in this checkout" in out.stdout


# ─── step 14a: the chat channel's process follows the back end (deploy.md §16.6) ───


def _an_update_outside_launchpad(repo: Path) -> None:
    old = _head(repo)
    _stamped_dist(repo, old)
    _restarted_on(repo, _subtree(repo, old))
    _incoming(repo, _commit_outside_launchpad(repo), old)


def test_a_host_without_a_chat_channel_has_nothing_to_refresh(scratch_repo):
    _an_update_outside_launchpad(scratch_repo)
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    step = out.stdout[out.stdout.index("14a/14 chat channel"):]
    assert out.stdout.index("14/14 health") < out.stdout.index("14a/14 chat channel")
    assert "skipped — no chat channel is registered on this host" in step
    assert "install_feishu_channel.sh" not in step


def test_a_host_with_a_chat_channel_refreshes_its_process_after_the_back_end(scratch_repo):
    _an_update_outside_launchpad(scratch_repo)
    settings = _scratch(scratch_repo) / "etc-feishu"
    settings.mkdir()
    (settings / "channel.env").write_text("LAUNCHPAD_CHANNEL_ID=ch-1\n")
    out = _dry_run(scratch_repo)
    assert out.returncode == 0, out.stderr
    step = out.stdout[out.stdout.index("14a/14 chat channel"):]
    installer = f"{scratch_repo}/scripts/install_feishu_channel.sh"
    assert f"+ bash {installer} --root {scratch_repo}" in step
    assert "skipped" not in step.split("══")[0]

