"""参数、拒绝名单、演练模式，以及执行模式在第一项之前问目标"你是哪套环境"。"""

from __future__ import annotations

import hashlib
import json
import pathlib

import acceptance_fakes as fakes
import pytest
import wiring_fakes
from acceptance_support import EXECUTE, summary_of

from lpcoa_acceptance import cli, items

REPO = pathlib.Path(__file__).resolve().parents[2]
CONSOLE_HOST, ENTRY_HOST = (url.split("//")[1].split(":")[0] for url in (fakes.CONSOLE, fakes.ENTRY))
REQUIRED = [
    "--region", "--launchpad-env", "--gateway-name", "--target-name", "--runtime-arn", "--coa-prefix", "--coa-env",
    "--identity-name", "--principal", "--namespace-id", "--console-url", "--issuer", "--ca-file", "--console-workspace",
    "--console-user", "--console-password-parameter", "--evidence-dir",
]


def base(files: dict[str, str], **changed: str | None) -> list[str]:
    """全部环境标识；``changed`` 换掉其中几个（``None`` 是去掉）。键是去掉 ``--``、把 ``-`` 换成 ``_`` 的名字。"""
    argv = [*fakes.base_args(files["ca"], files["evidence"]), *fakes.item_args(files["fixture"])]
    pairs = dict(zip(argv[0::2], argv[1::2], strict=True))
    for name, value in changed.items():
        flag = "--" + name.replace("_", "-")
        if value is None:
            pairs.pop(flag)
        else:
            pairs[flag] = value
    return [part for pair in pairs.items() for part in pair]


def nothing_was_called(env: fakes.Env, files: dict[str, str]) -> bool:
    return env.requests == [] and env.aws == [] and env.changes == [] and not pathlib.Path(files["evidence"]).exists()


# ---- 没有默认值 ----------------------------------------------------------------------------


#: 接线和数据页面的三个标识：分阶段验收（--without-…）时可以没有，所以由驱动自己的规则要求，不由参数解析要求。
REQUIRED_UNLESS_STAGED = ["--runtime-arn", "--principal", "--namespace-id"]


def test_the_list_of_required_identifiers_is_what_the_parser_requires():
    required = sorted(option for action in cli.build_parser()._actions if action.required for option in action.option_strings)
    assert required == sorted(set(REQUIRED) - set(REQUIRED_UNLESS_STAGED))


@pytest.mark.parametrize("flag", REQUIRED)
def test_no_identifier_has_a_default(env, files, accept, flag, capsys):
    without = base(files, **{flag[2:].replace("-", "_"): None})
    if flag in REQUIRED_UNLESS_STAGED:
        for mode in (["--round"], ["--round", *EXECUTE]):
            code, _, err = accept(*mode, base=without, deps=False)
            assert code == cli.EXIT_REFUSED and "identifiers.given" in err and flag in err
    else:
        with pytest.raises(SystemExit) as stopped:
            accept("--round", base=without, deps=False)
        assert stopped.value.code == 2 and flag in capsys.readouterr().err
    assert nothing_was_called(env, files)


def test_no_identifier_default_appears_in_the_parser():
    """环境标识和各项的名字、地址没有默认值；有默认值的只有等待时间和两个产品常量的选项。"""
    with_default = {
        action.dest for action in cli.build_parser()._actions
        if action.default not in (None, False, "==SUPPRESS==") and action.option_strings
    }
    assert with_default == {
        "items", "teardown_after", "model_provider_kind", "agent_harness_template",
        "disable_wait_seconds", "agent_deploy_timeout_seconds", "agent_turn_timeout_seconds", "poll_seconds",
        "lockout_failures", "logout_wait_seconds", "trace_wait_seconds", "audit_wait_seconds", "agent_delete_wait_seconds",
    }


# ---- 演练 ----------------------------------------------------------------------------------


def test_without_execute_nothing_is_called_and_the_plan_is_printed(env, files, accept):
    code, out, err = accept("--round", deps=False)
    plan = json.loads(out)
    assert code == 0 and "演练" in err and nothing_was_called(env, files)
    assert plan["mode"] == "dry-run" and plan["items"] == items.ROUND and plan["exclusive_items"] == [29, 30]
    steps = plan["planned"]
    assert steps[0]["step"].startswith("identify") and steps[0]["changes"] == ["none"]
    assert [step.get("item") for step in steps[1:-1]] == items.ROUND
    assert steps[-1]["step"] == "teardown (when every item passed)"
    assert all(step["calls"] and step["changes"] for step in steps)
    assert all(check["ok"] for check in plan["checks"])


def test_the_plan_names_what_each_item_changes(env, files, accept):
    _, out, _ = accept("--items", "24,29,30", "--run-id", "r7", deps=False)
    plan = {step.get("item"): step for step in json.loads(out)["planned"]}
    assert "lpcoa-acc-r7@example.com" in " ".join(plan[24]["changes"]) and "DISABLED" in " ".join(plan[24]["changes"])
    assert all(plan[n]["changes"][0].startswith("EXCLUSIVE") for n in (29, 30))
    assert any("disable-user" in call for call in plan[24]["calls"])
    assert "teardown" not in " ".join(step["step"] for step in plan.values())  # 只有 --round 和 --teardown 才清理


def test_execute_is_the_only_way_to_act(env, files, accept):
    for argv in (["--round"], ["--items", "21"], ["--teardown", "--run-id", "r1"], ["--round", "--ambient-credentials"]):
        code, _, _ = accept(*argv, deps=False)
        assert code == 0 and nothing_was_called(env, files), argv


def test_a_refused_rehearsal_shows_which_rule_failed(env, files, accept):
    code, out, err = accept("--round", base=base(files, launchpad_env="default"), deps=False)
    assert code == 2 and nothing_was_called(env, files)
    failed = [check["id"] for check in json.loads(out)["checks"] if not check["ok"]]
    assert "launchpad_env.not_live" in failed and "launchpad_env.not_live" in err


# ---- 拒绝名单和形状：在创建任何客户端之前 --------------------------------------------------

RUNTIME = wiring_fakes.RUNTIME_ARN
REFUSED = [
    ({"launchpad_env": "default"}, "launchpad_env.not_live"),
    ({"launchpad_env": ""}, "launchpad_env.not_live"),
    ({"gateway_name": "launchpad-gw"}, "gateway_name.not_live"),
    ({"gateway_name": "launchpad-gw-p9"}, "gateway_name.env_suffix"),
    ({"coa_prefix": "coa", "coa_env": "dev", "runtime_arn": RUNTIME.replace("coa3_v3", "coa_dev")}, "coa_prefix.not_live"),
    ({"runtime_arn": RUNTIME.replace("coa3_v3", "coa_dev")}, "runtime_name.not_live"),
    ({"runtime_arn": RUNTIME.replace("coa3_v3", "coa4_v2")}, "runtime_name.matches_identifiers"),
    ({"region": "us-east-1"}, "region.shape"),
    ({"runtime_arn": RUNTIME.replace("aws-cn", "aws")}, "runtime_arn.partition"),
    ({"principal": "not-a-uuid"}, "principal.shape"),
    ({"console_password_parameter": "launchpad-console-password"}, "console_password_parameter.env_suffix"),
    ({"console_password_parameter": "launchpad-console-password-p9"}, "console_password_parameter.env_suffix"),
    ({"console_password_parameter": "/launchpad/console-password-v3"}, "console_password_parameter.env_suffix"),
    ({"console_url": "http://console.example.internal:8443"}, "console_url.shape"),
    ({"console_url": fakes.CONSOLE + "/v2/agents"}, "console_url.shape"),
    ({"console_url": fakes.ENTRY}, "console_url.not_the_entry"),
    ({"issuer": fakes.ENTRY}, "issuer.shape"),
    ({"issuer": fakes.ENTRY + "/idp/realms/master/protocol"}, "issuer.shape"),
    ({"issuer": fakes.ISSUER.replace("https", "http")}, "issuer.shape"),
    ({"console_user": " "}, "console_user.is_the_builtin_administrator"),
    ({"console_user": "admin"}, "console_user.is_the_builtin_administrator"),
    ({"console_user": "Local-Admin"}, "console_user.is_the_builtin_administrator"),
    ({"console_workspace": "a b"}, "console_workspace.shape"),
    ({"unpinned_namespace_id": wiring_fakes.NAMESPACE}, "unpinned_namespace_id.shape"),
    ({"model_provider_name": "LiteLLM"}, "model_provider_name.shape"),
    ({"model_base_url": "http://models.example.internal/v1"}, "model_base_url.shape"),
    ({"ca_file": "/nonexistent/ca.pem"}, "ca_file.exists"),
    ({"ca_file": str(REPO / "README.md")}, "ca_file.outside_checkouts"),
    ({"evidence_dir": str(REPO / "integration" / "evidence")}, "evidence_dir.outside_checkouts"),
    ({"fixture": str(REPO / "integration" / "examples" / "granted-fixture.example.json")}, "fixture.outside_checkouts"),
]


def test_the_words_of_the_tool_name_no_internal_list_and_no_other_environment(env, files, accept):
    text = cli.build_parser().format_help()
    assert "最终用户身份那一步还没做：27 项只跑前一半" in " ".join(text.split())
    assert not [word for word in ("操作清单", "新环境", "现有环境") if word in text]
    code, out, _ = accept("--round", base=base(files, console_password_parameter="launchpad-console-password"), deps=False)
    [refused] = [check for check in json.loads(out)["checks"] if check["id"] == "console_password_parameter.env_suffix"]
    assert code == 2 and refused["expected"] == "不带斜杠的 SSM 参数名，以 -v3 结尾（不带环境后缀的是默认部署的）"


@pytest.mark.parametrize("changed, rule", REFUSED, ids=[rule + ":" + "/".join(changed) for changed, rule in REFUSED])
def test_a_frozen_or_malformed_identifier_is_refused_before_any_client_exists(env, files, accept, changed, rule):
    code, _, err = accept("--round", *EXECUTE, base=base(files, **changed), deps=False)
    assert code == 2 and rule in err, err
    assert nothing_was_called(env, files)


def test_a_console_address_recorded_as_frozen_on_this_machine_is_refused(env, files, accept):
    frozen = {**fakes.ADMIN_ENVIRON, cli.FROZEN_HOSTS_VARIABLE: f"198.51.100.7, {CONSOLE_HOST}"}
    code, _, err = accept("--round", *EXECUTE, environ=frozen, deps=False)
    assert code == 2 and "console_url.not_frozen" in err and nothing_was_called(env, files)


def test_an_address_whose_hash_is_in_the_frozen_list_is_refused(env, files, accept, monkeypatch):
    digest = hashlib.sha256(ENTRY_HOST.encode()).hexdigest()
    listed = type(cli.FROZEN)(**{**cli.FROZEN.__dict__, "value_sha256": frozenset({digest})})
    monkeypatch.setattr(cli, "FROZEN", listed)
    code, _, err = accept("--round", *EXECUTE, deps=False)
    assert code == 2 and "issuer.not_frozen" in err and nothing_was_called(env, files)


def test_an_argument_file_inside_a_checkout_is_refused(env, files, accept, capsys):
    inside = REPO / "integration" / "acceptance.args"
    with pytest.raises(SystemExit) as stopped:
        accept("--round", base=[f"@{inside}"], deps=False)
    assert stopped.value.code == 2 and "git 检出" in capsys.readouterr().err


def test_an_argument_file_outside_every_checkout_is_read(env, files, accept, tmp_path):
    arguments = tmp_path / "acceptance.args"
    arguments.write_text("\n".join(base(files)) + "\n")
    code, out, _ = accept("--round", base=[f"@{arguments}"], deps=False)
    assert code == 0 and json.loads(out)["inputs"]["gateway_name"] == "launchpad-gw-v3"


def test_an_argument_file_may_carry_comment_lines_and_blank_lines(env, files, accept, tmp_path):
    """样例参数文件带着说明；用不到的参数，读者在行首加 # 留着。这些行都不是参数。"""
    lines = base(files)
    arguments = tmp_path / "acceptance.args"
    arguments.write_text(
        "# 这一轮的环境标识，每行一个参数\n\n" + "\n".join(lines[:4]) + "\n   # 缩进的说明也不是参数\n   \n"
        + "\n".join(lines[4:]) + "\n#--concurrent-sign-ins\n#<一堂课的人数>\n"
    )
    code, out, _ = accept("--round", base=[f"@{arguments}"], deps=False)
    assert code == 0 and json.loads(out)["inputs"]["gateway_name"] == "launchpad-gw-v3"


# ---- 跑什么 --------------------------------------------------------------------------------


@pytest.mark.parametrize("argv, said", [
    ([], "恰好给一个"),
    (["--round", "--items", "21"], "恰好给一个"),
    (["--round", "--teardown", "--run-id", "r1"], "恰好给一个"),
    (["--teardown"], "--run-id"),
    (["--summary"], "--run-id"),
    (["--items", "1,21"], "没有这样的项"),
    (["--items", "21,x"], "不是项号的列表"),
    (["--items", "21,21"], "重复"),
    (["--items", "21", "--expect", "2"], "没有这样的项"),
    (["--round", "--run-id", "Has_Upper"], "run_id.shape"),
])
def test_what_to_run_must_be_said_unambiguously(env, files, accept, argv, said):
    code, _, err = accept(*argv, *EXECUTE, deps=False)
    assert code == 2 and said in err and nothing_was_called(env, files)


def test_item_arguments_are_asked_for_only_by_the_items_that_use_them(env, files, accept):
    bare = fakes.base_args(files["ca"], files["evidence"])
    code, _, _ = accept("--items", "21,23,24,29", base=bare, deps=False)
    assert code == 0
    code, _, err = accept("--round", base=bare, deps=False)
    assert code == 2
    for flag in ("--model-provider-name", "--model-base-url", "--model-name", "--fixture", "--unpinned-namespace-id",
                 "--expect-calls-per-minute", "--expect-calls-per-day"):
        assert flag in err
    code, _, err = accept("--items", "26", base=bare, deps=False)
    assert code == 2 and "--model-name" in err and "--model-base-url" not in err and "--fixture" not in err


# ---- 接好了线、还没有数据域的环境（刚装完就是这样）------------------------------------------


def fresh(files: dict[str, str]) -> list[str]:
    """部署命令做完时的样子：网关、目标、专用 runtime 都在，一个数据域都还没有建。"""
    return base(files, namespace_id=None, unpinned_namespace_id=None, fixture=None)


def test_a_freshly_installed_environment_runs_the_items_that_read_no_data_domain(env, files, accept, monkeypatch):
    seen: list[list[str]] = []
    original = env.run_wiring
    monkeypatch.setattr(env, "run_wiring", lambda argv: (seen.append(argv), original(argv))[1])
    code, _, err = accept("--items", "25,26", "--expect", "25,26", "--run-id", "r1", *EXECUTE, base=fresh(files))
    assert code == 0, err
    assert {row["item"]: row["status"] for row in summary_of(files, "r1")["items"]} == {25: "pass", 26: "pass"}
    # 第一步照常问接线工具“这是不是那套环境”：没有数据域就不向它点名数据域，也不拿一个字面的 None 充数
    [precheck] = seen
    assert precheck[0] == "precheck" and "--namespace-id" not in precheck and "None" not in precheck


@pytest.mark.parametrize("number", sorted(items.NEED_NAMESPACE))
def test_an_item_that_reads_a_data_domain_still_asks_for_it(env, files, accept, number):
    code, _, err = accept("--items", str(number), *EXECUTE, base=base(files, namespace_id=None), deps=False)
    assert code == cli.EXIT_REFUSED and "identifiers.given" in err and "--namespace-id" in err and nothing_was_called(env, files)


@pytest.mark.parametrize("number", sorted(set(items.ROUND) - set(items.NEED_NAMESPACE)))
def test_an_item_that_reads_no_data_domain_does_not_ask_for_one(env, files, accept, number):
    code, _, err = accept("--items", str(number), base=base(files, namespace_id=None), deps=False)
    assert code == 0, err


def test_the_items_that_ask_for_a_data_domain_are_the_ones_whose_code_reads_it():
    """名单不是凭印象列的：读 ``ids.namespace_id`` 的函数属于哪几项，就是哪几项。"""
    assert set(items.NEED_NAMESPACE) == {items.COA_TOOLS, items.KILLSWITCH, items.LIMITS, items.DATA_PAGES, items.NO_GRANT}
    assert set(items.NEED_NAMESPACE) <= set(items.NEED_WIRING) | set(items.NEED_DATA_PAGES)


def test_summarising_or_tearing_down_a_round_needs_no_data_domain(env, files, accept):
    """这两件事不跑任何一项，不因为没有数据域被拒：清理的演练照常打印，汇总只说还没有 r1 这一轮的结果。"""
    code, _, err = accept("--teardown", "--run-id", "r1", base=fresh(files), deps=False)
    assert code == 0 and "identifiers.given" not in err, err
    code, _, err = accept("--summary", "--run-id", "r1", base=fresh(files), deps=False)
    assert code == cli.EXIT_REFUSED and "没有这一轮的结果目录" in err and "identifiers.given" not in err, err


# ---- 帮助 ----------------------------------------------------------------------------------


def test_the_help_counts_the_items_there_are():
    text = cli.build_parser().format_help()
    assert "十一项" not in text and "21 到 31" not in text
    assert f"{len(items.ROUND)} 项按序" in text and f"all（{len(items.TITLES)} 项，默认）" in text
    assert f"{min(items.TITLES)} 到 {max(items.TITLES)}" in text


def test_execute_needs_named_credentials(env, files, accept):
    code, _, err = accept("--items", "21", "--execute", deps=False)
    assert code == 2 and "credentials.named" in err and nothing_was_called(env, files)


def test_first_admin_login_refuses_a_password_the_realm_would_not_accept(env, files, accept):
    short = {"E2E_ADMIN_USER": "admin", "E2E_ADMIN_PASSWORD": "short"}
    code, _, err = accept("--items", "22", "--first-admin-login", *EXECUTE, environ=short, deps=False)
    assert code == 2 and "first_admin.password_to_choose" in err and nothing_was_called(env, files)


def test_a_run_id_is_made_up_when_none_is_given(env, files, accept):
    code, _, _ = accept("--items", "21", "--expect", "21", *EXECUTE)
    made = [path.name for path in pathlib.Path(files["evidence"]).iterdir()]
    assert code == 0 and len(made) == 1 and cli._RUN_ID.fullmatch(made[0])


# ---- 执行模式：先问目标是哪套环境 ----------------------------------------------------------


def _other_gateway(e: fakes.Env) -> None:
    e.console.platform_gateway = "launchpad-gw-abcdefghij"


def _other_issuer(e: fakes.Env) -> None:
    e.console.sso_configured = False


def _wrong_password(e: fakes.Env) -> None:
    e.console.admin_password = "the console of another environment"


def _no_gateway(e: fakes.Env) -> None:
    e.wiring.gateways.clear()


def _console_down(e: fakes.Env) -> None:
    e.unreachable.add(fakes.CONSOLE)


def _entry_down(e: fakes.Env) -> None:
    e.unreachable.add(fakes.ENTRY)


def _foreign_client(e: fakes.Env) -> None:
    e.idp.clients["someone-elses-web"] = {"redirects": [f"{fakes.CONSOLE}/api/auth/oidc/callback"], "origins": []}
    original = e.console.handle

    def handle(method, path, query, headers, body):
        status, response_headers, text = original(method, path, query, headers, body)
        if path == "/api/auth/oidc/login":
            response_headers = [(k, v.replace("client_id=launchpad-web", "client_id=someone-elses-web")) for k, v in response_headers]
        return status, response_headers, text

    e.console.handle = handle


def _discovery_names_another_issuer(e: fakes.Env) -> None:
    e.idp.reported_issuer = "https://elsewhere.example.internal/idp/realms/platform"


def _console_signs_in_elsewhere(e: fakes.Env) -> None:
    e.console.sso_issuer = "https://elsewhere.example.internal/idp/realms/platform"


@pytest.mark.parametrize("mismatch, said", [
    (_other_gateway, "不是同一套环境"),
    (_discovery_names_another_issuer, "不是它自己"),
    (_console_signs_in_elsewhere, "把登录交给"),
    (_other_issuer, "没有接统一登录"),
    (_wrong_password, "内置管理员登录: HTTP 401"),
    (_no_gateway, "没有认出这套环境的网关"),
    (_console_down, "问不到目标是哪套环境"),
    (_entry_down, "问不到目标是哪套环境"),
    (_foreign_client, "不是它自己的客户端和回调地址"),
])
def test_a_target_that_is_not_the_named_environment_is_refused_before_the_first_item(env, files, accept, mismatch, said):
    mismatch(env)
    code, out, err = accept("--round", "--first-admin-login", "--run-id", "r1", *EXECUTE)
    assert code == 2 and said in err, err
    assert env.changes == [] and env.wiring.changes == []
    run = pathlib.Path(files["evidence"]) / "r1"
    assert not list(run.glob("item*")) and not (run / "summary.json").exists()
    steps = json.loads((run / "steps.json").read_text())
    assert [step["status"] for step in steps] == ["failed"] and said in steps[0]["detail"]


def test_identify_reads_only(env, files, accept):
    code, _, _ = accept("--items", "21", "--expect", "21", "--run-id", "r1", *EXECUTE)
    assert code == 0 and env.changes == [] and env.wiring.changes == []
    writes = [url for method, url in env.requests if method != "GET" and not url.endswith(("/api/auth/login", "/api/auth/logout"))]
    assert writes == []
    precheck = json.loads((pathlib.Path(files["evidence"]) / "r1" / "identify" / "coa-wiring-precheck.json").read_text())
    assert precheck["mode"] == "read-only" and precheck["ok"] is True


def test_a_wiring_precheck_with_failing_checks_does_not_stop_the_console_items(env, files, accept):
    """目标还没建好不等于找错了环境：登录这些项照跑，经网关的项自己会红。"""
    env.wiring.targets.clear()
    code, _, _ = accept("--items", "21,27", "--expect", "21,27", "--run-id", "r1", *EXECUTE)
    summary = summary_of(files, "r1")
    assert code == 1 and {row["item"]: row["status"] for row in summary["items"]} == {21: "pass", 27: "fail"}


def test_the_wiring_tool_gets_the_same_identifiers_and_credentials(env, files, accept, monkeypatch):
    seen: list[list[str]] = []
    original = env.run_wiring
    monkeypatch.setattr(env, "run_wiring", lambda argv: (seen.append(argv), original(argv))[1])
    env.ready_first_admin()
    code, _, _ = accept("--items", "27,29,30", "--expect", "27,29,30", "--run-id", "r1", "--execute", "--profile", "operator", "--include-daily")
    assert code == 0
    assert [argv[0] for argv in seen] == ["precheck", "smoke-granted", "check-killswitch", "check-limits"]
    for argv in seen:
        assert argv[argv.index("--profile") + 1] == "operator" and "--ambient-credentials" not in argv
        for flag in ("--gateway-name", "--runtime-arn", "--coa-prefix", "--principal", "--namespace-id", "--output"):
            assert flag in argv
        assert ("--execute" in argv) == (argv[0] != "precheck")
        assert pathlib.Path(argv[argv.index("--output") + 1]).is_relative_to(files["evidence"])
    assert "--include-daily" in seen[-1] and seen[-1][seen[-1].index("--expect-calls-per-minute") + 1] == "300"


def test_exit_codes(env, files, accept):
    assert accept("--items", "21", "--expect", "21", *EXECUTE)[0] == cli.EXIT_OK
    env.console.logout_revokes = False
    assert accept("--items", "21", "--expect", "21", *EXECUTE)[0] == cli.EXIT_NOT_OK
    assert accept("--items", "99", *EXECUTE, deps=False)[0] == cli.EXIT_REFUSED


def test_an_unexpected_error_is_exit_3_not_a_pass(env, files, accept, monkeypatch):
    monkeypatch.setattr(items, "left_behind", lambda ctx: (_ for _ in ()).throw(RuntimeError("boom")))
    code, _, err = accept("--items", "21", "--expect", "21", *EXECUTE)
    assert code == cli.EXIT_ERROR and "boom" in err
