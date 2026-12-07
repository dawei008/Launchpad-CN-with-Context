# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
# Modified from the upstream original. See NOTICE at the repository root.

"""``deploy.sh`` forwards ``SCL_GRAPH_SOURCES`` as the ``graph_sources`` CDK context.

The script runs from a copy whose preflight script is a stub, with fake ``aws`` and
``pnpm`` first on ``PATH``; nothing here reaches AWS or builds anything.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX, copy_guard, release_commit

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PNPM_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
# `cdk synth` leaves a template without a deploy blocker, which deploy.sh inspects
# before it deploys (tests/unit/test_cn_deploy_blockers.py).
if "synth" in sys.argv:
    os.makedirs("infra/cdk.out", exist_ok=True)
    with open("infra/cdk.out/coa3-dev-network.template.json", "w") as template:
        template.write('{"Resources": {}}')
    # That stack's asset manifest, without an asset: deploy.sh runs from a git checkout, so
    # the build contexts of the synth are looked at (tests/unit/test_cn_image_context_check.py).
    with open("infra/cdk.out/coa3-dev-network.assets.json", "w") as assets:
        assets.write("{}")
"""
# No stored deployment config and no stack: deploy.sh has no issuer to compare and
# skips the JDBC peering context.
_FAKE_AWS = """#!/usr/bin/env bash
case "$1 $2" in
  "ssm get-parameter") echo "An error occurred (ParameterNotFound)" >&2 ;;
  *) echo "An error occurred (ValidationError): Stack does not exist" >&2 ;;
esac
exit 254
"""


def _deploy(tmp_path: Path, **env_overrides: str) -> tuple[dict[str, list[str]], str]:
    """Run deploy.sh; return the argv of its ``cdk synth`` / ``cdk deploy`` calls and its output."""
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("deploy.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"):
        shutil.copy(_ROOT / "scripts" / name, scripts / name)
    (scripts / "lib").mkdir()
    # cdk-context.sh sources the deployment-switch helpers; deploy.sh resolves the region.
    for lib in ("cdk-context.sh", "image-inputs.sh", "deployment-switches.sh", "partition.sh", "resolve-region.sh"):
        shutil.copy(_ROOT / "scripts" / "lib" / lib, scripts / "lib" / lib)
    copy_guard(scripts / "lib")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for path, body in (
        (scripts / "preflight-deploy.sh", "#!/usr/bin/env bash\nexit 0\n"),
        (bin_dir / "pnpm", _FAKE_PNPM),
        (bin_dir / "aws", _FAKE_AWS),
    ):
        path.write_text(body)
        path.chmod(0o755)
    pnpm_log = tmp_path / "pnpm.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SCL_PREFIX": PREFIX,
            "SCL_EXPECT_COMMIT": release_commit(tmp_path / "repo"),
            "FAKE_PNPM_LOG": str(pnpm_log),
            "CDK_DOCKER": "docker",
            **env_overrides,
        }
    )
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev"], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()]
    return {argv[argv.index("cdk") + 1]: argv for argv in calls if "cdk" in argv}, result.stdout + result.stderr


def _graph_context(argv: list[str]) -> list[str]:
    return [
        argv[i + 1]
        for i, a in enumerate(argv)
        if a == "--context" and argv[i + 1].startswith(("graph_", "serve_sparql"))
    ]


def test_unset_passes_no_graph_sources_context(tmp_path: Path) -> None:
    cdk, _ = _deploy(tmp_path)
    for argv in cdk.values():
        assert _graph_context(argv) == []


def test_scl_graph_sources_reaches_synth_and_deploy(tmp_path: Path) -> None:
    cdk, _ = _deploy(tmp_path, SCL_GRAPH_SOURCES="on")
    for argv in cdk.values():
        assert _graph_context(argv) == ["graph_sources=on"]
