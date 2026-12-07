"""总验收（lpcoa-round）：三部分的顺序、与 COA 那一轮的三条约定、拒绝、汇总。

三部分各自怎么跑在这里是假的（各写一份自己格式的结果）；交给它们的参数用真正的解析器和离线规则核对。
"""

from __future__ import annotations

import io
import json
import pathlib
import sys

import acceptance_fakes  # 也把 integration/acceptance 放进 sys.path
import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "deploy" / "tests"))
import preflight_fakes  # noqa: E402

from lpcoa_acceptance import cli as launchpad_cli  # noqa: E402
from lpcoa_acceptance import evidence, items, total  # noqa: E402

REPO = pathlib.Path(__file__).resolve().parents[2]
NAMESPACE, OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "99999999-8888-4777-8666-555555555555"
ENVIRON = {"E2E_ADMIN_USER": "admin", "E2E_ADMIN_PASSWORD": "Chosen-by-the-run-0001"}
POSTS = ["p", "1", "2", "3", "4a", "4b", "5b", "5c", "5d", "5e", "5n"]


def good_values() -> dict[str, str]:
    values = preflight_fakes.good_values()
    values.update({
        "LPCOA_NAMESPACE_ID": NAMESPACE, "LPCOA_UNPINNED_NAMESPACE_ID": OTHER,
        "LPCOA_CONSOLE_WORKSPACE_ID": "default", "LPCOA_CONSOLE_ADMIN_USER": acceptance_fakes.BUILTIN_ADMIN,
    })
    return values


class Fakes:
    """假的三部分：记下每次调用，各写一份自己格式的结果。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.environs: dict[str, dict[str, str]] = {}
        self.preflight_answers: dict[str, tuple[int, dict]] = {}
        self.coa_exit, self.coa_fail, self.coa_writes = 0, set(), True
        self.launchpad_exit, self.launchpad_fail = 0, set()
        self.compare = (0, {"ok": True, "existing_changed": {}, "existing_removed": {}, "added_not_attributable_to_new_environment": {}})

    def preflight(self, argv: list[str]) -> tuple[int, dict]:
        self.calls.append(("preflight", argv))
        if "--execute" not in argv and argv[0] == "post":
            return total.run_preflight(argv)  # 演练：真的预检工具，它自己不连云
        if argv[0] == "snapshot":
            pathlib.Path(argv[argv.index("--output") + 1]).write_text("{}")
            return 0, {"sections": {}, "errors": {}}
        if argv[0] == "compare":
            return self.compare
        step = argv[1]
        return self.preflight_answers.get(step, (0, {"ok": True, "checks": [{"id": f"stacks.{step}", "ok": True, "actual": "CREATE_COMPLETE"}],
                                                      "manual": ["a person reads this"], "skipped": []}))

    def _write(self, argv: list[str], numbers: list[int], titles: dict[int, str], failing: set[int], summarize) -> None:
        directory = pathlib.Path(argv[argv.index("--evidence-dir") + 1]) / argv[argv.index("--run-id") + 1]
        run = evidence.Run(directory.name, directory, "https://203.0.113.20:8443")
        for number in numbers:
            with evidence.Item(run, number, titles[number], evidence.Masker([])) as item:
                item.check("a check", number not in failing)
        summarize(run, numbers)

    def coa(self, python: str, argv: list[str], environ) -> int:
        self.calls.append(("coa", [python, *argv]))
        self.environs["coa"] = dict(environ)
        if self.coa_writes:
            self._write(argv, total.COA_ITEMS, evidence.COA.ACCEPTANCE_ITEMS, self.coa_fail, lambda run, numbers: evidence.COA.summarize(run, numbers))
        return self.coa_exit

    def launchpad(self, argv: list[str], environ) -> int:
        self.calls.append(("launchpad", argv))
        self.environs["launchpad"] = dict(environ)
        left = {"deployment": {}, "steps": [], "left_behind": {"model provider litellm and its model": "kept on purpose: they are the environment's own"}}
        self._write(argv, items.ROUND, items.TITLES, self.launchpad_fail, lambda run, numbers: evidence.summarize(run, items.TITLES, numbers, left))
        return self.launchpad_exit

    def tools(self) -> total.Tools:
        return total.Tools(preflight=self.preflight, coa=self.coa, launchpad=self.launchpad)

    def order(self) -> list[str]:
        return [name if name != "preflight" else f"preflight {argv[0]} {argv[1] if argv[0] == 'post' else ''}".strip() for name, argv in self.calls]

    def argv(self, part: str) -> list[str]:
        return next(argv for name, argv in self.calls if name == part)


@pytest.fixture
def fake() -> Fakes:
    return Fakes()


@pytest.fixture
def paths(tmp_path: pathlib.Path) -> dict[str, str]:
    names = ("entry-ca.pem", "granted-fixture.json", "coa-fixtures.json", "python3", "snapshot-0-before.json", "agent-questions.json")
    for name in names:
        (tmp_path / name).write_text(json.dumps(acceptance_fakes.QUESTIONS) if name == "agent-questions.json" else "{}")
    return {name: str(tmp_path / name) for name in names} | {
        "evidence": str(tmp_path / "evidence"), "env": str(tmp_path / "v3.env")}


@pytest.fixture
def invoke(fake: Fakes, paths: dict[str, str]):
    def _invoke(*argv: str, values: dict[str, str | None] | None = None, environ: dict[str, str] | None = None, base: bool = True):
        merged = {**good_values(), **(values or {})}
        pathlib.Path(paths["env"]).write_text(preflight_fakes.render({k: v for k, v in merged.items() if v is not None}))
        given = ["--env-file", paths["env"], "--ca-file", paths["entry-ca.pem"], "--evidence-dir", paths["evidence"]]
        given += ["--wiring-fixture", paths["granted-fixture.json"], "--agent-questions", paths["agent-questions.json"],
                  "--coa-python", paths["python3"], "--coa-fixtures", paths["coa-fixtures.json"]] if base else []
        out, err = io.StringIO(), io.StringIO()
        code = total.main([*given, *argv], tools=fake.tools(), stdout=out, stderr=err, environ=ENVIRON if environ is None else environ)
        return code, out.getvalue(), err.getvalue()

    return _invoke


EXECUTE = ("--execute", "--profile", "ops")


def summary_of(paths: dict[str, str], run_id: str) -> dict:
    return json.loads((pathlib.Path(paths["evidence"]) / run_id / "summary.json").read_text())


# ---- 演练 ----------------------------------------------------------------------------------


def test_without_execute_nothing_runs_and_the_plan_names_the_three_parts_in_order(fake, paths, invoke):
    code, out, err = invoke("--run-id", "r1")
    plan = json.loads(out)
    assert code == 0 and "演练" in err and not pathlib.Path(paths["evidence"]).exists()
    assert {name for name, _ in fake.calls} == {"preflight"} and all("--execute" not in argv for _, argv in fake.calls)
    assert [stage["part"] for stage in plan["stages"]] == ["preflight", "coa", "launchpad"]
    assert [row["step"].split(":")[0] for row in plan["stages"][0]["items"]] == [f"post {step}" for step in POSTS]
    assert all(row["calls"] for row in plan["stages"][0]["items"] if row["step"] != "post p: " and row["refused"] is None)
    assert plan["stages"][1]["command"][:2] == [paths["python3"], "coa/e2e-cn/run.py"] and plan["stages"][1]["command"][-1] == "--execute"
    assert plan["stages"][2]["items"] == items.ROUND and plan["stages"][2]["items"][-1] == items.BUILTIN_ADMIN
    assert [step.get("item") for step in plan["stages"][2]["planned"][1:-1]] == items.ROUND
    assert "last of the round" in plan["conventions"]["builtin_administrator_sign_out"]


# ---- 执行：顺序和汇总 ----------------------------------------------------------------------


def test_the_three_parts_run_in_the_order_of_step_six_and_one_summary_covers_them(fake, paths, invoke):
    code, out, err = invoke(*EXECUTE, "--run-id", "r1")
    assert code == 0, (out, err)
    assert fake.order() == [*(f"preflight post {step}" for step in POSTS), "coa", "launchpad"]
    summary = summary_of(paths, "r1")
    assert summary["ok"] is True and summary["not_run"] == []
    assert summary["expected_items"] == [*range(71, 82), *range(1, 13), *sorted(items.TITLES)]
    assert [row["part"] for row in summary["items"]] == ["preflight"] * 11 + ["coa"] * 12 + ["launchpad"] * 23
    assert summary["parts"] == {"preflight": {"ok": True, "summary": None}, "coa": {"ok": True, "summary": "coa/r1/summary.json"},
                                "launchpad": {"ok": True, "summary": "launchpad/r1/summary.json"}}
    run = pathlib.Path(paths["evidence"]) / "r1"
    for row in summary["items"]:  # 每一行的证据路径相对总目录，指得到东西
        assert (run / row["evidence"]).is_dir(), row["evidence"]
    assert [step["step"].split(":")[0] for step in summary["steps"]] == ["preflight", "coa", "launchpad"]
    assert summary["left_behind"] == {"launchpad: model provider litellm and its model": "kept on purpose: they are the environment's own"}
    assert "ALL EXPECTED ITEMS PASS" in out


def test_the_order_of_the_parts_is_fixed_whatever_order_they_are_named_in(fake, paths, invoke):
    code, _, _ = invoke(*EXECUTE, "--run-id", "r1", "--parts", "launchpad,coa,preflight")
    assert code == 0 and fake.order()[-2:] == ["coa", "launchpad"] and fake.order()[0] == "preflight post p"
    code, out, _ = invoke("--parts", "launchpad,coa,preflight")
    plan = json.loads(out)
    assert plan["parts"] == ["preflight", "coa", "launchpad"] == [stage["part"] for stage in plan["stages"]]


def test_the_summary_has_the_keys_of_each_parts_own_summary(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    run = pathlib.Path(paths["evidence"]) / "r1"
    whole = summary_of(paths, "r1")
    for part in ("coa", "launchpad"):
        own = json.loads((run / part / "r1" / "summary.json").read_text())
        assert set(own) - {"deployment", "steps"} <= set(whole)
        assert set(own["items"][0]) <= set(next(row for row in whole["items"] if row["part"] == part))


def test_every_part_gets_the_same_run_id_and_its_own_directory(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    run = pathlib.Path(paths["evidence"]).resolve() / "r1"
    for part in ("coa", "launchpad"):
        argv = fake.argv(part)
        assert argv[argv.index("--run-id") + 1] == "r1" and argv[argv.index("--evidence-dir") + 1] == str(run / part)
        assert "--round" in argv and "--execute" in argv and argv[argv.index("--teardown-after") + 1] == "pass"
    outputs = [argv[argv.index("--output") + 1] for name, argv in fake.calls if name == "preflight"]
    assert outputs == [str(run / "preflight" / f"post-{step}.json") for step in POSTS]


# ---- 与 COA 那一轮的三条约定 ---------------------------------------------------------------


def test_first_admin_login_goes_to_the_part_that_signs_in_first_and_to_no_other(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1", "--first-admin-login")
    assert "--first-admin-login" in fake.argv("coa") and "--first-admin-login" not in fake.argv("launchpad")
    assert summary_of(paths, "r1")["steps"][1]["step"].endswith("with --first-admin-login")


def test_without_the_coa_part_the_launchpad_part_does_the_first_sign_in(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1", "--first-admin-login", "--parts", "preflight,launchpad")
    assert "--first-admin-login" in fake.argv("launchpad") and "coa" not in fake.order()


def test_neither_part_gets_it_unless_it_was_asked_for(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    assert "--first-admin-login" not in fake.argv("coa") and "--first-admin-login" not in fake.argv("launchpad")


def test_both_parts_get_the_same_administrator_credentials_from_the_environment(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    for part in ("coa", "launchpad"):
        assert {name: fake.environs[part][name] for name in ENVIRON} == ENVIRON
    everything = " ".join(" ".join(argv) for _, argv in fake.calls) + json.dumps(summary_of(paths, "r1"))
    assert ENVIRON["E2E_ADMIN_PASSWORD"] not in everything  # 口令不上命令行，不进汇总


@pytest.mark.parametrize("environ, extra, said", [
    ({}, [], "没有设置"),
    ({"E2E_ADMIN_USER": "admin"}, [], "没有设置"),
    ({"E2E_ADMIN_USER": "someone-else", "E2E_ADMIN_PASSWORD": "Chosen-by-the-run-0001"}, [], "SCL_IDP_ADMIN_USERNAME"),
    ({"E2E_ADMIN_USER": "admin", "E2E_ADMIN_PASSWORD": "short"}, ["--first-admin-login"], "至少 12 个字符"),
])
def test_the_shared_credentials_are_checked_before_anything_runs(fake, paths, invoke, environ, extra, said):
    code, _, err = invoke(*EXECUTE, *extra, environ=environ)
    assert code == 2 and said in err and fake.calls == []


# ---- 环境正有人在用：三个开关原样交给 Launchpad 那一部分，测试管理员两部分都用 ----

TEST_ENVIRON = {"E2E_ADMIN_USER": "e2e-r1-adm", "E2E_ADMIN_PASSWORD": "Chosen-for-the-test-0001"}
IN_USE = ("--test-administrator", "the owner uses the first administrator himself", "--test-administrator-email", "e2e-r1-adm@example.com",
          "--keep-builtin-admin-sessions", "the owner is signed in as the built-in administrator",
          "--without-exclusive-items", "another verification is calling COA right now")


def _value_after(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def test_on_an_environment_in_use_both_parts_sign_in_as_the_test_administrator(fake, paths, invoke):
    code, _, err = invoke(*EXECUTE, "--run-id", "r1", *IN_USE, environ=TEST_ENVIRON)
    assert code in (0, 1), err
    for part in ("coa", "launchpad"):
        assert {name: fake.environs[part][name] for name in TEST_ENVIRON} == TEST_ENVIRON
        assert _value_after(fake.argv(part), "--first-admin-email") == "e2e-r1-adm@example.com"
        assert "--first-admin-login" not in fake.argv(part)
    launchpad, coa = fake.argv("launchpad"), fake.argv("coa")
    for flag in ("--test-administrator", "--keep-builtin-admin-sessions", "--without-exclusive-items"):
        assert _value_after(launchpad, flag) == _value_after(list(IN_USE), flag) and flag not in coa  # COA 的驱动没有这三个开关
    args = launchpad_cli.build_parser().parse_args(launchpad)  # 交给 Launchpad 驱动的参数它都认，也过它自己的规则
    assert [check.id for check in launchpad_cli.acceptance_checks(args, launchpad_cli.identifiers_from(args), launchpad_cli.chosen_items(args), TEST_ENVIRON) if not check.ok] == []


def test_without_these_options_nothing_of_them_reaches_either_part(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    for part in ("coa", "launchpad"):
        assert not {"--test-administrator", "--keep-builtin-admin-sessions", "--without-exclusive-items", "--test-administrator-email"} & set(fake.argv(part))


@pytest.mark.parametrize("environ, extra, said", [
    (ENVIRON, IN_USE, "却是第一个管理员"),  # 说了不以它登录，环境变量里却是它
    (TEST_ENVIRON, IN_USE[:2], "--test-administrator-email"),
    (TEST_ENVIRON, (*IN_USE, "--first-admin-login"), "不能同时给"),
    (TEST_ENVIRON, ("--test-administrator", "short", "--test-administrator-email", "e2e-r1-adm@example.com"), "至少 10 个字符"),
    (TEST_ENVIRON, ("--keep-builtin-admin-sessions", "short"), "至少 10 个字符"),
    (TEST_ENVIRON, ("--without-exclusive-items", ""), "至少 10 个字符"),
    (ENVIRON, ("--test-administrator-email", "e2e-r1-adm@example.com"), "只在给了 --test-administrator 时"),
    (TEST_ENVIRON, (), "SCL_IDP_ADMIN_USERNAME"),  # 没说是测试管理员：照不带这几个开关时的规则
])
def test_the_options_for_an_environment_in_use_are_checked_before_anything_runs(fake, paths, invoke, environ, extra, said):
    code, _, err = invoke(*EXECUTE, *extra, environ=environ)
    assert code == 2 and said in err and fake.calls == []


def test_the_rehearsal_names_who_signs_in_and_that_nobody_is_signed_out(fake, paths, invoke):
    code, out, _ = invoke("--run-id", "r1", *IN_USE, environ=TEST_ENVIRON)
    conventions = json.loads(out[out.index("{"):])["conventions"]
    assert code == 0 and "a test administrator of this round" in conventions["administrator_credentials"]
    assert "does not sign the built-in administrator out" in conventions["builtin_administrator_sign_out"]


def test_the_builtin_administrator_item_is_the_last_thing_of_the_whole_run(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    assert fake.order()[-2:] == ["coa", "launchpad"]  # COA 的一轮在它之前已经跑完
    argv = fake.argv("launchpad")
    assert "--round" in argv and "--items" not in argv and items.ROUND[-1] == items.BUILTIN_ADMIN  # 这一轮自己的顺序里它在最后


# ---- 交给各部分的参数是它们认的 ------------------------------------------------------------


def test_the_launchpad_arguments_parse_and_pass_the_drivers_own_rules(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1", "--include-daily", "--keep-agent", "--backup-exempt", "coa3-v3-mcp-service-calls",
           values={"SCL_IDP_ADMIN_EMAIL": "first.admin@example.com"})
    argv = fake.argv("launchpad")
    args = launchpad_cli.build_parser().parse_args(argv)
    failed = [check.id for check in launchpad_cli.acceptance_checks(args, launchpad_cli.identifiers_from(args), items.ROUND, ENVIRON) if not check.ok]
    assert failed == [] and args.round and args.execute and args.profile == "ops" and args.include_daily and args.keep_agent
    values = good_values()
    assert (args.console_url, args.issuer) == (values["SCL_LAUNCHPAD_ORIGIN"], values["LPCOA_ENTRY_ORIGIN"] + "/idp/realms/platform")
    assert (args.coa_prefix, args.coa_env, args.launchpad_env, args.gateway_name) == ("coa3", "v3", "v3", "launchpad-gw-v3")
    assert (args.model_provider_name, args.model_base_url, args.model_name) == ("litellm", "https://llm.example.com/v1", "glm-test")
    assert (args.expect_calls_per_minute, args.expect_calls_per_day, args.first_admin_email) == (300, 50000, "first.admin@example.com")
    assert args.console_password_parameter == values["LPCOA_CONSOLE_PASSWORD_PARAMETER"] and args.fixture == paths["granted-fixture.json"]
    assert args.backup_exempt == ["coa3-v3-mcp-service-calls"]
    assert (args.concurrent_sign_ins, args.launchpad_stack_name) == (5, "launchpad-cn-ec2-v3")
    assert args.agent_questions == paths["agent-questions.json"]


def test_the_realm_is_the_one_the_identity_provider_is_built_with():
    assert f'REALM = "{total.REALM}"' in (REPO / "coa" / "idp" / "init" / "idp_init.py").read_text(encoding="utf-8")


def test_the_coa_arguments_are_the_ones_its_driver_takes(fake, paths, invoke):
    """接口以这个仓库里 COA 的验收驱动（``coa/e2e-cn/run.py``）为准，直接拿它核对。"""
    invoke(*EXECUTE, "--run-id", "r1", "--first-admin-login", "--coa-diff-log", "/tmp/diff.log", "--coa-expect-stacks", "16",
           "--coa-regression-repo", "/tmp/coa", "--coa-gate", "heavy-run", "--coa-expected-change", "^coa3-v3-authnz$")
    python, *argv = fake.argv("coa")
    assert python == paths["python3"]
    values = good_values()
    pairs = {flag: argv[index + 1] for index, flag in enumerate(argv[:-1]) if flag.startswith("--")}
    assert pairs["--prefix"] == "coa3" and pairs["--env"] == "v3" and pairs["--region"] == "cn-northwest-1" and pairs["--profile"] == "ops"
    assert (pairs["--base-url"], pairs["--console-url"]) == (values["LPCOA_ENTRY_ORIGIN"], values["SCL_LAUNCHPAD_ORIGIN"])
    assert pairs["--console-password-parameter"] == values["LPCOA_CONSOLE_PASSWORD_PARAMETER"] and pairs["--launchpad-env"] == "v3"
    assert "--expected-change" in argv and "--expect-stacks" in argv and "--ambient-credentials" not in argv
    assert total.coa_flags_unknown(argv) == []


def test_a_checkout_whose_coa_driver_lacks_an_argument_is_refused_with_its_name(fake, paths, invoke, monkeypatch, tmp_path):
    old = tmp_path / "old" / "run.py"
    (old.parent / "lib").mkdir(parents=True)
    old.write_text('ap.add_argument("--base-url")\nap.add_argument("--round")')
    (old.parent / "lib" / "cmd.py").write_text('add_argument("--prefix")')
    monkeypatch.setattr(total, "COA_DRIVER", old)
    code, _, err = invoke(*EXECUTE)
    assert code == 2 and "--console-url" in err and "还不认识" in err and fake.calls == []
    code, _, _ = invoke(*EXECUTE, "--parts", "preflight,launchpad", "--run-id", "r1")  # 不跑 COA 就不受它影响
    assert code == 0


def test_the_preflight_arguments_are_the_ones_the_real_tool_takes(paths, invoke):
    code, out, _ = invoke("--parts", "preflight")  # 演练里跑的是真的预检工具（它自己的演练模式）
    rows = json.loads(out)["stages"][0]["items"]
    assert code == 0 and [row["item"] for row in rows] == list(range(71, 82))
    assert all(row["refused"] is None for row in rows) and sum(len(row["calls"] or []) for row in rows) > 20


# ---- 拒绝：在任何一部分开始之前 ------------------------------------------------------------


@pytest.mark.parametrize("values, said", [
    ({"SCL_PREFIX": "coa"}, "coa"),
    ({"LPCOA_LAUNCHPAD_ENV": "default"}, "default"),
    ({"LPCOA_GATEWAY_NAME": "launchpad-gw"}, "launchpad-gw"),
    ({"LPCOA_REGION": "us-east-1"}, "LPCOA_REGION"),
    ({"LPCOA_MODEL_NAME": None}, "LPCOA_MODEL_NAME"),
    ({"LPCOA_MODEL_BASE_URL": "<LPCOA_MODEL_BASE_URL>"}, "LPCOA_MODEL_BASE_URL"),
    ({"LPCOA_CONSOLE_ADMIN_USER": None}, "LPCOA_CONSOLE_ADMIN_USER"),
    # 内置管理员只有一个名字；身份源的第一个管理员不能也叫这个名字
    ({"LPCOA_CONSOLE_ADMIN_USER": ENVIRON["E2E_ADMIN_USER"]}, f"LPCOA_CONSOLE_ADMIN_USER 是 admin：控制台内置管理员只有一个名字 {acceptance_fakes.BUILTIN_ADMIN}"),
    ({"SCL_IDP_ADMIN_USERNAME": acceptance_fakes.BUILTIN_ADMIN}, f"SCL_IDP_ADMIN_USERNAME 不能是 {acceptance_fakes.BUILTIN_ADMIN}"),
    ({"LPCOA_SERVICE_RUNTIME_ARN": None}, "LPCOA_SERVICE_RUNTIME_ARN"),
    ({"LPCOA_TYPO": "x"}, "LPCOA_TYPO"),
    ({"LPCOA_MODEL_PROVIDER_NAME": "LiteLLM"}, "model_provider_name.shape"),
    ({"LPCOA_CONSOLE_PASSWORD_PARAMETER": "lpcoa-console-password"}, "LPCOA_CONSOLE_PASSWORD_PARAMETER"),
    ({"LPCOA_NAMESPACE_ID": "ns-demo", "SCL_MCP_SERVICE_IDENTITIES": None}, "namespace_id.shape"),
])
def test_a_variable_file_that_is_frozen_incomplete_or_inconsistent_is_refused(fake, paths, invoke, values, said):
    for mode in ([], list(EXECUTE)):
        code, _, err = invoke(*mode, values=values)
        assert code == 2 and said in err, err
        assert fake.calls == [] and not pathlib.Path(paths["evidence"]).exists()


@pytest.mark.parametrize("argv, said", [
    (["--parts", "coa,browser"], "--parts"),
    (["--parts", ""], "--parts"),
    (["--summary"], "--run-id"),
    (["--run-id", "Has_Upper"], "--run-id"),
    (["--execute"], "--profile"),
    (["--execute", "--ambient-credentials"], "只认 --profile"),
    (["--snapshot-before", "/nonexistent/snapshot.json"], "不存在"),
    (["--evidence-dir", str(REPO / "integration" / "evidence")], "git 检出"),
    (["--coa-fixtures", str(REPO / "README.md")], "git 检出"),
])
def test_what_to_run_must_be_complete_and_outside_the_checkout(fake, paths, invoke, argv, said):
    code, _, err = invoke(*argv)
    assert code == 2 and said in err and fake.calls == []


def test_each_part_asks_only_for_what_it_needs(fake, paths, invoke):
    code, _, err = invoke(base=False)
    assert code == 2 and "--wiring-fixture" in err and "--coa-python" in err
    code, _, _ = invoke("--parts", "preflight", *EXECUTE, "--run-id", "r1", base=False, environ={})  # 只跑预检：不要夹具、解释器、口令
    assert code == 0 and summary_of(paths, "r1")["expected_items"] == list(range(71, 82))
    code, _, _ = invoke("--parts", "launchpad", "--execute", "--ambient-credentials", "--run-id", "r2")
    assert code == 0 and "--ambient-credentials" in fake.argv("launchpad")


# ---- 一部分拒绝或没过 ----------------------------------------------------------------------


def test_a_part_that_refuses_stops_the_whole_run(fake, paths, invoke):
    fake.preflight_answers["4a"] = (2, {"ok": False, "refused": ["凭证所属的账号不是变量文件里那些 ARN 的账号"]})
    code, out, err = invoke(*EXECUTE, "--run-id", "r1")
    assert code == 2 and "凭证所属的账号" in err
    assert fake.order() == [f"preflight post {step}" for step in ("p", "1", "2", "3", "4a")]  # 后面的都没有跑
    summary = summary_of(paths, "r1")
    assert summary["ok"] is False and set(summary["not_run"]) >= set(total.COA_ITEMS) | set(items.TITLES)
    assert summary["steps"][0]["status"] == "failed"


def test_a_refusal_of_the_coa_part_keeps_the_launchpad_part_from_running(fake, paths, invoke):
    fake.coa_exit, fake.coa_writes = 2, False
    code, _, err = invoke(*EXECUTE, "--run-id", "r1")
    assert code == 2 and "coa 这一部分拒绝运行" in err and "launchpad" not in fake.order()
    assert summary_of(paths, "r1")["parts"]["coa"] == {"ok": False, "summary": None}


def test_a_part_with_failing_checks_does_not_stop_the_others(fake, paths, invoke):
    fake.preflight_answers["5c"] = (1, {"ok": False, "checks": [{"id": "runtime.status", "ok": False, "expected": "READY", "actual": "UPDATING"}]})
    fake.coa_exit, fake.coa_fail = 1, {6}
    fake.launchpad_exit, fake.launchpad_fail = 1, {28}
    code, out, _ = invoke(*EXECUTE, "--run-id", "r1")
    summary = summary_of(paths, "r1")
    assert code == 1 and fake.order()[-2:] == ["coa", "launchpad"]
    assert sorted(row["item"] for row in summary["items"] if row["status"] == "fail") == [6, 28, 78]
    assert summary["parts"] == {"preflight": {"ok": False, "summary": None}, "coa": {"ok": False, "summary": "coa/r1/summary.json"},
                                "launchpad": {"ok": False, "summary": "launchpad/r1/summary.json"}}
    assert "expected items not passing: [78, 6, 28]" in out
    result = json.loads((pathlib.Path(paths["evidence"]) / "r1" / "item78" / "result.json").read_text())
    assert [check["name"] for check in result["checks"] if check["status"] == "fail"] == ["runtime.status", "lpcoa_preflight.exit_status"]


def test_a_part_that_left_no_summary_counts_as_not_run_never_as_passed(fake, paths, invoke):
    fake.coa_exit, fake.coa_writes = 3, False
    code, _, _ = invoke(*EXECUTE, "--run-id", "r1")
    summary = summary_of(paths, "r1")
    assert code == 1 and summary["not_run"] == total.COA_ITEMS and "launchpad" in fake.order()
    assert "left no summary.json" in next(row for row in summary["items"] if row["part"] == "coa")["reason"]


def test_a_preflight_step_with_nothing_judged_is_not_a_pass(fake, paths, invoke):
    fake.preflight_answers["2"] = (0, {"ok": None, "checks": []})
    code, _, _ = invoke(*EXECUTE, "--run-id", "r1", "--parts", "preflight")
    assert code == 1 and next(row for row in summary_of(paths, "r1")["items"] if row["item"] == 73)["status"] == "fail"


# ---- 快照比对、重新汇总 --------------------------------------------------------------------


def test_with_a_snapshot_from_before_the_existing_environments_are_compared_last(fake, paths, invoke):
    code, _, _ = invoke(*EXECUTE, "--run-id", "r1", "--snapshot-before", paths["snapshot-0-before.json"])
    assert code == 0 and fake.order()[-3:] == ["launchpad", "preflight snapshot", "preflight compare"]
    compare = fake.calls[-1][1]
    assert compare[compare.index("--before") + 1] == paths["snapshot-0-before.json"]
    summary = summary_of(paths, "r1")
    assert summary["items"][-1]["item"] == total.SNAPSHOT_ITEM and summary["parts"]["snapshot"] == {"ok": True, "summary": None}
    steps = json.loads((pathlib.Path(paths["evidence"]) / "r1" / "steps.json").read_text())
    assert steps[-1]["step"] == "snapshot: the account against the snapshot taken before"


def test_a_difference_in_the_existing_environments_fails_the_run(fake, paths, invoke):
    fake.compare = (1, {"ok": False, "existing_changed": {"stacks": ["launchpad-base"]}, "existing_removed": {}, "added_not_attributable_to_new_environment": {}})
    code, _, _ = invoke(*EXECUTE, "--run-id", "r1", "--snapshot-before", paths["snapshot-0-before.json"])
    row = summary_of(paths, "r1")["items"][-1]
    assert code == 1 and row["status"] == "fail" and row["reason"] == "existing_environments.unchanged"


def test_summary_alone_recomposes_from_the_disk_and_runs_nothing(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    before = len(fake.calls)
    (pathlib.Path(paths["evidence"]) / "r1" / "summary.json").unlink()
    code, out, _ = invoke("--summary", "--run-id", "r1")
    assert code == 0 and len(fake.calls) == before and summary_of(paths, "r1")["ok"] is True
    code, _, err = invoke("--summary", "--run-id", "never-ran")
    assert code == 2 and "没有这一轮的结果目录" in err


def test_item_numbers_of_the_parts_do_not_collide():
    posts = [number for number, _, _ in total.post_steps()]
    assert posts == list(range(71, 82)) and [step for _, step, _ in total.post_steps()] == POSTS
    assert not set(posts) & set(total.COA_ITEMS) and not set(posts) & set(items.TITLES) and total.SNAPSHOT_ITEM not in posts
    assert total.COA_ITEMS == sorted(evidence.COA.ACCEPTANCE_ITEMS)


def test_the_launcher_is_there_and_names_the_module():
    launcher = REPO / "integration" / "acceptance" / "lpcoa-round"
    assert launcher.is_file() and "lpcoa_acceptance.total import main" in launcher.read_text(encoding="utf-8")


# ---- 控制台读模型网关密钥的参数：变量文件里有才交给验收 -------------------------------------


def test_the_named_model_key_parameter_is_handed_on_only_when_the_variable_file_has_it(fake, paths, invoke):
    invoke(*EXECUTE, "--run-id", "r1")
    plain = fake.argv("launchpad")
    assert "--model-key-parameter" not in plain
    fake.calls.clear()
    invoke(*EXECUTE, "--run-id", "r1", values={"LPCOA_MODEL_KEY_PARAMETER": "launchpad-litellm-api-key"})
    named = fake.argv("launchpad")
    at = named.index("--model-key-parameter")
    assert named[at + 1] == "launchpad-litellm-api-key"
    # 别的参数一个不多、一个不少
    assert named[:at] + named[at + 2:] == plain
    assert launchpad_cli.build_parser().parse_args(named).model_key_parameter == "launchpad-litellm-api-key"
