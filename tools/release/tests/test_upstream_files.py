"""tools/release/upstream-files.py：拿上游基线比出改过的文件，加声明，守着以后的改动。

前面的测试都在一棵一次性的小树上做；最后一组读真仓库，是门禁里那一条"改了上游文件要有声明"。
"""
from __future__ import annotations

import hashlib
import pathlib

import pytest

from conftest import REPO, load

U = load("release_upstream_files", "tools/release/upstream-files.py")

HEAD_PY = "# Copyright Upstream Inc. or its affiliates. All Rights Reserved.\n# SPDX-License-Identifier: Apache-2.0\n"
HEAD_TS = "// Copyright Upstream Inc. or its affiliates. All Rights Reserved.\n// SPDX-License-Identifier: Apache-2.0\n"
NOTICE = U.NOTICE_TEXT

# 上游的样子：路径 → 内容
UPSTREAM = {
    "pkg/same.py": HEAD_PY + "\nx = 1\n",
    "pkg/changed.py": HEAD_PY + "\nx = 1\n",
    "pkg/tool.sh": "#!/usr/bin/env bash\n" + HEAD_PY + "\necho upstream\n",
    "pkg/data.json": '{"a": 1}\n',
    "pkg/no-header.toml": "[tool]\nname = 'x'\n",
    "pkg/gone.py": HEAD_PY + "\n",
    "packages/web-app/src/pages/home.tsx": HEAD_TS + "\nexport const a = 1;\n",
    "packages/web-app/src/setup.ts": HEAD_TS + "\nexport const fromSrc = 1;\n",
    "packages/web-app/setup.ts": HEAD_TS + "\nexport const fromRoot = 1;\n",
    "packages/web-app/tests/unit/home.test.ts": HEAD_TS + "\ntest('a', () => {});\n",
    "libs/ts-shared/src/types.ts": HEAD_TS + "\nexport type A = 1;\n",
}
# 我们的样子：路径 → 内容
OURS = {
    "coa/pkg/same.py": UPSTREAM["pkg/same.py"],
    "coa/pkg/changed.py": HEAD_PY + "\nx = 2\n",
    "coa/pkg/tool.sh": "#!/usr/bin/env bash\n" + HEAD_PY + "\necho ours\n",
    "coa/pkg/data.json": '{"a": 2}\n',
    "coa/pkg/no-header.toml": "[tool]\nname = 'y'\n",
    "coa/pkg/new.py": HEAD_PY.replace("Upstream Inc.", "Amazon.com, Inc.") + "\ny = 1\n",
    "coa/pkg/new-plain.py": "y = 2\n",
    "launchpad/frontend/src/coa/pages/home.tsx": HEAD_TS + "\nexport const a = 2;\n",
    "launchpad/frontend/src/coa/setup.ts": UPSTREAM["packages/web-app/src/setup.ts"],
    "launchpad/frontend/src/coa/__tests__/unit/home.test.ts": HEAD_TS + "\ntest('b', () => {});\n",
    "launchpad/frontend/vendor/coa-shared/types.ts": UPSTREAM["libs/ts-shared/src/types.ts"],
    "launchpad/frontend/vendor/coa-clients/client.ts": HEAD_TS.replace("Upstream Inc.", "Amazon.com, Inc.") + "\nexport {};\n",
    "launchpad/backend/app.py": "print('not from this upstream')\n",
}
MODIFIED = ["coa/pkg/changed.py", "coa/pkg/data.json", "coa/pkg/no-header.toml", "coa/pkg/tool.sh",
            "launchpad/frontend/src/coa/__tests__/unit/home.test.ts", "launchpad/frontend/src/coa/pages/home.tsx"]
WITH_HEADER = ["coa/pkg/changed.py", "coa/pkg/tool.sh",
               "launchpad/frontend/src/coa/__tests__/unit/home.test.ts", "launchpad/frontend/src/coa/pages/home.tsx"]


def _blob(text: str) -> str:
    data = text.encode("utf-8")
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()  # noqa: S324


@pytest.fixture
def tree(tmp_path: pathlib.Path) -> pathlib.Path:
    for name, text in OURS.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
    baseline = tmp_path / U.BASELINE
    baseline.parent.mkdir(parents=True)
    baseline.write_text("# name: Upstream Project\n# url: https://example.invalid/upstream\n# rev: v1.2.3\n"
                        + "".join(f"{_blob(text)}\t{name}\n" for name, text in sorted(UPSTREAM.items())), encoding="utf-8")
    return tmp_path


def run(tree: pathlib.Path, *args: str) -> int:
    return U.main(["--root", str(tree), *args])


def read(tree: pathlib.Path, name: str) -> str:
    return (tree / name).read_bytes().decode("utf-8")


# ---------------------------------------------------------------- 比对

def test_files_are_paired_with_upstream_through_the_path_rules(tree):
    inventory = U.take_inventory(tree)
    assert inventory.pairs["coa/pkg/same.py"] == "pkg/same.py"
    assert inventory.pairs["launchpad/frontend/src/coa/pages/home.tsx"] == "packages/web-app/src/pages/home.tsx"
    assert inventory.pairs["launchpad/frontend/src/coa/__tests__/unit/home.test.ts"] == "packages/web-app/tests/unit/home.test.ts"
    assert inventory.pairs["launchpad/frontend/vendor/coa-shared/types.ts"] == "libs/ts-shared/src/types.ts"
    # 两条规则都点到同一个文件时，靠前的那条（src/）说了算
    assert inventory.pairs["launchpad/frontend/src/coa/setup.ts"] == "packages/web-app/src/setup.ts"
    # 上游没有的、上游有而我们删了的、别的上游的，都不在里面
    assert not {"coa/pkg/new.py", "coa/pkg/gone.py", "launchpad/backend/app.py"} & set(inventory.pairs)


def test_inventory_sorts_files_into_identical_modified_and_headerless(tree):
    inventory = U.take_inventory(tree)
    assert inventory.identical == ["coa/pkg/same.py", "launchpad/frontend/src/coa/setup.ts", "launchpad/frontend/vendor/coa-shared/types.ts"]
    assert inventory.modified == MODIFIED
    assert inventory.unmarked == WITH_HEADER and inventory.marked == [] and inventory.odd == []
    assert inventory.bare == ["coa/pkg/data.json", "coa/pkg/no-header.toml"]


def test_blob_hash_is_the_one_git_computes(tmp_path):
    (tmp_path / "empty").write_bytes(b"")
    (tmp_path / "hello").write_bytes(b"hello\n")
    assert U.blob_hash(tmp_path / "empty") == "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
    assert U.blob_hash(tmp_path / "hello") == "ce013625030ba8dba906f756967f9e9ca394464a"


def test_a_binary_modified_file_is_listed_not_touched(tree):
    (tree / "coa/pkg/data.json").write_bytes(b"\x89PNG\0\0binary")
    assert "coa/pkg/data.json" in U.take_inventory(tree).bare


# ---------------------------------------------------------------- 加声明

def test_mark_is_a_rehearsal_unless_apply_is_given(tree, capsys):
    before = {name: read(tree, name) for name in OURS}
    assert run(tree, "mark") == 0
    assert "4 个文件" in capsys.readouterr().out
    assert {name: read(tree, name) for name in OURS} == before


def test_mark_puts_one_line_under_the_header_and_nowhere_else(tree):
    assert run(tree, "mark", "--apply") == 0
    assert read(tree, "coa/pkg/changed.py") == HEAD_PY + f"# {NOTICE}\n" + "\nx = 2\n"
    assert read(tree, "coa/pkg/tool.sh") == "#!/usr/bin/env bash\n" + HEAD_PY + f"# {NOTICE}\n" + "\necho ours\n"
    assert read(tree, "launchpad/frontend/src/coa/pages/home.tsx") == HEAD_TS + f"// {NOTICE}\n" + "\nexport const a = 2;\n"
    # 没改的上游文件、没有许可头的、我们新写的，一个字不动
    for name in set(OURS) - set(WITH_HEADER):
        assert read(tree, name) == OURS[name], name


def test_mark_twice_changes_nothing_the_second_time(tree, capsys):
    run(tree, "mark", "--apply")
    once = {name: read(tree, name) for name in OURS}
    capsys.readouterr()
    assert run(tree, "mark", "--apply") == 0
    assert "：0 个文件" in capsys.readouterr().out
    assert {name: read(tree, name) for name in OURS} == once
    assert U.take_inventory(tree).marked == WITH_HEADER


def test_with_notice_refuses_a_file_that_already_has_the_line():
    once = U.with_notice((HEAD_PY + "\nx = 1\n").splitlines(keepends=True))
    assert once is not None and U.with_notice(once) is None


def test_mark_can_be_limited_to_named_files_and_refuses_strangers(tree, capsys):
    assert run(tree, "mark", "--apply", str(tree / "coa/pkg/changed.py")) == 0
    assert NOTICE in read(tree, "coa/pkg/changed.py") and NOTICE not in read(tree, "coa/pkg/tool.sh")
    assert run(tree, "mark", "--apply", str(tree / "coa/pkg/new.py")) == 2
    assert "不是改过的上游文件" in capsys.readouterr().err
    assert NOTICE not in read(tree, "coa/pkg/new.py")


@pytest.mark.parametrize("header,expected", [
    ("# SPDX-License-Identifier: Apache-2.0\n", f"# SPDX-License-Identifier: Apache-2.0\n# {NOTICE}\n"),
    ("-- Copyright X\n-- SPDX-License-Identifier: Apache-2.0\n", f"-- Copyright X\n-- SPDX-License-Identifier: Apache-2.0\n-- {NOTICE}\n"),
    ("/*\n * Copyright X\n * SPDX-License-Identifier: Apache-2.0\n */\n",
     f"/*\n * Copyright X\n * SPDX-License-Identifier: Apache-2.0\n * {NOTICE}\n */\n"),
    ("/* Copyright X\n   SPDX-License-Identifier: Apache-2.0 */\n",
     f"/* Copyright X\n   SPDX-License-Identifier: Apache-2.0\n   {NOTICE} */\n"),
    ("<!-- SPDX-License-Identifier: Apache-2.0 -->\n", f"<!-- SPDX-License-Identifier: Apache-2.0 -->\n<!-- {NOTICE} -->\n"),
    ("{/* SPDX-License-Identifier: Apache-2.0 */}\n", f"{{/* SPDX-License-Identifier: Apache-2.0 */}}\n{{/* {NOTICE} */}}\n"),
    ("# Copyright X\r\n# SPDX-License-Identifier: Apache-2.0\r\n", f"# Copyright X\r\n# SPDX-License-Identifier: Apache-2.0\r\n# {NOTICE}\r\n"),
    ("# SPDX-License-Identifier: Apache-2.0 OR MIT\n", f"# SPDX-License-Identifier: Apache-2.0 OR MIT\n# {NOTICE}\n"),
])
def test_the_notice_follows_the_comment_style_of_the_header(header, expected):
    body = "\ncode()\n".replace("\n", "\r\n" if "\r\n" in header else "\n")
    after = U.with_notice((header + body).splitlines(keepends=True))
    assert after is not None and "".join(after) == expected + body


@pytest.mark.parametrize("text", [
    'LICENSE = "SPDX-License-Identifier: Apache-2.0"\n',            # 不是注释
    "x = 1  # SPDX-License-Identifier: Apache-2.0\n",                # 代码后面的注释：加一行会多出一行代码
    "/* a */ SPDX-License-Identifier: Apache-2.0 */\n",              # 收尾没有对上的开头
])
def test_a_header_shape_the_script_does_not_know_is_left_alone(text):
    lines = text.splitlines(keepends=True)
    assert U.find_header(lines).notice is None and U.with_notice(lines) is None


def test_a_license_text_further_down_is_not_a_header():
    text = "#!/bin/sh\n" + "# line\n" * U.HEADER_LINES + "# SPDX-License-Identifier: Apache-2.0\n"
    assert U.find_header(text.splitlines(keepends=True)) is None


def test_an_odd_header_is_reported_and_owed_until_marked_by_hand(tree, capsys):
    odd = 'LICENSE = "SPDX-License-Identifier: Apache-2.0"\nx = 3\n'
    (tree / "coa/pkg/changed.py").write_text(odd, encoding="utf-8")
    assert run(tree, "mark", "--apply") == 0
    assert "要手工加一行：coa/pkg/changed.py" in capsys.readouterr().out
    assert read(tree, "coa/pkg/changed.py") == odd
    assert U.take_inventory(tree).odd == ["coa/pkg/changed.py"]
    (tree / "coa/pkg/changed.py").write_text(f"# {NOTICE}\n" + odd, encoding="utf-8")
    assert U.take_inventory(tree).marked.count("coa/pkg/changed.py") == 1


def test_sample_prints_a_diff_and_writes_nothing(tree, capsys):
    assert run(tree, "mark", "--sample", "3") == 0
    out = capsys.readouterr().out
    assert out.count("+++ b/") == 3 and out.count(f"+# {NOTICE}") + out.count(f"+// {NOTICE}") == 3
    assert all(read(tree, name) == text for name, text in OURS.items())


# ---------------------------------------------------------------- 两份清单和门禁

def test_check_fails_until_the_lists_exist_then_passes_with_everything_pending(tree, capsys):
    assert run(tree, "check") == 1
    out = capsys.readouterr().out
    assert "改过的上游文件没有声明：coa/pkg/changed.py" in out and "MODIFICATIONS.md 与现在的文件对不上" in out
    assert run(tree, "sync", "--seed-pending") == 0
    assert U.read_pending(tree) == WITH_HEADER
    assert run(tree, "check") == 0


def test_the_listing_names_exactly_the_modified_files_without_a_header(tree):
    run(tree, "sync", "--seed-pending")
    listing = read(tree, U.LISTING)
    assert [line[3:-1] for line in listing.splitlines() if line.startswith("- `")] == ["coa/pkg/data.json", "coa/pkg/no-header.toml"]
    assert NOTICE in listing and "Upstream Project v1.2.3" in listing and "https://example.invalid/upstream" in listing


def test_mark_apply_empties_the_pending_list(tree):
    run(tree, "sync", "--seed-pending")
    assert run(tree, "mark", "--apply") == 0
    assert U.read_pending(tree) == []
    assert run(tree, "check") == 0


def test_check_reports_a_newly_modified_upstream_file(tree, capsys):
    run(tree, "sync", "--seed-pending")
    run(tree, "mark", "--apply")
    (tree / "coa/pkg/same.py").write_text(HEAD_PY + "\nx = 99\n", encoding="utf-8")       # 以后有人改了一个上游文件
    capsys.readouterr()
    assert run(tree, "check") == 1
    assert "改过的上游文件没有声明：coa/pkg/same.py" in capsys.readouterr().out
    # sync 不替他把欠的记到清单里
    assert run(tree, "sync") == 0
    assert U.read_pending(tree) == [] and run(tree, "check") == 1
    assert run(tree, "mark", "--apply", str(tree / "coa/pkg/same.py")) == 0
    assert run(tree, "check") == 0


def test_check_reports_a_notice_that_was_removed(tree, capsys):
    run(tree, "sync", "--seed-pending")
    run(tree, "mark", "--apply")
    (tree / "coa/pkg/changed.py").write_text(HEAD_PY + "\nx = 2\n", encoding="utf-8")
    capsys.readouterr()
    assert run(tree, "check") == 1
    assert "没有声明：coa/pkg/changed.py" in capsys.readouterr().out


def test_check_reports_stale_pending_entries_and_a_stale_listing(tree, capsys):
    run(tree, "sync", "--seed-pending")
    (tree / "coa/pkg/changed.py").write_text(UPSTREAM["pkg/changed.py"], encoding="utf-8")     # 改回了上游的样子
    (tree / "coa/pkg/data.json").write_text(UPSTREAM["pkg/data.json"], encoding="utf-8")
    capsys.readouterr()
    assert run(tree, "check") == 1
    out = capsys.readouterr().out
    assert "已经不成立：coa/pkg/changed.py" in out and "MODIFICATIONS.md 与现在的文件对不上" in out
    assert run(tree, "sync") == 0 and run(tree, "check") == 0
    assert "coa/pkg/changed.py" not in U.read_pending(tree) and "data.json" not in read(tree, U.LISTING)


def test_a_missing_baseline_is_a_usage_error(tree, capsys):
    (tree / U.BASELINE).unlink()
    assert run(tree, "check") == 2
    assert "没有上游基线" in capsys.readouterr().err


# ---------------------------------------------------------------- 新文件上的版权行

NEW_WITH_LINE = ["coa/pkg/new.py", "launchpad/frontend/vendor/coa-clients/client.ts"]


def test_holder_lists_new_files_that_carry_the_upstream_copyright_line(tree, capsys):
    assert run(tree, "holder") == 0
    assert capsys.readouterr().out.split() == NEW_WITH_LINE


def test_holder_is_a_rehearsal_unless_apply_is_given(tree, capsys):
    assert run(tree, "holder", "--holder", "Example Holder") == 0
    assert "会换版权行" in capsys.readouterr().out
    assert all(read(tree, name) == text for name, text in OURS.items())


def test_holder_rewrites_new_files_only(tree):
    for name in ("coa/pkg/same.py", "coa/pkg/changed.py"):          # 上游文件带的是上游的版权行
        (tree / name).write_text(read(tree, name).replace("Upstream Inc.", "Amazon.com, Inc."), encoding="utf-8")
    baseline = tree / U.BASELINE
    baseline.write_text(baseline.read_text(encoding="utf-8").replace(_blob(UPSTREAM["pkg/same.py"]), U.blob_hash(tree / "coa/pkg/same.py")),
                        encoding="utf-8")
    kept = {name: read(tree, name) for name in OURS if name not in NEW_WITH_LINE}
    assert run(tree, "holder", "--holder", "Example Holder", "--year", "2031", "--apply") == 0
    assert read(tree, "coa/pkg/new.py") == "# Copyright 2031 Example Holder\n# SPDX-License-Identifier: Apache-2.0\n\ny = 1\n"
    assert read(tree, "launchpad/frontend/vendor/coa-clients/client.ts").startswith("// Copyright 2031 Example Holder\n// SPDX")
    assert {name: read(tree, name) for name in kept} == kept
    assert run(tree, "holder") == 0 and U.new_files_with_upstream_copyright(tree, U.take_inventory(tree)) == []


@pytest.mark.parametrize("holder", ["", "  ", "<" + "权利人待定>", "权利人待定", "two\nlines"])
def test_holder_refuses_a_placeholder(tree, holder, capsys):
    assert run(tree, "holder", "--holder", holder, "--apply") == 2
    assert "真的名字" in capsys.readouterr().err
    assert read(tree, "coa/pkg/new.py") == OURS["coa/pkg/new.py"]


# ---------------------------------------------------------------- 基线

def test_baseline_is_written_from_a_local_checkout(tmp_path):
    import subprocess
    source = tmp_path / "upstream"
    (source / "pkg").mkdir(parents=True)
    (source / "pkg/a.py").write_text("a = 1\n", encoding="utf-8")
    env = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid", "PATH": "/usr/bin:/bin:/usr/local/bin"}
    for command in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "one"], ["tag", "v9"]):
        subprocess.run(["git", "-C", str(source), *command], check=True, env=env)
    root = tmp_path / "ours"
    root.mkdir()
    assert U.main(["--root", str(root), "baseline", "--from", str(source), "--rev", "v9", "--name", "P", "--url", "https://example.invalid/p"]) == 0
    baseline = U.read_baseline(root / U.BASELINE)
    assert baseline.blobs == {"pkg/a.py": _blob("a = 1\n")} and baseline.meta["rev"] == "v9" and baseline.meta["name"] == "P"
    assert U.main(["--root", str(root), "baseline", "--from", str(source), "--rev", "v10", "--name", "P", "--url", "u"]) == 2


# ---------------------------------------------------------------- 真仓库（门禁）

def test_the_notice_names_no_holder_and_no_product():
    assert NOTICE == "Modified from the upstream original. See NOTICE at the repository root."


def test_every_modified_upstream_file_in_the_repository_is_declared_or_pending():
    """以后改了上游文件而没有声明的，这里报出来；待声明清单和 MODIFICATIONS.md 过期了也报。"""
    inventory = U.take_inventory(REPO)
    assert U.problems(REPO, inventory) == []
    assert len(inventory.pairs) > 1000, "基线和工作树没对上：路径规则坏了"


def test_the_real_baseline_says_where_it_came_from():
    meta = U.read_baseline(REPO / U.BASELINE).meta
    assert meta["name"] and meta["url"].startswith("https://") and meta["rev"] and len(meta["commit"]) == 40
