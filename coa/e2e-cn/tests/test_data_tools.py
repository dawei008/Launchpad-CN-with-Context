"""The rule for test data, and item 11, name their deployment (lib/cmd.py): no network.

An account can hold the fixtures of more than one deployment, and nothing but their names
tells them apart: fixtures made without a deployment's prefix are the Glue databases
`retail_en` and `retail_zh` and the bucket `coa-testdata-...`. A tool run with those
names would add tables to them, retag them or delete them. So a tool is told the
deployment's prefix, a prefix with a frozen live environment is refused, and the fixtures
carry the prefix.
The tool that makes the test data is tools/fixtures.py (tests/test_fixtures.py).
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from lib import cmd


def _load(relative: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


item11 = _load("items/item11_regression.py", "item11_regression")


# ── lib/cmd.py: which fixtures belong to which deployment ────────────────────


def test_fixtures_named_for_the_deployment_are_accepted():
    assert cmd.data_target_problem("coa3", "coa3_e2e_retail_en", "coa3-e2e-data-123456789012") is None
    assert cmd.data_target_problem("acme", "acme_retail", None) is None
    assert cmd.data_target_problem("coa3") is None


@pytest.mark.parametrize(
    ("prefix", "database", "bucket", "reason"),
    [
        (None, "x_db", None, "no resource prefix was given and there is no default"),
        ("", "x_db", None, "no resource prefix was given and there is no default"),
        ("coa", "coa_e2e_retail_en", "coa-testdata-123456789012", "frozen live environment"),
        ("COA", "COA_e2e_retail_en", None, "frozen live environment"),
        # The family: 'coa-demo' is refused too, because its database stem 'coa_demo_' is the stem
        # of a frozen prefix's demo databases.
        ("coa-demo", "coa_demo_orders_20260101", "coa-demo-x", "frozen live environment"),
        ("coa_demo", "coa_demo_orders_20260101", None, "frozen live environment"),
        ("my-env", "my_env_retail", None, "is not a valid resource prefix"),
        # Fixtures without the deployment's prefix, asked for under it.
        ("coa3", "retail_en", None, "the Glue database 'retail_en' is not one of the deployment 'coa3'"),
        ("coa3", "coa_e2e_retail_en", None, "is not one of the deployment 'coa3'"),
        ("coa3", "coa3e2e_retail_en", None, "does not start with 'coa3_'"),
        ("coa3", "coa3_db", "coa-testdata-123456789012", "the bucket 'coa-testdata-123456789012' is not one of"),
        ("coa3", "coa3_db", "coa32-e2e-data", "does not start with 'coa3-'"),
    ],
)
def test_other_deployments_fixtures_are_refused(prefix, database, bucket, reason):
    assert reason in (cmd.data_target_problem(prefix, database, bucket) or "")


# ── items/item11_regression.py ───────────────────────────────────────────────


ITEM_11 = ["--repo", ".", "--prefix", "coa3", "--env", "v3", "--region", "cn-northwest-1", "--run-id", "r1"]


def test_item_11_synthesizes_the_deployment_as_it_is_deployed():
    """Under its own names, for its own region, with the query trace history on."""
    args = item11.parser().parse_args(ITEM_11)

    assert item11.synth_command(args.region, args.prefix, args.env) == [
        "mise", "exec", "--", "scripts/cn-synth.sh", "cn-northwest-1",
        "resource_prefix=coa3", "env=v3", "query_trace_history=true",
    ]  # fmt: skip


@pytest.mark.parametrize("missing", ["--prefix", "--env", "--region"])
def test_item_11_has_no_default_names(missing, capsys):
    given = [x for i, x in enumerate(ITEM_11) if ITEM_11[i - i % 2] != missing]

    with pytest.raises(SystemExit) as stop:
        item11.parser().parse_args(given)

    assert stop.value.code == 2
    assert f"the following arguments are required: {missing}" in capsys.readouterr().err


def test_item_11_refuses_a_frozen_name(tmp_path, monkeypatch):
    monkeypatch.setenv("E2E_EVIDENCE_DIR", str(tmp_path))
    args = item11.parser().parse_args([*ITEM_11[:2], "--prefix", "coa", "--env", "dev", *ITEM_11[6:]])

    with pytest.raises(SystemExit) as stop:
        cmd.cfg_for(args, "local checkout")

    assert stop.value.code == 2


def test_item_11_hands_its_commands_no_credential_and_no_deployment_variable():
    """The run's own shell holds the profile, the deployment variables and the run's passwords."""
    environment = {
        "PATH": "/usr/bin",
        "HOME": "/home/x",
        "AWS_PROFILE": "admin",
        "AWS_ACCESS_KEY_ID": "AKIA…",
        "SCL_PREFIX": "coa3",
        "SCL_QUERY_TRACE_HISTORY": "false",
        "E2E_ADMIN_PASSWORD": "secret",
        "CDK_DEFAULT_REGION": "us-east-1",
        "UV_DEFAULT_INDEX": "https://mirror.example/simple",
    }

    cleaned = item11.clean_environment(environment)

    assert sorted(cleaned) == sorted(
        [
            "PATH",
            "HOME",
            "UV_DEFAULT_INDEX",
            "AWS_EC2_METADATA_DISABLED",
            "AWS_CONFIG_FILE",
            "AWS_SHARED_CREDENTIALS_FILE",
        ]
    )
    assert cleaned["AWS_CONFIG_FILE"] == "/dev/null" and cleaned["PATH"].endswith(":/usr/bin")


def test_item_11_hands_the_repository_tests_to_the_queue_script_of_a_shared_host(tmp_path, monkeypatch):
    """With HEAVY_RUN set and no --gate, the pytest step goes through the queue script (the
    helper the repository's other entry points use); the projects' test targets do that
    themselves inside nx, so the item does not wrap them a second time."""
    repo, tools, evidence = tmp_path / "coa", tmp_path / "bin", tmp_path / "evidence"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/cn-synth.sh").write_text("#!/bin/sh\n")
    tools.mkdir()
    mise = tools / "mise"
    mise.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path}/asked"\n'
        'case "$*" in *"nx run-many"*) echo "Successfully ran target test for 14 projects";; esac\n'
    )
    queue = tools / "heavy-run"
    queue.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/queued"\nexec "$@"\n')
    for script in (mise, queue):
        script.chmod(0o755)
    # the helper asks this process's cgroup whether it is already under a memory cap: not here
    (tmp_path / "cgroup").write_text("0::/stand-in\n")
    (tmp_path / "fs/stand-in").mkdir(parents=True)
    (tmp_path / "fs/stand-in/memory.max").write_text("max\n")
    monkeypatch.setenv("LPCOA_CGROUP_FILE", str(tmp_path / "cgroup"))
    monkeypatch.setenv("LPCOA_CGROUP_ROOT", str(tmp_path / "fs"))
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("E2E_EVIDENCE_DIR", str(evidence))
    monkeypatch.setenv("HEAVY_RUN", str(queue))

    assert item11.main(["--repo", str(repo), *ITEM_11[2:]]) == 0

    assert (tmp_path / "queued").read_text().splitlines() == ["mise exec -- uv run pytest tests/unit -q"]
    assert (tmp_path / "asked").read_text().splitlines()[-1] == "exec -- uv run pytest tests/unit -q"


def test_item_11_runs_the_synth_and_both_test_suites_and_judges_their_exit(tmp_path, monkeypatch, capsys):
    """The real item on a stand-in toolchain: `mise` records what it was asked and answers as told."""
    repo, tools, evidence = tmp_path / "coa", tmp_path / "bin", tmp_path / "evidence"
    (repo / "scripts").mkdir(parents=True)
    (repo / "scripts/cn-synth.sh").write_text("#!/bin/sh\n")
    tools.mkdir()
    mise = tools / "mise"
    mise.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path}/asked"\n'
        f'env | grep -c -E "^(SCL_|E2E_|AWS_PROFILE)" >> "{tmp_path}/leaked"\n'
        'case "$*" in\n'
        '  *"nx run-many"*) echo "Successfully ran target test for 14 projects";;\n'
        f'  *"pytest tests/unit"*) exit $(cat "{tmp_path}/pytest-exit");;\n'
        "esac\n"
    )
    mise.chmod(0o755)
    (tmp_path / "pytest-exit").write_text("0")
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))  # the item puts ~/.local/bin first: this host's own mise is there
    monkeypatch.setenv("E2E_EVIDENCE_DIR", str(evidence))
    monkeypatch.setenv("SCL_PREFIX", "coa")
    monkeypatch.setenv("AWS_PROFILE", "admin")
    monkeypatch.delenv("HEAVY_RUN", raising=False)  # this host's queue script is not part of the stand-in
    argv = ["--repo", str(repo), *ITEM_11[2:]]

    assert item11.main(argv) == 0

    asked = (tmp_path / "asked").read_text().splitlines()
    assert asked == [
        "exec -- scripts/cn-synth.sh cn-northwest-1 resource_prefix=coa3 env=v3 query_trace_history=true",
        "exec -- pnpm nx run-many -t test --skip-nx-cache",
        "exec -- uv run pytest tests/unit -q",
    ]
    assert set((tmp_path / "leaked").read_text().split()) == {"0"}

    (tmp_path / "pytest-exit").write_text("1")
    assert item11.main(argv) == 1
    import json

    result = json.loads((evidence / "r1/item11/result.json").read_text())
    assert result["status"] == "fail" and result["reason"] == "repo-level tests (tests/unit) pass"
    assert [a["status"] for a in result["attempts"]] == ["pass", "fail"]
