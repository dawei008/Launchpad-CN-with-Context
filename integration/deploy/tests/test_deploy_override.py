"""只读核对的放行（``--override``）：停下时说怎么放行、工具自己出了错不能放行、放行记在哪里；
升级命令可以放行的九步都只读。"""

# ruff: noqa: F811 - 夹具的名字就是参数的名字
from __future__ import annotations

import json
import pathlib
from typing import Any

import deploy_fakes
import preflight_fakes as fakes
import pytest
from lpcoa_deploy import store
from lpcoa_deploy import upgrade as upgrade_module
from test_deploy_up import BEFORE, _steps, fresh, up, work, write_input  # noqa: F401 - 夹具
from test_deploy_up_continue import _count
from test_deploy_upgrade import _deployed, upgrade  # noqa: F401 - 夹具


REASON = "预检按另一种应答形状写的，runtime 在控制台里看是 READY"


# ---- 从零部署 --------------------------------------------------------------------------------------------


def test_a_stopped_read_only_check_says_how_to_let_it_through_and_a_changing_step_does_not(
    up: Any, fresh: Any, release: Any
) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": 1})
    code, out, _ = up()
    assert (
        code == 1
        and "post-3" in out
        and "这一步是只读的核对" in out
        and "--override post-3 --reason <理由>" in out
    )
    fresh.set_rules({"tool": "uv", "match": ["apply"], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "launchpad-apply" in out and "--override" not in out


@pytest.mark.parametrize("exit_code", [2, 3])
def test_a_check_whose_tool_broke_cannot_be_let_through(
    exit_code: int, up: Any, fresh: Any, release: Any, work: pathlib.Path
) -> None:
    """预检的退出码：1 是“核对了、不过”，2 是拒绝运行，3 是云上的只读调用报错（凭证过期之类）。后两种不是核对的结论。"""
    fresh.set_rules(
        {"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": exit_code}
    )
    code, out, _ = up()
    assert code == 1 and "停在第" in out and "post-3" in out and "--override" not in out
    code, out, _ = up("--override", "post-3", "--reason", REASON)
    assert code == 1 and f"是工具自己出了错（退出码 {exit_code}）：不能放行" in out
    assert (
        "overridden" not in _steps(work, release)["post-3"]
        and "/coa3/v3/deploy/record/overrides" not in fresh.parameters
    )
    assert _count(fresh, "deploy.sh", "--phase", "2") == 0  # 没有往下做


def test_an_override_that_cannot_be_written_to_the_record_says_so_and_goes_on(
    up: Any,
    fresh: Any,
    release: Any,
    work: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "4a"], "exit": 1})
    assert up()[0] == 1

    def refused(*_: Any, **__: Any) -> None:
        raise deploy_fakes.FakeClientError(
            "ValidationException", "Parameter value exceeds the maximum length"
        )

    monkeypatch.setattr(store, "append_override", refused)
    code, out, err = up("--override", "post-4a", "--reason", REASON)
    assert code == 0, (out + err)[-600:]
    assert "参数库里的部署记录没有写进去" in out and "这一条只在状态文件里有" in out
    entry = _steps(work, release)["post-4a"]["overridden"]
    assert (
        entry["reason"] == REASON
        and "exceeds the maximum length" in entry["not_in_the_deployment_record"]
    )
    assert "/coa3/v3/deploy/record/overrides" not in fresh.parameters


def test_the_override_record_is_measured_in_bytes(account: Any) -> None:
    """标准参数的上限是 4 KB，按字节；中文一个字三个字节。条目不丢，缩短的是最早几条的“差异”。"""
    client = account.clients_for(profile="operator", region=fakes.REGION)("ssm")
    location = store.Location("coa3", "v3", fakes.REGION)
    for index in range(6):
        store.append_override(
            client,
            location,
            {
                "step": f"post-{index}",
                "who": "操作者",
                "at": "t",
                "reason": "理由" * 40,
                "difference": "差异" * 400,
            },
        )
    value = account.parameters["/coa3/v3/deploy/record/overrides"]["Value"]
    assert len(value.encode("utf-8")) <= 4096
    rows = json.loads(value)
    assert [row["step"] for row in rows] == [
        f"post-{index}" for index in range(6)
    ] and all(row["reason"] == "理由" * 40 for row in rows)


# ---- 升级 ------------------------------------------------------------------------------------------------


def test_the_upgrade_command_opens_its_channels_in_its_second_step_and_only_read_only_checks_can_be_let_through() -> None:
    """“用到时才开通道”的保护升级命令走不到：它的两条命令通道在第 2 步就建好了。

    升级可以放行的恰好是下面这九步，都不改东西。
    """
    overridable = [spec.id for spec in upgrade_module.SPECS if spec.overridable]
    assert overridable == ["console-before", "pre-3", "post-3", "pre-5c", "post-5c", "post-4a", "console-health", "post-4b", "snapshot-after"]
    assert not [spec.id for spec in upgrade_module.SPECS if spec.overridable and spec.changes]
    assert [spec.id for spec in upgrade_module.SPECS if spec.id.startswith("gate-")] == ["gate-start", "gate-coa", "gate-console", "gate-finish"]
    source = pathlib.Path(upgrade_module.__file__).read_text(encoding="utf-8")
    assert "run.channels[host] = remote.Channel(" in source.split("def _do_inputs(")[1].split("\ndef ")[0]


def test_an_upgrade_that_stops_at_a_check_says_how_to_let_it_through_and_a_changing_step_does_not(upgrade: Any, account: Any, release: Any) -> None:  # noqa: F811
    """升级停下时：只读的核对多一句放行的写法；会改东西的步骤没有。"""
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and "停在第" in out and "post-3" in out
    assert "--override post-3 --reason <理由>" in out
    account.set_rules({"tool": "cn_data_protection.py", "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and "protect-2" in out and "--override" not in out


def test_the_nine_steps_an_upgrade_can_let_through_only_read() -> None:
    source = pathlib.Path(upgrade_module.__file__).read_text(encoding="utf-8")
    table = source.split("\nSPECS: tuple[Spec, ...] = (")[1].split("\n)  # fmt: skip")[0]
    rows = {row.split('"')[1]: row for row in table.split("\n    Spec(")[1:]}
    overridable = [spec.id for spec in upgrade_module.SPECS if spec.overridable]
    assert overridable == ["console-before", "pre-3", "post-3", "pre-5c", "post-5c", "post-4a", "console-health", "post-4b", "snapshot-after"]
    for step in ("console-before", "pre-3", "post-3", "pre-5c", "post-5c", "post-4a", "post-4b"):
        # 七步预检：一条 lpcoa-preflight 的 pre 或 post，别的什么都不跑
        assert rows[step].count("_preflight(") == 1 and "job=" not in rows[step] and "do=" not in rows[step], step
        assert any(f'_preflight(run, options, "{phase}", ' in rows[step] for phase in ("pre", "post")), step
    # 控制台的健康检查：主机上的一个作业，只读本机的健康检查地址
    assert "job=_console_health" in rows["console-health"]
    body = source.split("def _console_health(")[1].split("\ndef ")[0] + source.split('_HEALTH_CHECK = """')[1].split('"""')[0]
    assert "curl -fsS" in body and "health_url" in body
    assert not any(word in body for word in ("systemctl", "host-update", "git ", "sudo", "aws ", "rm -rf"))
    # 快照比对：拍快照、比对，都是预检的只读命令
    assert 'do=compare_with_before("after", "snapshot-after", "升级")' in rows["snapshot-after"]
    assert all(not spec.changes for spec in upgrade_module.SPECS if spec.overridable)
    assert BEFORE  # 夹具模块在用
