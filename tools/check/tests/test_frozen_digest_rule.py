"""常设扫描里"冻结名单里只存哈希的值"这一类。

用的全是编造的值和它们的哈希：真值不在仓库里，测试也不需要它。扫描在临时目录里的一次性 git 仓库上跑，
不碰这份检出，不访问网络。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

CHECK = pathlib.Path(__file__).resolve().parents[1]
REPO = CHECK.parents[1]
SCAN = CHECK / "scan-sensitive.py"
SHIPPED_LIST = REPO / "platform" / "guard" / "frozen-environments.json"

sys.path.insert(0, str(CHECK))
import sensitive_rules as R  # noqa: E402

MADE_UP = "made-up-gw-abcdefghij"          # 编的"只存哈希的值"
OTHER = "another.made_up-value-0042"       # 第二个，带 . 和 _
DIGESTS = {hashlib.sha256(value.encode()).hexdigest() for value in (MADE_UP, OTHER)}


def scanner():
    spec = importlib.util.spec_from_file_location("scan_sensitive", SCAN)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---- 规则本身 ----


def test_candidates_are_every_run_of_segments_long_enough_to_be_a_value():
    assert list(R.digest_candidates("ab-cdefgh.ij")) == ["ab-cdefgh", "ab-cdefgh.ij", "cdefgh.ij"]
    assert MADE_UP in set(R.digest_candidates(f"x_{MADE_UP}.gateway.example"))
    assert list(R.digest_candidates("short")) == []


@pytest.mark.parametrize(
    "text",
    [
        f"observed on {MADE_UP}, 2026-10-27",
        f'"gateway": "{MADE_UP}"',
        f"https://{MADE_UP}.gateway.bedrock-agentcore.cn-northwest-1.amazonaws.com.cn/mcp",   # 主机名里的一截
        f"arn:aws-cn:bedrock-agentcore:cn-northwest-1:000000000000:gateway/{MADE_UP}",        # ARN 的末段
        f"GATEWAY_ID={MADE_UP}\n",
        f"prefix_{MADE_UP}-suffix",                                                             # 带前后缀的名字
        f"/api/governance/gateways/{MADE_UP}?view=targets",
        f"see {OTHER}.",
    ],
)
def test_a_value_is_found_wherever_it_stands_as_a_whole(text):
    [value] = R.frozen_digest_values([text], DIGESTS)
    assert value in (MADE_UP, OTHER) and list(R.occurrences(text, value))


@pytest.mark.parametrize(
    "text",
    [
        "made-up-gw-abcdefghik",              # 差一个字符
        MADE_UP + "k",                        # 值是更长的一段的开头：不是它
        "x" + MADE_UP,
        MADE_UP.upper(),
        "made up gw abcdefghij",
        "",
    ],
)
def test_nothing_else_is_found(text):
    assert R.frozen_digest_values([text], DIGESTS) == set()


def test_no_digests_means_nothing_to_find_and_each_word_is_hashed_once():
    assert R.frozen_digest_values([MADE_UP], frozenset()) == set()
    assert R.frozen_digest_values([f"{MADE_UP} " * 1000, MADE_UP], DIGESTS) == {MADE_UP}


def test_occurrences_are_whole_runs_only():
    text = f"{MADE_UP} {MADE_UP}x x{MADE_UP} ({MADE_UP})"
    assert list(R.occurrences(text, MADE_UP)) == [0, text.rindex(MADE_UP)]


# ---- 扫描入口：在一次性仓库上 ----


def frozen_list(tmp_path: pathlib.Path, hashed: object = "made-up") -> pathlib.Path:
    """照现行名单的样子写一份，哈希一节换成编造的值的。``hashed=None`` 是没有这一节。"""
    data = json.loads(SHIPPED_LIST.read_text(encoding="utf-8"))
    if hashed is None:
        data.pop("hashed", None)
    else:
        data["hashed"] = {"sha256": sorted(DIGESTS)} if hashed == "made-up" else hashed
    path = tmp_path / "frozen-environments.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "tree"
    (root / "docs").mkdir(parents=True)
    (root / "src").mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    return root


def scan(tree: pathlib.Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-B", str(SCAN), *arguments], cwd=tree, capture_output=True, text=True, check=False)


def test_a_clean_tree_passes_and_says_how_many_digests_it_checked(tree, tmp_path):
    (tree / "docs" / "note.md").write_text("the gateway of the new environment is launchpad-gw-v3\n", encoding="utf-8")
    done = scan(tree, "--walk", ".", "--frozen-list", str(frozen_list(tmp_path)))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "冻结名单里只存哈希的值 2 个" in done.stdout and "通过，没有命中" in done.stdout


def test_a_value_anywhere_in_the_tree_fails_the_scan_without_being_printed(tree, tmp_path):
    (tree / "docs" / "note.md").write_text(f"observed on {MADE_UP}, 2026-10-27\n", encoding="utf-8")
    (tree / "src" / "client.py").write_text(f'URL = "https://{MADE_UP}.gateway.example/mcp"\nNAME = "{OTHER}"\n', encoding="utf-8")
    (tree / "src" / "clean.py").write_text("x = 1\n", encoding="utf-8")
    result = tmp_path / "result.json"
    done = scan(tree, "--walk", ".", "--frozen-list", str(frozen_list(tmp_path)), "--show-context", "--json", str(result))
    assert done.returncode == 1
    assert "冻结名单里的值" in done.stdout and "2 个文件" in done.stdout and "3 处（2 种）" in done.stdout
    assert "未通过，3 处命中" in done.stdout
    findings = json.loads(result.read_text(encoding="utf-8"))["findings"]["frozen-digest"]
    assert set(findings) == {"docs/note.md", "src/client.py"} and sum(findings["src/client.py"].values()) == 2
    for output in (done.stdout, done.stderr, result.read_text(encoding="utf-8")):
        assert MADE_UP not in output and OTHER not in output
    assert "‹sha256:" in done.stderr  # 命中行里值已经打码


def test_tracked_files_are_scanned_the_same_way(tree, tmp_path):
    (tree / "docs" / "note.md").write_text(f"gateway/{MADE_UP}\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(tree), "add", "docs/note.md"], check=True)
    (tree / "untracked.md").write_text("nothing\n", encoding="utf-8")
    done = scan(tree, "--frozen-list", str(frozen_list(tmp_path)))
    assert done.returncode == 1 and "docs/note.md  sha256#" in done.stdout


@pytest.mark.parametrize("entry", [MADE_UP, "sha256:" + hashlib.sha256(MADE_UP.encode()).hexdigest()[:12]])
@pytest.mark.parametrize("category", ["frozen-digest", "resource-id", "known-real"])
def test_a_hit_cannot_be_allowlisted(tree, tmp_path, category, entry):
    (tree / "docs" / "note.md").write_text(f"observed on {MADE_UP}\n", encoding="utf-8")
    allowlist = tmp_path / "allow.tsv"
    allowlist.write_text(f"{category}\t{entry}\ta test tries to let it through\n", encoding="utf-8")
    done = scan(tree, "--walk", ".", "--frozen-list", str(frozen_list(tmp_path)), "--allowlist", str(allowlist))
    assert done.returncode == 1 and "未通过，1 处命中" in done.stdout


@pytest.mark.parametrize("damage", ["missing", "not json", "bad digest", "empty section"])
def test_a_list_that_cannot_be_read_stops_the_scan(tree, tmp_path, damage):
    """读不了名单不当成"没有要查的值"：不扫描，退出码 2。"""
    (tree / "docs" / "note.md").write_text("clean\n", encoding="utf-8")
    path = tmp_path / "frozen-environments.json"
    if damage == "not json":
        path.write_text("{ not json", encoding="utf-8")
    elif damage == "bad digest":
        path = frozen_list(tmp_path, {"sha256": [MADE_UP]})   # 值写在了该写哈希的地方
    elif damage == "empty section":
        path = frozen_list(tmp_path, {"sha256": []})
    done = scan(tree, "--walk", ".", "--frozen-list", str(path))
    assert done.returncode == 2 and "冻结名单读不了" in done.stderr and "没有扫描" in done.stderr
    assert "结果" not in done.stdout


def test_a_list_without_the_section_checks_no_digests_and_says_so(tree, tmp_path):
    (tree / "docs" / "note.md").write_text(f"observed on {MADE_UP}\n", encoding="utf-8")
    done = scan(tree, "--walk", ".", "--frozen-list", str(frozen_list(tmp_path, None)))
    assert done.returncode == 0 and "冻结名单里只存哈希的值 0 个" in done.stdout


# ---- 现行的名单 ----


def test_the_scanner_reads_the_repositorys_list_and_the_operators_own(tmp_path, monkeypatch):
    """仓库里的名单不带哈希：哈希指的是某个账号里的一个资源，写在操作者自己的名单里。"""
    module = scanner()
    assert pathlib.Path(module.FROZEN_LIST) == SHIPPED_LIST
    assert "hashed" not in json.loads(SHIPPED_LIST.read_text(encoding="utf-8"))
    assert module.frozen_digests(module.FROZEN_LIST) == frozenset()      # 测试读的是那份空的示例
    own = tmp_path / "own.json"
    own.write_text(json.dumps({"hashed": {"sha256": sorted(DIGESTS)}}), encoding="utf-8")
    monkeypatch.setenv("LPCOA_FROZEN_ENVIRONMENTS", str(own))
    assert module.frozen_digests(module.FROZEN_LIST) == DIGESTS


def test_the_category_never_consults_the_allowlist():
    source = SCAN.read_text(encoding="utf-8")
    block = source[source.index("for v in frozen_values:"):source.index("for name, rx, fake in R.SECRET_PATTERNS:")]
    assert 'hit("frozen-digest"' in block and "allowed(" not in block
