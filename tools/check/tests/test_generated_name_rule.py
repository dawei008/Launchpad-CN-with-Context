"""常设扫描里"平台生成的资源名"这一条：<名字>-<10 位随机串>。

这里的后缀是拿几截拼出来的：文件里不出现任何一个完整的、像真的后缀。
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

CHECK = pathlib.Path(__file__).resolve().parents[1]
SCAN = CHECK / "scan-sensitive.py"

sys.path.insert(0, str(CHECK))
import sensitive_rules as R  # noqa: E402

MIXED = "q7Lm" + "Z2xR" + "t9"        # 大小写混着、带数字：base62 的样子
LOWER = "k5ya" + "wqmm" + "u6"        # 小写加数字，数字夹在中间
UPPER = "Q7LM" + "Z2XR" + "T9"


@pytest.mark.parametrize("suffix", [MIXED, LOWER, UPPER])
def test_a_random_looking_suffix_is_one(suffix):
    assert R.looks_generated_suffix(suffix)


@pytest.mark.parametrize("suffix", [
    "AbCdEf1234", "AbCd123456", "AbCdEf0123", "ZyXwVu9876", "abc1234567", "EXAMPLE001",   # 约定的假后缀
    "target0001", "candidate0", "second0001", "256withrsa",                               # 一个词加一个数
    "a1b2c3d4e5", "k1l2m3n4o5",                                                           # 逐个交替
    "6f74686572", "e12df09adf",                                                           # 十六进制的一截
    "abcdefghij", "0123456789", "aaaaaaaaa1", "exampleid0", "testvalue7",                 # 没数字 / 没字母 / 字样
])
def test_a_made_up_suffix_is_not(suffix):
    assert not R.looks_generated_suffix(suffix)


@pytest.mark.parametrize("text", [
    f'resource_id="hr_assistant-{MIXED}"',
    f"/aws/bedrock-agentcore/runtimes/kb_agent_ab12cd-{MIXED}-DEFAULT",       # 后面跟着端点名
    f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:000000000000:runtime/sales_bot-{MIXED}",
    f"https://launchpad-gw-{LOWER}.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp",
    f"tool `product-docs-{LOWER}___Retrieve`",                                # 网关工具的全名
    f"*2fruntimes*2fkb_agent-{MIXED}-DEFAULT",                                # 控制台地址里编码过的日志组
])
def test_a_generated_name_is_found_where_it_stands(text):
    [(pos, suffix)] = R.generated_names(text)
    assert suffix in (MIXED, LOWER) and text[pos:pos + 10] == suffix


@pytest.mark.parametrize("text", [
    'resource_id="hr_assistant-AbCdEf1234"',
    f"{MIXED}",                                           # 前面没有 <名字>-
    f"x {MIXED} y",
    f"name-{MIXED}more",                                  # 后面还有字母数字：不是 10 位的后缀
    f"name-{MIXED}_part",                                 # 后面是一个下划线
    f"}}-{MIXED}",                                        # 连字符前面不是名字
    "see types-" + "s3" + "transfer",                     # 形状相同的包名由放行名单管，这里只看规则：它确实像
])
def test_what_is_not_a_generated_name(text):
    found = list(R.generated_names(text))
    if "transfer" in text:
        assert [s for _p, s in found] == ["s3" + "transfer"]   # 规则认不出它是包名：放行名单里有它
    else:
        assert found == []


def test_a_long_encoded_run_is_not_a_name():
    blob = "_".join(["Zx9-" + MIXED] * 12)                # 一整串超过 80 个字符的编码数据
    assert len(blob) > R.GENERATED_NAME_MAX and list(R.generated_names(blob)) == []
    assert len(list(R.generated_names(f"a-{MIXED} b-{MIXED}"))) == 2


# ---- 扫描入口：在一次性仓库上 ----

@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def scan(root: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    return subprocess.run([sys.executable, str(SCAN), *args], cwd=root, capture_output=True, text=True)


def test_the_scan_fails_on_a_generated_name_and_never_prints_it(tree):
    (tree / "test_agent.py").write_text(f'AGENT = "hr_assistant-{MIXED}"\n', encoding="utf-8")
    result = scan(tree, "--show-context")
    assert result.returncode == 1
    assert "资源标识与主机名" in result.stdout and "name#" in result.stdout
    assert MIXED not in result.stdout + result.stderr


def test_the_scan_passes_on_the_made_up_suffixes(tree):
    (tree / "test_agent.py").write_text(
        'AGENT = "hr_assistant-AbCdEf1234"\nGATEWAY = "launchpad-gw-abc1234567"\n', encoding="utf-8")
    result = scan(tree)
    assert result.returncode == 0, result.stdout


def test_an_allowlisted_suffix_passes(tree, tmp_path):
    (tree / "NOTICE").write_text(f"name-{LOWER}\n", encoding="utf-8")
    allow = tmp_path / "allow.tsv"
    allow.write_text(f"resource-id\t{LOWER}\t测试：编的\n", encoding="utf-8")
    assert scan(tree).returncode == 1
    assert scan(tree, "--allowlist", str(allow)).returncode == 0
