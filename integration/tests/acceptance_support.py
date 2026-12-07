"""验收驱动测试的公共部分：假环境、命令行上要的文件、跑命令行、读结果。"""

from __future__ import annotations

import io
import json
import pathlib
from typing import Any

import acceptance_fakes as fakes
import pytest

from lpcoa_acceptance import cli


@pytest.fixture
def env() -> fakes.Env:
    return fakes.Env()


@pytest.fixture
def files(tmp_path: pathlib.Path) -> dict[str, str]:
    ca = tmp_path / "entry-ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nnot a real one\n-----END CERTIFICATE-----\n")
    fixture = tmp_path / "granted-fixture.json"
    fixture.write_text(json.dumps(fakes.FIXTURE))
    (tmp_path / "agent-questions.json").write_text(json.dumps(fakes.QUESTIONS))
    return {"ca": str(ca), "fixture": str(fixture), "evidence": str(tmp_path / "evidence")}


@pytest.fixture
def accept(env: fakes.Env, files: dict[str, str]):
    """跑命令行：返回（退出码，标准输出，标准错误）。``deps=False``：这次调用不应当创建任何客户端。"""

    def _invoke(*argv: str, environ: dict[str, str] | None = None, deps: bool = True, base: list[str] | None = None):
        out, err = io.StringIO(), io.StringIO()
        used = fakes.ADMIN_ENVIRON if environ is None else environ

        def factory(args: Any, ids: Any) -> Any:
            assert deps, "这次调用不应当创建任何客户端"
            return env.deps(used)

        given = base if base is not None else [*fakes.base_args(files["ca"], files["evidence"]), *fakes.item_args(files["fixture"])]
        code = cli.main([*given, *argv], deps_factory=factory, stdout=out, stderr=err, environ=used)
        return code, out.getvalue(), err.getvalue()

    return _invoke


EXECUTE = ("--execute", "--ambient-credentials")


def summary_of(files: dict[str, str], run_id: str) -> dict[str, Any]:
    return json.loads((pathlib.Path(files["evidence"]) / run_id / "summary.json").read_text())


def result_of(files: dict[str, str], run_id: str, number: int) -> dict[str, Any]:
    return json.loads((pathlib.Path(files["evidence"]) / run_id / f"item{number:02d}" / "result.json").read_text())


def failed(result: dict[str, Any]) -> list[str]:
    return [check["name"] for check in result["checks"] if check["status"] != "pass"]


def statuses(summary: dict[str, Any]) -> dict[int, str]:
    return {row["item"]: row["status"] for row in summary["items"]}
