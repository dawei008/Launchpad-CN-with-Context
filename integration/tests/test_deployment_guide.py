"""部署手册（``docs/deployment-guide``）与仓库对得上。

手册是操作者照抄的东西，最容易烂的是四样：它引用的脚本被改名或挪走；部署变量增删之后手册还是旧的；命令的选项改了
手册还是旧的；章节之间的链接断掉。这里不运行任何部署、不访问 AWS，只拿手册的文字对仓库：

- 手册里出现的仓库路径都存在，相对写法的脚本（``scripts/…``、``../scripts/…``）在它该在的目录里；
- 手册里出现的部署变量都在变量清单（``integration/deploy/lpcoa_preflight/envfile.py``）里，别的环境变量都在代码里找得到；
- 附录 A 的变量总表与变量清单逐行一致（名字、顺序、必填与否、用到它的预检步骤），预检步骤代号表与预检工具的步骤一致；
- 命令是写全的：不靠前文定义的 shell 变量，部署工具和接线工具的每一条命令过得了真正的参数解析器；
  预检的步骤代号存在；身份源管理函数的动作名在它的代码里；
- 全书用同一组示例名，没有在一处定义、各章通用的变量；
- 手册内部的链接（文件和标题锚点）都指得到；目录页列出了每一个文件；
- 不出现不包容的用词、不确定的词和“未经实际环境验证”的标注；
- 结构：安装、升级、卸载三篇只写正常路径上编号的步骤，安装一篇不超过 150 行；别的都在常见问题里，分五组。
"""

from __future__ import annotations

import contextlib
import io
import pathlib
import re
import shlex
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "integration" / "deploy"))

from lpcoa_deploy import cli as deploy_cli  # noqa: E402
from lpcoa_preflight import envfile, steps  # noqa: E402

from coa_wiring import cli as wiring_cli  # noqa: E402

GUIDE = REPO / "docs" / "deployment-guide"
FILES = sorted(GUIDE.glob("*.md"))
TEXT = {path.name: path.read_text(encoding="utf-8") for path in FILES}
VARIABLE_NAMES = [variable.name for variable in envfile.VARIABLES]
ALL_STEPS = tuple(step.id for step in steps.STEPS)


#: 正文三篇：只写一切正常时的步骤。别的情况、注意事项、日常的事都在常见问题里。
MAIN_LINE = ("install.md", "upgrade.md", "uninstall.md")
FAQ = "faq.md"


def test_the_guide_is_there() -> None:
    assert set(TEXT) == {
        "README.md", *MAIN_LINE, FAQ, "agent-documents.md", "appendix-a-variables.md", "feishu-bot.md",
        "release-notes.md",
    }, sorted(TEXT)


def test_the_guide_stays_short() -> None:
    """正文只写正常的步骤，注意事项和别的放进最后的常见问题。安装一篇的上限是 150 行；
    超了先想哪一段该进常见问题，而不是调上限。附录是查的，不算。"""
    # 常见问题的上限是防止它变成杂物堆，不是卡住该写的：该告诉操作者的话（权限怎么发、怎么准备 JDBC 数据源、
    # 被拒了怎么自查、数据库和跨数据源的限制）正该进常见问题。每条问答写紧。
    # 长命令用反斜杠续行折开（页面上不出横向滚动条）：续上去的行不算，一条命令还是一行
    # 常见问题给到 660 行：“destroy.sh 说联邦目录删不掉”一条的兜底要由账户管理员改全账户共用的 Lake Formation 设置，
    # 加一条、撤一条的命令必须写全。给到 670 行：“谁能申请账户，怎么把申请关掉”一条，申请默认开着，手册要写明
    # 谁能做什么、入口怎么限次、怎么关掉，关掉的那条命令必须写全。给到 680 行：“用的时候别的现象”里一行，说明在云上运行的
    # MCP 客户端（例如 Amazon Quick）暂时连不上、为什么连不上，免得有人去试。给到 690 行：“每个组件各有一个 VPC 的环境怎么卸”
    # 一条，离开主机栈的 13 个网络资源没有脚本删，核对标签和按先后删的命令必须写全。给到 720 行：“网关的应用日志会不会记下提问人的
    # 数据令牌”一条，开了投递的环境里令牌被记进日志目标，怎么查、怎么关、已经记下的怎么处理，三段的命令必须写全。给到 735 行：
    # “Agent 查数被拒，原因里写着令牌封不上或打不开”一条和已有 VPC 的 KMS 接口端点一行，部署命令不核对两处到不到得了 KMS，
    # 哪一头不通、各看哪里、怎么查这个端点必须写明
    limits = {"README.md": 40, "install.md": 150, "upgrade.md": 100, "uninstall.md": 280, FAQ: 735}
    too_long = {name: lines_read(TEXT[name]) for name, limit in limits.items() if lines_read(TEXT[name]) > limit}
    assert not too_long, too_long


def lines_read(text: str) -> int:
    """一页有多少行：用反斜杠续行的命令算一行。"""
    lines = text.splitlines()
    return sum(1 for number, line in enumerate(lines) if number == 0 or not lines[number - 1].endswith("\\"))


def test_the_main_pages_are_numbered_steps() -> None:
    """正文三篇的二级标题是从 1 起连着编号的步骤；安装一篇的第 1 步是“准备条件”，末尾另有“验收”，步骤的编号和标题与首页
    “部署”一节的相同。出错了怎么办不在正文里展开，正文只放指向常见问题的链接。"""
    for name in MAIN_LINE:
        headings = re.findall(r"^## (.+)$", re.sub(r"```.*?```", "", TEXT[name], flags=re.S), flags=re.M)
        steps = [heading for heading in headings if re.match(r"\d+\. ", heading)]
        assert [int(heading.split(".")[0]) for heading in steps] == list(range(1, len(steps) + 1)) and len(steps) >= 6, (name, headings)
        other = [heading for heading in headings if heading not in steps]
        assert other == (["验收"] if name == "install.md" else []), (name, other)
        assert f"]({FAQ}" in TEXT[name], f"{name} 要指到常见问题"
    assert headings_of(TEXT["install.md"], 3) == ["账户和权限"], "准备条件里“账户和权限”单独一小节"
    front = (REPO / "README.md").read_text(encoding="utf-8")
    numbered = [heading for heading in headings_of(TEXT["install.md"], 2) if re.match(r"\d+\. ", heading)]
    assert numbered == headings_of(front.split("\n## 部署", 1)[1].split("\n## ", 1)[0], 3), "安装一篇和首页的步骤对不上"


def headings_of(text: str, level: int) -> list[str]:
    return re.findall(rf"^{'#' * level} (.+)$", re.sub(r"```.*?```", "", text, flags=re.S), flags=re.M)


def test_the_faq_has_its_five_groups_and_the_questions_people_ask() -> None:
    """常见问题按安装、登录和账户、升级、卸载、其他分组；操作者最常问的五件事各有一条。"""
    assert headings_of(TEXT[FAQ], 2) == ["安装", "登录和账户", "升级", "卸载", "其他"]
    questions = headings_of(TEXT[FAQ], 3)
    assert len(questions) == len(set(questions)) >= 30
    for words in (("忘了密码",), ("证书", "不受信任"), ("升级", "中断多久"), ("部署中途停下",), ("卸干净",)):
        assert [question for question in questions if all(word in question for word in words)], words


# ---- 路径 ---------------------------------------------------------------------------------------------------------

TOP_LEVEL = ("integration", "platform", "coa", "launchpad", "tools", "docs")
RE_REPO_PATH = re.compile(rf"(?<![\w/.<>*-])((?:{'|'.join(TOP_LEVEL)})/[A-Za-z0-9_./-]+)(.?)")
#: 构建产物和依赖目录：手册提到它们，仓库里不跟踪。
UNTRACKED = ("launchpad/policy-engine/dist", "launchpad/backend/.venv")
#: 相对写法的脚本：在哪个目录里执行，就到哪个目录找。
RE_RELATIVE_SCRIPT = re.compile(r"(?<![\w/.-])(\.\./scripts|scripts)/([A-Za-z0-9_-]+\.(?:sh|py))")
RELATIVE_HOMES = {"scripts": ("coa/scripts", "launchpad/scripts"), "../scripts": ("launchpad/scripts",)}


def repo_paths(text: str) -> set[str]:
    found = set()
    for match in RE_REPO_PATH.finditer(text):
        path, after = match.group(1).rstrip(".,;:"), match.group(2)
        if after in ("*", "<", "…") or path.endswith("-") or path.startswith(UNTRACKED):
            continue  # 通配、占位符，或是不入库的产物
        found.add(path)
    return found


@pytest.mark.parametrize("name", sorted(TEXT))
def test_every_repository_path_the_guide_names_exists(name: str) -> None:
    missing = sorted(path for path in repo_paths(TEXT[name]) if not (REPO / path).exists())
    assert not missing, f"{name} 引用了仓库里没有的路径：{missing}"


@pytest.mark.parametrize("name", sorted(TEXT))
def test_scripts_named_relative_to_a_product_exist(name: str) -> None:
    missing = sorted(
        f"{home}/{script}"
        for home, script, *_ in RE_RELATIVE_SCRIPT.findall(TEXT[name])
        if not any((REPO / directory / script).is_file() for directory in RELATIVE_HOMES[home])
    )
    assert not missing, f"{name} 引用了不存在的脚本：{missing}"


def test_the_path_check_sees_a_missing_script() -> None:
    """检查自己是活的：编一个不存在的路径，它得认出来。"""
    assert repo_paths("先跑 `coa/scripts/deploy.sh`，再跑 `coa/scripts/no-such-script.sh`。") == {
        "coa/scripts/deploy.sh", "coa/scripts/no-such-script.sh"}
    assert not (REPO / "coa/scripts/no-such-script.sh").exists()
    assert repo_paths("launchpad/policy-engine/dist/launchpad-policy-engine-*-aarch64.tar.gz") == set()
    assert RE_RELATIVE_SCRIPT.findall("sudo scripts/host-update.sh --ref v1") == [("scripts", "host-update.sh")]


# ---- 变量 ---------------------------------------------------------------------------------------------------------

RE_DEPLOY_VARIABLE = re.compile(r"(?<![A-Za-z0-9_])((?:LPCOA|SCL)_[A-Z][A-Z0-9_]*[A-Z0-9])(?![A-Za-z0-9_]|_\*)")
#: 不在变量文件里、由别的脚本读的变量：名字 → 读它的源文件。
OTHER_VARIABLES = {
    "SCL_DESTROY_DELETE_IDP_USER_SECRETS": "coa/scripts/destroy.sh",
    "SCL_DESTROY_DELETE_IDP_LOGIN_SECRETS": "coa/scripts/destroy.sh",
    "SCL_DESTROY_DELETE_LEFTOVERS": "coa/scripts/destroy.sh",
    "SCL_DESTROY_VPC_STACK": "coa/scripts/destroy.sh",
    "SCL_DESTROY_DELETE_GUARDDUTY_ENDPOINT": "coa/scripts/destroy.sh",
    "LAUNCHPAD_ENV_NAME": "launchpad/scripts/teardown.py",
    "LAUNCHPAD_EC2_STACK_NAME": "launchpad/scripts/teardown.py",
}


@pytest.mark.parametrize("name", sorted(TEXT))
def test_every_deployment_variable_the_guide_names_is_in_the_list(name: str) -> None:
    unknown = sorted(set(RE_DEPLOY_VARIABLE.findall(TEXT[name])) - set(VARIABLE_NAMES) - set(OTHER_VARIABLES))
    assert not unknown, f"{name} 用了变量清单里没有的名字：{unknown}"


def test_the_other_variables_are_read_where_the_test_says() -> None:
    used = {variable for text in TEXT.values() for variable in OTHER_VARIABLES if variable in text}
    assert used == set(OTHER_VARIABLES), f"手册不再提到：{sorted(set(OTHER_VARIABLES) - used)}"
    for variable, source in OTHER_VARIABLES.items():
        assert variable in (REPO / source).read_text(encoding="utf-8"), f"{source} 里没有 {variable}"


def test_every_variable_of_the_list_is_explained_in_the_guide() -> None:
    table = TEXT["appendix-a-variables.md"]
    assert [name for name in VARIABLE_NAMES if f"`{name}`" not in table] == []


# ---- 附录 A：变量总表、预检步骤代号 -------------------------------------------------------------------------------

def table_rows(text: str, heading: str) -> list[list[str]]:
    """``heading`` 这一节（二级或三级标题）里第一张表的数据行，每行按 ``|`` 拆开。"""
    section = re.split(rf"\n#{{2,3}} {re.escape(heading)}\n", text, maxsplit=1)[1]
    section = re.split(r"\n#{2,3} ", section, maxsplit=1)[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    return [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in lines[2:]]


def test_the_variable_table_is_the_variable_list() -> None:
    rows = table_rows(TEXT["appendix-a-variables.md"], "变量总表")
    assert [row[0].strip("`") for row in rows] == VARIABLE_NAMES
    for row, variable in zip(rows, envfile.VARIABLES, strict=True):
        assert len(row) == 6, row
        assert all(row[:4]), f"{variable.name}：含义、来源、示例都要有"
        assert row[4] == ("可选" if variable.optional else "必填"), variable.name
        used = ALL_STEPS_USED if row[5] == "全部" else tuple(re.findall(r"`([0-9a-z]+)`", row[5]))
        assert used == variable.used_by, f"{variable.name}：表里写的是 {used}，清单里是 {variable.used_by}"


ALL_STEPS_USED = max((variable.used_by for variable in envfile.VARIABLES), key=len)


def test_the_variable_table_is_the_example_file() -> None:
    """清单与 ``env.example.env`` 的一致由预检自己的测试守着；这里只确认手册说的数目没有过期。"""
    example = envfile.parse((REPO / "integration/deploy/env.example.env").read_text(encoding="utf-8"))
    assert list(example) == VARIABLE_NAMES
    said = [int(next(filter(None, count))) for text in TEXT.values() for count in re.findall(r"(\d+) 个变量|列出的 (\d+) 个", text)]
    assert said and set(said) == {len(VARIABLE_NAMES)}, said


def test_the_step_table_is_the_tool_s_steps() -> None:
    rows = table_rows(TEXT["appendix-a-variables.md"], "预检步骤代号")
    listed: dict[str, tuple[bool, bool]] = {}
    for row in rows:
        for step in re.findall(r"`([0-9a-z]+)`", row[0]):
            listed[step] = (row[2] == "✓", row[3] == "✓")
    assert listed == {step.id: (step.pre is not None, step.post is not None) for step in steps.STEPS}


# ---- 命令 ---------------------------------------------------------------------------------------------------------

def shell_lines(text: str) -> list[str]:
    """``sh`` / ``bash`` 代码块里的每一条命令：续行接成一行，去掉缩进（列表项里的代码块）。"""
    lines = []
    for block in re.findall(r"```(?:sh|bash)\n(.*?)```", text, re.S):
        lines += [line.strip() for line in re.sub(r"\\\n\s*", " ", block).splitlines() if line.strip()]
    return lines


#: 自己起名字的 shell 变量：定义它的行，和拿它当命令敲的行。两种写法不算：``AWS_PROFILE=<配置名> <命令>``
#: 是把配置名交给一个没有 ``--profile`` 选项的脚本，只管这一条命令；``export`` 工具自己要读的环境变量
#: （``AWS_*``、``LAUNCHPAD_*``、``SCL_*``）是给紧跟着的那几条命令设环境，不是给命令起别名。
RE_SHORTHAND = re.compile(
    r"(?!export (?:(?:AWS|LAUNCHPAD|SCL)_[A-Z_]+=\S+ ?)+$)(?:export\s+)?(?!AWS_PROFILE=\S+ \S)[A-Za-z_]\w*=|\$\{?[A-Za-z_]|\"\$\{?[A-Za-z_]"
)
#: 在一处定义、各章通用的变量和数组：手册里不用。
OLD_SHORTHAND = re.compile(r"\$(?:PF|ENVF|WORK|PROFILE|REPO|ACCOUNT_ID|UP)\b|\$\{[A-Z]\[@\]\}")


@pytest.mark.parametrize("name", sorted(TEXT))
def test_every_command_is_written_out_where_it_is_typed(name: str) -> None:
    """要敲的命令每次都完整地写出来，不靠前文定义的变量：读的人会跳着看、会换终端。"""
    assert [line for line in shell_lines(TEXT[name]) if RE_SHORTHAND.match(line)] == []
    assert OLD_SHORTHAND.findall(TEXT[name]) == []


def test_the_shorthand_rule() -> None:
    wrong = ['UP="integration/deploy/lpcoa-deploy up"', "$UP --plan", 'export UP="integration/deploy/lpcoa-deploy up"', 'S="lpcoa-v3-buildhost"',
             '"$LR" "${R[@]}" --execute', "AWS_PROFILE=lpcoa"]
    right = ["AWS_PROFILE=lpcoa python3 platform/buildhost/buildhost.py stop --stack-name lpcoa-v3-buildhost",
             "export AWS_PROFILE=lpcoa LAUNCHPAD_ENV_NAME=v3 LAUNCHPAD_EC2_STACK_NAME=launchpad-cn-ec2-v3", "export AWS_REGION=cn-northwest-1",
             "aws sts get-caller-identity --profile lpcoa", "umask 077",
             "integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 --tag v$(cat VERSION) --work ~/lpcoa/v3 --profile lpcoa"]
    assert [line for line in wrong + right if RE_SHORTHAND.match(line)] == wrong
    assert OLD_SHORTHAND.findall('$PF pre 3 --env-file "$ENVF"; ./coa-wiring precheck "${W[@]}"') == ["$PF", "$ENVF", "${W[@]}"]


#: 全书的示例名（目录页的“约定”一节）：前缀、环境名、工作目录、AWS 配置名。
EXAMPLE = {"--coa-prefix": "coa3", "--env": "v3", "--work": "~/lpcoa/v3", "--profile": "lpcoa", "--region": "cn-northwest-1"}
DEPLOY_TOOL = "integration/deploy/lpcoa-deploy"


def deploy_commands() -> list[tuple[str, list[str]]]:
    """手册里每一处对部署工具的调用（到管道为止），占位符和命令替换换成过得了解析器的值。"""
    found = []
    for name, text in TEXT.items():
        for line in shell_lines(text):
            if not line.startswith(DEPLOY_TOOL + " "):
                continue
            line = re.sub(r"<[^<>\n]*>", "9.9.9", line.split(" | ")[0].split("  #")[0]).replace("$(cat VERSION)", "9.9.9")
            found.append((name, shlex.split(line)[1:]))
    return found


def test_every_deploy_tool_command_parses() -> None:
    """部署工具的每一条命令交给它自己的参数解析器：子命令和选项改了名，这里先知道。"""
    commands = deploy_commands()
    assert {argv[0] for _, argv in commands} >= {"init", "up", "upgrade", "status", "inputs"}
    parser = deploy_cli.build_parser()
    for name, argv in commands:
        try:
            with contextlib.redirect_stderr(io.StringIO()) as said:
                parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"{name}：lpcoa-deploy {' '.join(argv)} 过不了解析器：{said.getvalue().strip().splitlines()[-1]}")


def test_a_deploy_tool_option_that_does_not_exist_is_found() -> None:
    with pytest.raises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
        deploy_cli.build_parser().parse_args(["up", "--coa-prefix", "coa3", "--env", "v3", "--tag", "v9.9.9", "--work", "w", "--no-such-option"])


def test_the_guide_uses_one_set_of_example_names() -> None:
    """部署工具的命令里，前缀、环境名、工作目录、配置名都是目录页说的那一组。"""
    renewal = []  # 证书续期的两条 ``upgrade … --redo``：工作目录是它自己的一个新目录，下面单独核对
    for name, argv in deploy_commands():
        for flag, value in EXAMPLE.items():
            if flag in argv:
                if flag == "--work" and name == FAQ and "--redo" in argv:
                    renewal.append(argv[argv.index(flag) + 1])
                    continue
                assert argv[argv.index(flag) + 1] == value, f"{name}：{flag} 应当是 {value}：{' '.join(argv)}"
    # 用升级到当前版本的那个工作目录敲 ``upgrade … --redo``，命令停在第 2 步
    #（那个目录里留着这一版升级的状态，改证书代数被当成升级中途改了部署输入）。所以这两条用同一个新的空目录，手册写明原因
    assert renewal == ["~/lpcoa/v3-cert-2", "~/lpcoa/v3-cert-2"], renewal
    entry = TEXT[FAQ].split("### 证书什么时候到期，怎么续期\n", 1)[1].split("\n### ", 1)[0]
    assert "工作目录用一个新的空目录，两条用同一个" in entry and "命令会停在第 2 步，说部署输入在开始关口之后变了" in entry
    assert "部署输入变了" in (REPO / "integration/deploy/lpcoa_deploy/upgrade.py").read_text(encoding="utf-8")
    for flag, value in list(EXAMPLE.items())[:4]:
        assert f"`{value}`" in TEXT["README.md"], f"目录页的“约定”要说明示例名 {value}"


# ---- 手册引用的工具输出：工具现在打出来的就是这些 ----------------------------------------------------------------------

def run_deploy_tool(*argv: str) -> tuple[int, str, str]:
    """不连云地跑一次部署工具（``init`` 这一类）：任何建客户端的企图都算失败。"""

    def forbidden(**_: object) -> object:
        raise AssertionError("这条命令不应当创建任何客户端")

    stdout, stderr = io.StringIO(), io.StringIO()
    code = deploy_cli.main(list(argv), stdout=stdout, stderr=stderr, clients_for=forbidden, repo=REPO)
    return code, stdout.getvalue(), stderr.getvalue()


def test_the_names_the_guide_calls_reserved_are_refused_by_init(tmp_path: pathlib.Path) -> None:
    """常见问题里说的保留名和“不超过 3 个字符”的环境名：不合规矩的 ``init`` 这一步就拒绝，不写文件。"""
    paragraph = next(line for line in TEXT[FAQ].splitlines() if "有几个名字是保留的" in line)
    reserved = paragraph.split("有几个名字是保留的", 1)[1].split("。", 1)[0]
    assert re.findall(r"`([a-z0-9]+)`", reserved) == ["coa", "default", "kb"]
    assert "`init` 就拒绝" in paragraph and "不超过 3 个字符" in paragraph
    work = tmp_path / "w"
    for prefix, env in (("coa", "v3"), ("coa3", "default"), ("coa3", "kb"), ("coa3", "prod1"), ("coa3", "abcdefghijklm")):
        code, out, err = run_deploy_tool("init", "--coa-prefix", prefix, "--env", env, "--work", str(work))
        assert code == 2 and out == "" and "拒绝运行" in err and not work.exists(), (prefix, env)
    # 手册只写三个字符以内的环境名：三个字符的过，四个字符的不另给控制台的短名字就不过（上面的 prod1）
    code, _, err = run_deploy_tool("init", "--coa-prefix", "coa3", "--env", "abc", "--work", str(work))
    assert code == 0, err
    assert "\nLPCOA_COA_ENV='abc'\n" in (work / "up.env").read_text(encoding="utf-8")


def test_the_input_file_is_what_the_guide_says_it_is(tmp_path: pathlib.Path) -> None:
    """安装第 4 步对 ``up.env`` 的描述：填好两个名字、五个占位符；末尾“部署之后才有”的三项，手册的流程不填它们。"""
    from lpcoa_deploy import upinput

    code, _, err = run_deploy_tool("init", "--coa-prefix", "coa3", "--env", "v3", "--work", str(tmp_path / "w"))
    assert code == 0, err
    text = (tmp_path / "w" / "up.env").read_text(encoding="utf-8")
    chapter = TEXT["install.md"]
    assert "把五处尖括号里的占位换成你的值，别的不动" in chapter
    live = dict(re.findall(r"^([A-Z_]+)='([^']*)'$", text, re.M))
    assert live.pop("SCL_PREFIX") == "coa3" and live.pop("LPCOA_COA_ENV") == "v3"
    assert all(value == f"<{name}>" for name, value in live.items())
    assert [row[0].strip("`") for row in table_rows(chapter, "4. 生成输入文件，填五项")] == list(live) and len(live) == 5
    # 末尾那一组：工具的标题说可以不填、接线不等它们
    assert "部署之后才有" in upinput.LATER_HEADING and "可以一直不填" in upinput.LATER_HEADING and "接着做接线" not in text
    tail = text.split(upinput.LATER_HEADING, 1)[1]
    later = re.findall(r"^#([A-Z_]+)='<", tail, re.M)
    assert later == [key.name for key in upinput.LATER] and len(later) == 3
    # 手册只留一条路：这三项只为可选的读数据冒烟，主线各章不让人填，附录 A 的变量总表里查得到
    assert not [name for name in later for chapter_name in MAIN_LINE if name in TEXT[chapter_name]]
    assert all(f"`{name}`" in TEXT["appendix-a-variables.md"] for name in later)


def test_the_command_that_stops_the_build_host_is_the_one_the_tool_prints() -> None:
    """常见问题里关构建主机的那一条，和两条命令停下时自己打出来的是同一条（账户号在运行时才知道，这里是占位符）。"""
    from lpcoa_deploy import store, upgrade

    [written] = [line for line in shell_lines(TEXT[FAQ]) if "buildhost.py stop" in line]
    said = upgrade.buildhost_left_running(store.Location("coa3", "v3", "cn-northwest-1"), "lpcoa", None)
    assert said.splitlines()[-1].strip() == written
    # 手册解释配置名为什么写在前面，工具也说了同一件事
    section = TEXT[FAQ].split("### 命令停在半路，构建主机怎么关\n", 1)[1].split("\n### ", 1)[0]
    assert "没有 `--profile` 选项" in section and "没有 --profile" in said and "在计费" in section and "在计费" in said


def measured_minutes(cell: str) -> float:
    """耗时表里的一格 → 分钟。两次真实部署量到的范围（“18 到 31 分钟”“4 分 48 秒到 5 分 49 秒”“86 到 89 秒”
    “从启动到结束 43 到 63 分钟，…”）取上限；单个数（“79 秒”）就是它。"""
    upper = cell.split("，", 1)[0].rsplit("到", 1)[-1]
    whole = re.search(r"(\d+) 分(?:钟)?(?: (\d+) 秒)?", upper)
    if whole:
        return int(whole.group(1)) + int(whole.group(2) or 0) / 60
    return int(re.search(r"(\d+) 秒", upper).group(1)) / 60


def test_the_plan_s_times_cover_what_the_real_run_took() -> None:
    """``up --plan`` 给的预计耗时不比常见问题的耗时表里真实部署量到的少：“a–b”含着它，“约 N”差不出两成，单个数是上限。"""
    from lpcoa_deploy import up

    estimates = {spec.id: spec.minutes for spec in up.SPECS if spec.minutes}
    rows = table_rows(TEXT[FAQ], "部署每一步要多久")
    compared = []
    for step, _what, cell in rows:
        step = step.strip("`")
        assert step in {spec.id for spec in up.SPECS}, step
        if step not in estimates:
            continue
        took, said = measured_minutes(cell), estimates[step]
        about = re.match(r"约 (\d+)", said)
        if about:
            assert abs(took - int(about.group(1))) <= 0.2 * int(about.group(1)), f"{step}：--plan 说{said} 分，真实 {cell}"
        else:
            assert took <= int(re.findall(r"\d+", said)[-1]), f"{step}：--plan 说 {said} 分，真实 {cell}"
        compared.append(step)
    assert len(compared) >= 9 and {"send-bundle", "coa-phase-1", "coa-diff", "coa-phase-2", "launchpad-apply"} <= set(compared)
    assert measured_minutes("79 秒") < 2 and measured_minutes("4 分 11 秒") > 4 and measured_minutes("2 到 6 分钟，看链路") == 6
    assert measured_minutes("从启动到结束 43 到 63 分钟，大部分与上一步重叠") == 63 and measured_minutes("86 到 89 秒") == 89 / 60
    assert round(measured_minutes("4 分 48 秒到 5 分 49 秒"), 2) == 5.82


RE_PREFLIGHT_PROSE = re.compile(r"`(pre|post) ([0-9][a-z]?|p)`")
RE_PREFLIGHT = re.compile(r"lpcoa-preflight (pre|post)\s+([0-9a-z]+)\b|lpcoa-preflight validate [^\n#]*--step ([0-9a-z]+)(?: --phase (pre|post))?")


def preflight_uses() -> list[tuple[str, str, str]]:
    uses = []
    for name, text in TEXT.items():
        for phase, step, validated, validated_phase in RE_PREFLIGHT.findall(text):
            uses.append((name, phase or validated_phase or "validate", step or validated))
        uses.extend((name, phase, step) for phase, step in RE_PREFLIGHT_PROSE.findall(text))
    return uses


def test_preflight_commands_name_steps_that_have_that_check() -> None:
    wrong = sorted({
        f"{name}: {phase} {step}" for name, phase, step in preflight_uses()
        if "<" not in step and (step not in steps.BY_ID or (phase in ("pre", "post") and getattr(steps.BY_ID[step], phase) is None))
    })
    assert not wrong, wrong
    assert RE_PREFLIGHT.findall("integration/deploy/lpcoa-preflight post 4b --env-file x") == [("post", "4b", "", "")]


WIRING_TOOL = "integration/scripts/coa-wiring"
#: 接线工具的命令里，占位符按它前面的选项换成过得了解析器的假值。
DUMMY = {
    "--principal": "11111111-2222-4333-8444-555555555555", "--namespace-id": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
    "--unpinned-namespace-id": "ffffffff-0000-4111-8222-333333333333", "--confirm-target-id": "TARGET0001",
    "--runtime-arn": "arn:aws-cn:bedrock-agentcore:cn-northwest-1:000000000000:runtime/coa3_v3_mcp_svc_launchpad-AbCdEf1234",
    "--console-url": "https://198.51.100.7:8443", "--console-ca-file": "/tmp/outside/entry-ca.pem",
    "--idp-issuer": "https://198.51.100.8:8443/idp/realms/platform", "--fixture": "/tmp/outside/granted-fixture.json",
    "--user-login": "smoke-analyst", "--user-password-parameter": "smoke-analyst-password-v3",
}


def wiring_commands() -> list[tuple[str, list[str]]]:
    found = []
    for name, text in TEXT.items():
        for line in shell_lines(text):
            if not line.startswith((WIRING_TOOL + " ", "./coa-wiring ")):
                continue
            argv: list[str] = []
            for word in shlex.split(re.sub(r"<[^<>\n]*>", "PLACEHOLDER", line.split("  #")[0]))[1:]:
                argv.append(DUMMY[argv[-1]] if word == "PLACEHOLDER" and argv and argv[-1] in DUMMY else word)
            found.append((name, argv))
    return found


def test_every_wiring_command_of_the_guide_parses() -> None:
    parser = wiring_cli.build_parser()
    for name, argv in wiring_commands():
        try:
            with contextlib.redirect_stderr(io.StringIO()) as said:
                parser.parse_args(argv)
        except SystemExit:
            pytest.fail(f"{name}：coa-wiring {' '.join(argv)} 过不了解析器：{said.getvalue().strip().splitlines()[-1]}")


RE_ACTION = re.compile(r"""["']?action["']?\s*:\s*["']([a-z-]+)["']""")


def test_every_identity_provider_action_exists() -> None:
    known = "".join(path.read_text(encoding="utf-8") for path in (REPO / "coa/idp/init").glob("*.py"))
    actions = {action for text in TEXT.values() for action in RE_ACTION.findall(text)}
    prose = {action for text in TEXT.values() for action in re.findall(r"`((?:add|remove|delete|disable|enable|rotate|set|list|get)-[a-z-]+)`", text)}
    # 正文里用操作名指代码块里的某一条 aws 命令（`get-caller-identity` 那一条）：那是 AWS 的操作名，不是管理函数的动作
    aws_operations = {line.split()[2] for text in TEXT.values() for line in shell_lines(text) if RE_AWS.match(line)}
    missing = sorted(action for action in (actions | prose) - aws_operations if f'"{action}"' not in known)
    assert not missing, f"身份源的管理函数没有这些动作：{missing}"


# ---- aws 命令：配置名和区域 --------------------------------------------------------------------------------------

#: 一条 aws 命令：服务名加操作名。``aws configure`` 不算，它是建配置名的那一条。
RE_AWS = re.compile(r"(?<![\w/-])aws (?!configure\b)[a-z0-9-]+ [a-z0-9-]+")
UPGRADE_LISTS = sorted((REPO / "integration" / "deploy" / "upgrades").glob("*.json"))
FRONT_PAGE = REPO / "README.md"


def aws_commands_typed(markdown: str) -> list[str]:
    """文档里要敲的 aws 命令：代码块里以 aws 开头的行，和正文里的行内代码（只有服务名和操作名的是提到它，不算）。"""
    typed = [line for line in shell_lines(markdown) if RE_AWS.match(line)]
    prose = re.sub(r"```.*?```", "", markdown, flags=re.S)
    typed += [span for span in re.findall(r"`(aws [^`\n]+)`", prose) if RE_AWS.match(span) and len(span.split()) > 3]
    return typed


def aws_commands_of_a_list(text: str) -> list[tuple[bool, str]]:
    """升级清单的文字里的 aws 命令，到中文的句读为止：（是不是写明在主机上敲的，命令）。只有服务名和操作名的不算。"""
    found = []
    for match in RE_AWS.finditer(text):
        command = re.split(r"[，。；）\n]", text[match.start():], maxsplit=1)[0]
        if len(command.split()) > 3:
            found.append(("主机上" in text[max(0, match.start() - 6):match.start()], command))
    return found


def without_both(commands: list[str]) -> list[str]:
    return [command for command in commands if "--region" not in command.split() or "--profile" not in command.split()]


def test_every_aws_command_names_the_profile_and_the_region() -> None:
    """手册、首页和升级清单里要敲的 aws 命令都带 ``--profile`` 和 ``--region``。

    操作机的环境里另有区域变量时，不带的命令会连到别的区域去。主机上敲的命令用主机的角色，没有配置名，只要求区域。
    """
    wrong = {name: without_both(aws_commands_typed(text)) for name, text in TEXT.items()}
    wrong["首页"] = without_both(aws_commands_typed(FRONT_PAGE.read_text(encoding="utf-8")))
    for path in UPGRADE_LISTS:
        commands = aws_commands_of_a_list(path.read_text(encoding="utf-8"))
        wrong[path.name] = without_both([command for on_host, command in commands if not on_host])
        wrong[path.name] += [command for on_host, command in commands if on_host and "--region" not in command.split()]
    assert {name: found for name, found in wrong.items() if found} == {}
    # 检查自己是活的：手册里确实有这样的命令；少一个参数的它认得出来（下一条）。清单这一半在一份清单也不带的检出里
    # 是空的（第一个公开版本就是这样），所以这里不要求清单里有 aws 命令
    assert sum(len(aws_commands_typed(text)) for text in TEXT.values()) > 40


def test_the_profile_and_region_rule() -> None:
    page = "先敲：\n\n```sh\naws sts get-caller-identity --profile lpcoa\naws configure --profile lpcoa\n```\n\n`aws lambda invoke` 照样返回 200；用 `aws s3 ls --region cn-northwest-1` 看。\n"
    assert without_both(aws_commands_typed(page)) == ["aws sts get-caller-identity --profile lpcoa", "aws s3 ls --region cn-northwest-1"]
    listed = aws_commands_of_a_list("先 aws ssm get-parameter --name /a/b --profile <配置名>，再在主机上 aws s3 cp s3://x - 仍然打得出；实在不行 aws ec2 start-instances。")
    assert listed == [(False, "aws ssm get-parameter --name /a/b --profile <配置名>"), (True, "aws s3 cp s3://x - 仍然打得出")]
    assert aws_commands_of_a_list("在控制台主机上 aws s3 cp s3://x - --region <区域> 打出一行") == [(True, "aws s3 cp s3://x - --region <区域> 打出一行")]


# ---- 链接 ---------------------------------------------------------------------------------------------------------

RE_LINK = re.compile(r"(?<!!)\[[^\]\n]+\]\(([^)\s]+)\)")
RE_HEADING = re.compile(r"^#{1,6} +(.+?) *$", re.M)


def slug(heading: str) -> str:
    """GitHub 给标题生成锚点的规则：小写；只留字母、数字、连字符、下划线和空格；空格变连字符。"""
    text = re.sub(r"`", "", heading).strip().lower()
    return re.sub(r"[^\w\- ]", "", text).replace(" ", "-")


def anchors(text: str) -> set[str]:
    without_code = re.sub(r"```.*?```", "", text, flags=re.S)
    seen: dict[str, int] = {}
    found = set()
    for heading in RE_HEADING.findall(without_code):
        base = slug(heading)
        count = seen.get(base, 0)
        seen[base] = count + 1
        found.add(base if count == 0 else f"{base}-{count}")
    return found


ANCHORS = {name: anchors(text) for name, text in TEXT.items()}


@pytest.mark.parametrize("name", sorted(TEXT))
def test_links_inside_the_guide_resolve(name: str) -> None:
    broken = []
    for target in RE_LINK.findall(re.sub(r"```.*?```", "", TEXT[name], flags=re.S)):
        if re.match(r"[a-z]+://", target):
            continue
        file, _, anchor = target.partition("#")
        file = file or name
        if file not in TEXT:
            if not (GUIDE / file).exists():
                broken.append(target)
            continue
        if anchor and anchor not in ANCHORS[file]:
            broken.append(target)
    assert not broken, f"{name} 里指不到的链接：{broken}"


def test_the_faq_entries_the_teardown_script_names_exist() -> None:
    """destroy.sh 停下时用引号说出常见问题里的标题：那一条得在。"""
    script = (REPO / "coa" / "scripts" / "destroy.sh").read_text(encoding="utf-8")
    named = set(re.findall(r'See \\"([^"\\]+)\\" in(?:"\n\s*err ")?\s*docs/deployment-guide/faq\.md', script))
    assert named == {"destroy.sh 说联邦目录删不掉"}
    assert named <= set(headings_of(TEXT[FAQ], 3))


def test_the_slug_rule() -> None:
    assert slug("步骤 5：COA 阶段一（网络、身份源和入口）") == "步骤-5coa-阶段一网络身份源和入口"
    assert slug("1.3 每次打开新终端") == "13-每次打开新终端"
    assert slug("内置应急管理员 `local-admin`") == "内置应急管理员-local-admin"
    assert anchors("## 改了什么\n\n## 改了什么\n") == {"改了什么", "改了什么-1"}


def test_the_contents_page_lists_every_file() -> None:
    linked = {target.partition("#")[0] for target in RE_LINK.findall(TEXT["README.md"])}
    assert sorted(set(TEXT) - {"README.md"} - linked) == []


# ---- 写法 ---------------------------------------------------------------------------------------------------------

NON_INCLUSIVE = r"白名单|黑名单|whitelist|blacklist|\bmaster\b|\bslave\b"


@pytest.mark.parametrize("name", sorted(TEXT))
def test_wording(name: str) -> None:
    text = TEXT[name]
    assert not re.findall(NON_INCLUSIVE, text, flags=re.I), name
    # 手册里不留“未经实际环境验证”这类标注：只有代码依据的步骤照代码写成确定的步骤
    assert not re.findall(r"〔[^〕]*〕", text) and "未经实际环境验证" not in text, name
    hedges = re.findall(r"可能|也许|大概|一般|通常|视情况|建议|未验证|没验证|多半|几乎|估计", re.sub(r"```.*?```", "", text, flags=re.S))
    assert not hedges, f"{name}：手册里每一句都是确定的，不写 {sorted(set(hedges))}"


def test_every_chapter_says_what_it_is_for() -> None:
    """每个文件在标题之后、第一个二级标题之前有一段说明。"""
    for name, text in TEXT.items():
        head = text.split("\n## ", 1)[0]
        lines = [line for line in head.splitlines()[1:] if line.strip()]
        assert lines and len("".join(lines)) > 40, name
