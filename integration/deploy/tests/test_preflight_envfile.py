"""变量文件的写法、模板与变量清单的一致。"""

from __future__ import annotations

import pathlib
import re
import subprocess

import pytest

from lpcoa_preflight import envfile, steps

TEMPLATE = pathlib.Path(__file__).resolve().parents[1] / "env.example.env"


def test_bare_and_single_quoted_values() -> None:
    values = envfile.parse("# 注释\n\nA=coa3\nB='[{\"name\": \"x\"}]'\nC=\nD=https://h.example.com:8443/x#frag-is-refused-below\n".replace("#frag-is-refused-below", ""))
    assert values == {"A": "coa3", "B": '[{"name": "x"}]', "C": "", "D": "https://h.example.com:8443/x"}


@pytest.mark.parametrize(
    "line",
    [
        "export A=1",  # export
        'A="1"',  # 双引号
        "A=$HOME",  # 展开
        "A=`id`",  # 命令替换
        "A=1; rm -rf x",  # 第二条命令
        "A=a b",  # 没加引号的空格
        "A='it's'",  # 值里的单引号
        "A='open",  # 引号不成对
        "A=<占位符>",  # 没加引号的尖括号会被 shell 当成重定向
        "A=x\\",  # 续行
        "just words",
    ],
)
def test_anything_a_shell_would_interpret_is_refused(line: str) -> None:
    with pytest.raises(envfile.EnvFileError):
        envfile.parse(line + "\n")


def test_a_name_given_twice_is_refused() -> None:
    with pytest.raises(envfile.EnvFileError, match="两次"):
        envfile.parse("A=1\nA=2\n")


def test_the_shell_reads_the_same_values(tmp_path: pathlib.Path) -> None:
    """文件被 source 之后，shell 里的值与本工具读到的逐字相同。"""
    text = "A=coa3\nB='[{\"k\": \"v w\"}]'\nC='http://172.17.0.1:8765/m.whl#sha256=abc'\n"
    path = tmp_path / "x.env"
    path.write_text(text, encoding="utf-8")
    shown = subprocess.run(
        ["bash", "-c", 'set -a; . "$1"; set +a; printf "%s\\n" "$A" "$B" "$C"', "bash", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout.splitlines()  # fmt: skip
    assert shown == list(envfile.parse(text).values())


def test_placeholder_and_empty_are_not_filled() -> None:
    assert not envfile.is_filled("<SCL_PREFIX>")
    assert not envfile.is_filled("arn:aws-cn:iam::<ACCOUNT_ID>:role/x")
    assert not envfile.is_filled("")
    assert not envfile.is_filled(None)
    assert envfile.is_filled("coa3")


def test_a_step_does_not_need_what_it_produces_until_it_is_done() -> None:
    values = {v.name: "x" for v in envfile.VARIABLES if v.produced_by != "1"}
    assert envfile.missing_for("1", values, phase="pre") == []
    produced = [v for v in envfile.VARIABLES if v.produced_by == "1"]
    assert set(envfile.missing_for("1", values, phase="post")) == {v.name for v in produced if not v.optional}
    # 步骤 1 产生的值里只有主机地址的两项是可选的（地址栈可以没有主机的地址）；
    # 这套环境不能不填，由 post 1 起每一次核对"地址栈的输出与变量逐项相同"保证（steps.addresses）。
    assert {v.name for v in produced if v.optional} == set(steps.HOST_ADDRESS_OUTPUT_VARIABLES.values())


def test_optional_variables_are_never_missing() -> None:
    # 一处例外：环境的网络。两种环境带的变量不一样，所以那几项在清单里是可选的，
    # 缺不缺由一条规则说（envfile._network_missing）：两种都没有时，缺的是网络这一步记下的那一组。
    optional = {v.name for v in envfile.VARIABLES if v.optional} - set(envfile.NETWORK_REQUIRED)
    assert optional
    for step in steps.BY_ID:
        assert not optional & set(envfile.missing_for(step, {}))
    assert set(envfile.missing_for("3", {})) >= set(envfile.NETWORK_REQUIRED)
    assert not set(envfile.NETWORK_REQUIRED) & set(envfile.missing_for("3", {envfile.OWN_VPC: "10.1.0.0/16"}))


def test_every_variable_names_real_steps() -> None:
    # 步骤之外的来源只有模板里写明的这几种（envfile._SOURCES）：加一种就要在那里说清楚它是什么。
    assert set(envfile._SOURCES) == {"部署前定", "环境所有者", "P1", "P3", "操作者"}
    spoken = [*envfile._SOURCES.values(), envfile.TEMPLATE_HEADER, *(variable.summary for variable in envfile.VARIABLES)]
    assert envfile._SOURCES["部署前定"] == "部署的人在部署之前定" and envfile._SOURCES["环境所有者"] == "环境所有者提供"
    assert envfile.BY_NAME["SCL_PREFIX"].summary == "COA 资源前缀（例如 coa3）"
    assert "（例如 v1.0.8）" in envfile.BY_NAME["LPCOA_RELEASE_TAG"].summary
    # 一种环境用工具判的状态来叫，不用发布的版本号：说明里唯一的版本号是发布标签的那个例子（四段的是网段）
    release = re.compile(r"(?<![\d.])\d+\.\d+\.\d+(?![\d.])")
    assert [text for text in spoken if release.search(text.replace("（例如 v1.0.8）", ""))] == []
    for name in steps.HOST_ADDRESS_OUTPUT_VARIABLES.values():
        assert "地址栈没有主机的地址" in envfile.BY_NAME[name].summary and "主机栈自己持有地址" in envfile.BY_NAME[name].summary, name
    # 这两项可选的原因就是这个状态本身，说明里不给它另起名字
    assert "写成可选是因为地址栈没有主机的地址时，主机栈自己持有地址，" in envfile.BY_NAME["SCL_LAUNCHPAD_HOST_ADDRESS"].summary
    assert "地址栈没有主机的地址时（主机栈自己持有地址）没有这一项，留空" in envfile.BY_NAME["LPCOA_HOST_EIP_ALLOCATION_ID"].summary
    sources = set(envfile._SOURCES) | set(steps.BY_ID)
    for variable in envfile.VARIABLES:
        assert variable.produced_by in sources, variable.name
        assert variable.used_by and set(variable.used_by) <= set(steps.BY_ID), variable.name
    assert len({v.name for v in envfile.VARIABLES}) == len(envfile.VARIABLES)


def test_unknown_names_are_reported() -> None:
    assert envfile.unknown_names({"SCL_PREFIX": "coa3", "SCL_PREFIXX": "coa3"}) == ["SCL_PREFIXX"]


# ---- 模板 ----


def test_template_is_the_rendered_variable_list() -> None:
    assert TEMPLATE.read_text(encoding="utf-8") == envfile.render_template({s.id: s.title for s in steps.STEPS})


def test_template_has_one_placeholder_per_variable_and_nothing_else() -> None:
    values = envfile.parse(TEMPLATE.read_text(encoding="utf-8"))
    assert list(values) == [v.name for v in envfile.VARIABLES]
    assert all(value == f"<{name}>" for name, value in values.items())
    assert envfile.filled(values) == {}


def test_template_says_where_each_value_comes_from_and_who_uses_it() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    for variable in envfile.VARIABLES:
        block = text[: text.index(f"\n{variable.name}=")].rsplit("\n\n", 1)[-1]
        assert "产生：" in block and f"使用：{'、'.join(variable.used_by)}" in block, variable.name


def test_template_holds_no_account_address_or_live_name() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert not re.search(r"\d{12}", text)
    assert not re.search(r"eipalloc-[0-9a-f]", text)
    # 文字里出现的地址只有网段示例
    assert set(re.findall(r"\d+\.\d+\.\d+\.\d+", text)) <= {"10.1.0.0"}
