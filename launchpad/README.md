# AgentCore Launchpad 中国区版

一个把 **Agent 创建 → 部署 → 对话 → 工具授权 → 观察 → 评测** 串成一条流程的控制台。基于 [AWS Samples 的 AgentCore Launchpad](https://github.com/aws-samples/sample-agentcore-launchpad) 扩展，使用 React、FastAPI、AWS CDK 和 Amazon Bedrock AgentCore 构建。

本仓库的部署入口在 **AWS 中国（宁夏）`cn-northwest-1`** 完成验证，部署脚本目前只接受该区域。中国区的 Harness、Registry、Knowledge Base、Memory 与 Cedar 策略均为自建实现，与 Global 托管服务的部署说明不通用。

本目录是整合仓库里的 Launchpad 部分（`launchpad/`），与 COA（`coa/`）一起发布：一个不可变标签钉住两个产品的版本。仓库不附带任何数据库或凭据，新部署的台账是空的。

同一个账号和区域里可能还有一套资源名不带环境后缀的部署。所以这里的每个部署、更新、清理入口都要求显式给出环境名，没有默认环境：环境名为空或 `default` 一律拒绝（[scripts/env_guard.py](scripts/env_guard.py)）。

## 目录

- [文档导航](#文档导航)
- [功能概览](#功能概览)
- [架构](#架构)
- [部署独立平台](#部署独立平台)
- [首次部署验收](#首次部署验收)
- [更新、恢复与清理](#更新恢复与清理)
- [常见问题](#常见问题)
- [版本、验证范围与边界](#版本验证范围与边界)
- [仓库结构](#仓库结构)
- [来源与许可证](#来源与许可证)

## 文档导航

| 目标 | 从这里开始 |
| --- | --- |
| 首次部署一套独立平台 | 本文 [部署独立平台](#部署独立平台)；完整契约见 [中国区分发指南](docs/cn/distribution.md) |
| 运维已部署的环境 | [部署与更新契约](docs/cn/interfaces/deploy.md)。升级走更新流程，不重跑首次安装 |
| 获取固定版本 | 整合仓库的发布标签（一个标签同时钉住 Launchpad 与 COA）。策略引擎产物按下文在操作机上构建 |
| 参与开发 | [环境搭建与本地运行](docs/setup.md)、[测试约定](docs/cn/interfaces/testing.md) |

## 功能概览

| 能力 | 内容 | 边界 |
| --- | --- | --- |
| Agent 创建与部署 | 自建 Harness、平台生成的 Strands Agent、BYOC 代码包或容器，统一部署到 AgentCore Runtime；控制台流式对话或 API 调用 | — |
| MCP、工具与 Skills | 注册、审核、挂载工具和技能；通过 Gateway 接入 Lambda、REST API 或外部 MCP 服务 | 企业系统的网络、凭据与接口需另行配置 |
| Cedar 工具授权 | 策略编辑、校验、发布、模拟、审计；一次工具调用判两步，控制台里叫“阶段 A”（这个 Agent 能不能调这个工具）和“阶段 BT”（它代表的那个人能不能），支持前缀、实体比较与布尔条件 | 策略引擎需显式附加到 Gateway |
| 知识库 | 文档上传、同步、检索与 Agent 问答 | 底座为 S3 + OpenSearch，不是 Global 托管 Knowledge Bases |
| 跨会话记忆 | S3 保存会话状态，异步抽取事实、偏好、摘要并写入 OpenSearch；运行时按 Agent + 用户召回 | 共享环境中控制台的记录可见性不等于私人记忆空间 |
| 观察与评测 | Trace、工具调用与策略审计；数据集、评估、建议生成与复评 | 依赖模型与系统 worker 就绪；代码评估器默认关闭；优化不保证提升评分 |
| 用户与环境 | 用户审批、角色与资源授权；跨账号环境 | 跨账号需在目标账号配置信任角色 |

## 架构

实线为主要调用或数据流，虚线为部署、绑定或遥测。Gateway 拦截器与策略引擎必须显式附加；图中的授权链不是基础 Gateway 的默认状态。

```mermaid
flowchart TB
    Operator[部署者：固定版本 / 配置 / AWS 凭据]
    Infra[CloudFormation + CDK + SSM]
    User[浏览器 / API 客户端]
    NLB[公网 NLB：TCP 8443]
    Host[EC2：nginx + React + FastAPI]
    Ledger[本地 SQLite 控制台账本]
    Build[S3 产物 + ECR + CodeBuild]
    Runtime[AgentCore Runtime：业务 Agent]
    Gateway[AgentCore Gateway]
    Interceptor[请求 / 响应拦截器 Lambda]
    Cedar[自建 Cedar：阶段 A Agent / 阶段 BT 主体]
    Tools[Lambda / REST / MCP 业务工具]
    S3[S3：知识文档 / 会话 / 事件]
    Queue[SQS 抽取队列 + DLQ]
    Extractor[Memory / KB 抽取 Lambda]
    OS[本环境独立 OpenSearch]
    Model[外部模型与嵌入端点]
    Eval[评估系统 worker]
    Trace[CloudWatch / Transaction Search]

    Operator --> Infra
    Infra -.创建与配置.-> Host
    User --> NLB --> Host
    Host --> Ledger
    Host -.构建部署.-> Build
    Build -.部署.-> Runtime
    Host --> Runtime
    Runtime --> Model
    Runtime --> Gateway
    Gateway --> Tools
    Gateway -.附加的授权检查.-> Interceptor
    Interceptor --> Cedar
    Cedar -.允许或拒绝.-> Interceptor
    Host -.策略管理 / 审计.-> Cedar
    Host --> S3
    Runtime --> S3
    Runtime --> Queue --> Extractor
    Host -.知识同步任务.-> Queue
    Extractor --> Model
    Extractor --> OS
    Host --> OS
    Runtime --> OS
    Host --> Eval
    Eval --> Model
    Runtime -.遥测.-> Trace
    Host --> Trace
```

<details>
<summary>上图未显示时（例如网络访问不到 GitHub 的图表渲染服务），点此查看静态图</summary>

![中国区实际架构（静态图）](docs/images/architecture-cn.png)

</details>

几点说明：

- 工具请求由拦截器判定；响应钩子参与结果与时序审计。
- Cedar 策略、业务 Runtime 与控制台是三个独立组件：升级控制台不会自动更新已部署的 Agent。
- Trace 的 `aws/spans` 来源属于顶栏所选环境的账号与区域。管理员诊断可能看到历史记录或同账号其他部署的记录；成员只看到可访问 Agent 的来源。验收时按本次 Runtime、完整 session 与时间范围核对。
- 模型调用需要有效的供应商凭据。

### 部署范围

| 范围 | 独立部署默认创建的内容 |
| --- | --- |
| 主机与入口 | 安全组、EC2、主机 EIP、NLB、TLS、前后端与 systemd 服务。主机栈不建网络：VPC、公有子网、拦截器的两个私有子网和 S3 前缀列表按 ID 传入（`parameters.VpcId`、`PublicSubnetId`、`PrivateSubnetIds`、`S3PrefixListId`），VPC 是本环境自己的那一个（`platform/network`）或操作者已有的。NLB 的 EIP 不在此列：它由地址栈（`platform/addresses`）最先分配，经 `console_address` 传入 |
| 构建与运行底座 | S3 产物桶、ECR、CodeBuild、IAM 角色；业务 Agent 的 Runtime 在创建 Agent 时部署 |
| 数据与记忆 | 独立 OpenSearch 域、FGAC 与索引、管理角色与发现参数、抽取 Lambda、SQS 与 DLQ |
| 策略与基础示例 | 两类策略分片及相关 KMS、网络、审计组件；不带任何目标的基础 Gateway。策略附加需另行配置 |
| 系统能力 | bootstrap 安装评估 worker；安装失败会降级并记录原因，需核对实际就绪状态 |
| 账号级或外部依赖（不创建） | CDKToolkit、AgentCore Identity、账号级可观测设施、部署者提供的 release 桶、SSM 密钥、模型服务。不会创建新的 AWS 账号 |

## 部署独立平台

### 1. 准备条件

| 项目 | 要求 |
| --- | --- |
| AWS 账号 | 中国区账号与 `cn-northwest-1` 的部署凭据；具备 CloudFormation/CDK、EC2、IAM、SSM、S3、ECR、CodeBuild、Lambda、OpenSearch、AgentCore 等权限 |
| 配额 | 本脚本不建 VPC、IGW、EIP（VPC 在它之前建好或由操作者给出，两个 EIP 来自地址栈），另需 EC2、OpenSearch、AgentCore 容量。预检查只读配置点名的三个子网，需要 `ec2:DescribeSubnets` 与 `ec2:DescribeAddresses` 权限 |
| 操作机 | Git、AWS CLI、uv。本地构建策略引擎还需要 Rust 与 ARM64 交叉编译器 `gcc-aarch64-linux-gnu`；也可直接使用 Release 产物。EC2 上的 Python、Node 等由模板安装 |
| 模型凭据 | 一个 OpenAI 兼容的模型网关（LiteLLM）的地址和 API key，网关上有要用的对话模型和嵌入模型。平台不内置任何模型：部署完成后由管理员在「配置中心 → 模型」登记网关并选定各模型角色，在此之前模型列表为空 |
| SSM 参数 | 在目标区域预先保存一份 SecureString：管理员密码。参数名必须是不含 `/` 的扁平名称；配置文件只写参数名，不写秘密值。模型网关的 key 不在部署配置里：登记提供方时在控制台填写，或预先存为 `launchpad-<提供方>-<环境名>-api-key` |
| Release 桶 | 目标账号与区域内一个开启 Block Public Access 的私有 S3 桶，部署者向其上传模板；主机不需要该桶权限 |
| 代码 | 只有操作机要能读仓库。主机不连代码仓库：操作机把发布标签打成代码包（git bundle），连同校验值放进环境的制品桶 `bundles/<提交号>.bundle`（`platform/buildhost/buildhost.py send-bundle`），主机首次启动和以后每次更新都从桶里取 |

部署会产生实际费用。冷启动包含 OpenSearch 创建、构建与依赖下载，通常超过十分钟。

### 2. 获取固定版本并构建引擎

以下命令在操作机执行，使用固定发布标签。操作机的检出必须就是配置里 `GitCommit` 那个提交；`deploy_cn.py` 会核对，检出里有改动、暂存或未跟踪的文件也会拒绝。

```bash
git clone --branch <发布标签> --single-branch \
  https://github.com/dawei008/Launchpad-CN-with-Context.git
cd Launchpad-CN-with-Context/launchpad
git rev-parse HEAD
cd backend
uv sync --frozen
cd ..
make policy-engine-artifact
```

产物与相邻的 `.sha256` 文件位于 `policy-engine/dist/`（已被 git 忽略，不算未跟踪文件）；不要使用来源不明的二进制。`GitCommit` 填发布标签的 40 位完整提交号（`git rev-parse '<发布标签>^{commit}'`），制品桶里的代码包就是按它命名的。部署用的检出只用来部署，不在里面跑测试。

### 3. 配置目标环境

将 [部署配置样例](config/deploy-cn.example.json) 复制到仓库之外再编辑：

```bash
mkdir -p "$HOME/launchpad-deploy/run"
cp config/deploy-cn.example.json "$HOME/launchpad-deploy/deploy-cn.json"
```

编辑后的结构如下。所有 `YOUR_...` 占位符都必须替换，原样使用会被拒绝；下面的 `v3` 只是示例。

```json
{
  "account_id": "YOUR_12_DIGIT_ACCOUNT_ID",
  "region": "cn-northwest-1",
  "profile": "cn-northwest-1",
  "stack_name": "launchpad-cn-ec2-v3",
  "environment": "v3",
  "console_entry": "public_nlb",
  "console_address": {
    "allocation_id": "YOUR_CONSOLE_EIP_ALLOCATION_ID",
    "ip_address": "YOUR_CONSOLE_IP_ADDRESS"
  },
  "host_address": {
    "allocation_id": "YOUR_HOST_EIP_ALLOCATION_ID",
    "ip_address": "YOUR_HOST_IP_ADDRESS"
  },
  "release_bucket": "YOUR_PRIVATE_RELEASE_BUCKET",
  "engine_artifact": "/YOUR_ABSOLUTE_CHECKOUT/policy-engine/dist/launchpad-policy-engine-0.3.0-aarch64.tar.gz",
  "parameters": {
    "CodeBucket": "YOUR_ARTIFACT_BUCKET",
    "GitCommit": "YOUR_RELEASE_COMMIT_ID",
    "AllowedCidr": "YOUR_PUBLIC_IP/32",
    "ConsolePasswordParameter": "YOUR_ADMIN_PASSWORD_PARAMETER",
    "ConsoleTlsSecretName": "YOUR_COA_PREFIX-YOUR_COA_ENV-entry/launchpad-tls",
    "UnifiedSignInSecretName": "YOUR_COA_PREFIX-YOUR_COA_ENV-idp/login/launchpad-web",
    "EntryCaCertificateParameter": "/YOUR_COA_SSM_PREFIX/YOUR_COA_ENV/entry/ca-certificate",
    "IdentityDirectoryFunctionName": "YOUR_COA_PREFIX-YOUR_COA_ENV-idp-directory",
    "CoaEntryOrigin": "https://YOUR_COA_ENTRY_ADDRESS:8443",
    "IdentityProviderCidr": "YOUR_COA_NAT_PUBLIC_IP/32",
    "InstanceType": "m7g.xlarge",
    "ConsolePort": "8443",
    "TlsMode": "selfsigned"
  }
}
```

| 字段 | 说明 |
| --- | --- |
| `environment` / `stack_name` | 环境名必填，1–3 位小写字母或数字；`kb` 为保留字，空和 `default` 是保留的名字，都会被拒绝。主机栈名必须以 `-<环境名>` 结尾，不能是不带后缀的栈名。每个环境使用独立的 state 文件 |
| `profile` / `account_id` | AWS CLI profile 必须落到目标账号，脚本会核对 STS 身份 |
| `console_address` | `public_nlb` 时必填：控制台弹性 IP 的分配 ID 与地址，取自地址栈（`platform/addresses`）的输出 `ConsoleAllocationId`、`ConsoleIpAddress`。NLB 栈自己不分配地址；脚本在任何写操作之前只读核对该地址存在、两项相符且未被别的资源占用。`direct` 时不得填写 |
| `host_address` | 必填：主机自己的弹性 IP 的分配 ID 与地址，取自地址栈的输出 `HostAllocationId`、`HostIpAddress`。主机栈自己不分配地址；数据服务（COA）的入口在主机建出来之前就按这个地址放行 |
| `CodeBucket` / `GitCommit` | 放代码包的制品桶，和要发布的提交号。两项都没有默认值。主机取 `s3://<CodeBucket>/bundles/<GitCommit>.bundle`，只检出其中的 `launchpad/`；`plan` 会先核对这个对象和它的校验值都在桶里 |
| `engine_artifact` | ARM64 引擎产物路径，建议使用绝对路径；相对路径按配置文件所在目录解析。保留相邻的校验文件 |
| `console_entry` / `AllowedCidr` | `public_nlb` 时 NLB 的控制台监听向所有 IPv4 开放；`AllowedCidr` 只约束主机直连入口。`direct` 可跳过 NLB |
| 搜索域 | 不是配置项：每个环境有自己的 OpenSearch 域（`launchpad-memory-domain-<环境名>`），配置里写 `MemoryDomainMode` 会被拒绝 |
| `ConsoleTlsSecretName` / `UnifiedSignInSecretName` / `EntryCaCertificateParameter` / `IdentityDirectoryFunctionName` | 统一登录用的四个名字，都必填，取自身份栈，写名字不写 ARN：入口 CA 签发的控制台证书（`<前缀>-<环境>-entry/launchpad-tls`）、登录客户端的凭据（`<前缀>-<环境>-idp/login/launchpad-web`）、入口的 CA 证书（`/<SSM 前缀>/<环境>/entry/ca-certificate`）、身份栈的只读函数（`<前缀>-<环境>-idp-directory`） |
| `CoaEntryOrigin` / `IdentityProviderCidr` | 数据服务入口的地址，写成 `https://<入口地址>:<端口>`，不带路径，不能是控制台自己的地址；身份源出网的地址（它所在网络的 NAT 网关），写成具体的 IPv4 `/32` |
| 登录与密码 | 所有人在统一的身份源登录，控制台没有本地密码，也没有密码策略：配置里写 `AuthPasswordPolicy` 或 `AuthPasswordMinLength` 会被拒绝。内置管理员的密码取自你指定的 SSM 参数 |
| TLS 与端口 | 当前分发使用自签名 HTTPS，端口范围 1024–65535，默认 8443；NLB 模式不能使用 8080 |

### 4. Plan、Apply 与访问

```bash
cd backend
uv run python ../scripts/deploy_cn.py plan \
  --config "$HOME/launchpad-deploy/deploy-cn.json" \
  --state "$HOME/launchpad-deploy/run/deployment.json"
uv run python ../scripts/deploy_cn.py apply \
  --config "$HOME/launchpad-deploy/deploy-cn.json" \
  --state "$HOME/launchpad-deploy/run/deployment.json"
uv run python ../scripts/deploy_cn.py status \
  --config "$HOME/launchpad-deploy/deploy-cn.json" \
  --state "$HOME/launchpad-deploy/run/deployment.json"
cd ..
```

| 子命令 | 作用 |
| --- | --- |
| `plan` | 读取 AWS 元数据并检查容量，不创建资源 |
| `apply` | 再次检查容量，创建资源，等待 bootstrap，安装策略引擎，执行就绪验证 |
| `status` | 读取 state 与当前资源状态 |

请完整保留 `run` 目录：其中的命令记录、资源归属与验证证据都用于中断恢复。

访问 state 中的 `outputs.ConsoleUrl`。`outputs.DirectConsoleUrl` 是受 `AllowedCidr` 限制的主机直连地址；NLB 模式下对外入口始终是 `ConsoleUrl`。不要使用首次启动时的临时地址。内置管理员的账户名为 `local-admin`，密码即 `ConsolePasswordParameter` 所指参数的值。浏览器与 API 客户端需要信任自签名证书；正式域名与受信任证书属于后续运维配置。

## 首次部署验收

能登录控制台不等于全部能力就绪。至少核对以下五项：

1. state 中 `platform_ready`、`policy-install.json` 与 `deployment-verification.json` 均成功；CloudFormation 与 SSM 没有失败步骤。
2. `/api/health` 的 `build.sha` 对应后端版本，`build.dist_sha` 对应前端构建来源。前端源码未变化时更新器会复用旧 dist，此时按内容等价核对，而不只比较 SHA。
3. 顶栏所选环境的 OpenSearch endpoint、Memory 与 KB、模型与系统 worker 都属于本次部署。创建一个 Agent，得到一次真实模型回答，再验证知识检索与记忆的抽取和召回。
4. 用一条包含 `||` 的混合表达式完成策略的校验、发布、模拟与审计。先配置阶段 A 的 Agent 允许规则，再配置阶段 BT 的用户规则；预期结果是管理员与匹配工具允许、普通成员与无关工具拒绝。不要用全员允许的 BT 规则掩盖负例，`log_only` 放行也不算最终放行。
5. 实际工具调用结果与审计记录一致；模拟器不会真正调用工具。比较 Agent 版本时使用新会话，旧 Runtime 会话可能仍绑定旧版本。

## 更新、恢复与清理

### 更新已部署环境

先阅读 [更新流程](docs/cn/interfaces/deploy.md#81-code-only-path--scriptshost-updatesh)。确认没有进行中的 Agent 对话、部署与评测任务，以及 Memory 消费状态，再安排更新窗口，并保留目标版本、旧版本与回滚资料。

更新使用 `scripts/host-update.sh`，主要参数为 `--root`、`--branch`、`--dry-run`、`--verify`、`--with-cdk`。从目标版本读取脚本并复制到检出目录之外再执行，避免脚本在运行途中被自身的 fast-forward 改写。

| 改动类型 | 做法 |
| --- | --- |
| 应用代码 | 脚本更新代码、依赖、必要的 dist、bootstrap 与服务。它不备份台账，迁移过的台账也退不回去（[deploy.md §12.3](docs/cn/interfaces/deploy.md)） |
| CDK 或其 Lambda 资产 | 追加 `--with-cdk`，确认结果中没有 `cdk: pending`。EC2 与 NLB 的 CloudFormation 模板不在该标志的范围内 |
| 策略 Rust 引擎 | 发布版本的引擎版本号比主机上的新时，更新脚本在动代码之前停下；构建并校验产物（`make policy-engine-artifact`），传到制品桶，再给更新脚本加 `--engine-artifact <s3 地址或主机上的文件> --engine-sha256 <校验值>`：引擎先装好，拦截器才重新发布。首次安装仍是 [安装脚本](scripts/install_policy_host.sh) |
| Agent 模板、内嵌工具或知识配置 | 按变化重新部署相应 Agent，用新会话验证 |

更新后核对代码版本、实际进程配置、CDK 资产、前端构建与 Agent Runtime 版本。不要在有数据的主机上重跑 `bootstrap-host.sh`，也不要把新安装的 state 指向已有的环境。

### 中断与失败恢复

保留原始 config、state 与命令记录。终端中断后，用同一配置、同一版本、同一 state 重复执行 `apply` 即可恢复。脚本拒绝配置变更、ref 移动与不属于本 state 的既有栈。遇到 `CREATE_FAILED` 先查看 CloudFormation 事件并修复原因；脚本不会自动删除重建，配额不足时也不会删除其他资源腾出空间。

合法修复导致主机更换时，恢复流程会重新绑定 SSM 命令与同网络内本环境的 NLB 目标。跨 VPC、端口、入口模式或版本的变化需要显式处理。

### 备份与清理

平台不备份任何东西，台账（SQLite）也不例外：它只有数据卷上的一份，丢了或坏了的办法是用代码重新部署。确实要保留的，自行另存：SQLite 一致性备份、`config/launchpad.yaml`、`/etc/launchpad/env`、部署 state、S3 文档与产物、OpenSearch 数据。配置文件可能含有秘密，应加密并限制访问。

清理会删除数据。先完成备份并核对资源归属，按 [分发清理边界](docs/cn/distribution.md#updating-and-cleanup) 与 [NLB 删除顺序](docs/cn/interfaces/deploy.md#93-delete-and-the-teardown-order) 执行：

1. 在控制台或 API 中删除业务 Agent 等资源。
2. 先删除本环境的 NLB 栈：`scripts/delete_console_nlb.py --env <环境名> --stack-name launchpad-cn-console-nlb-<环境名>`，默认只演练，加 `--yes` 才删除。NLB 用的弹性 IP 属于地址栈，不随 NLB 栈删除，也不要手工释放。
3. 在带有目标环境配置的机器上执行 `scripts/teardown.py --env <环境名> --dry-run`：`--env` 必填，并且必须与进程的 `LAUNCHPAD_ENV_NAME` 一致，否则不枚举也不删除。包含主机时同时设置 `LAUNCHPAD_EC2_STACK_NAME`（必须以 `-<环境名>` 结尾）。逐项核对后再加 `--yes`。
4. 搜索域只有本环境自己的那一个（`launchpad-memory-domain-<环境名>`），排在最后删除。不带环境后缀的栈名一律拒删。不要因名称相似而删除其他环境的资源。
5. 检查保留的 KMS key、日志、外部 release 桶；控制台的 EIP 由地址栈持有，不是残留。账号级的 Transaction Search 等设施不属于环境 teardown。

## 常见问题

| 现象 | 优先核对 |
| --- | --- |
| 主机首启停在取代码包 | 制品桶里没有这个提交的代码包或校验值（`send-bundle` 没做，或做的是另一个提交）；实例的控制台输出里有 `could not copy s3://…` |
| `plan` 失败 | 账号与 profile、固定 ref 与本地 HEAD 是否一致、产物路径与校验和、SSM 参数、私有桶、环境名冲突、有效配额与读取权限 |
| NLB 地址打不开 | 使用 state 中的最终 URL 与端口；核对 NLB target health、主机服务、安全组、证书 SAN；不要沿用 bootstrap 期间的临时 IP |
| 能登录但某项功能不可用 | bootstrap 的降级原因、模型权限、系统 worker、OpenSearch 与 FGAC |
| 工具模拟或调用被拒绝 | Gateway 附加的引擎与模式、阶段 A 与阶段 BT 的判定、`active` 与 `log_only`、精确工具名；先排除缺少允许基线导致的默认拒绝 |
| 策略发布失败 | 具体的编译或 Gateway schema 错误与失败审计；确认原有 `active` 版本仍然有效 |
| 记忆抽取未立即完成 | 具体 actor 与 job、模型错误、队列重投与 DLQ。异步任务未完成不等于隔离失败 |
| 更新后看起来仍是旧版本 | `/api/health` 的 build、浏览器 bundle、实际进程、`cdk: pending`、Agent Runtime 版本与会话版本 |

更多诊断见 [故障排查](docs/troubleshooting.md) 与 [中国区接口契约](docs/cn/interfaces/)。

## 版本、验证范围与边界

| 项目 | 说明 |
| --- | --- |
| 代码来源 | [aws-samples/sample-agentcore-launchpad](https://github.com/aws-samples/sample-agentcore-launchpad) 的中国区硬分叉，不跟进上游 |
| 版本号 | 与 COA 共用一个版本号；发布以整合仓库的不可变标签为准 |
| 验收 | 每次发布后的回归用仓库根 `integration/acceptance/` 的验收工具 |
| 自动化验证 | `make verify`：后端、基础设施、前端、Rust 引擎与静态检查。它不连 AWS |

默认模板是单 EC2、单 OpenSearch 数据节点、自签名 TLS 的部署形态，面向实验与演示，不是具备高可用、容量规划、灾备与企业身份集成的生产方案。独立环境不等于独立 AWS 账号，账号级可观测设施与外部模型仍是共享边界。云资源与模型调用会产生费用；生成式模型的延迟与质量不由部署脚本保证。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| [backend/](backend/) | FastAPI、部署与调用链、SQLite 账本、权限与自建服务 |
| [frontend/](frontend/) | React 控制台 |
| [infra/](infra/) | CDK 与 EC2、NLB 的 CloudFormation 模板 |
| [policy-engine/](policy-engine/) | Rust Cedar 引擎与 ARM64 产物构建 |
| [scripts/](scripts/) | 部署、更新、bootstrap、验证与 teardown |
| [config/](config/) | 可提交的配置样例；生成的配置与秘密不应提交 |
| [docs/](docs/) | 架构、接口与运维说明 |

开发者先阅读 [环境搭建与本地运行](docs/setup.md)。`make verify` 是代码改动的完整静态与隔离测试门禁，真实 AWS 端到端操作另行执行。[架构](docs/architecture.md)、[API](docs/api.md) 与 [跨账号环境](docs/cross-account-workspaces.md) 可供查阅；其中涉及 Global 的表述，以本文的中国区路径与 `docs/cn/interfaces/` 为准。

## 来源与许可证

最初来源：[aws-samples/sample-agentcore-launchpad](https://github.com/aws-samples/sample-agentcore-launchpad)。这里是它的中国区硬分叉，已不跟进上游；是非官方的衍生版本，与上游样例的发布方没有关联、不代表它们，定位是测试、开发环境的参考实现。上游样例的许可是 MIT No Attribution（原文留在 [`LICENSE`](LICENSE)），这里对它的修改和新增按仓库根目录的 Apache-2.0；第三方组件遵循各自的许可证。
