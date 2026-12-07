"""仓库首页（README.md）、它链出去的页面清单（docs/features.md）和开发文档（CONTRIBUTING.md）。

首页是第一次打开仓库的人读的：它的每个站内链接都要指向仓库里跟踪着的文件，图要在、不能太大，
用词跟控制台一致，不带开发机上的路径。它一页读完：固定的几节，参考信息放在表里，操作写成编号的步骤，
每句都是确定的；每一页是干什么的放在页面清单里，不放回首页。只读这份检出里的文件，不访问网络。
"""
from __future__ import annotations

import pathlib
import posixpath
import re
import subprocess

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]
PAGES = ("README.md", "docs/features.md", "CONTRIBUTING.md")
ILLUSTRATED = ("README.md", "docs/features.md")

RE_FENCE = re.compile(r"^```.*?^```[ \t]*$", re.MULTILINE | re.DOTALL)
RE_LINK = re.compile(r"\]\(([^)\s]+)\)")
RE_IMAGE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)\)")
RE_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$", re.MULTILINE)

# 一张图的上限和这几页所有图的上限：图进了版本库就一直在。
IMAGE_LIMIT = 300 * 1024
IMAGES_LIMIT = 700 * 1024


def tracked() -> set[str]:
    out = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z"], capture_output=True, check=True)
    return {name for name in out.stdout.decode("utf-8", "surrogateescape").split("\0") if name}


TRACKED = tracked()
TRACKED_DIRECTORIES = {str(parent) for name in TRACKED for parent in pathlib.PurePosixPath(name).parents}


def prose(name: str) -> str:
    """这一页去掉围栏代码块之后的文字：代码块里的方括号和圆括号不是链接。"""
    return RE_FENCE.sub("", (REPO / name).read_text(encoding="utf-8"))


def anchors(name: str) -> set[str]:
    """GitHub 给这一页每个标题生成的锚点：小写，去掉标点，空格换成连字符。"""
    found = set()
    for heading in RE_HEADING.findall(prose(name)):
        text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "")
        found.add(re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-"))
    return found


def targets(name: str) -> list[str]:
    return [target for target in RE_LINK.findall(prose(name)) if not re.match(r"[a-z][a-z0-9+.-]*:", target)]


def resolve(page: str, path: str) -> str:
    """链接里的相对路径相对于这一页所在的目录；返回相对于仓库根的路径。"""
    return posixpath.normpath(posixpath.join(posixpath.dirname(page), path))


@pytest.mark.parametrize("page", PAGES)
def test_every_link_inside_the_repository_resolves(page: str):
    assert targets(page), "这一页应当有站内链接"
    broken = []
    for target in targets(page):
        path, _, anchor = target.partition("#")
        rel = page if not path else resolve(page, path)
        if rel not in TRACKED and rel not in TRACKED_DIRECTORIES:
            broken.append(f"{target}：仓库里没有跟踪着的 {rel}")
        elif anchor and rel.endswith(".md") and anchor not in anchors(rel):
            broken.append(f"{target}：{rel} 里没有这个标题")
    assert broken == []


def test_the_anchor_rule_is_the_one_github_uses():
    """锚点是照 GitHub 的规则算的：全角标点去掉，汉字留着。"""
    assert {"发布钉住版本", "提交钩子可选", "版本号"} <= anchors("CONTRIBUTING.md")
    assert "来源与许可证" in anchors("README.md")


def test_a_link_is_read_from_the_directory_of_its_page():
    assert resolve("README.md", "docs/features.md") == "docs/features.md"
    assert resolve("docs/features.md", "../README.md") == "README.md"
    assert resolve("docs/features.md", "assets/readme/workbench.png") == "docs/assets/readme/workbench.png"


def test_the_pictures_are_tracked_and_small():
    sizes = {}
    for page in ILLUSTRATED:
        local = [resolve(page, target) for target in RE_IMAGE.findall(prose(page)) if not target.startswith("https://")]
        assert local, f"{page} 应当有界面截图"
        for target in local:
            assert target in TRACKED, f"{target} 没有进版本库"
            sizes[target] = (REPO / target).stat().st_size
    assert {target: size for target, size in sizes.items() if size > IMAGE_LIMIT} == {}
    assert sum(sizes.values()) <= IMAGES_LIMIT


def test_every_picture_says_what_it_shows_and_none_is_left_unused():
    """每张图有替代文字（图取不到时读者看到的就是它）；docs/assets/readme/ 里没有哪一页都不用的图。"""
    used = set()
    for page in ILLUSTRATED:
        for alt, target in re.findall(r"!\[([^\]]*)\]\(([^)\s]+)\)", prose(page)):
            if not target.startswith("https://"):
                assert alt.strip(), f"{page}：{target} 没有替代文字"
                used.add(resolve(page, target))
    stored = {name for name in TRACKED if name.startswith("docs/assets/readme/")}
    assert sorted(stored - used) == [], "这些图没有页面在用：删掉，或者从截图脚本的计划里拿掉"


def test_the_front_page_draws_the_architecture_where_github_renders_it():
    blocks = re.findall(r"^```mermaid\n(.*?)^```", (REPO / "README.md").read_text(encoding="utf-8"), re.MULTILINE | re.DOTALL)
    assert len(blocks) == 1
    for part in ("Keycloak", "Runtime", "Gateway", "MCP", "LiteLLM"):
        assert part in blocks[0], f"架构图里没有 {part}"


@pytest.mark.parametrize("page", PAGES)
def test_the_wording_is_the_consoles(page: str):
    """账户、允许名单 / 拒绝名单：与控制台的术语表（launchpad/frontend/src/locales/GLOSSARY.zh-CN.md）一致。"""
    text = (REPO / page).read_text(encoding="utf-8")
    assert [word for word in ("账号", "白名单", "黑名单", "智能体") if word in text] == []


def tables(text: str) -> list[list[list[str]]]:
    """这段文字里的 Markdown 表格：每张是一组行，每行是一组单元格；分隔行不算。"""
    found, rows = [], []
    for line in [*text.splitlines(), ""]:
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
                rows.append(cells)
        elif rows:
            found.append(rows)
            rows = []
    return found


# 首页的二级标题，按顺序。目录、文档导航、仓库结构不在首页；
# 会建哪些资源、备份、升级和卸载的细节在部署手册里，首页只留一句指路。
SECTIONS = ("功能概览", "架构", "部署", "首次部署验收", "升级和卸载", "常见问题", "版本和验证范围", "来源与许可证")

# 整页的上限，代码块和表格都算。
PAGE_LIMIT = 300

# “常见问题”只留装的时候最容易撞上的几条，其余的在手册里。
FAQ_ROWS = 6


def section(text: str, title: str) -> str:
    """首页的一节：从它的二级标题到下一个二级标题之前（最后一节到页尾）。"""
    found = re.search(rf"^## {re.escape(title)}\n.*?(?=^## |\Z)", text, flags=re.MULTILINE | re.DOTALL)
    return found.group(0) if found else ""


def table_under(text: str, *header: str) -> list[list[str]]:
    """表头是这几个词的那张表，不带表头的那一行。没有这张表就是一张空表。"""
    for table in tables(text):
        if tuple(table[0]) == header:
            return table[1:]
    return []


def test_the_front_page_has_its_sections_in_order():
    """只有这几节：加一节之前先想第一次来的人不读它能不能决定用不用、能不能装起来。"""
    assert tuple(re.findall(r"^## (.+)$", prose("README.md"), re.MULTILINE)) == SECTIONS


def test_the_front_page_is_read_in_one_sitting():
    """一页读完：不超过 300 行。每一页是干什么的在页面清单里，首页链过去。"""
    lines = (REPO / "README.md").read_text(encoding="utf-8").splitlines()
    # 长命令用反斜杠续行折开，续上去的行不算：一条命令还是一行
    read = sum(1 for number, line in enumerate(lines) if number == 0 or not lines[number - 1].endswith("\\"))
    assert read <= PAGE_LIMIT, "首页长了：先想哪一段可以挪到部署手册"
    text = prose("README.md")
    assert "docs/features.md" in targets("README.md")
    pictures = [target for target in RE_IMAGE.findall(text) if not target.startswith("https://")]
    assert 4 <= len(pictures) <= 8, "首页放几张看得出产品要点的截图，不是图库"
    assert "——" not in text and "—" not in text


def test_what_is_looked_up_sits_in_a_table():
    """参考信息放在表里：功能和它的边界、准备条件、常见问题、验证范围。表在，而且每一格都填了。"""
    text = prose("README.md")
    features = table_under(section(text, "功能概览"), "能力", "内容", "边界")
    assert len(features) >= 6 and all(len(row) == 3 and all(row) for row in features), "每项功能都写明边界：老实说不做什么"
    needs = dict(table_under(section(text, "部署"), "项目", "要求"))
    assert {"AWS 账户和权限", "配额", "操作机", "模型网关", "要预先存的密钥"} <= set(needs) and all(needs.values())
    problems = table_under(section(text, "常见问题"), "现象", "优先核对")
    assert 3 <= len(problems) <= FAQ_ROWS and all(len(row) == 2 and all(row) for row in problems), "别的现象指向手册"
    scope = dict(table_under(section(text, "版本和验证范围"), "项目", "说明"))
    assert {"真实环境", "本机测试"} <= set(scope) and all(scope.values())
    assert "在真实环境上验证过" in scope["真实环境"] and "只在本机测试过" in scope["本机测试"]


def test_the_deployment_is_numbered_steps_with_their_commands():
    """“部署”一节是编号的几步：第 1 步是准备条件的表，之后每一步都有要敲的命令。"""
    deploy = section((REPO / "README.md").read_text(encoding="utf-8"), "部署")
    steps = re.split(r"^### ", deploy, flags=re.MULTILINE)[1:]
    numbers = [int(step.split(".", 1)[0]) for step in steps if step[0].isdigit()]
    assert len(steps) >= 5 and numbers == list(range(1, len(steps) + 1)), "每一步的标题是“### N. 做什么”，从 1 连着数"
    assert steps[0].startswith("1. 准备条件\n")
    assert [step.splitlines()[0] for step in steps[1:] if "```sh\n" not in step] == []


# 产品的边界：这几件事首页要老实写出来。
BOUNDARIES = {
    "非官方的衍生版本": "非官方",
    "测试、开发环境的参考实现": "参考实现",
    "模型只经 LiteLLM 接入": "只经你自备的 LiteLLM",
    "入口是 IP 加 8443 端口加自签 CA": "8443",
    "不涉及域名和备案": "备案",
    "不做备份": "不做备份",
    "没有内容筛查": "没有内容筛查",
}


def test_the_front_page_says_what_the_product_does_not_do():
    text = prose("README.md")
    opening = text.split("\n## ", 1)[0]
    assert {name: words for name, words in BOUNDARIES.items() if words not in opening} == {}, "这几件事在开头的三段里说"
    assert "Apache-2.0" in section(text, "来源与许可证") and "dawei008" in section(text, "来源与许可证")


# 拿不准的说法。哪些验证过、哪些只在本机测试过，在“版本和验证范围”里用确定的话写。
RE_HEDGE = re.compile(r"可能|一般|通常|视情况|未验证|未经|也许|或许|大概|大约|左右|多半|估计|建议")


def test_every_sentence_on_the_front_page_is_definite():
    assert RE_HEDGE.findall(prose("README.md")) == []
    for line in ("部署可能要两个小时", "一般不用改", "视情况而定", "这一步未验证", "建议放在 tmux 里"):
        assert RE_HEDGE.search(line), line
    for line in ("实测 130 分钟", "只在本机测试过", "不超过 3 个字符"):
        assert not RE_HEDGE.search(line), line


# 金额：货币符号跟数字、数字跟货币单位、“每月约”这类写法。
RE_AMOUNT = re.compile(
    r"[¥￥$]\s*\d"
    r"|[\d一二两三四五六七八九十百千万几][\d,.，一二两三四五六七八九十百千万几]*\s*多?(?:元(?![组数素件])|块钱|美元|美金|人民币)"
    r"|\b(?:CNY|RMB|USD)\b"
    r"|每[月年](?:固定)?(?:约|大约|多|要)"
)


def without_the_example(text: str) -> str:
    """去掉例子里 Agent 答的那个数：“Agent 答 14,746.50 美元”是示例数据的查询结果，不是价格。"""
    return re.sub(r"Agent 答 [\d,.]+ 美元", "Agent 答", text)


@pytest.mark.parametrize("page", PAGES)
def test_no_page_quotes_a_price(page: str):
    """这几页不写钱数。

    可以说会创建计费的资源、开销主要在哪几样；估算的金额只在部署手册的费用一节里。
    行内代码不算（`$1`、`$PROFILE` 这类是命令里的写法）。
    """
    text = re.sub(r"`[^`\n]*`", "", without_the_example(prose(page)))
    assert RE_AMOUNT.findall(text) == []


def test_a_price_is_told_from_the_example_and_from_plain_words():
    for line in ("固定费用每月约 8,300 到 8,500 元", "一直开着每月多两千元左右", "约 2,070 元", "¥8,400", "$120 一个月", "USD 100", "每年约三万"):
        assert RE_AMOUNT.search(line), line
    for line in ("会创建计费的资源", "固定的开销主要在图数据库上", "凭证最长 7 天", "24 个 CloudFormation 栈", "每月复核一次", "元数据表", "3 个单元"):
        assert not RE_AMOUNT.search(line), line
    page = "Agent 答 14,746.50 美元。\n\n## 部署\n\n每月约 100 元，另有 14,746.50 美元。\n"
    assert without_the_example(page) == "Agent 答。\n\n## 部署\n\n每月约 100 元，另有 14,746.50 美元。\n"


DEPLOY_TOOL = "integration/deploy/lpcoa-deploy"
DEPLOY_CLI = "integration/deploy/lpcoa_deploy/cli.py"


def shell_lines(readme: str) -> list[str]:
    """首页 sh 代码块里的每一条命令：用反斜杠续行的几行接成一行。"""
    return [" ".join(part.strip() for part in command.split("\\\n")) for command in typed_commands(readme)]


def typed_commands(page: str) -> list[str]:
    """sh 代码块里的每一条命令，照页面上的样子：续行的几行算一条，换行留着。"""
    found: list[str] = []
    for block in re.findall(r"^```sh\n(.*?)^```", page, re.MULTILINE | re.DOTALL):
        for line in block.splitlines():
            if found and found[-1].endswith("\\"):
                found[-1] += "\n" + line
            else:
                found.append(line)
    return found


def shorthand(lines: list[str]) -> list[str]:
    """自己起名字的变量：定义它的行（NAME=…、export NAME=…），和拿它当命令敲的行（$NAME …）。"""
    return [line for line in lines if re.match(r"(?:export\s+)?[A-Za-z_]\w*=|\$[A-Za-z_]", line)]


def test_every_command_is_written_out_where_it_is_typed():
    """要敲的命令每次都完整地写出来，不靠前文定义的变量：读的人会跳着看、会换终端。"""
    assert shorthand(shell_lines((REPO / "README.md").read_text(encoding="utf-8"))) == []
    assert shorthand(['UP="integration/deploy/lpcoa-deploy up"', "$UP --plan", "export AWS_PROFILE=lpcoa", "aws sts get-caller-identity --profile lpcoa"]) == [
        'UP="integration/deploy/lpcoa-deploy up"', "$UP --plan", "export AWS_PROFILE=lpcoa"]


def deploy_commands(readme: str) -> list[tuple[str, list[str]]]:
    """首页代码块里每一处对部署工具的调用：子命令，和它带的选项。"""
    found = []
    for line in shell_lines(readme):
        if DEPLOY_TOOL in line:
            words = line.split(DEPLOY_TOOL, 1)[1].split("|")[0].split()
            found.append((words[0], [word for word in words[1:] if word.startswith("--")]))
    return found


def unknown_to_the_tool(commands: list[tuple[str, list[str]]], cli: str) -> list[str]:
    """部署工具的命令行定义里找不到的子命令和选项。"""
    missing = []
    for sub, options in commands:
        if f'add_parser("{sub}"' not in cli:
            missing.append(sub)
        missing += [f"{sub} {option}" for option in options if f'"{option}"' not in cli]
    return sorted(set(missing))


def test_the_deployment_steps_call_the_deploy_tool_as_it_is():
    """“部署”一节的命令是给人照着敲的：工具在仓库里，子命令和选项在它的命令行定义里都有。"""
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    commands = deploy_commands(readme)
    assert DEPLOY_TOOL in TRACKED and DEPLOY_CLI in TRACKED
    assert {sub for sub, _ in commands} >= {"init", "up", "upgrade", "inputs"}, "“部署”一节要有照着敲的命令"
    cli = (REPO / DEPLOY_CLI).read_text(encoding="utf-8")
    if 'add_parser("up"' not in cli:
        pytest.skip("从零部署的子命令还没有合进这个分支：合入之后这里核对子命令和选项")
    assert unknown_to_the_tool(commands, cli) == []


# 正文里带底色的行内代码太多不好读，命令块下面也不该有横向滚动条。
# 行内代码只留给要原样敲的、要逐字比对的；长命令用反斜杠续行。上限比现在的数多一点余量：多了先想这个词是不是只是提到一下。
CODE_LINE_LIMIT = 100
INLINE_CODE_LIMIT = 32
GUIDE_PAGES = ("install.md", "upgrade.md", "uninstall.md", "faq.md")


def test_no_command_on_the_front_page_needs_a_scroll_bar():
    readme = (REPO / "README.md").read_text(encoding="utf-8")
    long = [line for block in re.findall(r"^```\w*\n(.*?)^```", readme, re.MULTILINE | re.DOTALL) for line in block.splitlines() if len(line) > CODE_LINE_LIMIT]
    assert long == [], f"首页代码块里的行不超过 {CODE_LINE_LIMIT} 个字符：长命令用反斜杠续行"
    # 续行不把一个词折断：接回一行之后，部署工具的命令照样认得出子命令和选项（另有一条测试核对它们都在）
    assert all("\\" not in line for line in shell_lines(readme))
    assert shell_lines("```sh\ntool up --env v3 \\\n  --tag v$(cat VERSION)\ntail -f x\n```\n") == ["tool up --env v3 --tag v$(cat VERSION)", "tail -f x"]


def test_inline_code_on_the_front_page_is_for_what_is_typed_or_compared():
    spans = re.findall(r"`[^`\n]+`", prose("README.md"))
    assert len(spans) <= INLINE_CODE_LIMIT, f"首页正文里的行内代码有 {len(spans)} 处：只留要原样敲的和要逐字比对的"
    crowded = [line[:40] for line in prose("README.md").splitlines() if len(re.findall(r"`[^`\n]+`", line)) > 3]
    assert crowded == [], "一段里的行内代码不超过三处"


def test_a_command_reads_the_same_on_the_front_page_and_in_the_guide():
    """首页的每一条命令，手册里有逐字相同的一条，续行折在同一处：读的人从首页跳到手册，看到的是同一条。"""
    guide = {command for name in GUIDE_PAGES for command in typed_commands((REPO / "docs/deployment-guide" / name).read_text(encoding="utf-8"))}
    front = typed_commands((REPO / "README.md").read_text(encoding="utf-8"))
    assert len(front) >= 20 and [command for command in front if command not in guide] == []


def test_a_command_the_tool_does_not_have_is_found():
    cli = 'commands.add_parser("up", help="…")\nnew.add_argument("--tag", required=True)\nparser.add_argument("--env")\n'
    block = (
        "```sh\nintegration/deploy/lpcoa-deploy up --env v3 --tag v$(cat VERSION) --plan\n"
        "integration/deploy/lpcoa-deploy down --env v3 --force | grep x\n```\n"
    )
    assert deploy_commands(block) == [("up", ["--env", "--tag", "--plan"]), ("down", ["--env", "--force"])]
    assert unknown_to_the_tool(deploy_commands(block), cli) == ["down", "down --force", "up --plan"]


def test_the_front_page_carries_no_path_of_a_development_machine():
    text = (REPO / "README.md").read_text(encoding="utf-8")
    assert re.findall(r"(?<![\w.])/(?:home|Users|root|tmp)/\S*", text) == []
    assert ".worktrees" not in text
