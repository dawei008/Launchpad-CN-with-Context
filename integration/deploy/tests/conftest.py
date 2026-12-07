"""预检工具离线测试的公共部分。不访问 AWS：客户端都是 ``preflight_fakes`` 里的桩。"""

from __future__ import annotations

import io
import json
import pathlib
import sys
from collections.abc import Callable
from typing import Any

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import preflight_fakes as fakes  # noqa: E402
from lpcoa_preflight import cli  # noqa: E402


@pytest.fixture
def world() -> fakes.World:
    return fakes.World()


@pytest.fixture
def values() -> dict[str, str]:
    return fakes.good_values()


@pytest.fixture
def env_file(tmp_path: pathlib.Path, values: dict[str, str]) -> Callable[..., pathlib.Path]:
    """把变量写成文件：``env_file()`` 是全部填好的那份，``env_file(SCL_PREFIX="coa")`` 改其中几项，值给 ``None`` 是删掉。"""

    def _write(**changes: str | None) -> pathlib.Path:
        merged = {**values, **changes}
        path = tmp_path / "v3.env"
        path.write_text(fakes.render({k: v for k, v in merged.items() if v is not None}), encoding="utf-8")
        return path

    return _write


def _forbidden_clients(**_: Any) -> Any:
    raise AssertionError("演练模式或被拒绝的运行不应当创建任何客户端")


@pytest.fixture
def invoke(world: fakes.World) -> Callable[..., tuple[int, Any, str]]:
    """跑命令行：返回（退出码，标准输出解析成的 JSON，标准错误）。

    ``cloud=True`` 时客户端是桩；默认 ``cloud=False``，任何创建客户端的企图都会让测试失败。
    """

    def _invoke(*argv: str, cloud: bool = False) -> tuple[int, Any, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        code = cli.main(
            [str(a) for a in argv], stdout=stdout, stderr=stderr,
            clients_for=world.clients_for if cloud else _forbidden_clients,
        )  # fmt: skip
        text = stdout.getvalue()
        _invoke.raw = text + stderr.getvalue()  # type: ignore[attr-defined]
        return code, (json.loads(text) if text.lstrip().startswith("{") else text), stderr.getvalue()

    return _invoke


# ---- lpcoa-deploy 的测试（deploy_fakes.py）----------------------------------------------


@pytest.fixture
def release(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """假的发布检出。预检的静态检查读的 VERSION 也指到它那里，否则标签对不上真仓库的版本号。"""
    import deploy_fakes  # noqa: PLC0415
    from lpcoa_preflight import guard  # noqa: PLC0415

    home = tmp_path / "fake"
    monkeypatch.setenv("LPCOA_FAKE_DIR", str(home))
    made = deploy_fakes.Release(tmp_path, home)
    monkeypatch.setattr(guard, "VERSION_FILE", made.repo / "VERSION")
    return made


@pytest.fixture
def account(tmp_path: pathlib.Path, release: Any) -> Any:
    import deploy_fakes  # noqa: PLC0415

    return deploy_fakes.Account(tmp_path, release)


@pytest.fixture
def deploy(tmp_path: pathlib.Path, release: Any, account: Any) -> Callable[..., tuple[int, str, str]]:
    """跑 lpcoa-deploy：返回（退出码，标准输出，标准错误）。客户端、主机、下层工具都是假的。"""
    import time  # noqa: PLC0415

    import deploy_fakes  # noqa: PLC0415
    from lpcoa_deploy import cli as deploy_cli  # noqa: PLC0415

    def _deploy(*argv: Any, read_diff: bool = True, look_seconds: float = 3600.0) -> tuple[int, str, str]:
        """``read_diff``：升级时默认带上"读过差异"的确认（每次升级都要的那一条），省得每个用例都写。

        ``look_seconds``：控制台那一步做着的时候隔多久看一眼阶段二的作业。默认长到看不到：只有专门的用例把它调短。
        """
        stdout, stderr = io.StringIO(), io.StringIO()
        arguments = [str(a) for a in argv]
        if arguments[:1] == ["upgrade"] and "--plan" not in arguments and read_diff:
            arguments += ["--confirm", f"{deploy_fakes.TARGET_VERSION}:coa-diff-read"]
        code = deploy_cli.main(
            arguments, stdout=stdout, stderr=stderr, clients_for=account.clients_for, repo=release.repo,
            sleep=time.sleep, poll_seconds=0.05, channel_sleep=lambda seconds: time.sleep(0.01), settle_seconds=0.0, watch_seconds=0.3, look_seconds=look_seconds, **account.layouts(),
        )  # fmt: skip
        return code, stdout.getvalue(), stderr.getvalue()

    return _deploy
