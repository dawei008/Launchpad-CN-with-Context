"""文档里的命令示例和参数文件样例与驱动对得上。

README 的示例是操作者照抄的东西：这里把每一条命令和样例参数文件交给真正的参数解析器和离线规则。不运行任何命令。
"""

from __future__ import annotations

import json
import pathlib
import re
import shlex

import acceptance_fakes as fakes
import pytest
from wiring_fakes import NAMESPACE, OTHER_NAMESPACE, PRINCIPAL

from lpcoa_acceptance import cli, items, total

REPO = pathlib.Path(__file__).resolve().parents[2]
README = REPO / "integration" / "acceptance" / "README.md"
EXAMPLE = REPO / "integration" / "examples" / "acceptance.args.example"
#: 占位符按它前面的参数名换成能过规则的假值。
DUMMY = {
    "--principal": PRINCIPAL, "--namespace-id": NAMESPACE, "--unpinned-namespace-id": OTHER_NAMESPACE, "--console-workspace": "default",
    "--console-user": fakes.BUILTIN_ADMIN, "--console-password-parameter": "launchpad-console-password-v3", "--model-provider-name": "litellm",
    "--model-name": "glm-test", "--profile": "ops", "--run-id": "r1",
    "--without-coa-wiring": "the service runtime does not exist yet", "--without-data-pages": "the entry does not know the host yet",
    "--console-url": fakes.CONSOLE, "--issuer": fakes.ISSUER, "--model-base-url": fakes.MODEL_URL,
    "--concurrent-sign-ins": "30",
}
#: 样例里写明“还没有数据域时在行首加 #”的参数。
FRESH_COMMENTS_OUT = ("--namespace-id", "--unpinned-namespace-id")


def example_file(tmp_path: pathlib.Path, fresh: bool = False) -> pathlib.Path:
    """样例参数文件照原样拷到检出之外，只把占位符换成能过规则的假值：说明的行、空行都留着，由驱动自己去读。

    ``fresh``：刚装完、还没有数据域的环境——照样例里说的，把读数据域的那几行在行首加 #。
    """
    lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
    assert any(line.startswith("#") for line in lines), "样例应当带着说明"
    if fresh:  # 样例自己说了哪几行：在讲“还没有数据域”的那条说明下面
        start = next(index for index, line in enumerate(lines) if "还没有数据域" in line)
        told = lines[start:lines.index("", start)]
        assert [line for line in told if line.startswith("--")] == list(FRESH_COMMENTS_OUT)
    filled, previous = [], ""
    for line in lines:
        if line and not line.startswith("#"):
            line = line.replace("<ACCOUNT_ID>", "000000000000").replace("<后缀>", "AbCdEf1234").replace("/仓库之外/lpcoa-v3", str(tmp_path))
            if "<" in line:
                line = DUMMY.get(previous) or re.sub(r"<[^>]+>", "host.example.internal", line)
            if fresh and (previous in FRESH_COMMENTS_OUT or line in FRESH_COMMENTS_OUT):
                previous, line = line, "#" + line
                filled.append(line)
                continue
            previous = line
        filled.append(line)
    (tmp_path / "entry-ca.pem").write_text("ca")
    (tmp_path / "agent-questions.json").write_text(json.dumps(fakes.QUESTIONS))
    target = tmp_path / "acceptance.args"
    target.write_text("\n".join(filled) + "\n", encoding="utf-8")
    return target


def example_arguments(tmp_path: pathlib.Path) -> list[str]:
    """样例里的参数，由驱动的解析器从文件里读出来（它自己跳过说明的行）。"""
    parser = cli.build_parser()
    return [token for line in example_file(tmp_path).read_text(encoding="utf-8").splitlines() for token in parser.convert_arg_line_to_args(line)]


def commands_of(heading: str) -> list[list[str]]:
    """README 某一小节里直接写出驱动路径的命令（``"$REPO/integration/acceptance/lpcoa-acceptance" "@…" …``）去掉前两段之后的参数。"""
    text = README.read_text(encoding="utf-8")
    section = re.split(r"^#{2,4} ", text.split(f"#### {heading}\n")[1], maxsplit=1, flags=re.M)[0]
    found = []
    for line in section.splitlines():
        if line.startswith('"$REPO/integration/acceptance/lpcoa-acceptance" "@$WORK/acceptance.args"'):
            tokens = shlex.split(line.split("  #")[0])[2:]
            found.append([DUMMY.get(tokens[i - 1], "r1") if "<" in token or token.startswith("$") else token for i, token in enumerate(tokens)])
    assert found, heading
    return found


def commands() -> list[list[str]]:
    """README 里每一条 ``$LA …`` 命令去掉 ``$A`` 之后的参数。"""
    [block] = [block for block in re.findall(r"```bash\n(.*?)```", README.read_text(encoding="utf-8"), re.S) if "$LA $A" in block]
    variables = dict(re.findall(r'^(?:export )?([A-Z_0-9]+)=("[^"]*"|\S+)', block, re.M))
    assert variables["LA"].strip('"') == "$REPO/integration/acceptance/lpcoa-acceptance" and variables["A"].strip('"') == "@$WORK/acceptance.args"
    assert (REPO / "integration" / "acceptance" / "lpcoa-acceptance").is_file()
    found = []
    for line in block.splitlines():
        if not line.startswith("$LA $A"):
            continue
        tokens = []
        for token in shlex.split(line.split("  #")[0])[2:]:
            tokens += shlex.split(variables["C"].strip('"')) if token == "$C" else [token]
        found.append([DUMMY.get(tokens[i - 1], "r1") if "<" in token else token for i, token in enumerate(tokens)])
    return found


def test_the_example_argument_file_names_every_identifier_and_passes_the_rules(tmp_path):
    tokens = example_arguments(tmp_path)
    args = cli.build_parser().parse_args([*tokens, "--round"])
    checks = cli.acceptance_checks(args, cli.identifiers_from(args), items.ROUND, {})
    assert [check.id for check in checks if not check.ok] == []
    given = set(tokens[0::2])
    required = {option for action in cli.build_parser()._actions if action.required for option in action.option_strings}
    assert required <= given
    assert {f"--{name.replace('_', '-')}" for names in cli.ITEM_ARGUMENTS.values() for name in names} <= given


def test_the_example_argument_file_is_read_as_it_is_shipped(tmp_path):
    """说明里写的是“复制到检出之外再填”：带着说明行的文件，驱动要读得了。"""
    args = cli.build_parser().parse_args([f"@{example_file(tmp_path)}", "--round"])
    assert args.gateway_name == "launchpad-gw-v3" and args.concurrent_sign_ins == 30


def test_the_documented_partial_run_works_on_a_freshly_installed_environment(tmp_path):
    """刚装完的环境没有数据域：照样例把读数据域的几行注释掉，说明里“只跑一部分”的那条命令不用再加任何开关。"""
    [partial] = [tokens for tokens in commands_of("只跑一部分") if "--items" in tokens]
    args = cli.build_parser().parse_args([f"@{example_file(tmp_path, fresh=True)}", *partial])
    assert args.namespace_id is None and args.without_coa_wiring is None and args.without_data_pages is None
    chosen = cli.chosen_items(args)
    assert chosen == [items.MODEL, items.AGENT]
    failed = [check.id for check in cli.acceptance_checks(args, cli.identifiers_from(args), chosen, fakes.ADMIN_ENVIRON) if not check.ok]
    assert failed == []
    whole = cli.build_parser().parse_args([f"@{example_file(tmp_path, fresh=True)}", "--round"])
    failed = [check for check in cli.acceptance_checks(whole, cli.identifiers_from(whole), items.ROUND, {}) if not check.ok]
    assert "identifiers.given" in [check.id for check in failed] and "--namespace-id" in str([check.actual for check in failed])


def test_every_documented_command_parses_and_passes_the_offline_rules(tmp_path):
    base = example_arguments(tmp_path)
    seen = set()
    for tokens in commands():
        args = cli.build_parser().parse_args([*base, *tokens])
        chosen = cli.chosen_items(args)
        cli.expected_items(args)
        environ = fakes.ADMIN_ENVIRON if args.execute else {}
        failed = [check.id for check in cli.acceptance_checks(args, cli.identifiers_from(args), chosen, environ) if not check.ok]
        assert failed == [], tokens
        seen.add(next(name for name in ("round", "items", "teardown", "summary") if getattr(args, name)))
        seen.add("execute" if args.execute else "rehearsal")
    assert seen == {"round", "items", "teardown", "summary", "execute", "rehearsal"}


def test_the_readme_table_lists_every_item_in_the_order_of_a_round():
    text = README.read_text(encoding="utf-8")
    rows = re.findall(r"^\| (\d\d) \|", text.split("## 二十三项")[1].split("## 规矩")[0], re.M)
    assert [int(number) for number in rows] == items.ROUND
    known = {option for parser in (cli.build_parser(), total.build_parser()) for action in parser._actions for option in action.option_strings}
    for flag in re.findall(r"`(--[a-z-]+)", text):
        assert flag in known, flag


def test_the_preparation_list_names_only_variables_of_the_deployment_template():
    template = (REPO / "integration" / "deploy" / "env.example.env").read_text(encoding="utf-8")
    declared = set(re.findall(r"^([A-Z][A-Z0-9_]+)=", template, re.M))
    section = README.read_text(encoding="utf-8").split("## 运行之前要人准备的")[1].split("## 限制")[0]
    named = set(re.findall(r"`((?:LPCOA|SCL)_[A-Z0-9_]+)`", section))
    assert len(named) >= 15 and named <= declared, named - declared


def test_the_readme_names_steps_the_way_the_deployment_guide_does():
    """说明里不拿预检的代号当步骤名：部署命令的步骤用它自己的名字，预检的代号只出现在预检的命令里，并指到手册里解释它们的那张表。"""
    import sys

    sys.path.insert(0, str(REPO / "integration" / "deploy"))
    from lpcoa_deploy import up
    from lpcoa_preflight import steps

    text = README.read_text(encoding="utf-8")
    assert "操作清单" not in text and "清单步骤" not in text
    # 代码块和行内代码之外的正文里，没有 4b、5l、5m 这样的代号，也没有“步骤 5”“步骤 6”
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    prose = re.sub(r"`[^`\n]*`", "", prose)
    prose = re.sub(r"^\| \w+ \|", "|", prose, flags=re.M)  # 表格第一列是这份说明自己的行号（5a、11a）
    assert re.findall(r"(?<![\w.-])(?:4[ab]|5[a-p])(?![\w-])", prose) == []
    assert re.findall(r"步骤 ?\d", prose) == []
    # 预检的代号：命令里用到的每一个都是预检的步骤、都有 post；说明指到手册附录 A 的那张表，表里有它们
    loop = re.search(r"^for s in ([^;]+); do \$PF post", text, re.M).group(1).split()
    posts = {step.id for step in steps.STEPS if step.post is not None}
    assert loop and set(loop) <= posts
    appendix = (REPO / "docs" / "deployment-guide" / "appendix-a-variables.md").read_text(encoding="utf-8")
    assert "## 预检步骤代号" in appendix and text.count("附录 A 的“预检步骤代号”") >= 2
    for code in {*loop, *re.findall(r"`post ([0-9a-z]+)`", text)}:
        assert f"| `{code}` |" in appendix, code
    # 部署命令的步骤：说明里叫到名字的都是 up 的步骤
    staged = next(line for line in text.splitlines() if line.startswith("部署命令（`lpcoa-deploy up`）停在半路"))
    named = re.findall(r"`([a-z0-9-]+)`", staged.split("这时先验控制台")[0])
    order = [spec.id for spec in up.SPECS]
    assert named == ["launchpad-apply", "coa-phase-2", "gateway-target"] and [order.index(step) for step in named] == sorted(order.index(step) for step in named)


@pytest.mark.parametrize("document", ["integration/acceptance/README.md", "integration/examples/acceptance.args.example"])
def test_the_documents_hold_no_real_identifier(document):
    text = (REPO / document).read_text(encoding="utf-8")
    assert not re.search(r"(?<!\d)\d{12}(?!\d)", text) and not re.search(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b", text)


# ---- 总验收的命令（README 的“运行总验收”） ---------------------------------------------------

ROUND_SECTION = README


def test_the_round_commands_of_the_readme_parse(tmp_path):
    """README 里总验收的每一条命令，交给真正的参数解析器：演练、真正运行、只汇总三种都在，三部分都选上。"""
    [block] = [block for block in re.findall(r"```bash\n(.*?)```", ROUND_SECTION.read_text(encoding="utf-8"), re.S) if 'LR="$REPO' in block]
    assert 'LR="$REPO/integration/acceptance/lpcoa-round"' in block and (REPO / "integration" / "acceptance" / "lpcoa-round").is_file()
    assert "$PF validate" in block and "--step 6" in block
    array = re.search(r"^R=\((.*?)\)$", block, re.S | re.M).group(1)
    base = [str(tmp_path / "placeholder") if "<" in token else re.sub(r"\$[A-Z_]+|\$\{[A-Z_]+\}", str(tmp_path), token) for token in shlex.split(array)]
    lines = [line for line in block.splitlines() if line.startswith('"$LR" "${R[@]}"')]
    modes = set()
    for line in lines:
        tokens = [DUMMY["--run-id"] if "<" in token else re.sub(r"\$[A-Z_]+", "ops", token) for token in shlex.split(line.split("  #")[0])[2:]]
        args = total.build_parser().parse_args([*base, *tokens])
        assert total.chosen_parts(args) == list(total.PARTS) and args.coa_python and args.wiring_fixture and args.agent_questions
        modes.add("execute" if args.execute else "summary" if args.summary else "rehearsal")
    assert modes == {"rehearsal", "execute", "summary"}
    known = {option for action in total.build_parser()._actions for option in action.option_strings}
    assert "--snapshot-before" in known and "--snapshot-before" in block


def test_the_example_question_file_has_the_shape_the_driver_reads(tmp_path):
    from lpcoa_acceptance import items_more

    example = REPO / "integration" / "examples" / "agent-questions.example.json"
    assert len(items_more.load_questions(str(example))) >= 2
    for wrong in ({}, {"questions": []}, {"questions": [{"question": "q"}]}, {"questions": [{"question": "", "contains": ["x"]}]},
                  {"questions": [{"question": "q", "contains": []}]}, {"questions": [{"question": "q", "contains": [3]}]}):
        (tmp_path / "bad.json").write_text(json.dumps(wrong))
        with pytest.raises(ValueError):
            items_more.load_questions(str(tmp_path / "bad.json"))


def test_the_readme_lists_every_aws_call_the_driver_makes():
    """“凭证和权限”里的表不靠人记：驱动的代码里每一个 AWS 调用（用算部署权限的那个扫描器认），表里都要有。

    扫描器认不出的写法有两种，都在表里另外点了名：把客户端的方法当参数传给翻页函数的（``list_stack_resources``），
    和不带栈名的 ``describe_stacks`` 背后另要的 ``ListStacks``。
    """
    import sys

    sys.path.insert(0, str(REPO / "integration" / "deploy" / "iam"))
    from lpcoa_permissions import scan

    found = scan.Scan(REPO)
    for path in found.files(("integration/acceptance/lpcoa_acceptance/*.py",)):
        found.python("acceptance", path)
    section = README.read_text(encoding="utf-8").split("### 驱动发的 AWS 调用，和最小权限的部署身份")[1].split("## 测试")[0]
    table = section.split("**用部署手册里的最小权限身份跑验收**")[0]
    listed = set(re.findall(r"`([a-z0-9-]+:[A-Z][A-Za-z]+)`", table))
    assert len(found.found) >= 15 and set(found.found) <= listed, sorted(set(found.found) - listed)
    assert {"cloudformation:ListStackResources", "cloudformation:ListStacks", "logs:FilterLogEvents", "bedrock-agentcore:GetGateway"} <= listed
    # 表下面说的“那两份没有放行的”，每一个都是表里的动作
    assert set(re.findall(r"`([a-z0-9-]+:[A-Z][A-Za-z]+)`", section.split("**用部署手册里的最小权限身份跑验收**")[1])) <= listed | {"bedrock-agentcore:InvokeGateway"}
