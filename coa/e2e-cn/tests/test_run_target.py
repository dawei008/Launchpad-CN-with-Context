"""run.py names its deployment and asks the target whether it is that one: no browser, no network.

The runner creates and deletes namespaces and sources at E2E_BASE_URL, so an environment file
kept from another deployment must not be enough to aim it there.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("playwright")  # run.py imports the browser helpers

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import run

RUNTIME = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/{name}-AbCd123456"


REGION = ("--region", "cn-northwest-1")


@pytest.fixture
def runner(monkeypatch, tmp_path):
    """run.main told to act, with E2E_BASE_URL set, a recorded runtime-config.json and a browser that must not open."""
    for name in [n for n in os.environ if n.startswith("E2E_")]:
        monkeypatch.delenv(name)
    ca = tmp_path / "ca.pem"
    ca.write_text("a CA certificate\n")
    monkeypatch.setenv("E2E_BASE_URL", "https://203.0.113.10:8443")
    monkeypatch.setenv("E2E_TLS", "ca")
    monkeypatch.setenv("E2E_CA_FILE", str(ca))
    monkeypatch.setenv("E2E_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setenv("E2E_RUN_ID", "r1")
    monkeypatch.setenv("E2E_ADMIN_USER", "admin")
    monkeypatch.setenv("E2E_ADMIN_PASSWORD", "a-password-of-the-run")
    monkeypatch.setenv("E2E_VIEWER_USER", "viewer@example.com")  # a user the operator made: no AWS call for item 9
    monkeypatch.setenv("E2E_VIEWER_PASSWORD", "another-password")
    asked, opened = [], []

    def no_browser(_cfg):
        opened.append(True)
        raise AssertionError("the browser was opened")

    monkeypatch.setattr(run, "open_browser", no_browser)

    def main(*argv, runtime_config=None, execute=True):
        def fetch(_cfg):
            asked.append(True)
            if runtime_config is None:
                raise ConnectionError("no answer")
            return runtime_config

        monkeypatch.setattr(run.oidc, "runtime_config", fetch)
        monkeypatch.setattr(run.oidc, "console_problem", lambda _cfg: None)  # a console is there to drive
        return run.main([*argv, *(["--execute"] if execute else [])])

    main.asked, main.opened = asked, opened
    return main


DEV = {"stage": "dev", "region": "cn-northwest-1", "serveRuntimeArn": RUNTIME.format(name="coa_dev_context_manager")}
NAMED = {"stage": "v3", "region": "cn-northwest-1", "serveRuntimeArn": RUNTIME.format(name="coa3_v3_context_manager")}


@pytest.mark.parametrize(
    "given",
    [(), ("--prefix", "coa3", *REGION), ("--env", "v3", *REGION), ("--prefix", "coa3", "--env", "v3")],
)
@pytest.mark.parametrize("mode", [("--items", "3"), ("--round",), ("--teardown",), ("--summary",)])
def test_the_runner_has_no_default_deployment_or_region(runner, given, mode, capsys):
    with pytest.raises(SystemExit) as stop:
        runner(*given, *mode, runtime_config=NAMED)

    assert stop.value.code == 2
    assert "the following arguments are required" in capsys.readouterr().err
    assert runner.asked == []


@pytest.mark.parametrize(("prefix", "env"), [("coa", "dev"), ("coa", "v3"), ("coa-v3", "x"), ("coa_dev", "x")])
@pytest.mark.parametrize("mode", [("--items", "3"), ("--round",), ("--teardown",), ("--drop", "glue"), ("--summary",)])
@pytest.mark.parametrize("execute", [True, False])
def test_a_frozen_name_stops_the_runner_before_it_reads_anything(runner, prefix, env, mode, execute, capsys):
    with pytest.raises(SystemExit) as stop:
        runner("--prefix", prefix, "--env", env, *REGION, *mode, runtime_config=DEV, execute=execute)

    assert stop.value.code == 2
    assert "frozen live environment" in capsys.readouterr().err
    assert runner.asked == []


@pytest.mark.parametrize(
    "mode", [("--items", "3"), ("--items", "2,3,4,5,8,6,7,9"), ("--teardown",), ("--drop", "glue")]
)
def test_a_target_that_is_another_deployment_stops_the_runner_before_the_browser_opens(
    runner, mode, capsys, monkeypatch
):
    """The URL is the address of another deployment than the one named."""
    monkeypatch.setenv("E2E_MCP_CLIENT_ID", "coa-mcp-cli")  # item 7's client is given: no AWS session is needed
    with pytest.raises(SystemExit) as stop:
        runner("--prefix", "coa3", "--env", "v3", *REGION, *mode, runtime_config=DEV)

    assert stop.value.code == 2
    error = capsys.readouterr().err
    assert "is not the deployment 'coa3-v3'" in error
    assert "names the environment 'dev'" in error
    assert runner.asked == [True] and runner.opened == []


def test_a_target_in_another_region_stops_the_runner(runner, capsys):
    """The AWS calls of the run go to the region it was told; the target must be there."""
    with pytest.raises(SystemExit) as stop:
        runner("--prefix", "coa3", "--env", "v3", "--region", "cn-north-1", "--items", "3", runtime_config=NAMED)

    assert stop.value.code == 2
    assert "names the region 'cn-northwest-1', not 'cn-north-1'" in capsys.readouterr().err
    assert runner.opened == []


def test_a_target_that_cannot_be_asked_stops_the_runner(runner, capsys):
    with pytest.raises(SystemExit) as stop:
        runner("--prefix", "coa3", "--env", "v3", *REGION, "--items", "3", runtime_config=None)

    assert stop.value.code == 2
    assert "could not be asked which deployment it is" in capsys.readouterr().err


def test_a_target_that_is_the_named_deployment_gets_as_far_as_the_browser(runner, tmp_path):
    """The control: only the stand-in browser stops this run, and the item says so."""
    status = runner("--prefix", "coa3", "--env", "v3", *REGION, "--items", "3", runtime_config=NAMED)

    assert status == 1
    assert runner.asked == [True] and runner.opened == [True]
    result = json.loads((tmp_path / "r1/item03/result.json").read_text())
    assert result["status"] == "fail" and "the browser was opened" in result["reason"]


def test_the_summary_alone_asks_nothing_of_the_target(runner):
    """It reads the evidence directory of the run and touches nothing."""
    status = runner("--prefix", "coa3", "--env", "v3", *REGION, "--summary", runtime_config=None, execute=False)

    assert status in (0, 1)
    assert runner.asked == [] and runner.opened == []


@pytest.mark.parametrize("mode", [("--items", "3"), ("--round",), ("--teardown",), ("--drop", "glue")])
def test_without_execute_the_runner_asks_nothing_and_opens_nothing(runner, mode, capsys):
    status = runner("--prefix", "coa3", "--env", "v3", *REGION, *mode, runtime_config=DEV, execute=False)

    assert status == 0
    assert json.loads(capsys.readouterr().out)["mode"].startswith("rehearsal")
    assert runner.asked == [] and runner.opened == []


@pytest.mark.parametrize("mode", [None, "ignore", "strict"])
def test_an_entry_is_not_reached_without_its_own_ca(runner, monkeypatch, mode, capsys):
    """Not with the system trust store, and not with the check switched off."""
    monkeypatch.delenv("E2E_CA_FILE")
    if mode:
        monkeypatch.setenv("E2E_TLS", mode)
    else:
        monkeypatch.delenv("E2E_TLS")

    with pytest.raises(SystemExit) as stop:
        runner("--prefix", "coa3", "--env", "v3", *REGION, "--items", "3", runtime_config=NAMED)

    assert stop.value.code == 2
    assert "no --ca-file was given" in capsys.readouterr().err
    assert runner.asked == []


@pytest.mark.parametrize("where", ["inside", "missing"])
def test_evidence_does_not_go_into_a_checkout_and_has_no_default_place(runner, monkeypatch, where, capsys):
    if where == "inside":
        monkeypatch.setenv("E2E_EVIDENCE_DIR", str(Path(run.__file__).parent / "evidence"))
    else:
        monkeypatch.delenv("E2E_EVIDENCE_DIR")

    with pytest.raises(SystemExit) as stop:
        runner("--prefix", "coa3", "--env", "v3", *REGION, "--items", "3", runtime_config=NAMED)

    assert stop.value.code == 2
    expected = "is inside the git checkout" if where == "inside" else "no evidence directory was given"
    assert expected in capsys.readouterr().err
    assert runner.asked == [] and runner.opened == []


def test_an_item_that_calls_aws_needs_a_profile(runner, capsys):
    with pytest.raises(SystemExit) as stop:
        runner("--prefix", "coa3", "--env", "v3", *REGION, "--items", "1,10", runtime_config=NAMED)

    assert stop.value.code == 2
    assert "no --profile was given and these call AWS: item 1, item 10" in capsys.readouterr().err
    assert runner.asked == []


# ── tools/explore.py: signs in as the administrator and can click, so it is held to the same rule ──


def _explore(monkeypatch, *argv, runtime_config):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "explore", Path(__file__).resolve().parent.parent / "tools/explore.py"
    )
    explore = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(explore)

    def no_browser(_cfg):
        raise AssertionError("the browser was opened")

    monkeypatch.setattr(explore, "open_browser", no_browser)
    monkeypatch.setattr(explore.oidc, "runtime_config", lambda _cfg: runtime_config)
    monkeypatch.setattr(sys, "argv", ["explore.py", *argv])
    return explore.main()


def test_explore_has_no_default_deployment_and_refuses_a_frozen_one(runner, monkeypatch, capsys):
    with pytest.raises(SystemExit) as stop:
        _explore(monkeypatch, "/namespaces", runtime_config=NAMED)
    assert stop.value.code == 2
    assert "the following arguments are required: --prefix, --env" in capsys.readouterr().err

    with pytest.raises(SystemExit) as stop:
        _explore(monkeypatch, "--prefix", "coa", "--env", "dev", "/namespaces", runtime_config=DEV)
    assert stop.value.code == 2
    assert "frozen live environment" in capsys.readouterr().err


def test_explore_stops_before_the_browser_when_the_target_is_another_deployment(runner, monkeypatch, capsys):
    with pytest.raises(SystemExit) as stop:
        _explore(monkeypatch, "--prefix", "coa3", "--env", "v3", "click=Delete", runtime_config=DEV)

    assert stop.value.code == 2
    assert "is not the deployment 'coa3-v3'" in capsys.readouterr().err


def test_explore_gets_as_far_as_the_browser_on_the_named_deployment(runner, monkeypatch):
    with pytest.raises(AssertionError, match="the browser was opened"):
        _explore(monkeypatch, "--prefix", "coa3", "--env", "v3", "/namespaces", runtime_config=NAMED)
