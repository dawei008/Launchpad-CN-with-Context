#!/usr/bin/env python3
"""文档里说到的东西，仓库里都要有。

读对外的文档（见 DOCUMENTS），把能对着仓库机械核对的东西找出来，逐个核对。分五类：

  links     站内链接指向的文件、链接的锚点
  paths     点到的仓库路径（脚本、源文件、目录）和 pytest 的测试号
  commands  命令：开关是不是那个脚本认的，子命令、make 目标、包脚本在不在
  config    配置键（设置项、环境变量、部署输入）在不在，表里写的默认值和代码里的一不一致
  routes    接口路由：有没有这条路径，方法对不对；带着状态码写的错误码代码里有没有
  pairs     中英两版（x.md 和 x.zh-CN.md）：同一条命令两版写得一不一样

paths 和 links 在报告里合成"文件和路径"一类。

每一处的结论有两种。"不对"（Finding）是规则认得准的：路径不在、开关不认、路由没有。"要人看"（Review）
是规则认不准的：脚本把参数原样转给别的程序、只在一版里出现的命令、哪儿都找不到的大写名字。
测试只管前一种；后一种由命令行列出来给人看。

已经知道、还没改的"不对"记在同目录的 doc-facts-known.tsv 里，每条带理由；测试要求查出来的和
那份清单正好一致，多了少了都不过。

    tools/check/doc_facts.py                 # 查全部文档；有清单之外的"不对"退出码 1
    tools/check/doc_facts.py --review        # 再把"要人看"的列出来
    tools/check/doc_facts.py --all           # 清单里记着的也照样列出来
    tools/check/doc_facts.py launchpad/docs/setup.md ...

只读这份检出里 git 跟踪着的文件，不访问网络，不导入产品代码（源文件按语法树和正则读）。
"""
from __future__ import annotations

import argparse
import ast
import collections
import dataclasses
import functools
import json
import pathlib
import posixpath
import re
import shlex
import subprocess
import sys
from typing import Iterable, Iterator

HERE = pathlib.Path(__file__).resolve().parent
KNOWN_FILE = HERE / "doc-facts-known.tsv"

# ---------------------------------------------------------------- 读哪些文档

# 对外的文档。产品目录里给人读的 Markdown 都在这里；夹具、样例数据、术语表不是"说明怎么用"的文档，不读。
DOCUMENTS = (
    "README.md",
    "CONTRIBUTING.md",
    "docs/features.md",
    "docs/deployment-guide/*.md",
    "launchpad/README*.md",
    "launchpad/docs/*.md",
    "launchpad/docs/cn/distribution.md",
    "launchpad/docs/cn/interfaces/*.md",
    "launchpad/samples/*/README.md",
    "launchpad/channels/*/README.md",
    "launchpad/tests/e2e/**/README.md",
    "launchpad/frontend/src/**/README.md",
    "coa/README.md",
    "coa/*/README.md",
    "coa/docs/cn/interfaces/*.md",
    "coa/e2e-cn/RUNBOOK.md",
    "coa/libs/*/README.md",
    "coa/packages/*/README.md",
    "coa/packages/*/docs/*.md",
    "coa/packages/*/documents/README.md",
    "coa/packages/*/src/**/README.md",
    "coa/scripts/**/README.md",
    "integration/**/*.md",
    "platform/**/*.md",
    "tools/check/README.md",
)
# 写给编码助手的操作规程，不是产品文档。
NOT_DOCUMENTS = re.compile(r"(^|/)agent-runbook-[^/]*\.md$")

CLASSES = ("links", "paths", "commands", "config", "routes", "pairs")
CLASS_TITLE = {
    "links": "站内链接和锚点",
    "paths": "点到的文件和路径",
    "commands": "命令和开关",
    "config": "配置键和默认值",
    "routes": "接口路由和错误码",
    "pairs": "中英两版的命令",
}


def _glob_regex(pattern: str) -> re.Pattern[str]:
    out = []
    for part in re.split(r"(\*\*/|\*)", pattern):
        out.append("(?:.*/)?" if part == "**/" else "[^/]*" if part == "*" else re.escape(part))
    return re.compile("".join(out) + r"\Z")


_DOCUMENT_RULES = tuple(_glob_regex(pattern) for pattern in DOCUMENTS)


def is_document(path: str) -> bool:
    return any(rule.match(path) for rule in _DOCUMENT_RULES) and not NOT_DOCUMENTS.search(path)


# ---------------------------------------------------------------- 结论

@dataclasses.dataclass(frozen=True)
class Finding:
    """一处"不对"。key 是它在已知清单里的名字：类、文件、东西；行号会变，不算在内。"""
    kind: str
    file: str
    line: int
    item: str
    why: str
    certain: bool = True

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.file, self.item)


@dataclasses.dataclass
class Report:
    checked: collections.Counter = dataclasses.field(default_factory=collections.Counter)
    findings: list[Finding] = dataclasses.field(default_factory=list)

    def saw(self, kind: str, count: int = 1) -> None:
        self.checked[kind] += count

    def wrong(self, kind: str, file: str, line: int, item: str, why: str) -> None:
        self.findings.append(Finding(kind, file, line, item, why))

    def unsure(self, kind: str, file: str, line: int, item: str, why: str) -> None:
        self.findings.append(Finding(kind, file, line, item, why, certain=False))

    @property
    def certain(self) -> list[Finding]:
        return _unique(f for f in self.findings if f.certain)

    @property
    def review(self) -> list[Finding]:
        return _unique(f for f in self.findings if not f.certain)


def _unique(findings: Iterable[Finding]) -> list[Finding]:
    """同一个文件里同一样东西只记一次（记第一处）。"""
    seen: dict[tuple[str, str, str], Finding] = {}
    for finding in findings:
        seen.setdefault(finding.key, finding)
    return sorted(seen.values(), key=lambda f: (CLASSES.index(f.kind), f.file, f.line, f.item))


# ---------------------------------------------------------------- 文档的结构

RE_FENCE = re.compile(r"^\s*(?:>\s*)*(```+|~~~+)\s*([^\s`]*)")
RE_SPAN = re.compile(r"`([^`\n]+)`")


@dataclasses.dataclass(frozen=True)
class Piece:
    line: int
    kind: str        # prose / span / fence
    text: str
    lang: str = ""   # 围栏代码块的语言标记


def pieces(text: str) -> Iterator[Piece]:
    """把一页拆成：正文的行（prose）、行内代码（span）、围栏代码块里的行（fence）。"""
    fence: tuple[str, str] | None = None
    for number, line in enumerate(text.split("\n"), 1):
        match = RE_FENCE.match(line)
        if match and (fence is None or (match.group(1)[0] == fence[0] and not match.group(2))):
            fence = None if fence else (match.group(1)[0], match.group(2).lower())
            continue
        if fence:
            yield Piece(number, "fence", line, fence[1])
        else:
            yield Piece(number, "prose", line)
            for span in RE_SPAN.findall(line):
                yield Piece(number, "span", span)


# 这些语言的代码块不是命令行。
NOT_SHELL = frozenset({
    "python", "py", "json", "jsonc", "yaml", "yml", "ts", "tsx", "typescript", "js", "javascript", "mermaid", "sql",
    "cedar", "toml", "ini", "diff", "http", "xml", "html", "css", "dockerfile", "makefile", "smithy", "rust", "java",
    "nginx", "sparql", "turtle", "ttl", "csv", "tsv", "markdown", "md", "text", "txt", "plaintext", "jinja", "env", "dotenv",
})


def shell_commands(text: str) -> Iterator[tuple[int, str]]:
    """围栏代码块里的命令行：续行接起来，去掉提示符和注释。"""
    pending: list[str] = []
    start = 0
    for piece in pieces(text):
        if piece.kind != "fence" or piece.lang in NOT_SHELL:
            if pending and piece.kind != "fence":
                if looks_like_command(" ".join(pending)):
                    yield start, " ".join(pending)
                pending = []
            continue
        line = piece.text.strip()
        if not pending:
            start = piece.line
            if line.startswith("#") or not line:
                continue
            line = re.sub(r"^(?:\$|>|%)\s+", "", line)
        if line.endswith("\\"):
            pending.append(line[:-1].strip())
            continue
        pending.append(line)
        if looks_like_command(" ".join(pending)):
            yield start, " ".join(pending)
        pending = []
    if pending and looks_like_command(" ".join(pending)):
        yield start, " ".join(pending)


def strip_comment(command: str) -> str:
    """去掉命令行尾部的注释（引号外、前面有空白的 #）。"""
    quote = ""
    for index, char in enumerate(command):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and (index == 0 or command[index - 1].isspace()):
            return command[:index].rstrip()
    return command


RE_COMMAND_HEAD = re.compile(r"^[a-z0-9_./~$][\w./~$+-]*$")
RE_CJK = re.compile(r"[\u3400-\u9fff]")


def looks_like_command(command: str) -> bool:
    """没有标语言的代码块里也有输出、示意和 JSON：只认以小写程序名（或路径）开头、引号外没有汉字的行。"""
    bare = re.sub(r"\"[^\"]*\"|'[^']*'|<[^<>]*>", "", strip_comment(command))
    words = bare.split()
    while words and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
        words.pop(0)   # 命令前面的赋值：`AWS_PROFILE=x make verify`
    return bool(words) and bool(RE_COMMAND_HEAD.match(words[0])) and not RE_CJK.search(bare)


def simple_commands(command: str) -> Iterator[list[str]]:
    """一行命令按 && || ; | 拆开，每段切成词。引号配不上的那一行按空白切。"""
    try:
        lexer = shlex.shlex(strip_comment(command), posix=True, punctuation_chars="&|;")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        tokens = strip_comment(command).split()
    current: list[str] = []
    for token in tokens:
        if token and set(token) <= set("&|;"):
            if current:
                yield current
            current = []
        else:
            current.append(token)
    if current:
        yield current


# ---------------------------------------------------------------- 仓库里有什么

SKIP_SUFFIXES = (".md", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".pdf", ".ico", ".woff", ".woff2", ".ttf", ".gz", ".zip",
                 ".lock", ".jar", ".mp4", ".webm")
OWN_FILES = re.compile(r"^tools/check/(?:doc[-_]facts[^/]*|tests/(?:internal/)?test_doc_facts[^/]*)$")
RE_UPPER = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])")
RE_FLAG = re.compile(r"(?<![\w-])--[a-z0-9][a-z0-9-]*")


def _published(root: pathlib.Path, tracked: Iterable[str]) -> list[str]:
    """检查把哪些跟踪着的文件算作"仓库里有的"：发布出去的那些。

    发布出去的树里，全部跟踪着的文件都是。开发用的树里还有不发布的材料，另有一个只在那里才有的模块说哪些文件
    发布（按模块名导入，没有就是全部）：一个名字、一个路径只在不发布的文件里有，发布出去的树里就是没有，
    两边要查出一样的结果。
    """
    tracked = list(tracked)
    tests = str(HERE / "tests")
    sys.path.insert(0, tests)
    try:
        from internal import doc_facts_view
    except ImportError:
        return tracked
    finally:
        sys.path.remove(tests)
    return doc_facts_view.exported(pathlib.Path(root), tracked)


class Repo:
    """这份检出里发布出去的文件，和从里面读出来的事实（路由、设置项、开关……）。"""

    def __init__(self, root: pathlib.Path, tracked: Iterable[str] | None = None):
        self.root = pathlib.Path(root)
        if tracked is None:
            out = subprocess.run(["git", "-C", str(self.root), "ls-files", "-z"], capture_output=True, check=True)
            tracked = _published(self.root, (name for name in out.stdout.decode("utf-8", "surrogateescape").split("\0") if name))
            self._git = True
        else:
            self._git = False
        self.tracked = frozenset(tracked)
        self.dirs = frozenset(str(parent) for name in self.tracked for parent in pathlib.PurePosixPath(name).parents) - {"."}
        self.by_name: dict[str, list[str]] = collections.defaultdict(list)
        for name in sorted(self.tracked):
            self.by_name[posixpath.basename(name)].append(name)
        self._suffixes: frozenset[str] | None = None

    @classmethod
    def of_directory(cls, root: pathlib.Path) -> "Repo":
        """一个目录下的全部文件都算跟踪着的（测试用的小仓库）。"""
        root = pathlib.Path(root)
        return cls(root, [path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()])

    # ---- 文件

    @functools.lru_cache(maxsize=None)
    def text(self, path: str) -> str:
        try:
            return (self.root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return ""

    def documents(self) -> list[str]:
        return sorted(name for name in self.tracked if is_document(name))

    def exists(self, path: str) -> bool:
        return path in self.tracked or path in self.dirs

    @property
    def suffixes(self) -> frozenset[str]:
        """每个跟踪着的文件和目录的每一段后缀：`app/services/x.py` 认得出 `launchpad/backend/app/services/x.py`。"""
        if self._suffixes is None:
            found = set()
            for name in self.tracked | self.dirs:
                parts = name.split("/")
                for start in range(len(parts)):
                    found.add("/".join(parts[start:]))
            self._suffixes = frozenset(found)
        return self._suffixes

    def resolve(self, page: str, path: str) -> list[str]:
        """文档 page 里写的 path 指的是哪些跟踪着的文件或目录。

        依次按仓库根、按文档所在目录和它的各级上层目录读（产品目录里的文档常从产品根写起）；
        都落空时，按"仓库里有没有以它结尾的路径"读（源码文档常从包的根写起）。
        """
        path = path.rstrip("/")
        for joined in self.candidates(page, path):
            if self.exists(joined):
                return [joined]
        # 以 ../ 开头的是从某个工作目录写起的（`cd backend` 之后的 `../scripts/x.py`）：去掉开头再按后缀读
        clean = re.sub(r"^(?:\.{1,2}/)+", "", posixpath.normpath(path) if not path.startswith("../") else path)
        if clean in (".", "..", ""):
            return []
        if clean in self.suffixes:
            return sorted(name for name in self.tracked | self.dirs if name == clean or name.endswith("/" + clean))
        return []

    def candidates(self, page: str, path: str) -> list[str]:
        """path 按仓库根、按文档所在目录和它的各级上层目录读，各是哪个路径。"""
        base = posixpath.dirname(page)
        bases = [""]
        while True:
            bases.append(base)
            if not base:
                break
            base = posixpath.dirname(base)
        found = []
        for prefix in bases:
            joined = posixpath.normpath(posixpath.join(prefix, path))
            if not joined.startswith("..") and joined not in found:
                found.append(joined)
        return found

    def ignored(self, paths: list[str]) -> bool:
        """这些路径里有没有 .gitignore 管着的：操作员自己写的配置、运行时生成的文件，不在版本库里是对的。"""
        if not self._git or not paths:
            return False
        out = subprocess.run(["git", "-C", str(self.root), "check-ignore", "--no-index", "-z", "--stdin"],
                             input="\0".join(paths).encode(), capture_output=True)
        return bool(out.stdout.strip(b"\0"))

    # ---- 代码里出现过的名字

    @functools.cached_property
    def code_files(self) -> list[str]:
        """文档以外的文本文件。这个检查自己的清单和测试不算：它们写着的正是那些不存在的名字。"""
        return sorted(name for name in self.tracked if not name.lower().endswith(SKIP_SUFFIXES) and not OWN_FILES.match(name))

    @functools.cached_property
    def code_words(self) -> frozenset[str]:
        """文档以外的文件里出现过的大写名字（FOO_BAR 这种）。"""
        found: set[str] = set()
        for name in self.code_files:
            found.update(RE_UPPER.findall(self.text(name)))
        return frozenset(found)

    def env_defaults(self, name: str) -> list[object]:
        """代码里紧挨着这个变量名写着的默认值（字面量）：`get("X", "5")`、`${X:-5}`、`X ?? 5`、`X = 5`。测试不算。"""
        found: list[object] = []
        patterns = [pattern(name) for pattern in _ENV_DEFAULT_PATTERNS]
        for path in self.code_files:
            if _is_test(path):
                continue
            source = self.text(path)
            if name not in source:
                continue
            raws = [raw for pattern in patterns for raw in pattern.findall(source)]
            # 默认值写成同一个文件里的常量：`get("X", str(_DEFAULT_X))`，`_DEFAULT_X = 500`
            for constant in re.findall(rf"""["']{name}["']\s*,\s*(?:str\(\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\)""", source):
                raws += re.findall(rf"""^{constant}\s*(?::[^=\n]*)?=\s*{_LITERAL}""", source, re.M)
            for raw in raws:
                value = _parse_value(raw.strip().strip("\"'`"))
                if value not in found:
                    found.append(value)
        return found

    # ---- Launchpad 的设置项

    SETTINGS_FILE = "launchpad/backend/app/core/config.py"
    SETTINGS_PREFIX = "LAUNCHPAD_"

    @functools.cached_property
    def settings(self) -> dict[str, object]:
        """设置模型的字段和默认值。默认值不是字面量的，值是 UNKNOWN。"""
        return settings_of(self.text(self.SETTINGS_FILE))

    # ---- 路由

    ROUTE_POLICY_FILE = "launchpad/backend/app/core/route_policy.py"

    @functools.cached_property
    def launchpad_routes(self) -> frozenset[tuple[str, str]]:
        """后端声明的路由，加上授权表里的行（表由后端自己的测试对着活的应用核对，框架自带的 /api/docs 也在里面）。"""
        found: set[tuple[str, str]] = set(policy_routes(self.text(self.ROUTE_POLICY_FILE)))
        for name in self.tracked:
            if name.startswith("launchpad/backend/app/") and name.endswith(".py"):
                found.update(fastapi_routes(self.text(name)))
        return frozenset((method, re.sub(r":[a-z]+\}", "}", path)) for method, path in found)

    @functools.cached_property
    def coa_routes(self) -> frozenset[tuple[str, str]]:
        found: set[tuple[str, str]] = set()
        for name in self.tracked:
            if name.startswith("coa/") and name.endswith(".smithy"):
                found.update(smithy_routes(self.text(name)))
        return frozenset(found)

    # ---- 错误码

    @functools.cached_property
    def _product_source(self) -> str:
        suffixes = (".py", ".ts", ".tsx", ".js", ".mjs", ".json", ".tmpl", ".sh", ".rs", ".smithy", ".cedar")
        return "\n".join(self.text(name) for name in self.code_files if name.endswith(suffixes) and not _is_test(name)
                         and not name.startswith("launchpad/frontend/"))

    @functools.lru_cache(maxsize=None)
    def error_code(self, code: str) -> str:
        """代码里有没有这个错误码："ok"（整个写着，或者后半截是拼出来的：`f"{prefix}.name"`）、
        "bare"（只有最后一段单独写着）、"missing"。"""
        source = self._product_source
        last = code.rsplit(".", 1)[-1]
        if re.search(rf"""["'`]{re.escape(code)}["'`]""", source) or re.search(rf"""\.{re.escape(last)}["'`]""", source):
            return "ok"
        return "bare" if re.search(rf"""["'`]{re.escape(last)}["'`]""", source) else "missing"

    # ---- make 目标、包脚本

    @functools.cached_property
    def make_targets(self) -> dict[str, frozenset[str]]:
        found = {}
        for name in self.tracked:
            base = posixpath.basename(name)
            if base in ("Makefile", "makefile", "GNUmakefile") or base.endswith(".mk"):
                found[name] = make_targets(self.text(name))
        return found

    @functools.cached_property
    def package_scripts(self) -> dict[str, frozenset[str]]:
        found = {}
        for name in self.tracked:
            if posixpath.basename(name) == "package.json":
                try:
                    scripts = json.loads(self.text(name) or "{}").get("scripts", {})
                except ValueError:
                    continue
                found[name] = frozenset(scripts)
        return found

    # ---- 一个脚本认哪些开关

    @functools.lru_cache(maxsize=None)
    def script_facts(self, path: str) -> "ScriptFacts":
        return script_facts(self, path)

    @functools.cached_property
    def executables(self) -> dict[str, list[str]]:
        """按名字就能叫的程序：仓库里的脚本（.sh / .py / 没有扩展名而以 #! 开头的文件）。"""
        found: dict[str, list[str]] = collections.defaultdict(list)
        for name in sorted(self.tracked):
            base = posixpath.basename(name)
            if "/tests/" in name or "/node_modules/" in name:
                continue
            if base.endswith(".sh") or ("." not in base and "-" in base and self.text(name).startswith("#!")):
                found[base].append(name)
        return found


UNKNOWN = object()
_LITERAL = r"""("[^"\n]*"|'[^'\n]*'|`[^`\n]*`|-?\d+(?:\.\d+)?|True|False|true|false)"""
_ENV_DEFAULT_PATTERNS = (
    lambda name: re.compile(rf"""["']{name}["']\s*,\s*(?:default\s*=\s*)?{_LITERAL}"""),
    lambda name: re.compile(rf"""(?<![A-Za-z0-9_]){name}:[-=]([^}}\n]*)\}}"""),
    lambda name: re.compile(rf"""(?<![A-Za-z0-9_]){name}\s*(?:\?\?|\|\|)\s*{_LITERAL}"""),
    lambda name: re.compile(rf"""(?<![A-Za-z0-9])_?(?:DEFAULT_)?{name}(?:_DEFAULT)?["']?\s*(?::\s*[A-Za-z_\[\], |]+)?[:=]\s*{_LITERAL}"""),
)


def _is_test(path: str) -> bool:
    name = posixpath.basename(path)
    return "/tests/" in path or "/test/" in path or name.startswith("test_") or ".test." in name or ".spec." in name


def settings_of(source: str) -> dict[str, object]:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    fields: dict[str, object] = {}
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and any(_name(base).endswith("BaseSettings") for base in node.bases)):
            continue
        for item in node.body:
            if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name) and not item.target.id.startswith("_"):
                if item.target.id != "model_config":
                    fields[item.target.id] = _default(item.value)
    return fields


def _name(node: ast.AST) -> str:
    return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""


def _default(value: ast.AST | None) -> object:
    if value is None:
        return UNKNOWN
    if isinstance(value, ast.Call) and _name(value.func) == "Field":
        for keyword in value.keywords:
            if keyword.arg == "default":
                return _literal(keyword.value)
            if keyword.arg == "default_factory":
                if isinstance(keyword.value, ast.Lambda):
                    return _literal(keyword.value.body)
                if _name(keyword.value) in ("list", "dict", "set", "tuple"):
                    return {"list": [], "dict": {}, "set": [], "tuple": []}[_name(keyword.value)]
                return UNKNOWN
        return _literal(value.args[0]) if value.args else UNKNOWN
    return _literal(value)


def _literal(node: ast.AST) -> object:
    try:
        return ast.literal_eval(node)
    except (ValueError, SyntaxError):
        return UNKNOWN


HTTP_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


def fastapi_routes(source: str) -> set[tuple[str, str]]:
    """一个模块里声明的路由：`X = APIRouter(prefix=…)` 加上 `@X.get("/…")`；`app` 上直接声明的没有前缀。"""
    if "APIRouter" not in source and "@app." not in source:
        return set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    constants: dict[str, str] = {}
    prefixes: dict[str, str] = {}
    for node in tree.body:
        if not (isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            constants.update(dict.fromkeys(names, node.value.value))
        elif isinstance(node.value, ast.Call) and _name(node.value.func) == "APIRouter":
            prefix = ""
            for keyword in node.value.keywords:
                if keyword.arg == "prefix":
                    prefix = _string(keyword.value, constants) or ""
            prefixes.update(dict.fromkeys(names, prefix))
    found: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for decorator in node.decorator_list:
            if not (isinstance(decorator, ast.Call) and isinstance(decorator.func, ast.Attribute)
                    and isinstance(decorator.func.value, ast.Name) and decorator.args):
                continue
            owner, verb = decorator.func.value.id, decorator.func.attr
            if owner not in prefixes and owner != "app":
                continue
            path = _string(decorator.args[0], constants)
            if path is None:
                continue
            methods: list[str] = []
            if verb.upper() in HTTP_METHODS:
                methods = [verb.upper()]
            elif verb == "api_route":
                for keyword in decorator.keywords:
                    if keyword.arg == "methods":
                        listed = _literal(keyword.value)
                        methods = [m.upper() for m in listed if isinstance(m, str)] if isinstance(listed, (list, tuple, set)) else []
            for method in methods:
                found.add((method, prefixes.get(owner, "") + path))
    return found


def _string(node: ast.AST, constants: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return constants.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if isinstance(value, ast.Constant):
                parts.append(str(value.value))
            elif isinstance(value, ast.FormattedValue) and isinstance(value.value, ast.Name) and value.value.id in constants:
                parts.append(constants[value.value.id])
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _string(node.left, constants), _string(node.right, constants)
        return None if left is None or right is None else left + right
    return None


def policy_routes(source: str) -> set[tuple[str, str]]:
    """授权表的键：("GET", "/api/…")。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key in node.keys:
                value = _literal(key) if key is not None else UNKNOWN
                if isinstance(value, tuple) and len(value) == 2 and value[0] in HTTP_METHODS and str(value[1]).startswith("/"):
                    found.add((value[0], value[1]))
    return found


RE_SMITHY_HTTP = re.compile(r"@http\(([^)]*)\)")


def smithy_routes(source: str) -> set[tuple[str, str]]:
    found = set()
    for body in RE_SMITHY_HTTP.findall(source):
        method = re.search(r'method:\s*"([A-Z]+)"', body)
        uri = re.search(r'uri:\s*"([^"]+)"', body)
        if method and uri:
            found.add((method.group(1), uri.group(1)))
    return found


RE_MAKE_TARGET = re.compile(r"^([A-Za-z0-9_./$()-]+(?:[ \t]+[A-Za-z0-9_./$()-]+)*)[ \t]*:(?!=)", re.MULTILINE)
RE_MAKE_VARIABLE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)[ \t]*[:?+]?=[ \t]*(.*)$", re.MULTILINE)


def make_targets(source: str) -> frozenset[str]:
    """Makefile 的目标。目标写成 $(变量) 的，按变量的值展开一层。"""
    variables = {name: value.split("#", 1)[0].split() for name, value in RE_MAKE_VARIABLE.findall(source)}
    found: set[str] = set()
    for names in RE_MAKE_TARGET.findall(source):
        for name in names.split():
            variable = re.match(r"^\$[({]([A-Za-z_][A-Za-z0-9_]*)[)}]$", name)
            found.update(variables.get(variable.group(1), ()) if variable else [name])
    return frozenset(name for name in found if name != ".PHONY" and "$" not in name)


@dataclasses.dataclass(frozen=True)
class ScriptFacts:
    flags: frozenset[str]          # 脚本自己和它导入的本地模块里写着的 --开关
    subcommands: frozenset[str]    # add_parser("…") 的名字；空表示没有子命令
    open_subcommands: bool         # 有子命令的名字不是字面量：不在上面的也不能算错
    passes_through: bool           # 把认不得的参数转给别的程序：开关不在上面也不能算错


RE_IMPORT = re.compile(r"^\s*(?:from\s+(\.*[A-Za-z_][\w.]*|\.+)\s+import\s+([\w, ]+)|import\s+([A-Za-z_][\w.]*))", re.MULTILINE)
RE_CALLED = re.compile(r"""(?:^|[\s;&|("'/])([A-Za-z0-9_.-]+\.(?:sh|py))\b""", re.MULTILINE)
PASS_THROUGH = re.compile(r"""\$@|\$\*|\$\{@|parse_known_args|REMAINDER|sys\.argv\[\d*:\]""")


def _is_python(path: str, source: str) -> bool:
    return path.endswith(".py") or bool(re.match(r"#!.*\bpython", source))


def _local_files(repo: Repo, path: str, source: str) -> list[str]:
    """脚本点到的本地文件：Python 的本地导入；shell 里叫到的同目录脚本。"""
    folder = posixpath.dirname(path)
    found = []
    if _is_python(path, source):
        homes = [folder]
        while homes[-1]:
            homes.append(posixpath.dirname(homes[-1]))
        for module, names, plain in RE_IMPORT.findall(source):
            dotted = module or plain
            relative = dotted.startswith(".")
            base = dotted.strip(".").replace(".", "/")
            candidates = [base] if base else []
            if module:
                candidates += [posixpath.join(base, name.strip()) for name in names.split(",") if name.strip()]
            for candidate in candidates:
                for home in ([folder] if relative else homes):
                    for target in (posixpath.join(home, candidate + ".py"), posixpath.join(home, candidate, "__init__.py")):
                        if target in repo.tracked:
                            found.append(target)
    else:
        for name in RE_CALLED.findall(source):
            target = posixpath.join(folder, name)
            if target in repo.tracked:
                found.append(target)
    return found


def _loop_names(node: ast.For) -> dict[str, list[str]]:
    """`for name in ("a", "b")` 和 `for name, text in (("a", "…"), ("b", "…"))` 里，循环变量取哪些字符串。"""
    items = _literal(node.iter)
    if isinstance(items, dict):
        items = list(items.items()) if isinstance(node.target, ast.Tuple) else list(items)
    if not isinstance(items, (list, tuple, set, frozenset)):
        return {}
    if isinstance(node.target, ast.Name):
        return {node.target.id: list(items)} if all(isinstance(item, str) for item in items) else {}
    found = {}
    if isinstance(node.target, ast.Tuple):
        for index, element in enumerate(node.target.elts):
            column = [item[index] for item in items if isinstance(item, (tuple, list)) and len(item) > index]
            if isinstance(element, ast.Name) and len(column) == len(items) and all(isinstance(item, str) for item in column):
                found[element.id] = column
    return found


def _subcommands(source: str) -> tuple[set[str], bool]:
    """add_parser 的名字：字面量，或者外层 for 循环里取字面量的循环变量。别的写法算"不封口"。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set(), "add_parser(" in source
    names: set[str] = set()
    open_set = False

    def visit(node: ast.AST, looped: dict[str, list[str]]) -> None:
        nonlocal open_set
        if isinstance(node, ast.For):
            looped = {**looped, **_loop_names(node)}
        if isinstance(node, ast.Call) and _name(node.func) == "add_parser" and node.args:
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                names.add(first.value)
            elif isinstance(first, ast.Name) and first.id in looped:
                names.update(looped[first.id])
            else:
                open_set = True
        for child in ast.iter_child_nodes(node):
            visit(child, looped)

    visit(tree, {})
    return names, open_set


def script_facts(repo: Repo, path: str) -> ScriptFacts:
    """读脚本自己，再跟着它点到的本地文件走。"""
    seen: list[str] = []
    queue = [path]
    while queue and len(seen) < 120:
        current = queue.pop()
        if current in seen:
            continue
        seen.append(current)
        queue.extend(_local_files(repo, current, repo.text(current)))
    flags: set[str] = set()
    subcommands: set[str] = set()
    open_set = passes = False
    for name in seen:
        source = repo.text(name)
        flags.update(RE_FLAG.findall(source))
        passes = passes or bool(PASS_THROUGH.search(source))
        if _is_python(name, source) and "add_parser" in source:
            names, more = _subcommands(source)
            subcommands |= names
            open_set = open_set or more
    return ScriptFacts(frozenset(flags), frozenset(subcommands), open_set, passes)


# ---------------------------------------------------------------- 一、链接和锚点

RE_LINK = re.compile(r"\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
RE_HEADING = re.compile(r"^\s{0,3}#{1,6}[ \t]+(.+?)[ \t#]*$")
RE_HTML_ANCHOR = re.compile(r"""<a\s+(?:id|name)=["']([^"']+)["']""")
RE_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")


def slug(heading: str) -> str:
    """GitHub 给标题生成的锚点：小写，去掉标点（全角的也去掉，汉字留着），空格换成连字符。"""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading).replace("`", "")
    return re.sub(r"[^\w\- ]", "", text.lower()).replace(" ", "-")


def anchors(text: str) -> set[str]:
    found: set[str] = set()
    counts: collections.Counter[str] = collections.Counter()
    for piece in pieces(text):
        if piece.kind != "prose":
            continue
        found.update(RE_HTML_ANCHOR.findall(piece.text))
        match = RE_HEADING.match(piece.text)
        if match:
            base = slug(match.group(1))
            found.add(base if not counts[base] else f"{base}-{counts[base]}")
            counts[base] += 1
    return found


def check_links(repo: Repo, page: str, text: str, report: Report) -> None:
    for piece in pieces(text):
        if piece.kind != "prose":
            continue
        for target in RE_LINK.findall(RE_SPAN.sub("", piece.text)):
            if RE_SCHEME.match(target) or target.startswith("//") or any(char in target for char in "{}$<>"):
                continue
            report.saw("links")
            path, _, anchor = target.partition("#")
            path = path.split("?", 1)[0]
            if not path:
                rel = page
            elif path.startswith("/"):
                rel = path.lstrip("/")
            else:
                rel = posixpath.normpath(posixpath.join(posixpath.dirname(page), path))
            if not repo.exists(rel):
                report.wrong("links", page, piece.line, target, f"仓库里没有 {rel}")
            elif anchor and rel.endswith(".md") and anchor not in anchors(repo.text(rel)):
                report.wrong("links", page, piece.line, target, f"{rel} 里没有这个标题")


# ---------------------------------------------------------------- 二、路径和测试号

SOURCE_SUFFIXES = (
    "py", "sh", "ts", "tsx", "js", "mjs", "cjs", "json", "yaml", "yml", "toml", "md", "smithy", "cedar", "sql", "tmpl",
    "rs", "css", "html", "tsv", "csv", "cfg", "ini", "txt", "env", "j2", "ttl", "service", "conf",
)
TOP_LEVEL = ("coa", "launchpad", "integration", "platform", "tools", "docs")
RE_PATH = re.compile(
    r"(?<![\w./~$@{}<>:*\[\]%+=-])((?:\.{1,2}/)*[A-Za-z0-9_][A-Za-z0-9_.@+-]*(?:/[A-Za-z0-9_.@+-]+)+)(/?)"
)
# 生成出来的、装出来的、运行时才有的目录：不在版本库里是对的。
GENERATED = re.compile(
    r"(^|/)(node_modules|\.venv|venv|dist|build|cdk\.out|__pycache__|smithy-generated|\.nx|\.pytest_cache|"
    r"playwright-report|test-results|target|coverage|htmlcov|site-packages|\.git)(/|$)"
)


def path_tokens(text: str) -> Iterator[tuple[int, str, str]]:
    """行内代码和代码块里像仓库路径的词：(行号, 路径, 测试号)。测试号以 * 结尾的是"以它开头的那些"。"""
    for piece in pieces(text):
        if piece.kind == "prose":
            continue
        for match in RE_PATH.finditer(piece.text):
            token = match.group(1)
            rest = piece.text[match.end():]
            if "..." in token or "…" in rest[:1]:
                continue
            if rest[:1] and rest[:1] in "*<{$[%(" and not match.group(2):
                # 后面接着通配或占位：只有前面完整的那几段可以核对
                token = posixpath.dirname(token)
                if "/" in token:
                    yield piece.line, token, ""
                continue
            token = token.rstrip(".")
            node = re.match(r"::([A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)(\*|…|\.\.\.|\[)?", rest)
            if not node:
                yield piece.line, token, ""
            elif node.group(2) and node.group(2) != "[":
                yield piece.line, token, node.group(1) + "*"
            else:
                yield piece.line, token, node.group(1)


def is_repo_path(token: str) -> bool:
    """带源文件扩展名的，或者从仓库顶层目录写起、至少三段的。"""
    if GENERATED.search(token):
        return False
    parts = token.lstrip("./").split("/")
    last = parts[-1]
    suffix = last.rsplit(".", 1)[-1] if "." in last else ""
    return suffix in SOURCE_SUFFIXES or (parts[0] in TOP_LEVEL and len(parts) >= 3)


def _defines(source: str, name: str) -> bool:
    """这个文件里有没有叫 name 的函数、类或模块级的名字；name 以 * 结尾时按开头算。"""
    stem = re.escape(name.rstrip("*")) + (r"\w*" if name.endswith("*") else r"\b")
    return bool(re.search(rf"^\s*(?:(?:async\s+)?def|class)\s+{stem}|^{stem}\s*(?::[^=\n]*)?=", source, re.M))


def check_paths(repo: Repo, page: str, text: str, report: Report) -> None:
    for line, token, node in path_tokens(text):
        if not is_repo_path(token):
            continue
        report.saw("paths")
        # 模板渲染出来的文件按模板算：`model/load.py` 在仓库里是 `model/load.py.tmpl`
        found = repo.resolve(page, token) or repo.resolve(page, token + ".tmpl")
        if not found and repo.ignored(repo.candidates(page, token)):
            continue
        if not found:
            first = token.lstrip("./").split("/", 1)[0]
            if first in repo.suffixes or token.startswith("."):
                report.wrong("paths", page, line, token, "仓库里没有这个路径")
            else:
                report.unsure("paths", page, line, token, "仓库里没有以它结尾的路径；第一段也不是仓库里的目录")
            continue
        if node and token.endswith(".py"):
            report.saw("paths")
            sources = [repo.text(name) for name in found if name in repo.tracked]
            for name in node.split("::"):
                if not any(_defines(source, name) for source in sources):
                    report.wrong("paths", page, line, f"{token}::{node}", f"{found[0]} 里没有 {name.rstrip('*')}")
                    break


# ---------------------------------------------------------------- 三、命令和开关

WRAPPERS = {"sudo", "env", "time", "exec", "nohup", "command", "then", "do", "else", "!"}
RE_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
RE_PYTHON = re.compile(r"^python(?:3(?:\.\d+)?)?$")
RE_TARGET = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
PNPM_BUILTIN = frozenset({
    "install", "i", "add", "remove", "rm", "update", "up", "exec", "dlx", "run", "nx", "store", "list", "ls", "why", "audit",
    "outdated", "publish", "pack", "link", "unlink", "rebuild", "prune", "fetch", "import", "init", "create", "config",
    "approve-builds", "env", "setup", "root", "bin", "licenses", "patch", "deploy", "test", "start", "-r", "--filter",
    "-w", "-C", "--dir", "-F", "tsc", "vitest", "eslint", "prettier", "playwright", "cdk", "tsx", "vite",
})


def _unwrap(words: list[str]) -> list[str]:
    """去掉命令前面的赋值和包装（sudo、uv run、mise exec --、timeout 600……）。"""
    words = list(words)
    while words:
        head = words[0]
        if RE_ASSIGN.match(head) or head in WRAPPERS:
            words.pop(0)
        elif head == "uv" and len(words) > 1 and words[1] == "run":
            words = words[2:]
            while words and words[0].startswith("-"):
                takes_value = words[0] in ("--with", "--project", "--directory", "--python", "-p", "--extra", "--group", "--env-file")
                words = words[2:] if takes_value else words[1:]
        elif head == "mise" and "--" in words:
            words = words[words.index("--") + 1:]
        elif head == "timeout":
            words = words[1:]
            while words and (words[0].startswith("-") or re.match(r"^\d+[smhd]?$", words[0])):
                skip = 2 if words[0] in ("-s", "-k", "--signal", "--kill-after") else 1
                words = words[skip:]
        elif posixpath.basename(head) == "heavy-run":
            words = words[1:]
            if words and words[0] == "--now":
                words = words[1:]
        else:
            break
    return words


def command_lines(text: str) -> Iterator[tuple[int, list[str]]]:
    """文档里的命令：围栏代码块里的每一行，加上行内代码里以程序名开头的。"""
    for line, command in shell_commands(text):
        for words in simple_commands(command):
            yield line, words
    for piece in pieces(text):
        if piece.kind == "span" and " " in piece.text:
            for words in simple_commands(piece.text):
                yield piece.line, words


def check_commands(repo: Repo, page: str, text: str, report: Report) -> None:
    for line, words in command_lines(text):
        words = _unwrap(words)
        if not words:
            continue
        head, rest = words[0], words[1:]
        if head == "make":
            _check_make(repo, page, line, rest, report)
        elif head in ("npm", "pnpm", "yarn"):
            _check_package_script(repo, page, line, head, rest, report)
        else:
            script: list[str] = []
            name = head
            if RE_PYTHON.match(head) or head in ("bash", "sh"):
                while rest and rest[0].startswith("-") and rest[0] not in ("-m", "-c"):
                    rest = rest[1:]
                if rest and "/" in rest[0] or rest and rest[0].endswith((".py", ".sh")):
                    script = [name for name in repo.resolve(page, rest[0]) if name in repo.tracked]
                    name, rest = rest[0], rest[1:]
            elif "/" in head and not head.startswith(("/", "~", "$", "<")):
                script = [name for name in repo.resolve(page, head) if name in repo.tracked]
                name = head
            elif posixpath.basename(head) in repo.executables and (head.startswith(("/", "~", "$")) or "/" not in head):
                # 按名字叫的，或者写的是主机上的位置（/root/host-update.sh）：按文件名认
                script = repo.executables[posixpath.basename(head)]
                name = head
            if script:
                _check_script(repo, page, line, name, script, rest, report)


def _check_script(repo: Repo, page: str, line: int, name: str, scripts: list[str], args: list[str], report: Report) -> None:
    facts = [repo.script_facts(script) for script in scripts if script.endswith((".py", ".sh")) or "." not in posixpath.basename(script)]
    if not facts:
        return
    shown = posixpath.basename(name)
    subcommands = frozenset().union(*(fact.subcommands for fact in facts))
    if subcommands and args and re.match(r"^[a-z][a-z0-9-]*$", args[0]):
        report.saw("commands")
        if args[0] not in subcommands and any(fact.open_subcommands for fact in facts):
            report.unsure("commands", page, line, f"{shown} {args[0]}", f"{scripts[0]} 的子命令里没有写着它，但有的子命令名字不是字面量")
        elif args[0] not in subcommands:
            report.wrong("commands", page, line, f"{shown} {args[0]}", f"{scripts[0]} 没有这个子命令")
    for arg in args:
        if arg == "--":
            break
        match = re.match(r"^(--[a-z0-9][a-z0-9-]*)(?:=.*)?$", arg)
        if not match:
            continue
        report.saw("commands")
        flag = match.group(1)
        if any(flag in fact.flags for fact in facts):
            continue
        if any(fact.passes_through for fact in facts):
            report.unsure("commands", page, line, f"{shown} {flag}", f"{scripts[0]} 里没有写这个开关，但它把参数转给别的程序")
        else:
            report.wrong("commands", page, line, f"{shown} {flag}", f"{scripts[0]} 不认这个开关")


def _makefiles_for(repo: Repo, page: str, folder: str | None) -> list[str]:
    """文档里的 make 在哪些 Makefile 里找目标：-C 点名的目录里的那一个；没有 -C 时仓库里的每一个都算
    （命令前面常有一句 `cd launchpad`，从文档所在的目录看不出来）。"""
    if folder is not None:
        found = [name for candidate in repo.resolve(page, folder) for name in repo.make_targets if posixpath.dirname(name) == candidate]
        if found:
            return found
    return sorted(repo.make_targets)


def _check_make(repo: Repo, page: str, line: int, args: list[str], report: Report) -> None:
    folder = None
    targets = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-C" and index + 1 < len(args):
            folder = args[index + 1]
            index += 2
            continue
        if arg in ("-f", "-j", "--file") and index + 1 < len(args):
            index += 2
            continue
        if not arg.startswith("-") and "=" not in arg and RE_TARGET.match(arg):
            targets.append(arg)
        elif not arg.startswith("-") and "=" not in arg:
            return   # 不是一条写完整的命令（带占位、带省略号）
        index += 1
    files = _makefiles_for(repo, page, folder)
    known = frozenset().union(*(repo.make_targets[name] for name in files)) if files else frozenset()
    for target in targets:
        report.saw("commands")
        if target not in known:
            where = "、".join(sorted(files)) or "仓库"
            report.wrong("commands", page, line, f"make {target}", f"{where} 里没有这个目标")


def _check_package_script(repo: Repo, page: str, line: int, tool: str, args: list[str], report: Report) -> None:
    args = [arg for arg in args if not arg.startswith("-")]
    if not args:
        return
    if args[0] == "run" and len(args) > 1:
        script = args[1]
    elif tool == "pnpm" and args[0] not in PNPM_BUILTIN and RE_TARGET.match(args[0]) and len(args) == 1:
        script = args[0]
    else:
        return
    if not RE_TARGET.match(script.replace(":", "-")):
        return
    report.saw("commands")
    known = frozenset().union(*repo.package_scripts.values()) if repo.package_scripts else frozenset()
    if script not in known:
        report.wrong("commands", page, line, f"{tool} run {script}", "哪个 package.json 的 scripts 里都没有它")


# ---------------------------------------------------------------- 四、配置键和默认值

# 大写名字，或者后面接着通配、占位的名字开头（`LAUNCHPAD_EVAL_*`）。
RE_UPPER_OR_STEM = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*(?:_(?=[*<{$])|(?<=[A-Z0-9])(?![A-Za-z0-9_]))")
# 产品自己的环境变量前缀：带这些前缀的名字，代码里一定读得到。
PRODUCT_PREFIXES = ("LAUNCHPAD_", "LPCOA_", "SCL_", "COA_")
RE_TABLE_ROW = re.compile(r"^\s*\|(.+)\|\s*$")
RE_TABLE_RULE = re.compile(r"^\s*\|[\s:|-]+\|\s*$")
RE_DEFAULT_HEAD = re.compile(r"^(default|默认)(?!\s*port)", re.I)
RE_SETTING_HEAD = re.compile(r"^(setting|settings|配置项|设置项)$", re.I)


def tables(text: str) -> Iterator[tuple[int, list[str], list[tuple[int, list[str]]]]]:
    """正文里的表：(表头行号, 表头各格, [(行号, 各格)])。"""
    lines = [(piece.line, piece.text) for piece in pieces(text) if piece.kind == "prose"]
    index = 0
    while index < len(lines) - 1:
        head = RE_TABLE_ROW.match(lines[index][1])
        if head and RE_TABLE_RULE.match(lines[index + 1][1]) and lines[index + 1][0] == lines[index][0] + 1:
            rows = []
            cursor = index + 2
            while cursor < len(lines) and RE_TABLE_ROW.match(lines[cursor][1]) and lines[cursor][0] == lines[cursor - 1][0] + 1:
                rows.append((lines[cursor][0], _cells(lines[cursor][1])))
                cursor += 1
            yield lines[index][0], _cells(lines[index][1]), rows
            index = cursor
        else:
            index += 1


def _cells(line: str) -> list[str]:
    row = RE_TABLE_ROW.match(line)
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", row.group(1))] if row else []


def _doc_value(cell: str) -> object:
    """表里"默认值"那一格写的值：第一个行内代码，或者开头的数字。认不出来返回 UNKNOWN。"""
    cell = cell.strip()
    span = RE_SPAN.match(cell)
    raw = span.group(1) if span else None
    if raw is None:
        number = re.match(r"^-?\d+(?:\.\d+)?(?=$|\s|\()", cell)
        if not number:
            return UNKNOWN
        raw = number.group(0)
    return _parse_value(raw)


def _parse_value(raw: str) -> object:
    text = raw.strip()
    lowered = text.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "none"):
        return None
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        try:
            value = json.loads(text)
        except ValueError:
            return text
    return list(value) if isinstance(value, (tuple, set, frozenset)) else value


def _same(doc: object, code: object) -> bool:
    if isinstance(code, (tuple, set, frozenset)):
        code = list(code)
    if isinstance(doc, bool) or isinstance(code, bool):
        return doc is code or str(doc).lower() == str(code).lower()
    if isinstance(doc, (int, float)) and isinstance(code, (int, float)):
        return float(doc) == float(code)
    if isinstance(doc, str) and isinstance(code, (int, float)):
        try:
            return float(doc) == float(code)
        except ValueError:
            return False
    if isinstance(doc, (int, float)) and isinstance(code, str):
        return str(doc) == code
    return doc == code


def _kind(value: object) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        try:
            float(value)
            return "number"
        except ValueError:
            return "bool" if value.lower() in ("true", "false") else "text"
    return "other"


def _show(value: object) -> str:
    return json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else (value or '""')


def check_config(repo: Repo, page: str, text: str, report: Report) -> None:
    settings = repo.settings
    # 1. 带产品前缀的大写名字：代码里要读得到。别的大写名字找不到的，要人看。
    for piece in pieces(text):
        if piece.kind == "prose":
            continue
        for match in RE_UPPER_OR_STEM.finditer(piece.text):
            name = match.group(0)
            if "_" not in name:
                continue
            following = piece.text[match.end():match.end() + 1]
            if not name.startswith(PRODUCT_PREFIXES):
                if name not in repo.code_words and piece.kind == "span" and piece.text.strip() == name:
                    report.saw("config")
                    report.unsure("config", page, piece.line, name, "文档以外的文件里没有出现过这个名字")
                continue
            report.saw("config")
            if name.endswith("_") or following in ("*", "<", "{", "$"):
                # 写的是一组名字的开头
                known = any(word.startswith(name) for word in repo.code_words) or (
                    name.startswith(repo.SETTINGS_PREFIX) and any(
                        field.upper().startswith(name[len(repo.SETTINGS_PREFIX):]) for field in settings))
            else:
                known = name in repo.code_words or (
                    name.startswith(repo.SETTINGS_PREFIX) and name[len(repo.SETTINGS_PREFIX):].lower() in settings)
            if not known:
                report.wrong("config", page, piece.line, name, "代码里没有读这个变量的地方")
    # 2. 环境变量的表：写了默认值的，和代码里紧挨着变量名的字面量比。
    for _, head, rows in tables(text):
        defaults = [index for index, cell in enumerate(head) if RE_DEFAULT_HEAD.match(cell)]
        if not defaults:
            continue
        for line, cells in rows:
            names = [name for cell in cells for name in RE_SPAN.findall(cell) if RE_UPPER.fullmatch(name)]
            if len(names) != 1 or defaults[0] >= len(cells) or names[0].startswith(repo.SETTINGS_PREFIX):
                continue
            documented = _doc_value(cells[defaults[0]])
            if documented is UNKNOWN or documented in ("", None):
                continue
            report.saw("config")
            if isinstance(documented, str) and re.search(r"[<>$\s]", documented):
                continue   # 占位、引用别的变量、一句话：不是一个能比的值
            comparable = [value for value in repo.env_defaults(names[0])
                          if value not in ("", None) and _kind(value) == _kind(documented)
                          and not (isinstance(value, str) and re.search(r"[<>$\s\u3400-\u9fff]", value))]
            if any(_same(documented, value) for value in comparable):
                continue
            item = f"{names[0]} 的默认值"
            if comparable:
                report.wrong("config", page, line, item,
                             f"文档写的是 {_show(documented)}，代码里是 {' / '.join(_show(value) for value in comparable)}")
            else:
                report.unsure("config", page, line, item, f"文档写的是 {_show(documented)}，代码里没找到紧挨着变量名的默认值")
    # 3. 设置项的表：键要在设置模型里，默认值要和模型里的一样。
    if not page.startswith("launchpad/") or not settings:
        return
    for _, head, rows in tables(text):
        defaults = [index for index, cell in enumerate(head) if RE_DEFAULT_HEAD.match(cell)]
        is_settings_table = bool(head) and bool(RE_SETTING_HEAD.match(head[0]))
        if not head or not (defaults or is_settings_table):
            continue
        for line, cells in rows:
            # 这一行说的是哪个设置项：表头是"Setting"的看第一格；别的表看第一个只写着一个设置项名字的格
            key = field = ""
            for index, cell in enumerate(cells[:1] if is_settings_table else cells):
                if index in defaults:
                    continue
                spans = RE_SPAN.findall(cell)
                names = [span[len(repo.SETTINGS_PREFIX):].lower() if span.startswith(repo.SETTINGS_PREFIX) else span for span in spans]
                if is_settings_table and len(spans) == 1 and re.match(r"^[a-z][a-z0-9_]*$", names[0]):
                    key, field = spans[0], names[0]
                elif not is_settings_table:
                    known = [(span, name) for span, name in zip(spans, names) if name in settings]
                    if len(known) == 1:
                        key, field = known[0]
                if key:
                    break
            if not key:
                continue
            if field not in settings:
                report.saw("config")
                report.wrong("config", page, line, key, f"{repo.SETTINGS_FILE} 的设置模型里没有这一项")
                continue
            report.saw("config")
            if not defaults or defaults[0] >= len(cells):
                continue
            documented, actual = _doc_value(cells[defaults[0]]), settings[field]
            if documented is UNKNOWN or actual is UNKNOWN:
                continue
            report.saw("config")
            if not _same(documented, actual):
                report.wrong("config", page, line, f"{key} 的默认值",
                             f"文档写的是 {_show(documented)}，设置模型里是 {_show(actual)}")


# ---------------------------------------------------------------- 五、接口路由

RE_ROUTE = re.compile(r"(?<![A-Za-z])(GET|POST|PUT|PATCH|DELETE)\s+(/(?:[A-Za-z0-9_<>:.\-/*…]|\{[^{}\s]*\})*)")
RE_ALTERNATION = re.compile(r"\{([^{}/]*,[^{}/]*)\}")


def alternatives(path: str) -> list[str]:
    """`/a/{x,y}/b` 写的是两条路径。"""
    match = RE_ALTERNATION.search(path)
    if not match:
        return [path]
    return [alt for choice in match.group(1).split(",")
            for alt in alternatives(path[:match.start()] + choice.strip() + path[match.end():])]


def _segments(path: str) -> list[str]:
    path = path.split("?", 1)[0].rstrip(".,;:")
    return [segment for segment in path.strip("/").split("/")] if path.strip("/") else []


def _is_variable(segment: str) -> bool:
    return bool(re.match(r"^(\{.*\}|<.*>|:[A-Za-z_]\w*|\$\w+|\$\{.*\})$", segment))


def _match(doc: list[str], route: list[str], loose: bool) -> bool:
    """文档写的路径是不是这条路由。严格：字面的段要一样，占位对参数。宽松：路由的 {参数} 还配文档里任何字面的段
    （文档拿一个具体的编号举例）。"""
    if len(doc) != len(route):
        return False
    for ours, theirs in zip(doc, route):
        if _is_variable(theirs):
            if not (_is_variable(ours) or loose):
                return False
        elif ours != theirs:
            return False
    return True


def route_verdict(method: str, path: str, routes: frozenset[tuple[str, str]]) -> tuple[str, list[str]]:
    """("ok" / "method" / "missing" / "skip", 这条路径实际有的方法)。

    skip：写的是一组路径（带 * 或省略号），或者是写到一半的前缀。路径后面接着 `.字段` 的（`GET /api/x.field`
    说的是返回体的字段），去掉字段再读。
    """
    if "…" in path or "*" in path or "..." in path:
        return "skip", []
    doc = _segments(path)
    readings = [doc]
    if doc and "." in doc[-1]:
        readings.append([*doc[:-1], doc[-1].split(".", 1)[0]])
    for loose in (False, True):
        for reading in readings:
            methods = sorted({m for m, route in routes if _match(reading, _segments(route), loose)})
            if method in methods:
                return "ok", methods
            if methods and not loose:
                return "method", methods
    if path.endswith("/") and any(_match(doc, _segments(route)[:len(doc)], True) for _, route in routes if len(_segments(route)) > len(doc)):
        return "skip", []
    return "missing", []


# 带着状态码写的错误码：`409 agent.deploy_in_progress`、409 `agent.deploy_in_progress`。
RE_ERROR_CODE = re.compile(r"(?<![\w.])([45]\d\d)[ `]{1,3}([a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,2})`")


def check_error_codes(repo: Repo, page: str, text: str, report: Report) -> None:
    for piece in pieces(text):
        if piece.kind != "prose":
            continue
        for status, code in RE_ERROR_CODE.findall(piece.text):
            report.saw("routes")
            verdict = repo.error_code(code)
            if verdict == "missing":
                report.wrong("routes", page, piece.line, f"{status} {code}", "代码里没有这个错误码")
            elif verdict == "bare":
                report.unsure("routes", page, piece.line, f"{status} {code}", "代码里只有最后一段单独写着，没有带前缀的写法")


# 接口表的一行：| `GET` | `/api/x` | … |
RE_ROUTE_ROW = re.compile(r"^\s*\|\s*`(GET|POST|PUT|PATCH|DELETE)`\s*\|\s*`(/[^`\s]*)`\s*\|")


def routes_written(text: str) -> Iterator[tuple[int, str, str]]:
    """文档里写着的路由：行内代码和代码块里的 `GET /path`，和接口表里方法、路径各占一格的行。"""
    for piece in pieces(text):
        if piece.kind == "prose":
            row = RE_ROUTE_ROW.match(piece.text)
            found = [(row.group(1), row.group(2))] if row else []
        else:
            found = RE_ROUTE.findall(piece.text)
        for method, written in found:
            for path in alternatives(written):
                yield piece.line, method, path


def check_routes(repo: Repo, page: str, text: str, report: Report) -> None:
    check_error_codes(repo, page, text, report)
    coa_first = {(_segments(route) or [""])[0] for _, route in repo.coa_routes}
    for line, method, path in routes_written(text):
        segments = _segments(path)
        if not segments:
            continue
        if page.startswith("coa/"):
            # COA 的入口把接口挂在 /api 下：COA 的文档里 `/api/namespaces/…` 说的是 COA 自己的路由
            if segments[0] == "api":
                segments, path = segments[1:], "/" + "/".join(segments[1:])
            if not segments or segments[0] not in coa_first or _is_variable(segments[0]):
                continue
            routes, where = repo.coa_routes, "COA 的接口模型"
        elif segments[0] == "api":
            routes, where = repo.launchpad_routes, "Launchpad 后端"
        else:
            continue
        if not routes:
            continue
        report.saw("routes")
        verdict, methods = route_verdict(method, path, routes)
        item = f"{method} {path.rstrip('.,;:')}"
        if verdict == "missing":
            report.wrong("routes", page, line, item, f"{where}没有这条路径")
        elif verdict == "method":
            report.wrong("routes", page, line, item, f"{where}这条路径的方法是 {' / '.join(methods)}")


# ---------------------------------------------------------------- 六、中英两版

RE_PLACEHOLDER = re.compile(r"<[^<>\n]{1,60}>")


def _normal(command: str) -> str:
    command = RE_PLACEHOLDER.sub("<>", strip_comment(command))
    return re.sub(r"\s+", " ", command).strip()


def _head(command: str) -> str:
    """一条命令是"哪一条"：程序名加上脚本或子命令。"""
    words = _unwrap(command.split())
    if not words:
        return ""
    if RE_PYTHON.match(words[0]) or words[0] in ("bash", "sh", "make", "npm", "pnpm", "docker", "aws", "git", "uv", "cdk", "npx"):
        rest = [word for word in words[1:] if not word.startswith("-")]
        return " ".join([words[0], *rest[:1]])
    return words[0]


def _options(command: str) -> frozenset[str]:
    return frozenset(match.group(0) for match in re.finditer(r"(?<![\w-])--[a-z0-9][a-z0-9-]*", command))


def check_pair(page: str, text: str, other_page: str, other_text: str, report: Report) -> None:
    """page 是英文版，other_page 是中文版。命令相同的不提；同一条命令开关不同的算不对；只在一版里有的要人看。"""
    ours = {_normal(command): line for line, command in shell_commands(text) if _normal(command)}
    theirs = {_normal(command): line for line, command in shell_commands(other_text) if _normal(command)}
    for (mine, mine_page, yours, yours_page) in ((ours, page, theirs, other_page), (theirs, other_page, ours, page)):
        by_head: dict[str, list[str]] = collections.defaultdict(list)
        for command in yours:
            by_head[_head(command)].append(command)
        for command, line in mine.items():
            report.saw("pairs")
            if command in yours:
                continue
            head = _head(command)
            siblings = by_head.get(head, [])
            if not siblings:
                report.unsure("pairs", mine_page, line, command, f"{yours_page} 里没有这条命令")
                continue
            if any(_options(command) == _options(sibling) for sibling in siblings):
                continue
            # 另一版里同一条命令的开关都对不上：报这一版有、另一版每一处都没有的开关，记在另一版名下
            extra = sorted(_options(command) - frozenset().union(*(_options(sibling) for sibling in siblings)))
            if extra:
                report.wrong("pairs", yours_page, yours[siblings[0]], f"{head} {' '.join(extra)}",
                             f"{mine_page} 第 {line} 行的同一条命令带这些开关，这一版没有")


def pair_of(page: str, documents: Iterable[str]) -> str | None:
    if page.endswith(".zh-CN.md"):
        return None
    other = page[:-len(".md")] + ".zh-CN.md"
    return other if other in set(documents) else None


# ---------------------------------------------------------------- 全部

def check(repo: Repo, documents: Iterable[str] | None = None) -> Report:
    report = Report()
    everything = repo.documents()
    for page in (everything if documents is None else documents):
        text = repo.text(page)
        check_links(repo, page, text, report)
        check_paths(repo, page, text, report)
        check_commands(repo, page, text, report)
        check_config(repo, page, text, report)
        check_routes(repo, page, text, report)
        other = pair_of(page, everything)
        if other:
            check_pair(page, text, other, repo.text(other), report)
    return report


def load_known(path: pathlib.Path = KNOWN_FILE) -> dict[tuple[str, str, str], str]:
    """已知清单：每行 类 <TAB> 文件 <TAB> 东西 <TAB> 理由。# 开头的是注释。"""
    known: dict[tuple[str, str, str], str] = {}
    if not path.is_file():
        return known
    for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != 4 or parts[0] not in CLASSES or not parts[3].strip():
            raise ValueError(f"{path.name} 第 {number} 行：要四列（类、文件、东西、理由），类是 {' / '.join(CLASSES)} 之一")
        key = (parts[0], parts[1], parts[2])
        if key in known:
            raise ValueError(f"{path.name} 第 {number} 行：这一条写了两遍")
        known[key] = parts[3].strip()
    return known


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="对外的文档里说到的路径、命令、配置、路由，对着仓库核对。")
    parser.add_argument("documents", nargs="*", help="只查这些文档（默认查全部对外的文档）")
    parser.add_argument("--review", action="store_true", help="把认不准、要人看的也列出来")
    parser.add_argument("--all", action="store_true", help="已知清单里记着的也列出来")
    parser.add_argument("--tsv", action="store_true", help="按已知清单的格式输出（类、文件、东西、理由）")
    parser.add_argument("--root", default=str(HERE.parents[1]), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    repo = Repo(pathlib.Path(args.root))
    unknown_documents = [name for name in args.documents if name not in repo.tracked]
    if unknown_documents:
        parser.error("不是跟踪着的文件：" + "、".join(unknown_documents))
    report = check(repo, args.documents or None)
    known = load_known()
    certain = report.certain
    fresh = [finding for finding in certain if finding.key not in known]
    shown = certain if args.all else fresh
    if args.tsv:
        for finding in shown:
            print("\t".join((finding.kind, finding.file, finding.item, known.get(finding.key, finding.why))))
        return 1 if fresh else 0
    for kind in CLASSES:
        of_kind = [finding for finding in certain if finding.kind == kind]
        listed = sum(1 for finding in of_kind if finding.key in known)
        print(f"{CLASS_TITLE[kind]}：查了 {report.checked[kind]} 处，不对 {len(of_kind)} 处（其中已知清单里 {listed} 处）")
        for finding in shown:
            if finding.kind == kind:
                print(f"  {finding.file}:{finding.line}  {finding.item}  —— {finding.why}")
    if args.review:
        print()
        print(f"要人看的（规则认不准，不进测试）：{len(report.review)} 处")
        for finding in report.review:
            print(f"  [{finding.kind}] {finding.file}:{finding.line}  {finding.item}  —— {finding.why}")
    return 1 if fresh else 0


if __name__ == "__main__":
    sys.exit(main())
