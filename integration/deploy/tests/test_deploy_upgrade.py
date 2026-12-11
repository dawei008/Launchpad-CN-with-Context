"""一条升级命令：顺序、失败即停、断点续跑、一次性步骤的关口。下层工具、主机、账号都是假的（deploy_fakes.py）。"""

from __future__ import annotations

import io
import json
import os
import pathlib
import time
from typing import Any

import deploy_fakes
import preflight_fakes as fakes
import pytest
from lpcoa_deploy import conditions

LOCATION = ("--coa-prefix", "coa3", "--env", "v3")


def _deployed(release: Any) -> dict[str, str]:
    """参数库里现在的部署输入：部署着的是上一个标签。"""
    return {**fakes.good_values(), "LPCOA_RELEASE_TAG": release.previous_tag, "SCL_EXPECT_COMMIT": release.previous_commit}


@pytest.fixture
def work(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "work"


@pytest.fixture
def upgrade(deploy: Any, release: Any, work: pathlib.Path) -> Any:
    def _upgrade(*extra: str, read_diff: bool = True) -> tuple[int, str, str]:
        return deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", *extra, read_diff=read_diff)

    return _upgrade


def _steps(work: pathlib.Path, release: Any) -> dict[str, Any]:
    return json.loads((work / f"upgrade-{release.tag}.json").read_text(encoding="utf-8"))["steps"]


def test_an_upgrade_runs_every_lower_tool_once_in_the_fixed_order(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    code, out, err = upgrade()
    assert code == 0, out + err
    assert "升级完成" in out

    order = [(row["tool"], row["argv"][:2]) for row in account.journal() if row["tool"] != "aws"]
    tools = [tool for tool, _ in order]
    # 先 COA 的两个阶段，再控制台主机；每个阶段前后是预检，之后是保护设置
    first, second = (index for index, row in enumerate(account.journal()) if row["tool"] == "deploy.sh")
    update = [index for index, row in enumerate(account.journal()) if row["tool"] == "host-update.sh" and "--dry-run" not in row["argv"]]
    assert first < second < update[0]
    assert account.ran("deploy.sh", "v3", "--phase", "1", "--publish-assets-first")
    assert account.ran("deploy.sh", "v3", "--phase", "2", "--publish-assets-first")
    assert len(account.ran("deploy.sh")) == 2
    assert tools.count("host-update.sh") == 2  # 一次演练，一次更新
    assert account.ran("host-update.sh", "--ref", release.tag, "--with-cdk", "--dry-run")
    for step in ("3", "5c"):
        assert account.ran("lpcoa-preflight", "pre", step), step
    for step in ("3", "5c", "4a", "4b"):
        assert account.ran("lpcoa-preflight", "post", step), step
    # 控制台一侧的体检在任何改动之前做一次，升完之后再做一次
    journal = account.journal()
    checks = [index for index, row in enumerate(journal) if row["tool"] == "lpcoa-preflight" and row["argv"][:2] == ["post", "4b"]]
    assert len(checks) == 2 and checks[0] < min(i for i, row in enumerate(journal) if row["tool"] == "buildhost.py") and checks[1] > update[0]
    # 接过线的环境：升完之后接线工具的只读核对，参数全部来自部署输入
    values = fakes.good_values()
    (precheck,) = account.ran("coa-wiring", "precheck")
    assert precheck["argv"] == [
        "precheck", "--region", fakes.REGION, "--launchpad-env", "v3", "--gateway-name", values["LPCOA_GATEWAY_NAME"],
        "--target-name", values["LPCOA_TARGET_NAME"], "--runtime-arn", values["LPCOA_SERVICE_RUNTIME_ARN"],
        "--coa-prefix", "coa3", "--coa-env", "v3", "--identity-name", values["LPCOA_IDENTITY_NAME"],
        "--principal", values["LPCOA_SERVICE_PRINCIPAL"], "--profile", "operator",
    ]  # fmt: skip
    assert precheck["env"]["COA_WIRING_OUTPUT_DIR"] == str(work / "wiring")
    assert account.ran("cn_data_protection.py", "--phase", "1", "--enable")
    assert [row for row in account.ran("cn_data_protection.py", "--enable") if "--phase" not in row["argv"]]
    assert account.ran("buildhost.py", "start") and account.ran("buildhost.py", "verify") and account.ran("buildhost.py", "stop")
    (sent,) = account.ran("buildhost.py", "send-bundle", "--ref", release.tag, "--commit", release.commit)
    assert "--base" not in sent["argv"]  # 完整的包：控制台主机取的也是它，谁都不用先有上一次的提交
    assert account.ran("lpcoa-preflight", "snapshot") and account.ran("lpcoa-preflight", "compare")
    # 构建主机：取包、核对工具链、装依赖、取构建输入，都在那个提交的检出里
    assert account.ran("fetch-bundle.sh", "--commit", release.commit)
    assert account.ran("install-toolchain.sh", "--check")
    assert len(account.ran("cn-inregion-setup.sh")) == 2
    assert len(account.ran("fetch-build-inputs.sh")) == 2
    assert all(str(account.source_root / release.commit) in row["cwd"] for row in account.ran("deploy.sh"))

    # 每一步都记成通过
    steps = _steps(work, release)
    # 部署输入里没有测试账户：经密封路读一次的那一步记为“跳过”，不是“通过”；别的都通过
    assert {name for name, record in steps.items() if record["status"] != "passed"} == {"interceptor-smoke"}
    assert steps["interceptor-smoke"]["status"] == "skipped" and "LPCOA_SMOKE_USER_LOGIN" in steps["interceptor-smoke"]["message"]
    assert "跳过、没有做的步骤（不算通过" in out and "  interceptor-smoke：" in out
    assert out.index("升级完成") < out.index("跳过、没有做的步骤")
    assert account.record() == {
        "tag": release.tag, "commit": release.commit, "state": "done", "at": account.record()["at"],
        "previous_tag": release.previous_tag, "previous_commit": release.previous_commit, "run_id": account.record()["run_id"],
    }  # fmt: skip


def test_the_work_directory_it_makes_is_its_owners_only_and_the_lists_passed_are_counted(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    old = os.umask(0o022)
    try:
        code, out, _ = upgrade()
    finally:
        os.umask(old)
    assert code == 0, out
    # 和 init、up 建的一样：同一台操作机上别的用户进不去，读不到里面的快照和日志
    assert work.stat().st_mode & 0o777 == 0o700
    # 第 2 步说过哪几个版本的清单、各几条；每次都有的读差异那一条不算进哪个版本
    assert f"这次要过的版本清单：{deploy_fakes.BETWEEN_VERSION}（0 条）、{deploy_fakes.TARGET_VERSION}（0 条）；另有每次升级都有的“读过差异”那一条" in out


def test_a_work_directory_made_before_is_closed_to_others_too(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    work.mkdir(mode=0o755)
    work.chmod(0o755)
    assert upgrade()[0] == 0
    assert work.stat().st_mode & 0o777 == 0o700


def test_the_build_host_deploys_with_the_inputs_it_read_from_the_parameter_store(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    assert upgrade()[0] == 0
    # 参数库里的标签和提交换成了这一次的；别的输入一项没动
    stored = account.inputs()
    assert stored["LPCOA_RELEASE_TAG"] == release.tag and stored["SCL_EXPECT_COMMIT"] == release.commit
    assert {k: v for k, v in stored.items() if k not in ("LPCOA_RELEASE_TAG", "SCL_EXPECT_COMMIT")} == {
        k: v for k, v in _deployed(release).items() if k not in ("LPCOA_RELEASE_TAG", "SCL_EXPECT_COMMIT")
    }
    # 构建主机上的变量文件是它自己从参数库读出来的，与操作者机器上的导出物逐字相同
    on_host = (account.build_root / "lpcoa-v3.env").read_text(encoding="utf-8")
    assert on_host == (work / f"inputs-{release.tag}.env").read_text(encoding="utf-8")
    assert (account.build_root / "lpcoa-v3.env").stat().st_mode & 0o777 == 0o600
    assert [row for row in account.journal() if row["tool"] == "aws" and row["argv"][:2] == ["ssm", "get-parameters-by-path"]]
    # deploy.sh 看到的就是这些变量
    for row in account.ran("deploy.sh"):
        assert row["env"] == {
            "AWS_PROFILE": None, "AWS_REGION": fakes.REGION, "SCL_EXPECT_COMMIT": release.commit,
            "LPCOA_RELEASE_TAG": release.tag, "SCL_PREFIX": "coa3",
        }  # fmt: skip
    # 操作者机器上的下层工具用的是操作者的凭证配置
    assert all(row["env"]["AWS_PROFILE"] == "operator" for row in account.ran("lpcoa-preflight", "post"))
    # 命令只发给这两台主机
    assert {command["instance"] for command in account.commands} == {deploy_fakes.BUILD_INSTANCE, deploy_fakes.CONSOLE_INSTANCE}


def test_a_failed_stage_stops_everything_and_prints_the_lower_tools_own_output(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "exit": 17, "output": "UPDATE_ROLLBACK_COMPLETE coa3-v3-serve: the reason as CloudFormation gave it"})
    code, out, _ = upgrade()
    assert code == 1
    # 下层工具的输出原样在屏幕上，也在这一步的日志里
    assert "UPDATE_ROLLBACK_COMPLETE coa3-v3-serve: the reason as CloudFormation gave it" in out
    assert "退出码 17" in out and "停在第" in out and "coa-phase-2" in out
    log = (work / "logs" / release.tag / "coa-phase-2.log").read_text(encoding="utf-8")
    assert "the reason as CloudFormation gave it" in log
    # 没有重试，后面的一步都没做：没有开保护、没有碰控制台主机、没有关构建主机
    assert len(account.ran("deploy.sh", "--phase", "2")) == 1
    assert not [row for row in account.ran("cn_data_protection.py") if "--phase" not in row["argv"]]
    assert not account.ran("host-update.sh")
    assert not account.ran("buildhost.py", "stop")
    assert "构建主机还开着" in out
    # 关掉它的整条命令：配置名在前面（这个脚本没有 --profile），三个必需的参数都在
    assert (
        f"\n  AWS_PROFILE=operator python3 platform/buildhost/buildhost.py stop --stack-name lpcoa-v3-buildhost --region {fakes.REGION} --account-id {fakes.ACCOUNT}\n"
        in out[out.index("构建主机还开着") :]
    )
    steps = _steps(work, release)
    assert steps["coa-phase-2"]["status"] == "failed" and steps["coa-phase-2"]["exit_code"] == 17
    assert "protect-2" not in steps
    assert account.record()["state"] == "upgrading"


def test_the_serve_runtime_gets_its_policy_after_the_second_stage_and_before_the_console(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    """每次升级都重放一遍：阶段二可能换掉 serve 的 runtime（策略跟着没了），也可能多记一个调用方。放行谁不在命令行上：
    脚本从这一版的栈写进参数库的调用方里读。验证证明别人被拒；调用方照常读得到，由排在后面的冒烟和做完关口的那一条证明。"""
    account.seed_inputs(_deployed(release))
    code, out, err = upgrade()
    assert code == 0, out + err
    journal = account.journal()
    serve = [index for index, row in enumerate(journal) if row["tool"] == "cn_serve_runtime_policy.py"]
    assert [journal[index]["argv"] for index in serve] == [
        [command, "--region", fakes.REGION, "--resource-prefix", "coa3", "--env", "v3"] for command in ("put", "verify", "show")
    ]
    second = max(index for index, row in enumerate(journal) if row["tool"] == "deploy.sh")
    console = min(index for index, row in enumerate(journal) if row["tool"] == "host-update.sh")
    assert second < serve[0] and serve[-1] < console
    steps = _steps(work, release)
    assert [steps[name]["status"] for name in ("serve-policy-put", "serve-policy-verify", "serve-policy-show")] == ["passed"] * 3


def test_the_upgrade_waits_a_minute_between_putting_serves_policy_and_verifying_it(account: Any, release: Any, work: pathlib.Path) -> None:
    """The Deny takes a while to apply: a verify sent at once would find nobody refused. The wait is the command's
    own (65 seconds unless told otherwise; every other test here runs with none)."""
    from lpcoa_deploy import cli as deploy_cli  # noqa: PLC0415

    account.seed_inputs(_deployed(release))
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        time.sleep(min(seconds, 0.01))

    out = io.StringIO()
    code = deploy_cli.main(
        ["upgrade", *LOCATION, "--tag", release.tag, "--work", str(work), "--profile", "operator", "--confirm", f"{deploy_fakes.TARGET_VERSION}:coa-diff-read"],
        stdout=out, stderr=io.StringIO(), clients_for=account.clients_for, repo=release.repo,
        sleep=sleep, poll_seconds=0.05, channel_sleep=lambda seconds: time.sleep(0.01), settle_seconds=65.0, **account.layouts(),
    )  # fmt: skip
    assert code == 0, out.getvalue()
    waits = [seconds for seconds in slept if seconds > 30]
    assert len(waits) == 1 and 55 < waits[0] <= 65
    assert "放了资源策略之后至少等一分钟再验证" in out.getvalue()
    journal = account.journal()
    put, verify = (next(i for i, row in enumerate(journal) if row["tool"] == "cn_serve_runtime_policy.py" and row["argv"][0] == c) for c in ("put", "verify"))
    assert put < verify


def test_a_serve_policy_that_did_not_verify_is_verified_again_and_not_put_again(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "cn_serve_runtime_policy.py", "starts": ["verify"], "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and "步 serve-policy-verify" in out
    assert not account.ran("host-update.sh") and not account.ran("cn_serve_runtime_policy.py", "show")
    account.set_rules()
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("cn_serve_runtime_policy.py", "put")) == 1
    assert len(account.ran("cn_serve_runtime_policy.py", "verify")) == 2
    assert _steps(work, release)["serve-policy-verify"]["attempts"] == 2


def test_a_rerun_skips_what_passed_and_takes_up_at_the_failed_step(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "exit": 17})
    assert upgrade()[0] == 1
    before = len(account.journal())
    account.set_rules()
    code, out, _ = upgrade()
    assert code == 0, out
    assert "上次在这一步失败，这次重做" in out
    again = account.journal()[before:]
    # 阶段一、它的预检和保护、送代码包、构建主机上的准备都没有再做
    assert not [row for row in again if row["tool"] == "deploy.sh" and "1" in row["argv"]]
    assert not [row for row in again if row["tool"] in ("fetch-bundle.sh", "cn-inregion-setup.sh", "fetch-build-inputs.sh")]
    assert not [row for row in again if row["tool"] == "buildhost.py" and row["argv"][0] in ("start", "send-bundle")]
    assert not [row for row in again if row["tool"] == "lpcoa-preflight" and row["argv"][:2] in (["pre", "3"], ["post", "3"], ["pre", "5c"])]
    # 失败的那一步重做了一次，是主机上的另一个作业；之后一路做完
    assert len([row for row in again if row["tool"] == "deploy.sh"]) == 1
    steps = _steps(work, release)
    assert steps["coa-phase-2"]["attempts"] == 2 and steps["coa-phase-2"]["job"]["name"].endswith("-coa-phase-2-2")
    assert steps["coa-phase-1"]["attempts"] == 1
    assert account.record()["state"] == "done"
    # 做完之后再跑一遍：什么下层工具都不再调用
    done = len(account.journal())
    code, out, _ = upgrade()
    assert code == 0 and len(account.journal()) == done


@pytest.mark.parametrize(
    ("rule", "step", "untouched"),
    [
        ({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1}, "pre-3", "deploy.sh"),
        ({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": 1}, "post-3", "host-update.sh"),
        ({"tool": "cn_data_protection.py", "match": ["--phase", "1"], "exit": 1}, "protect-1", "host-update.sh"),
        ({"tool": "fetch-build-inputs.sh", "match": ["--check"], "exit": 1}, "build-inputs", "deploy.sh"),
        ({"tool": "install-toolchain.sh", "match": ["--check"], "exit": 1}, "host-checkout", "deploy.sh"),
        ({"tool": "buildhost.py", "match": ["send-bundle"], "exit": 1}, "send-bundle", "fetch-bundle.sh"),
        ({"tool": "lpcoa-preflight", "starts": ["compare"], "exit": 1}, "snapshot-after", "__nothing__"),
        ({"tool": "lpcoa-preflight", "starts": ["post", "4b"], "exit": 1}, "console-before", "buildhost.py"),
        ({"tool": "coa-wiring", "starts": ["precheck"], "exit": 1}, "wiring-precheck", "__nothing__"),
        ({"tool": "coa-wiring", "starts": ["check-namespaces"], "exit": 1}, "service-pin-check", "host-update.sh"),
        # serve 的资源策略放不上、或者别人没有被拒：停在控制台主机更新之前
        ({"tool": "cn_serve_runtime_policy.py", "starts": ["put"], "exit": 1}, "serve-policy-put", "host-update.sh"),
        ({"tool": "cn_serve_runtime_policy.py", "starts": ["verify"], "exit": 1}, "serve-policy-verify", "host-update.sh"),
    ],
)
def test_any_failed_check_or_step_stops_before_the_next_change(upgrade: Any, account: Any, release: Any, work: pathlib.Path, rule: dict, step: str, untouched: str) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules(rule)
    code, out, _ = upgrade()
    assert code == 1 and f"步 {step}" in out
    assert not account.ran(untouched)
    assert _steps(work, release)[step]["status"] == "failed"
    assert not account.ran("buildhost.py", "stop")


def test_the_dry_run_of_the_console_update_fails_before_anything_on_the_console_changes(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "host-update.sh", "match": ["--dry-run"], "exit": 1, "output": "a job is in flight"})
    code, out, _ = upgrade()
    assert code == 1 and "a job is in flight" in out and "console-plan" in out
    assert len(account.ran("host-update.sh")) == 1


def test_the_console_runs_the_new_releases_own_update_script_from_outside_the_checkout(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    assert upgrade()[0] == 0
    copy = account.console_root / "root" / f"host-update-{release.commit[:12]}.sh"
    assert copy.read_text(encoding="utf-8") == (release.repo / "launchpad/scripts/host-update.sh").read_text(encoding="utf-8")
    assert copy.read_text(encoding="utf-8").endswith("# new\n")
    checkout = str(account.console_root / "launchpad-coa-cn" / "launchpad")
    bundle = f"s3://{deploy_fakes.ARTIFACT_BUCKET}/bundles/{release.commit}.bundle"
    rehearsal, update = account.ran("host-update.sh")
    assert rehearsal["argv"][:5] == update["argv"][:5] == ["--root", checkout, "--ref", release.tag, "--bundle"]
    # 演练读的是已经取到主机上、核对过的那个文件；更新由脚本自己从制品桶取同一个对象
    assert rehearsal["argv"][5].endswith(f"/{release.commit}.bundle") and rehearsal["argv"][6:] == ["--with-cdk", "--dry-run"]
    assert update["argv"][5:] == [bundle, "--with-cdk"]
    copies = [row["argv"][2] for row in account.ran("aws", "s3", "cp") if "/bundles/" in row["argv"][2]]
    assert copies == [bundle, f"{bundle}.sha256"]
    # 主机上的检出没有远端：标签是从包里来的
    top = account.console_root / "launchpad-coa-cn"
    assert deploy_fakes._git(top, "remote") == ""  # noqa: SLF001
    assert deploy_fakes._git(top, "rev-parse", f"refs/tags/{release.tag}^{{commit}}") == release.commit  # noqa: SLF001


def test_an_update_script_that_differs_from_the_operators_checkout_is_not_run(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    # 控制台主机取到的标签指向别的内容：这里让操作者手里的检出里那份脚本与标签里的不一样
    (release.repo / ".git" / "info" / "exclude").write_text("", encoding="utf-8")
    deploy_fakes._git(release.repo, "update-index", "--assume-unchanged", "launchpad/scripts/host-update.sh")  # noqa: SLF001
    (release.repo / "launchpad/scripts/host-update.sh").write_text("#!/bin/sh\necho tampered\n", encoding="utf-8")
    code, out, _ = upgrade()
    assert code == 1 and "console-plan" in out and "FAILED" in out
    assert not account.ran("host-update.sh")


def test_the_health_check_must_report_the_new_version_and_commit(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    account.set_health(status="ok", version=deploy_fakes.PREVIOUS_VERSION, sha=release.previous_commit)
    code, out, _ = upgrade()
    assert code == 1 and "console-health" in out
    assert "version is not " + deploy_fakes.TARGET_VERSION in out
    assert len(account.ran("lpcoa-preflight", "post", "4b")) == 1  # 只有升级之前的那一次体检


def test_without_a_service_identity_the_5c_checks_are_left_out(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    values = _deployed(release)
    del values["SCL_MCP_SERVICE_IDENTITIES"]
    account.seed_inputs(values)
    code, out, _ = upgrade()
    assert code == 0, out
    assert not account.ran("lpcoa-preflight", "pre", "5c") and not account.ran("lpcoa-preflight", "post", "5c")
    assert not account.ran("coa-wiring")
    assert account.ran("lpcoa-preflight", "post", "4a")
    steps = _steps(work, release)
    assert not {"pre-5c", "service-pin-check"} & set(steps)
    # 没有专用服务就没有数据目标：网关拦截器不挂
    assert not account.ran("attach-interceptor.sh")
    assert not {"interceptor-plan", "interceptor-attach", "interceptor-check"} & set(steps)


# ---- 专用服务开放的数据域：阶段二之前只读核对 ----------------------------------------------------------------


def _wiring_argv(command: str, *extra: str) -> list[str]:
    values = fakes.good_values()
    return [
        command, "--region", fakes.REGION, "--launchpad-env", "v3", "--gateway-name", values["LPCOA_GATEWAY_NAME"],
        "--target-name", values["LPCOA_TARGET_NAME"], "--runtime-arn", values["LPCOA_SERVICE_RUNTIME_ARN"],
        "--coa-prefix", "coa3", "--coa-env", "v3", "--identity-name", values["LPCOA_IDENTITY_NAME"],
        "--principal", values["LPCOA_SERVICE_PRINCIPAL"],
        "--profile", "operator", *extra,
    ]  # fmt: skip


def _positions(account: Any) -> dict[str, int]:
    """流水里几件事各自的位置：两个阶段、核对数据域。"""
    found: dict[str, int] = {}
    for index, row in enumerate(account.journal()):
        if row["tool"] == "deploy.sh":
            found[f"phase-{row['argv'][row['argv'].index('--phase') + 1]}"] = index
        elif row["tool"] == "coa-wiring" and row["argv"][0] == "check-namespaces":
            found[row["argv"][0]] = index
    return found


def test_the_second_stage_is_not_deployed_until_the_control_item_reads_well(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    """控制项里开放的数据域读不懂时，专用通道的每次调用都被拒：停在阶段二之前。"""
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "coa-wiring", "starts": ["check-namespaces"], "exit": 1, "output": "pin.readable: expected, actual"})
    code, out, _ = upgrade()
    assert code == 1 and "pin.readable: expected, actual" in out
    assert account.ran("deploy.sh", "--phase", "1") and not account.ran("deploy.sh", "--phase", "2")
    assert not account.ran("lpcoa-preflight", "pre", "5c")
    # 处理完之后重跑：从这一步接着做，阶段一不重做
    account.set_rules()
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("deploy.sh", "--phase", "1")) == 1 and len(account.ran("deploy.sh", "--phase", "2")) == 1
    where = _positions(account)
    assert where["check-namespaces"] < where["phase-2"]


def test_an_upgrade_only_reads_the_namespaces_back(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """开放的数据域在控制项里，不经部署地换：升级不写它，只在阶段二之前读一遍。"""
    account.seed_inputs(_deployed(release))
    code, out, err = upgrade()
    assert code == 0, out + err
    assert not account.ran("coa-wiring", "set-namespaces")
    (check,) = account.ran("coa-wiring", "check-namespaces")
    assert check["argv"] == _wiring_argv("check-namespaces")
    # 开放哪些数据域是控制台里定的：升级里没有一条接线命令带着数据域去比
    assert not any("--namespace-id" in row["argv"] for row in account.ran("coa-wiring"))
    where = _positions(account)
    assert where["phase-1"] < where["check-namespaces"] < where["phase-2"]
    assert _steps(work, release)["service-pin-check"]["status"] == "passed"


def test_inputs_that_still_carry_the_namespaces_are_refused_before_anything_changes(upgrade: Any, account: Any, release: Any) -> None:
    """还带 namespaces 的服务身份配置：带着它升级，COA 的合成会在两个阶段都拒绝。在动任何东西之前就说出来。"""
    values = _deployed(release)
    identities = json.loads(values["SCL_MCP_SERVICE_IDENTITIES"])
    identities[0]["namespaces"] = [values["LPCOA_NAMESPACE_ID"]]
    values["SCL_MCP_SERVICE_IDENTITIES"] = json.dumps(identities, separators=(",", ":"))
    account.seed_inputs(values)
    code, out, _ = upgrade()
    assert code == 1 and "步 gate-start" in out  # 开始关口之前不拦：到关口，连同它的条目一起说
    assert "namespaces" in out and "把这一项去掉" in out
    assert account.journal() == [] and account.commands == [] and account.record() is None
    assert account.inputs() == values


def test_keep_buildhost_leaves_it_running(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    assert upgrade("--keep-buildhost")[0] == 0
    assert not account.ran("buildhost.py", "stop")


def test_plan_lists_every_step_and_touches_nothing(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    code, out, _ = upgrade("--plan")
    assert code == 0
    for step in ("tag", "inputs", "gate-start", "release", "coa-diff", "coa-phase-1", "service-pin-check",
                 "coa-phase-2", "console-update", "snapshot-after", "buildhost-stop"):  # fmt: skip
        assert f" {step}（" in out, step
    assert "scripts/deploy.sh v3 --phase 2 --publish-assets-first" in out
    assert "snapshot-before（本机，只读）给账户里原有的东西和账号级共享项拍升级前的快照" in out
    assert "coa-wiring set-namespaces" not in out and "coa-wiring check-namespaces" in out
    assert out.index(" coa-phase-1（") < out.index(" service-pin-check（") < out.index(" coa-phase-2（")
    assert "cdk diff --no-change-set" in out and f"{deploy_fakes.TARGET_VERSION}:coa-diff-read（人工确认）" in out
    # 控制台主机的代码也来自制品桶：演练时先把包取到主机上，更新时由脚本自己取
    bundle = f"s3://lpcoa-v3-artifacts-<account>-cn-northwest-1/bundles/{release.commit}.bundle"
    assert f'--ref {release.tag} --bundle "$work/{release.commit}.bundle" --with-cdk --dry-run' in out
    assert f"--ref {release.tag} --bundle {bundle} --with-cdk" in out and f'aws s3 cp "{bundle}"' in out
    assert "fetch --prune origin" not in out
    assert account.calls == [] and account.commands == [] and account.journal() == []
    assert not work.exists()


def test_status_reads_the_state_file_without_any_call(upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": 1})
    assert upgrade()[0] == 1
    calls = len(account.calls)
    code, out, _ = deploy("status", "--work", work, "--tag", release.tag)
    assert code == 0
    assert "coa-phase-1：通过" in out and "post-3：失败" in out and "coa-phase-2：没做" in out
    assert f"升级前是 {release.previous_tag}" in out
    assert len(account.calls) == calls


# ---- 读差异 -----------------------------------------------------------------------------

DIFF = """Stack coa3-v3-serve
Resources
[~] AWS::Lambda::Function Fn FnABC
[-] AWS::IAM::Policy OldPolicy OldPolicy123 destroy
[~] AWS::ECS::TaskDefinition Task Task456 replace
"""


def test_the_upgrade_stops_for_the_operator_to_read_the_diff_before_coa_changes(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "pnpm", "match": ["diff"], "output": DIFF})
    code, out, _ = upgrade(read_diff=False)
    assert code == 1 and "gate-coa" in out
    # 差异是只读地做的：不建变更集，整个应用，上下文由部署脚本自己的库组装，打包用的镜像源只在这一条命令上
    (diff,) = account.ran("pnpm")
    assert diff["argv"] == ["--filter", "coa-infra", "exec", "cdk", "diff", "--no-change-set", "--context", "env=v3", "--context", "resource_prefix=coa3"]
    assert diff["env"]["UV_DEFAULT_INDEX"] == fakes.good_values()["SCL_BUNDLING_PIP_INDEX_URL"]
    assert str(account.source_root / release.commit / "coa") == diff["cwd"]
    # 全文在屏幕上和本机的日志里；删除和替换的行另外列出来
    log = (work / "logs" / release.tag / "coa-diff.log").read_text(encoding="utf-8")
    marks = log.split("==== 要对着版本说明读的行（删除、替换） ====")[1]
    assert "AWS::IAM::Policy OldPolicy" in marks and "Task456 replace" in marks and "AWS::Lambda::Function" not in marks
    assert "AWS::Lambda::Function Fn FnABC" in log
    # 停下来说清楚要看什么，COA 一步没动
    assert f"{deploy_fakes.TARGET_VERSION}:coa-diff-read" in out and "专用 runtime 那一项消失" in out and str(work / "logs" / release.tag / "coa-diff.log") in out
    assert not account.ran("deploy.sh")
    # 确认之后接着做；差异不重做
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("pnpm")) == 1 and len(account.ran("deploy.sh")) == 2


def test_a_diff_that_could_not_read_the_account_is_a_failure_not_a_diff(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "pnpm", "match": ["diff"], "output": "User is not authorized: AccessDenied on cloudformation:GetTemplate"})
    code, out, _ = upgrade()
    assert code == 1 and "coa-diff" in out and "AccessDenied" in out
    assert not account.ran("deploy.sh")
    account.set_rules({"tool": "pnpm", "match": ["diff"], "exit": 3, "output": "synth failed"})
    code, out, _ = upgrade()
    assert code == 1 and "synth failed" in out and "cdk diff exited 3" in out


# ---- 拒绝 -------------------------------------------------------------------------------


def test_it_must_run_in_the_checkout_of_the_tag(deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    code, _, err = deploy("upgrade", *LOCATION, "--tag", release.previous_tag, "--work", work)
    assert code == 2 and "发布标签的检出里" in err
    (release.repo / "stray.txt").write_text("x", encoding="utf-8")
    code, _, err = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", work)
    assert code == 2 and "不干净" in err
    assert account.calls == [] and account.journal() == []


def test_a_frozen_environment_and_a_work_directory_inside_the_checkout_are_refused(deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    code, _, err = deploy("upgrade", "--coa-prefix", "coa", "--env", "dev", "--tag", release.tag, "--work", work)
    assert code == 2 and "冻结" in err
    code, _, err = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", release.repo / "work")
    assert code == 2 and "仓库之外" in err
    assert account.calls == []


def test_an_empty_store_says_to_import_first(upgrade: Any, account: Any) -> None:
    code, out, _ = upgrade()
    assert code == 1 and "inputs import" in out
    assert not account.journal()


def test_a_state_file_of_another_upgrade_is_refused(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    work.mkdir()
    (work / f"upgrade-{release.tag}.json").write_text(
        json.dumps({"schema": 1, "identity": {"coa_prefix": "coa3", "env": "v4", "region": fakes.REGION, "tag": release.tag, "commit": release.commit}, "steps": {}}),
        encoding="utf-8",
    )
    code, _, err = upgrade()
    # 说得出是哪一项、文件里是什么、这一次是什么，和两条出路
    assert code == 2 and "记的是另一次运行" in err
    assert "env：文件里是 v4，这一次是 v3" in err and str(work / f"upgrade-{release.tag}.json") in err
    assert "换一个工作目录" in err and "挪走" in err


# ---- 一次性步骤的关口 ---------------------------------------------------------------------

ITEMS = [
    {"id": "pin", "gate": "coa", "kind": "confirm", "title": "先写数据域的控制项", "why": "新版从控制项读数据域", "how": "照报告里的两条命令做并读回", "who": "操作者"},
    {"id": "partition", "gate": "console", "kind": "confirm", "title": "清共享分区", "why": "新版不再读它", "how": "所有者看过清单同意之后再清", "who": "所有者"},
    {"id": "inventory", "gate": "start", "kind": "check", "title": "只读清点", "why": "有残留就不能升", "run": ["integration/deploy/lpcoa-preflight", "post", "4b", "--env-file", "{env_file}"]},
]


@pytest.fixture
def gated(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """带一次性步骤的发布检出（覆盖默认的那个）。"""
    from lpcoa_preflight import guard  # noqa: PLC0415

    directory = tmp_path / "gated"
    directory.mkdir()
    home = directory / "fake"
    monkeypatch.setenv("LPCOA_FAKE_DIR", str(home))
    release = deploy_fakes.Release(directory, home, items=ITEMS)
    monkeypatch.setattr(guard, "VERSION_FILE", release.repo / "VERSION")
    account = deploy_fakes.Account(directory, release)
    return release, account


def _run(release: Any, account: Any, work: pathlib.Path, *extra: str) -> tuple[int, str, str]:
    import io  # noqa: PLC0415
    import time  # noqa: PLC0415

    from lpcoa_deploy import cli  # noqa: PLC0415

    stdout, stderr = io.StringIO(), io.StringIO()
    code = cli.main(
        ["upgrade", *LOCATION, "--tag", release.tag, "--work", str(work), "--confirm", f"{deploy_fakes.TARGET_VERSION}:coa-diff-read", *extra],
        stdout=stdout, stderr=stderr,
        clients_for=account.clients_for, repo=release.repo, sleep=time.sleep, poll_seconds=0.05,
        channel_sleep=lambda seconds: time.sleep(0.01), **account.layouts(),
    )  # fmt: skip
    return code, stdout.getvalue(), stderr.getvalue()


def test_a_one_time_step_stops_the_upgrade_at_its_gate_until_it_is_confirmed(gated: Any, work: pathlib.Path) -> None:
    release, account = gated
    account.seed_inputs(_deployed(release))
    code, out, _ = _run(release, account, work)
    # 停在 COA 之前：只读的清点跑过了，COA 一步没动
    assert code == 1 and "gate-coa" in out
    assert f"{deploy_fakes.TARGET_VERSION}:pin" in out and "先写数据域的控制项" in out and "照报告里的两条命令做并读回" in out
    assert f"--confirm {deploy_fakes.TARGET_VERSION}:pin" in out
    assert account.ran("lpcoa-preflight", "post", "4b", "--env-file")  # start 关口的只读核对
    assert not account.ran("deploy.sh")

    # 确认之后往下走，停在下一个关口：COA 已经升完，控制台主机没动
    code, out, _ = _run(release, account, work, "--confirm", f"{deploy_fakes.TARGET_VERSION}:pin")
    assert code == 1 and "gate-console" in out and "所有者" in out
    assert len(account.ran("deploy.sh")) == 2 and not account.ran("host-update.sh")

    # 确认记在状态文件里：下一次不用再给前一条
    code, out, _ = _run(release, account, work, "--confirm", f"{deploy_fakes.TARGET_VERSION}:partition")
    assert code == 0, out
    state = json.loads((work / f"upgrade-{release.tag}.json").read_text(encoding="utf-8"))
    assert sorted(state["confirmations"]) == [f"{deploy_fakes.TARGET_VERSION}:{name}" for name in ("coa-diff-read", "partition", "pin")]


def test_a_failed_read_only_check_of_a_version_stops_before_anything_changes(gated: Any, work: pathlib.Path) -> None:
    release, account = gated
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "4b"], "exit": 1, "output": "3 rows left in the old table"})
    code, out, _ = _run(release, account, work)
    assert code == 1 and "gate-start" in out and "3 rows left in the old table" in out
    # 参数库里的标签还是旧的，升级记录也没有写
    assert account.inputs()["LPCOA_RELEASE_TAG"] == release.previous_tag and account.record() is None
    assert not account.ran("buildhost.py")


def test_confirming_something_that_is_not_asked_is_refused(gated: Any, work: pathlib.Path) -> None:
    release, account = gated
    account.seed_inputs(_deployed(release))
    code, out, _ = _run(release, account, work, "--confirm", f"{deploy_fakes.TARGET_VERSION}:pni")
    assert code == 1 and "不是这次升级要确认的条目" in out
    assert not account.ran("buildhost.py")


def test_a_version_without_its_list_is_refused(upgrade: Any, account: Any, release: Any) -> None:
    account.seed_inputs(_deployed(release))
    deploy_fakes._git(release.repo, "rm", "-q", f"integration/deploy/upgrades/{deploy_fakes.TARGET_VERSION}.json")  # noqa: SLF001
    deploy_fakes._git(release.repo, "commit", "-q", "-m", "no list")  # noqa: SLF001
    deploy_fakes._git(release.repo, "tag", "-f", release.tag)  # noqa: SLF001
    code, out, _ = upgrade()
    assert code in (1, 2)
    assert f"{deploy_fakes.TARGET_VERSION}.json" in out and "没有人写下来过" in out
    assert not account.ran("buildhost.py")


def test_a_release_that_carries_no_list_at_all_says_so_in_the_plan_and_changes_nothing(upgrade: Any, account: Any, release: Any) -> None:
    """一份清单也不带的检出（第一个版本）：``upgrades/`` 下只有 README。计划照常打出来，四个关口下面写的是“没有更早的版本可以升到它”；
    真的去升，在读清单那一步停下，什么都没有动。"""
    account.seed_inputs(_deployed(release))
    deploy_fakes._git(release.repo, "rm", "-q", "-r", conditions.DIRECTORY)  # noqa: SLF001
    (release.repo / conditions.DIRECTORY).mkdir(parents=True)
    (release.repo / conditions.DIRECTORY / "README.md").write_text("# 清单的写法\n", encoding="utf-8")
    deploy_fakes._git(release.repo, "add", "-A")  # noqa: SLF001
    deploy_fakes._git(release.repo, "commit", "-q", "-m", "no list at all")  # noqa: SLF001
    deploy_fakes._git(release.repo, "tag", "-f", release.tag)  # noqa: SLF001
    code, out, _ = upgrade("--plan")
    assert code == 0 and out.count("一份升级清单也没有") == len(conditions.GATES), out
    assert "建一份" not in out and "没有人写下来过" not in out
    code, out, _ = upgrade()
    assert code in (1, 2) and "一份升级清单也没有" in out and f"没有更早的版本可以升到 {deploy_fakes.TARGET_VERSION}" in out
    assert not account.ran("buildhost.py")


def test_an_upgrade_holds_the_environment_lock_and_stops_at_somebody_elses(upgrade: Any, account: Any, release: Any) -> None:
    lock = "/coa3/v3/deploy/record/lock"
    account.seed_inputs(_deployed(release))
    account.parameters[lock] = {"Value": json.dumps({"run_id": "abc123", "command": "up", "tag": "v1.0.9", "at": "2026-12-02T00:00:00Z"}), "Type": "String"}
    code, out, _ = upgrade()
    assert code == 1 and "另有一次 up（编号 abc123" in out and "--break-lock abc123" in out
    assert not [row for row in account.journal() if row["tool"] != "aws"]
    code, out, err = upgrade("--break-lock", "abc123")
    assert code == 0, out + err
    assert lock not in account.parameters and f"ssm:DeleteParameter {lock}" in account.calls



# ---- 网关拦截器（契约修订 18）----


def test_the_upgrade_attaches_the_gateway_interceptor_after_the_console_is_updated(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """提问人的数据令牌只有网关上的拦截器打得开：控制台更新之后，升级命令在控制台主机上演练、挂接、
    只读核对，各一次；排在接线的只读核对和升级后的快照之前，这两步看到的就是挂好之后的网关。"""
    account.seed_inputs(_deployed(release))
    code, out, err = upgrade()
    assert code == 0, out + err
    journal = account.journal()
    attach = account.ran("attach-interceptor.sh")
    root = attach[0]["argv"][1]
    runtime = _deployed(release)["LPCOA_SERVICE_RUNTIME_ARN"]
    # 演练和挂接都带着数据服务的那把钥（读自参数库，mcp 栈建钥时写的）；核对要求台账里记着它
    key = ["--coa-user-token-key", fakes.USER_TOKEN_KEY]
    assert [row["argv"] for row in attach] == [
        ["--root", root, *key], ["--root", root, "--apply", *key],
        ["--root", root, "--check", "--coa-runtime-arn", runtime, "--require-data-key", *key]]
    assert root.endswith("/launchpad")
    # 部署输入里没有测试账户：经密封路真的读一次这一步不做，并且说了缺什么
    assert not account.ran("coa-wiring", "smoke-user-token")
    assert "确认走的是密封路”这一次没有做" in out and "LPCOA_SMOKE_USER_LOGIN" in out
    updated = next(index for index, row in enumerate(journal) if row["tool"] == "host-update.sh" and "--dry-run" not in row["argv"])
    places = [journal.index(row) for row in attach]
    assert updated < places[0] < places[1] < places[2]
    assert places[2] < journal.index(account.ran("coa-wiring", "precheck")[0])
    after = [index for index, row in enumerate(journal) if row["tool"] == "lpcoa-preflight" and row["argv"][:1] == ["compare"]]
    assert after and places[2] < after[-1]
    steps = _steps(work, release)
    assert [steps[name]["status"] for name in ("interceptor-plan", "interceptor-attach", "interceptor-check")] == ["passed"] * 3


@pytest.mark.parametrize(
    ("words", "step", "not_run"),
    [(["--root"], "interceptor-plan", "--apply"), (["--apply"], "interceptor-attach", "--check"), (["--check"], "interceptor-check", None)],
)
def test_a_failed_interceptor_step_stops_the_upgrade_where_it_is(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path, words: list[str], step: str, not_run: str | None
) -> None:
    """演练不过就不挂；挂接不过就不往下核对；核对不过，升级不算完成。"""
    account.seed_inputs(_deployed(release))
    account.set_rules({"tool": "attach-interceptor.sh", "match": words, "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and f"步 {step}" in out
    assert _steps(work, release)[step]["status"] == "failed"
    if not_run is not None:
        assert not account.ran("attach-interceptor.sh", not_run)
    assert not account.ran("coa-wiring", "precheck") and not account.ran("buildhost.py", "stop")
    assert "升级完成" not in out


@pytest.mark.parametrize(
    ("parameter", "said"),
    [
        (None, "参数库里读不到 /coa3/mcp/service/launchpad/user-token-key-arn"),
        ({"Value": "alias/launchpad-coa-user-token-v3", "Type": "String"}, "不是一把 KMS 钥的 ARN"),
        ({"Value": fakes.USER_TOKEN_KEY, "Type": "SecureString"}, "不是一把 KMS 钥的 ARN"),
        ({"Value": "", "Type": "String"}, "不是一把 KMS 钥的 ARN"),
    ],
)
def test_without_the_data_services_key_nothing_is_attached(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path, parameter: dict[str, str] | None, said: str
) -> None:
    """没有钥的挂接等于继续密封明文令牌：读不到钥（阶段二没有建它，部署输入的服务身份里缺那两项），升级停在演练那一步，
    控制台主机上的挂接脚本一次也没有跑，并且说了缺的是什么。"""
    account.seed_inputs(_deployed(release))
    name = "/coa3/mcp/service/launchpad/user-token-key-arn"
    if parameter is None:
        del account.public_parameters[name]
    else:
        account.public_parameters[name] = parameter
    code, out, _ = upgrade()
    assert code == 1 and "步 interceptor-plan" in out and said in out and "没有去挂接" in out
    assert not account.ran("attach-interceptor.sh") and not account.ran("cn_service_runtime_policy.py")
    assert "升级完成" not in out and account.record()["state"] != "done"
    if parameter is None:
        assert "userTokenSealerRoleArn" in out and "1.0.11 的升级清单" in out
    # 钥在了，同一条命令接着做完
    account.public_parameters[name] = {"Value": fakes.USER_TOKEN_KEY, "Type": "String"}
    code, out, _ = upgrade()
    assert code == 0, out
    assert len(account.ran("attach-interceptor.sh")) == 3


def test_the_data_service_takes_sealed_tokens_only_once_the_console_seals(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    """控制项的翻转是升级命令自己的一步，排在挂接、核对、快照比对之后，做完关口和升级记录之前：
    控制台确实在加密了，专用服务才不再认明文。写一次，再只读核对一次。"""
    account.seed_inputs(_deployed(release))
    code, out, err = upgrade()
    assert code == 0, out + err
    journal = account.journal()
    form = [index for index, row in enumerate(journal) if row["tool"] == "cn_service_runtime_policy.py"]
    wanted = ["token-form", "--form", "sealed", "--name", "launchpad", "--region", fakes.REGION, "--resource-prefix", "coa3", "--env", "v3"]
    assert [journal[index]["argv"] for index in form] == [wanted, [*wanted[:3], "--check-only", *wanted[3:]]]
    attached = max(index for index, row in enumerate(journal) if row["tool"] == "attach-interceptor.sh")
    compared = max(index for index, row in enumerate(journal) if row["tool"] == "lpcoa-preflight" and row["argv"][:1] == ["compare"])
    stopped = min(index for index, row in enumerate(journal) if row["tool"] == "buildhost.py" and row["argv"][:1] == ["stop"])
    assert attached < compared < form[0] < form[1] < stopped
    from lpcoa_deploy import upgrade as upgrade_module  # noqa: PLC0415

    ids = [spec.id for spec in upgrade_module.SPECS]
    assert ids[ids.index("user-token-form") - 1 : ids.index("user-token-form") + 3] == ["snapshot-after", "user-token-form", "gate-finish", "record"]
    assert _steps(work, release)["user-token-form"]["status"] == "passed"


@pytest.mark.parametrize(
    "rule",
    [
        {"tool": "cn_service_runtime_policy.py", "starts": ["token-form", "--form", "sealed", "--name"], "exit": 1},  # 写不进去
        {"tool": "cn_service_runtime_policy.py", "match": ["--check-only"], "exit": 1},  # 写了，读回来不是 sealed
    ],
)
def test_a_flip_that_failed_or_did_not_read_back_stops_before_the_upgrade_is_recorded(
    upgrade: Any, account: Any, release: Any, work: pathlib.Path, rule: dict[str, Any]
) -> None:
    account.seed_inputs(_deployed(release))
    account.set_rules(rule)
    code, out, _ = upgrade()
    assert code == 1 and "步 user-token-form" in out and "升级完成" not in out
    assert account.record()["state"] != "done" and not account.ran("buildhost.py", "stop")
    account.set_rules()
    assert upgrade()[0] == 0


def test_an_environment_without_a_service_identity_has_no_form_to_flip(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    values = _deployed(release)
    del values["SCL_MCP_SERVICE_IDENTITIES"]
    account.seed_inputs(values)
    code, out, err = upgrade()
    assert code == 0, out + err
    assert not account.ran("cn_service_runtime_policy.py") and not account.ran("attach-interceptor.sh")
    assert "user-token-form" not in _steps(work, release)  # 和挂接的几步一样：没有服务身份，这一步不在这次升级里


SEALED_SMOKE_INPUTS = {"LPCOA_SMOKE_USER_LOGIN": "smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER": "lpcoa-smoke-reader-password-v3"}


def _with_smoke_account(account: Any, release: Any) -> dict[str, str]:
    values = {"LPCOA_CONSOLE_WORKSPACE_ID": "default", **_deployed(release), **SEALED_SMOKE_INPUTS}
    account.seed_inputs(values)
    # 入口的 CA 证书是公开的明文参数：升级命令读的参数值只有这一个
    account.public_parameters["/coa3/v3/entry/ca-certificate"] = {"Value": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----", "Type": "String"}
    return values


def test_with_a_test_account_the_upgrade_reads_data_once_through_the_sealed_path(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """挂接和只读核对之后，以测试账户本人经控制台读一次数据；接线工具被要求网关上必须有拦截器，所以读到就是经密封路读到的。"""
    values = _with_smoke_account(account, release)
    code, out, err = upgrade()
    assert code == 0, out + err
    (sealed,) = account.ran("coa-wiring", "smoke-user-token")
    # 读数据的冒烟要一个数据域：接线工具没有它就以退出码 2 拒绝
    assert sealed["argv"][sealed["argv"].index("--namespace-id") + 1] == values["LPCOA_NAMESPACE_ID"]
    assert sealed["argv"][-17:] == [
        "--execute", "--coa-checks", "--require-interceptor", "--user-granted", "yes",
        "--console-url", values["SCL_LAUNCHPAD_ORIGIN"], "--console-ca-file", str(work / "entry-ca.pem"),
        "--console-workspace", values["LPCOA_CONSOLE_WORKSPACE_ID"], "--idp-issuer", values["LPCOA_ENTRY_ORIGIN"] + "/idp/realms/platform",
        "--user-login", "smoke-reader", "--user-password-parameter", "lpcoa-smoke-reader-password-v3",
    ]  # fmt: skip
    journal = account.journal()
    assert journal.index(sealed) > journal.index(account.ran("attach-interceptor.sh", "--check")[0])
    assert journal.index(sealed) < journal.index(account.ran("coa-wiring", "precheck")[0])
    assert "BEGIN CERTIFICATE" in (work / "entry-ca.pem").read_text(encoding="utf-8")
    assert "这一次没有做" not in out and _steps(work, release)["interceptor-smoke"]["status"] == "passed"
    assert "跳过、没有做的步骤" not in out


def test_a_sealed_path_that_reads_no_data_stops_the_upgrade(upgrade: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    _with_smoke_account(account, release)
    account.set_rules({"tool": "coa-wiring", "match": ["--require-interceptor"], "exit": 1})
    code, out, _ = upgrade()
    assert code == 1 and "步 interceptor-smoke" in out and "升级完成" not in out
    assert _steps(work, release)["interceptor-smoke"]["status"] == "failed"
    assert not account.ran("coa-wiring", "precheck") and not account.ran("buildhost.py", "stop")



def test_status_lists_the_step_that_was_not_done_as_skipped_not_as_passed(upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    account.seed_inputs(_deployed(release))
    assert upgrade()[0] == 0
    code, out, _ = deploy("status", "--work", work, "--tag", release.tag)
    assert code == 0
    (line,) = [row for row in out.splitlines() if "interceptor-smoke：" in row]
    assert "跳过（没有做，不算通过）" in line and "通过（" not in line.replace("不算通过", "")
    assert "确认走的是密封路”这一次没有做" in out and "全部通过" not in out


# ---- 开始关口的条目要人改部署输入 --------------------------------------------------------------

START_ITEMS = [
    {"id": "accounts", "gate": "start", "kind": "confirm", "title": "核对要用的测试账户写进了部署输入", "why": "到了后面才找人，升级就停在那里等",
     "how": "integration/deploy/lpcoa-deploy inputs set … LPCOA_SMOKE_USER_LOGIN=<登录名> LPCOA_SMOKE_USER_PASSWORD_PARAMETER=<参数名>", "who": "操作者"},
    {"id": "pin", "gate": "coa", "kind": "confirm", "title": "先写数据域的控制项", "why": "新版从控制项读数据域", "how": "照手册做并读回", "who": "操作者"},
]  # fmt: skip


@pytest.fixture
def asked(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """一个版本的清单在开始关口要人改部署输入（例如把测试账户写进去）。"""
    from lpcoa_preflight import guard  # noqa: PLC0415

    directory = tmp_path / "asked"
    directory.mkdir()
    home = directory / "fake"
    monkeypatch.setenv("LPCOA_FAKE_DIR", str(home))
    release = deploy_fakes.Release(directory, home, items=START_ITEMS)
    monkeypatch.setattr(guard, "VERSION_FILE", release.repo / "VERSION")
    account = deploy_fakes.Account(directory, release)
    account.seed_inputs({"LPCOA_CONSOLE_WORKSPACE_ID": "default", **_deployed(release)})
    account.public_parameters["/coa3/v3/entry/ca-certificate"] = {"Value": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----", "Type": "String"}
    return release, account


def _inputs_set(release: Any, account: Any, *assignments: str) -> None:
    import io  # noqa: PLC0415

    from lpcoa_deploy import cli  # noqa: PLC0415

    stdout, stderr = io.StringIO(), io.StringIO()
    code = cli.main(["inputs", "set", *LOCATION, *assignments, "--execute"], stdout=stdout, stderr=stderr, clients_for=account.clients_for, repo=release.repo)
    assert code == 0, stdout.getvalue() + stderr.getvalue()


ACCOUNTS = f"{deploy_fakes.TARGET_VERSION}:accounts"
PIN = f"{deploy_fakes.TARGET_VERSION}:pin"


@pytest.mark.parametrize(
    "asked_for",
    [
        ("LPCOA_SMOKE_USER_LOGIN=smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER=lpcoa-smoke-reader-password-v3"),  # 清单让人写进测试账户的那一种
        ("LPCOA_CLASS_SIZE=31",),  # 任何一项：这不是给某一条清单开的口子
    ],
)
def test_inputs_changed_at_the_start_gate_as_its_items_ask_are_the_ones_the_upgrade_uses(asked: Any, work: pathlib.Path, asked_for: tuple[str, ...]) -> None:
    """命令停在开始关口，条目要人改部署输入；照做、带确认重跑，接着走——用的是改过之后的输入，两台主机读到的也是。"""
    release, account = asked
    code, out, _ = _run(release, account, work)
    assert code == 1 and "gate-start" in out and "inputs set" in out and f"--confirm {ACCOUNTS}" in out
    assert account.record() is None and not account.ran("buildhost.py")  # 停在这里时什么都还没改

    _inputs_set(release, account, *asked_for)
    code, out, _ = _run(release, account, work, "--confirm", ACCOUNTS)
    assert "部署输入变了" not in out, out
    assert code == 1 and "gate-coa" in out and f"--confirm {PIN}" in out  # 过了开始关口，停在下一个关口
    # 构建主机读到的就是改过之后的那一份，与操作者机器上的导出物逐字相同
    on_host = (account.build_root / "lpcoa-v3.env").read_text(encoding="utf-8")
    assert on_host == (work / f"inputs-{release.tag}.env").read_text(encoding="utf-8")
    for assignment in asked_for:
        assert assignment in on_host.replace('"', "").replace("'", "")


def test_inputs_changed_after_the_start_gate_still_stop_the_upgrade(asked: Any, work: pathlib.Path) -> None:
    """保护还在：开始关口过了（升级记录写了、构建主机读过输入）之后输入再变，照旧拒绝；改回去接着做。"""
    release, account = asked
    assert _run(release, account, work)[0] == 1
    _inputs_set(release, account, "LPCOA_SMOKE_USER_LOGIN=smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER=lpcoa-smoke-reader-password-v3")
    code, out, _ = _run(release, account, work, "--confirm", ACCOUNTS)
    assert code == 1 and "gate-coa" in out and account.record()["state"] == "upgrading"

    _inputs_set(release, account, "LPCOA_CLASS_SIZE=31")
    before = len(account.journal())
    code, out, _ = _run(release, account, work, "--confirm", PIN)
    assert code == 1 and "步 inputs" in out and "部署输入变了" in out and "开始关口" in out
    assert len(account.journal()) == before and not account.ran("deploy.sh")

    _inputs_set(release, account, f"LPCOA_CLASS_SIZE={fakes.good_values()['LPCOA_CLASS_SIZE']}")
    code, out, _ = _run(release, account, work, "--confirm", PIN)
    assert code == 0, out
    # 开始关口里写进去的测试账户，升级后面真的用上了
    (sealed,) = account.ran("coa-wiring", "smoke-user-token")
    assert sealed["argv"][-4:] == ["--user-login", "smoke-reader", "--user-password-parameter", "lpcoa-smoke-reader-password-v3"]


def test_a_start_gate_that_stops_twice_takes_the_inputs_as_they_are_when_it_passes(asked: Any, work: pathlib.Path) -> None:
    """开始关口没过之前重跑几次都一样：每次读到的输入就是这次的，定下来的是关口通过时的那一份。"""
    release, account = asked
    assert _run(release, account, work)[0] == 1
    _inputs_set(release, account, "LPCOA_CLASS_SIZE=31")
    code, out, _ = _run(release, account, work)  # 改了一项，还没确认：仍停在开始关口，不是停在读输入
    assert code == 1 and "步 gate-start" in out and "部署输入变了" not in out
    _inputs_set(release, account, "LPCOA_CLASS_SIZE=32")
    code, out, _ = _run(release, account, work, "--confirm", ACCOUNTS)
    assert code == 1 and "gate-coa" in out and "部署输入变了" not in out
    assert "LPCOA_CLASS_SIZE=32" in (account.build_root / "lpcoa-v3.env").read_text(encoding="utf-8").replace('"', "").replace("'", "")


#: 上一次升级写进部署输入、之后撤掉了的那个测试账户。
RETIRED_ACCOUNT = {"LPCOA_SMOKE_USER_LOGIN": "retired-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER": "lpcoa-retired-reader-password-v3"}


def test_a_test_account_left_in_the_inputs_by_the_last_upgrade_is_replaced_at_the_start_gate(asked: Any, work: pathlib.Path) -> None:
    """输入里已经有一个测试账户、而它已经撤掉：开始关口里换成新的，带确认重跑，挂接之后读数据用的是新的那一个。"""
    release, account = asked
    account.seed_inputs(RETIRED_ACCOUNT)
    assert _run(release, account, work)[0] == 1
    _inputs_set(release, account, "LPCOA_SMOKE_USER_LOGIN=smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER=lpcoa-smoke-reader-password-v3")
    code, out, _ = _run(release, account, work, "--confirm", ACCOUNTS)
    assert code == 1 and "gate-coa" in out and "部署输入变了" not in out
    code, out, _ = _run(release, account, work, "--confirm", PIN)
    assert code == 0, out
    (sealed,) = account.ran("coa-wiring", "smoke-user-token")
    assert sealed["argv"][-4:] == ["--user-login", "smoke-reader", "--user-password-parameter", "lpcoa-smoke-reader-password-v3"]
    assert "retired-reader" not in json.dumps(account.journal())


def test_a_test_account_left_in_the_inputs_can_be_taken_out_at_the_start_gate(asked: Any, work: pathlib.Path) -> None:
    """不换、只去掉：这两项在这一版的变量清单里，照样去得掉；挂接之后读数据的那一步记为跳过并写明缺哪一项，升级做完。"""
    release, account = asked
    account.seed_inputs(RETIRED_ACCOUNT)
    assert _run(release, account, work)[0] == 1
    _inputs_remove(release, account, *RETIRED_ACCOUNT)
    assert not set(RETIRED_ACCOUNT) & set(account.inputs())
    assert _run(release, account, work, "--confirm", ACCOUNTS)[0] == 1
    code, out, _ = _run(release, account, work, "--confirm", PIN)
    assert code == 0, out
    assert not account.ran("coa-wiring", "smoke-user-token")
    assert "跳过、没有做的步骤" in out and "LPCOA_SMOKE_USER_LOGIN" in out


def test_a_test_account_cannot_be_taken_out_once_the_start_gate_has_passed(asked: Any, work: pathlib.Path) -> None:
    """测试账户要等升级命令做完之后再去掉：过了开始关口去掉，命令停在读输入那一步。"""
    release, account = asked
    account.seed_inputs({"LPCOA_SMOKE_USER_LOGIN": "smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER": "lpcoa-smoke-reader-password-v3"})
    assert _run(release, account, work)[0] == 1
    assert _run(release, account, work, "--confirm", ACCOUNTS)[0] == 1
    _inputs_remove(release, account, "LPCOA_SMOKE_USER_LOGIN", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER")
    code, out, _ = _run(release, account, work, "--confirm", PIN)
    assert code == 1 and "步 inputs" in out and "部署输入变了" in out


def test_nothing_before_the_start_gate_changes_anything() -> None:
    """输入在开始关口通过时才定下来，凭的是：它之前的步骤都只读、每次重做。有人在它前面插一个会改东西的步骤，这里先红。"""
    from lpcoa_deploy import upgrade as upgrade_module  # noqa: PLC0415

    ids = [spec.id for spec in upgrade_module.SPECS]
    before = upgrade_module.SPECS[: ids.index(upgrade_module.START_GATE)]
    assert [spec.id for spec in before] == ["tag", "inputs"]
    assert all(spec.always and not spec.changes for spec in before)
    assert upgrade_module.SPECS[ids.index(upgrade_module.START_GATE) + 1].changes  # 关口之后紧接着就开始改（写升级记录）


# ---- 过了开始关口还能补的：冒烟缺了就跳过、两台主机都不读的几项，并且只能补 ----------------------------

SMOKE_ACCOUNT = tuple(f"{name}={value}" for name, value in SEALED_SMOKE_INPUTS.items())
CA = {"Value": "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----", "Type": "String"}


def _without_smoke_account(account: Any, release: Any, **more: str) -> None:
    account.seed_inputs({"LPCOA_CONSOLE_WORKSPACE_ID": "default", **_deployed(release), **more})
    account.public_parameters["/coa3/v3/entry/ca-certificate"] = CA


def test_the_test_account_given_after_the_smoke_was_skipped_is_used_by_the_same_command(
    upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path
) -> None:
    """跳过的那一步说“给齐它要的输入之后再跑同一条命令会做”：照做，它就真的做，别的步骤一步不重做。"""
    _without_smoke_account(account, release)
    code, out, _ = upgrade()
    assert code == 0 and "给齐它要的输入之后再跑同一条命令会做" in out and _steps(work, release)["interceptor-smoke"]["status"] == "skipped"
    assert deploy("inputs", "set", *LOCATION, *SMOKE_ACCOUNT, "--execute")[0] == 0
    before = len(account.journal())
    code, out, err = upgrade()
    assert code == 0, out + err
    assert "部署输入变了" not in out and "跳过、没有做的步骤" not in out
    assert _steps(work, release)["interceptor-smoke"]["status"] == "passed"
    (sealed,) = account.ran("coa-wiring", "smoke-user-token")
    assert sealed["argv"][-4:] == ["--user-login", "smoke-reader", "--user-password-parameter", "lpcoa-smoke-reader-password-v3"]
    assert account.journal()[before:] == [sealed]  # 重跑只做了这一步
    assert account.record()["state"] == "done"


def test_the_test_account_can_be_given_while_the_upgrade_is_stopped_half_way(upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    _without_smoke_account(account, release)
    account.set_rules({"tool": "coa-wiring", "match": ["precheck"], "exit": 1})  # 停在冒烟之后的一步：冒烟已经记为跳过
    assert upgrade()[0] == 1 and _steps(work, release)["interceptor-smoke"]["status"] == "skipped"
    account.set_rules()
    assert deploy("inputs", "set", *LOCATION, *SMOKE_ACCOUNT, "--execute")[0] == 0
    code, out, err = upgrade()
    assert code == 0, out + err
    assert len(account.ran("coa-wiring", "smoke-user-token")) == 1 and len(account.ran("deploy.sh")) == 2


LATE_FOUR = (*SMOKE_ACCOUNT, f"LPCOA_NAMESPACE_ID={fakes.NAMESPACE}", "LPCOA_CONSOLE_WORKSPACE_ID=default")


def _without_the_late_four(account: Any, release: Any) -> None:
    account.seed_inputs({name: value for name, value in _deployed(release).items() if name != "LPCOA_NAMESPACE_ID"})
    account.public_parameters["/coa3/v3/entry/ca-certificate"] = CA


def test_every_input_the_skipped_smoke_names_can_be_given_late(upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """冒烟说缺的不只是测试账户：数据域、控制台的工作区没有给时它也跳过，说的也是“给齐之后再跑”。四项都能补。"""
    _without_the_late_four(account, release)
    code, out, _ = upgrade()
    assert code == 0, out
    said = _steps(work, release)["interceptor-smoke"]["message"]
    for name in ("LPCOA_SMOKE_USER_LOGIN", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER", "LPCOA_NAMESPACE_ID", "LPCOA_CONSOLE_WORKSPACE_ID"):
        assert name in said
    # 留给人做的那一次，话里直接说做什么，不指到哪一份升级清单的哪一条
    assert "以一个在数据域里有授权的账户经 Agent 问一次数" in said and "审计行" in said and "升级清单" not in said
    assert deploy("inputs", "set", *LOCATION, *LATE_FOUR, "--execute")[0] == 0
    code, out, err = upgrade()
    assert code == 0, out + err
    (sealed,) = account.ran("coa-wiring", "smoke-user-token")
    assert sealed["argv"][sealed["argv"].index("--namespace-id") + 1] == fakes.NAMESPACE
    assert _steps(work, release)["interceptor-smoke"]["status"] == "passed"


def test_giving_a_late_input_together_with_another_change_is_refused(upgrade: Any, deploy: Any, account: Any, release: Any, work: pathlib.Path) -> None:
    """补测试账户的同时动了别的一项：照旧拒绝，并说得出哪几项可以补。"""
    _without_smoke_account(account, release)
    assert upgrade()[0] == 0
    assert deploy("inputs", "set", *LOCATION, *SMOKE_ACCOUNT, "LPCOA_CLASS_SIZE=31", "--execute")[0] == 0
    before = len(account.journal())
    code, out, _ = upgrade()
    assert code == 1 and "步 inputs" in out and "部署输入变了" in out
    assert "LPCOA_SMOKE_USER_LOGIN、LPCOA_SMOKE_USER_PASSWORD_PARAMETER可以现在补上" in out and "LPCOA_NAMESPACE_ID" not in out
    assert len(account.journal()) == before and not account.ran("coa-wiring", "smoke-user-token")


@pytest.mark.parametrize("change", ["LPCOA_SMOKE_USER_LOGIN=another-reader", f"LPCOA_NAMESPACE_ID={fakes.NAMESPACE[:-1]}0", "LPCOA_CONSOLE_WORKSPACE_ID=other"])
def test_a_late_input_that_had_a_value_at_the_start_gate_cannot_change(upgrade: Any, deploy: Any, account: Any, release: Any, change: str) -> None:
    """只能补，不能改：过开始关口时已经有值的，哪怕是这几项，之后变了也拒绝（做过的步骤也许用过它）。"""
    _with_smoke_account(account, release)
    account.set_rules({"tool": "coa-wiring", "match": ["precheck"], "exit": 1})
    assert upgrade()[0] == 1
    account.set_rules()
    assert fakes.NAMESPACE[:-1] + "0" != fakes.NAMESPACE
    assert deploy("inputs", "set", *LOCATION, change, "--execute")[0] == 0
    before = len(account.journal())
    code, out, _ = upgrade()
    assert code == 1 and "步 inputs" in out and "部署输入变了" in out and "可以现在补上" not in out
    assert len(account.journal()) == before


def test_the_inputs_that_can_be_given_late_are_the_ones_no_deployment_reads() -> None:
    """能补的几项 = 冒烟那一步缺了就跳过的输入里，升级的两台主机和各项预检（3、4a、4b、5c）都不用的那些。
    冒烟以后多要一项输入、或者哪一项开始被部署读，这里先红，再决定它算不算能补的。"""
    from lpcoa_deploy import upgrade as upgrade_module  # noqa: PLC0415
    from lpcoa_preflight import envfile  # noqa: PLC0415

    deployments = {"1", "2", "3", "4a", "4b", "5c"}
    read_by_no_deployment = [name for name in upgrade_module.SEALED_SMOKE_INPUTS if not deployments & set(envfile.BY_NAME[name].used_by)]
    assert sorted(upgrade_module.LATE_INPUTS) == sorted(read_by_no_deployment)
    assert set(SEALED_SMOKE_INPUTS) < set(upgrade_module.LATE_INPUTS)


# ---- 第一次运行就走到开始关口：参数库里的输入还不是这一版要的样子，不在关口之前拦 ------------------

RETIRED_ITEMS = [
    {"id": "retired", "gate": "start", "kind": "confirm", "title": "参数库的部署输入里已经没有 LPCOA_RETIRED_INPUT；它的值记进了升级记录", "why": "这一版的变量清单里没有它了，它的值后面还要用",
     "how": "先把它现在的值记进这次升级的记录，再 integration/deploy/lpcoa-deploy inputs remove … LPCOA_RETIRED_INPUT", "who": "操作者"},
    {"id": "inventory", "gate": "start", "kind": "check", "title": "只读清点", "why": "有残留就不能升", "run": ["integration/deploy/lpcoa-preflight", "post", "4b", "--env-file", "{env_file}"]},
    *START_ITEMS,
]  # fmt: skip
RETIRED = f"{deploy_fakes.TARGET_VERSION}:retired"


@pytest.fixture
def retired(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """这一版去掉了一项输入，参数库里还留着它；去掉它是开始关口的一条。"""
    from lpcoa_preflight import guard  # noqa: PLC0415

    directory = tmp_path / "retired"
    directory.mkdir()
    home = directory / "fake"
    monkeypatch.setenv("LPCOA_FAKE_DIR", str(home))
    release = deploy_fakes.Release(directory, home, items=RETIRED_ITEMS)
    monkeypatch.setattr(guard, "VERSION_FILE", release.repo / "VERSION")
    account = deploy_fakes.Account(directory, release)
    account.seed_inputs({"LPCOA_CONSOLE_WORKSPACE_ID": "default", **_deployed(release), "LPCOA_RETIRED_INPUT": "kept-for-later"})
    account.public_parameters["/coa3/v3/entry/ca-certificate"] = CA
    return release, account


def _inputs_remove(release: Any, account: Any, *names: str) -> None:
    import io  # noqa: PLC0415

    from lpcoa_deploy import cli  # noqa: PLC0415

    stdout, stderr = io.StringIO(), io.StringIO()
    code = cli.main(["inputs", "remove", *LOCATION, *names, "--execute"], stdout=stdout, stderr=stderr, clients_for=account.clients_for, repo=release.repo)
    assert code == 0, stdout.getvalue() + stderr.getvalue()


def test_the_first_run_reaches_the_start_gate_when_the_store_still_holds_an_input_this_version_dropped(retired: Any, work: pathlib.Path) -> None:
    """去掉旧输入是开始关口的条目：第一次运行要走到关口、把条目全打出来（包括“先把值记下来”），不在读输入那一步被拦。"""
    release, account = retired
    before = dict(account.parameters)
    code, out, err = _run(release, account, work)
    assert code == 1 and "拒绝运行" not in out + err, out + err
    assert "步 gate-start" in out and "步 inputs" not in out
    assert "LPCOA_RETIRED_INPUT" in out and "变量清单里没有" in out
    # 关口的条目全在：两条要确认的（怎么做也在），只读核对列出来但这次不跑（输入还读不全）
    assert "先把它现在的值记进这次升级的记录，再" in out and "inputs set" in out and "只读清点" in out
    assert f"--confirm {RETIRED} --confirm {ACCOUNTS}" in out
    assert not account.ran("lpcoa-preflight")
    # 什么都没有动：参数库一项没变（没有升级记录，没有锁），没有碰主机
    assert account.parameters == before and account.journal() == [] and account.commands == []

    # 只给确认、没有照做：还是停在这一关，说的是输入还不对
    code, out, _ = _run(release, account, work, "--confirm", RETIRED, "--confirm", ACCOUNTS)
    assert code == 1 and "步 gate-start" in out and "LPCOA_RETIRED_INPUT" in out and account.parameters == before

    # 照条目做完（去掉旧的、写进账户），带确认重跑：过了开始关口，只读核对这回跑了，停在下一个关口
    _inputs_remove(release, account, "LPCOA_RETIRED_INPUT")
    _inputs_set(release, account, *SMOKE_ACCOUNT)
    code, out, _ = _run(release, account, work, "--confirm", RETIRED, "--confirm", ACCOUNTS)
    assert code == 1 and "gate-coa" in out and f"--confirm {PIN}" in out, out
    assert account.ran("lpcoa-preflight", "post", "4b", "--env-file") and account.record()["state"] == "upgrading"
    assert "LPCOA_RETIRED_INPUT" not in (account.build_root / "lpcoa-v3.env").read_text(encoding="utf-8")


def test_inputs_that_fail_this_versions_static_check_are_shown_with_the_start_gate(retired: Any, work: pathlib.Path) -> None:
    """这一版的静态检查不认现在的某个值（改它也许正是开始关口的一条）：同样走到关口，连同条目一起说，什么都不动。"""
    release, account = retired
    _inputs_remove(release, account, "LPCOA_RETIRED_INPUT")
    values = _deployed(release)
    identities = json.loads(values["SCL_MCP_SERVICE_IDENTITIES"])
    identities[0]["namespaces"] = [values["LPCOA_NAMESPACE_ID"]]
    account.seed_inputs({"SCL_MCP_SERVICE_IDENTITIES": json.dumps(identities, separators=(",", ":"))})
    before = dict(account.parameters)
    code, out, _ = _run(release, account, work)
    assert code == 1 and "步 gate-start" in out and "没过这一版的静态检查" in out and "把这一项去掉" in out
    assert f"--confirm {RETIRED} --confirm {ACCOUNTS}" in out
    assert account.parameters == before and account.journal() == [] and account.commands == []


def test_after_the_start_gate_a_name_outside_the_list_is_refused_where_the_inputs_are_read(retired: Any, work: pathlib.Path) -> None:
    """只在开始关口之前放到关口去说。过了关口，参数库里冒出清单之外的名字，照旧在读输入那一步整份拒绝。"""
    release, account = retired
    _inputs_remove(release, account, "LPCOA_RETIRED_INPUT")
    assert _run(release, account, work)[0] == 1
    code, out, _ = _run(release, account, work, "--confirm", RETIRED, "--confirm", ACCOUNTS)
    assert code == 1 and "gate-coa" in out
    account.seed_inputs({"LPCOA_RETIRED_INPUT": "back-again"})
    journal = len(account.journal())
    code, out, err = _run(release, account, work, "--confirm", PIN)
    assert code == 2 and "LPCOA_RETIRED_INPUT 不在变量清单里" in err and "先记下来" in err
    assert len(account.journal()) == journal and not account.ran("deploy.sh")
