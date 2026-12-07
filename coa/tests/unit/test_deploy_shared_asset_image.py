# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Two deployments of the same commit, in one account, at the same time: the shared image repository.

Every deployment in an account publishes its images to the one CDK asset repository of the
account. An image's tag is the hash of what it is built from, and the repository does not
let a tag be overwritten. Two deployments of the same commit build the same images: each
looks, finds the tag missing, builds, and pushes; the one that pushes second is refused
("... already exists in the 'cdk-...-container-assets-...' repository and cannot be
overwritten because the tag is immutable"). Nothing is wrong: the image it wanted to
publish is there. ``deploy.sh`` runs that CDK command once more, and this time CDK finds
the image and does not push.

Only that refusal, and only once: any other failure, and the same refusal a second time,
end the script with CDK's own exit status.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from deploy_fixtures import PREFIX, copy_guard, release_commit

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_REPOSITORY = "cdk-hnb659fds-container-assets-000000000000-cn-northwest-1"
_TAKEN = (
    "coa3-dev-identity: fail: docker push: tag invalid: The image tag '903cdfe0aa11' already exists in the "
    f"'{_REPOSITORY}' repository and cannot be overwritten because the tag is immutable."
)
_SAID = "Another deployment published the same image"

# `cdk synth` as in test_deploy_graph_sources_context.py. Every other cdk command takes its
# exit status and its output from the next entry of FAKE_CDK_ANSWERS, and succeeds once the
# list is used up.
_FAKE_PNPM = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["FAKE_PNPM_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
if "synth" in sys.argv:
    os.makedirs("infra/cdk.out", exist_ok=True)
    with open("infra/cdk.out/coa3-dev-network.template.json", "w") as template:
        template.write('{"Resources": {}}')
    with open("infra/cdk.out/coa3-dev-network.assets.json", "w") as assets:
        assets.write("{}")
    sys.exit(0)
if "cdk" not in sys.argv:
    sys.exit(0)
path = os.environ["FAKE_CDK_ANSWERS"]
answers = json.load(open(path))
if answers:
    status, said = answers.pop(0)
    json.dump(answers, open(path, "w"))
    print("building the images ...")
    print(said, file=sys.stderr)
    sys.exit(status)
print("deployed")
"""
_FAKE_AWS = """#!/usr/bin/env bash
case "$1 $2" in
  "ssm get-parameter") echo "An error occurred (ParameterNotFound)" >&2 ;;
  *) echo "An error occurred (ValidationError): Stack does not exist" >&2 ;;
esac
exit 254
"""


def _deploy(tmp_path: Path, answers: list[tuple[int, str]], *arguments: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
    """Run deploy.sh; return its result and the argv of each cdk command after the synth."""
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("deploy.sh", "cn_deploy_blockers.py", "cn_image_context_check.py", "cn_deploy_config.py"):
        shutil.copy(_ROOT / "scripts" / name, scripts / name)
    (scripts / "lib").mkdir()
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
    pnpm_log, script = tmp_path / "pnpm.log", tmp_path / "answers.json"
    script.write_text(json.dumps(answers))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_"))}
    env.update(
        {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "SCL_PREFIX": PREFIX,
            "SCL_EXPECT_COMMIT": release_commit(tmp_path / "repo"),
            "FAKE_PNPM_LOG": str(pnpm_log),
            "FAKE_CDK_ANSWERS": str(script),
            "CDK_DOCKER": "docker",
        }
    )
    result = subprocess.run(
        ["bash", str(scripts / "deploy.sh"), "dev", *arguments], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    calls = [json.loads(line) for line in pnpm_log.read_text().splitlines()]
    return result, [argv[argv.index("cdk") + 1 :] for argv in calls if "cdk" in argv and "synth" not in argv]


def test_an_image_another_deployment_published_meanwhile_is_not_a_failure(tmp_path: Path) -> None:
    result, cdk = _deploy(tmp_path, [(1, _TAKEN)])
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    # the same command, once more, and nothing else
    assert [argv[0] for argv in cdk] == ["deploy", "deploy"] and cdk[0] == cdk[1]
    assert _SAID in output and _REPOSITORY in output and "=== Deployment to dev complete ===" in output
    # what CDK said the first time is not swallowed
    assert "cannot be overwritten because the tag is immutable" in output


def test_it_is_done_once_more_and_not_again(tmp_path: Path) -> None:
    result, cdk = _deploy(tmp_path, [(1, _TAKEN), (1, _TAKEN)])
    assert result.returncode == 1 and [argv[0] for argv in cdk] == ["deploy", "deploy"]
    assert "=== Deployment to dev complete ===" not in result.stdout


@pytest.mark.parametrize(
    "said",
    [
        "coa3-dev-serve: fail: The stack named coa3-dev-serve failed to deploy: UPDATE_ROLLBACK_COMPLETE",
        "fail: docker push: denied: User is not authorized to perform: ecr:InitiateLayerUpload",
        # the same refusal by a repository that is not the account's CDK asset repository: not this case
        "tag invalid: The image tag 'v3' already exists in the 'coa3-dev-entry' repository and cannot be overwritten "
        "because the tag is immutable.",
        # a tag that exists, in the asset repository, refused for another reason
        f"The image tag '903cdfe0aa11' already exists in the '{_REPOSITORY}' repository",
        "",
    ],
    ids=["a stack failed", "the push is not allowed", "another repository", "not about immutability", "no message"],
)
def test_any_other_failure_ends_the_deployment_with_its_own_status(tmp_path: Path, said: str) -> None:
    result, cdk = _deploy(tmp_path, [(7, said)])
    assert result.returncode == 7 and [argv[0] for argv in cdk] == ["deploy"]
    assert _SAID not in result.stdout + result.stderr


def test_publishing_the_assets_first_is_treated_the_same(tmp_path: Path) -> None:
    result, cdk = _deploy(tmp_path, [(1, _TAKEN)], "--publish-assets-first")
    assert result.returncode == 0, result.stdout + result.stderr
    assert [argv[0] for argv in cdk] == ["publish-assets", "publish-assets", "deploy"] and cdk[0] == cdk[1]
    result, cdk = _deploy(tmp_path / "again", [(1, _TAKEN), (1, _TAKEN)], "--publish-assets-first")
    assert result.returncode == 1 and [argv[0] for argv in cdk] == ["publish-assets", "publish-assets"]


def test_a_deployment_that_succeeds_runs_each_command_once(tmp_path: Path) -> None:
    result, cdk = _deploy(tmp_path, [])
    assert result.returncode == 0 and [argv[0] for argv in cdk] == ["deploy"]
    assert _SAID not in result.stdout + result.stderr
    # what CDK prints still reaches the log of the deployment, on both streams
    assert "deployed" in result.stdout


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-serve.sh"])
def test_every_cdk_command_that_publishes_images_goes_through_the_one_helper(script: str) -> None:
    text = (_ROOT / "scripts" / script).read_text(encoding="utf-8")
    commands = re.findall(r"^(.*?)pnpm --filter coa-infra exec cdk (deploy|publish-assets)\b", text, flags=re.M)
    assert commands, script
    assert all(before.strip() == "coa_cdk_publishing" for before, _ in commands), commands
    assert 'lib/cdk-context.sh"' in text
