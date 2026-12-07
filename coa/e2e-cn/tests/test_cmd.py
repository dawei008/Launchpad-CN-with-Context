"""The command-based items name their deployment (lib/cmd.py): no network.

Items 1 and 10 take the deployment's resource prefix and environment name. Neither has a
default, and a frozen live environment is refused before the first AWS call: an account
can hold more than one deployment and they are told apart by name only.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lib import cmd

BASE = ["--profile", "p", "--region", "cn-northwest-1", "--run-id", "r1"]


def parse(*extra: str):
    return cmd.base_parser("an item").parse_args([*BASE, *extra])


@pytest.mark.parametrize("extra", [(), ("--prefix", "coa3"), ("--env", "v3")])
def test_prefix_and_env_have_no_default(extra, capsys):
    with pytest.raises(SystemExit) as stop:
        parse(*extra)

    assert stop.value.code == 2
    assert "the following arguments are required" in capsys.readouterr().err


def test_a_named_deployment_is_accepted(tmp_path, monkeypatch):
    monkeypatch.setenv("E2E_EVIDENCE_DIR", str(tmp_path))
    args = parse("--prefix", "coa3", "--env", "v3")

    cfg = cmd.cfg_for(args, "aws cn-northwest-1 coa3-v3")

    assert (args.prefix, args.env) == ("coa3", "v3")
    assert cfg.evidence_dir == tmp_path / "r1"


@pytest.mark.parametrize(
    ("prefix", "env"), [("coa", "dev"), ("COA", "dev"), ("coa", "v3"), ("coa-v3", "x"), ("coa_dev", "x")]
)
def test_the_frozen_live_environment_is_refused_before_any_aws_call(prefix, env, monkeypatch, capsys):
    def no_boto3(*_args, **_kwargs):
        raise AssertionError("an AWS session was opened")

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(Session=no_boto3))
    args = parse("--prefix", prefix, "--env", env)

    for act in (lambda: cmd.cfg_for(args, "x"), lambda: cmd.session(args)):
        with pytest.raises(SystemExit) as stop:
            act()
        assert stop.value.code == 2
        error = capsys.readouterr().err
        assert "refusing to run" in error
        assert "frozen live environment" in error


@pytest.mark.parametrize(("prefix", "env"), [("", "v3"), ("coa3", "")])
def test_an_empty_prefix_or_env_is_refused(prefix, env, capsys):
    args = parse("--prefix", prefix, "--env", env)

    with pytest.raises(SystemExit) as stop:
        cmd.session(args)

    assert stop.value.code == 2
    assert "there is no default" in capsys.readouterr().err


def test_a_session_is_opened_for_a_named_deployment(monkeypatch):
    opened = {}
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(Session=lambda **kw: opened.update(kw) or "session"))

    assert cmd.session(parse("--prefix", "coa3", "--env", "v3")) == "session"
    assert opened == {"profile_name": "p", "region_name": "cn-northwest-1"}


def test_an_item_without_a_deployment_takes_no_prefix(tmp_path, monkeypatch):
    """A parser made with aws=False has no --prefix of its own (item 11 adds the names it synthesizes under)."""
    monkeypatch.setenv("E2E_EVIDENCE_DIR", str(tmp_path))
    args = cmd.base_parser("item 11", aws=False).parse_args(["--run-id", "r1"])

    assert not hasattr(args, "prefix")
    assert cmd.cfg_for(args, "local checkout").run_id == "r1"


def test_the_rule_is_the_repository_wide_one():
    assert cmd.DEPLOY_TARGET.is_file()
    assert (cmd.ROOT.parents[1] / "platform" / "guard" / "frozen-environments.json").is_file()


# ── run.py: the target is a URL, so the target is asked which deployment it is ──

RUNTIME = "arn:aws-cn:bedrock-agentcore:cn-northwest-1:123456789012:runtime/{name}-AbCd123456"


def _runtime_config(stage="v3", serve="coa3_v3_context_manager", mcp="coa3_v3_mcp_server"):
    rc = {"region": "cn-northwest-1", "stage": stage, "authority": "/idp/realms/platform"}
    if serve:
        rc["serveRuntimeArn"] = RUNTIME.format(name=serve)
    if mcp:
        rc["mcpRuntimeArn"] = RUNTIME.format(name=mcp)
    return rc


def test_a_target_that_says_it_is_the_named_deployment_is_accepted():
    assert cmd.deployment_mismatch(_runtime_config(), "coa3", "v3") is None
    assert cmd.deployment_mismatch(_runtime_config(mcp=None), "coa3", "v3") is None


@pytest.mark.parametrize(
    ("runtime_config", "reason"),
    [
        # E2E_BASE_URL is the address of another deployment.
        (_runtime_config("dev", "coa_dev_context_manager", "coa_dev_mcp_server"), "names the environment 'dev'"),
        (
            _runtime_config("v3", "coa_v2_context_manager", "coa_v2_mcp_server"),
            "names the runtime coa_v2_context_manager",
        ),
        (
            _runtime_config("v3", "coa3_v3_context_manager", "coa_dev_mcp_server"),
            "names the runtime coa_dev_mcp_server",
        ),
        (_runtime_config("v3", "coa3_v20_context_manager", None), "names the runtime coa3_v20_context_manager"),
        (_runtime_config("v3", "coa32_v2_context_manager", None), "names the runtime coa32_v2_context_manager"),
        (_runtime_config("v3", None, None), "names no runtime"),
        ({"stage": "v3", "serveRuntimeArn": "/agentcore/serve"}, "in an ARN that cannot be read"),
        ({}, "names the environment None"),
        ([], "is not a JSON object"),
        (None, "is not a JSON object"),
    ],
)
def test_a_target_that_is_another_deployment_or_cannot_say_is_refused(runtime_config, reason):
    assert reason in (cmd.deployment_mismatch(runtime_config, "coa3", "v3") or "")


def test_an_endpoint_override_must_be_on_the_checked_target():
    base = "https://203.0.113.10:8443"
    assert cmd.origin_mismatch(base, {"E2E_API_URL": None, "E2E_MCP_URL": f"{base}/agentcore/mcp"}) is None
    assert "E2E_API_URL is not on the target's origin" in (
        cmd.origin_mismatch(base, {"E2E_API_URL": "https://198.51.100.7:8443/api/"}) or ""
    )
    assert "E2E_OIDC_ISSUER" in (cmd.origin_mismatch(base, {"E2E_OIDC_ISSUER": "https://203.0.113.10:9443/idp"}) or "")


def _cfg(**overrides):
    fields = {"base_url": "https://203.0.113.10:8443", "api_url": None, "mcp_url": None, "oidc_issuer": None}
    return SimpleNamespace(**{**fields, **overrides})


def test_the_runner_goes_on_when_the_target_is_the_named_deployment():
    args = SimpleNamespace(prefix="coa3", env="v3")

    assert cmd.require_same_deployment(_cfg(), args, lambda _cfg: _runtime_config()) is None


@pytest.mark.parametrize(
    ("cfg", "fetch", "reason"),
    [
        (_cfg(), lambda _c: _runtime_config("dev", "coa_dev_context_manager"), "is not the deployment 'coa3-v3'"),
        (_cfg(), lambda _c: (_ for _ in ()).throw(TimeoutError("no answer")), "could not be asked which deployment"),
        (_cfg(api_url="https://198.51.100.7/api/"), lambda _c: _runtime_config(), "E2E_API_URL is not on the target"),
    ],
)
def test_the_runner_stops_with_status_2_when_the_target_is_not(cfg, fetch, reason, capsys):
    with pytest.raises(SystemExit) as stop:
        cmd.require_same_deployment(cfg, SimpleNamespace(prefix="coa3", env="v3"), fetch)

    assert stop.value.code == 2
    assert reason in capsys.readouterr().err


def test_an_override_off_the_target_is_refused_before_the_target_is_asked():
    def never(_cfg):
        raise AssertionError("the target was asked")

    with pytest.raises(SystemExit):
        cmd.require_same_deployment(
            _cfg(mcp_url="https://198.51.100.7/mcp"), SimpleNamespace(prefix="coa3", env="v3"), never
        )


# ── tools/keycloak_login_check.py changes a password: a realm on this host only ──


@pytest.mark.parametrize("url", ["https://127.0.0.1:38443", "https://localhost:8443", "https://[::1]:8443"])
def test_a_loopback_realm_is_local(url):
    assert cmd.not_local(url) is None


@pytest.mark.parametrize("url", ["https://203.0.113.10:8443", "https://idp.example.com", "https://127.example.com", ""])
def test_any_other_address_is_not(url):
    assert "not this host" in (cmd.not_local(url) or "")


# ── which namespace a teardown may delete ─────────────────────────────────────────────────────

RUNS = {"name": "e2e-r1-ns", "id": "id-of-the-run"}
OTHERS = [{"name": "e2e-v3-r2-ns", "id": "kept-1"}, {"name": "e2e-v3-r2-zh", "id": "kept-2"}]


def test_the_namespace_the_run_made_may_be_deleted_when_its_name_leads_to_it_alone():
    assert cmd.teardown_namespace_problem(RUNS, [*OTHERS, RUNS]) is None
    assert cmd.teardown_namespace_gone(RUNS, [*OTHERS, RUNS]) is False


@pytest.mark.parametrize(
    ("listed", "reason"),
    [
        ([{"name": "e2e-r1-ns", "id": "another"}], "is another, not the id-of-the-run this run created"),
        ([RUNS, {"name": "e2e-r1-ns", "id": "another"}], "2 namespaces are named 'e2e-r1-ns'"),
        ([{"name": "renamed", "id": "id-of-the-run"}], "is now named 'renamed', not 'e2e-r1-ns'"),
        ([RUNS, {"name": "e2e-r1-ns-copy", "id": "x"}], "other namespaces' names contain 'e2e-r1-ns' (e2e-r1-ns-copy)"),
        ([RUNS, {"name": "x-e2e-r1-ns", "id": "x"}], "other namespaces' names contain 'e2e-r1-ns' (x-e2e-r1-ns)"),
    ],
)
def test_a_name_that_leads_elsewhere_too_refuses_the_deletion(listed, reason):
    assert reason in cmd.teardown_namespace_problem(RUNS, [*OTHERS, *listed])


@pytest.mark.parametrize("recorded", [{}, {"name": "e2e-r1-ns"}, {"id": "id-of-the-run"}, {"name": "", "id": "x"}])
def test_a_record_without_name_or_id_refuses_the_deletion(recorded):
    assert "names no namespace" in cmd.teardown_namespace_problem(recorded, [*OTHERS, RUNS])


def test_a_namespace_listed_under_neither_its_name_nor_its_id_is_gone():
    assert cmd.teardown_namespace_problem(RUNS, OTHERS) is None and cmd.teardown_namespace_gone(RUNS, OTHERS) is True
    assert cmd.teardown_namespace_gone(RUNS, [{"name": "e2e-r1-ns", "id": "another"}]) is False
    # a longer name that merely contains the run's is somebody else's, and the run's is gone
    longer = [*OTHERS, {"name": "e2e-r1-ns-copy", "id": "x"}]
    assert cmd.teardown_namespace_problem(RUNS, longer) is None and cmd.teardown_namespace_gone(RUNS, longer) is True
