# 环境搭建 / Setup

English: [setup.md](setup.md)

## 前置条件

- 一个 `cn-northwest-1` 区域的 AWS 账号——AgentCore Runtime、Gateway、Identity
  和 Observability 在该区域已正式可用，无需开启预览
- 一个 OpenAI 兼容的**模型网关**（LiteLLM）的地址和 API key，网关上有要用的对话模型和
  嵌入模型。平台不内置任何模型：部署后由管理员在“系统管理 → 模型提供方”登记网关并选定
  各模型角色，在此之前模型列表为空——见 [architecture.md](architecture.md)
- `cn-northwest-1` 账号内具备管理员级别权限的凭证（`aws sts get-caller-identity` 可用）
- `uv` ≥ 0.8、Node.js ≥ 20（`npm`）、AWS CDK CLI v2，版本以 `infra/ec2/cdk-cli.sh` 里锁定的
  `LAUNCHPAD_CDK_CLI_VERSION` 为准（`npm i -g aws-cdk@<该版本>`，不要装不带版本号的）；只有
  计划使用 BYOC 的 Dockerfile 路径时才需要 Docker（支持 ARM64）
- 账号/区域里已经有 CDK 引导栈（`CDKToolkit`）。它是全账号共用的，新建或升级它是一次
  单独的、有记录的操作，不属于部署步骤：部署过程中不要运行 `cdk bootstrap`，主机也只读核对它

## 引导(Bootstrap)

```bash
# 1. 安装依赖
cd backend  && uv sync && cd ..
cd frontend && npm install && cd ..
cd infra    && uv sync && cd ..

# 2. 部署共享基础设施 + AgentCore 单例,写出 config/launchpad.yaml
make bootstrap          # = cd backend && uv run python ../scripts/bootstrap.py
```

该引导是**幂等**的：CDK 栈（`launchpad-base-<env>` 和记忆的几个栈）仅在缺失时部署，网关和
默认记忆库（`launchpad_memory`）只创建**一次**，后续每次运行都复用。再次运行只会打印
`reused`，不会产生重复资源。

bootstrap 还负责安装 Harness 转 Runtime 时使用的 CLI。它会把固定版本
`@aws/agentcore@0.21.1` 安装到
`data/agentcore-cli/node_modules/.bin/agentcore`,不需要全局 npm 安装;安装后会校验
版本,后续运行直接复用。转换过程不会使用 `PATH` 中的 `agentcore`;如果这份托管安装
被删除或不可用,重新运行 `make bootstrap`。该版本同时支持不带 Skill 的 Harness
导出,以及生成代码调用
`get_or_create_agent(session_id, user_id, _skill_plugins)` 的 Skill 导出。

创建内容:

| 资源 | 名称 |
|---|---|
| S3 产物桶 | `launchpad-artifacts-<acct>-<region>-<env>` |
| ECR 仓库 | `launchpad-agents-<env>` |
| CodeBuild(ARM64) | `launchpad-agent-builder-<env>` |
| IAM 执行角色 | `launchpad-agent-execution-role-<region>-<env>` |
| 资产目录 | 没有云上资源：记录存在控制台的台账里（`docs/cn/interfaces/registry-backend.md`） |
| 记忆(自建;中国区没有 AgentCore Memory) | `launchpad-memory-<env>` 栈和工作区的默认记忆库 `launchpad_memory`(短期事件 + 语义、用户偏好、会话摘要这三种长期策略)——见 `docs/cn/interfaces/memory-backend.md` |
| AgentCore Gateway | `launchpad-gw-<env>` |
| 托管 AgentCore CLI | `data/agentcore-cli/` (`@aws/agentcore@0.21.1`) |

bootstrap 写出 `config/launchpad.yaml`（**已 gitignore**，当作本机的配置；仓库中提交的是
脱敏的 `config/launchpad.example.yaml`）。

## 本地运行

```bash
./start.py          # 后台开发模式
./start.py --prod   # 构建并运行本地生产预览
./stop.sh
```

需要绑定当前终端的前台开发栈时,使用 `make dev`。

本文档中提到的每一个配置项，都既可以写成 `config/launchpad.yaml` 里的 key，也可以
写成同名大写加 `LAUNCHPAD_` 前缀的进程环境变量（`database_url` →
`LAUNCHPAD_DATABASE_URL`）。优先级为：默认值 < `config/launchpad.yaml` < 环境变量 <
init kwargs，因此环境变量总是压过 bootstrap 生成的那份文件。有三个 key 决定后端本身
如何启动：

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `database_url` | `sqlite:///<repo>/data/launchpad.db` | 台账的 SQLAlchemy URL。默认是 `data/` 下的单个 SQLite 文件。在这个构建里，台账是控制台自己所知内容的唯一一份：账户、Agent 记录、注册中心记录、模型注册表和策略。台账没有备份，丢了就重新部署控制台（[deploy.md §12](cn/interfaces/deploy.md#12-host-state--data-volume-termination-protection-no-backup)）。改这个值即可迁移文件位置。 |
| `cors_origins` | `["http://localhost:5173", "http://127.0.0.1:5173"]` | 允许调用 `/api` 的浏览器 origin。默认值覆盖开发态前端的两种 loopback 写法；当控制台由别的主机或端口提供时，需要把自己的 origin 加进来。`./start.py --prod` 让控制台与 API 同源，无需新增条目。 |
| `agentcore_read_timeout_s` | `1000` | AgentCore 数据面客户端的 boto 读超时（`backend/app/services/agentcore/client.py:30`）。AgentCore 同步调用**最长可运行 15 分钟**，因此该值必须高于这条服务侧上限——botocore 默认的 60 秒会在缓冲式 agent 返回最终响应之前就放弃。 |

### 控制台登录

所有人在统一的身份源（OpenID Connect）登录控制台。内置管理员用本地密码登录。没有配置这个
密码时，登录是关闭的。

**未认证的控制台只响应 loopback 调用方。** `./start.py --prod` 会把两个服务都绑定到
`0.0.0.0`,因此对外可达的部署必须配置密码;未配置时,来自任何非 loopback 地址的
`/api` 请求都会被拒绝(`auth.open_console_refused`),并且 `./start.py` 会在启动前
检查失败而不是继续拉起服务。`/api/health` 与登录端点保持可达,以便被挡在外面的
运维仍能看到登录门禁。

```bash
export LAUNCHPAD_AUTH_USERNAME=local-admin   # 内置管理员的名字(也是默认值)
export LAUNCHPAD_AUTH_PASSWORD='replace-with-a-strong-password'
./start.py
```

只有这两项设置时，能登录的只有内置管理员。要让其他人登录，需要配置身份源：
`LAUNCHPAD_OIDC_ISSUER`、`LAUNCHPAD_OIDC_CLIENT_ID`（默认 `launchpad-web`）、
`LAUNCHPAD_OIDC_CLIENT_SECRET`、`LAUNCHPAD_OIDC_CA_BUNDLE`，并把 `LAUNCHPAD_PUBLIC_BASE_URL`
设成控制台的 `https://` 地址。用 `scripts/deploy_cn.py` 建的主机，这些值由部署写好。契约见
[cn/interfaces/users-and-ownership.md](cn/interfaces/users-and-ownership.md) §9。

会话使用 8 小时 HttpOnly Cookie。生产模式(`run_mode: prod`,`./start.py --prod`
会设置)下自动带上 `Secure` 并发送 HSTS 响应头;`LAUNCHPAD_AUTH_COOKIE_SECURE=true`
可在开发模式下强制开启。**两者都要求全链路 HTTPS** —— `Secure` Cookie 不会经明文
HTTP 回传,所以若 TLS 在某处终止后再以 HTTP 转发,登录会静默失败。

上述值也可写入 `config/launchpad.yaml` 的 `auth_username`、`auth_password`、
`auth_cookie_secure`,遵循常规配置优先级;密码建议放在进程环境变量中。修改凭证并
重启后端会使已有会话失效。

### 角色:成员能做什么

有两个角色：管理员和成员。**刚批准的成员是业务用户**：可以和 Agent 对话，持有自己的
`/v1` 访问凭证，并同意以本人身份调用的工具（`identity.grant`，唯一默认打开的权限）。
构建、评估和管理资源的权限，由管理员在“用户”页按人授予：`agents.deploy`、`agents.delete`、
`eval.run`、`identity.manage`、`memory.manage`、`policy.manage`。用户管理和环境管理仅限管理员。
权威清单是 `backend/app/core/route_policy.py` 里的表；未登记的路由会被拒绝而不是放行。

成员能看到什么，取决于环境的 `resource_visibility`：`shared`（默认），或 `isolated`
（成员只看到自己的和管理员的资源）。两种模式下成员的对话都只有本人和管理员能读；修改或
删除一个资源，只有它的创建人和管理员可以
（[cn/interfaces/users-and-ownership.md](cn/interfaces/users-and-ownership.md)）。

### 系统托管预置

创建页的**系统预置**面板列出平台自有的预置。每个预置都是一个模板，作为裸 `zip_runtime` Runtime 运行；
随构建发布的只有评估 worker（`eval-worker`，运行评估引擎），由引导的 `evaluation` 阶段安装。除此之外，
引导、启动和任何页面读取都不会安装预置：由**管理员**在每个 Workspace 中通过面板的“安装”按钮（或
`POST /api/system-agents/<key>/install`）显式安装，这是一次走标准管道的计费部署。Workspace 必须处于
`ready`（引导完成，具备 `artifacts_bucket` 与 `execution_role_arn`，且启用按 Agent 的执行角色），并且
`agent_default` 模型角色必须已指定模型（设置 → 模型提供方 → 模型角色）。

预置没有可配置的内容：没有自己的模型（它运行上次安装或修复时 `agent_default` 角色的模型），没有可设置的
提示词、工具或记忆，控制台里也没有编辑页。卡片提供三个操作。**安装**创建 Runtime 及其专用执行
角色（绝不使用共享角色）。**修复**就地重新发布预置，只在有原因时出现，按钮的提示会说明原因：上次部署
失败、预置发布之后模型目录有变化（“修复快照”）、Agent 默认模型已变更，或本构建带来比已安装版本更新的
版本。**卸载**排入拆除任务——预置显示“卸载中”，并在 Runtime 与角色删除完成前保留身份；拆除失败会显示
原因并提供“重试卸载”，期间安装与修复会被拒绝。在 Agent 列表中预置带“系统”标签，既不提供编辑也不提供
删除；后端也会无视权限拒绝对它的重新发布、转换与删除。若已有普通 Agent 占用保留名称，安装会被拒绝——
请先删除或重命名该 Agent；预置绝不接管它。

**自动修复。** 已安装的预置会在模型目录变化（在设置 → 模型提供方中新增或删除提供方、
模型）或新构建带来更新的模板版本时落后。主机会自行修复**所有** Workspace 中已安装、运行中且落后的预置
——启动后 60 秒以及最后一次目录变更后 180 秒（连续多次编辑只巡检一次），每次只部署一个——期间卡片
显示「自动修复中」。以下为 `config/launchpad.yaml` 的键（或带 `LAUNCHPAD_` 前缀的环境变量，后者优先）：

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `system_presets_auto_repair` | `true` | 设为 false 关闭自动巡检（启动与目录变更两个触发点）；卡片上的「修复快照」仍可用。 |
| `system_presets_auto_repair_start_delay_s` | `60` | 启动后多少秒进行首次巡检（0–3600）。 |
| `system_presets_auto_repair_debounce_s` | `180` | 最后一次影响目录的注册表写入后静默多少秒再巡检（0–3600）。 |

### 生成评估方案

评估中心的第二项（Agent 详情页上也有按钮）是一个四步向导：选一个 Agent，写下它应该做好什么、绝不能做什么（可选，
强烈建议填写；还可以选几条你自己和这个 Agent 的对话作参考）→ 模型起草测试场景和评估器建议，平台整理成一份可以修改
的计划 → 确认 → 一次建出数据集和评估器。使用它需要 `eval.run` 权限；建出资产之前，一份方案只有创建人和管理员能
看到。生成用的是 **Agent 默认**模型角色（模型 → 模型角色），不需要另外配置，也不安装任何预设。生成的每个场景都要
人确认，期望回答可以留空。创建只登记数据集、评估器，以及（仅在 `eval_code_evaluators_enabled` 打开时）每个代码
评估器对应的一个带独立角色的 Lambda；不部署、不运行、不写数据集的云端副本、不启用在线评估、不调用模型，“已创建”
不等于通过。重试会继续同一批资源；清理只删除本次操作自己建的东西（数据集保留——不需要的话到“评估数据”里删）。
自有资源命名为 `launchpad-evalfn-<op>`（Lambda、其角色、`/aws/lambda/launchpad-evalfn-<op>`）；
`scripts/teardown.py` 会删除带本环境标签的函数、角色与日志组。

### 应急开关

| 变量 | 效果 |
|---|---|
| `LAUNCHPAD_ALLOW_OPEN_CONSOLE=true` | 在可达网络接口上提供未认证的控制台。仅可用于可信网络。 |
| `LAUNCHPAD_AUTH_COOKIE_SECURE=false` | 当控制台前面实际未终止 TLS 时,去掉 `Secure`。 |

没有任何开关可以关闭角色授权:能关掉授权的开关本身就是漏洞。要修正误分类的路由,
请直接改 `route_policy.py`。

### 按 Agent 的执行角色

每个已部署的 agent 都获得一个由其 spec 派生的独立 IAM 执行角色,而不是所有 agent 共用
那一个共享执行角色。目的在于隔离:在共享角色下,任何 agent 都能挂载
其他任意 agent 的文件系统、读取所有 agent 的 skill 包,并改写
gateway 路由。

角色命名为 `launchpad-agent-{name}-{agent-id 前缀}-<env>`,并打上 `launchpad:agent-id` 标签。
它们在 `provision` 阶段创建,在重新发布时对齐(被去掉的能力会让策略收缩),并随 agent
一起删除。

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `per_agent_execution_roles` | `true` | 设为 false 可回退到共享角色。有 agent 用记忆的环境不要这样设：用着共享角色的 agent 没有收到它自己的记忆上，并且从 1.0.12 起它的长期记忆不再写入（见下）。 |
| `agent_role_count_warn_threshold` | `800` | 达到该数量后开始告警。 |

**IAM 默认配额是每账号 1000 个角色**,本特性按 agent 线性消耗。demo 规模下不成问题,
但真撞上配额时,表现会是一次莫名其妙的部署失败。

**运行时用着共享角色的 agent 照常运行，记忆除外。** 从 1.0.12 起，把一个 agent 收到它自己的
记忆上的是它自己的角色，抽取函数也只处理 agent 自己的、登记过的角色发来的消息。所以开了记忆、
运行时还用着共享角色的 agent 没有被收窄（共享角色够得到整个记忆存储，写得了记忆索引），它的
长期记忆也不再写入；对话不失败。在控制台主机上 `sudo scripts/agent-memory.sh narrow` 会把这样的
agent 列出来，有一个就不报通过。下一次**重新发布**会给它建自己的角色，并把运行时
换过去。不要手写 `UpdateAgentRuntime`：它会重置未传的字段，从而静默清掉文件系统挂载、
protocol 配置或环境变量。用下面的命令列出运行时用着共享角色的 agent：

```bash
cd backend && uv run python scripts/migrate_agent_roles.py
```

重新发布会重新校验 spec,所以请**先**把 agent 的依赖写成固定版本:未固定版本的依赖
会被拒(见下)。

> **为什么有共享角色、而且它带着宽泛的授权。** 它支撑在它上面运行的 agent
> （`per_agent_execution_roles: false`，或运行时写着共享角色的 agent）；收窄它会抽掉这些
> agent 的授权。它的信任策略里没有 `aws:SourceArn` 条件。另外注意 per-agent 角色提供什么、
> 不提供什么：记忆是单一的共享库，按 actor id 分区。从 1.0.12 起，一个 agent 自己的角色在
> 存储桶里只够得到它自己的那一份，在记忆索引上什么都写不了；在这个共用的索引上，一次检索能
> 知道别的 agent 的记录的多少，靠的是索引引擎的文档级限制，不是 IAM
> （`docs/cn/interfaces/memory-backend.md` 的“What stays possible”）。账号的 1000 个角色配额按
> 每个 agent 一个的速度消耗。

**部署成功并不能证明策略正确。** 这些策略是按 spec 收窄的,而过紧的语句会在**调用**时
失败,而不是部署时。重新发布之后,请调用这个 agent 并检查 CloudTrail 是否出现
`AccessDenied`。

### 依赖与镜像供应链

**依赖必须固定版本。** `spec.requirements` 的每一项都必须指向唯一且不可变的产物——
写成 `name==version`。直接引用(`name @ <网址>`——wheel 的网址,即使带哈希;VCS 引用,即使写到
完整 commit)会被拒:平台只从自己的包索引安装。范围写法会在校验阶段被拒,错误信息里会给出
要求的形式。平台自带的依赖清单刻意保留范围;可复现性来自下面的 lockfile,而不是把
它们手工 pin 死。

已部署的 agent,存下来的依赖里有范围或直接引用的,照常运行;它下一次部署会被拒,错误信息里
逐条给出要求的形式:把 agent 的依赖改成 `name==version` 再发布。记录里没有 commit 的 git
skill 记录需要从注册表**重新导入**,因为拿到 commit SHA 必须发起一次拉取。

**每次 zip 构建都会锁定。** package 阶段用 `uv pip compile --generate-hashes` 针对
部署目标(aarch64、Python 3.13)解析依赖,再以 `--require-hashes` 安装,因此被替换或
重新上传过的发行包会让构建失败而不是被打包进去。lock 文件以 `requirements.lock` 随
部署 zip 一起下发。**因此后端在部署时需要 PATH 上有 `uv` CLI 且能访问包索引**;解析
失败就是部署失败——不会退回到未校验的安装路径。

**容器镜像会被扫描,并按 digest 部署。** ECR 在推送时扫描,package 阶段在镜像存在
达到或超过 `image_scan_block_severities` 的漏洞时拒绝继续:

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `image_scan_enabled` | `true` | 设为 false 可跳过该闸门(任务日志会写明镜像未被扫描)。 |
| `image_scan_block_severities` | `["CRITICAL"]` | 会阻断部署的严重级别。 |
| `image_scan_timeout_s` | `300` | 等待扫描的时长;超时会被记录,不会当作"干净"。 |

部署引用的是不可变的镜像 digest,而不是 `{agent}-v{version}` 标签,并且 digest 会记录
在该次部署上。镜像标签刻意保持**可变**:打包发生在版本号递增之前,因此重新发布会把
同一个标签推送两次,不可变标签策略会让第二次推送失败。

> **scan-on-push 由基础栈设置。** 仓库没有开推送时扫描的地方，闸门会报告无法读取扫描
> 结果；`make bootstrap` 部署的栈会把它打开。

> **默认阈值第一天就会拦住部署。** 基础镜像里可能带着 CRITICAL 级别的漏洞，出在未修补的
> OS 包上（例如 Debian 基础镜像里的 `glibc`、`perl`），而不是本项目安装的东西。在
> `["CRITICAL"]` 默认值下，这样的镜像会让容器部署一直被拦到基础镜像发布修复为止。拦截消息会点名 CVE 与包名,便于判断责任方。请在三者之间明确取舍:换用
> 更新的基础镜像重建、把 `image_scan_block_severities` 放宽为 `[]`(仅报告:每次部署都
> 记录 finding,但不拦截)、或接受被拦截。

未实现:SBOM 生成、构建 provenance/attestation、镜像签名、受信镜像源强制,以及 skill
**内容**审查。固定版本让来源不可变,并不等于可信。

### 提示词优化

在一次评估运行上生成优化建议时，provider（`backend/app/optimization/providers`）依据这次
运行中得分最差与最好的会话，改写 agent 的系统提示词与工具描述。控制台列出模型注册表里
已启用的对话模型作为反思模型，和其他模型调用一样经模型网关调用。

| 配置项 | 默认值 | 作用 |
|---|---|---|
| `prompt_opt_default_model_id` | 空 | 模型角色 `prompt_opt`。它的模型排在清单最前，请求未指定模型时用它。留空时这个角色跟随 `agent_default` 角色。管理员在「配置中心 → 模型」的“模型角色”页签里选。 |
| `prompt_opt_max_sessions` | `30`（3–100） | provider 从被固定的那次运行里读取多少个会话（最差优先，另加一组得分最好的对照）。读得少更便宜更快，读得多则给反思更多可归纳的证据。 |
| `prompt_opt_max_tokens` | `8192`（512–16000） | 反思调用的输出预算。含提示词与若干工具描述的双组件反思可能超过 4096；响应被截断时 provider 会自行把该值翻倍一次。 |
| `prompt_opt_read_timeout_s` | `900` | 反思调用的读超时。该调用是流式的，因此它约束的是两个数据块之间的间隔而不是总时长。60 秒的超时在这里远远不够：大模型读 30 个会话会超过它。 |

### 账户与用户管理

一个人第一次在身份源登录时，控制台建一个 **`pending`（待审批）** 的账户。管理员批准之前，这个人用不了
控制台。**90 天有效期从批准时开始计算**。批准对话框里显示这个数，管理员可以改
（默认值由 `LAUNCHPAD_AUTH_ACCOUNT_VALID_DAYS` 设置）。在身份源还没有账户的人，到身份源自己的页面上申请。
这个页面开放时，登录页上有通往它的链接。上面配置的内置 admin 不入库，因此永远不会被锁在控制台之外。

管理员会看到**用户**页（`/v2/users`）。页面列出账户、等待批准的账户，以及在身份源等待审批的申请。对每个
账户，管理员可以批准或拒绝、延长有效期、禁用或启用、修改角色、授予权限和环境、删除。刚批准的成员可以和
Agent 对话。构建、评估和管理资源需要管理员授予的权限。到期与禁用在每次请求时校验，账户会**立即**失去控制台访问权限，
无需等待会话 Cookie 过期。

## 生产部署

主机由 `scripts/deploy_cn.py` 按 `infra/ec2/launchpad-cn-ec2.yaml` 创建——步骤见
[docs/cn/distribution.md](cn/distribution.md)，确切的参数与验证命令见
[docs/cn/interfaces/deploy.md](cn/interfaces/deploy.md)。每次部署都要给出环境名（配置里的
`environment`，栈上的 `EnvName`）：没有默认环境；资源名不带
后缀的名字会被拒绝。其 systemd/nginx 拓扑为：

```text
浏览器 → 实例上的 nginx :8443（自签名 TLS）
             ├─ /api/、/v1/ → 127.0.0.1:8000   （后端，SSE 需要 proxy_buffering off）
             └─ /、/assets/ → frontend/dist
```

没有 CloudFront，没有公开的 ALB。TLS 始终开启（`TlsMode=selfsigned`），所以
`LAUNCHPAD_AUTH_COOKIE_SECURE` 为 `true`。模型经模型网关访问，部署后在控制台登记；
主机模板没有模型密钥参数，启动过程也不写入任何模型密钥。

**固定的公网入口（`console_entry: public_nlb`）。** `scripts/deploy_cn.py` 按
`infra/ec2/launchpad-console-nlb.yaml` 另建一个栈 `launchpad-cn-console-nlb-<环境名>`：
在主机前放一台 Network Load Balancer，在控制台端口做 TCP 透传（主机的自签名 TLS 不变），
**对任意来源 IP 开放**——控制台登录是唯一的门，因此内置管理员的密码要用生成的密钥。
弹性 IP 不由这个栈创建：它来自地址栈（配置里的 `console_address`），NLB 栈删了它还在。
删除 NLB 栈用
`scripts/delete_console_nlb.py --env <环境名> --stack-name launchpad-cn-console-nlb-<环境名>`
（不带 `--yes` 只演练）。细节见
[docs/cn/interfaces/deploy.md §9](cn/interfaces/deploy.md#9-console-nlb-fixed-public-ip)。

**更新已有主机。** 以 root 运行更新脚本，用检出之外的一份副本（deploy.md §8.1）。目标
总是显式给出——发布标签或完整提交号；前进和回退是同一条命令：

```bash
sudo cp /home/ubuntu/launchpad/scripts/host-update.sh /root/host-update.sh
sudo /root/host-update.sh --root /home/ubuntu/launchpad --ref <标签|提交号> \
  --bundle s3://<制品桶>/bundles/<提交号>.bundle                               # 加 --dry-run 先预览
curl -sk https://localhost:8443/api/auth/status                              # 预期 auth_required: true
```

它会安装锁定的依赖、在前端源码有变化时重建控制台、重跑 bootstrap 各阶段并
重启服务。主机的 `/etc/launchpad/env` 里没有环境名时它拒绝运行。

新增的台账表(如 `users`)会在后端启动时自动创建,无需迁移步骤。

## 资源清理

```bash
cd backend
uv run python ../scripts/delete_console_nlb.py --env <环境名> --stack-name launchpad-cn-console-nlb-<环境名>   # 演练；加 --yes 才删除
uv run python ../scripts/teardown.py --env <环境名> --dry-run   # 列出将被移除的内容
uv run python ../scripts/teardown.py --env <环境名> --yes       # 删除
```

`--env` 必填，且必须等于 `LAUNCHPAD_ENV_NAME`，见 [teardown.zh-CN.md](teardown.zh-CN.md)。

删除是尽力而为、依赖方优先的;S3 桶自动清空,ECR 仓库随栈强制删除。更完整的
清理指南(演示资源 vs 共享基础设施)见 [teardown.zh-CN.md](teardown.zh-CN.md)。
