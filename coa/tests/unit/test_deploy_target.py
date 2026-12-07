# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""``scripts/lib/deploy_target.py``: no default deployment, no frozen one, no stale checkout.

The deployments of the account are told apart by name only. These tests pin the three
rules every script asks this module about: a prefix and an environment must be given;
neither may name a frozen live environment (the repository's one list, ``platform/guard``);
and a deploy runs only from a clean checkout of the commit it was told to deploy.
Nothing here reaches AWS; the checkout tests use throwaway git repositories.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "scripts" / "lib" / "deploy_target.py"
_spec = importlib.util.spec_from_file_location("deploy_target", _SCRIPT)
assert _spec and _spec.loader
deploy_target = importlib.util.module_from_spec(_spec)
sys.modules["deploy_target"] = deploy_target
_spec.loader.exec_module(deploy_target)


def _cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(_SCRIPT), *args], capture_output=True, text=True, check=False)


# ── The list: the repository's one, under platform/guard ─────────────────────


def _listing(tmp_path: Path, prefixes: list[str]) -> Path:
    """A list of the shipped shape with other COA prefixes on it."""
    data = json.loads(deploy_target.FROZEN_LIST.read_text())
    data["coa"]["prefixes"] = prefixes
    listing = tmp_path / "frozen-environments.json"
    listing.write_text(json.dumps(data))
    return listing


def test_the_list_is_the_repositorys_one_and_freezes_the_default_coa_prefix() -> None:
    expected = _ROOT.parent / "platform" / "guard" / "frozen-environments.json"
    assert expected == deploy_target.FROZEN_LIST
    assert deploy_target.frozen_guard().load(deploy_target.FROZEN_LIST).coa_prefixes == frozenset({"coa"})


# ── Rule 1: a prefix and an environment must be given ────────────────────────


@pytest.mark.parametrize(
    ("prefix", "env", "missing"),
    [
        (None, "v3", "no resource prefix was given and there is no default"),
        ("", "v3", "no resource prefix was given and there is no default"),
        ("coa3", None, "no environment name was given and there is no default"),
        ("coa3", "", "no environment name was given and there is no default"),
        (None, None, "no resource prefix was given and there is no default"),
    ],
)
def test_a_missing_prefix_or_environment_is_refused(prefix: str | None, env: str | None, missing: str) -> None:
    assert missing in (deploy_target.target_refusal(prefix, env) or "")


@pytest.mark.parametrize(
    ("prefix", "env", "which"),
    [
        ("--phase", "v3", "resource prefix"),
        ("a/b", "v3", "resource prefix"),
        ("  ", "v3", "resource prefix"),
        (" coa3", "v3", "resource prefix"),
        ("coa3\n", "v3", "resource prefix"),
        # One shape in every tool: a lower-case letter, then lower-case letters and digits.
        ("Coa3", "v3", "resource prefix"),
        ("my-env", "v3", "resource prefix"),
        ("my_env", "v3", "resource prefix"),
        ("2coa", "v3", "resource prefix"),
        ("c", "v3", "resource prefix"),
        ("a" * 17, "v3", "resource prefix"),
        ("coa3", "--phase", "environment name"),
        ("coa3", "v3 x", "environment name"),
        ("coa3", "v3 ", "environment name"),
        ("coa3", "v3\n", "environment name"),
        ("coa3", "V2", "environment name"),
        ("coa3", "v-2", "environment name"),
        ("coa3", "v_2", "environment name"),
        ("coa3", "2v", "environment name"),
        ("coa3", "e" * 17, "environment name"),
    ],
)
def test_something_that_is_not_a_deployable_name_is_refused(prefix: str, env: str, which: str) -> None:
    assert f"is not a valid {which}" in (deploy_target.target_refusal(prefix, env) or "")


@pytest.mark.parametrize(("prefix", "env"), [("coa3", "v3"), ("ab", "x"), ("a" * 16, "e" * 16), ("acme", "prod")])
def test_a_named_deployment_that_is_not_frozen_may_run(prefix: str, env: str) -> None:
    assert deploy_target.target_refusal(prefix, env) is None
    assert deploy_target.prefix_refusal(prefix) is None


def _wiring_guard():
    """The wiring tool's guard module (``integration/scripts/coa_wiring/guard.py``), imported, not read as text."""
    scripts = _ROOT.parent / "integration" / "scripts"
    if not (scripts / "coa_wiring" / "guard.py").is_file():
        pytest.skip("integration/scripts/coa_wiring is not in this tree")
    sys.path.insert(0, str(scripts))
    try:
        from coa_wiring import guard  # noqa: PLC0415
    finally:
        sys.path.remove(str(scripts))
    return guard


_DEPLOYABLE, _FROZEN, _NOT_A_NAME = "deployable", "frozen", "not a name"


def _wiring_answer(wiring, prefix: str, env: str) -> str:
    """What the wiring tool says about this prefix and environment: deployable, frozen, or not a name.

    Only its rules about these two identifiers are asked (their shape and the frozen list). Its other
    rules (the gateway, the runtime's name, the region) are about other identifiers: the question
    here is only "what may a new COA deployment be called".
    """
    ids = wiring.Identifiers(
        region="cn-northwest-1",
        launchpad_env="v3",
        gateway_name="launchpad-gw-v3",
        target_name="coa",
        runtime_arn="arn:aws-cn:bedrock-agentcore:cn-northwest-1:000000000000:runtime/coa3_v3_mcp_svc_launchpad-AbCdEf1234",
        coa_prefix=prefix,
        coa_env=env,
        identity_name="launchpad",
    )
    asked = {"coa_prefix.shape", "coa_env.shape", "coa_prefix.not_live"}
    answers = {check.id: check.ok for check in wiring.static_checks(ids) if check.id in asked}
    assert set(answers) == asked, "the wiring tool no longer has these three rules under these names"
    if not answers["coa_prefix.not_live"]:
        return _FROZEN
    return _DEPLOYABLE if all(answers.values()) else _NOT_A_NAME


def _deploy_scripts_answer(prefix: str, env: str) -> str:
    refusal = deploy_target.target_refusal(prefix, env)
    if refusal is None:
        return _DEPLOYABLE
    return _FROZEN if "frozen live environment" in refusal else _NOT_A_NAME


_NAMES_BOTH_TOOLS_ARE_ASKED_ABOUT = [
    ("coa3", "v3", _DEPLOYABLE),
    ("ab", "x", _DEPLOYABLE),
    ("a" * 16, "e" * 16, _DEPLOYABLE),
    ("acme", "prod", _DEPLOYABLE),
    ("coax", "dev", _DEPLOYABLE),  # only looks like the frozen prefix
    # the frozen prefix and its family, whatever the environment and the case
    ("coa", "dev", _FROZEN),
    ("coa", "v3", _FROZEN),
    ("COA", "dev", _FROZEN),
    ("Coa", "DEV", _FROZEN),
    ("coa-v3", "x", _FROZEN),
    ("coa_dev", "x", _FROZEN),
    # not the shape of a deployable name
    ("Coa3", "v3", _NOT_A_NAME),
    ("a", "v3", _NOT_A_NAME),
    ("a" * 17, "v3", _NOT_A_NAME),
    ("2coa", "v3", _NOT_A_NAME),
    ("acme-v3", "x", _NOT_A_NAME),
    ("acme_dev", "x", _NOT_A_NAME),
    ("co.a2", "v3", _NOT_A_NAME),
    (" coa3", "v3", _NOT_A_NAME),
    ("coa3\n", "v3", _NOT_A_NAME),
    ("", "v3", _NOT_A_NAME),
    ("coa3", "V2", _NOT_A_NAME),
    ("coa3", "v-2", _NOT_A_NAME),
    ("coa3", "v_2", _NOT_A_NAME),
    ("coa3", "2v", _NOT_A_NAME),
    ("coa3", "e" * 17, _NOT_A_NAME),
    ("coa3", "v3\n", _NOT_A_NAME),
    ("coa3", "", _NOT_A_NAME),
]


@pytest.mark.parametrize(("prefix", "env", "expected"), _NAMES_BOTH_TOOLS_ARE_ASKED_ABOUT)
def test_the_wiring_tool_gives_the_same_answer_about_a_name(prefix: str, env: str, expected: str) -> None:
    """Two tools must not give two answers to "what may a new environment be called".

    Both are asked, by calling them, about the same names, and must agree on the answer and on its
    kind (deployable, frozen, not a name); how either of them writes its rule down is its own business.
    """
    here = _deploy_scripts_answer(prefix, env)
    there = _wiring_answer(_wiring_guard(), prefix, env)
    assert here == there == expected, f"deploy scripts: {here}, wiring tool: {there}"


def test_the_wiring_tool_reads_the_same_list_file() -> None:
    wiring = _wiring_guard()
    assert wiring.GUARD_DIR == deploy_target.GUARD_DIR
    # Field by field: each tool loads the guard module itself, so the two lists are of two classes.
    here = deploy_target.frozen_guard().load(deploy_target.FROZEN_LIST)
    assert dataclasses.asdict(wiring.FROZEN) == dataclasses.asdict(here)


# ── Rule 2: the frozen environments ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("prefix", "env"),
    [
        ("coa", "dev"),
        ("COA", "Dev"),
        ("Coa", "DEV"),
        ("coa", "v3"),
        # The family: the roles of a deployment under the frozen prefix hold permissions on
        # coa-*, and names derived from such a prefix collide with that deployment's.
        ("coa-dev", "eni"),
        ("coa-v3", "x"),
        ("coa_dev", "x"),
        ("coa-", "x"),
        ("coa_", "x"),
        ("COA-Demo", "x"),
    ],
)
def test_the_frozen_coa_prefix_and_its_family_are_refused_under_every_environment_name(prefix: str, env: str) -> None:
    for reason in (deploy_target.target_refusal(prefix, env), deploy_target.prefix_refusal(prefix)):
        assert reason is not None
        assert "frozen live environment or to its family" in reason
        assert "frozen-environments.json" in reason


@pytest.mark.parametrize("prefix", ["coa3", "coax", "acoa", "coa3x"])
def test_a_prefix_that_only_starts_like_a_frozen_one_is_not_refused(prefix: str) -> None:
    assert deploy_target.target_refusal(prefix, "dev") is None
    assert deploy_target.prefix_refusal(prefix) is None


@pytest.mark.parametrize(("prefix", "env"), [(" coa", "dev"), ("coa ", "dev"), ("coa", " dev"), ("coa\n", "dev")])
def test_a_frozen_name_with_blanks_around_it_is_refused_too(prefix: str, env: str) -> None:
    """As frozen or as no name; what must not happen is that the blanks get it past the list."""
    reason = deploy_target.target_refusal(prefix, env) or ""

    assert "is not a valid" in reason or "frozen live environment" in reason


def test_the_family_rule_follows_the_list(tmp_path: Path) -> None:
    listing = _listing(tmp_path, ["Live", "old"])

    for prefix in ("live", "LIVE", "live-x", "live_x", "old-2"):
        assert "frozen live environment" in (deploy_target.target_refusal(prefix, "prod", frozen_list=listing) or "")
        assert "frozen live environment" in (deploy_target.prefix_refusal(prefix, frozen_list=listing) or "")
    for prefix in ("live2", "alive", "older", "coa"):
        assert deploy_target.target_refusal(prefix, "prod", frozen_list=listing) is None
    assert "no resource prefix was given" in (deploy_target.prefix_refusal("", frozen_list=listing) or "")


@pytest.mark.parametrize(
    "content",
    [
        None,
        "",
        "{ not json",
        "[]",
        "{}",
        '{"coa": {"prefixes": []}, "launchpad": {}}',
        # One section that cannot be trusted is enough: the list is read as a whole.
        '{"coa": {"prefixes": ["coa"]}}',
        '{"coa": {"prefixes": ["coa"]}, "launchpad": {"env_names": [""], "stack_names": [], "gateway_names": ["g"],'
        ' "gateway_role_base": "r"}}',
        '{"coa": {"prefixes": [" coa"]}, "launchpad": {"env_names": [""], "stack_names": ["s"], "gateway_names": ["g"],'
        ' "gateway_role_base": "r"}}',
    ],
)
def test_an_unreadable_list_refuses_everything(tmp_path: Path, content: str | None) -> None:
    listing = tmp_path / "frozen-environments.json"
    if content is not None:
        listing.write_text(content)

    assert "cannot be read" in (deploy_target.target_refusal("coa3", "v3", frozen_list=listing) or "")
    assert "cannot be read" in (deploy_target.prefix_refusal("coa3", frozen_list=listing) or "")
    with pytest.raises((OSError, ValueError)):
        deploy_target.frozen_stacks(["coa3-v3-api"], frozen_list=listing)


# ── Rule 3: a clean checkout of the commit to deploy ─────────────────────────


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> tuple[Path, str, str]:
    """A repository with two commits and the product in a subdirectory: (product dir, first, head)."""
    repo = tmp_path / "checkout"
    product = repo / "coa"
    product.mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / ".gitignore").write_text("ignored/\n")
    (product / "file.txt").write_text("one\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "one")
    first = _git(repo, "rev-parse", "HEAD")
    (product / "file.txt").write_text("two\n")
    _git(repo, "commit", "-q", "-am", "two")
    return product, first, _git(repo, "rev-parse", "HEAD")


def test_a_clean_checkout_of_the_expected_commit_may_deploy(checkout: tuple[Path, str, str]) -> None:
    product, _, head = checkout

    assert deploy_target.checkout_refusal(product, head) is None


def test_ignored_files_do_not_make_the_checkout_dirty(checkout: tuple[Path, str, str]) -> None:
    """Git does not list what the ignore rules cover; a deploy produces such files itself.

    Ignored leftovers that would change an image are stopped after the synth, by
    scripts/cn_image_context_check.py, not by this check (the module's docstring says so).
    """
    product, _, head = checkout
    (product / "ignored").mkdir()
    (product / "ignored" / "build-output").write_text("x")

    assert deploy_target.checkout_refusal(product, head) is None


def test_the_guard_itself_leaves_nothing_in_the_checkout(tmp_path: Path) -> None:
    """Asking the rules must not make the checkout dirty: no bytecode next to platform/guard."""
    lib = tmp_path / "top" / "coa" / "scripts" / "lib"
    lib.mkdir(parents=True)
    shutil.copy(_SCRIPT, lib / "deploy_target.py")
    guard_dir = tmp_path / "top" / "platform" / "guard"
    guard_dir.mkdir(parents=True)
    for name in ("frozen-environments.json", "frozen_guard.py"):
        shutil.copy(deploy_target.GUARD_DIR / name, guard_dir / name)

    for check in (["target", "--prefix=coa3", "--env=v3"], ["prefix", "--prefix=coa3"]):
        subprocess.run([sys.executable, str(lib / "deploy_target.py"), check[0], "--tool", "x", *check[1:]], check=True)
    listed = subprocess.run(
        [sys.executable, str(lib / "deploy_target.py"), "frozen-stacks", "--tool", "x"],
        input="coa-dev-api\n",
        capture_output=True,
        text=True,
        check=True,
    )

    assert listed.stdout == "coa-dev-api\n"
    assert sorted(path.name for path in guard_dir.iterdir()) == ["frozen-environments.json", "frozen_guard.py"]


@pytest.mark.parametrize("expected", [None, "", "  "])
def test_no_expected_commit_is_refused(checkout: tuple[Path, str, str], expected: str | None) -> None:
    product, _, _ = checkout

    assert "no commit to deploy was given" in (deploy_target.checkout_refusal(product, expected) or "")


@pytest.mark.parametrize("expected", ["HEAD", "main", "v1.0.8", "abc1234"])
def test_a_name_that_can_move_is_refused(checkout: tuple[Path, str, str], expected: str) -> None:
    product, _, _ = checkout

    assert "is not a full commit id" in (deploy_target.checkout_refusal(product, expected) or "")


def test_a_short_form_of_the_right_commit_is_refused(checkout: tuple[Path, str, str]) -> None:
    product, _, head = checkout

    assert "is not a full commit id" in (deploy_target.checkout_refusal(product, head[:12]) or "")


def test_a_checkout_left_at_another_commit_is_refused(checkout: tuple[Path, str, str]) -> None:
    """What this rule is for: the switch to the release fails, and the old code would be deployed."""
    product, first, head = checkout

    reason = deploy_target.checkout_refusal(product, first)

    assert reason is not None
    assert f"is at {head}, not at the commit to deploy, {first}" in reason


def test_a_changed_tracked_file_is_refused(checkout: tuple[Path, str, str]) -> None:
    product, _, head = checkout
    (product / "file.txt").write_text("edited\n")

    reason = deploy_target.checkout_refusal(product, head)

    assert reason is not None
    assert "is not clean" in reason
    assert "coa/file.txt" in reason


def test_a_staged_change_is_refused(checkout: tuple[Path, str, str]) -> None:
    product, _, head = checkout
    (product / "file.txt").write_text("edited\n")
    _git(product.parent, "add", "-A")

    assert "is not clean" in (deploy_target.checkout_refusal(product, head) or "")


def test_an_untracked_file_anywhere_in_the_checkout_is_refused(checkout: tuple[Path, str, str]) -> None:
    """Untracked and not ignored. Also outside the product's directory: the commit pins the whole repository."""
    product, _, head = checkout
    (product.parent / "elsewhere").mkdir()
    (product.parent / "elsewhere" / "v3.args").write_text("x")

    reason = deploy_target.checkout_refusal(product, head)

    assert reason is not None
    assert "is not clean" in reason
    assert "elsewhere/v3.args" in reason


def test_a_directory_that_is_not_a_checkout_is_refused(tmp_path: Path) -> None:
    assert "is not inside a git checkout" in (deploy_target.checkout_refusal(tmp_path, "0" * 40) or "")


def test_a_repository_without_a_commit_is_refused(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")

    assert "has no commit checked out" in (deploy_target.checkout_refusal(tmp_path, "0" * 40) or "")


# ── The command line the shell scripts call ──────────────────────────────────


def test_cli_target_passes_a_named_deployment() -> None:
    result = _cli("target", "--tool", "x.sh", "--prefix=coa3", "--env=v3")

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (("target", "--prefix=", "--env=v3"), "no resource prefix was given"),
        (("target", "--prefix=coa3", "--env="), "no environment name was given"),
        (("target", "--prefix=coa3"), "no environment name was given"),
        (("target", "--prefix=coa", "--env=dev"), "frozen live environment"),
        (("prefix", "--prefix="), "no resource prefix was given"),
        (("prefix", "--prefix=coa"), "frozen live environment"),
        (("checkout", "--repo", "/", "--expect-commit="), "no commit to deploy was given"),
    ],
)
def test_cli_refuses_with_status_2_and_names_the_tool(args: tuple[str, ...], reason: str) -> None:
    result = _cli(args[0], "--tool", "x.sh", *args[1:])

    assert result.returncode == 2
    assert result.stdout == ""
    assert result.stderr.startswith("ERROR: x.sh: refusing to run: ")
    assert reason in result.stderr


def test_cli_checkout_passes_and_refuses(checkout: tuple[Path, str, str]) -> None:
    product, first, head = checkout

    assert _cli("checkout", "--tool", "x.sh", "--repo", str(product), f"--expect-commit={head}").returncode == 0
    refused = _cli("checkout", "--tool", "x.sh", "--repo", str(product), f"--expect-commit={first}")
    assert refused.returncode == 2
    assert "not at the commit to deploy" in refused.stderr


# ── Stacks of the frozen environments ────────────────────────────────────────


def test_frozen_stacks_are_those_of_a_frozen_environment_of_either_product(tmp_path: Path) -> None:
    names = [
        "coa-dev-api",
        "COA-builder",
        "coa-testdb",
        "coa3-v3-api",
        "coax-dev-api",
        "coa",
        # Launchpad's default environment: its stacks carry no environment suffix.
        "launchpad-base",
        "launchpad-memory-domain",
        "launchpad-base-v3",
        "launchpad-cn-ec2-v3",
    ]

    assert deploy_target.frozen_stacks(names) == [
        "coa-dev-api",
        "COA-builder",
        "coa-testdb",
        "launchpad-base",
        "launchpad-memory-domain",
    ]
    assert deploy_target.frozen_stacks(
        ["live-prod-api", "livestock-x", "coa-dev-api"], frozen_list=_listing(tmp_path, ["live"])
    ) == ["live-prod-api"]


def test_cli_frozen_stacks_prints_them_and_passes() -> None:
    result = subprocess.run(
        [sys.executable, str(_SCRIPT), "frozen-stacks", "--tool", "x.sh"],
        input="coa-dev-api\ncoa3-v3-api\n",
        capture_output=True,
        text=True,
        check=False,
    )

    assert (result.returncode, result.stdout, result.stderr) == (0, "coa-dev-api\n", "")
