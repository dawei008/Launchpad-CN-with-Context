"""常设扫描里“主机名”这一条：一套真实部署的域名不该进仓库。

这里的域名是拿几截拼出来的：文件里不出现任何一个完整的、像真的域名。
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

REAL = "console." + "juniper" + "works" + ".top"       # 最后一段也是个普通单词的
SURE = "portal." + "juniper" + "works" + ".com"        # 最后一段是确定的顶级域
PUBLIC = "git" + "hub" + ".com"


def found(text: str, prose: bool = False) -> list[str]:
    return [host for _pos, host in R.hosts(text, prose)]


@pytest.mark.parametrize("text", [
    f"访问域名将调整为 https://{REAL}。",
    f'LINK = "https://{REAL}/path?x=1"',
    f"wss://user:secret@{REAL}:8443/socket",
])
def test_the_host_of_a_url_is_found(text):
    assert found(text) == [REAL]


def test_a_bare_host_with_a_certain_top_level_domain_is_found_anywhere():
    assert found(f"host = {SURE!r}") == [SURE]
    assert found(f"到 {SURE} 上看") == [SURE]


def test_a_bare_host_whose_last_label_is_also_a_word_counts_in_a_quoted_place_of_a_document_only():
    assert found(f"新域名是 `{REAL}`。", prose=True) == [REAL]
    assert found(f"新域名是 `{REAL}`。") == []                       # 代码和数据里不认：那里它多半是属性或键


@pytest.mark.parametrize("text, prose", [
    ("const top = rect.top; self.app.live = options.store", False),               # 属性
    ('t("v2.nav.online"); t("v2.compare.live")', False),                          # 文案的键，在代码里
    ("import com.amazon.bedrock.agentcore.common.Thing", True),                   # 包名
    ("cn.com.amazonaws.cn-northwest-1.transcribe", True),                         # VPC 端点的服务名
    ("https://a1b2c3d4e5.execute-api.{region}.amazonaws.com.cn/prod", True),      # 拼到一半的名字
    ("http://10.0.113.10:8000/api and http://backend:8000", True),                # 地址、内网的单词
    ("requirements.in, common.json, App.tsx", True),                              # 文件名
    ("https://exa^mple.com", True),                                               # 故意写坏的网址
])
def test_what_is_not_a_host(text, prose):
    assert [host for host in found(text, prose) if not R.host_is_not_real(host)] == []


@pytest.mark.parametrize("host", [
    "example.com", "console.example.org", "corp.com", "login.corp.com", "x.com", "evil.com",
])
def test_a_reserved_or_made_up_name_is_not_a_real_host(host):
    assert R.host_is_not_real(host)


@pytest.mark.parametrize("host", ["login.example" + ".cn", "acme-corp" + ".com", "api.other-host" + ".com",
                                  "idp.public-example" + ".com"])
def test_a_made_up_name_somebody_could_register_is_looked_at(host):
    """Only the reserved names and the few made-up companies upstream's own tests use are let through by shape:
    a new example is written under a reserved name (``api.other-host.example``)."""
    assert not R.host_is_not_real(host)


def test_the_reserved_top_level_domains_are_not_looked_at():
    assert found("https://idp.example/realms/x http://gw.test https://nope.invalid http://coa.local") == []


def test_the_allowlist_passes_a_site_and_what_is_under_it_and_nothing_that_only_ends_alike():
    allowed = {PUBLIC}
    assert R.host_allowed(PUBLIC, allowed) and R.host_allowed("api." + PUBLIC, allowed)
    assert not R.host_allowed("not" + PUBLIC, allowed)
    assert not R.host_is_not_real(REAL) and not R.host_allowed(REAL, allowed)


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


def test_the_scan_fails_on_a_real_host_and_never_prints_it(tree):
    (tree / "notices.json").write_text(f'[{{"body": "访问域名将调整为 https://{REAL}。"}}]\n', encoding="utf-8")
    result = scan(tree, "--show-context")
    assert result.returncode == 1
    assert "主机名" in result.stdout and "host#" in result.stdout
    assert REAL not in result.stdout + result.stderr


def test_the_scan_passes_on_reserved_names_and_on_the_public_sites_of_the_repositorys_own_list(tree):
    (tree / "README.md").write_text(
        f"克隆 https://{PUBLIC}/owner/repo.git，文档在 https://docs.aws.amazon.com/ 。示例：https://console.example.org\n",
        encoding="utf-8")
    result = scan(tree)
    assert result.returncode == 0, result.stdout


def test_a_host_passes_once_it_is_on_the_list_given(tree, tmp_path):
    (tree / "NOTICE").write_text(f"see https://{SURE}/licence\n", encoding="utf-8")
    allow = tmp_path / "allow.tsv"
    allow.write_text("host\t" + SURE.split(".", 1)[1] + "\t测试：编的\n", encoding="utf-8")
    assert scan(tree).returncode == 1
    assert scan(tree, "--allowlist", str(allow)).returncode == 0
