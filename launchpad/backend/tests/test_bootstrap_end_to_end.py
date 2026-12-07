"""`make bootstrap` end to end: `scripts/bootstrap.py::main()` over the REAL `run_bootstrap`.

Nothing between the script and the AWS clients is stubbed (`tests/bootstrap_world.py`), so the
summary the script prints is the one the stage functions really return. A key the script
reads and a stage does not return raises `KeyError` after every resource has been created,
and unit tests that give each side its own hand-written dictionary stay green.
"""

import re

from app.services import bootstrap as bs
from tests import bootstrap_world as world
from tests.bootstrap_world import host_environment  # noqa: F401
from tests.test_bootstrap_script import bootstrap_script


def _run_script(monkeypatch, capsys, *argv: str) -> tuple[int, str]:
    monkeypatch.setattr(bootstrap_script, "ensure_agentcore_cli", lambda: "0.21.1")
    monkeypatch.setattr(bootstrap_script.sys, "argv",
                        ["bootstrap.py", "--region", world.REGION, *argv])
    code = bootstrap_script.main()
    return code, capsys.readouterr().out


def _rows(output: str) -> dict[str, str]:
    """The `══ bootstrap summary ══` table as {label: value}."""
    table = output[output.index("══ bootstrap summary ══"):]
    table = table[: table.index("config written")]
    rows = {}
    for line in table.splitlines()[1:]:
        if line.strip():
            label, value = re.split(r"\s{2,}", line.strip(), maxsplit=1)
            rows[label] = value
    return rows


def test_make_bootstrap_runs_every_stage_and_prints_the_summary(
    client, host_environment, monkeypatch, capsys  # noqa: F811
):
    """A first `make bootstrap` on a fresh environment: exit 0, every stage's row printed
    from the real return values, the resource map written."""
    w = world.World().install(monkeypatch)

    code, output = _run_script(monkeypatch, capsys)

    assert code == 0, output
    rows = _rows(output)
    gateway_url = f"https://{world.GATEWAY_ID}.gateway.example/mcp"
    outputs = world.base_stack_outputs()
    assert rows == {
        "account": world.ACCOUNT,
        "region": world.REGION,
        "agentcore CLI": "0.21.1",
        "artifacts bucket": outputs["ArtifactsBucketName"],
        "ecr repo": outputs["EcrRepoUri"],
        "codebuild": outputs["CodeBuildProjectName"],
        "memory domain": world.MEMORY_OUTPUTS["MemoryDomainEndpoint"],
        "memory stage": rows["memory stage"],
        "gateway": gateway_url,
        "gateway state": "created",
        "transaction search": "enabled",
        "policy": rows["policy"],
        "policy decisions log": rows["policy decisions log"],
        "eval worker": world.WORKER_ARN,
        "eval worker release": rows["eval worker release"],
        "eval worker state": "installed",
    }
    assert re.fullmatch(r"\d+ created · \d+ reused", rows["memory stage"])
    assert re.fullmatch(r"engine \S+ · \d+ active", rows["policy"])
    # the gateway stage created exactly the gateway — the bootstrap creates no target
    assert [c for c in w.control.calls if c.startswith("create_gateway")] == ["create_gateway"]
    assert w.control.targets[world.GATEWAY_ID] == {}
    # what the next start reads: the resource map in the config file
    resources = bs.load_config()["resources"]
    assert resources["gateway_id"] == world.GATEWAY_ID
    assert resources["gateway_url"] == gateway_url
    assert resources["eval_worker_runtime_arn"] == world.WORKER_ARN


def test_a_second_bootstrap_reuses_everything_and_still_prints_the_summary(
    client, host_environment, monkeypatch, capsys  # noqa: F811
):
    """`host-update.sh` step 10 (`bootstrap.py --skip-cdk`) on an environment that is
    already up: nothing is created again, the summary says reused."""
    w = world.World().install(monkeypatch)
    assert _run_script(monkeypatch, capsys)[0] == 0
    created_before = [c for c in w.control.calls if c.startswith("create_")]

    code, output = _run_script(monkeypatch, capsys, "--skip-cdk")

    assert code == 0, output
    rows = _rows(output)
    assert rows["gateway state"] == "reused"
    assert not [r for r in rows if r.startswith("target ")]
    assert rows["eval worker state"] == "reused"
    assert [c for c in w.control.calls if c.startswith("create_")] == created_before


def test_bootstrap_without_the_memory_stack_degrades_and_still_prints_the_summary(
    client, host_environment, monkeypatch, capsys  # noqa: F811
):
    world.World(memory_stack=False).install(monkeypatch)
    # the script itself refuses a missing stack before `run_bootstrap`; this is the summary
    # of a run whose memory stage degraded, so only the stage sees the stack as absent
    monkeypatch.setattr(bootstrap_script, "missing_stacks", lambda _region: [])

    code, output = _run_script(monkeypatch, capsys, "--skip-cdk")

    assert code == 0, output
    rows = _rows(output)
    assert "memory stage DEGRADED" in rows
    assert rows["gateway state"] == "created"


def test_the_summary_reads_only_keys_the_stages_return(
    client, host_environment, monkeypatch  # noqa: F811
):
    """The two shapes side by side: every key `scripts/bootstrap.py` subscripts on the
    gateway summary exists in what `run_gateway_bootstrap` really returns, and no summary
    key that the stage dropped is named anywhere in the script."""
    summary = world.World().run(monkeypatch)

    assert set(summary["gateway"]) == {"gateway"}
    assert set(summary["gateway"]["gateway"]) == {"id", "arn", "url", "created"}
    source = world.REPO_ROOT.joinpath("scripts", "bootstrap.py").read_text(encoding="utf-8")
    read = set(re.findall(r'gw\["(\w+)"\]', source))
    assert read and read <= set(summary["gateway"]), read - set(summary["gateway"])


def test_every_stack_output_the_bootstrap_reads_is_declared_by_a_stack():
    """A removed stack output must not leave a reader behind (`outputs["X"]` raises, and
    `outputs.get("X", "")` silently turns a feature off). Readers: the bootstrap service,
    the memory bootstrap and the scripts."""
    declared = {name for f in ("base_stack.py", "memory_stack.py", "memory_domain_stack.py")
                for name in world.declared_outputs(f)}
    # `deploy_cn.py` also reads the host and NLB CloudFormation templates' outputs
    for template in sorted((world.REPO_ROOT / "infra" / "ec2").glob("*.yaml")):
        text = template.read_text(encoding="utf-8")
        declared |= set(re.findall(r"^  (\w+):$", text[text.index("\nOutputs:"):], re.M))
    readers = [
        world.REPO_ROOT / "backend" / "app" / "services" / "bootstrap.py",
        world.REPO_ROOT / "backend" / "app" / "services" / "memory_bootstrap.py",
        *sorted((world.REPO_ROOT / "scripts").glob("*.py")),
    ]
    pattern = re.compile(
        r'(?:outputs|memory_outputs|stack_outputs"\])(?:\[|\.get\()\s*"([A-Z]\w+)"')
    read: dict[str, set[str]] = {}
    for path in readers:
        for name in pattern.findall(path.read_text(encoding="utf-8")):
            read.setdefault(name, set()).add(path.name)
    assert {"ArtifactsBucketName", "GatewayRoleArn"} <= set(read)
    # `deploy_cn.py` adds this key itself (the host's own URL, kept beside the NLB's)
    derived = {"DirectConsoleUrl"}
    undeclared = {name: sorted(files) for name, files in read.items()
                  if name not in declared | derived}
    assert undeclared == {}
