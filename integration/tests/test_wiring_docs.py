"""文档里的命令示例与工具对得上。

README 的示例是操作者照抄的东西：这里把每一条 ``coa-wiring`` 命令交给真正的参数解析器和离线规则，
并核对示例里引用的脚本在仓库里、示例不把文件放进检出。不运行任何命令。
"""

from __future__ import annotations

import pathlib
import re
import shlex

import pytest
from wiring_fakes import NAMESPACE, OTHER_NAMESPACE, PRINCIPAL

from coa_wiring import cli, guard

REPO = pathlib.Path(__file__).resolve().parents[2]
DOCUMENTS = ["integration/README.md"]
#: 示例里参数文件的名字：<示例环境名>.args。
ARGUMENT_FILE = "v3.args"
#: 占位符按它前面的参数名换成能过规则的假值。
DUMMY = {
    "--principal": PRINCIPAL, "--namespace-id": NAMESPACE, "--unpinned-namespace-id": OTHER_NAMESPACE, "--profile": "ops",
    "--console-workspace": "default", "--console-user": "local-admin", "--console-password-parameter": "launchpad-console-password-v3",
    "--user-granted": "yes", "--user-login": "smoke-analyst",
    "--user-password-parameter": "smoke-analyst-password-v3",
}


def blocks(document: str, language: str) -> list[str]:
    text = (REPO / document).read_text(encoding="utf-8")
    return [block for block in re.findall(rf"```{language}\n(.*?)```", text, re.S) if "coa-wiring" in block or ARGUMENT_FILE in block]


def argument_file(document: str) -> list[str]:
    [block] = [block for block in blocks(document, "text") if ARGUMENT_FILE in block]
    lines = [line for line in block.splitlines() if line and not line.startswith("#")]
    return [line.replace("<ACCOUNT_ID>", "000000000000").replace("<后缀>", "AbCdEf1234") for line in lines]


def commands(document: str) -> list[list[str]]:
    """示例里每一条 ``$CW …`` 命令，变量和占位符都换成具体的值。"""
    [block] = [block for block in blocks(document, "bash") if "$CW" in block]
    variables = dict(re.findall(r'^(?:export )?([A-Z_]+)=("[^"]*"|\S+)', block, re.M))
    assert variables["CW"].strip('"') == "$REPO/integration/scripts/coa-wiring"
    found = []
    for line in block.replace("\\\n", " ").splitlines():
        if not line.startswith("$CW "):
            continue
        tokens: list[str] = []
        for token in shlex.split(line.split("  #")[0])[1:]:
            if token == "$A":
                assert variables["A"].strip('"') == f"@$WORK/{ARGUMENT_FILE}"
                tokens += argument_file(document)
            elif token in ("$P", "$C", "$N"):
                tokens += shlex.split(variables[token[1:]].strip('"'))
            else:
                tokens.append(token)
        for index, token in enumerate(tokens):
            if "<" in token:
                tokens[index] = DUMMY.get(tokens[index - 1]) or re.sub(r"<[^>]+>", "console.example", token)
        found.append(tokens)
    return found


@pytest.mark.parametrize("document", DOCUMENTS)
def test_every_documented_command_parses_and_passes_the_offline_rules(document):
    parser = cli.build_parser()
    steps = []
    for tokens in commands(document):
        args = parser.parse_args(tokens)
        guard.enforce(guard.static_checks(cli.identifiers_from(args)))
        steps.append(args.step)
        for name in ("fixture", "console_ca_file", "output"):
            value = getattr(args, name, None)
            assert value is None or value.startswith("$WORK/"), f"{document}: {name} 应当在检出之外（$WORK 下）"
    assert {"precheck", "create-target", "smoke-ungranted", "smoke-granted", "register-catalog", "check-limits", "check-killswitch"} <= set(steps)
    if document == "integration/README.md":
        # 接线不需要数据域：建目标和通道冒烟的示例只带主体；只读核对也不带
        assert {"smoke-channel", "check-namespaces"} <= set(steps)
        for tokens in commands(document):
            if tokens[0] in ("create-target", "smoke-channel", "check-namespaces", "precheck"):
                assert "--namespace-id" not in tokens and "--principal" in tokens, tokens[0]


@pytest.mark.parametrize("document", DOCUMENTS)
def test_examples_keep_operator_files_out_of_the_checkout(document):
    for block in blocks(document, "bash"):
        assert "cd integration" not in block, f"{document}: 示例不进到检出里去建文件"
        assert not re.search(rf"(?<![\w$/])@{re.escape(ARGUMENT_FILE)}|--output \w", block), f"{document}: 参数文件和结果文件用 $WORK 下的路径"
        assert re.search(r"^WORK=/仓库之外/", block, re.M)


@pytest.mark.parametrize("document", DOCUMENTS)
def test_scripts_named_in_the_examples_exist(document):
    for block in blocks(document, "bash"):
        for path in re.findall(r'"?\$REPO/([\w./-]+)"?', block):
            assert (REPO / path).is_file(), f"{document}: {path} 不在仓库里"
        for line in block.splitlines():
            if line.startswith("python3 "):  # 不带路径的脚本名照抄会找不到文件
                assert line.split()[1].startswith('"$'), f"{document}: {line}"
