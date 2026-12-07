# Copyright 2026 dawei008
# SPDX-License-Identifier: Apache-2.0

"""Production code reads the vector-dimension variables in exactly one place.

``coa_common.embeddings.resolve_embed_dimensions`` is the only reader of
``BEDROCK_EMBED_DIMENSIONS`` and ``OSS_DIMENSIONS``. A second reader is how an
embedder and its index come to resolve different dimensions from one
environment, so a new direct ``os.getenv`` / ``os.environ`` read fails here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_NAMES = {"BEDROCK_EMBED_DIMENSIONS", "OSS_DIMENSIONS"}
# Constants that hold one of the names; a read through them counts too.
_NAME_CONSTANTS = {"EMBED_DIMENSIONS_ENV", "EMBED_DIMENSIONS_ALIAS_ENV"}
_THE_READER = "libs/common/src/coa_common/embeddings.py"
_PRODUCTION_GLOBS = ("libs/*/src/**/*.py", "packages/*/src/**/*.py", "infra/lib/**/*.py")


def _names_the_variable(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant) and node.value in _NAMES:
        return True
    return isinstance(node, (ast.Name, ast.Attribute)) and (
        getattr(node, "id", None) or getattr(node, "attr", None)
    ) in (_NAME_CONSTANTS)


def _is_environ(node: ast.AST) -> bool:
    """``os.environ`` or a bare ``environ``."""
    return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
        isinstance(node, ast.Name) and node.id == "environ"
    )


def _env_reads(tree: ast.AST) -> list[int]:
    """Line numbers of ``os.getenv(X)``, ``os.environ.get(X)``, ``os.environ[X]`` and ``X in os.environ``."""
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and node.args and _names_the_variable(node.args[0]):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "getenv" or (
                name in ("get", "pop", "setdefault") and isinstance(func, ast.Attribute) and _is_environ(func.value)
            ):
                lines.append(node.lineno)
        elif (
            isinstance(node, ast.Subscript)
            and _is_environ(node.value)
            and _names_the_variable(node.slice)
            or isinstance(node, ast.Compare)
            and _names_the_variable(node.left)
            and any(_is_environ(c) for c in node.comparators)
        ):
            lines.append(node.lineno)
    return lines


def _production_files() -> list[Path]:
    files = {path for pattern in _PRODUCTION_GLOBS for path in _ROOT.glob(pattern)}
    return sorted(p for p in files if ".venv" not in p.parts and "node_modules" not in p.parts)


def test_only_the_rule_reads_the_dimension_variables():
    offenders = []
    for path in _production_files():
        relative = path.relative_to(_ROOT).as_posix()
        if relative == _THE_READER:
            continue
        offenders += [f"{relative}:{line}" for line in _env_reads(ast.parse(path.read_text(encoding="utf-8")))]
    assert offenders == [], (
        "these lines read BEDROCK_EMBED_DIMENSIONS or OSS_DIMENSIONS directly; "
        "call coa_common.embeddings.resolve_embed_dimensions() instead: " + ", ".join(offenders)
    )


def test_the_rule_holds_the_single_read():
    """The one reader loops over the two names, so it is recognised by its shape, not by a literal."""
    source = (_ROOT / _THE_READER).read_text(encoding="utf-8")
    body = source[source.index("def resolve_embed_dimensions(") : source.index("def make_llama_index_embedding(")]
    assert "for name in (EMBED_DIMENSIONS_ENV, alias_env):" in body
    assert body.count("os.environ.get(name)") == 1
    assert _env_reads(ast.parse(source)) == []  # and nothing else in that file reads them by name


@pytest.mark.parametrize(
    "source",
    [
        'import os\nx = int(os.getenv("OSS_DIMENSIONS", "1024"))',
        'import os\nx = os.environ.get("BEDROCK_EMBED_DIMENSIONS")',
        'import os\nx = os.environ["BEDROCK_EMBED_DIMENSIONS"]',
        'from os import environ, getenv\nx = getenv("OSS_DIMENSIONS")\ny = environ["OSS_DIMENSIONS"]',
        'import os\nx = "OSS_DIMENSIONS" in os.environ',
        "import os\nfrom coa_common.embeddings import EMBED_DIMENSIONS_ENV\nx = os.environ.get(EMBED_DIMENSIONS_ENV)",
    ],
)
def test_the_check_recognises_each_way_of_reading(source):
    assert _env_reads(ast.parse(source))
