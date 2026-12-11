"""从零部署一条命令：顺序、失败即停、续跑、结果不在了不跳过、撞名、两样密钥、``--plan``。

下层工具、主机、账号都是假的（deploy_fakes.py）；编排逻辑和发到构建主机上的作业脚本是真跑的。
"""

from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import shutil
import sys
from typing import Any

import deploy_fakes
import preflight_fakes as fakes
import pytest
from lpcoa_deploy import up as up_module
from lpcoa_deploy import upinput
from lpcoa_preflight import guard
from lpcoa_preflight import steps as preflight_steps

REPO = pathlib.Path(__file__).resolve().parents[3]
LOCATION = ("--coa-prefix", "coa3", "--env", "v3")
INPUT = {
    "SCL_PREFIX": "coa3",
    "LPCOA_COA_ENV": "v3",
    "SCL_LLM_BASE_URL": "https://llm.example.com/v1",
    "UP_LLM_API_KEY_SECRET": deploy_fakes.LLM_SECRET_NAME,
    "UP_MODEL_LLM": "glm-test",
    "UP_MODEL_EMBEDDING": "embed-test",
    "UP_OPERATOR_CIDR": "203.0.113.7/32",
}
PASSWORD = "launchpad-console-password-v3"
RELEASE_BUCKET = f"lpcoa-v3-release-{fakes.ACCOUNT}-{fakes.REGION}"
CA_PARAMETER = "/coa3/v3/entry/ca-certificate"
ADDRESSES = sorted(up_module.ADDRESS_VARIABLES)
NETWORK = sorted(up_module.NETWORK_VARIABLES)
LAUNCHPAD_STACKS = (
    "launchpad-cn-host-state-v3", "launchpad-cn-ec2-v3", "launchpad-cn-console-nlb-v3",
    "launchpad-base-v3", "launchpad-memory-domain-v3", "launchpad-memory-v3",
)  # fmt: skip
#: 只在用更新的标签续跑时才做的步骤（test_deploy_up_continue.py）。
ONLY_WHEN_CONTINUING = {"gate-start", "gate-coa", "gate-console", "gate-finish", "console-plan", "console-update", "console-updated"}
#: 会改东西的下层调用：一次干净的部署里各恰好一次。
ONCE = (
    ("addresses.py", ["deploy"]), ("network.py", ["deploy"]), ("buildhost.py", ["deploy"]), ("buildhost.py", ["send-bundle"]),
    ("deploy.sh", ["--phase", "1"]), ("deploy.sh", ["--phase", "2"]), ("cn_data_protection.py", ["--phase", "1"]),
    ("cn_deploy_config.py", ["--write"]), ("uv", ["apply"]), ("make", ["policy-engine-artifact"]),
    ("cn_service_runtime_policy.py", ["put"]), ("cn_serve_runtime_policy.py", ["put"]),
)  # fmt: skip


def _effects(release: Any) -> list[dict[str, Any]]:
    """假的下层工具做成之后留下什么：栈和它们的输出、写出来的文件。"""
    values = fakes.good_values()
    engine = f"policy-engine/dist/{deploy_fakes.ENGINE_ARTIFACT}"
    coa = {f"coa3-v3-{name}": {} for name in preflight_steps.COA_ALL}
    first = {name: coa[name] for name in ("coa3-v3-network", "coa3-v3-eni-warm", "coa3-v3-identity")}
    first["coa3-v3-network"] = {"VpcId": values["SCL_VPC_ID"]}
    first["coa3-v3-identity"] = {"DirectoryFunctionName": "coa3-v3-idp-directory"}
    second = {name: outputs for name, outputs in coa.items() if name not in first}
    second["coa3-v3-mcp"] = {"ServiceLaunchpadRuntimeArn": fakes.RUNTIME_ARN}
    launchpad = {name: {} for name in LAUNCHPAD_STACKS}
    launchpad["launchpad-base-v3"] = {"GatewayRoleArn": fakes.GATEWAY_ROLE}
    # 主机栈报出它的实例：接线之后要经命令通道上控制台主机挂网关拦截器
    launchpad["launchpad-cn-ec2-v3"] = {"InstanceId": deploy_fakes.CONSOLE_INSTANCE}
    return [
        {"tool": "addresses.py", "starts": ["deploy"], "stacks": {"lpcoa-v3-addresses": {}}},
        {"tool": "addresses.py", "starts": ["vars"], "files": [{"after": "--output", "text": "# the addresses\n" + "".join(f"{name}={values[name]}\n" for name in ADDRESSES)}]},
        {"tool": "network.py", "starts": ["deploy"], "stacks": {"lpcoa-v3-vpc": {"VpcId": values["SCL_VPC_ID"]}}},
        {"tool": "network.py", "starts": ["vars"], "files": [{"after": "--output", "text": "# the network\n" + "".join(f"{name}={values[name]}\n" for name in NETWORK)}]},
        {"tool": "buildhost.py", "starts": ["deploy"], "stacks": {"lpcoa-v3-buildhost": {"InstanceId": deploy_fakes.BUILD_INSTANCE, "ArtifactBucketName": deploy_fakes.ARTIFACT_BUCKET}}},
        {"tool": "deploy.sh", "match": ["--phase", "1"], "stacks": first},
        {"tool": "deploy.sh", "match": ["--phase", "2"], "stacks": second},
        {"tool": "make", "starts": ["policy-engine-artifact"], "files": [{"path": engine, "text": "artifact"}, {"path": engine + ".sha256", "text": "0  x\n"}]},
        {"tool": "uv", "match": ["apply"], "stacks": launchpad, "files": [{"after": "--state", "text": json.dumps({"status": "platform_ready"})}]},
    ]  # fmt: skip


@pytest.fixture
def work(tmp_path: pathlib.Path) -> pathlib.Path:
    return tmp_path / "work"


@pytest.fixture
def fresh(account: Any, release: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """一个什么都还没有的账号：只有 CDK 引导栈，和操作者存好的两样密钥。"""
    monkeypatch.setenv("PATH", f"{account.localbin}:{os.environ['PATH']}")
    account.stacks.clear()
    account.stacks["CDKToolkit"] = {}
    account.secrets[deploy_fakes.LLM_SECRET_NAME] = fakes.SECRET_ARN
    account.parameters[PASSWORD] = {"Value": "（密钥的值：本工具不应当读到它）", "Type": "SecureString"}
    account.public_parameters[up_module.BUILD_HOST_IMAGE] = {"Value": deploy_fakes.IMAGE_ID, "Type": "String"}
    account.public_parameters[CA_PARAMETER] = {"Value": deploy_fakes.CA_CERTIFICATE, "Type": "String"}
    account.set_effects(*_effects(release))
    return account


@pytest.fixture
def write_input(work: pathlib.Path) -> Any:
    def _write(**changes: str | None) -> pathlib.Path:
        work.mkdir(exist_ok=True)
        merged = {**INPUT, **changes}
        path = work / "up.env"
        path.write_text("".join(f"{name}='{value}'\n" for name, value in merged.items() if value is not None), encoding="utf-8")
        return path

    return _write


@pytest.fixture
def up(deploy: Any, release: Any, work: pathlib.Path, write_input: Any) -> Any:
    def _up(*extra: str, input_file: bool = True) -> tuple[int, str, str]:
        if input_file and not (work / "up.env").exists():
            write_input()
        return deploy("up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", *extra)

    return _up


def _steps(work: pathlib.Path, release: Any) -> dict[str, Any]:
    return json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))["steps"]


def _index(account: Any, tool: str, *parts: str) -> int:
    return next(i for i, row in enumerate(account.journal()) if row["tool"] == tool and all(part in row["argv"] for part in parts))


def _check(account: Any, phase: str, step: str) -> int:
    """预检的 ``pre <步骤>`` / ``post <步骤>`` 在流水里的位置。按开头两个词认：``validate --step 5c --phase pre`` 不算。"""
    return next(i for i, row in enumerate(account.journal()) if row["tool"] == "lpcoa-preflight" and row["argv"][:2] == [phase, step])


def _writes(account: Any) -> list[str]:
    """本工具自己对账号发出的会改东西的调用。"""
    writes = [call for call in account.calls if call.split()[0] in ("ssm:PutParameter", "ssm:DeleteParameter", "s3:CreateBucket", "lambda:Invoke", "logs:PutRetentionPolicy")]
    return [call for call in writes if not call.endswith("/deploy/record/lock")]  # 环境锁：运行时拿、结束时放，不算留下的东西


# ---- 全新的一路做完 -----------------------------------------------------------------------


def test_a_fresh_account_is_taken_all_the_way_in_the_fixed_order(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    code, out, err = up()
    assert code == 0, out + err

    # 每个会改东西的下层调用恰好一次
    for tool, parts in ONCE:
        assert len(fresh.ran(tool, *parts)) == 1, (tool, parts)
    assert len(fresh.ran("deploy.sh")) == 2
    # 顺序：地址 → 网络 → 构建主机 → 构建输入和代码 → 阶段一 → 服务身份 → 部署配置 → 阶段二启动 → Launchpad → 资源策略 → 关构建主机
    order = [
        _index(fresh, "addresses.py", "deploy"), _index(fresh, "network.py", "deploy"), _index(fresh, "buildhost.py", "deploy"), _index(fresh, "aws", "s3", "cp"),
        _index(fresh, "buildhost.py", "send-bundle"), _index(fresh, "install-toolchain.sh"), _index(fresh, "deploy.sh", "--phase", "1"),
        _index(fresh, "cn_data_protection.py", "--phase", "1"), _index(fresh, "cn_deploy_config.py", "--write"),
        _index(fresh, "deploy.sh", "--phase", "2"), _index(fresh, "uv", "apply"), _index(fresh, "cn_service_runtime_policy.py", "put"),
        _index(fresh, "cn_service_runtime_policy.py", "verify"), _index(fresh, "buildhost.py", "stop"),
    ]  # fmt: skip
    assert order == sorted(order)
    # 地址栈和构建主机：不先跑 plan（建栈被打断过时 plan 会挡住 deploy）；第一次用命令通道之前开机并等它在线
    assert [row["argv"][0] for row in fresh.ran("addresses.py")] == ["deploy", "verify", "vars"]
    assert [row["argv"][0] for row in fresh.ran("buildhost.py")] == ["deploy", "verify", "send-bundle", "start", "verify", "stop"]
    assert _index(fresh, "buildhost.py", "start") < _index(fresh, "fetch-bundle.sh")
    # 服务身份排在阶段二之前，阶段二只跑一次；资源策略放了之后才启用
    calls = fresh.calls
    add = calls.index("lambda:Invoke coa3-v3-idp-init add-service-identity launchpad")
    assert add < calls.index("lambda:Invoke coa3-v3-idp-init disable-service-identity launchpad") < calls.index("lambda:Invoke coa3-v3-idp-init enable-service-identity launchpad")
    assert fresh.identities == {"launchpad": True}
    # 每个大步骤前后是预检
    checks = [tuple(row["argv"][:2]) for row in fresh.journal() if row["tool"] == "lpcoa-preflight" and row["argv"][0] in ("pre", "post")]
    assert checks == [
        ("post", "p"), ("pre", "1"), ("post", "1"), ("pre", "1n"), ("pre", "2"), ("post", "2"), ("pre", "3"), ("post", "3"), ("pre", "5b"), ("post", "5b"),
        ("pre", "4a"), ("pre", "4b"), ("post", "4b"), ("post", "4a"), ("pre", "5c"), ("post", "5c"), ("post", "5d"), ("pre", "5e"), ("post", "5e"),
        ("pre", "5j"), ("pre", "5m"),
    ]  # fmt: skip
    assert _check(fresh, "pre", "3") < _index(fresh, "deploy.sh", "--phase", "1") < _check(fresh, "post", "3")
    # 预检 5c 的"之前"检查要 16 个栈都在：它在唯一的一次阶段二做完之后跑，不在之前
    assert _check(fresh, "pre", "4a") < _index(fresh, "deploy.sh", "--phase", "2")
    done = next(i for i, row in enumerate(fresh.journal()) if row["tool"] == "cn_data_protection.py" and "--phase" not in row["argv"])
    assert done < _check(fresh, "post", "4a") < _check(fresh, "pre", "5c") < _check(fresh, "post", "5c")
    # 资源策略：放 → 读回 → 验证 → 存档 → 才启用
    put = _index(fresh, "cn_service_runtime_policy.py", "put")
    assert put < _check(fresh, "post", "5e") < _index(fresh, "cn_service_runtime_policy.py", "verify") < _index(fresh, "cn_service_runtime_policy.py", "show")
    # serve 的资源策略：阶段二之后（调用方是它的栈记下来的），放 → 验证 → 存档，排在接线和各个冒烟之前
    serve = [_index(fresh, "cn_serve_runtime_policy.py", command) for command in ("put", "verify", "show")]
    assert _index(fresh, "deploy.sh", "--phase", "2") < serve[0] < serve[1] < serve[2] < _index(fresh, "coa-wiring", "create-target")
    assert all(len(fresh.ran("cn_serve_runtime_policy.py", command)) == 1 for command in ("put", "verify", "show"))
    assert fresh.ran("lpcoa-preflight", "snapshot") and fresh.ran("lpcoa-preflight", "compare")

    # 下层工具的参数是手册里的那些
    account_arguments = ["--region", fakes.REGION, "--account-id", fakes.ACCOUNT]
    assert fresh.ran("addresses.py", "deploy")[0]["argv"] == ["deploy", "--stack-name", "lpcoa-v3-addresses", *account_arguments]
    assert fresh.ran("addresses.py", "verify")[0]["argv"][-1] == "--expect-unassociated"
    assert fresh.ran("buildhost.py", "deploy")[0]["argv"] == [
        "deploy", "--stack-name", "lpcoa-v3-buildhost", *account_arguments, "--coa-prefix", "coa3", "--image-id", deploy_fakes.IMAGE_ID,
        "--vpc-id", fakes.NETWORK["SCL_VPC_ID"], "--subnet-id", fakes.NETWORK["SCL_VPC_PRIVATE_SUBNET_IDS"].split(",")[0],
    ]  # fmt: skip
    (bundle,) = fresh.ran("buildhost.py", "send-bundle")
    assert bundle["argv"][-6:] == ["--repo", str(release.repo), "--ref", release.tag, "--commit", release.commit]
    assert [row["argv"] for row in fresh.ran("install-toolchain.sh")] == [[], ["--check"]]  # 从零：装，再核对
    assert all(row["argv"] == ["v3", "--phase", str(phase), "--publish-assets-first"] for phase in (1, 2) for row in fresh.ran("deploy.sh", "--phase", str(phase)))
    (models,) = [row for row in fresh.ran("cn_deploy_config.py", "--write")]
    assert models["argv"] == ["--prefix", "coa3", "--env", "v3", "--region", fakes.REGION, "--models", str(work / "models.json"), "--write"]
    assert json.loads((work / "models.json").read_text(encoding="utf-8")) == {
        "bedrockLlmModelId": "glm-test", "bedrockInductionLlmModelId": "glm-test", "bedrockChatModelId": "glm-test",
        "bedrockGroundingLlmModelId": "glm-test", "bedrockEmbedModelId": "embed-test", "bedrockEmbedDimensions": 1024,
    }  # fmt: skip
    (apply,) = fresh.ran("uv", "apply")
    assert apply["argv"] == ["run", "python", "../scripts/deploy_cn.py", "apply", "--config", str(work / "deploy-cn.json"), "--state", str(work / "launchpad-deployment.json")]
    assert apply["cwd"] == str(release.repo / "launchpad/backend")
    assert fresh.ran("cn_service_runtime_policy.py", "put")[0]["argv"] == ["put", "--name", "launchpad", "--region", fakes.REGION, "--resource-prefix", "coa3", "--env", "v3"]
    # serve 的那一份不点名调用方：它们是各个栈记在参数库里的，命令行上给不了
    assert [row["argv"] for row in fresh.ran("cn_serve_runtime_policy.py")] == [
        [command, "--region", fakes.REGION, "--resource-prefix", "coa3", "--env", "v3"] for command in ("put", "verify", "show")]

    # 三个构建输入：下载、校验、放进构建主机的制品桶
    uploads = [row["argv"][3] for row in fresh.ran("aws", "s3", "cp") if row["argv"][3].startswith("s3://")]
    assert uploads == [f"s3://{deploy_fakes.ARTIFACT_BUCKET}/build-inputs/{relative.partition('/')[0]}/" for relative in deploy_fakes.BUILD_INPUTS]

    # 账号里：发布桶建了；日志保留期设了；部署记录是完成
    assert RELEASE_BUCKET in fresh.buckets
    assert fresh.retention == {"/aws/bedrock-agentcore/runtimes/coa3_v3_mcp_svc_launchpad-AbCdEf1234-DEFAULT": 90}
    record = fresh.record()
    assert (record["state"], record["tag"], record["commit"]) == ("done", release.tag, release.commit)

    # 状态文件：接线在第一次运行里就做完了（不需要数据域）；只有读数据的冒烟没做（它要一个已经开放的数据域）
    steps = _steps(work, release)
    assert {spec.id for spec in up_module.SPECS} - set(steps) == ONLY_WHEN_CONTINUING
    # 读数据的两步没有做：记为“跳过”（不记为通过），写着没做的是什么；别的都通过
    skipped = {step_id: record["message"] for step_id, record in steps.items() if record["status"] == "skipped"}
    assert skipped == {"data-smoke": up_module.NO_DATA_SMOKE, "interceptor-smoke": up_module.NO_SEALED_SMOKE_WITHOUT_NAMESPACE}
    assert {record["status"] for step_id, record in steps.items() if step_id not in skipped} == {"passed"}
    assert "跳过、没有做的步骤（不算通过" in out and "  data-smoke：" in out and "  interceptor-smoke：" in out
    wiring = fresh.ran("coa-wiring")
    assert [row["argv"][0] for row in wiring] == ["validate", "precheck", "create-target", "smoke-channel", "register-catalog"]
    # 没有一条命令带数据域，也没有一条往控制项里写开放的数据域：那是控制台的数据域页面上的事
    assert not any("--namespace-id" in row["argv"] for row in wiring)
    assert not fresh.ran("coa-wiring", "set-namespaces") and not fresh.ran("coa-wiring", "check-namespaces")
    base = [
        "--region", fakes.REGION, "--launchpad-env", "v3", "--gateway-name", "launchpad-gw-v3", "--target-name", "coa",
        "--runtime-arn", fakes.RUNTIME_ARN, "--coa-prefix", "coa3", "--coa-env", "v3", "--identity-name", "launchpad",
    ]  # fmt: skip
    principal, credentials = ["--principal", fakes.PRINCIPAL], ["--profile", "operator"]
    assert fresh.ran("coa-wiring", "validate")[0]["argv"] == ["validate", *base]
    assert fresh.ran("coa-wiring", "precheck")[0]["argv"] == ["precheck", *base, *principal, *credentials]
    assert fresh.ran("coa-wiring", "create-target")[0]["argv"] == ["create-target", *base, *principal, *credentials, "--execute"]
    assert fresh.ran("coa-wiring", "smoke-channel")[0]["argv"] == ["smoke-channel", *base, *principal, *credentials, "--execute"]
    values = fakes.good_values()
    assert fresh.ran("coa-wiring", "register-catalog")[0]["argv"] == [
        "register-catalog", *base, *credentials, "--execute", "--console-url", values["SCL_LAUNCHPAD_ORIGIN"], "--console-ca-file", str(work / "entry-ca.pem"),
        "--console-workspace", "default", "--console-user", "local-admin", "--console-password-parameter", PASSWORD,
    ]  # fmt: skip
    assert all(row["env"]["COA_WIRING_OUTPUT_DIR"] == str(work / "wiring") for row in wiring)
    # 有数据目标就有拦截器：第一次运行就在控制台主机上挂上——演练、挂接并读回、只读核对各一次，不看数据域
    attach = fresh.ran("attach-interceptor.sh")
    root = attach[0]["argv"][1]
    assert [row["argv"] for row in attach] == [
        ["--root", root, "--coa-user-token-key", fakes.USER_TOKEN_KEY], ["--root", root, "--apply", "--coa-user-token-key", fakes.USER_TOKEN_KEY],
        ["--root", root, "--check", "--coa-runtime-arn", fakes.RUNTIME_ARN, "--require-data-key",
         "--coa-user-token-key", fakes.USER_TOKEN_KEY]]
    assert root.endswith("/launchpad")
    # 挂接排在通道冒烟和登记之后：通道冒烟里“没有用户令牌的调用被拒”核对的是 COA 自己的拒绝（COA 一侧的那两项是真的核对过的），
    # 拦截器挂上之后这样的调用到不了 COA。步骤表的顺序和实际跑的顺序都钉住
    order = [spec.id for spec in up_module.SPECS]
    assert order.index("channel-smoke") < order.index("register-catalog") < order.index("interceptor-plan") < order.index("interceptor-attach")
    journal = fresh.journal()
    assert journal.index(fresh.ran("coa-wiring", "smoke-channel")[0]) < journal.index(fresh.ran("coa-wiring", "register-catalog")[0]) < journal.index(attach[0])
    # 经密封路读一次数据没有做（没有一个开放的数据域可读）
    assert not fresh.ran("coa-wiring", "smoke-user-token")
    # 收尾说的是：通道接好了，开放数据域在控制台里做；读数据的冒烟没有做
    assert "七个工具登记进了工具目录" in out and "“开放给 Agent”默认勾着" in out
    assert "读数据的冒烟没有做" in out and "LPCOA_NAMESPACE_ID" in out and "再跑同一条命令" in out


def test_what_a_step_reads_goes_into_the_parameter_store_and_nobody_copies_it_back(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    code, out, err = up()
    assert code == 0, out + err
    stored, expected = fresh.inputs(), fakes.good_values()
    # 不是从零部署的输入、部署之后才有的那几项不在；其余每一项都与"人逐步填好的那份变量文件"相同
    later = {"LPCOA_NAMESPACE_ID", "LPCOA_UNPINNED_NAMESPACE_ID", "LPCOA_MODEL_PROVIDER_NAME", "LPCOA_MODEL_BASE_URL", "LPCOA_MODEL_NAME", "LPCOA_CLASS_SIZE"}
    ours = {
        "LPCOA_RELEASE_TAG": release.tag, "SCL_EXPECT_COMMIT": release.commit, "LPCOA_LAUNCHPAD_RELEASE_BUCKET": RELEASE_BUCKET,
        "LPCOA_CONSOLE_PASSWORD_PARAMETER": PASSWORD,
        "LPCOA_CONSOLE_WORKSPACE_ID": "default", "LPCOA_CONSOLE_ADMIN_USER": "local-admin",
        "LPCOA_VPC_CIDR": "10.1.0.0/16",  # 新建的 VPC 的网段：从零部署的输入，不在“人逐步填好的那份变量文件”里
    }  # fmt: skip
    images = {name for name in expected if name.startswith(("SCL_IMAGE_", "SCL_BUNDLING_"))}
    for name in set(expected) - later - set(ours) - images:
        assert stored[name] == expected[name], name
    for name, value in ours.items():
        assert stored[name] == value, name
    assert set(stored) == (set(expected) - later) | set(ours)
    # 构建主机文件服务上的两个地址带着这个版本清单里的校验值
    spacy, torch = deploy_fakes.BUILD_INPUTS[0], deploy_fakes.BUILD_INPUTS[2]
    assert stored["SCL_IMAGE_SPACY_MODEL_URL"] == f"http://172.17.0.1:8765/{spacy}#sha256={deploy_fakes.build_input_digest(spacy)}"
    assert stored["SCL_IMAGE_TORCH_FIND_LINKS"] == f"http://172.17.0.1:8765/{torch.replace('+', '%2B')}#sha256={deploy_fakes.build_input_digest(torch)}"
    # 构建主机部署阶段二时读到的那一份，就是本机当时的导出物：比最后的只少阶段二自己产生的那一项
    on_host = (fresh.build_root / "lpcoa-v3.env").read_text(encoding="utf-8").splitlines()
    final = (work / f"inputs-{release.tag}.env").read_text(encoding="utf-8").splitlines()
    assert on_host == [line for line in final if not line.startswith("LPCOA_SERVICE_RUNTIME_ARN=")]
    assert any(line.startswith("SCL_MCP_SERVICE_IDENTITIES='[{") and "namespaces" not in line for line in on_host)
    # Launchpad 的配置是从变量生成的，只有名字
    config = json.loads((work / "deploy-cn.json").read_text(encoding="utf-8"))
    sample = fakes.launchpad_config()  # 由变量生成的那一份：除了这次自己的几项，逐项相同
    ours_in_config = {"profile": "operator", "release_bucket": RELEASE_BUCKET, "engine_artifact": config["engine_artifact"]}
    ours_in_parameters = {
        "AllowedCidr": "203.0.113.7/32", "ConsolePasswordParameter": PASSWORD,
        # 主机的代码：send-bundle 放进制品桶的那个代码包，按这个标签的提交号
        "CodeBucket": deploy_fakes.ARTIFACT_BUCKET, "GitCommit": release.commit,
    }  # fmt: skip
    assert config == {**sample, **ours_in_config, "parameters": {**sample["parameters"], **ours_in_parameters}}
    assert config["engine_artifact"] == str(release.repo / "launchpad/policy-engine/dist" / deploy_fakes.ENGINE_ARTIFACT)
    assert oct((work / "deploy-cn.json").stat().st_mode & 0o777) == "0o600"
    assert (work / "entry-ca.pem").read_text(encoding="utf-8") == deploy_fakes.CA_CERTIFICATE + "\n"


def test_the_two_secrets_are_looked_at_and_never_read(up: Any, fresh: Any) -> None:
    code, out, err = up()
    assert code == 0, out + err
    # 只读元数据：一个参数、一个密钥对象；读值的调用只有两个不是密钥的参数（假的客户端对别的名字直接断言失败）
    described = {call.split()[1] for call in fresh.calls if call.startswith("ssm:DescribeParameters")}
    assert described == {PASSWORD, "/coa3", "/coa3/config"}  # 密码参数，和撞名查的前缀路径、部署配置：都只有元数据
    assert f"secretsmanager:DescribeSecret {deploy_fakes.LLM_SECRET_NAME}" in fresh.calls
    # 第三个是数据服务那把钥的 ARN（mcp 栈写的明文参数，挂拦截器时读）：一个名字，不是钥，也不是密钥的值
    assert {call for call in fresh.calls if call.startswith("ssm:GetParameter ")} == {
        f"ssm:GetParameter {up_module.BUILD_HOST_IMAGE}", f"ssm:GetParameter {CA_PARAMETER}",
        "ssm:GetParameter /coa3/mcp/service/launchpad/user-token-key-arn",
    }
    assert "本工具不应当读到它" not in out + err
    assert fresh.inputs()["SCL_LLM_API_KEY_SECRET_ARN"] == fakes.SECRET_ARN


def test_phase_two_runs_on_the_build_host_while_launchpad_is_deployed(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 1.5})
    code, out, err = up()
    assert code == 0, out + err
    assert "过了开头，还在跑；先做后面的步骤，轮到 coa-phase-2 时接着跟" in out
    # Launchpad 的配置、预检、plan 先做；然后阶段二启动，Launchpad 在它跑的时候部署；阶段二之后的保护设置等它结束才做
    assert _check(fresh, "pre", "4b") < _index(fresh, "uv", "plan") < _index(fresh, "deploy.sh", "--phase", "2") < _index(fresh, "uv", "apply")
    protect = next(i for i, row in enumerate(fresh.journal()) if row["tool"] == "cn_data_protection.py" and "--phase" not in row["argv"])
    assert _index(fresh, "uv", "apply") < protect
    steps = _steps(work, release)
    assert steps["coa-phase-2"]["job"]["name"] == f"{release.tag}-{json.loads((work / f'up-{release.tag}.json').read_text())['facts']['run_id']}-coa-phase-2-early1"
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 1


# ---- 每一步失败后停下，处理完接着做 -------------------------------------------------------


def _rule(**rule: Any) -> tuple[Any, Any]:
    return (lambda account, release: account.set_rules(rule)), (lambda account, release: account.set_rules())


def _attribute(name: str, value: Any, back: Any) -> tuple[Any, Any]:
    return (lambda account, release: setattr(account, name, value)), (lambda account, release: setattr(account, name, back))


FAILURES = {
    # 步骤 → （怎么让它失败、怎么修好，失败的那一次有没有走到会改东西的下层调用：它因此一共两次）
    "addresses": (*_rule(tool="addresses.py", starts=["deploy"], exit=1, output="BOOM addresses"), ("addresses.py", ["deploy"])),
    "post-1": (*_rule(tool="lpcoa-preflight", starts=["post", "1"], exit=1), None),
    "buildhost": (*_rule(tool="buildhost.py", starts=["deploy"], exit=1), ("buildhost.py", ["deploy"])),
    "send-bundle": (*_rule(tool="buildhost.py", starts=["send-bundle"], exit=1), ("buildhost.py", ["send-bundle"])),
    "host-setup": (*_rule(tool="install-toolchain.sh", exit=3, output="BOOM toolchain"), None),
    "pre-3": (*_rule(tool="lpcoa-preflight", starts=["pre", "3"], exit=1), None),
    "coa-diff": (*_rule(tool="pnpm", output="[~] AWS::IAM::Role identity/EntryRole"), None),
    "coa-phase-1": (*_rule(tool="deploy.sh", match=["--phase", "1"], exit=1, output="BOOM phase one"), ("deploy.sh", ["--phase", "1"])),
    "protect-1": (*_rule(tool="cn_data_protection.py", match=["--phase", "1"], exit=1), ("cn_data_protection.py", ["--phase", "1"])),
    "post-3": (*_rule(tool="lpcoa-preflight", starts=["post", "3"], exit=1), None),
    "service-identity": (*_attribute("lambda_errors", {"add-service-identity": "Keycloak is not ready"}, {}), None),
    "coa-config": (*_rule(tool="cn_deploy_config.py", match=["--write"], exit=1), ("cn_deploy_config.py", ["--write"])),
    "pre-4a": (*_rule(tool="lpcoa-preflight", starts=["pre", "4a"], exit=1), None),
    "launchpad-plan": (*_rule(tool="uv", match=["plan"], exit=1), None),
    "launchpad-apply": (*_rule(tool="uv", match=["apply"], exit=1, output="BOOM host bootstrap"), ("uv", ["apply"])),
    "post-4b": (*_rule(tool="lpcoa-preflight", starts=["post", "4b"], exit=1), None),
    # 阶段二一开头就失败：在部署 Launchpad 之前就停下。跑了一阵才失败：Launchpad 做完、回来跟作业时看到
    "coa-phase-2-start": (*_rule(tool="deploy.sh", match=["--phase", "2"], exit=1, output="BOOM phase two preflight"), ("deploy.sh", ["--phase", "2"])),
    "coa-phase-2": (*_rule(tool="deploy.sh", match=["--phase", "2"], sleep=1, exit=1, output="BOOM phase two"), ("deploy.sh", ["--phase", "2"])),
    "post-5c": (*_rule(tool="lpcoa-preflight", starts=["post", "5c"], exit=1), None),
    "service-policy-put": (*_rule(tool="cn_service_runtime_policy.py", starts=["put"], exit=1), ("cn_service_runtime_policy.py", ["put"])),
    "service-policy-verify": (*_rule(tool="cn_service_runtime_policy.py", starts=["verify"], exit=1), None),
    "serve-policy-put": (*_rule(tool="cn_serve_runtime_policy.py", starts=["put"], exit=1), ("cn_serve_runtime_policy.py", ["put"])),
    "serve-policy-verify": (*_rule(tool="cn_serve_runtime_policy.py", starts=["verify"], exit=1), None),
    "service-enable": (*_attribute("lambda_errors", {"enable-service-identity": "the resource policy has not been verified"}, {}), None),
    "snapshot-phase-1": (*_rule(tool="lpcoa-preflight", starts=["compare"], exit=1), None),
}  # fmt: skip


@pytest.mark.parametrize("failing", sorted(FAILURES))
def test_a_failing_step_stops_everything_and_the_same_command_resumes_from_it(failing: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    break_it, mend_it, twice = FAILURES[failing]
    break_it(fresh, release)
    code, out, _ = up()
    assert code == 1, out
    order = [spec.id for spec in up_module.SPECS]
    assert f"停在第 {order.index(failing) + 1} 步 {failing}" in out and "没有重试，没有回滚" in out
    steps = _steps(work, release)
    assert steps[failing]["status"] == "failed"
    # 它后面的步骤一个都没有做
    assert not [step for step in order[order.index(failing) + 1 :] if step in steps]
    assert fresh.record()["state"] == "deploying" if "store-inputs" in steps else fresh.record() is None
    writes_before = len(_writes(fresh))

    mend_it(fresh, release)
    code, out, err = up()
    assert code == 0, out + err
    assert f"{failing}（" in out and "上次在这一步失败，这次重做" in out
    # 已通过的没有再做：每个会改东西的下层调用仍然只有一次，除了失败过的那一个
    for tool, parts in ONCE:
        assert len(fresh.ran(tool, *parts)) == (2 if (tool, parts) == twice else 1), (tool, parts)
    assert fresh.record()["state"] == "done"
    # 没有给数据域：读数据的两步记为“跳过”，别的都通过
    assert {step_id for step_id, record in _steps(work, release).items() if record["status"] != "passed"} == {"data-smoke", "interceptor-smoke"}
    assert len(_writes(fresh)) > writes_before


def test_the_lower_tools_output_is_shown_as_it_is_and_kept(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 7, "output": "BOOM: Resource handler returned message"})
    code, out, _ = up()
    assert code == 1
    assert "BOOM: Resource handler returned message" in out and "退出码 7" in out
    assert "BOOM: Resource handler returned message" in (work / "logs" / release.tag / "coa-phase-1.log").read_text(encoding="utf-8")
    assert "构建主机还开着" in out
    assert not fresh.ran("buildhost.py", "stop")


def test_a_stop_says_the_whole_command_that_stops_the_build_host(up: Any, fresh: Any, release: Any) -> None:
    import shlex  # noqa: PLC0415

    from lpcoa_deploy import store, upgrade  # noqa: PLC0415

    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 7, "output": "BOOM"})
    code, out, _ = up()
    assert code == 1 and not fresh.ran("buildhost.py", "stop")
    said = out[out.index("构建主机还开着") :]
    # 为什么要关、接着做的话不用关、凭证怎么给，然后是整条命令
    assert "在计费" in said and "重跑同一条命令" in said and "没有 --profile" in said and "配置名写在命令前面" in said
    [hint] = [line.strip() for line in said.splitlines() if "buildhost.py stop" in line]
    assert hint == (
        f"AWS_PROFILE=operator python3 platform/buildhost/buildhost.py stop --stack-name lpcoa-v3-buildhost --region {fakes.REGION} --account-id {fakes.ACCOUNT}"
    )
    # 真的 buildhost.py 认它：三个必需的参数一个不缺
    words = shlex.split(hint)
    parsed = _real_parsers()["buildhost.py"].parse_args(words[3:])
    assert (parsed.command, parsed.stack_name, parsed.region, parsed.account_id) == ("stop", "lpcoa-v3-buildhost", fakes.REGION, fakes.ACCOUNT)
    assert (release.repo / words[2]).is_file()
    # 和这条命令做完时自己关主机发的是同一条，带着同一个配置名
    fresh.set_rules()
    assert up()[0] == 0
    [stopped] = fresh.ran("buildhost.py", "stop")
    assert stopped["argv"] == words[3:] and stopped["env"]["AWS_PROFILE"] == "operator"
    # 没给配置名、还不知道账户号时：不编一个出来
    bare = upgrade.buildhost_left_running(store.Location("coa3", "v3", fakes.REGION), None, None)
    assert "AWS_PROFILE" not in bare and "--account-id <账户号>" in bare and "同一份凭证" in bare


def test_a_download_that_is_not_the_listed_file_is_not_uploaded(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    planted = fresh.home / "downloads"
    planted.mkdir()
    (planted / deploy_fakes.BUILD_INPUTS[1].rpartition("/")[2]).write_text("another archive", encoding="utf-8")
    code, out, _ = up()
    assert code == 1 and "停在第" in out and "build-inputs-upload" in out and "没有上传" in out
    uploaded = [row["argv"][3] for row in fresh.ran("aws", "s3", "cp") if row["argv"][3].startswith("s3://")]
    assert uploaded == [f"s3://{deploy_fakes.ARTIFACT_BUCKET}/build-inputs/spacy/"]  # 校验过的第一个已经放进去，第二个没有
    assert not fresh.ran("buildhost.py", "send-bundle")
    shutil.rmtree(planted)
    code, out, err = up()
    assert code == 0, out + err
    # 第一个文件还在工作目录里、校验值对：不再下载
    assert len([row for row in fresh.journal() if row["tool"] == "curl" and "spacy" in row["argv"][-1]]) == 1


def test_a_first_diff_that_changes_something_stops_before_anything_is_deployed(up: Any, fresh: Any) -> None:
    fresh.set_rules({"tool": "pnpm", "output": "Stack coa3-v3-identity\n[-] AWS::RDS::DBInstance Database"})
    code, out, _ = up()
    assert code == 1 and "coa-diff" in out and "additions only" in out
    assert not fresh.ran("deploy.sh")


def test_launchpad_that_did_not_reach_platform_ready_is_a_failure(up: Any, fresh: Any, release: Any) -> None:
    effects = [effect for effect in _effects(release) if effect["tool"] != "uv"]
    fresh.set_effects(*effects, {"tool": "uv", "match": ["apply"], "files": [{"after": "--state", "text": json.dumps({"status": "host_created"})}]})
    code, out, _ = up()
    assert code == 1 and "launchpad-apply" in out and "host_created" in out and "platform_ready" in out


def test_phase_two_failing_in_the_background_is_said_while_the_console_is_still_being_deployed(
    deploy: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any
) -> None:
    """阶段二在构建主机上后台跑。它中途失败时当时就说，不等控制台那一步（半小时以上）做完才发现。

    控制台那一步照常做完：中途打断它更糟。然后命令停在阶段二。
    """
    write_input()
    fresh.set_rules(
        {"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 0.6, "exit": 1},  # 过了开头的检查之后才失败
        {"tool": "uv", "match": ["apply"], "sleep": 5},  # 控制台那一步这时还在做
    )
    code, out, err = deploy("up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", look_seconds=0.1)
    assert code == 1, out + err
    steps = _steps(work, release)
    assert steps["launchpad-apply"]["status"] == "passed" and steps["coa-phase-2"]["status"] == "failed"
    said = "阶段二在构建主机上已经失败了"
    assert out.count(said) == 1, out
    # 说在控制台那一步做完之前；说了作业的名字、日志在哪、接下来会怎样
    assert out.index("] launchpad-apply") < out.index(said) < out.index("] post-4b") < out.index("] coa-phase-2（")
    notice = out[out.index(said) : out.index(said) + 400]
    assert "-coa-phase-2-early1" in notice and "coa-phase-2.log" in notice and "控制台这一步照常做完" in notice
    # 不重做：阶段二只启动过一次，控制台只部署了一次
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 1 and len(fresh.ran("uv", "apply")) == 1


def test_phase_two_still_running_or_done_is_not_announced(deploy: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input()
    fresh.set_rules({"tool": "uv", "match": ["apply"], "sleep": 1.0})
    code, out, err = deploy("up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", look_seconds=0.1)
    assert code == 0, out + err
    assert "已经失败了" not in out


def test_a_console_running_another_build_is_a_failure(up: Any, fresh: Any, release: Any) -> None:
    fresh.set_health(status="ok", version=deploy_fakes.TARGET_VERSION, sha=release.previous_commit)
    code, out, _ = up()
    assert code == 1 and "console-health" in out and release.previous_commit in out
    fresh.set_health(status="ok", version=deploy_fakes.TARGET_VERSION, sha=release.commit)
    assert up()[0] == 0


def test_phase_two_that_failed_is_started_again_as_a_new_job_and_launchpad_is_not_redeployed(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 1, "exit": 1})
    assert up()[0] == 1
    steps = _steps(work, release)
    # Launchpad 在阶段二跑的时候已经部署完；失败是回来等它的时候才看到的
    assert steps["launchpad-apply"]["status"] == "passed" and steps["coa-phase-2"]["status"] == "failed"
    first = steps["coa-phase-2"]["job"]["name"]
    fresh.set_rules()
    code, out, err = up()
    assert code == 0, out + err
    second = _steps(work, release)["coa-phase-2"]["job"]["name"]
    assert first.endswith("-coa-phase-2-early1") and second.endswith("-coa-phase-2-2")
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 2 and len(fresh.ran("uv", "apply")) == 1


def test_an_interrupted_wait_claims_the_same_phase_two_job(up: Any, fresh: Any, release: Any, work: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 2})
    specs = tuple(up_module.Spec(**{**spec.__dict__, "wait_minutes": 0.001}) if spec.id == "coa-phase-2" else spec for spec in up_module.SPECS)
    # Launchpad 在这里很快：回来等阶段二时它还在跑，等到上限就退出，不动作业
    monkeypatch.setattr(up_module, "SPECS", specs)
    code, out, _ = up()
    assert code == 1 and "还在跑" in out and "没有动它" in out
    monkeypatch.setattr(up_module, "SPECS", tuple(up_module.Spec(**{**spec.__dict__, "wait_minutes": 1}) if spec.id == "coa-phase-2" else spec for spec in specs))
    code, out, err = up()
    assert code == 0, out + err
    assert "接着跟作业" in out and len(fresh.ran("deploy.sh", "--phase", "2")) == 1


# ---- 停下之后，同一条命令接着做 --------------------------------------------------------------------------


def _load(name: str, path: pathlib.Path) -> Any:
    """按路径加载下层工具自己的测试模块：用它的假 AWS 命令行去跑真的下层工具。"""
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    path = list(sys.path)
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = path  # 那些测试模块会往 sys.path 里加目录：不留给同一次运行里后面的用例
    return module


def _commands(account: Any, tool: str) -> list[str]:
    """一次完整运行里 ``up`` 对这个下层工具依次发的子命令。"""
    return [row["argv"][0] for row in account.journal() if row["tool"] == tool]


@pytest.mark.parametrize("tool", ["addresses", "buildhost"])
def test_a_stack_whose_creation_was_interrupted_before_its_protection_is_resumed_by_the_same_command(tool: str, up: Any, fresh: Any, capsys: pytest.CaptureFixture[str]) -> None:  # noqa: F811
    """操作者的机器在 ``deploy`` 等建栈的那几分钟里断了（合盖、断网、凭证过期）：栈自己建完了，终止保护还没开。

    重跑 ``up`` 时这一步从头做：按 ``up`` 发命令的顺序、遇到非 0 就停，用真的下层工具对着这个状态走一遍。
    """
    assert up()[0] == 0
    order = _commands(fresh, f"{tool}.py")
    capsys.readouterr()
    lower = _load(f"{tool}_tool_tests", REPO / f"platform/{tool}/tests/test_{tool}_tool.py")
    aws = lower.FakeAws().deployed(protected=False)
    extra = {
        "addresses": {"vars": ["--output", "/nonexistent/addresses.env"]},
        "buildhost": {"plan": ["--coa-prefix", "coa3"], "deploy": ["--coa-prefix", "coa3", "--image-id", getattr(lower, "IMAGE", "")]},
    }[tool]
    reached = []
    for command in order[: order.index("verify") + 1]:
        reached.append(command)
        if lower.run(aws, command, *lower.TARGET, *extra.get(command, [])) != 0:
            break
    assert "update-termination-protection" in aws.writes, f"停在 {reached[-1]}：{capsys.readouterr().err.strip()}"


def test_a_recorded_input_changed_after_a_stop_at_pre_3_needs_inputs_set_and_the_same_command_goes_on(up: Any, fresh: Any, deploy: Any, write_input: Any) -> None:  # noqa: F811
    """``pre 3`` 停下时，地址栈和构建主机已经建好、输入已经在参数库里。这时要换一项记下的输入（这里是 VPC 的网段），改输入文件一处不够
    （被"环境建到一半不能换这些值"拒绝），要先 ``inputs set`` 再改输入文件；之后同一条命令接着做，构建主机重读输入。
    """
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "3"], "exit": 1, "output": "coa.stacks_stable 不通过"})
    assert up()[0] == 1
    fresh.set_rules()
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")
    code, out, _ = up()
    assert code == 1 and "LPCOA_VPC_CIDR 与参数库里已经记下的不同" in out

    code, out, err = deploy("inputs", "set", *LOCATION, "--profile", "operator", "LPCOA_VPC_CIDR=10.9.0.0/16", "--execute")
    assert code == 0, out + err
    code, out, err = up()
    assert code == 0, out + err
    assert fresh.inputs()["LPCOA_VPC_CIDR"] == "10.9.0.0/16"
    assert len(fresh.ran("addresses.py", "deploy")) == 1 and len(fresh.ran("buildhost.py", "deploy")) == 1
    assert "host-inputs-1（构建主机）构建主机：从参数库读部署输入" in out and "那份部署输入不是现在这一份" in out


# ---- 状态文件说通过，结果却不在了：不跳过 --------------------------------------------------


def _set_status(account: Any, stack: str, status: str) -> None:
    stacks = account.made_stacks()
    stacks[stack]["status"] = status
    (account.home / "stacks.json").write_text(json.dumps(stacks), encoding="utf-8")


GONE = {
    # 弄丢什么 → 哪一步重做、哪个下层调用因此有第二次
    "the addresses stack": (lambda a, r, w: a.drop_stack("lpcoa-v3-addresses"), "addresses", ("addresses.py", ["deploy"])),
    "an address in the store": (lambda a, r, w: a.parameters.pop("/coa3/v3/deploy/inputs/SCL_ENTRY_IP_ADDRESS"), "addresses", ("addresses.py", ["deploy"])),
    "the build host stack": (lambda a, r, w: a.drop_stack("lpcoa-v3-buildhost"), "buildhost", ("buildhost.py", ["deploy"])),
    "a stack of phase two": (lambda a, r, w: a.drop_stack("coa3-v3-serve"), "coa-phase-2", ("deploy.sh", ["--phase", "2"])),
    "a launchpad stack": (lambda a, r, w: a.drop_stack("launchpad-cn-console-nlb-v3"), "launchpad-apply", ("uv", ["apply"])),
    "the release bucket": (lambda a, r, w: a.buckets.clear(), "release-bucket", None),
    "the engine artifact": (lambda a, r, w: shutil.rmtree(r.repo / "launchpad/policy-engine/dist"), "engine-artifact", ("make", ["policy-engine-artifact"])),
    "the CA file": (lambda a, r, w: (w / "entry-ca.pem").unlink(), "coa-outputs", None),
    "the principal in the store": (lambda a, r, w: a.parameters.pop("/coa3/v3/deploy/inputs/LPCOA_SERVICE_PRINCIPAL"), "service-identity", None),
    "the runtime ARN in the store": (lambda a, r, w: a.parameters.pop("/coa3/v3/deploy/inputs/LPCOA_SERVICE_RUNTIME_ARN"), "service-runtime", None),
}  # fmt: skip


@pytest.mark.parametrize("lost", sorted(GONE))
def test_a_step_recorded_as_passed_is_done_again_when_its_result_is_gone(lost: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    lose, step, twice = GONE[lost]
    assert up()[0] == 0
    lose(fresh, release, work)
    fresh._flush()  # noqa: SLF001 - 构建主机读的那份参数库跟上
    code, out, err = up()
    assert code == 0, out + err
    (line,) = [line for line in out.splitlines() if "它的结果不在了" in line]
    assert f" {step}（" in line
    assert _steps(work, release)[step]["attempts"] == 2
    for tool, parts in ONCE:
        assert len(fresh.ran(tool, *parts)) == (2 if (tool, parts) == twice else 1), (tool, parts)
    # 别的已通过的步骤照旧跳过（读数据的两步没有给数据域，每次都记为“跳过”、下次再看，不在此列）
    reads_data = {"data-smoke", "interceptor-smoke"}
    assert out.count("已通过，跳过") >= len([spec for spec in up_module.SPECS if not spec.always and not spec.skip and spec.id not in reads_data]) - 2


@pytest.mark.parametrize(
    "status, said",
    [
        ("UPDATE_IN_PROGRESS", "正在变"), ("UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "正在变"), ("UPDATE_ROLLBACK_IN_PROGRESS", "正在变"),
        ("ROLLBACK_COMPLETE", "停在失败状态"), ("UPDATE_ROLLBACK_FAILED", "停在失败状态"), ("DELETE_FAILED", "停在失败状态"),
    ],
)  # fmt: skip
def test_a_stack_that_is_changing_or_broken_is_not_taken_for_gone(status: str, said: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    _set_status(fresh, "coa3-v3-identity", status)
    journal = len(fresh.journal())
    code, out, _ = up()
    assert code == 1 and f"coa3-v3-identity（{status}）" in out and said in out and "没有往下做" in out
    # 没有重做任何东西：阶段一还是那一次，状态文件里它仍然是通过
    assert len(fresh.ran("deploy.sh", "--phase", "1")) == 1 and not [row for row in fresh.journal()[journal:] if row["tool"] not in ("lpcoa-preflight",)]
    assert _steps(work, release)["coa-phase-1"]["status"] == "passed"
    _set_status(fresh, "coa3-v3-identity", "UPDATE_COMPLETE")
    assert up()[0] == 0


def test_a_stack_rolled_back_from_a_failed_update_is_still_there(up: Any, fresh: Any) -> None:
    assert up()[0] == 0
    _set_status(fresh, "coa3-v3-identity", "UPDATE_ROLLBACK_COMPLETE")  # 资源都在，是更新之前的样子
    code, out, err = up()
    assert code == 0, out + err
    assert "它的结果不在了" not in out and len(fresh.ran("deploy.sh")) == 2


def test_a_build_host_step_is_not_redone_beside_a_running_phase_two(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    import time  # noqa: PLC0415

    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 4}, {"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1  # Launchpad 失败；阶段二的作业还在构建主机上跑
    (fresh.build_root / "lpcoa-v3.env").write_text("SCL_PREFIX='coa3'\n", encoding="utf-8")  # 主机上那份输入被改过：按说要重读
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "sleep": 4})
    code, out, _ = up()
    assert code == 1 and "host-inputs-2" in out and "正在构建主机上跑，不在它旁边重做构建主机上的步骤" in out
    assert len(fresh.ran("uv", "apply")) == 1 and len(fresh.ran("deploy.sh", "--phase", "2")) == 1
    time.sleep(4.5)  # 作业结束之后：重做那一步，接着做完
    code, out, err = up()
    assert code == 0, out + err
    assert "host-inputs-2" in next(line for line in out.splitlines() if "它的结果不在了" in line)
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 1 and len(fresh.ran("uv", "apply")) == 2


def test_a_stack_that_phase_two_is_updating_is_not_taken_for_gone(up: Any, fresh: Any) -> None:  # noqa: F811
    """阶段二在构建主机上后台跑着（它是 ``--all``，会经过阶段一的三个栈），Launchpad 失败了，操作者处理完重跑。

    这时阶段一的某个栈正好是 UPDATE_IN_PROGRESS：重跑不应当在构建主机上再起一个阶段一的作业与阶段二并排跑。
    """
    fresh.set_rules({"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 1
    stacks = fresh.made_stacks()
    stacks["coa3-v3-identity"]["status"] = "UPDATE_IN_PROGRESS"
    (fresh.home / "stacks.json").write_text(json.dumps(stacks), encoding="utf-8")
    fresh.set_rules()
    code, out, _ = up()
    assert len(fresh.ran("deploy.sh", "--phase", "1")) == 1, "阶段一被重做了一遍：\n" + "\n".join(line for line in out.splitlines() if "coa-phase-1" in line)
    assert code == 1


# ---- 同一套环境同一时间只有一条命令 ---------------------------------------------------------


def test_two_commands_cannot_use_one_work_directory_at_once(up: Any, fresh: Any, work: pathlib.Path, write_input: Any) -> None:
    import fcntl  # noqa: PLC0415

    write_input()
    with open(work / ".lpcoa-deploy.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        code, _, err = up()
        assert code == 2 and "另一条 lpcoa-deploy 命令正在用工作目录" in err and _untouched(fresh)
    assert up()[0] == 0


def test_the_environment_is_locked_while_a_command_runs_and_released_after(deploy: Any, up: Any, fresh: Any, release: Any, tmp_path: pathlib.Path, work: pathlib.Path) -> None:
    lock = "/coa3/v3/deploy/record/lock"
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    assert up()[0] == 1
    assert lock not in fresh.parameters  # 停下也放锁
    assert f"ssm:PutParameter {lock}" in fresh.calls and f"ssm:DeleteParameter {lock}" in fresh.calls
    # 另一次运行拿着锁（另一个工作目录、另一台机器）：停在第 2 步，什么都不做
    fresh.parameters[lock] = {"Value": json.dumps({"run_id": "abc123", "command": "upgrade", "tag": "v1.0.9", "at": "2026-12-02T00:00:00Z"}), "Type": "String"}
    fresh.set_rules()
    journal = len(fresh.journal())
    code, out, _ = up()
    assert code == 1 and "另有一次 upgrade（编号 abc123，v1.0.9" in out and "--break-lock abc123" in out and len(fresh.journal()) == journal
    assert json.loads(fresh.parameters[lock]["Value"])["run_id"] == "abc123"  # 没有动别人的锁
    code, _, _ = up("--break-lock", "nope00")
    assert code == 1
    # 人确认那一次已经不在跑：接手，做完，放掉
    code, out, err = up("--break-lock", "abc123")
    assert code == 0, out + err
    assert lock not in fresh.parameters


def test_a_lock_left_by_the_same_run_is_taken_again(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    assert up()[0] == 1
    run_id = json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))["facts"]["run_id"]
    # 进程被杀，没来得及放锁
    fresh.parameters["/coa3/v3/deploy/record/lock"] = {"Value": json.dumps({"run_id": run_id, "command": "up", "tag": release.tag, "at": "x"}), "Type": "String"}
    fresh.set_rules()
    assert up()[0] == 0 and "/coa3/v3/deploy/record/lock" not in fresh.parameters


def test_addresses_made_again_must_be_the_ones_already_recorded(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    fresh.drop_stack("lpcoa-v3-addresses")
    moved = [effect for effect in _effects(release) if effect.get("starts") != ["vars"]]
    values = {**fakes.good_values(), "SCL_ENTRY_IP_ADDRESS": "203.0.113.99", "LPCOA_ENTRY_ORIGIN": "https://203.0.113.99:8443"}
    fresh.set_effects(*moved, {"tool": "addresses.py", "starts": ["vars"], "files": [{"after": "--output", "text": "".join(f"{name}={values[name]}\n" for name in ADDRESSES)}]})
    (work / "addresses.env").unlink()  # 上一次写出的那一份（下层工具自己也拒绝往一份写着别的地址的文件里写）
    code, out, _ = up()
    # 栈重建出来是别的地址：已经建好的身份源栈用的是原来的。停下，参数库不动
    assert code == 1 and "与参数库里已经记下的不同" in out and "LPCOA_ENTRY_ORIGIN" in out
    assert fresh.inputs()["SCL_ENTRY_IP_ADDRESS"] == fakes.ENTRY_IP


def test_what_is_on_the_build_host_is_checked_only_while_it_is_still_needed(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "4a"], "exit": 1})
    assert up()[0] == 1
    shutil.rmtree(fresh.source_root / release.commit)  # 主机上的检出没了（主机被重建过）
    fresh.set_rules()
    code, out, err = up()
    assert code == 0, out + err
    assert "host-setup（构建主机）构建主机：取代码成一个干净的检出，装工具链，装 COA 的依赖：状态文件记着已通过，但它的结果不在了" in out
    assert len(fresh.ran("fetch-bundle.sh")) == 2 and len(fresh.ran("deploy.sh", "--phase", "1")) == 1
    # 阶段二做完之后，主机上的东西不再有用：不看，也不为了看它去开主机
    shutil.rmtree(fresh.source_root / release.commit)
    commands, starts = len(fresh.commands), len(fresh.ran("buildhost.py", "start"))
    code, out, err = up()
    assert code == 0, out + err
    assert "它的结果不在了" not in out and len(fresh.commands) == commands and len(fresh.ran("buildhost.py", "start")) == starts
    # 关构建主机每次运行到那里都做（前一次运行为了重做某一步开过它）
    assert len(fresh.ran("buildhost.py", "stop")) == 2


def test_the_build_host_reads_the_inputs_again_when_they_are_not_the_current_ones(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "4a"], "exit": 1})
    assert up()[0] == 1
    (fresh.build_root / "lpcoa-v3.env").write_text("SCL_PREFIX='coa3'\n", encoding="utf-8")  # 有人改过主机上的那一份
    fresh.set_rules()
    code, out, err = up()
    assert code == 0, out + err
    assert "host-inputs-2" in next(line for line in out.splitlines() if "它的结果不在了" in line)
    assert (fresh.build_root / "lpcoa-v3.env").read_text(encoding="utf-8").count("\n") > 20


# ---- 在最开头拒绝：输入、两样密钥、撞名 -----------------------------------------------------


def _untouched(account: Any) -> bool:
    return not _writes(account) and not account.journal() and not account.commands


def test_missing_inputs_are_all_named_before_anything_is_asked_of_the_account(up: Any, fresh: Any, write_input: Any) -> None:
    write_input(SCL_LLM_BASE_URL=None, UP_MODEL_EMBEDDING="<UP_MODEL_EMBEDDING>", UP_OPERATOR_CIDR="my office", SCL_ENTRY_IP_ADDRESS="203.0.113.10", UP_TYPO="x")
    code, _, err = up()
    assert code == 2
    for expected in ("缺 SCL_LLM_BASE_URL：模型网关的地址", "缺 UP_MODEL_EMBEDDING", "UP_OPERATOR_CIDR 不是 IPv4 网段", "SCL_ENTRY_IP_ADDRESS 不用给：由地址栈产生", "UP_TYPO 不是输入项"):
        assert expected in err, expected
    assert fresh.calls == [] and _untouched(fresh)


def test_an_input_file_of_another_environment_or_a_frozen_one_is_refused(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input(SCL_PREFIX="coa9")
    code, _, err = up()
    assert code == 2 and "SCL_PREFIX 是 coa9，命令行给的是 coa3：不是同一个环境" in err
    code, _, err = deploy("up", "--coa-prefix", "coa", "--env", "dev", "--tag", release.tag, "--work", work)
    assert code == 2 and "冻结" in err
    write_input(LPCOA_GATEWAY_NAME="launchpad-gw")
    code, _, err = up()
    assert code == 2 and "LPCOA_GATEWAY_NAME" in err
    assert fresh.calls == [] and _untouched(fresh)


def test_an_environment_name_too_long_for_the_console_needs_its_own_console_name(deploy: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input(LPCOA_COA_ENV="prod1")
    arguments = ("up", "--coa-prefix", "coa3", "--env", "prod1", "--tag", release.tag, "--work", work)
    code, _, err = deploy(*arguments)
    assert code == 2 and "LPCOA_LAUNCHPAD_ENV" in err
    write_input(LPCOA_COA_ENV="prod1", LPCOA_LAUNCHPAD_ENV="p1")
    code, out, _ = deploy(*arguments, "--plan")
    assert code == 0 and "launchpad-cn-ec2-p1" in out and "coa3-prod1-identity" in out and "lpcoa-prod1-buildhost" in out


SECRET_PROBLEMS = {
    "the model gateway key is not there": (lambda a: a.secrets.clear(), f"缺少模型网关的密钥：要一个 Secrets Manager 的密钥对象，名字 {deploy_fakes.LLM_SECRET_NAME}"),
    "the password is not there": (lambda a: a.parameters.pop(PASSWORD), f"缺少控制台内置管理员 local-admin 的密码：要一个 SSM 参数，类型 SecureString，名字 {PASSWORD}"),
    "the password is a plain parameter": (lambda a: a.parameters[PASSWORD].update(Type="String"), f"控制台内置管理员 local-admin 的密码的类型不对：参数 {PASSWORD} 是 String，应当是 SecureString"),
    "the password is a list": (lambda a: a.parameters[PASSWORD].update(Type="StringList"), f"参数 {PASSWORD} 是 StringList，应当是 SecureString"),
}  # fmt: skip


@pytest.mark.parametrize("problem", sorted(SECRET_PROBLEMS))
def test_a_secret_that_is_missing_or_of_the_wrong_type_is_named_before_anything_is_changed(problem: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    spoil, message = SECRET_PROBLEMS[problem]
    spoil(fresh)
    code, out, _ = up()
    assert code == 1 and "停在第 2 步 inputs：开始之前的核对没有通过，什么都没有动" in out
    assert message in out and "两样都由管理员本人存，值不经过本工具" in out
    assert _untouched(fresh) and "store-inputs" not in _steps(work, release)


def test_every_missing_secret_is_named_at_once(up: Any, fresh: Any) -> None:
    fresh.secrets.clear()
    fresh.parameters.clear()
    code, out, _ = up()
    assert code == 1
    assert all(text in out for text in ("缺少模型网关的密钥", "缺少控制台内置管理员"))


def test_a_machine_without_a_tool_the_deployment_needs_is_told_before_anything_is_built(up: Any, fresh: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert "cargo" in up_module.LOCAL_TOOLS and "aarch64-linux-gnu-gcc" in up_module.LOCAL_TOOLS  # 策略引擎在操作者的机器上交叉编译
    monkeypatch.setattr(up_module, "LOCAL_TOOLS", (*up_module.LOCAL_TOOLS, "lpcoa-no-such-compiler"))
    code, out, _ = up()
    assert code == 1 and "这台机器上没有：lpcoa-no-such-compiler。" in out and _untouched(fresh)


def test_an_account_without_the_bootstrap_stack_stops_before_anything_is_written(up: Any, fresh: Any) -> None:
    del fresh.stacks["CDKToolkit"]
    code, out, _ = up()
    assert code == 1 and "停在第 3 步 bootstrap" in out and "账号里没有 CDK 引导栈 CDKToolkit" in out and "cdk bootstrap" in out and _untouched(fresh)


def test_a_bootstrap_stack_in_a_failed_state_is_not_something_to_redo_offhand(up: Any, fresh: Any) -> None:
    del fresh.stacks["CDKToolkit"]
    (fresh.home / "stacks.json").write_text(json.dumps({"CDKToolkit": {"status": "UPDATE_ROLLBACK_COMPLETE", "outputs": {}}}), encoding="utf-8")
    code, out, _ = up()
    assert code == 1 and "CDKToolkit 是 UPDATE_ROLLBACK_COMPLETE" in out and "不要为了这次部署随手重做 bootstrap" in out and _untouched(fresh)


def test_a_range_that_overlaps_an_existing_vpc_is_refused_before_anything_is_built(up: Any, fresh: Any, write_input: Any) -> None:
    fresh.vpcs = ["172.31.0.0/16", "10.1.128.0/20"]
    code, out, _ = up()
    assert code == 1 and "LPCOA_VPC_CIDR（10.1.0.0/16）与账号里已有的 VPC 的网段重叠：10.1.128.0/20。" in out and _untouched(fresh)
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")
    code, out, err = up()
    assert code == 0, out + err
    # 自己的 VPC 建好之后不再拿它跟自己比
    fresh.vpcs.append("10.9.0.0/16")
    assert up()[0] == 0


def test_the_one_vpc_must_fit_in_the_quota_before_anything_is_built(up: Any, fresh: Any) -> None:
    fresh.vpcs = ["172.31.0.0/16", "192.168.0.0/16", "192.168.8.0/24", "192.168.9.0/24", "192.168.10.0/24"]
    code, out, _ = up()
    assert code == 1 and "VPC 配额是 5，已经有 5 个；这次部署还要建 1 个" in out and "L-F678F1CE" in out and _untouched(fresh)
    fresh.vpc_quota = 6
    assert up()[0] == 0


def test_the_nat_gateway_must_fit_in_its_zone_before_anything_is_built(up: Any, fresh: Any) -> None:
    # 新建的 VPC 的 NAT 网关落在区域列出的第一个可用区（a）：a 里已有 5 个，b 里有空也不算
    fresh.nat_zones = [f"{fakes.REGION}a"] * 5 + [f"{fakes.REGION}b"]
    code, out, _ = up()
    assert code == 1 and _untouched(fresh)
    assert f"新建的 VPC 把 NAT 网关放在可用区 {fakes.REGION}a" in out and "NAT 网关配额是 5，已经有 5 个；这次部署还要建 1 个" in out
    assert "L-FE5A380F" in out and "装进一个已有的 VPC" in out
    fresh.nat_quota = 6
    assert up()[0] == 0


def test_an_old_boto3_is_told_at_the_start(up: Any, fresh: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    assert up_module._local_python_problems() == []  # noqa: SLF001 - 这台机器上的这一个是够新的
    monkeypatch.setattr(up_module, "_local_python_problems", lambda: ["这个 python3 里的 boto3（1.26.0）不认得 bedrock-agentcore-control"])
    code, out, _ = up()
    assert code == 1 and "停在第 2 步 inputs" in out and "不认得 bedrock-agentcore-control" in out and _untouched(fresh)


def test_parameters_left_under_the_prefix_are_a_collision(up: Any, fresh: Any) -> None:
    # 一套已经拆掉的环境留下的部署配置：只按前缀命名，覆盖写会改掉它；也可能是另一套环境正在用的
    fresh.parameters["/coa3/config"] = {"Value": "{}", "Type": "String"}
    fresh.parameters["/coa3/mcp/runtime-arn"] = {"Value": "arn", "Type": "String"}
    code, out, _ = up()
    assert code == 1 and "参数库的 /coa3/ 下已经有不是这次部署写的参数：/coa3/config、/coa3/mcp/runtime-arn。" in out and _untouched(fresh)
    assert "换一个没用过的前缀；确实是一套已经拆掉的环境留下的，由人先删掉它们" in out


def test_the_config_named_by_the_prefix_alone_is_not_overwritten_when_it_is_somebody_elses(up: Any, fresh: Any) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["pre", "5b"], "exit": 1})
    assert up()[0] == 1
    # 阶段一做完之后、写配置之前，这个前缀下出现了一份部署配置（另一个环境刚写的）
    fresh.parameters["/coa3/config"] = {"Value": "{}", "Type": "String"}
    fresh.set_rules()
    code, out, _ = up()
    assert code == 1 and "coa-config" in out and "/coa3/config 已经存在，不是这次部署写的" in out and "没有覆盖它" in out
    assert not fresh.ran("cn_deploy_config.py")
    del fresh.parameters["/coa3/config"]
    assert up()[0] == 0
    # 自己写过之后，重做这一步是覆盖自己的那一份
    assert len(fresh.ran("cn_deploy_config.py", "--write")) == 1


def test_another_environment_under_the_same_prefix_is_named(up: Any, fresh: Any) -> None:
    fresh.stacks.update({"coa3-v4-identity": {}, "coa3-prod-metric-service": {}})
    code, out, _ = up()
    assert code == 1 and "COA 前缀 coa3 已经被另一个环境用着：coa3-prod-metric-service、coa3-v4-identity。" in out and "换一个这个账号里没用过的前缀" in out
    assert _untouched(fresh)


def test_another_environment_under_the_same_coa_prefix_stops_before_its_config_is_overwritten(up: Any, fresh: Any) -> None:  # noqa: F811
    """账号里已经有同一个前缀、另一个环境名的 COA（coa3-v4）。这套环境 coa3-v3 的 ``coa-config`` 那一步会用
    ``put-parameter --overwrite`` 改写 ``/coa3/config``——那是 coa3-v4 下一次部署要读的配置（签发者、模型名）。
    """
    fresh.stacks.update({f"coa3-v4-{name}": {} for name in ("network", "identity", "mcp")})
    code, out, _ = up()
    written = fresh.ran("cn_deploy_config.py", "--write")
    assert not written, f"up 对着另一个环境也在用的 /coa3/config 发了：{' '.join(written[0]['argv'])}"
    assert code == 1 and "inputs" in out
    # 停下来的原因是那个环境，不是别的：这套环境自己的名字下什么都没有
    assert "COA 前缀 coa3 已经被另一个环境用着：coa3-v4-identity、coa3-v4-mcp、coa3-v4-network。" in out
    assert "已经有这个前缀和环境名的栈" not in out


def test_the_config_parameter_is_named_by_the_prefix_alone() -> None:
    """上一条的前提：部署配置的参数名里没有环境名（``cn_deploy_config.py`` 自己的说明也这么写）。"""
    source = (REPO / "coa/scripts/cn_deploy_config.py").read_text(encoding="utf-8")
    assert 'parameter = f"/{args.prefix}/config"' in source and '"--overwrite"' in source
    assert guard.Names({"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3"}).coa_config_parameter == "/coa3/config"
    assert guard.Names({"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v4"}).coa_config_parameter == "/coa3/config"


@pytest.mark.parametrize(
    "name, value",
    [
        ("SCL_LLM_BASE_URL", "https://user:not-a-real-key@llm.example.com/v1"),
        ("SCL_LLM_BASE_URL", "https://llm.example.com/v1?api_key=not-a-real-key"),
    ],
)
def test_an_address_that_carries_a_credential_is_refused_before_it_is_stored(name: str, value: str) -> None:
    def problems(text: str) -> list[str]:
        try:
            return guard.static_problems(upinput.parse(text).given)
        except guard.Refused as refusal:
            return refusal.problems

    assert not problems("".join(f"{key}='{given}'\n" for key, given in INPUT.items()))  # 对照：原样的输入没有问题
    assert problems("".join(f"{key}='{value if key == name else given}'\n" for key, given in INPUT.items())), f"{name} 被原样接受了"


def test_logs_are_readable_by_their_owner_only(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    logs = list((work / "logs" / release.tag).iterdir())
    assert len(logs) > 40 and {oct(path.stat().st_mode & 0o777) for path in logs} == {"0o600"}
    assert oct((work / "logs" / release.tag).stat().st_mode & 0o777) == "0o700"


COLLISIONS = {
    "a COA stack": ({"coa3-v3-identity": {}}, "coa3-v3-identity"),
    "the addresses stack": ({"lpcoa-v3-addresses": {}}, "lpcoa-v3-addresses"),
    "the build host stack": ({"lpcoa-v3-buildhost": {}}, "lpcoa-v3-buildhost"),
    "a Launchpad stack the host makes": ({"launchpad-base-v3": {}}, "launchpad-base-v3"),
    "the host state stack that outlives a teardown": ({"launchpad-cn-host-state-v3": {}}, "launchpad-cn-host-state-v3"),
}


@pytest.mark.parametrize("existing", sorted(COLLISIONS))
def test_a_name_already_taken_in_the_account_is_refused(existing: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    stacks, named = COLLISIONS[existing]
    fresh.stacks.update(stacks)
    code, out, _ = up()
    assert code == 1 and "停在第 2 步 inputs" in out
    assert f"账号里已经有这个前缀和环境名的栈，而这个工作目录的状态文件里没有它们的记录：{named}。" in out and "没有往上部署" in out
    assert _untouched(fresh)


def test_stacks_of_other_environments_are_not_a_collision(up: Any, fresh: Any) -> None:
    fresh.stacks.update({"coa32-v3-identity": {}, "coa3x-v3-identity": {}, "coa3-v4-notcoa": {}, "launchpad-base-v9": {}, "lpcoa-v20-addresses": {}, "launchpad-base": {}})
    code, out, err = up()
    assert code == 0, out + err


def test_deployment_inputs_already_in_the_parameter_store_are_a_collision(up: Any, fresh: Any) -> None:
    fresh.seed_inputs({"SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_REGION": fakes.REGION})
    code, out, _ = up()
    assert code == 1 and "这个前缀和环境名已经有一套环境的部署输入" in out
    assert not _writes(fresh) and not fresh.journal()


def test_an_environment_deployed_from_another_work_directory_is_not_deployed_over(deploy: Any, up: Any, fresh: Any, release: Any, tmp_path: pathlib.Path, work: pathlib.Path) -> None:
    assert up()[0] == 0
    other = tmp_path / "another-work"
    other.mkdir()
    shutil.copyfile(work / "up.env", other / "up.env")
    journal, writes = len(fresh.journal()), len(_writes(fresh))
    code, out, _ = deploy("up", *LOCATION, "--tag", release.tag, "--work", other, "--profile", "operator")
    assert code == 1 and "回到那个工作目录接着做" in out and "lpcoa-v3-addresses" in out and "coa3-v3-identity" in out
    assert len(fresh.journal()) == journal and len(_writes(fresh)) == writes


def test_an_input_changed_halfway_is_refused(up: Any, fresh: Any, write_input: Any) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "exit": 1})
    assert up()[0] == 1
    fresh.set_rules()
    write_input(LPCOA_VPC_CIDR="10.9.0.0/16")
    code, out, _ = up()
    assert code == 1 and "LPCOA_VPC_CIDR 与参数库里已经记下的不同" in out
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 1
    write_input()
    assert up()[0] == 0


# ---- --plan -----------------------------------------------------------------------------


def _offline(release: Any, account: Any, *argv: Any) -> tuple[int, str, str]:
    import io  # noqa: PLC0415

    from lpcoa_deploy import cli as deploy_cli  # noqa: PLC0415

    def forbidden(**_: Any) -> Any:
        raise AssertionError("这条命令不应当创建任何客户端")

    stdout, stderr = io.StringIO(), io.StringIO()
    code = deploy_cli.main([str(a) for a in argv], stdout=stdout, stderr=stderr, clients_for=forbidden, repo=release.repo, **account.layouts())
    return code, stdout.getvalue(), stderr.getvalue()


def test_plan_lists_everything_and_touches_nothing(fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input()
    code, out, err = _offline(release, fresh, "up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 0, err
    assert fresh.calls == [] and fresh.journal() == [] and fresh.commands == []
    assert sorted(path.name for path in work.iterdir()) == ["up.env"]  # 没有状态文件，没有日志，没有导出物
    # 会建哪些栈、多久、哪些步骤花钱、哪里要人
    assert "会建 25 个栈" in out
    for stack in ("lpcoa-v3-addresses", "lpcoa-v3-vpc", "lpcoa-v3-buildhost", "coa3-v3-{network、eni-warm、identity", *LAUNCHPAD_STACKS):
        assert stack in out, stack
    assert "大致要多久：不出错约 2 小时" in out
    paid = out[out.index("从哪一步起开始计费") : out.index("要人的地方")]
    assert all(step in paid for step in ("addresses：", "network：", "buildhost：", "coa-phase-1：", "coa-phase-2-start：", "launchpad-apply："))
    people = out[out.index("要人的地方") : out.index("不会做的")]
    assert "两样密钥由你存好" in people and "data-smoke：" in people and "中途：没有" in people
    # 说的是谁做：这几处都由脚本核对，地址栈的八个值由这一步写进参数库
    assert "  中途：没有。读差异、抄输出、核对网关角色这几处都由脚本核对（依据见每一步的说明）。" in people.splitlines()
    assert "八个值写进参数库" in [line.strip() for line in out.splitlines()]
    # 每一步都列出来，带着它要发的命令
    for number, spec in enumerate(up_module.SPECS, start=1):
        assert f"[{number}/{len(up_module.SPECS)}] {spec.id}（" in out
    assert "scripts/deploy.sh v3 --phase 1 --publish-assets-first" in out and "deploy_cn.py apply --config" in out
    assert "--account-id <account>" in out and fakes.ACCOUNT not in out
    # 读数据的冒烟两半都列出来：不带令牌被拒；带测试账户本人的令牌（给了那两项输入才做）
    smoke = out[out.index("] data-smoke（") : out.index("] finish（")]
    assert "smoke-ungranted" in smoke and "--execute --coa-checks" in smoke
    assert "smoke-user-token" in smoke and "--user-granted yes" in smoke and "（给了测试账户的两项输入才做）" in smoke
    assert "--user-login <LPCOA_SMOKE_USER_LOGIN> --user-password-parameter <LPCOA_SMOKE_USER_PASSWORD_PARAMETER>" in smoke


def test_plan_gives_the_times_a_real_run_took(fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    write_input()
    code, out, err = _offline(release, fresh, "up", *LOCATION, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 0, err
    overview = out[out.index("大致要多久") : out.index("从哪一步起开始计费")]
    # 照 docs/deployment-guide/faq.md 的耗时表：阶段一 18 到 31 分钟，送代码包 2 到 6 分钟，只读差异近 5 到近 6 分钟
    assert "阶段一约 30 分" in overview
    for said in ("coa-phase-1 约 30 分", "send-bundle 2–6 分", "coa-diff 2–6 分", "launchpad-apply 约 45 分"):
        assert said in overview, said
    # 分项加起来还在总数里：地址栈和构建主机 15、阶段一 30、阶段二 75（Launchpad 与它重叠）、其余 15
    assert "不出错约 2 小时到 2 小时 15 分" in overview and 15 + 30 + 75 + 15 <= 135


@pytest.mark.parametrize(("env", "console"), [("v3", None), ("prod1", "p2"), ("default", "p2")])
def test_a_file_init_wrote_is_one_up_accepts(fresh: Any, release: Any, work: pathlib.Path, env: str, console: str | None) -> None:
    """``init`` 放过的名字，填好之后 ``up --plan`` 不会因为名字再拒绝：两条命令过的是同一条校验。"""
    extra = ["--launchpad-env", console] if console else []
    code, _, err = _offline(release, fresh, "init", "--coa-prefix", "coa3", "--env", env, *extra, "--work", work)
    assert code == 0, err
    text = (work / "up.env").read_text(encoding="utf-8")
    for name in ("SCL_LLM_BASE_URL", "UP_LLM_API_KEY_SECRET", "UP_MODEL_LLM", "UP_MODEL_EMBEDDING", "UP_OPERATOR_CIDR"):
        assert f"{name}='<{name}>'" in text
        text = text.replace(f"{name}='<{name}>'", f"{name}='{INPUT[name]}'")
    (work / "up.env").write_text(text, encoding="utf-8")
    code, out, err = _offline(release, fresh, "up", "--coa-prefix", "coa3", "--env", env, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 0, err
    assert f"launchpad-cn-ec2-{console or env}" in out and f"coa3-{env}-" in out


@pytest.mark.parametrize(("env", "console"), [("default", None), ("kb", None), ("prod1", None), ("prod1", "kb"), ("abcdefghijklm", "p2")])
def test_a_name_up_refuses_is_refused_by_init_first(fresh: Any, release: Any, work: pathlib.Path, write_input: Any, env: str, console: str | None) -> None:
    extra = ["--launchpad-env", console] if console else []
    code, out, by_init = _offline(release, fresh, "init", "--coa-prefix", "coa3", "--env", env, *extra, "--work", work)
    assert code == 2 and out == "" and not work.exists()
    # 同样的名字手写进输入文件：up --plan 拒绝，说的每一条 init 都已经说过
    write_input(LPCOA_COA_ENV=env, LPCOA_LAUNCHPAD_ENV=console)
    code, _, by_up = _offline(release, fresh, "up", "--coa-prefix", "coa3", "--env", env, "--tag", release.tag, "--work", work, "--profile", "operator", "--plan")
    assert code == 2
    problems = [line for line in by_up.splitlines() if line.startswith("  - ")]
    assert problems and problems == [line for line in by_init.splitlines() if line.startswith("  - ")][: len(problems)]


# ---- 读数据的冒烟：给了一个已经开放的数据域才做（接线在第一次运行里已经做完）------------------------


def _open(write_input: Any) -> None:
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE)


def test_a_namespace_given_later_is_only_read_by_the_data_smoke(up: Any, fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    assert up()[0] == 0
    before = len(fresh.ran("coa-wiring"))
    _open(write_input)
    code, out, err = up()
    assert code == 0, out + err
    # 第二次运行只多出读数据的冒烟：不写开放的数据域，不重建目标，不重新登记。不给服务主体授权，不以服务身份读数据
    wiring = [row["argv"][0] for row in fresh.ran("coa-wiring")][before:]
    assert wiring == ["smoke-ungranted"]
    assert not fresh.ran("coa-wiring", "set-namespaces")
    base = [
        "--region", fakes.REGION, "--launchpad-env", "v3", "--gateway-name", "launchpad-gw-v3", "--target-name", "coa",
        "--runtime-arn", fakes.RUNTIME_ARN, "--coa-prefix", "coa3", "--coa-env", "v3", "--identity-name", "launchpad",
    ]  # fmt: skip
    pin = ["--principal", fakes.PRINCIPAL, "--namespace-id", fakes.NAMESPACE]
    credentials = ["--profile", "operator"]
    assert fresh.ran("coa-wiring", "smoke-ungranted")[0]["argv"] == ["smoke-ungranted", *base, *pin, *credentials, "--execute", "--coa-checks"]
    assert len(fresh.ran("coa-wiring", "create-target")) == 1 and len(fresh.ran("coa-wiring", "register-catalog")) == 1
    assert all(row["env"]["COA_WIRING_OUTPUT_DIR"] == str(work / "wiring") for row in fresh.ran("coa-wiring"))
    # 拦截器在第一次运行里就挂上了（跟着数据目标走）：演练、挂接、只读核对各一次，第二次运行不再做
    attach = fresh.ran("attach-interceptor.sh")
    root = attach[0]["argv"][1]
    # 只读核对带着专用 runtime 的 ARN：名叫数据目标的那个目标必须正好指向它
    assert [row["argv"] for row in attach] == [
        ["--root", root, "--coa-user-token-key", fakes.USER_TOKEN_KEY], ["--root", root, "--apply", "--coa-user-token-key", fakes.USER_TOKEN_KEY],
        ["--root", root, "--check", "--coa-runtime-arn", fakes.RUNTIME_ARN, "--require-data-key",
         "--coa-user-token-key", fakes.USER_TOKEN_KEY]]
    assert root.endswith("/launchpad")
    # 没有给测试账户：经密封路真的读一次这一步不做，并且说了
    assert not fresh.ran("coa-wiring", "smoke-user-token") and "确认走的是密封路”这一次没有做" in out
    # 最后让专用服务只认封给它的用户令牌：写一次，只读核对一次，排在挂接和核对之后
    form = ["token-form", "--form", "sealed", "--name", "launchpad", "--region", fakes.REGION, "--resource-prefix", "coa3", "--env", "v3"]
    flips = fresh.ran("cn_service_runtime_policy.py", "token-form")
    assert [row["argv"] for row in flips] == [form, [*form[:3], "--check-only", *form[3:]]]
    assert fresh.journal().index(flips[0]) > fresh.journal().index(fresh.ran("attach-interceptor.sh", "--check")[0])
    # 挂接排在第一次运行的登记之后；后来才补的读数据的冒烟是在拦截器后面做的
    journal = fresh.journal()
    assert journal.index(fresh.ran("coa-wiring", "register-catalog")[0]) < journal.index(attach[0]) < journal.index(fresh.ran("coa-wiring", "smoke-ungranted")[0])
    assert fresh.inputs()["LPCOA_NAMESPACE_ID"] == fakes.NAMESPACE  # 新给的输入写进了参数库
    # 两个产品没有被再部署一遍
    for tool, parts in ONCE:
        assert len(fresh.ran(tool, *parts)) == 1, (tool, parts)
    steps = _steps(work, release)
    assert {spec.id for spec in up_module.SPECS} - set(steps) == ONLY_WHEN_CONTINUING
    # 没有给测试账户：经密封路读一次的那一步记为“跳过”，不是“通过”；别的都通过
    assert {name for name, record in steps.items() if record["status"] != "passed"} == {"interceptor-smoke"}
    assert steps["interceptor-smoke"]["status"] == "skipped" and "没有测试账户" in steps["interceptor-smoke"]["message"]
    # 收尾的汇总里列着它，没有混在“通过”里
    assert "跳过、没有做的步骤（不算通过" in out and "  interceptor-smoke：" in out
    assert "步 interceptor-smoke 跳过，没有做（不记为通过）" in out
    # 没给测试账户：带本人令牌的那一半没有做，这一步和收尾都写明，不是悄悄跳过
    assert out.count(up_module.NO_SMOKE_USER) == 2 and "LPCOA_SMOKE_USER_LOGIN" in up_module.NO_SMOKE_USER
    assert "不带用户令牌的调用被拒，已验；带本人令牌读得到数据，没有验。" in out


def test_no_step_grants_the_service_principal_or_reads_data_as_the_service_identity() -> None:
    """没带提问人本人令牌的查数调用一律拒绝。依赖“给服务主体授权”的几步不在步骤表里。"""
    ids = [spec.id for spec in up_module.SPECS]
    # 构建主机停下之后恰好是这几步：接线（建目标、通道冒烟、登记目录）、读数据的冒烟、拦截器、收尾
    assert ids[ids.index("buildhost-stop") + 1 :] == [
        "pre-5j", "gateway-target", "channel-smoke", "register-catalog", "data-smoke",
        "interceptor-plan", "interceptor-attach", "interceptor-check", "interceptor-smoke", "user-token-form", "finish",
    ]  # fmt: skip
    assert up_module.CONFIRMABLE == ("up:diff-read",)  # 这一条只在换标签续跑时出现
    # 读数据的冒烟里没有“以服务身份读到数据”：一半验没带令牌被拒，一半以一个人的身份读（两条命令的写法由演练那条用例看）
    assert len(up_module.DATA_SMOKE) == 1 and len(up_module.DATA_SMOKE_AS_USER) == 1
    # 服务身份照旧建、照旧启用
    assert {"service-identity", "service-policy-put", "service-policy-verify", "service-enable"} <= set(ids)
    # serve 的资源策略排在专用 runtime 的之后、启用服务身份之前
    assert ids[ids.index("service-policy-show") + 1:ids.index("service-enable")] == ["serve-policy-put", "serve-policy-verify", "serve-policy-show"]
    # 开放哪个数据域不在这条命令里：它调的接线子命令恰好是这几个，没有往控制项里写数据域的，也没有以服务身份读数据的
    source = pathlib.Path(up_module.__file__).read_text(encoding="utf-8")
    assert set(re.findall(r'_wiring\("([a-z-]+)"', source)) == {
        "validate", "precheck", "create-target", "smoke-channel", "register-catalog", "smoke-ungranted", "smoke-user-token",
    }  # fmt: skip


SMOKE_USER = {"LPCOA_SMOKE_USER_LOGIN": "smoke-reader", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER": "lpcoa-smoke-reader-password-v3"}


def test_with_a_test_account_the_data_smoke_reads_as_that_person(up: Any, fresh: Any, work: pathlib.Path, write_input: Any) -> None:
    """两项输入给了：不带令牌被拒之后，以这个账户登录控制台取本人的令牌，六个工具里读得到数据、审计行记在这个人名下。"""
    assert up()[0] == 0
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **SMOKE_USER)
    values = fakes.good_values()
    code, out, err = up()
    assert code == 0, out + err
    wiring = [row["argv"][0] for row in fresh.ran("coa-wiring")]
    assert wiring == [
        "validate", "precheck", "create-target", "smoke-channel", "register-catalog", "smoke-ungranted", "smoke-user-token",
        "smoke-user-token",  # 挂接之后经密封路再读一次
    ]
    # 第二次在三步挂接之后，带 --require-interceptor：网关上没有拦截器它就不通过
    journal = fresh.journal()
    first, sealed = fresh.ran("coa-wiring", "smoke-user-token")
    assert "--require-interceptor" not in first["argv"]
    assert sealed["argv"][-17:] == [*first["argv"][-16:-14], "--require-interceptor", *first["argv"][-14:]]
    assert journal.index(sealed) > journal.index(fresh.ran("attach-interceptor.sh", "--check")[0])
    assert up_module.NO_SEALED_SMOKE not in out
    argv = first["argv"]
    assert argv[-16:] == [
        "--execute", "--coa-checks", "--user-granted", "yes", "--console-url", values["SCL_LAUNCHPAD_ORIGIN"], "--console-ca-file", str(work / "entry-ca.pem"),
        "--console-workspace", "default", "--idp-issuer", values["LPCOA_ENTRY_ORIGIN"] + "/idp/realms/platform",
        "--user-login", "smoke-reader", "--user-password-parameter", "lpcoa-smoke-reader-password-v3",
    ]  # fmt: skip
    assert "--principal" in argv and "--namespace-id" in argv
    assert fresh.inputs()["LPCOA_SMOKE_USER_LOGIN"] == "smoke-reader"  # 新给的输入写进了参数库（只有名字，没有密码）
    assert up_module.NO_SMOKE_USER not in out and "带测试账户本人的令牌读得到数据，已验。" in out


@pytest.mark.parametrize("failing", ["smoke-ungranted", "smoke-user-token"])
def test_a_failed_data_smoke_fails_the_run(up: Any, fresh: Any, write_input: Any, failing: str) -> None:
    """不带令牌的调用读到了数据（专用服务还是旧的），或带本人令牌读不到：这次运行不算过，收尾不说“已验”。"""
    assert up()[0] == 0
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **SMOKE_USER)
    fresh.set_rules({"tool": "coa-wiring", "starts": [failing], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "data-smoke" in out and "已验" not in out
    if failing == "smoke-ungranted":
        assert not fresh.ran("coa-wiring", "smoke-user-token")


def test_a_failed_channel_smoke_stops_before_the_catalog(up: Any, fresh: Any) -> None:
    """没有用户令牌的调用拿到了回答，或者通道没通：不往下登记工具目录——Agent 看不到一个没验过的通道。"""
    fresh.set_rules({"tool": "coa-wiring", "starts": ["smoke-channel"], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "channel-smoke" in out
    assert len(fresh.ran("coa-wiring", "create-target")) == 1 and not fresh.ran("coa-wiring", "register-catalog")
    fresh.set_rules()
    assert up()[0] == 0
    assert len(fresh.ran("coa-wiring", "create-target")) == 1 and len(fresh.ran("coa-wiring", "register-catalog")) == 1


@pytest.mark.parametrize("given", [{"LPCOA_SMOKE_USER_LOGIN": "smoke-reader"}, {"LPCOA_SMOKE_USER_PASSWORD_PARAMETER": "p"},
                                   {"LPCOA_SMOKE_USER_LOGIN": "local-admin", "LPCOA_SMOKE_USER_PASSWORD_PARAMETER": "p"}])  # fmt: skip
def test_half_a_test_account_or_the_built_in_administrator_is_refused_before_anything_runs(up: Any, fresh: Any, write_input: Any, given: dict[str, str]) -> None:
    assert up()[0] == 0
    before = len(fresh.ran("coa-wiring"))
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **given)
    code, out, err = up()
    assert code != 0 and "LPCOA_SMOKE_USER_LOGIN" in out + err
    assert len(fresh.ran("coa-wiring")) == before


def test_a_failed_wiring_step_stops_before_the_catalog(up: Any, fresh: Any) -> None:
    fresh.set_rules({"tool": "coa-wiring", "starts": ["create-target"], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "gateway-target" in out
    assert not fresh.ran("coa-wiring", "smoke-channel") and not fresh.ran("coa-wiring", "register-catalog")
    fresh.set_rules()
    assert up()[0] == 0
    assert len(fresh.ran("coa-wiring", "smoke-channel")) == 1 and len(fresh.ran("coa-wiring", "register-catalog")) == 1


def test_a_run_from_scratch_has_nothing_to_confirm(up: Any, fresh: Any) -> None:
    """``up`` 自己的那一条确认只在换标签续跑时出现：从零部署时给它，被拒绝，什么都没动。"""
    code, out, _ = up("--confirm", "up:diff-read")
    assert code == 1 and "--confirm 给的不是这次部署要确认的条目：up:diff-read" in out and _untouched(fresh)


# ---- 做完之后说什么；status；与升级的衔接；down ---------------------------------------------


def test_the_end_says_where_to_look_and_prints_no_secret(up: Any, fresh: Any, work: pathlib.Path) -> None:
    code, out, err = up()
    assert code == 0, out + err
    end = out[out.index("两个产品都起来了") :]
    for expected in (
        "inputs show --coa-prefix coa3 --env v3 --profile operator --values 里的 SCL_LAUNCHPAD_ORIGIN", str(work / "entry-ca.pem"),
        "/downloads/coa-entry-ca.pem", "EntryCaFingerprintSha256", "登录名 admin", "coa3-v3-idp/initial-admin-password", f"参数 {PASSWORD} 里",
        "第 7 步 登录控制台，登记模型网关", "Agent 查数据的通道已经接好", "在它的页面上开放或收回", "读数据的冒烟没有做", "这不等于“可以用了”",
    ):  # fmt: skip
        assert expected in end, expected
    assert fakes.ENTRY_IP not in end and fakes.CONSOLE_IP not in end and "本工具不应当读到它" not in out


def test_status_reads_the_state_of_a_deployment(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "uv", "match": ["apply"], "exit": 1})
    assert up()[0] == 1
    calls = len(fresh.calls)
    code, out, _ = deploy("status", "--work", work, "--tag", release.tag)
    assert code == 0 and len(fresh.calls) == calls
    assert f"coa3-v3 从零部署 {release.tag}" in out
    assert "launchpad-apply：失败" in out and "coa-phase-1：通过" in out and "coa-phase-2：没做" in out
    assert "coa-phase-2-start：通过" in out


def test_an_upgrade_is_refused_while_the_first_deployment_is_unfinished(deploy: Any, up: Any, fresh: Any, release: Any, tmp_path: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    assert up()[0] == 1
    journal = len(fresh.journal())
    code, out, _ = deploy("upgrade", *LOCATION, "--tag", release.tag, "--work", tmp_path / "upgrade-work", "--profile", "operator")
    assert code == 1 and "从零部署（lpcoa-deploy up" in out and "还没有做完" in out
    assert len(fresh.journal()) == journal


def test_down_is_a_plan_and_nothing_else(fresh: Any, release: Any, work: pathlib.Path, write_input: Any) -> None:
    code, _, err = _offline(release, fresh, "down", *LOCATION)
    assert code == 2 and "没有实现删除：拆环境不可逆，怎么做由环境所有者另定。加 --plan 看方案" in err
    code, out, err = _offline(release, fresh, "down", *LOCATION, "--plan")
    assert code == 0, err
    for expected in (
        "只打印方案，什么都不动", "launchpad-cn-console-nlb-v3", "人：解除主机栈 launchpad-cn-ec2-v3 和实例的终止保护", "launchpad-cn-host-state-v3",
        "coa/scripts/destroy.sh", "/coa3/v3/deploy/inputs", "lpcoa-v3-buildhost", "lpcoa-v3-addresses", "本工具从不解除任何保护",
        "coa3-v3-identity、coa3-v3-storage", "会丢的数据", "释放之后拿不回来", "模型网关的密钥对象可能与别的环境共用",
        "数据源不用在控制台里删", "调用数据服务的函数 coa3-v3-sources-federation-provisioner", "有一项没做成就以退出码 1 停在这里，一个栈都不删",
    ):  # fmt: skip
        assert expected in out, expected
    # 栈名改过默认值的环境：给当初的输入文件
    path = write_input(LPCOA_LAUNCHPAD_STACK_NAME="launchpad-cn-ec2-blue-v3")
    code, out, _ = _offline(release, fresh, "down", *LOCATION, "--plan", "--input", path)
    assert code == 0 and "launchpad-cn-ec2-blue-v3" in out
    assert fresh.calls == [] and fresh.journal() == []


# ---- 发出去的每一条命令，真的下层工具都认 ---------------------------------------------------


def _real_parsers() -> dict[str, Any]:
    """真的下层工具各自的命令行解析器（不是桩）。只解析参数，不执行。"""
    import importlib.util  # noqa: PLC0415
    import sys  # noqa: PLC0415

    repo = pathlib.Path(__file__).resolve().parents[3]

    def load(name: str, relative: str) -> Any:
        spec = importlib.util.spec_from_file_location(name, repo / relative)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # dataclass 要能按模块名找到自己
        spec.loader.exec_module(module)
        return module

    sys.path.insert(0, str(repo / "integration" / "scripts"))
    from coa_wiring import cli as wiring  # noqa: PLC0415
    from lpcoa_preflight import cli as preflight  # noqa: PLC0415

    return {
        "coa-wiring": wiring.build_parser(),
        "lpcoa-preflight": preflight.build_parser(),
        "addresses.py": load("real_addresses", "platform/addresses/addresses.py").parser(),
        "buildhost.py": load("real_buildhost", "platform/buildhost/buildhost.py").parser(),
        "cn_service_runtime_policy.py": load("real_runtime_policy", "coa/scripts/cn_service_runtime_policy.py")._parser(),  # noqa: SLF001
        "cn_serve_runtime_policy.py": load("real_serve_policy", "coa/scripts/cn_serve_runtime_policy.py")._parser(),  # noqa: SLF001
    }


def test_every_command_of_a_whole_run_is_one_the_real_lower_tools_accept(up: Any, fresh: Any, write_input: Any) -> None:
    assert up()[0] == 0
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **SMOKE_USER)  # 两半的读数据冒烟都发出来
    assert up()[0] == 0
    parsers = _real_parsers()
    seen: dict[str, int] = {}
    for row in fresh.journal():
        parser = parsers.get(row["tool"])
        if parser is None:
            continue
        try:
            parser.parse_args(row["argv"])
        except SystemExit as refused:
            raise AssertionError(f"{row['tool']} 不认这条命令：{row['argv']}") from refused
        seen[row["tool"]] = seen.get(row["tool"], 0) + 1
    # 八条接线命令：接线和冒烟的七条，加挂接之后经密封路再读一次的那一条（--require-interceptor）
    assert set(seen) == set(parsers) and seen["coa-wiring"] == 8 and seen["lpcoa-preflight"] > 25
    assert len(fresh.ran("coa-wiring", "smoke-user-token", "--require-interceptor")) == 1


# ---- 只读的核对：比对只算这次部署自己的；不过时可以带理由放行 ---------------------------------


def _snapshot(**sections: dict[str, Any]) -> str:
    """一张真的格式的快照（``lpcoa_preflight/snapshot.py``），各节的内容由用例给。"""
    from lpcoa_preflight import TOOL, snapshot  # noqa: PLC0415

    environment = {"LPCOA_INTEGRATION_PREFIX": "lpcoa-v3-", "SCL_PREFIX": "coa3", "LPCOA_COA_ENV": "v3", "LPCOA_LAUNCHPAD_ENV": "v3"}
    base = {name: {} for name in ("stacks", "runtimes", "cdk_bootstrap", "elastic_ips", "lakeformation_admins", "logs_resource_policies", "apigateway_account")}
    return json.dumps({"tool": TOOL, "format": snapshot.FORMAT, "taken_at": "t", "region": fakes.REGION, "new_environment": environment, "sections": {**base, **sections}, "errors": {}})


BEFORE = {
    "stacks": {"other-env-stack": {"status": "UPDATE_COMPLETE", "last_updated": "t0", "termination_protection": True}},
    "runtimes": {"somebodys_agent": {"status": "READY", "version": "3", "last_updated_at": "t0"}},
    "cdk_bootstrap": {"CDKToolkit": {"exists": True, "bootstrap_version": "27"}},
    "lakeformation_admins": {"other-admin-role": {}},
}
OTHERS_MOVED = {
    # 两个多小时里别的环境有人重新发布了一个 Agent、有人建了一个 Agent；这套环境自己多了栈和一个数据湖管理员。
    # （别的环境的栈在这期间变了不在这里：那是要停的，见下面“会停”的一组。）
    "stacks": {**BEFORE["stacks"], "coa3-v3-identity": {"status": "CREATE_COMPLETE"}},
    "runtimes": {"somebodys_agent": {"status": "READY", "version": "4", "last_updated_at": "t1"}, "another_new_agent": {"status": "READY"}},
    "cdk_bootstrap": BEFORE["cdk_bootstrap"],
    "lakeformation_admins": {"other-admin-role": {}, "coa3-v3-lakeformation-admin": {}},
}


def _stopped_at_the_last_comparison(up: Any, fresh: Any, release: Any, work: pathlib.Path, after: dict[str, Any]) -> None:
    """做到最后一次比对停下（假的 compare 退出 1），再把两张快照换成真格式的：重跑时这一步重新拍“之后”、重新比。"""
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["compare", "--before", str(work / f"snapshot-{release.tag}-before.json"), "--after", str(work / f"snapshot-{release.tag}-after.json")], "exit": 1})
    assert up()[0] == 1
    (work / f"snapshot-{release.tag}-before.json").write_text(_snapshot(**BEFORE), encoding="utf-8")
    fresh.set_effects(*_effects(release), {"tool": "lpcoa-preflight", "starts": ["snapshot"], "files": [{"after": "--output", "text": _snapshot(**after)}]})


def test_what_other_environments_did_meanwhile_is_not_a_difference_of_this_deployment(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    _stopped_at_the_last_comparison(up, fresh, release, work, OTHERS_MOVED)
    code, out, err = up()
    assert code == 0, out + err
    assert "有 2 处只记不停，不算这次部署的差异" in out and "账号级共享的东西没有变" in out
    # 只记的逐项打在屏幕上：节、名字、哪个字段从什么变成什么
    assert "  - 原有的变了：runtimes 的 somebodys_agent（last_updated_at t0→t1、version 3→4）" in out
    assert "  - 多出来、归不到这套环境名下：runtimes 的 another_new_agent" in out
    others = json.loads((work / f"snapshot-{release.tag}-after-others.json").read_text(encoding="utf-8"))
    assert others == {
        "原有的变了": {"runtimes": ["somebodys_agent（last_updated_at t0→t1、version 3→4）"]},
        "多出来、归不到这套环境名下": {"runtimes": ["another_new_agent"]},
    }
    assert fresh.record()["state"] == "done" and "/coa3/v3/deploy/record/overrides" not in fresh.parameters


@pytest.mark.parametrize(
    "change, said",
    [
        ({"lakeformation_admins": {"coa3-v3-lakeformation-admin": {}}}, "原有的没了：lakeformation_admins 的 other-admin-role"),
        ({"cdk_bootstrap": {"CDKToolkit": {"exists": True, "bootstrap_version": "30"}}}, "原有的变了：cdk_bootstrap 的 CDKToolkit"),
        ({"elastic_ips": {"eipalloc-0f00": {"name": "somebody-else", "associated": False}}}, "多出来、归不到这套环境名下：elastic_ips 的 eipalloc-0f00"),
        # 别的环境的栈在这期间被更新了、多出来一个说不清是谁的栈：部署层，停
        (
            {"stacks": {"other-env-stack": {"status": "UPDATE_COMPLETE", "last_updated": "t1", "termination_protection": True}, "coa3-v3-identity": {"status": "CREATE_COMPLETE"}}},
            "原有的变了：stacks 的 other-env-stack（last_updated t0→t1）",
        ),
        ({"stacks": {**OTHERS_MOVED["stacks"], "nobodys-stack": {"status": "CREATE_COMPLETE"}}}, "多出来、归不到这套环境名下：stacks 的 nobodys-stack"),
    ],
)
def test_a_change_in_what_the_whole_account_shares_stops_until_a_person_has_looked(change: dict[str, Any], said: str, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    _stopped_at_the_last_comparison(up, fresh, release, work, {**OTHERS_MOVED, **change})
    code, out, _ = up()
    assert code == 1 and "snapshot-after" in out and said in out and "--override snapshot-after --reason" in out
    assert fresh.record()["state"] == "deploying"
    code, out, err = up("--override", "snapshot-after", "--reason", "数据湖管理员是另一个环境这期间重新部署时改的，已同它的操作者确认")
    assert code == 0, out + err
    assert fresh.record()["state"] == "done" and "这次部署里人工放行过的只读核对" in out
    # 谁、什么时候、为什么、当时的差异：状态文件和部署记录里都有
    state = json.loads((work / f"up-{release.tag}.json").read_text(encoding="utf-8"))
    entry = state["steps"]["snapshot-after"]["overridden"]
    assert entry["who"] == "assumed-role/Admin/operator-session" and entry["reason"].startswith("数据湖管理员是另一个环境") and entry["at"].endswith("Z")
    assert said in entry["difference"] and state["overrides"] == [entry]
    (recorded,) = json.loads(fresh.parameters["/coa3/v3/deploy/record/overrides"]["Value"])
    assert (recorded["step"], recorded["who"], recorded["reason"]) == ("snapshot-after", entry["who"], entry["reason"]) and said in recorded["difference"]


def test_a_read_only_check_that_fails_can_be_let_through_with_a_reason_and_is_recorded(deploy: Any, up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "4a"], "exit": 1, "output": '{"checks": [{"id": "coa.runtimes_ready", "ok": false, "actual": "the answer has another shape"}]}'})
    assert up()[0] == 1
    code, out, err = up("--override", "post-4a", "--reason", "预检按另一种应答形状写的，runtime 在控制台里看是 READY")
    assert code == 0, out + err
    assert "第 47 步 post-4a 没有通过" in out or "post-4a 没有通过" in out
    assert "按 --override 放行（assumed-role/Admin/operator-session：预检按另一种应答形状写的" in out
    (recorded,) = json.loads(fresh.parameters["/coa3/v3/deploy/record/overrides"]["Value"])
    assert "coa.runtimes_ready" in recorded["difference"] and "the answer has another shape" in recorded["difference"]
    code, out, _ = deploy("status", "--work", work, "--tag", release.tag)
    assert "post-4a：人工放行（assumed-role/Admin/operator-session：预检按另一种应答形状写的" in out


def test_an_override_is_only_for_a_read_only_check_that_has_just_failed(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    assert up()[0] == 1
    journal = len(fresh.journal())
    # 会改东西的步骤没有放行
    code, out, _ = up("--override", "coa-phase-1", "--reason", "栈其实建好了，我在控制台里看过")
    assert code == 1 and "--override 不能用于 coa-phase-1：只有只读的核对" in out and len(fresh.journal()) == journal
    for step in ("service-policy-verify", "data-smoke", "register-catalog", "tag", "inputs", "launchpad-plan", "bootstrap", "nothing"):
        assert up("--override", step, "--reason", "一个足够长的理由，说明为什么")[0] == 1, step
    assert len(fresh.journal()) == journal
    # 没有失败过的核对不能预先放行；理由不能空着
    code, out, _ = up("--override", "post-3", "--reason", "先放行了再说，省得它停")
    assert code == 1 and "post-3 现在不是“失败”" in out
    fresh.set_rules({"tool": "lpcoa-preflight", "starts": ["post", "3"], "exit": 1})
    assert up()[0] == 1
    code, out, _ = up("--override", "post-3", "--reason", "ok")
    assert code == 1 and "--reason 要写清为什么" in out
    code, _, err = up("--reason", "没有说放行哪一步")
    assert code == 2 and "--reason 是 --override 的理由" in err
    # 这次它自己过了：没有用到放行，什么都不记
    fresh.set_rules()
    code, out, err = up("--override", "post-3", "--reason", "身份源的任务数这一项读晚了一步")
    assert code == 0, out + err
    assert "overridden" not in _steps(work, release)["post-3"] and "/coa3/v3/deploy/record/overrides" not in fresh.parameters


def test_every_overridable_step_changes_nothing(fresh: Any) -> None:
    overridable = {spec.id for spec in up_module.SPECS if spec.overridable}
    assert all(not spec.changes for spec in up_module.SPECS if spec.overridable)
    assert {"snapshot-after", "snapshot-phase-1", "coa-diff", "entry-health", "console-health", "post-p", "pre-3", "post-4b", "post-5e"} <= overridable
    assert "pre-5j" in overridable
    # 通道冒烟证明的是“没有用户令牌的调用读不到任何东西”：不过就是不过，不能带理由放行
    assert not overridable & {"tag", "inputs", "bootstrap", "service-policy-verify", "launchpad-plan", "channel-smoke", "data-smoke", "validate-5c"}


def test_the_snapshot_is_compared_once_after_phase_one_too(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    assert up()[0] == 0
    compares = [row["argv"][row["argv"].index("--after") + 1] for row in fresh.ran("lpcoa-preflight", "compare")]
    assert compares == [str(work / f"snapshot-{release.tag}-phase1.json"), str(work / f"snapshot-{release.tag}-after.json")]
    first = next(i for i, row in enumerate(fresh.journal()) if row["tool"] == "lpcoa-preflight" and row["argv"][0] == "compare")
    assert _check(fresh, "post", "3") < first < _index(fresh, "cn_deploy_config.py", "--write")


def test_lines_of_the_deployment_logs_a_person_should_read_are_listed_without_failing(up: Any, fresh: Any) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "output": "coa3-v3-identity | AccessDenied: User is not authorized to perform iam:PassRole\nNeither pip nor pip3 is functional"})
    code, out, err = up()
    assert code == 0, out + err
    notes = out[out.index("coa-phase-1-log") : out.index("protect-1（")]
    assert "有 1 行要人看一眼" in notes and "AccessDenied: User is not authorized to perform iam:PassRole" in notes and "Neither pip" not in notes
    assert "coa-phase-2 的日志里没有" in out


def test_a_failed_phase_says_what_a_person_does_before_running_again(up: Any, fresh: Any) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "1"], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "retained_resources.py leftovers --prefix coa3 --env v3 --region cn-northwest-1 --stack <失败的栈>" in out
    assert "\n重跑之前：看失败的栈停在什么状态；" in out
    assert "要人先关掉这个失败的栈的终止保护" in out


def test_phase_two_that_dies_at_its_first_checks_stops_before_launchpad_is_deployed(up: Any, fresh: Any, release: Any, work: pathlib.Path) -> None:
    fresh.set_rules({"tool": "deploy.sh", "match": ["--phase", "2"], "exit": 2, "output": "deploy.sh: the stored config does not match the identity stack"})
    code, out, _ = up()
    assert code == 1 and "coa-phase-2-start" in out and "刚启动就结束了（done，退出码 2）" in out and "the stored config does not match the identity stack" in out
    # Launchpad 的只读步骤已经做过，会开始计费的那一步没有
    assert fresh.ran("uv", "plan") and not fresh.ran("uv", "apply")
    fresh.set_rules()
    code, out, err = up()
    assert code == 0, out + err
    # 重做是另一个作业；后面认领的是它
    assert _steps(work, release)["coa-phase-2"]["job"]["name"].endswith("-coa-phase-2-early2")
    assert len(fresh.ran("deploy.sh", "--phase", "2")) == 2 and len(fresh.ran("uv", "apply")) == 1


def test_the_log_group_of_a_runtime_nobody_has_called_yet_is_made_first(up: Any, fresh: Any) -> None:
    fresh.log_groups_missing = True
    code, out, err = up()
    assert code == 0, out + err
    group = "/aws/bedrock-agentcore/runtimes/coa3_v3_mcp_svc_launchpad-AbCdEf1234-DEFAULT"
    assert f"logs:CreateLogGroup {group}" in fresh.calls and fresh.retention == {group: 90} and "先建了它" in out


def test_a_sealed_path_that_does_not_read_data_stops_the_run_before_it_says_done(up: Any, fresh: Any, write_input: Any) -> None:
    """挂接之后经密封路读不到数据（或者网关上其实没有拦截器）：停在 interceptor-smoke，不说做完了。"""
    assert up()[0] == 0
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **SMOKE_USER)
    fresh.set_rules({"tool": "coa-wiring", "match": ["--require-interceptor"], "exit": 1})
    code, out, _ = up()
    assert code == 1 and "步 interceptor-smoke" in out
    assert len(fresh.ran("coa-wiring", "smoke-user-token")) == 2 and fresh.ran("attach-interceptor.sh", "--check")


@pytest.mark.parametrize(("words", "step"), [(["--root"], "interceptor-plan"), (["--apply"], "interceptor-attach"), (["--check"], "interceptor-check")])
def test_a_failed_interceptor_step_stops_up_where_it_is(up: Any, fresh: Any, write_input: Any, words: list[str], step: str) -> None:
    """演练不过就不挂；挂接不过就不核对；核对说密封路不完整（函数是旧代码、没配数据目标、网关包没列钥、目标不对），
    就不往下读数据，也不说做完了。挂接跟着数据目标走，第一次运行就做，所以第一次运行就停在这里。"""
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **SMOKE_USER)
    fresh.set_rules({"tool": "attach-interceptor.sh", "match": words, "exit": 1})
    code, out, _ = up()
    assert code == 1 and f"步 {step}" in out
    assert not fresh.ran("coa-wiring", "smoke-user-token", "--require-interceptor")
    # 接线和读数据的冒烟排在挂接之前，已经做过了：停下的只是挂接和它后面的
    assert fresh.ran("coa-wiring", "smoke-channel") and fresh.ran("coa-wiring", "smoke-ungranted")


def test_status_shows_the_step_that_was_not_done_as_skipped_and_a_later_run_does_it(up: Any, fresh: Any, work: pathlib.Path, release: Any, write_input: Any) -> None:
    """跳过的一步下次还会再看：给了测试账户之后重跑同一条命令，它就真的做，并记为通过。"""
    assert up()[0] == 0
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE)
    code, out, _ = up()
    assert code == 0 and _steps(work, release)["interceptor-smoke"]["status"] == "skipped"
    write_input(LPCOA_NAMESPACE_ID=fakes.NAMESPACE, **SMOKE_USER)
    code, out, err = up()
    assert code == 0, out + err
    assert _steps(work, release)["interceptor-smoke"]["status"] == "passed"
    assert len(fresh.ran("coa-wiring", "smoke-user-token", "--require-interceptor")) == 1
    assert "跳过、没有做的步骤" not in out

