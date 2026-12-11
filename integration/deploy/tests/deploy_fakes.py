"""``lpcoa-deploy`` 离线测试用的假环境。不访问 AWS，不碰真的主机。

假的东西有三样，都在测试的临时目录里：

- **假的账号**（``Account``）：内存里的参数库、两个栈的输出、调用者身份；命令通道把每条命令交给本机的
  ``/bin/sh`` 真跑一遍——发出去的作业脚本因此是真的被执行的，只是 ``PATH`` 最前面是一组假命令
  （``aws``、``curl``、``sudo``），主机上的路径都指到临时目录里。
- **假的发布检出**（``Release``）：一个真的 git 仓库，两个提交、两个标签，里面的下层工具
  （预检、``buildhost.py``、``cn_data_protection.py``、``host-update.sh``）都是假的：把自己被怎么调用记进
  一份流水，按规则文件决定退出码。
- **假的主机**：构建主机的"检出"是一棵事先备好的目录（主机脚本是假的，``lpcoa-deploy`` 是真的）；
  控制台主机的检出是从假的发布检出克隆出来的，停在上一个标签。
"""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import textwrap
from typing import Any

import preflight_fakes as fakes

DEPLOY_DIR = pathlib.Path(__file__).resolve().parents[1]
BUILD_INSTANCE = "i-0bbbbccccddddeeee"
CONSOLE_INSTANCE = fakes.HOST_INSTANCE
#: 假的发布检出里的三个版本：部署着的、中间隔着的一个（有清单）、要升到的。最后一个的末位是两位数：
#: 版本号按数字比，按文字比的地方在这里就红。
PREVIOUS_VERSION = "1.0.8"
BETWEEN_VERSION = "1.0.9"
TARGET_VERSION = "1.0.10"

FAKE_TOOL = r'''
import json, os, pathlib, sys
name, argv = sys.argv[1], sys.argv[2:]
home = pathlib.Path(os.environ["LPCOA_FAKE_DIR"])
seen = {key: os.environ.get(key) for key in ("AWS_PROFILE", "AWS_REGION", "SCL_EXPECT_COMMIT", "LPCOA_RELEASE_TAG", "SCL_PREFIX")}
if name == "coa-wiring":
    seen["COA_WIRING_OUTPUT_DIR"] = os.environ.get("COA_WIRING_OUTPUT_DIR")
    # 桩不连云，但“这条命令行接线工具收不收”是它真的解析器说了算：漏了必填的选项、带了它不收的选项，
    # 在这里就以退出码 2 拒绝——和真的下层工具一样。
    sys.path.insert(0, str(pathlib.Path((home / "real-deploy-dir").read_text(encoding="utf-8")).parent / "scripts"))
    from coa_wiring import cli as wiring_cli
    try:
        wiring_cli.build_parser().parse_args(argv)
    except SystemExit:
        print("fake coa-wiring refuses: the real coa-wiring would not take this command line", flush=True)
        sys.exit(2)
if name == "pnpm":
    seen["UV_DEFAULT_INDEX"] = os.environ.get("UV_DEFAULT_INDEX")
with open(home / "journal.jsonl", "a", encoding="utf-8") as journal:
    journal.write(json.dumps({"tool": name, "argv": argv, "cwd": os.getcwd(), "env": seen}) + "\n")
print("fake " + name + " " + " ".join(argv), flush=True)
if name == "lpcoa-preflight" and argv[:1] == ["snapshot"]:
    target = pathlib.Path(argv[argv.index("--output") + 1])
    if target.exists():
        sys.exit("fake snapshot: the output exists")
    # 一张真格式的空快照：比对那一步每次都读两张快照，不只在预检说不相同的时候
    target.write_text(json.dumps({"tool": "lpcoa-preflight", "format": 1, "taken_at": "t", "region": os.environ.get("AWS_REGION"), "new_environment": {}, "sections": {}, "errors": {}}), encoding="utf-8")
if name == "lpcoa-preflight" and argv[:1] and argv[0] in ("pre", "post", "validate") and "--env-file" in argv:
    # 桩不查账号，但"这一步要用的变量此刻都已经有了"是真的变量清单说了算：编排的顺序排错了，在这里就红。
    sys.path.insert(0, (home / "real-deploy-dir").read_text(encoding="utf-8"))
    from lpcoa_preflight import envfile
    values = envfile.load(pathlib.Path(argv[argv.index("--env-file") + 1]))
    if argv[0] == "validate":
        step = argv[argv.index("--step") + 1] if "--step" in argv else None
        phase = argv[argv.index("--phase") + 1] if "--phase" in argv else "post"
    else:
        phase, step = argv[0], argv[1]
    missing = envfile.missing_for(step, values, phase=phase) if step else []
    if envfile.unknown_names(values) or missing:
        print("fake preflight refuses: unknown " + ",".join(envfile.unknown_names(values)) + " missing " + ",".join(missing), flush=True)
        sys.exit(2)
def matches(rule):
    starts = rule.get("starts", [])
    return rule["tool"] == name and argv[: len(starts)] == starts and all(part in argv for part in rule.get("match", []))
rules = json.loads((home / "rules.json").read_text(encoding="utf-8")) if (home / "rules.json").exists() else []
code = 0
for rule in rules:
    if matches(rule):
        if rule.get("output"):
            print(rule["output"], flush=True)
        if rule.get("sleep"):
            import time
            time.sleep(rule["sleep"])
        code = rule.get("exit", 0)
        break
if code != 0:
    sys.exit(code)
# 做成了之后留下的东西（从零部署的测试用）：栈、文件。失败的调用什么都不留下。
effects = json.loads((home / "effects.json").read_text(encoding="utf-8")) if (home / "effects.json").exists() else []
for effect in effects:
    if not matches(effect):
        continue
    if effect.get("stacks"):
        path = home / "stacks.json"
        stacks = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        for stack, outputs in effect["stacks"].items():
            stacks[stack] = {"status": "CREATE_COMPLETE", "outputs": outputs}
        path.write_text(json.dumps(stacks), encoding="utf-8")
    for item in effect.get("files", []):
        if "after" in item and item["after"] not in argv:
            continue  # 这次调用没有要它写文件（只核对，不带 --output）
        target = pathlib.Path(argv[argv.index(item["after"]) + 1]) if "after" in item else pathlib.Path(os.getcwd()) / item["path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(item["text"], encoding="utf-8")
'''

FAKE_AWS = r'''
import hashlib, json, os, pathlib, shutil, subprocess, sys
argv = sys.argv[1:]
home = pathlib.Path(os.environ["LPCOA_FAKE_DIR"])
with open(home / "journal.jsonl", "a", encoding="utf-8") as journal:
    journal.write(json.dumps({"tool": "aws", "argv": argv, "cwd": os.getcwd(), "env": {}}) + "\n")
if argv[:2] == ["s3", "cp"] and argv[3].startswith("s3://"):
    pass  # 上传：流水里已经记了
elif argv[:2] == ["s3", "cp"] and "/bundles/" in argv[2]:
    # 控制台主机取代码包：制品桶里的那个对象，就是 send-bundle 从发布检出里打出来的——这里现打一个真的。
    # 主机上没有配置区域：不说区域，命令行工具在中国区拿不到对象（真实主机上是 HeadObject 的 400 Bad Request）。
    if "--region" not in argv and not (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")):
        sys.exit("fatal error: An error occurred (400) when calling the HeadObject operation: Bad Request")
    commit = argv[2].rsplit("/", 1)[1].split(".")[0]
    repo = (home / "release-repo").read_text(encoding="utf-8").strip()
    bundle = home / "sent-bundles" / (commit + ".bundle")
    if not bundle.exists():
        bundle.parent.mkdir(exist_ok=True)
        tags = subprocess.run(["git", "-C", repo, "tag", "--points-at", commit], capture_output=True, text=True, check=True).stdout.split()
        if not tags:
            sys.exit("fake aws: no bundle was sent for " + commit)
        subprocess.run(["git", "-C", repo, "bundle", "create", str(bundle), *("refs/tags/" + tag for tag in tags)], capture_output=True, check=True)
    if argv[2].endswith(".sha256"):
        pathlib.Path(argv[3]).write_text(hashlib.sha256(bundle.read_bytes()).hexdigest() + "  " + bundle.name + "\n", encoding="utf-8")
    else:
        shutil.copyfile(bundle, argv[3])
elif argv[:2] == ["s3", "cp"]:
    shutil.copyfile(home / "fetch-bundle.sh", argv[3])
elif argv[:2] == ["ssm", "get-parameters-by-path"]:
    path = argv[argv.index("--path") + 1].rstrip("/") + "/"
    stored = json.loads((home / "parameters.json").read_text(encoding="utf-8"))
    rows = [{"Name": name, **row} for name, row in sorted(stored.items()) if name.startswith(path) and "/" not in name[len(path):]]
    print(json.dumps({"Parameters": rows}))
else:
    sys.exit("fake aws: unexpected " + " ".join(argv))
'''

FAKE_CURL = r'''
import json, os, pathlib, shutil, sys
argv = sys.argv[1:]
home = pathlib.Path(os.environ["LPCOA_FAKE_DIR"])
with open(home / "journal.jsonl", "a", encoding="utf-8") as journal:
    journal.write(json.dumps({"tool": "curl", "argv": argv, "cwd": os.getcwd(), "env": {}}) + "\n")
target, url = pathlib.Path(argv[argv.index("-o") + 1]), argv[-1]
if url.endswith("/api/health") or "/api/health" in url:
    shutil.copyfile(home / "health.json", target)
elif url.endswith("/healthz"):
    target.write_text("ok\n", encoding="utf-8")
else:
    # 一个构建输入：内容由文件名定（清单里的校验值就是按它算的），测试可以放一份别的内容进来
    planted = home / "downloads" / target.name
    target.write_bytes(planted.read_bytes() if planted.exists() else ("fake " + target.name).encode("utf-8"))
'''


def _executable(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _python_wrapper(script: str, *arguments: str) -> str:
    quoted = " ".join(f'"{argument}"' for argument in arguments)
    return f'#!/bin/sh\nexec "{sys.executable}" "$LPCOA_FAKE_DIR/{script}" {quoted} "$@"\n'


PYTHON_STUB = """\
#!/usr/bin/env python3
import os, runpy, sys
sys.argv = [sys.argv[0], "{name}", *sys.argv[1:]]
runpy.run_path(os.path.join(os.environ["LPCOA_FAKE_DIR"], "fake_tool.py"), run_name="__main__")
"""


def _fake_tool(path: pathlib.Path, name: str) -> None:
    """一个假的下层工具。入口用 Python 解释器跑的（预检和 .py）是 Python 写的桩，其余是 sh 写的。"""
    if path.suffix == ".py" or name in ("lpcoa-preflight", "coa-wiring"):
        _executable(path, PYTHON_STUB.format(name=name))
    else:
        _executable(path, _python_wrapper("fake_tool.py", name))


def _git(directory: pathlib.Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(directory), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return result.stdout.strip()


#: 假的发布检出里的构建输入（相对路径照真的那份清单的形状：三个目录，轮子的名字里有一个加号）。
BUILD_INPUTS = ("spacy/model-1.0-py3-none-any.whl", "ontop-5.5.0/ontop-cli-5.5.0.zip", "torch/torch-2.0+cpu-cp312-linux_x86_64.whl")
ARTIFACT_BUCKET = f"lpcoa-v3-artifacts-{fakes.ACCOUNT}-{fakes.REGION}"  # 构建主机栈起的名字
IMAGE_ID = "ami-0123456789abcdef0"
CA_CERTIFICATE = "-----BEGIN CERTIFICATE-----\nZmFrZQ==\n-----END CERTIFICATE-----"
LLM_SECRET_NAME = "lpcoa-v3-llm-api-key"
ENGINE_ARTIFACT = "launchpad-policy-engine-0.1.0-aarch64.tar.gz"


def build_input_digest(relative: str) -> str:
    """假的 curl 下载下来的内容是 ``fake <文件名>``。"""
    import hashlib  # noqa: PLC0415

    return hashlib.sha256(("fake " + relative.rpartition("/")[2]).encode("utf-8")).hexdigest()


def conditions_file(version: str, items: list[dict[str, Any]]) -> str:
    return json.dumps({"version": version, "items": items}, ensure_ascii=False, indent=2) + "\n"


class Release:
    """假的发布检出：``previous`` 和 ``target`` 两个标签，检出停在 ``target``。"""

    def __init__(self, tmp: pathlib.Path, home: pathlib.Path, *, items: list[dict[str, Any]] | None = None) -> None:
        self.repo = tmp / "release"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "VERSION").write_text(PREVIOUS_VERSION + "\n", encoding="utf-8")
        _fake_tool(self.repo / "integration/deploy/lpcoa-preflight", "lpcoa-preflight")
        _fake_tool(self.repo / "integration/scripts/coa-wiring", "coa-wiring")
        _fake_tool(self.repo / "platform/buildhost/buildhost.py", "buildhost.py")
        _fake_tool(self.repo / "coa/scripts/cn_data_protection.py", "cn_data_protection.py")
        _fake_tool(self.repo / "launchpad/scripts/host-update.sh", "host-update.sh")
        # 控制台主机上挂网关拦截器的脚本：假的主机检出停在旧提交上（假的更新脚本不挪它），所以放在旧提交里
        _fake_tool(self.repo / "launchpad/scripts/attach-interceptor.sh", "attach-interceptor.sh")
        # 从零部署另外要的下层工具，和这个版本的构建输入清单
        _fake_tool(self.repo / "platform/addresses/addresses.py", "addresses.py")
        _fake_tool(self.repo / "platform/network/network.py", "network.py")
        _fake_tool(self.repo / "coa/scripts/cn_deploy_config.py", "cn_deploy_config.py")
        _fake_tool(self.repo / "coa/scripts/cn_service_runtime_policy.py", "cn_service_runtime_policy.py")
        _fake_tool(self.repo / "coa/scripts/cn_serve_runtime_policy.py", "cn_serve_runtime_policy.py")
        sums = self.repo / "platform/buildhost/host/build-inputs.sha256"
        sums.parent.mkdir(parents=True, exist_ok=True)
        sums.write_text("".join(f"{build_input_digest(relative)}  {relative}\n" for relative in BUILD_INPUTS), encoding="utf-8")
        (self.repo / "launchpad/backend").mkdir(parents=True)
        (self.repo / "launchpad/backend/pyproject.toml").write_text("# fake\n", encoding="utf-8")
        (self.repo / ".gitignore").write_text("launchpad/policy-engine/dist/\nlaunchpad/backend/.venv/\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "previous")
        self.previous_tag = f"v{PREVIOUS_VERSION}"
        _git(self.repo, "tag", self.previous_tag)
        self.previous_commit = _git(self.repo, "rev-parse", "HEAD")

        (self.repo / "VERSION").write_text(TARGET_VERSION + "\n", encoding="utf-8")
        upgrades = self.repo / "integration/deploy/upgrades"
        upgrades.mkdir(parents=True)
        (upgrades / f"{BETWEEN_VERSION}.json").write_text(conditions_file(BETWEEN_VERSION, []), encoding="utf-8")
        (upgrades / f"{TARGET_VERSION}.json").write_text(conditions_file(TARGET_VERSION, items or []), encoding="utf-8")
        # 新版的更新脚本与旧版不同：控制台主机上演练和更新用的必须是新的这一份。
        _executable(self.repo / "launchpad/scripts/host-update.sh", _python_wrapper("fake_tool.py", "host-update.sh") + "# new\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "target")
        self.tag = f"v{TARGET_VERSION}"
        _git(self.repo, "tag", self.tag)
        self.commit = _git(self.repo, "rev-parse", "HEAD")
        self.home = home


def next_tag(release: Release, version: str, *, change: dict[str, str] | None = None) -> tuple[str, str]:
    """在假的发布检出上再打一个更新的标签（修了工具或产品之后的那一个）。返回（旧标签，旧提交）；``release`` 指到新的。"""
    earlier = (release.tag, release.commit)
    (release.repo / "VERSION").write_text(version + "\n", encoding="utf-8")
    for relative, text in (change or {}).items():
        target = release.repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(release.repo, "add", "-A")
    _git(release.repo, "commit", "-q", "-m", f"release {version}")
    release.tag = f"v{version}"
    _git(release.repo, "tag", release.tag)
    release.commit = _git(release.repo, "rev-parse", "HEAD")
    return earlier


class Account:
    """假的账号和两台假的主机。"""

    def __init__(self, tmp: pathlib.Path, release: Release) -> None:
        self.home = release.home
        self.release = release
        self.parameters: dict[str, dict[str, str]] = {}
        self.calls: list[str] = []
        self.commands: list[dict[str, Any]] = []
        self.results: dict[str, dict[str, Any]] = {}
        #: 接下来这么多次 send_command 直接失败（命令通道本身出问题）。
        self.channel_failures = 0
        self.page_size = 10

        # ---- 假命令和假工具的公共部分 ----
        self.home.mkdir(exist_ok=True)
        (self.home / "fake_tool.py").write_text(FAKE_TOOL, encoding="utf-8")
        (self.home / "real-deploy-dir").write_text(str(DEPLOY_DIR), encoding="utf-8")
        (self.home / "fake_aws.py").write_text(FAKE_AWS, encoding="utf-8")
        (self.home / "fake_curl.py").write_text(FAKE_CURL, encoding="utf-8")
        self.bin = tmp / "hostbin"
        _executable(self.bin / "aws", _python_wrapper("fake_aws.py"))
        _executable(self.bin / "curl", _python_wrapper("fake_curl.py"))
        _executable(self.bin / "pnpm", _python_wrapper("fake_tool.py", "pnpm"))
        # sudo -u <用户> -H <命令…>：假的这一个只是把命令照跑
        _executable(self.bin / "sudo", '#!/bin/sh\nwhile [ $# -gt 0 ]; do case "$1" in -u) shift 2 ;; -H) shift ;; *) break ;; esac; done\nexec "$@"\n')
        self.set_health(status="ok", version=TARGET_VERSION, sha=release.commit)
        # 操作者机器上的假命令（从零部署在本机也要 aws、curl、uv、make 和交叉编译的工具链）
        self.localbin = tmp / "localbin"
        _executable(self.localbin / "aws", _python_wrapper("fake_aws.py"))
        _executable(self.localbin / "curl", _python_wrapper("fake_curl.py"))
        for tool in ("uv", "make", "rustup", "cargo", "aarch64-linux-gnu-gcc"):
            _executable(self.localbin / tool, _python_wrapper("fake_tool.py", tool))
        #: Secrets Manager 里的对象（名字 → ARN）和账号里的桶；测试按需要增删。
        self.secrets: dict[str, str] = {}
        self.buckets: set[str] = set()
        self.foreign_buckets: set[str] = set()
        # 栈自己写进参数库的明文参数。数据服务的那把钥是 COA 的 mcp 栈建的（服务身份里写了由谁加密时），挂接那几步读它。
        self.public_parameters: dict[str, dict[str, str]] = {
            "/coa3/mcp/service/launchpad/user-token-key-arn": {"Value": fakes.USER_TOKEN_KEY, "Type": "String"},
        }
        self.identities: dict[str, bool] = {}
        self.lambda_errors: dict[str, str] = {}
        self.log_groups_missing = False
        #: 账号里已有的 VPC 的网段，和这个区域的 VPC 配额。
        self.vpcs: list[str] = []
        #: 自己拥有 VPC 的栈：在网络栈自己拥有 VPC 的已有环境里，数据服务的网络栈、构建主机栈是这样
        self.own_vpc: set[str] = set()
        self.vpc_quota = 5
        #: 每个可用区的 NAT 网关配额；账户里已有的 NAT 网关所在的可用区（新建的 VPC 的那一个落在 a）
        self.nat_quota = 5
        self.nat_zones: list[str] = [f"{fakes.REGION}b", f"{fakes.REGION}a"]
        self.retention: dict[str, int] = {}
        #: describe_parameters 先回一页空的再回结果（真的接口带过滤条件时会这样）。
        self.empty_first_page = True

        # ---- 构建主机 ----
        self.build_root = tmp / "buildhost"
        self.source_root = self.build_root / "src"
        self.source_root.mkdir(parents=True)
        (self.build_root / "buildhost.env").write_text("LPCOA_ARTIFACT_BUCKET=fake-artifacts\nLPCOA_REGION=cn-northwest-1\n", encoding="utf-8")
        tree = self.home / "host-tree"
        for relative, name in (
            ("platform/buildhost/host/install-toolchain.sh", "install-toolchain.sh"),
            ("platform/buildhost/host/fetch-build-inputs.sh", "fetch-build-inputs.sh"),
            ("coa/scripts/cn-inregion-setup.sh", "cn-inregion-setup.sh"),
            ("coa/scripts/deploy.sh", "deploy.sh"),
            ("integration/deploy/lpcoa-preflight", "lpcoa-preflight"),
        ):
            _fake_tool(tree / relative, name)
        # 部署脚本组装上下文的那个库：假的这一份只往 CONTEXT 里加一项，够看出它被 source 过。
        (tree / "coa/scripts/lib").mkdir(parents=True)
        (tree / "coa/scripts/lib/cdk-context.sh").write_text('CONTEXT+=(--context "resource_prefix=$SCL_PREFIX")\n', encoding="utf-8")
        # 主机上的 lpcoa-deploy 是真的：host-env 这条路在测试里真跑。
        shutil.copyfile(DEPLOY_DIR / "lpcoa-deploy", tree / "integration/deploy/lpcoa-deploy")
        for package in ("lpcoa_deploy", "lpcoa_preflight"):
            os.symlink(DEPLOY_DIR / package, tree / "integration/deploy" / package)
        # 冻结名单按相对路径加载（<检出>/platform/guard/…），给这棵树一份。
        shutil.copytree(DEPLOY_DIR.parents[1] / "platform" / "guard", tree / "platform" / "guard", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        _executable(
            self.home / "fetch-bundle.sh",
            textwrap.dedent(
                f"""\
                #!/bin/bash
                set -euo pipefail
                "{sys.executable}" "$LPCOA_FAKE_DIR/fake_tool.py" fetch-bundle.sh "$@"
                target="{self.source_root}/$2"
                [ -d "$target" ] || cp -a "$LPCOA_FAKE_DIR/host-tree" "$target"
                """
            ),
        )

        # ---- 控制台主机：检出停在上一个标签，没有远端（首启时从代码包取的）；代码只从制品桶来 ----
        self.console_root = tmp / "console"
        subprocess.run(["git", "clone", "-q", str(release.repo), str(self.console_root / "launchpad-coa-cn")], check=True)
        _git(self.console_root / "launchpad-coa-cn", "checkout", "-q", "--detach", release.previous_commit)
        _git(self.console_root / "launchpad-coa-cn", "remote", "remove", "origin")
        (self.home / "release-repo").write_text(str(release.repo), encoding="utf-8")
        (self.console_root / "root").mkdir()

        # ---- 两个栈 ----
        values = fakes.good_values()
        self.stacks = {
            "lpcoa-v3-buildhost": {"InstanceId": BUILD_INSTANCE},
            values["LPCOA_LAUNCHPAD_STACK_NAME"]: {"InstanceId": CONSOLE_INSTANCE},
        }

    # ---- 测试用的把手 ----

    def layouts(self) -> dict[str, Any]:
        from lpcoa_deploy import upgrade  # noqa: PLC0415

        jobs = str(self.build_root / "jobs")
        return {
            "build_host": upgrade.BuildHostLayout(
                host_env=str(self.build_root / "buildhost.env"), fetch_bundle=str(self.build_root / "fetch-bundle.sh"),
                source_root=str(self.source_root), inputs_dir=str(self.build_root), python=sys.executable,
                job_root=jobs, login=False,
            ),
            "console_host": upgrade.ConsoleHostLayout(
                checkout=str(self.console_root / "launchpad-coa-cn" / "launchpad"), script_dir=str(self.console_root / "root"),
                job_root=str(self.console_root / "jobs"),
            ),
        }  # fmt: skip

    def seed_inputs(self, values: dict[str, str], *, coa_prefix: str = "coa3", env: str = "v3") -> None:
        for name, value in values.items():
            self.parameters[f"/{coa_prefix}/{env}/deploy/inputs/{name}"] = {"Value": value, "Type": "String"}
        self._flush()

    def inputs(self, *, coa_prefix: str = "coa3", env: str = "v3") -> dict[str, str]:
        prefix = f"/{coa_prefix}/{env}/deploy/inputs/"
        return {name[len(prefix) :]: row["Value"] for name, row in self.parameters.items() if name.startswith(prefix)}

    def record(self) -> dict[str, str] | None:
        row = self.parameters.get("/coa3/v3/deploy/record/release")
        return json.loads(row["Value"]) if row else None

    def set_effects(self, *effects: dict[str, Any]) -> None:
        (self.home / "effects.json").write_text(json.dumps(list(effects)), encoding="utf-8")

    def made_stacks(self) -> dict[str, dict[str, Any]]:
        """假的下层工具"建出来"的栈（``stacks.json``）。"""
        path = self.home / "stacks.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

    def drop_stack(self, name: str) -> None:
        stacks = self.made_stacks()
        del stacks[name]
        (self.home / "stacks.json").write_text(json.dumps(stacks), encoding="utf-8")

    def all_stacks(self) -> dict[str, dict[str, Any]]:
        merged = {name: {"status": "CREATE_COMPLETE", "outputs": outputs} for name, outputs in self.stacks.items()}
        merged.update(self.made_stacks())
        return merged

    def set_rules(self, *rules: dict[str, Any]) -> None:
        (self.home / "rules.json").write_text(json.dumps(list(rules)), encoding="utf-8")

    def set_health(self, *, status: str, version: str, sha: str) -> None:
        (self.home / "health.json").write_text(json.dumps({"status": status, "version": version, "build": {"sha": sha}}), encoding="utf-8")

    def journal(self) -> list[dict[str, Any]]:
        path = self.home / "journal.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def ran(self, tool: str, *parts: str) -> list[dict[str, Any]]:
        """流水里这个工具、参数里含有 ``parts`` 每一项的那些调用。"""
        return [row for row in self.journal() if row["tool"] == tool and all(part in row["argv"] for part in parts)]

    def _flush(self) -> None:
        (self.home / "parameters.json").write_text(json.dumps(self.parameters), encoding="utf-8")

    # ---- 客户端 ----

    def clients_for(self, *, profile: str | None, region: str) -> Any:
        return lambda service: _Client(self, service)


class FakeClientError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


class _Client:
    def __init__(self, account: Account, service: str) -> None:
        self._account = account
        self._service = service

    # sts
    def get_caller_identity(self) -> dict[str, str]:
        self._account.calls.append("sts:GetCallerIdentity")
        return {"Account": fakes.ACCOUNT, "Arn": f"arn:aws-cn:sts::{fakes.ACCOUNT}:assumed-role/Admin/operator-session"}

    # cloudformation
    def describe_stacks(self, *, StackName: str | None = None, NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append(f"cloudformation:DescribeStacks {StackName or '*'}")
        stacks = self._account.all_stacks()

        def row(name: str) -> dict[str, Any]:
            return {
                "StackName": name, "StackStatus": stacks[name]["status"],
                "Outputs": [{"OutputKey": k, "OutputValue": v} for k, v in stacks[name]["outputs"].items()],
            }  # fmt: skip

        if StackName is None:
            names = sorted(stacks)
            start = int(NextToken or 0)
            page: dict[str, Any] = {"Stacks": [row(name) for name in names[start : start + 5]]}
            if start + 5 < len(names):
                page["NextToken"] = str(start + 5)
            return page
        if StackName not in stacks:
            raise FakeClientError("ValidationError", f"Stack with id {StackName} does not exist")
        return {"Stacks": [row(StackName)]}

    def list_stack_resources(self, *, StackName: str, NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        """一个栈的资源，只有类型。``Account.own_vpc`` 里点了名的栈自己拥有一个 VPC（网络栈自己拥有 VPC 的已有环境）。"""
        self._account.calls.append(f"cloudformation:ListStackResources {StackName}")
        if StackName not in self._account.all_stacks():
            raise FakeClientError("ValidationError", f"Stack with id {StackName} does not exist")
        kinds = ["AWS::EC2::SecurityGroup", *(["AWS::EC2::VPC"] if StackName in self._account.own_vpc else [])]
        return {"StackResourceSummaries": [{"LogicalResourceId": f"R{i}", "ResourceType": kind} for i, kind in enumerate(kinds)]}

    # ssm：只有元数据的那一个，和两个不是密钥的参数（AWS 公开的镜像参数、入口的 CA 证书）
    def describe_parameters(self, *, ParameterFilters: list[dict[str, Any]], NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        (only,) = ParameterFilters
        assert len(only["Values"]) == 1
        name = only["Values"][0]
        self._account.calls.append(f"ssm:DescribeParameters {name}")
        if self._account.empty_first_page and NextToken is None:
            return {"Parameters": [], "NextToken": "more"}
        if (only["Key"], only["Option"]) == ("Path", "Recursive"):
            return {"Parameters": [{"Name": found, "Type": row["Type"]} for found, row in sorted(self._account.parameters.items()) if found.startswith(name + "/")]}
        assert (only["Key"], only["Option"]) == ("Name", "Equals")
        row = self._account.parameters.get(name)
        # 真的接口给 SecureString 带上加密它的密钥（KeyId）；值从不在这里
        return {"Parameters": [{"Name": name, "Type": row["Type"], **({"KeyId": row["KeyId"]} if "KeyId" in row else {})}] if row else []}

    def get_parameter(self, *, Name: str) -> dict[str, Any]:  # noqa: N803 - 没有 WithDecryption：给了就是测试失败
        self._account.calls.append(f"ssm:GetParameter {Name}")
        row = self._account.public_parameters.get(Name)
        if row is None:
            raise AssertionError(f"本工具不应当读这个参数的值：{Name}")
        return {"Parameter": {"Name": Name, **row}}

    # secretsmanager：只有元数据
    def describe_secret(self, *, SecretId: str) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append(f"secretsmanager:DescribeSecret {SecretId}")
        for name, arn in self._account.secrets.items():
            if SecretId in (name, arn):
                return {"Name": name, "ARN": arn}
        raise FakeClientError("ResourceNotFoundException", "Secrets Manager can't find the specified secret.")

    # s3：发布桶
    def head_bucket(self, *, Bucket: str, ExpectedBucketOwner: str) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append(f"s3:HeadBucket {Bucket}")
        if Bucket in self._account.foreign_buckets:
            raise FakeClientError("403", "Forbidden")
        if Bucket not in self._account.buckets:
            raise FakeClientError("404", "Not Found")
        return {}

    def create_bucket(self, *, Bucket: str, CreateBucketConfiguration: dict[str, str]) -> dict[str, Any]:  # noqa: N803
        assert CreateBucketConfiguration == {"LocationConstraint": fakes.REGION}
        self._account.calls.append(f"s3:CreateBucket {Bucket}")
        self._account.buckets.add(Bucket)
        return {}

    def put_public_access_block(self, *, Bucket: str, PublicAccessBlockConfiguration: dict[str, bool]) -> dict[str, Any]:  # noqa: N803
        assert all(PublicAccessBlockConfiguration.values()) and len(PublicAccessBlockConfiguration) == 4
        self._account.calls.append(f"s3:PutPublicAccessBlock {Bucket}")
        return {}

    # lambda：身份源的初始化函数（服务身份的三个动作）
    def invoke(self, *, FunctionName: str, Payload: bytes) -> dict[str, Any]:  # noqa: N803
        event = json.loads(Payload)
        action, name = event["action"], event["name"]
        self._account.calls.append(f"lambda:Invoke {FunctionName} {action} {name}")
        if action in self._account.lambda_errors:
            return {"FunctionError": "Unhandled", "Payload": json.dumps({"errorMessage": self._account.lambda_errors[action]}).encode()}
        identities = self._account.identities
        if action == "add-service-identity":
            created = name not in identities
            identities.setdefault(name, False)
            answer: dict[str, Any] = {"name": name, "created": created, "principal": fakes.PRINCIPAL, "credentialsSecretName": f"coa3-v3-idp/service/{name}"}
        elif action in ("disable-service-identity", "enable-service-identity"):
            identities[name] = action.startswith("enable")
            answer = {"name": name, "principal": fakes.PRINCIPAL, "enabled": identities[name], "control": "enabled" if identities[name] else "disabled"}
        else:
            raise AssertionError(f"unexpected action {action}")
        return {"Payload": json.dumps(answer).encode()}

    # ec2、service-quotas：VPC 的网段和配额
    def describe_vpcs(self, *, NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append("ec2:DescribeVpcs")
        return {"Vpcs": [{"CidrBlock": block} for block in self._account.vpcs]}

    def get_service_quota(self, *, ServiceCode: str, QuotaCode: str) -> dict[str, Any]:  # noqa: N803
        assert ServiceCode == "vpc" and QuotaCode in ("L-F678F1CE", "L-FE5A380F"), (ServiceCode, QuotaCode)
        self._account.calls.append(f"service-quotas:GetServiceQuota {QuotaCode}")
        return {"Quota": {"Value": float(self._account.vpc_quota if QuotaCode == "L-F678F1CE" else self._account.nat_quota)}}

    def describe_availability_zones(self) -> dict[str, Any]:
        self._account.calls.append("ec2:DescribeAvailabilityZones")
        return {"AvailabilityZones": [{"ZoneName": f"{fakes.REGION}{letter}", "State": "available", "ZoneType": "availability-zone"} for letter in "cab"]}

    def describe_nat_gateways(self, *, Filter: list[dict[str, Any]], NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        # 这个操作的过滤参数叫 Filter（不是 Filters）；只数占配额的三种状态
        assert Filter == [{"Name": "state", "Values": ["pending", "available", "deleting"]}], Filter
        self._account.calls.append("ec2:DescribeNatGateways")
        return {"NatGateways": [{"NatGatewayId": f"nat-{index:017x}", "SubnetId": f"subnet-{index:017x}", "State": "available"} for index, _ in enumerate(self._account.nat_zones)]}

    def describe_subnets(self, *, Filters: list[dict[str, Any]] | None = None, SubnetIds: list[str] | None = None, NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        if Filters is not None:
            assert Filters == [{"Name": "default-for-az", "Values": ["true"]}] and SubnetIds is None, Filters
            self._account.calls.append("ec2:DescribeSubnets default-for-az")
            return {"Subnets": []}
        self._account.calls.append("ec2:DescribeSubnets")
        zones = dict(enumerate(self._account.nat_zones))
        return {"Subnets": [{"SubnetId": subnet, "AvailabilityZone": zones[int(subnet.removeprefix("subnet-"), 16)]} for subnet in SubnetIds or []]}

    # logs
    def put_retention_policy(self, *, logGroupName: str, retentionInDays: int) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append(f"logs:PutRetentionPolicy {logGroupName} {retentionInDays}")
        if self._account.log_groups_missing:
            raise FakeClientError("ResourceNotFoundException", "The specified log group does not exist.")
        self._account.retention[logGroupName] = retentionInDays
        return {}

    def create_log_group(self, *, logGroupName: str) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append(f"logs:CreateLogGroup {logGroupName}")
        self._account.log_groups_missing = False
        return {}

    # ssm：参数
    def get_parameters_by_path(self, *, Path: str, Recursive: bool, WithDecryption: bool, NextToken: str | None = None) -> dict[str, Any]:  # noqa: N803
        assert Recursive is False and WithDecryption is False
        self._account.calls.append(f"ssm:GetParametersByPath {Path}")
        prefix = Path.rstrip("/") + "/"
        rows = [
            {"Name": name, "Value": row["Value"], "Type": row["Type"]}
            for name, row in sorted(self._account.parameters.items())
            if name.startswith(prefix) and "/" not in name[len(prefix) :]
        ]
        start = int(NextToken or 0)
        page = {"Parameters": rows[start : start + self._account.page_size]}
        if start + self._account.page_size < len(rows):
            page["NextToken"] = str(start + self._account.page_size)
        return page

    def put_parameter(self, *, Name: str, Value: str, Type: str, Overwrite: bool, Description: str) -> dict[str, Any]:  # noqa: N803
        assert Type == "String"
        if not Overwrite and Name in self._account.parameters:
            raise FakeClientError("ParameterAlreadyExists", "The parameter already exists.")
        if not Value:
            raise FakeClientError("ValidationException", "the value is empty")
        self._account.calls.append(f"ssm:PutParameter {Name}")
        self._account.parameters[Name] = {"Value": Value, "Type": Type}
        self._account._flush()  # noqa: SLF001
        return {}

    def delete_parameter(self, *, Name: str) -> dict[str, Any]:  # noqa: N803
        self._account.calls.append(f"ssm:DeleteParameter {Name}")
        if Name not in self._account.parameters:
            raise FakeClientError("ParameterNotFound", Name)
        del self._account.parameters[Name]
        self._account._flush()  # noqa: SLF001
        return {}

    # ssm：命令通道。命令文本交给本机的 /bin/sh（与主机上一样不是 bash），PATH 最前面是假命令。
    def send_command(self, *, InstanceIds: list[str], DocumentName: str, Comment: str, Parameters: dict[str, list[str]]) -> dict[str, Any]:  # noqa: N803
        assert DocumentName == "AWS-RunShellScript" and len(InstanceIds) == 1
        if self._account.channel_failures > 0:
            self._account.channel_failures -= 1
            raise FakeClientError("ThrottlingException", "Rate exceeded")
        environment = {
            "PATH": f"{self._account.bin}:{os.environ['PATH']}",
            "LPCOA_FAKE_DIR": str(self._account.home),
            "HOME": str(self._account.home),
        }
        result = subprocess.run(["/bin/sh", "-c", Parameters["commands"][0]], capture_output=True, text=True, env=environment, check=False)
        command_id = f"cmd-{len(self._account.commands) + 1}"
        self._account.commands.append({"id": command_id, "instance": InstanceIds[0], "comment": Comment})
        self._account.results[command_id] = {
            "Status": "Success" if result.returncode == 0 else "Failed", "ResponseCode": result.returncode,
            "StandardOutputContent": result.stdout[:24000], "StandardErrorContent": result.stderr[:8000],
        }  # fmt: skip
        return {"Command": {"CommandId": command_id}}

    def get_command_invocation(self, *, CommandId: str, InstanceId: str) -> dict[str, Any]:  # noqa: N803
        return self._account.results[CommandId]
