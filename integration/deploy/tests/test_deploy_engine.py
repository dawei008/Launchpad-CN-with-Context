"""升级命令在通道出错、作业丢失、等不下去时怎么办：都不能让同一个作业跑第二遍。"""

from __future__ import annotations

import json
import pathlib
from typing import Any

import preflight_fakes as fakes
import pytest

LOCATION = ("--coa-prefix", "coa3", "--env", "v3")


def _deployed(release: Any) -> dict[str, str]:
    return {**fakes.good_values(), "LPCOA_RELEASE_TAG": release.previous_tag, "SCL_EXPECT_COMMIT": release.previous_commit}


@pytest.fixture
def work(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "work"


@pytest.fixture
def upgrade(deploy: Any, release: Any, work: pathlib.Path) -> Any:
    def _upgrade(*extra: str) -> tuple[int, str, str]:
        return deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", work, *extra)

    return _upgrade


def _steps(work: pathlib.Path, release: Any) -> dict[str, Any]:
    return json.loads((work / f"upgrade-{release.tag}.json").read_text(encoding="utf-8"))["steps"]


def test_a_channel_error_while_a_stage_runs_does_not_start_the_stage_again(upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "sleep": 1.5})
    from lpcoa_deploy import remote  # noqa: PLC0415

    original = remote.Channel.view
    seen = {"views": 0}

    def flaky(self: Any, name: str, offset: int) -> Any:
        if name.endswith("-coa-phase-1-1"):
            seen["views"] += 1
            if seen["views"] == 2:
                account.channel_failures = 1  # 这一次查看发不出去
        return original(self, name, offset)

    monkeypatch.setattr(remote.Channel, "view", flaky)
    code, out, _ = upgrade()
    assert code == 1 and "命令通道出错" in out and "接着跟" in out
    assert _steps(work, release)["coa-phase-1"]["status"] == "running"
    # 再跑：认领同一个作业，不另起一个
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("deploy.sh", "--phase", "1")) == 1
    assert _steps(work, release)["coa-phase-1"]["attempts"] == 1


def test_a_start_that_was_sent_but_not_acknowledged_is_not_sent_as_a_second_job(upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account.seed_inputs(_deployed(release))
    from lpcoa_deploy import remote  # noqa: PLC0415

    original = remote.Channel.start
    state = {"dropped": False}

    def start(self: Any, name: str, body: str) -> str:
        answer = original(self, name, body)
        if name.endswith("-coa-phase-2-1") and not state["dropped"]:
            state["dropped"] = True
            raise remote.RemoteError("the answer was lost on the way back")
        return answer

    monkeypatch.setattr(remote.Channel, "start", start)
    code, out, _ = upgrade()
    assert code == 1 and "命令通道出错" in out
    code, out, _ = upgrade()
    assert code == 0, out
    assert "已经在主机上，接着跟" in out
    assert len(account.ran("deploy.sh", "--phase", "2")) == 1


def test_a_stage_still_running_after_the_wait_is_left_alone_and_followed_next_time(upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "sleep": 2})
    from lpcoa_deploy import upgrade as upgrade_module  # noqa: PLC0415

    specs = tuple(
        upgrade_module.Spec(**{**spec.__dict__, "wait_minutes": 0.005}) if spec.id == "coa-phase-1" else spec
        for spec in upgrade_module.SPECS
    )
    monkeypatch.setattr(upgrade_module, "SPECS", specs)
    code, out, _ = upgrade()
    assert code == 1 and "还在跑" in out and "没有动它" in out
    assert _steps(work, release)["coa-phase-1"]["status"] == "running"
    monkeypatch.setattr(upgrade_module, "SPECS", tuple(
        upgrade_module.Spec(**{**spec.__dict__, "wait_minutes": 1}) if spec.id == "coa-phase-1" else spec for spec in specs
    ))
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("deploy.sh", "--phase", "1")) == 1


def test_a_lost_job_is_not_redone_until_the_operator_says_so(upgrade: Any, account: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    account.seed_inputs(_deployed(release))
    from lpcoa_deploy import remote  # noqa: PLC0415

    original = remote.follow

    def follow(channel: Any, name: str, **arguments: Any) -> Any:
        if name.endswith("-coa-phase-2-1"):
            return remote.JobOutcome("lost", None, 0)
        return original(channel, name, **arguments)

    monkeypatch.setattr(remote, "follow", follow)
    code, out, _ = upgrade()
    assert code == 1 and "没有留下退出码" in out and "--retry-lost coa-phase-2" in out
    monkeypatch.setattr(remote, "follow", original)
    before = len(account.ran("deploy.sh"))
    # 不带 --retry-lost：停在原地，什么都不做
    code, out, _ = upgrade()
    assert code == 1 and "先到主机上看清" in out and len(account.ran("deploy.sh")) == before
    code, out, _ = upgrade("--retry-lost", "coa-phase-2")
    assert code == 0, out
    assert _steps(work, release)["coa-phase-2"]["attempts"] == 2
    code, _, err = upgrade("--retry-lost", "no-such-step")
    assert code == 2 and "不是步骤名" in err


def test_an_unfinished_upgrade_in_the_record_is_not_silently_replaced(deploy: Any, account: Any, release: Any, work: pathlib.Path, tmp_path: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.parameters["/coa3/v3/deploy/record/release"] = {
        "Type": "String",
        "Value": json.dumps({"tag": "v1.0.9", "commit": "c" * 40, "state": "upgrading", "previous_tag": release.previous_tag, "previous_commit": release.previous_commit}),
    }
    arguments = ("upgrade", *LOCATION, "--tag", release.tag, "--work", work)
    code, out, _ = deploy(*arguments)
    assert code == 1 and "没做完的升级" in out and "--supersede v1.0.9" in out
    assert not account.journal()
    code, out, _ = deploy(*arguments, "--supersede", "v1.0.9")
    assert code == 0, out
    assert account.record()["previous_tag"] == release.previous_tag == "v1.0.8" and account.record()["state"] == "done"


def test_a_lost_state_file_still_knows_which_version_was_deployed_before(deploy: Any, account: Any, release: Any, work: pathlib.Path, tmp_path: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    assert deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", work)[0] == 1
    assert account.inputs()["LPCOA_RELEASE_TAG"] == release.tag  # 参数库里已经是新标签
    account.set_rules()
    # 换一个空的工作目录（状态文件没了）：升级前的版本从参数库的升级记录里来，不是从已经改过的标签来；
    # 主机上的作业还是同一次升级的那几个——做过的认领回来不重做，失败的那个照样报失败。
    other = tmp_path / "other"
    code, out, _ = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", other)
    assert code == 1 and f"现在部署的是 {release.previous_tag}" in out and "coa-phase-1" in out
    assert len(account.ran("deploy.sh")) == 1 and len(account.ran("fetch-bundle.sh")) == 1
    code, out, _ = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", other)
    assert code == 0, out
    assert len(account.ran("deploy.sh", "--phase", "1")) == 2 and len(account.ran("fetch-bundle.sh")) == 1
    assert account.record()["previous_tag"] == release.previous_tag


def test_doing_the_same_tag_again_after_it_finished_runs_everything_again(deploy: Any, account: Any, release: Any, work: pathlib.Path, tmp_path: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    assert deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", work)[0] == 0
    first = account.record()["run_id"]
    # 一份新的状态文件、同一个标签：要明说是重做；主机上上一次的作业不算这一次的结果
    code, out, _ = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", tmp_path / "refused")
    assert code == 1 and "--redo" in out and len(account.ran("deploy.sh")) == 2
    # 拒绝时说的 --redo 做什么，和带上它之后第 2 步说的是同一句，不会读成两回事
    means = "每一步照常重做，各版本清单里的一次性步骤一条都不过（升到这个版本时已经做过），每次升级都有的“读过差异”那一条照样要确认"
    assert f"加 --redo：{means}" in out
    code, out, _ = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", tmp_path / "again", "--redo")
    assert code == 0, out
    (summary,) = [line for line in out.splitlines() if "现在部署的是" in line]
    assert summary.endswith(f"要升到 {release.tag}；同一个版本再部署一遍（--redo）：{means}")
    assert account.record()["run_id"] != first
    assert len(account.ran("deploy.sh")) == 4 and len(account.ran("host-update.sh")) == 4
    # 标签没变：没有版本清单要过


def test_inputs_changed_in_the_middle_of_an_upgrade_stop_it(deploy: Any, upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "exit": 1})
    assert upgrade()[0] == 1
    account.set_rules()
    assert deploy("inputs", "set", *LOCATION, "LPCOA_CLASS_SIZE=31", "--execute")[0] == 0
    before = len(account.journal())
    code, out, _ = upgrade()
    assert code == 1 and "部署输入变了" in out
    assert len(account.journal()) == before
    # 改回去就能接着做
    assert deploy("inputs", "set", *LOCATION, f"LPCOA_CLASS_SIZE={fakes.good_values()['LPCOA_CLASS_SIZE']}", "--execute")[0] == 0
    assert upgrade()[0] == 0


def test_inputs_imported_with_the_target_tag_do_not_silently_skip_the_one_time_steps(upgrade: Any, account: Any, release: Any) -> None:
    """导入时把标签填成了要升到的那个：命令不能当成"没有版本要过"就往下走。"""
    account.seed_inputs({**_deployed(release), "LPCOA_RELEASE_TAG": release.tag, "SCL_EXPECT_COMMIT": release.commit})
    code, out, _ = upgrade()
    assert code == 1 and "标签填错了" in out and "inputs set" in out
    assert not account.journal() and account.record() is None
