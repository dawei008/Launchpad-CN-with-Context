"""部署输入存在参数库里：导入、比对、导出、改一项、去掉一项；构建主机上读。"""

from __future__ import annotations

import pathlib
import subprocess
import sys
from typing import Any

import deploy_fakes
import preflight_fakes as fakes
import pytest
from lpcoa_deploy import hostenv, store
from lpcoa_preflight import envfile, guard

LOCATION = ("--coa-prefix", "coa3", "--env", "v3")
INPUTS = "/coa3/v3/deploy/inputs"


def _file(tmp_path: pathlib.Path, values: dict[str, str], name: str = "v3.env") -> pathlib.Path:
    path = tmp_path / name
    path.write_text(fakes.render(values), encoding="utf-8")
    return path


def _deployed(release: Any) -> dict[str, str]:
    """已部署环境手里的那份变量文件：标签是现在部署着的，不是这份检出的版本。"""
    return {**fakes.good_values(), "LPCOA_RELEASE_TAG": release.previous_tag, "SCL_EXPECT_COMMIT": release.previous_commit}


# ---- 导入 -------------------------------------------------------------------------------


def test_import_is_a_comparison_until_execute_is_given(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    values = _deployed(release)
    code, out, _ = deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, values))
    assert code == 0 and f"只在变量文件里 {len(values)} 项" in out and "什么都没改" in out
    assert account.parameters == {}
    assert not [call for call in account.calls if "PutParameter" in call]


def test_import_writes_every_filled_variable_and_reads_it_back(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    values = _deployed(release)
    code, out, _ = deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, values), "--execute")
    assert code == 0, out
    assert account.inputs() == values
    assert f"变量文件里的 {len(values)} 项都与参数库相同" in out
    # 每个变量一个明文的 String 参数，都在这个环境自己的路径下
    assert all(name.startswith(INPUTS + "/") and row["Type"] == "String" for name, row in account.parameters.items())
    # 再导一遍：一项都不写
    before = len(account.calls)
    code, out, _ = deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, values), "--execute")
    assert code == 0 and "写了 0 项" in out
    assert not [call for call in account.calls[before:] if "PutParameter" in call]
    # 比对：相同是 0，不同是 1
    assert deploy("inputs", "diff", *LOCATION, "--env-file", _file(tmp_path, values))[0] == 0
    changed = {**values, "LPCOA_CLASS_SIZE": "31"}
    code, out, _ = deploy("inputs", "diff", *LOCATION, "--env-file", _file(tmp_path, changed))
    assert code == 1 and "不一样 1 项：LPCOA_CLASS_SIZE" in out
    assert "参数库：" not in out and "文件：" not in out  # 不加 --values 不打值
    code, out, _ = deploy("inputs", "diff", *LOCATION, "--env-file", _file(tmp_path, changed), "--values")
    assert "文件：  31" in out


def test_placeholders_are_not_imported_and_what_only_the_store_has_is_left_alone(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    values = {**_deployed(release), "LPCOA_CONSOLE_WORKSPACE_ID": "ws-0123456789"}
    account.seed_inputs(values)
    partial = {**values, "LPCOA_CONSOLE_WORKSPACE_ID": "<LPCOA_CONSOLE_WORKSPACE_ID>"}
    code, out, _ = deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, partial), "--execute")
    assert code == 0, out
    assert "只在参数库里 1 项：LPCOA_CONSOLE_WORKSPACE_ID" in out and "没有动" in out
    assert account.inputs() == values
    assert not [call for call in account.calls if "DeleteParameter" in call]


@pytest.mark.parametrize(
    ("change", "said"),
    [
        ({"SCL_PREFIX": "coa"}, "冻结"),
        ({"LPCOA_COA_ENV": "v4", "LPCOA_INTEGRATION_PREFIX": "lpcoa-v4-"}, "不是同一个环境"),
        ({"LPCOA_RELEASE_TAG": "latest"}, "现在部署着的发布标签"),
        ({"LPCOA_GATEWAY_NAME": "launchpad-gw"}, "LPCOA_GATEWAY_NAME"),
        ({"NOT_A_VARIABLE": "x"}, "清单之外的名字"),
    ],
)
def test_import_refuses_what_the_preflight_would_refuse(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path, change: dict, said: str) -> None:
    code, _, err = deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, {**_deployed(release), **change}), "--execute")
    assert code == 2 and said in err
    assert account.parameters == {}


def test_a_service_identity_configuration_that_names_namespaces_is_not_imported_with_them(
    deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path
) -> None:
    """还带 namespaces 的服务身份配置：namespaces 不是部署配置，导入之前要去掉，参数库里从不存它。"""
    import json  # noqa: PLC0415

    values = _deployed(release)
    identities = json.loads(values["SCL_MCP_SERVICE_IDENTITIES"])
    identities[0]["namespaces"] = [values["LPCOA_NAMESPACE_ID"]]
    carrying = {**values, "SCL_MCP_SERVICE_IDENTITIES": json.dumps(identities, separators=(",", ":"))}
    code, _, err = deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, carrying), "--execute")
    assert code == 2 and "namespaces" in err and "把这一项去掉" in err
    assert account.parameters == {}
    # 去掉那一项之后的同一份文件可以导入；开放的数据域照旧在 LPCOA_NAMESPACE_ID 里
    assert deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, values), "--execute")[0] == 0
    assert account.inputs()["LPCOA_NAMESPACE_ID"] == values["LPCOA_NAMESPACE_ID"]
    assert "namespaces" not in account.inputs()["SCL_MCP_SERVICE_IDENTITIES"]


def test_a_frozen_environment_is_refused_before_any_call(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    for prefix, env in (("coa", "dev"), ("coa", "v3"), ("coa-dev", "x")):
        code, _, err = deploy("inputs", "show", "--coa-prefix", prefix, "--env", env)
        assert code == 2 and "冻结" in err, (prefix, env)
        assert "现有环境" not in err, (prefix, env)
    assert account.calls == []
    with pytest.raises(guard.Refused) as refused:
        store.require_location("coa", "dev", "cn-northwest-1")
    assert "/coa/dev/deploy/inputs 在冻结的前缀的路径下" in refused.value.problems


def test_the_deployed_tag_need_not_be_this_checkouts_version_at_import(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    """已部署环境的过渡：手里是新版的检出，变量文件里记的是现在部署着的旧标签——导入要收。"""
    assert guard.checkout_version() == deploy_fakes.TARGET_VERSION
    values = _deployed(release)
    assert values["LPCOA_RELEASE_TAG"] == f"v{deploy_fakes.PREVIOUS_VERSION}"
    assert deploy("inputs", "import", *LOCATION, "--env-file", _file(tmp_path, values), "--execute")[0] == 0


# ---- 导出、看、改、去掉 ------------------------------------------------------------------


def test_export_is_a_private_file_that_reads_back_as_the_store(deploy: Any, account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    values = _deployed(release)
    account.seed_inputs(values)
    target = tmp_path / "export.env"
    code, out, _ = deploy("inputs", "export", *LOCATION, "--output", target)
    assert code == 0 and "sha256" in out
    assert envfile.load(target) == values
    assert target.stat().st_mode & 0o777 == 0o600
    assert "参数库为准" in target.read_text(encoding="utf-8")
    # 不覆盖已有的文件，除非明说；不写进仓库里
    code, _, err = deploy("inputs", "export", *LOCATION, "--output", target)
    assert code == 2 and "已经存在" in err
    assert deploy("inputs", "export", *LOCATION, "--output", target, "--overwrite")[0] == 0
    code, _, err = deploy("inputs", "export", *LOCATION, "--output", release.repo / "x.env")
    assert code == 2 and "仓库之外" in err
    assert not [call for call in account.calls if "PutParameter" in call]


def test_show_lists_names_and_values_only_when_asked(deploy: Any, account: Any, release: Any) -> None:
    values = _deployed(release)
    account.seed_inputs(values)
    code, out, _ = deploy("inputs", "show", *LOCATION)
    assert code == 0 and "SCL_ENTRY_IP_ADDRESS" in out and values["SCL_ENTRY_IP_ADDRESS"] not in out
    code, out, _ = deploy("inputs", "show", *LOCATION, "--values")
    assert f"SCL_ENTRY_IP_ADDRESS={values['SCL_ENTRY_IP_ADDRESS']}" in out


def test_set_changes_one_input_after_the_whole_set_is_checked(deploy: Any, account: Any, release: Any) -> None:
    values = _deployed(release)
    account.seed_inputs(values)
    code, out, _ = deploy("inputs", "set", *LOCATION, "LPCOA_CLASS_SIZE=31")
    assert code == 0 and "演练" in out and account.inputs() == values
    code, out, _ = deploy("inputs", "set", *LOCATION, "LPCOA_CLASS_SIZE=31", "--execute")
    assert code == 0 and account.inputs() == {**values, "LPCOA_CLASS_SIZE": "31"}
    # 改完之后整组不自洽的不收：服务身份的 JSON 里的限额要与变量相同
    code, _, err = deploy("inputs", "set", *LOCATION, "LPCOA_CALLS_PER_MINUTE=301", "--execute")
    assert code == 2 and "LPCOA_CALLS_PER_MINUTE" in err
    for bad in ("NOT_A_VARIABLE=x", "LPCOA_CLASS_SIZE", "LPCOA_MODEL_NAME=it's"):
        assert deploy("inputs", "set", *LOCATION, bad, "--execute")[0] == 2, bad
    assert account.inputs() == {**values, "LPCOA_CLASS_SIZE": "31"}


def test_remove_deletes_only_the_named_inputs_under_this_path(deploy: Any, account: Any, release: Any) -> None:
    values = {**_deployed(release), "LPCOA_CONSOLE_WORKSPACE_ID": "ws-0123456789"}
    account.seed_inputs(values)
    account.parameters["/coa3/v3/entry/ca-certificate"] = {"Value": "pem", "Type": "String"}
    code, out, _ = deploy("inputs", "remove", *LOCATION, "LPCOA_CONSOLE_WORKSPACE_ID")
    assert code == 0 and "演练" in out and "LPCOA_CONSOLE_WORKSPACE_ID" in account.inputs()
    assert deploy("inputs", "remove", *LOCATION, "LPCOA_CONSOLE_WORKSPACE_ID", "--execute")[0] == 0
    assert "LPCOA_CONSOLE_WORKSPACE_ID" not in account.inputs()
    assert [call for call in account.calls if "DeleteParameter" in call] == [f"ssm:DeleteParameter {INPUTS}/LPCOA_CONSOLE_WORKSPACE_ID"]
    code, _, err = deploy("inputs", "remove", *LOCATION, "../entry/ca-certificate", "--execute")
    assert code == 2 and "没有" in err
    assert "/coa3/v3/entry/ca-certificate" in account.parameters


def test_a_name_the_list_no_longer_has_blocks_reading_and_can_be_removed(deploy: Any, account: Any, release: Any) -> None:
    account.seed_inputs({**_deployed(release), "SCL_IDP_REALM": "platform"})
    code, _, err = deploy("inputs", "show", *LOCATION)
    assert code == 2 and "SCL_IDP_REALM" in err and "inputs remove" in err
    assert deploy("inputs", "remove", *LOCATION, "SCL_IDP_REALM", "--execute")[0] == 0
    assert deploy("inputs", "show", *LOCATION)[0] == 0


def test_names_the_list_no_longer_has_do_not_block_each_other(deploy: Any, account: Any, release: Any) -> None:
    """一个版本去掉了不止一项变量时，去掉其中一项不被另一项挡住。"""
    values = _deployed(release)
    account.seed_inputs({**values, "SCL_IDP_REALM": "platform", "LPCOA_GIT_REPO_URL": "ssh://git.invalid/x.git"})
    code, out, _ = deploy("inputs", "remove", *LOCATION, "SCL_IDP_REALM")
    assert code == 0 and "演练" in out and "LPCOA_GIT_REPO_URL" in out and "SCL_IDP_REALM" in account.inputs()
    code, out, _ = deploy("inputs", "remove", *LOCATION, "SCL_IDP_REALM", "--execute")
    assert code == 0 and "还有清单之外的名字：LPCOA_GIT_REPO_URL" in out
    assert set(account.inputs()) == {*values, "LPCOA_GIT_REPO_URL"}
    # 还剩一个的时候整份照样读不出来；去掉它之后读得出，输出里不再提
    code, _, err = deploy("inputs", "show", *LOCATION)
    assert code == 2 and "LPCOA_GIT_REPO_URL" in err
    code, out, _ = deploy("inputs", "remove", *LOCATION, "LPCOA_GIT_REPO_URL", "--execute")
    assert code == 0 and "清单之外" not in out and account.inputs() == values
    assert deploy("inputs", "show", *LOCATION)[0] == 0


def test_removing_a_retired_name_still_checks_the_inputs_that_stay(deploy: Any, account: Any, release: Any) -> None:
    """留下的各项照常要自洽：另一个清单之外的名字不算在内，其余的不自洽照样不收。"""
    values = {**_deployed(release), "LPCOA_CALLS_PER_MINUTE": "301"}  # 与服务身份的 JSON 里的限额不同
    account.seed_inputs({**values, "SCL_IDP_REALM": "platform", "LPCOA_GIT_REPO_URL": "ssh://git.invalid/x.git"})
    code, _, err = deploy("inputs", "remove", *LOCATION, "SCL_IDP_REALM", "--execute")
    assert code == 2 and "LPCOA_CALLS_PER_MINUTE" in err
    assert set(account.inputs()) == {*values, "SCL_IDP_REALM", "LPCOA_GIT_REPO_URL"}


# ---- 密钥的值不进来 ----------------------------------------------------------------------


def test_anything_that_is_not_a_plain_string_parameter_is_refused(deploy: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    account.parameters[f"{INPUTS}/SCL_LLM_BASE_URL"]["Type"] = "SecureString"
    code, _, err = deploy("inputs", "show", *LOCATION, "--values")
    assert code == 2 and "SecureString" in err and "密钥的值不放在这里" in err


def test_reads_never_ask_for_decryption_and_writes_are_plain_strings() -> None:
    seen: list[dict] = []

    class Client:
        def get_parameters_by_path(self, **arguments: Any) -> dict:
            seen.append(arguments)
            return {"Parameters": []}

        def put_parameter(self, **arguments: Any) -> dict:
            seen.append(arguments)
            return {}

    parameters = store.Boto3Parameters(Client(), INPUTS)
    parameters.fetch()
    parameters.put("LPCOA_CLASS_SIZE", "30")
    assert seen[0] == {"Path": INPUTS, "Recursive": False, "WithDecryption": False}
    assert seen[1]["Type"] == "String" and seen[1]["Name"] == f"{INPUTS}/LPCOA_CLASS_SIZE"
    for name in ("NOT_A_VARIABLE", "../x", "a/b"):
        with pytest.raises(hostenv.InputError):
            parameters.put(name, "x")


def test_no_variable_of_the_list_is_named_like_a_secret_value() -> None:
    """清单是封闭的，进参数库的只能是清单里的名字；清单里凡是和密钥有关的，都是对象的名字或 ARN，不是值。"""
    suspicious = [v.name for v in envfile.VARIABLES if any(word in v.name for word in ("PASSWORD", "SECRET", "KEY", "TOKEN"))]
    assert sorted(suspicious) == [
        "LPCOA_CONSOLE_PASSWORD_PARAMETER", "LPCOA_MODEL_KEY_PARAMETER", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER", "SCL_LLM_API_KEY_SECRET_ARN",
    ]  # fmt: skip
    assert all(name.endswith(("_PARAMETER", "_ARN")) for name in suspicious)


# ---- 值的写法 ----------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["it's", "two\nlines", "{{ssm:x}}", "", "<LPCOA_CLASS_SIZE>", "x" * 4097])
def test_values_the_file_or_the_store_cannot_hold_are_refused(value: str) -> None:
    assert hostenv.value_problem("LPCOA_CLASS_SIZE", value)


def test_every_good_value_survives_store_and_file_unchanged() -> None:
    values = fakes.good_values()
    text = hostenv.render(values, INPUTS)
    assert envfile.parse(text) == values
    rows = [{"Name": f"{INPUTS}/{name}", "Value": value, "Type": "String"} for name, value in values.items()]
    assert hostenv.from_parameters(rows, INPUTS) == values
    # 顺序是清单的顺序，与参数库返回的顺序无关
    assert hostenv.render(dict(reversed(list(values.items()))), INPUTS) == text


def test_pages_of_parameters_are_all_read(deploy: Any, account: Any, release: Any) -> None:
    values = _deployed(release)
    account.seed_inputs(values)
    account.page_size = 7
    code, out, _ = deploy("inputs", "show", *LOCATION)
    assert code == 0 and f"{len(values)} 项" in out
    assert len([call for call in account.calls if "GetParametersByPath" in call]) > 5


# ---- 构建主机上 --------------------------------------------------------------------------


def _host_env(account: Any, *arguments: str) -> subprocess.CompletedProcess:
    import os  # noqa: PLC0415

    environment = {**os.environ, "PATH": f"{account.bin}:{os.environ['PATH']}", "LPCOA_FAKE_DIR": str(account.home)}
    return subprocess.run(
        [sys.executable, str(deploy_fakes.DEPLOY_DIR / "lpcoa-deploy"), "host-env", "--coa-prefix", "coa3", "--env", "v3", "--region", fakes.REGION, *arguments],
        capture_output=True, text=True, env=environment, check=False,
    )  # fmt: skip


def test_the_build_host_reads_the_inputs_with_the_aws_command_line(account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    values = _deployed(release)
    account.seed_inputs(values)
    target = tmp_path / "host.env"
    expected = hostenv.digest(hostenv.render(values, INPUTS))
    done = _host_env(account, "--output", str(target), "--expect-sha256", expected)
    assert done.returncode == 0, done.stderr
    assert envfile.load(target) == values and target.stat().st_mode & 0o777 == 0o600
    call = [row for row in account.journal() if row["tool"] == "aws"][-1]["argv"]
    assert call[:2] == ["ssm", "get-parameters-by-path"] and "--no-with-decryption" in call and "--no-recursive" in call
    assert call[call.index("--path") + 1] == INPUTS


def test_the_build_host_does_not_write_inputs_that_differ_from_the_operators(account: Any, release: Any, tmp_path: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    target = tmp_path / "host.env"
    done = _host_env(account, "--output", str(target), "--expect-sha256", "0" * 64)
    assert done.returncode == 2 and "不一样" in done.stderr and not target.exists()
    # 参数库是空的：同样不写
    account.parameters.clear()
    account._flush()  # noqa: SLF001
    done = _host_env(account, "--output", str(target))
    assert done.returncode == 2 and "没有部署输入" in done.stderr and not target.exists()
