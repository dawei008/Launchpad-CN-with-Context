# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""scripts/cn_lint.sh rejects hard-coded partition literals in non-test source.

The script scans a git work tree, so each case builds a small one: a planted
literal must fail the lint, and each sanctioned way of exempting a line (test
code, an allowlist rule, an inline marker) must pass it. The last test runs the
lint on this repository, which must be clean.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_LINT = _ROOT / "scripts" / "cn_lint.sh"

_ALLOWLIST_HEADER = "# test allowlist\n"


def _tree(tmp_path: Path, files: dict[str, str], allowlist: str = "") -> Path:
    """A git work tree holding ``files`` and an allowlist."""
    root = tmp_path / "tree"
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "cn_lint_allowlist.txt").write_text(_ALLOWLIST_HEADER + allowlist)
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    return root


def _lint(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CN_LINT_")}
    env["CN_LINT_ROOT"] = str(root)
    return subprocess.run(["bash", str(_LINT), *args], env=env, capture_output=True, text=True, check=False)


def _lint_with_real_allowlist(root: Path) -> subprocess.CompletedProcess[str]:
    """Lint a scratch tree against the repository's own allowlist (stale rules are expected)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CN_LINT_")}
    env["CN_LINT_ROOT"] = str(root)
    env["CN_LINT_ALLOWLIST"] = str(_ROOT / "scripts" / "cn_lint_allowlist.txt")
    return subprocess.run(["bash", str(_LINT)], env=env, capture_output=True, text=True, check=False)


@pytest.mark.parametrize(
    ("path", "line"),
    [
        ("infra/lib/stacks/a-stack.ts", "resources: [`arn:aws:s3:::${bucket}`],"),
        ("infra/bin/app.ts", 'const arn = "arn:aws:iam::123456789012:role/x";'),
        ("packages/sources/src/coa_sources/x.py", 'ARN = f"arn:aws:glue:{region}:{account}:catalog"'),
        ("libs/common/src/coa_common/x.py", 'URL = f"https://bedrock-agentcore.{region}.amazonaws.com"'),
        ("packages/mcp-proxy/src/x.ts", "return `https://s3.${region}.amazonaws.com`;"),
        ("scripts/x.sh", 'HOST="${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com"'),
        # A host inside a regular expression is still a hard-coded host.
        ("libs/common/src/coa_common/y.py", r'HOST_RE = re.compile(r"\.neptune\.amazonaws\.com$")'),
        # Pinning the China or GovCloud partition is the same mistake.
        ("infra/lib/b.ts", "const arn = `arn:aws-cn:s3:::${bucket}`;"),
        ("infra/lib/c.ts", 'const suffix = "amazonaws.com.cn";'),
        ("infra/lib/d.ts", "const arn = `arn:aws-us-gov:s3:::${bucket}`;"),
    ],
)
def test_a_planted_literal_fails_the_lint_and_is_reported_with_its_location(
    tmp_path: Path, path: str, line: str
) -> None:
    root = _tree(tmp_path, {path: f"// header\n{line}\n"})

    result = _lint(root)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{path}:2:" in result.stderr
    assert "1 hard-coded partition literal(s)" in result.stderr
    assert "docs/cn/interfaces/partition.md" in result.stderr


@pytest.mark.parametrize(
    "line",
    [
        "resources: [`arn:${partitionOf(this)}:s3:::${bucket}`],",
        'ARN = f"arn:{aws_partition()}:glue:{region}:{account}:catalog"',
        'PATTERN = r"^arn:(aws|aws-cn):iam::\\d{12}:role/.+$"',
        'PATTERN = r"^arn:aws[a-z-]*:lambda:"',
        'url = f"{agentcore_data_plane_endpoint(region)}/runtimes/{arn}"',
    ],
)
def test_partition_derived_code_and_partition_enumerating_patterns_pass(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"infra/lib/a.ts": line + "\n"})

    result = _lint(root)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "cn_lint: OK" in result.stdout


@pytest.mark.parametrize(
    "path",
    [
        "infra/test/a.test.ts",
        "infra/lib/a.test.ts",
        "packages/sources/tests/unit/test_x.py",
        "packages/sources/src/coa_sources/test_x.py",
        "libs/common/src/coa_common/conftest.py",
        "packages/mcp-proxy/src/X.spec.tsx",
        # Documentation and lock files are the only non-test exclusions.
        "docs/notes.md",
        "docs/cn/interfaces/x.txt",
        "packages/sources/README.md",
        "uv.lock",
    ],
)
def test_test_code_documentation_and_lock_files_are_not_linted(tmp_path: Path, path: str) -> None:
    root = _tree(tmp_path, {path: 'x = "arn:aws:s3:::bucket"\n', "infra/lib/ok.ts": "export {};\n"})

    assert _lint(root).returncode == 0


@pytest.mark.parametrize(
    ("path", "line"),
    [
        # Lambda directories beside the packages' sources.
        ("packages/context-manager/lambda/aoss-search-proxy/handler.py", 'HOST = "search.us-east-1.es.amazonaws.com"'),
        ("infra/lambda/x/index.py", 'ARN = "arn:aws:logs:x"'),
        # Directories that do not exist yet: a new service is covered from its first file.
        ("packages/idp/app/main.py", 'URL = "https://x.amazonaws.com"'),
        ("entry-service/main.py", 'URL = "https://a.amazonaws.com"'),
        ("packages/idp/Dockerfile", "ENV ISSUER=https://idp.cn-northwest-1.amazonaws.com.cn"),
        ("infra/lib/constructs/cn/entry/config.json", '{"host": "s3.amazonaws.com"}'),
    ],
)
def test_every_tracked_directory_is_linted_with_the_real_allowlist(tmp_path: Path, path: str, line: str) -> None:
    root = _tree(tmp_path, {path: line + "\n"})

    result = _lint_with_real_allowlist(root)

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"{path}:1:" in result.stderr


@pytest.mark.parametrize(
    "line",
    [
        'assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),',
        'new iam.ServicePrincipal("bedrock.amazonaws.com", {',
        'principal: "apigateway.amazonaws.com",',
        'StringEquals: { "iam:PassedToService": "ecs-tasks.amazonaws.com" },',
        '"aws:CalledVia": "athena.amazonaws.com",',
        'StringEquals: { "ec2:AuthorizedService": "glue.amazonaws.com" },',
    ],
)
def test_the_real_allowlist_admits_iam_service_principals_under_infra_lib(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"infra/lib/constructs/cn/a.ts": line + "\n"})

    result = _lint_with_real_allowlist(root)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "line",
    [
        # A quoted host is not a principal just because it is one label long.
        'const host = "s3.amazonaws.com";',
        'origins: ["sts.amazonaws.com"],',
        "const url = `https://${bucket}.s3.amazonaws.com`;",
        # A bare list item is a principal only in the two stacks named in the allowlist.
        '      "glue.amazonaws.com",',
    ],
)
def test_the_real_allowlist_rejects_hosts_that_only_look_like_principals(tmp_path: Path, line: str) -> None:
    root = _tree(tmp_path, {"infra/lib/constructs/cn/b.ts": line + "\n"})

    result = _lint_with_real_allowlist(root)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "infra/lib/constructs/cn/b.ts:1:" in result.stderr


def test_a_service_principal_outside_infra_lib_is_not_allowed_by_the_real_allowlist(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"packages/idp/cdk/role.ts": 'new iam.ServicePrincipal("lambda.amazonaws.com");\n'})

    assert _lint_with_real_allowlist(root).returncode == 1


def test_an_allowlist_rule_needs_both_the_path_and_the_line_to_match(tmp_path: Path) -> None:
    files = {
        "infra/lib/stacks/a-stack.ts": 'assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),\n',
        "infra/lib/stacks/b-stack.ts": "const host = `https://s3.${region}.amazonaws.com`;\n",
        "packages/x/src/c.ts": 'const p = "lambda.amazonaws.com";\n',
    }
    rule = 'infra/lib/* :: "[a-z0-9-]+\\.amazonaws\\.com"\n'
    root = _tree(tmp_path, files, "# service principals\n" + rule)

    result = _lint(root, "--list-allowed")

    assert result.returncode == 1
    # Allowed: right path, right shape.
    assert "infra/lib/stacks/a-stack.ts:1: [allowlist line 3]" in result.stdout
    # Not allowed: right path, wrong shape; and right shape, wrong path.
    assert "infra/lib/stacks/b-stack.ts:1:" in result.stderr
    assert "packages/x/src/c.ts:1:" in result.stderr
    assert "2 hard-coded partition literal(s)" in result.stderr


def test_an_inline_marker_exempts_its_own_line_only(tmp_path: Path) -> None:
    content = (
        'const a = "arn:aws:s3:::docs-example"; // cn-lint: allow (documentation example)\n'
        'const b = "arn:aws:s3:::real";\n'
    )
    root = _tree(tmp_path, {"infra/lib/a.ts": content})

    result = _lint(root)

    assert result.returncode == 1
    assert "infra/lib/a.ts:2:" in result.stderr
    assert "infra/lib/a.ts:1:" not in result.stderr


def test_a_stale_rule_is_a_warning_and_an_error_only_when_strict(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"infra/lib/a.ts": "export {};\n"}, "infra/lib/gone.ts :: arn:aws:\n")

    relaxed = _lint(root)
    strict = _lint(root, "--strict-allowlist")

    assert relaxed.returncode == 0
    assert "allowlist line 2 matches nothing" in relaxed.stderr
    assert strict.returncode == 1
    assert "1 stale allowlist rule(s)" in strict.stderr


def test_a_malformed_rule_is_a_setup_error(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"infra/lib/a.ts": "export {};\n"}, "infra/lib/a.ts arn:aws:\n")

    result = _lint(root)

    assert result.returncode == 2
    assert "expected '<path glob> :: <regex>'" in result.stderr


def test_files_git_ignores_are_not_linted_but_untracked_ones_are(tmp_path: Path) -> None:
    root = _tree(
        tmp_path,
        {
            ".gitignore": "cdk.out/\n",
            "infra/lib/cdk.out/t.json": '{"a": "arn:aws:s3:::bucket"}\n',
            "infra/lib/new-file.ts": 'const a = "arn:aws:s3:::bucket";\n',
        },
    )

    result = _lint(root)

    assert result.returncode == 1
    assert "infra/lib/new-file.ts:1:" in result.stderr
    assert "cdk.out" not in result.stderr


def test_an_unknown_argument_is_a_usage_error(tmp_path: Path) -> None:
    assert _lint(_tree(tmp_path, {"infra/lib/a.ts": "export {};\n"}), "--nope").returncode == 2


@pytest.mark.skipif(shutil.which("git") is None, reason="git is required")
def test_this_repository_is_clean_and_its_allowlist_has_no_stale_rule() -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CN_LINT_")}
    result = subprocess.run(
        ["bash", str(_LINT), "--strict-allowlist"], env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "cn_lint: OK" in result.stdout
    assert result.stderr == ""
