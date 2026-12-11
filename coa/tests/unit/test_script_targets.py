# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Every script that acts on a deployment names it, refuses the frozen ones, and deploys a known commit.

An account may hold more than one deployment, and they are told apart by name only. A
script that fell back to prefix ``coa`` and environment ``dev`` would name a default
deployment: one forgotten argument would deploy over it, destroy it, or overwrite its
config. The rules, each tested here for each script:

1. no default: without a prefix or without an environment the script stops (exit 2);
2. the frozen environments of the repository's one list (``platform/guard``) are refused (exit 2);
3. a deploy script runs only from a clean checkout of the commit in ``SCL_EXPECT_COMMIT``.

Each refusal must come before the first external command. The scripts run from a copy
of ``scripts/`` in a throwaway git repository, with stand-ins for ``aws``, ``pnpm``,
``docker`` and the other tools first on ``PATH``: every call is logged and fails, so a
refused run must leave the log empty and an accepted run must reach a tool.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import copy_ignore_rules, copy_platform_guard, copy_version, release_commit

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPTS = _ROOT / "scripts"

# Tools a script may call. Each stand-in logs its invocation and fails.
_TOOLS = ("aws", "pnpm", "docker", "finch", "uv", "node", "java", "curl", "cdk", "npx", "gradle")
_STAND_IN = '#!/bin/bash\nprintf \'%s %s\\n\' "$(basename "$0")" "$*" >> "$TOOL_LOG"\nexit 97\n'

# script -> is it a deploy script
_SHELL_SCRIPTS: dict[str, bool] = {
    "deploy.sh": True,
    "deploy-serve.sh": True,
    "destroy.sh": False,
    "preflight-deploy.sh": False,
}
_DEPLOY_SCRIPTS = [name for name, deploys in _SHELL_SCRIPTS.items() if deploys]


def _args(script: str, env: str | None) -> list[str]:
    return [env] if env is not None else []


class _Checkout:
    """A repository holding the product in ``coa/``, as the real one does, with one commit."""

    def __init__(self, tmp_path: Path) -> None:
        self.top = tmp_path / "checkout"
        self.product = self.top / "coa"
        shutil.copytree(_SCRIPTS, self.product / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(_ROOT / "Makefile", self.product / "Makefile")
        self.guard = copy_platform_guard(self.top)
        copy_version(self.top)  # deploy-serve.sh names its image after it
        copy_ignore_rules(self.top, self.product)
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for tool in _TOOLS:
            (self.bin / tool).write_text(_STAND_IN)
            (self.bin / tool).chmod(0o755)
        self.log = tmp_path / "tools.log"
        self.commit = release_commit(self.top)

    def env(self, *, prefix: str | None, commit: str | None, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "CDK_"))}
        env.pop("ENV_NAME", None)
        env.update(PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", TOOL_LOG=str(self.log))
        if prefix is not None:
            env["SCL_PREFIX"] = prefix
        if commit is not None:
            env["SCL_EXPECT_COMMIT"] = commit
        env.update(extra)
        return env

    def run(
        self, script: str, *args: str, prefix: str | None = "coa3", commit: str | None = "", **extra: str
    ) -> subprocess.CompletedProcess[str]:
        """Run a shell script; ``commit=""`` means the checkout's own commit."""
        return subprocess.run(
            ["bash", str(self.product / "scripts" / script), *args],
            env=self.env(prefix=prefix, commit=self.commit if commit == "" else commit, **extra),
            cwd=self.product,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []


@pytest.fixture
def checkout(tmp_path: Path) -> _Checkout:
    return _Checkout(tmp_path)


def _assert_refused(checkout: _Checkout, result: subprocess.CompletedProcess[str], reason: str) -> None:
    assert result.returncode == 2, result.stdout + result.stderr
    assert "refusing to run" in result.stderr
    assert reason in result.stderr
    assert checkout.calls() == [], "a refused run reached an external command"


# ── Rule 1: no default prefix, no default environment ────────────────────────


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
def test_without_an_environment_the_script_stops(checkout: _Checkout, script: str) -> None:
    result = checkout.run(script, *_args(script, None))

    _assert_refused(checkout, result, "no environment name was given and there is no default")


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
def test_an_empty_environment_is_not_an_environment(checkout: _Checkout, script: str) -> None:
    """What `make <target>` without ENV= passes."""
    result = checkout.run(script, *_args(script, ""))

    _assert_refused(checkout, result, "no environment name was given and there is no default")


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
def test_without_a_prefix_the_script_stops(checkout: _Checkout, script: str) -> None:
    result = checkout.run(script, *_args(script, "v3"), prefix=None)

    _assert_refused(checkout, result, "no resource prefix was given and there is no default")


@pytest.mark.parametrize("script", ["deploy.sh"])
def test_an_option_is_not_taken_for_the_environment(checkout: _Checkout, script: str) -> None:
    """`deploy.sh --phase 1` names no environment: it is refused, not read as phase 1 of `dev`."""
    result = checkout.run(script, "--phase", "1")

    _assert_refused(checkout, result, "'--phase' is not a valid environment name")


# ── Rule 2: the frozen environments ──────────────────────────────────────────


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
@pytest.mark.parametrize(("prefix", "env"), [("coa", "dev"), ("COA", "dev"), ("coa", "v3")])
def test_the_frozen_live_environment_is_refused(checkout: _Checkout, script: str, prefix: str, env: str) -> None:
    result = checkout.run(script, *_args(script, env), prefix=prefix)

    _assert_refused(checkout, result, "frozen live environment")


def test_destroy_refuses_the_frozen_environment_whatever_the_confirmation(checkout: _Checkout) -> None:
    result = checkout.run("destroy.sh", "dev", prefix="coa", SCL_DESTROY_YES="1")

    _assert_refused(checkout, result, "frozen live environment")


# ── The rules fail closed ────────────────────────────────────────────────────


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
def test_without_the_list_of_frozen_environments_nothing_runs(checkout: _Checkout, script: str) -> None:
    (checkout.guard / "frozen-environments.json").unlink()

    result = checkout.run(script, *_args(script, "v3"))

    _assert_refused(checkout, result, "the list of frozen environments cannot be read")


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
def test_without_the_guard_module_nothing_runs(checkout: _Checkout, script: str) -> None:
    (checkout.guard / "frozen_guard.py").unlink()

    result = checkout.run(script, *_args(script, "v3"))

    _assert_refused(checkout, result, "the list of frozen environments cannot be read")


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
@pytest.mark.parametrize("status", [127, 1])
def test_when_the_rules_cannot_be_asked_nothing_runs(checkout: _Checkout, script: str, status: int) -> None:
    """Exit 127 is what the shell reports when there is no python3 at all."""
    (checkout.bin / "python3").write_text(f"#!/bin/bash\nexit {status}\n")
    (checkout.bin / "python3").chmod(0o755)

    result = checkout.run(script, *_args(script, "v3"))

    assert result.returncode == 2, result.stdout + result.stderr
    assert checkout.calls() == []


# ── Rule 3: a clean checkout of the commit to deploy ─────────────────────────


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
def test_a_deploy_without_the_commit_to_deploy_stops(checkout: _Checkout, script: str) -> None:
    result = checkout.run(script, "v3", commit=None)

    _assert_refused(checkout, result, "no commit to deploy was given and there is no default")


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
def test_a_deploy_from_another_commit_stops(checkout: _Checkout, script: str) -> None:
    """The checkout stayed at the old commit because the switch to the release failed."""
    release = checkout.commit
    (checkout.product / "VERSION").write_text("9.9.9\n")
    head = release_commit(checkout.top)

    result = checkout.run(script, "v3", commit=release)

    _assert_refused(checkout, result, f"is at {head}, not at the commit to deploy, {release}")


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
@pytest.mark.parametrize("name", ["main", "HEAD", "v1.0.8"])
def test_a_deploy_of_a_name_that_can_move_stops(checkout: _Checkout, script: str, name: str) -> None:
    result = checkout.run(script, "v3", commit=name)

    _assert_refused(checkout, result, "is not a full commit id")


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
def test_a_deploy_from_a_checkout_with_a_changed_file_stops(checkout: _Checkout, script: str) -> None:
    with (checkout.product / "scripts" / "cn_lint.sh").open("a") as changed:
        changed.write("# edited\n")

    result = checkout.run(script, "v3")

    _assert_refused(checkout, result, "is not clean")


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
@pytest.mark.parametrize("leftover", ["coa/notes.txt", "integration/scripts/v3.args", "create-target.json"])
def test_a_deploy_from_a_checkout_with_an_untracked_file_stops(checkout: _Checkout, script: str, leftover: str) -> None:
    """A file git does not track and does not ignore, anywhere in the checkout: the commit pins all of it."""
    (checkout.top / leftover).parent.mkdir(parents=True, exist_ok=True)
    (checkout.top / leftover).write_text("x")

    result = checkout.run(script, "v3")

    _assert_refused(checkout, result, "is not clean")


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
def test_files_the_repository_ignores_are_not_what_this_check_is_about(checkout: _Checkout, script: str) -> None:
    """The checkout carries the repository's own ignore rules, and git does not list what they ignore.

    A test run's leftovers inside an image's build context (they change image digests)
    are therefore NOT stopped here: a deploy produces ignored files itself. They are
    stopped after the synth, in the staged build contexts, by scripts/cn_image_context_check.py
    (tests/unit/test_cn_image_context_check.py). This test pins the division of labour, so
    that nobody reads the clean-checkout check as covering them.
    """
    package = checkout.product / "packages" / "context-manager" / "src"
    (package / "__pycache__").mkdir(parents=True)
    (package / "__pycache__" / "module.cpython-312.pyc").write_text("x")
    for name in (".coverage", "coverage.xml", "junit.xml"):
        (package / name).write_text("x")

    result = checkout.run(script, "v3")

    assert "is not clean" not in result.stderr, result.stderr
    assert checkout.calls(), "the script stopped before its first external command"
    text = (_SCRIPTS / script).read_text()
    assert text.index("cdk synth") < text.index("coa_check_image_contexts"), "the check that does stop them"


@pytest.mark.parametrize("script", _DEPLOY_SCRIPTS)
def test_a_deploy_from_a_directory_that_is_no_checkout_stops(checkout: _Checkout, script: str) -> None:
    shutil.rmtree(checkout.top / ".git")

    result = checkout.run(script, "v3")

    _assert_refused(checkout, result, "is not inside a git checkout")


@pytest.mark.parametrize("script", ["destroy.sh", "preflight-deploy.sh"])
def test_a_script_that_deploys_nothing_does_not_ask_for_a_commit(checkout: _Checkout, script: str) -> None:
    result = checkout.run(script, *_args(script, "v3"), commit=None)

    assert "refusing to run" not in result.stderr
    assert checkout.calls(), "the script stopped before its first external command"


# ── The control: a named deployment from a release checkout gets past the rules ──


@pytest.mark.parametrize("script", _SHELL_SCRIPTS)
@pytest.mark.parametrize(("prefix", "env"), [("coa3", "v3"), ("coa3", "dev")])
def test_a_named_deployment_from_a_release_checkout_goes_on(
    checkout: _Checkout, script: str, prefix: str, env: str
) -> None:
    result = checkout.run(script, *_args(script, env), prefix=prefix)

    assert "refusing to run" not in result.stderr, result.stderr
    assert checkout.calls(), "the script stopped before its first external command"


# ── The libraries the scripts share ──────────────────────────────────────────


def test_the_cdk_context_always_names_the_prefix_and_fails_without_one(checkout: _Checkout) -> None:
    lib = checkout.product / "scripts" / "lib" / "cdk-context.sh"
    harness = f'CONTEXT=(--context env=v3); source "{lib}"; printf "%s\\n" "${{CONTEXT[@]}}"'

    named = subprocess.run(
        ["bash", "-c", harness], env=checkout.env(prefix="coa3", commit=None), capture_output=True, text=True
    )
    assert named.returncode == 0, named.stderr
    assert "resource_prefix=coa3" in named.stdout.splitlines()

    unnamed = subprocess.run(
        ["bash", "-c", harness], env=checkout.env(prefix=None, commit=None), capture_output=True, text=True
    )
    assert unnamed.returncode != 0
    assert "SCL_PREFIX is not set and there is no default prefix" in unnamed.stderr
    assert "resource_prefix" not in unnamed.stdout


def test_the_peering_lookup_fails_without_a_prefix(checkout: _Checkout) -> None:
    lib = checkout.product / "scripts" / "lib" / "cdk-context.sh"
    harness = f'CONTEXT=(); SCL_PREFIX=coa3; source "{lib}"; unset SCL_PREFIX; coa_add_jdbc_peering_context'

    result = subprocess.run(
        ["bash", "-c", harness], env=checkout.env(prefix=None, commit=None), capture_output=True, text=True
    )

    assert result.returncode != 0
    assert "SCL_PREFIX is not set and there is no default prefix" in result.stderr
    assert checkout.calls() == []


# ── The Makefile ─────────────────────────────────────────────────────────────


def _make(
    checkout: _Checkout, *args: str, prefix: str | None = None, commit: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["make", "-C", str(checkout.product), *args],
        env=checkout.env(prefix=prefix, commit=commit),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_no_recipe_names_an_environment() -> None:
    makefile = (_ROOT / "Makefile").read_text()
    recipes = [line for line in makefile.splitlines() if line.startswith("\t")]

    assert [line for line in recipes if re.search(r"scripts/\S+\.sh\s+[A-Za-z0-9]", line)] == []
    for script in (
        "deploy.sh",
        "deploy-serve.sh",
        "destroy.sh",
        "preflight-deploy.sh",
    ):
        (recipe,) = [line for line in recipes if f"./scripts/{script}" in line]
        assert recipe.strip() == f'./scripts/{script} "$(DEPLOY_ENV)"'


@pytest.mark.parametrize("target", ["deploy", "deploy-serve", "preflight"])
def test_a_target_without_env_is_refused_by_its_script(checkout: _Checkout, target: str) -> None:
    result = _make(checkout, target, prefix="coa3", commit=checkout.commit)

    assert result.returncode != 0
    assert "refusing to run: no environment name was given and there is no default" in result.stderr
    assert checkout.calls() == []


@pytest.mark.parametrize(
    "target",
    ["deploy", "deploy-serve", "preflight", "destroy"],
)
def test_a_target_refuses_the_frozen_live_environment(checkout: _Checkout, target: str) -> None:
    result = _make(checkout, target, "ENV=dev", prefix="coa", commit=checkout.commit)

    assert result.returncode != 0
    assert "frozen live environment" in result.stderr
    assert checkout.calls() == []


@pytest.mark.parametrize(("args", "prefix"), [((), "coa3"), (("ENV=v3",), None)])
def test_destroy_is_refused_before_it_generates_or_installs_anything(
    checkout: _Checkout, args: tuple[str, ...], prefix: str | None
) -> None:
    result = _make(checkout, "destroy", *args, prefix=prefix)

    assert result.returncode != 0
    assert "make destroy: refusing to run" in result.stderr
    assert "smithy-generate" not in result.stdout
    assert checkout.calls() == []


@pytest.mark.parametrize(
    "target",
    ["deploy", "deploy-serve", "preflight", "destroy"],
)
def test_an_env_exported_in_the_shell_is_not_a_choice_of_deployment(checkout: _Checkout, target: str) -> None:
    """Make takes its variables from the environment too; only ENV=<env> on the command line counts."""
    result = subprocess.run(
        ["make", "-C", str(checkout.product), target],
        env=checkout.env(prefix="coa3", commit=checkout.commit, ENV="v3"),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode != 0
    assert "refusing to run: no environment name was given and there is no default" in result.stderr
    assert checkout.calls() == []


def test_a_target_passes_env_to_its_script(checkout: _Checkout) -> None:
    result = _make(checkout, "-n", "deploy", "ENV=v3")

    assert result.returncode == 0
    assert './scripts/deploy.sh "v3"' in result.stdout


# ── The synth gates ──────────────────────────────────────────────────────────
# A credentialless synth acts on nothing, so the frozen names are not refused here; but
# the app has no default deployment, so the gates name the one they synthesize.

_SYNTH_GATES = ("cn-synth", "cn-cfn-lint")


@pytest.mark.parametrize("target", _SYNTH_GATES)
def test_a_synth_gate_passes_both_names_to_the_synth(checkout: _Checkout, target: str) -> None:
    result = _make(checkout, "-n", target, "ENV=v3", prefix="coa3")

    assert result.returncode == 0, result.stderr
    assert " cn-northwest-1 resource_prefix=coa3 env=v3" in result.stdout


@pytest.mark.parametrize("target", _SYNTH_GATES)
@pytest.mark.parametrize(
    ("args", "prefix", "missing"),
    [((), "coa3", "env"), (("ENV=v3",), None, "resource_prefix"), ((), None, "resource_prefix")],
)
def test_a_synth_gate_without_a_name_stops_before_the_synth(
    checkout: _Checkout, target: str, args: tuple[str, ...], prefix: str | None, missing: str
) -> None:
    result = _make(checkout, target, *args, prefix=prefix)

    assert result.returncode != 0
    assert f"cn-synth: no {missing}=<...> given, and the app has no default prefix or environment" in result.stderr
    assert checkout.calls() == []


@pytest.mark.parametrize("target", _SYNTH_GATES)
def test_a_synth_gate_takes_env_from_the_command_line_only(checkout: _Checkout, target: str) -> None:
    result = subprocess.run(
        ["make", "-C", str(checkout.product), target],
        env=checkout.env(prefix="coa3", commit=None, ENV="v3"),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )

    assert result.returncode != 0
    assert "cn-synth: no env=<...> given" in result.stderr
    assert checkout.calls() == []


def test_a_named_synth_gate_reaches_the_synth(checkout: _Checkout) -> None:
    """The control for the three tests above: with both names the CDK CLI is started."""
    (checkout.product / "infra").mkdir()  # the synth runs in infra/
    result = _make(checkout, "cn-synth", "ENV=v3", prefix="coa3")

    assert "no env=<...> given" not in result.stderr
    assert any(call.startswith("pnpm exec cdk synth ") for call in checkout.calls()), checkout.calls()


# ── Nothing falls back to a deployment, and every script is accounted for ────
# The inventory covers the deploy scripts, the acceptance runner, its items and its tools:
# a script that reaches an account or a deployment and is not listed below fails the tests.

_DEFAULTS = (
    (re.compile(r"\$\{SCL_PREFIX:-[^}]"), "a default for SCL_PREFIX"),
    (re.compile(r"\$\{1:-(dev|prod|staging)\}"), "a default environment argument"),
    (re.compile(r"""get\(\s*["']SCL_PREFIX["']\s*,\s*["'][^"']"""), "a default for SCL_PREFIX"),
    (re.compile(r"""os\.environ\.get\(["']SCL_PREFIX["']\)\s+or\s+["']"""), "a default for SCL_PREFIX"),
    (re.compile(r'^ENV="dev"$', re.M), "a fixed environment"),
    (re.compile(r"""default\s*=\s*["'](dev|prod|staging)["']"""), "an argparse default naming an environment"),
    # Anything that defaults to a name with a frozen prefix in it: "coa", "/coa/userpool-id",
    # "coa:namespace", "coa-dev-...". Not only a default that IS the prefix.
    (re.compile(r"""default\s*=\s*f?["'][^"'\n]*coa[^"'\n]*["']"""), "an argparse default with a frozen prefix in it"),
    (
        re.compile(r"""(?:environ\.get|getenv)\(\s*["'][A-Za-z_0-9]+["']\s*,\s*f?["'][^"'\n]*coa[^"'\n]*["']"""),
        "an environment default with a frozen prefix in it",
    ),
    (re.compile(r"\$\{[A-Za-z_0-9]+:-[^}\n]*coa[^}\n]*\}"), "a shell default with a frozen prefix in it"),
)
# The matches above that are not a deployment's name, each with the reason.
_NOT_A_DEPLOYMENT_NAME = {
    (
        "scripts/destroy.sh",
        '${SCL_LLM_API_KEY_SECRET_ARN:-arn:$(coa_partition "$REGION"):secretsmanager:${REGION}',
    ): "the shell function coa_partition; the stand-in ARN names account 000000000000 and no secret",
}


def _sources() -> list[Path]:
    files = [p for p in _SCRIPTS.rglob("*") if p.is_file() and p.suffix in (".sh", ".py") and "tests" not in p.parts]
    e2e = _ROOT / "e2e-cn"
    for folder in ("lib", "tools", "items"):
        files += [p for p in (e2e / folder).iterdir() if p.is_file() and p.suffix in (".sh", ".py")]
    return sorted([*files, e2e / "run.py", _ROOT / "Makefile"])


def test_no_script_falls_back_to_a_prefix_or_an_environment() -> None:
    found = []
    for path in _sources():
        relative = str(path.relative_to(_ROOT))
        text = path.read_text(encoding="utf-8")
        for pattern, what in _DEFAULTS:
            for match in pattern.finditer(text):
                if not any(
                    relative == name and match.group(0).startswith(start) for name, start in _NOT_A_DEPLOYMENT_NAME
                ):
                    found.append(f"{relative}: {what}: {match.group(0)}")

    assert found == []


def test_the_exceptions_to_the_default_scan_are_still_there() -> None:
    """An exception whose text is gone would silently cover the next thing that matches."""
    for (relative, start), reason in _NOT_A_DEPLOYMENT_NAME.items():
        assert reason
        assert start in (_ROOT / relative).read_text(encoding="utf-8"), (relative, start)


# Every script, by what stands between it and a frozen live environment.
#
# _ASKS: it names a deployment (or a target) and asks before its first call outside this host.
#        The value is the call that asks, which must be in the file.
# _NEEDS_NO_NAME: why it cannot act on a deployment at all, or who has asked for it.
_ASKS = {
    "scripts/deploy.sh": 'deploy_target.py" target',
    "scripts/deploy-serve.sh": 'deploy_target.py" target',
    "scripts/destroy.sh": 'deploy_target.py" target',
    "scripts/preflight-deploy.sh": 'deploy_target.py" target',
    "scripts/gc-cdk-assets.sh": 'deploy_target.py" frozen-stacks',
    "scripts/cn_deploy_config.py": "target_refusal(",
    "scripts/cn_data_protection.py": "target_refusal(",
    "scripts/cn_service_runtime_policy.py": "target_refusal(",
    "scripts/cn_serve_runtime_policy.py": "target_refusal(",
    "e2e-cn/run.py": "cmd.require_same_deployment(",
    "e2e-cn/tools/explore.py": "cmd.require_same_deployment(",
    "e2e-cn/tools/fixtures.py": "fx.names_for(",
    "e2e-cn/lib/fixtures.py": "cmd.target_problem(",
    "e2e-cn/tools/keycloak_login_check.py": "cmd.not_local(",
    "e2e-cn/items/item01_deploy.py": "cmd.cfg_for(",
    "e2e-cn/items/item10_security.py": "cmd.cfg_for(",
    "e2e-cn/items/item11_regression.py": "cmd.cfg_for(",
    "e2e-cn/lib/cmd.py": "target_refusal(",
    "scripts/lib/deploy_target.py": "coa_prefix_frozen(",
}
_NEEDS_NO_NAME = {
    # Sourced or called by a script of _ASKS, with the names it was given.
    "scripts/lib/cdk-context.sh": "sourced by deploy.sh / deploy-serve.sh after they asked; stops without SCL_PREFIX",
    "scripts/lib/deployment-switches.sh": "sourced; coa_query_trace_guard returns 2 without SCL_PREFIX",
    "scripts/lib/resolve-region.sh": "sourced; resolves the region and nothing else",
    "scripts/lib/partition.sh": "sourced; pure functions of the region",
    "scripts/lib/image-inputs.sh": "sourced; reads the checkout and the synth output",
    "scripts/lib/container-engine.sh": "sourced; looks for a container engine on this host",
    "scripts/lib/glue-catalog-name.sh": "sourced by destroy.sh; pure functions of the names it is given",
    "scripts/lib/teardown_failures.py": "run by destroy.sh on CloudFormation events it is handed",
    "scripts/lib/creator_teardown.py": "writes and reads the payload of a call destroy.sh makes; no call of its own",
    "scripts/lib/kept_resources.py": "run by deploy.sh / destroy.sh after they asked; a ledger file on this host",
    "scripts/lib/retained_resources.py": "record: destroy.sh, after it asked; collisions, leftovers: read only",
    "scripts/lib/cn_bundled_idp.py": "imported by cn_deploy_config.py after it asked; pure functions, no call",
    "scripts/lib/cn_external_idp.py": "imported by cn_deploy_config.py after it asked; reads a discovery document",
    "scripts/check-teardown-pending.sh": "run by preflight with region, prefix and environment as arguments; reads",
    "scripts/check-vpc-limit.sh": "run by preflight with the region and the network stack's name; reads only",
    "scripts/check-java-version.sh": "this host's toolchain",
    "scripts/check-tool-version.sh": "this host's toolchain",
    "scripts/cn_deploy_blockers.py": "reads a synth output directory",
    "scripts/cn_image_context_check.py": "reads a synth output directory and the checkout",
    "e2e-cn/items/flows.py": "the items run.py drives, after it asked",
    "e2e-cn/items/mcp_client.py": "started by an item of run.py with the endpoint and token it is handed",
    "e2e-cn/lib/auth.py": "library of run.py and the tools",
    "e2e-cn/lib/browser.py": "library of run.py and the tools",
    "e2e-cn/lib/config.py": "library: reads the environment",
    "e2e-cn/lib/evidence.py": "library: writes the evidence directory",
    "e2e-cn/lib/judge.py": "library: judges recorded answers",
    "e2e-cn/lib/oidc.py": "library of run.py and the tools",
    "e2e-cn/lib/tls.py": "library of run.py and the tools",
    "e2e-cn/lib/ui.py": "library of run.py and the tools",
    # No credentials, or nothing but this host and this checkout.
    "scripts/cn-synth.sh": "blocks every credential source; names are required but a synth acts on nothing",
    "scripts/cn-cfn-lint.sh": "lints a synth output; synthesizes through cn-synth.sh",
    "scripts/cn_lint.sh": "reads the checkout",
    "scripts/cn_dockerfile_sources.py": "reads the Dockerfiles of the checkout",
    "scripts/setup-dev.sh": "sets up this host",
    "scripts/install-pnpm.sh": "sets up this host",
    "scripts/cn-inregion-setup.sh": "sets up this host through a package mirror",
    "scripts/relock-python-requirements.sh": "rewrites lock files in the checkout",
    "scripts/smithy-generate.sh": "generates code in the checkout",
    "scripts/smithy-fingerprint.sh": "hashes files of the checkout",
    "scripts/coverage-summary.py": "reads coverage files of the checkout",
    "scripts/firewall_text_and_tree.py": "reads the statements of the checkout's tests; parses, sends nothing",
    "scripts/generate_unicode_category_tables.py": "generates a source file",
    "scripts/image_import_check.py": "runs inside an image build",
    "scripts/pip_sbom_check.py": "runs inside an image build",
    "scripts/uv_lock_constraints.py": "reads uv.lock",
    "scripts/supply_chain/cli.py": "reads the resolved Python environment, writes NOTICE",
    "scripts/supply_chain/licenses.py": "library of supply_chain/cli.py",
    "scripts/supply_chain/notice.py": "library of supply_chain/cli.py",
    "e2e-cn/tools/keycloak_local.sh": "containers on this host; runs keycloak_login_check.py against 127.0.0.1",
    "e2e-cn/tools/verifier_check.py": "runs tokens from the environment through the product's verifier; no call out",
}


# Scripts of _NEEDS_NO_NAME whose text holds changing commands they only print.
_PRINTS_COMMANDS = {
    "scripts/lib/kept_resources.py": "tells the operator how to delete a kept resource; makes no call itself",
}


def _inventory() -> list[str]:
    return [
        str(path.relative_to(_ROOT))
        for path in _sources()
        if path.name not in ("__init__.py", "Makefile") and "agents" not in path.relative_to(_ROOT).parts
    ]


def test_every_script_is_accounted_for() -> None:
    """A new script lands in one of the two tables, with the call that asks or the reason it need not."""
    listed = set(_ASKS) | set(_NEEDS_NO_NAME)

    assert not set(_ASKS) & set(_NEEDS_NO_NAME)
    assert sorted(set(_inventory()) - listed) == [], "scripts in neither table"
    assert sorted(listed - set(_inventory())) == [], "table rows without a script"
    assert all(_NEEDS_NO_NAME.values())


@pytest.mark.parametrize("relative", sorted(_ASKS))
def test_a_script_that_names_a_deployment_asks_the_guard(relative: str) -> None:
    assert _ASKS[relative] in (_ROOT / relative).read_text(encoding="utf-8")


@pytest.mark.parametrize("relative", sorted(_NEEDS_NO_NAME))
def test_a_script_that_needs_no_name_issues_no_change_to_an_account(relative: str) -> None:
    """Its own text issues no changing AWS call and no CDK command that acts on an account."""
    text = (_ROOT / relative).read_text(encoding="utf-8")
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    changing = re.compile(
        r"\baws\s+(?:--[a-z-]+\s+\S+\s+)*[a-z0-9-]+\s+"
        r"(?:create|delete|put|update|tag|untag|remove|deregister|register|terminate|modify|attach|detach|"
        r"associate|disassociate|release|batch-delete|start|stop)[a-z-]*\b"
        r"|\bcdk\s+(?:deploy|destroy|bootstrap|gc)\b"
        r"|\.(?:create|delete|put|update|tag|untag|deregister|register|terminate|modify|batch_delete)_[a-z_]+\("
    )
    allowed = {
        # destroy.sh sources it; the function names a stack destroy.sh then deletes itself.
        "scripts/lib/deployment-switches.sh": (),
        "e2e-cn/lib/tls.py": (".create_connection(",),  # socket.create_connection
        "e2e-cn/lib/ui.py": (),
    }
    found = sorted({m.group(0) for m in changing.finditer(code)} - set(allowed.get(relative, ())))
    if relative in _PRINTS_COMMANDS:
        # The commands are text for the operator: the file has nothing to run them with.
        assert found, "no longer prints a command: drop the row"
        assert not re.search(r"\b(?:subprocess|boto3|os\.system|os\.exec|Popen|pty)\b", code)
        return

    assert found == []
