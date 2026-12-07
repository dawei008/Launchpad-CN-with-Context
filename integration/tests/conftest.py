"""单元测试的公共部分。不访问 AWS：所有客户端都是 ``fakes`` 里的桩。"""

from __future__ import annotations

import io
import json
import pathlib
import sys
from typing import Any, Callable

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import wiring_fakes as fakes  # noqa: E402
from acceptance_support import accept, env, files  # noqa: E402, F401 - 验收驱动（integration/acceptance）测试的夹具
from coa_wiring import cli  # noqa: E402
from coa_wiring.report import DRY_RUN, EXECUTE, Report  # noqa: E402


@pytest.fixture(autouse=True)
def output_dir(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """结果文件的默认目录指到这个用例的临时目录，不碰操作者的家目录。"""
    directory = tmp_path / "coa-wiring-results"
    monkeypatch.setenv(cli.OUTPUT_DIR_VARIABLE, str(directory))
    return directory


@pytest.fixture
def world() -> fakes.World:
    return fakes.World()


@pytest.fixture
def run(world: fakes.World) -> Callable[..., Report]:
    """直接跑一步：``run(steps.create_target, timeout=60, interval=5)``；``execute=False`` 是演练。"""

    def _run(step: Callable[..., None], *, execute: bool = True, ids: Any = fakes.IDS, **arguments: Any) -> Report:
        report = Report(step.__name__, EXECUTE if execute else DRY_RUN, ids.as_dict(), world.clock.now)
        step(ids, fakes.make_deps(world), report, **arguments)
        return report

    return _run


@pytest.fixture
def invoke(world: fakes.World) -> Callable[..., tuple[int, dict[str, Any], str]]:
    """跑命令行：返回（退出码，结果 JSON，标准错误）。客户端工厂给的是桩。"""

    def _invoke(*argv: str, deps_factory: Any = None) -> tuple[int, dict[str, Any], str]:
        out, err = io.StringIO(), io.StringIO()
        factory = deps_factory or (lambda args, ids: fakes.make_deps(world))
        code = cli.main(list(argv), deps_factory=factory, now=world.clock.now, stdout=out, stderr=err)
        return code, json.loads(out.getvalue()), err.getvalue()

    return _invoke
