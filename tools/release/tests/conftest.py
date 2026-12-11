"""tools/release 的测试共用的一次性仓库：与真仓库同样形状的最小一棵树，所有副本都是 1.4.2。"""
from __future__ import annotations

import importlib.util
import json
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parents[3]


def load(name: str, relative: str):
    spec = importlib.util.spec_from_file_location(name, REPO / relative)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


V = load("release_version", "tools/release/version.py")
SCRATCH_VERSION = "1.4.2"


def _write(directory: pathlib.Path, name: str, text: str) -> pathlib.Path:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


UV_LOCK = (
    'version = 1\n\n[[package]]\nname = "third-party"\nversion = "4.5.6"\nsource = {{ registry = "https://pypi.example/simple" }}\n\n'
    '[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ {kind} = "{path}" }}\ndependencies = []\n'
)
GENERATED = '\n[[package]]\nname = "generated-server"\nversion = "0.0.1"\nsource = { editable = "smithy-generated/server" }\n'


# 首页：一枚写着版本号的旧式徽章，旁边是别的徽章和正文里的别的版本号（都不是副本，sync 不碰）。
README = (
    "# 产品\n\n"
    "[![版本](https://img.shields.io/badge/版本-{version}-2563eb)](https://example.invalid/releases)\n"
    "![许可](https://img.shields.io/badge/许可-Apache--2.0-64748b)\n\n"
    "上游是 v0.3.11。\n"
)


def _git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: pathlib.Path) -> pathlib.Path:
    """与真仓库同样形状的最小一棵树，所有副本都是 1.4.2。"""
    root = tmp_path / "repo"
    version = SCRATCH_VERSION
    _write(root, "VERSION", version + "\n")
    _write(root, "coa/pyproject.toml", f'[project]\nname = "coa"\nversion = "{version}"\n')
    _write(root, "coa/package.json", f'{{\n  "name": "coa",\n  "version": "{version}"\n}}\n')
    _write(root, "coa/libs/common/pyproject.toml", f'[project]\nname = "coa-common"\nversion = "{version}"\n')
    _write(root, "coa/libs/common/src/coa_common/__init__.py", f'"""Doc."""\n\n__version__ = "{version}"\n')
    _write(root, "coa/libs/common/src/coa_common/other/__init__.py", '"""No version here."""\n')
    _write(root, "coa/uv.lock", UV_LOCK.format(name="coa", version=version, kind="virtual", path=".") + GENERATED)
    _write(root, "launchpad/backend/pyproject.toml", f'[project]\nname = "launchpad-backend"\nversion = "{version}"\n')
    _write(root, "launchpad/backend/uv.lock", UV_LOCK.format(name="launchpad-backend", version=version, kind="editable", path="."))
    _write(root, "launchpad/infra/pyproject.toml", f'[project]\nname = "launchpad-infra"\nversion = "{version}"\n')
    _write(root, "launchpad/infra/uv.lock", UV_LOCK.format(name="launchpad-infra", version=version, kind="virtual", path="."))
    _write(root, "launchpad/channels/feishu/pyproject.toml", f'[project]\nname = "launchpad-feishu-channel"\nversion = "{version}"\n')
    _write(root, "launchpad/channels/feishu/uv.lock", UV_LOCK.format(name="launchpad-feishu-channel", version=version, kind="virtual", path="."))
    _write(root, "launchpad/frontend/package.json", f'{{\n  "name": "launchpad-frontend",\n  "version": "{version}"\n}}\n')
    _write(root, "launchpad/frontend/package-lock.json", json.dumps(
        {"name": "launchpad-frontend", "version": version, "lockfileVersion": 3,
         "packages": {"": {"name": "launchpad-frontend", "version": version},
                      "node_modules/left-pad": {"version": "1.3.0"}}}, indent=2) + "\n")
    for name, reason in V.NOT_THE_PRODUCT_VERSION.items():
        assert reason
        if name.endswith("Cargo.toml"):
            _write(root, name, '[package]\nname = "crate"\nversion = "0.1.0"\n')
        elif name.endswith("package.json"):
            _write(root, name, '{\n  "name": "other",\n  "version": "0.1.0"\n}\n')
        else:
            _write(root, name, '[project]\nname = "other"\nversion = "0.1.0"\n')
    _write(root, "README.md", README.format(version=version))
    _write(root, ".gitignore", ".gates/\n__pycache__/\n")
    _git(root, "init", "-q", "-b", "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "tree")
    return root


