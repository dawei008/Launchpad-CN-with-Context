"""对外的文档说到的路径、命令、配置键、路由，仓库里都要有（tools/check/doc_facts.py）。

前一半拿一个几个文件的小仓库，每一类写一个对的、一个故意写错的，看检查认不认得出来。
后一半查这份检出里的真文档：查出来的"不对"要和已知清单（doc-facts-known.tsv）正好一致。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))

import doc_facts  # noqa: E402

# ---------------------------------------------------------------- 小仓库

FILES = {
    "README.md": "# 首页\n\n## 安装\n\n## 安装\n",
    "Makefile": "SECTIONS := scan tools\n\nverify:\n\t@true\n\ncoa $(SECTIONS):\n\t@true\n",
    "launchpad/Makefile": "bootstrap: deps\n\t@true\n\ndeps:\n\t@true\n",
    "launchpad/.gitignore": "config/launchpad.yaml\n",
    "launchpad/frontend/package.json": '{"scripts": {"build": "vite build", "test:unit": "vitest"}}',
    "launchpad/frontend/src/locales/en/common.json": (
        '{"apiErrors": {"thing.in_use": "The thing is in use.", "thing.only_in_the_copy": "A sentence no route answers with."}}'
    ),
    "launchpad/backend/app/core/config.py": (
        "from pydantic import Field\n"
        "from pydantic_settings import BaseSettings\n\n"
        "class Settings(BaseSettings):\n"
        "    retry_limit: int = 3\n"
        "    greeting: str = ''\n"
        "    scan_enabled: bool = True\n"
        "    block_severities: list[str] = Field(default_factory=lambda: ['CRITICAL'])\n"
        "    read_timeout_s: int = Field(default=900, gt=0)\n"
    ),
    "launchpad/backend/app/core/route_policy.py": 'ROUTE_POLICY = {("GET", "/api/health"): "public"}\n',
    "launchpad/backend/app/routers/things.py": (
        "from fastapi import APIRouter\n"
        'PREFIX = "/api/things"\n'
        "router = APIRouter(prefix=PREFIX)\n\n"
        '@router.get("")\n'
        "def list_things(): ...\n\n"
        '@router.get("/{thing_id}")\n'
        "def get_thing(thing_id): ...\n\n"
        '@router.post("/{thing_id}/action")\n'
        "def act(thing_id): ...\n\n"
        '@router.post("/oauth2")\n'
        "def one(): ...\n\n"
        '@router.post("/api-key")\n'
        "def two(): ...\n\n"
        "def refuse(prefix):\n"
        '    raise AppError(409, "thing.in_use", f"{prefix}.evaluator_categorical")\n\n'
        'REASON = {"reason_code": "run_not_completed"}\n'
    ),
    "launchpad/backend/tests/test_things.py": "LIMIT = 3\n\ndef test_a_thing_is_listed(): ...\n\nclass TestThings:\n    def test_inner(self): ...\n",
    "launchpad/backend/app/templates/model/load.py.tmpl": "x\n",
    "launchpad/scripts/deploy.py": (
        "#!/usr/bin/env python3\n"
        "import argparse\n"
        "from helpers import options\n"
        "parser = argparse.ArgumentParser()\n"
        "commands = parser.add_subparsers()\n"
        'plan = commands.add_parser("plan")\n'
        'plan.add_argument("--config")\n'
        'for name, text in (("pre", "before"), ("post", "after")):\n'
        "    commands.add_parser(name, help=text)\n"
        'for name in ("OTHER_NAME",):\n'
        "    print(name)\n"
    ),
    "launchpad/scripts/helpers/options.py": 'FLAGS = ["--execute"]\n',
    "launchpad/scripts/host-update.sh": '#!/bin/sh\ncase "$1" in --bundle) shift ;; --with-cdk) shift ;; esac\n',
    "launchpad/scripts/wrap.sh": '#!/bin/sh\nexec pytest "$@"\n',
    "integration/deploy/lpcoa-tool": "#!/usr/bin/env python3\nimport argparse\np = argparse.ArgumentParser()\np.add_argument('--env')\n",
    "coa/models/control.smithy": '@http(method: "GET", uri: "/namespaces/{namespaceId}")\noperation GetNamespace {}\n',
    "coa/packages/serve/src/serve/limits.py": (
        "import os\n"
        'TIMEOUT = int(os.environ.get("COA_TIMEOUT_S", "30"))\n'
        'COA_PREFIX_NAME = os.environ["COA_PREFIX_NAME"]\n'
        "_DEFAULT_ROWS = 500\n"
        'ROWS = int(os.environ.get("COA_MAX_ROWS", str(_DEFAULT_ROWS)))\n'
    ),
}
PAGE = "launchpad/docs/setup.md"
OTHER = "launchpad/docs/setup.zh-CN.md"


@pytest.fixture
def small(tmp_path: pathlib.Path):
    """返回 check(text, …)：把 text 当作 launchpad/docs/setup.md 查一遍，给出"不对"的和"要人看"的条目。"""
    for name, content in FILES.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def check(text: str, zh: str | None = None, page: str = PAGE):
        extra = {page: text, **({OTHER: zh} if zh is not None else {})}
        for name, content in extra.items():
            (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / name).write_text(content, encoding="utf-8")
        report = doc_facts.check(doc_facts.Repo.of_directory(tmp_path), [page])
        wrong = sorted((finding.kind, finding.item) for finding in report.certain)
        unsure = sorted((finding.kind, finding.item) for finding in report.review)
        return wrong, unsure, report

    return check


def fence(*lines: str, lang: str = "sh") -> str:
    return "\n".join([f"```{lang}", *lines, "```", ""])


# ---- 读哪些文档

def test_the_documents_are_the_ones_written_for_readers():
    for name in ("README.md", "launchpad/docs/api.zh-CN.md", "launchpad/docs/cn/interfaces/deploy.md", "coa/packages/vkg/README.md",
                 "coa/packages/context-manager/src/coa_serve/lexical/README.md", "integration/deploy/lpcoa-deploy.md",
                 "docs/deployment-guide/install.md", "platform/guard/README.md"):
        assert doc_facts.is_document(name), name
    for name in ("launchpad/backend/tests/fixtures/seams/README.md", "launchpad/samples/kb_docs/overview.md",
                 "launchpad/docs/agent-runbook-dev.md", "coa/e2e-cn/sample-data/README.md", "LICENSE", "launchpad/docs/api.txt"):
        assert not doc_facts.is_document(name), name


# ---- 一、链接和锚点

def test_a_link_to_a_file_and_a_heading_that_exist_passes(small):
    wrong, _, report = small("见 [首页](../../README.md#安装)、[第二个安装](../../README.md#安装-1)、[本页](#用法)。\n\n## 用法\n")
    assert wrong == []
    assert report.checked["links"] == 3


def test_a_link_to_a_missing_file_or_heading_is_found(small):
    wrong, _, _ = small("见 [没有的页](missing.md) 和 [没有的标题](../../README.md#卸载)。\n")
    assert wrong == [("links", "../../README.md#卸载"), ("links", "missing.md")]


def test_links_in_code_and_links_to_the_web_are_not_read(small):
    wrong, _, report = small("`[x](missing.md)` 和 [官网](https://example.com/missing.md)。\n" + fence("[y](missing.md)"))
    assert wrong == [] and report.checked["links"] == 0


# ---- 二、路径和测试号

def test_paths_are_read_from_the_root_the_product_and_the_package(small):
    text = ("`launchpad/scripts/deploy.py`、`scripts/deploy.py`、`app/routers/things.py`、`../scripts/deploy.py`、"
            "`launchpad/backend/app/core`、`tests/test_things.py::test_a_thing_is_listed`、`tests/test_things.py::TestThings::test_inner`、"
            "`tests/test_things.py::LIMIT`、`tests/test_things.py::test_a_*`\n")
    wrong, unsure, report = small(text)
    assert (wrong, unsure) == ([], [])
    assert report.checked["paths"] == 13


def test_a_script_that_is_not_there_is_found(small):
    wrong, _, _ = small("先跑 `backend/scripts/skill_pins.py`，再看 `launchpad/backend/app/missing/dir`。\n" + fence("python scripts/gone.py --x"))
    assert wrong == [("paths", "backend/scripts/skill_pins.py"), ("paths", "launchpad/backend/app/missing/dir"), ("paths", "scripts/gone.py")]


def test_a_test_that_is_not_in_the_file_is_found(small):
    wrong, _, _ = small("`tests/test_things.py::test_renamed_long_ago` 和 `tests/test_things.py::test_zzz_*`\n")
    assert wrong == [("paths", "tests/test_things.py::test_renamed_long_ago"), ("paths", "tests/test_things.py::test_zzz_*")]


def test_what_is_generated_ignored_or_outside_the_repository_is_not_a_missing_path(small):
    text = ("`model/load.py`（模板渲染出来的）、`config/launchpad.yaml`（.gitignore 管着的）、`frontend/dist/index.html`、"
            "`/opt/launchpad/run.sh`、`~/work/up.env`、`s3://bucket/key.json`、`https://example.com/a/b.json`、"
            "`tests/test_*.py`、`scripts/<name>.py`、`application/json`、`tools/call`\n")
    # 小仓库不是 git 仓库：.gitignore 那一条由真仓库的测试看
    wrong, unsure, _ = small(text.replace("`config/launchpad.yaml`（.gitignore 管着的）、", ""))
    assert (wrong, unsure) == ([], [])


def test_a_path_whose_first_part_is_no_directory_of_ours_is_left_to_a_person(small):
    wrong, unsure, _ = small("上游的 `vendor-x/lib/thing.py`。\n")
    assert wrong == [] and unsure == [("paths", "vendor-x/lib/thing.py")]


# ---- 三、命令和开关

def test_commands_with_options_the_script_has_pass(small):
    text = fence(
        "cd launchpad/backend && uv run python ../scripts/deploy.py plan --config x.json --execute",
        "python3 scripts/deploy.py post 4b   # 子命令写在循环里",
        "sudo /root/host-update.sh --bundle /tmp/b.tgz \\",
        "    --with-cdk",
        "LPCOA=1 lpcoa-tool --env v3",
        "make bootstrap && make -C launchpad deps",
        "make coa scan verify",
        "npm run build && pnpm run test:unit",
    ) + "也可以 `make verify`。\n"
    wrong, unsure, report = small(text)
    assert (wrong, unsure) == ([], [])
    assert report.checked["commands"] == 15


def test_an_option_the_script_does_not_have_is_found(small):
    wrong, _, _ = small(fence("python scripts/deploy.py plan --dry-run", "sudo /root/host-update.sh --bundel x", "lpcoa-tool --environment v3"))
    assert wrong == [("commands", "deploy.py --dry-run"), ("commands", "host-update.sh --bundel"), ("commands", "lpcoa-tool --environment")]


def test_a_subcommand_a_make_target_and_a_package_script_that_do_not_exist_are_found(small):
    wrong, _, _ = small(fence("python scripts/deploy.py apply", "make eval-diff", "make -C launchpad verify", "npm run typecheck:e2e"))
    assert wrong == [("commands", "deploy.py apply"), ("commands", "make eval-diff"), ("commands", "make verify"),
                     ("commands", "npm run typecheck:e2e")]


def test_an_option_of_a_script_that_hands_its_arguments_on_is_left_to_a_person(small):
    wrong, unsure, _ = small(fence("scripts/wrap.sh --maxfail 1"))
    assert wrong == [] and unsure == [("commands", "wrap.sh --maxfail")]


def test_output_and_prose_inside_a_code_block_are_not_commands(small):
    wrong, unsure, report = small(fence("Gateway targets of launchpad-gw-<env>", "make 一个不存在的目标", '"make": "nothing",', lang=""))
    assert (wrong, unsure) == ([], []) and report.checked["commands"] == 0


# ---- 四、配置键和默认值

def test_settings_and_variables_the_code_reads_pass(small):
    text = ("`LAUNCHPAD_RETRY_LIMIT`、`LAUNCHPAD_READ_*`、`COA_TIMEOUT_S`、`COA_PREFIX_NAME`\n\n"
            "| Setting | Default | Effect |\n|---|---|---|\n"
            "| `retry_limit` | `3` | … |\n"
            "| `scan_enabled` | `true` | … |\n"
            '| `block_severities` | `["CRITICAL"]` | … |\n'
            "| `read_timeout_s` | 900 (15 min) | … |\n"
            "| `greeting` | empty | … |\n\n"
            "| Variable | Default |\n|---|---|\n| `COA_TIMEOUT_S` | `30` |\n| `COA_PREFIX_NAME` | none (required) |\n")
    wrong, unsure, report = small(text)
    assert (wrong, unsure) == ([], [])
    assert report.checked["config"] == 16


def test_a_variable_no_code_reads_is_found(small):
    wrong, unsure, _ = small("`LAUNCHPAD_AUTH_REGISTRATION_ENABLED`、`COA_GONE_*`，还有 `SOMEBODY_ELSES_NAME`。\n" + fence("export LAUNCHPAD_RETRY_MAX=5"))
    assert wrong == [("config", "COA_GONE_"), ("config", "LAUNCHPAD_AUTH_REGISTRATION_ENABLED"), ("config", "LAUNCHPAD_RETRY_MAX")]
    assert unsure == [("config", "SOMEBODY_ELSES_NAME")]


def test_a_default_is_compared_in_any_table_that_has_a_default_column(small):
    text = ("| role | Settings field | default today | consumer |\n|---|---|---|---|\n"
            "| `retry` | `retry_limit` (new) | `7` | `services.x` reads `retry_limit` |\n"
            "| `timeout` | `read_timeout_s` | `900` | — |\n"
            "| `other` | — | `5` | not a setting |\n")
    wrong, _, report = small(text)
    assert wrong == [("config", "retry_limit 的默认值")]
    assert report.checked["config"] == 4


def test_a_setting_that_is_gone_and_a_default_that_moved_are_found(small):
    text = ("| 配置项 | 默认值 | 作用 |\n|---|---|---|\n"
            "| `prompt_models` | `[]` | … |\n"
            "| `retry_limit` | `5` | … |\n"
            "| `greeting` | `hello` | … |\n"
            "| `scan_enabled` | `false` | … |\n\n"
            "| Variable | Default |\n|---|---|\n| `COA_TIMEOUT_S` | `60` |\n| `COA_MAX_ROWS` | `1000` (a named constant in the code) |\n")
    wrong, _, _ = small(text)
    assert wrong == [("config", "COA_MAX_ROWS 的默认值"), ("config", "COA_TIMEOUT_S 的默认值"), ("config", "greeting 的默认值"),
                     ("config", "prompt_models"), ("config", "retry_limit 的默认值"), ("config", "scan_enabled 的默认值")]


# ---- 五、接口路由

def test_routes_the_backend_and_the_model_have_pass(small):
    text = ("`GET /api/things`、`GET /api/things/{id}`、`GET /api/things/abc123`、`POST /api/things/<id>/action`、"
            "`GET /api/things.items`（返回体的字段）、`POST /api/things/{oauth2,api-key}`、`GET /api/health`、`GET /api/things/…`、"
            "`POST /realms/x/token`（别人的接口）\n")
    wrong, _, report = small(text)
    assert wrong == [] and report.checked["routes"] == 9
    wrong, _, report = small("`GET /namespaces/{id}`、`GET /api/namespaces/{id}`（入口挂在 /api 下）、`GET /api/things`（不是 COA 的）\n",
                             page="coa/README.md")
    assert wrong == [] and report.checked["routes"] == 2


def test_routes_in_an_api_table_are_read(small):
    text = ("| Method | Path | Result |\n|---|---|---|\n"
            "| `GET` | `/api/things/{id}` | one thing |\n"
            "| `POST` | `/api/things/{id}/inbound-auth` | switches in place |\n"
            "| `DELETE` | `/api/things/{id}` | deletes |\n")
    wrong, _, report = small(text)
    assert wrong == [("routes", "DELETE /api/things/{id}"), ("routes", "POST /api/things/{id}/inbound-auth")]
    assert report.checked["routes"] == 3


def test_an_error_code_written_with_its_status_is_in_the_code(small):
    wrong, unsure, report = small("`409 thing.in_use`、409 `thing.in_use`、`422 run.evaluator_categorical`（前缀是拼出来的）、"
                                  "`thing.not_a_status`、`409 thing.gone_code`、`409 recommendation.run_not_completed`\n")
    assert wrong == [("routes", "409 thing.gone_code")]
    assert unsure == [("routes", "409 recommendation.run_not_completed")]
    assert report.checked["routes"] == 5


def test_a_sentence_in_the_console_s_copy_is_not_a_code_the_backend_returns(small):
    """文案表只说"这个码对应哪句话"。后端不返回、文案表里有一句的码，照样是"代码里没有"；后端返回的不受影响。"""
    wrong, unsure, report = small("`409 thing.only_in_the_copy`（只有控制台的文案表里有）、`409 thing.in_use`（后端返回，文案表里也有）\n")
    assert wrong == [("routes", "409 thing.only_in_the_copy")]
    assert unsure == [] and report.checked["routes"] == 2


def test_a_route_that_is_gone_and_a_wrong_method_are_found(small):
    wrong, _, _ = small("`POST /api/experiments/{id}/action`、`PATCH /api/things/{id}`、`POST /api/things/{id}/inbound-auth`\n")
    assert wrong == [("routes", "PATCH /api/things/{id}"), ("routes", "POST /api/experiments/{id}/action"),
                     ("routes", "POST /api/things/{id}/inbound-auth")]
    wrong, _, report = small("`PATCH /namespaces/{id}`\n", page="coa/README.md")
    assert wrong == [("routes", "PATCH /namespaces/{id}")]
    assert "GET" in report.certain[0].why


# ---- 六、中英两版

def test_the_same_commands_in_both_versions_pass(small):
    en = fence("sudo /root/host-update.sh --bundle <bundle>   # the bundle", "make bootstrap")
    zh = fence("sudo /root/host-update.sh --bundle <包>   # 更新包", "make bootstrap")
    wrong, unsure, report = small(en, zh)
    assert (wrong, unsure) == ([], []) and report.checked["pairs"] == 4


def test_an_option_one_version_lacks_is_found_and_a_command_only_one_has_is_left_to_a_person(small):
    en = fence("sudo /root/host-update.sh --bundle <bundle>", "make bootstrap")
    zh = fence("sudo /root/host-update.sh")
    _, unsure, report = small(en, zh)
    pairs = [finding for finding in report.certain if finding.kind == "pairs"]
    assert [(finding.file, finding.item) for finding in pairs] == [(OTHER, "/root/host-update.sh --bundle")]
    assert unsure == [("pairs", "make bootstrap")]


# ---- 读代码的那几样

def test_routes_are_read_from_the_routers_and_the_policy_table():
    routes = doc_facts.fastapi_routes(FILES["launchpad/backend/app/routers/things.py"])
    assert ("GET", "/api/things/{thing_id}") in routes and ("POST", "/api/things/api-key") in routes
    assert doc_facts.policy_routes(FILES["launchpad/backend/app/core/route_policy.py"]) == {("GET", "/api/health")}
    assert doc_facts.smithy_routes(FILES["coa/models/control.smithy"]) == {("GET", "/namespaces/{namespaceId}")}


def test_make_targets_written_as_a_variable_are_expanded():
    assert doc_facts.make_targets(FILES["Makefile"]) == {"verify", "coa", "scan", "tools"}


def test_subcommands_in_a_loop_are_read_and_another_loop_does_not_leak():
    names, open_set = doc_facts._subcommands(FILES["launchpad/scripts/deploy.py"])
    assert names == {"plan", "pre", "post"} and not open_set
    names, open_set = doc_facts._subcommands("for name in load():\n    commands.add_parser(name)\n")
    assert names == set() and open_set


def test_the_anchor_rule_is_the_one_github_uses():
    assert doc_facts.anchors("# 发布：钉住版本\n\n## `make verify` (light)\n\n## 安装\n\n## 安装\n\n```\n# 不是标题\n```\n<a id=\"own\"></a>\n") == {
        "发布钉住版本", "make-verify-light", "安装", "安装-1", "own"}


# ---------------------------------------------------------------- 真文档

@pytest.fixture(scope="module")
def real():
    repo = doc_facts.Repo(REPO)
    return repo, doc_facts.check(repo)


def test_the_documents_say_nothing_new_that_is_not_there(real):
    """多出来的：文档新写了一样仓库里没有的东西。改文档；确实改不了的，带着理由记进已知清单。"""
    _, report = real
    known = doc_facts.load_known()
    fresh = [f"{f.file}:{f.line}  [{f.kind}] {f.item}  —— {f.why}" for f in report.certain if f.key not in known]
    assert fresh == []


def test_the_known_list_holds_only_what_is_still_wrong(real):
    """少了的：清单里的一条已经改好了（或者文档挪了地方）。把那一行删掉。"""
    _, report = real
    found = {finding.key for finding in report.certain}
    stale = ["\t".join(key) for key in doc_facts.load_known() if key not in found]
    assert stale == []


def test_the_check_still_sees_the_documents(real):
    """每一类都查到了相当数量的东西：提取规则坏了（一处都认不出来）不能算"没有不对的"。"""
    repo, report = real
    assert len(repo.documents()) >= 100
    floor = {"links": 250, "paths": 2000, "commands": 450, "config": 700, "routes": 1500, "pairs": 50}
    assert {kind: report.checked[kind] for kind in floor if report.checked[kind] < floor[kind]} == {}


def test_the_code_side_is_read(real):
    repo, _ = real
    assert len(repo.settings) >= 100 and repo.settings["image_scan_timeout_s"] == 300
    declared = {route for name in repo.tracked if name.startswith("launchpad/backend/app/routers/")
                for route in doc_facts.fastapi_routes(repo.text(name))}
    assert len(declared) >= 200
    assert ("GET", "/api/health") in repo.launchpad_routes
    assert len(repo.coa_routes) >= 60
    assert {"verify", "verify-light", "coa", "launchpad", "scan"} <= set().union(*repo.make_targets.values())
    facts = repo.script_facts("integration/deploy/lpcoa-preflight")
    assert {"pre", "post", "validate"} <= facts.subcommands and not facts.open_subcommands
    assert "--bundle" in repo.script_facts("launchpad/scripts/host-update.sh").flags


def test_the_check_does_not_read_its_own_list_as_code(real):
    """已知清单和这份测试写着的正是那些不存在的名字：把它们当代码读，"代码里有没有这个变量"就永远是有。"""
    repo, _ = real
    own = [name for name in repo.code_files if "doc_facts" in name or "doc-facts" in name]
    assert own == []


def test_a_file_the_ignore_rules_cover_is_not_a_missing_path(real):
    repo, _ = real
    assert repo.ignored(repo.candidates("launchpad/docs/setup.md", "config/launchpad.yaml"))
    assert not repo.ignored(repo.candidates("launchpad/docs/setup.md", "backend/scripts/skill_pins.py"))


def test_the_known_list_is_well_formed(tmp_path: pathlib.Path):
    assert all(reason for reason in doc_facts.load_known().values())
    bad = tmp_path / "known.tsv"
    bad.write_text("paths\tREADME.md\tscripts/x.py\n", encoding="utf-8")
    with pytest.raises(ValueError, match="四列"):
        doc_facts.load_known(bad)
    bad.write_text("paths\tREADME.md\tx\t理由\npaths\tREADME.md\tx\t理由\n", encoding="utf-8")
    with pytest.raises(ValueError, match="两遍"):
        doc_facts.load_known(bad)
