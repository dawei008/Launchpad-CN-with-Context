# 架构

Launchpad 是一个控制台加一个后端。它给 `cn-northwest-1` 的 Amazon Bedrock AgentCore 配上
创建、部署、调用、观测这一套流程，并把 AgentCore 在中国区没有提供的几项服务自己托管起来。
这一页是全图：每一节点出代码在哪，并指向 `docs/cn/interfaces/` 下写细节的那份契约。

English: [architecture.md](architecture.md)

## 什么东西跑在哪

```
 浏览器
    │ https :8443
    ▼
 EC2 主机 ───────────────────────────────────────────────────────────────┐
 │ nginx          控制台文件 · /api、/v1 → 后端 · 数据页面 → COA          │
 │ 后端           FastAPI，127.0.0.1:8000，单进程                         │
 │                部署任务 · 调用链 · 评估 · 策略中枢                     │
 │ 策略引擎       Cedar 服务，由网关拦截器调用                            │
 │ 数据卷         SQLite 台账（data/launchpad.db）、媒体文件              │
 └───────────────┬────────────────────────────────────────────────────────┘
                 │ boto3（SigV4）
                 ▼
 AWS cn-northwest-1
   AgentCore      Runtime · Gateway · Identity · Code Interpreter · Browser
   本构建自己的   S3 制品桶 · ECR · CodeBuild · 每个 Agent 的 IAM 角色 ·
   栈             OpenSearch 域 · SQS 加抽取 Lambda · 拦截器 Lambda
   遥测           CloudWatch Logs（aws/spans 和各运行时的日志组）

 账号里 AgentCore 之外的三样
   模型网关       管理员登记的 OpenAI 兼容端点
   身份源         Keycloak（OpenID Connect），和数据服务共用
   数据服务 COA   语义层，数据页面和查数 Agent 调用它
```

只有后端和 AWS 说话。每一个 boto3 客户端都在 `app/services/aws_clients.py` 里构造，按请求
点名的环境取凭据；别处构造客户端，守卫测试会红。ARN 和主机名按环境所在的分区拼出来，不写
`arn:aws:` 这样的字面量。

资源以 AWS 为准。台账里只有标识、归属和推导出来的进度；运行时的状态、版本和链路都从 AWS
读回来。

## 哪些是 AgentCore 的，哪些是本构建自己托管的

| 能力 | 跑在哪 |
|---|---|
| 运行时 | AgentCore。每个 Agent 都是一个 Runtime，创建时带 `platformVersion="V2"`。 |
| 网关 | AgentCore。每个环境一个网关，入站只接受 AWS IAM（SigV4）。 |
| 身份 | AgentCore。外部凭证和模型密钥都是它的凭据提供方。 |
| Code Interpreter、Browser | AgentCore。 |
| 遥测 | CloudWatch Logs，用 Logs Insights 读。 |
| Harness | 本构建。Harness Agent 是用平台模板渲染出来的一个 Runtime。 |
| 记忆 | 本构建：S3 上的会话快照、一个 OpenSearch 索引、一个抽取 Lambda。 |
| 知识库 | 本构建：S3 上的文档，每个知识库一个 OpenSearch 索引。 |
| 资产目录 | 本构建：记录在台账里，技能包在 S3 上。 |
| 策略 | 本构建：主机上的 Cedar 引擎，加网关上的拦截器 Lambda。 |
| 评估 | 本构建：一个以 Runtime 形式运行的评估 worker。 |
| 模型 | 账号里没有。每一次模型调用都发往登记的模型网关。 |

记忆、资产目录、知识库和策略各有一个 Protocol 模块
（`services/{memory,registry,knowledge,policy}_backend.py`），带一个 `set_backend()` 插槽。
没有登记后端时，路由回 `503 feature.unavailable`。`Settings.features` 列出一个部署开放哪些
模块，`GET /api/capabilities` 把它给出去，控制台按它搭导航。

## 模型

没有内置模型。管理员在「配置中心 → 模型」登记模型网关：一个 OpenAI 兼容端点（LiteLLM）、
它提供的模型、它的 API 密钥。提供方只有 `openai_compatible` 一种。

模型目录是台账里的数据（`model_providers`、`models`、`model_catalog_changes`）。
`services/model_registry.py` 把它发布成一份不可变的快照，所有读的地方都走 `schemas/agent.py`
的函数视图（`allowed_model_ids()`、`model_capabilities()` 等）。刚部署的环境，目录是空的。这时
需要模型的请求被拒绝，代码是 `model.none_registered`、`model.default_unset` 或
`embedding.none_registered`，不会被指到一个不存在的模型上。

密钥不进 IAM，不进台账，也不经 API 返回。提供方的密钥放在 SSM SecureString 里，同时登记为
AgentCore Identity 的 API key 提供方，名字是 `launchpad-<provider>-<env>`。运行时用自己的
workload token 换出密钥（`GetResourceApiKey`），只放在内存里。没有哪个角色带调用模型的动作。

平台自己的每一类工作用一个模型角色（`services/model_roles.py`）：`agent_default`、`judge`、
`failure_detection`、`actor`、`prompt_opt`、`memory_extract` 和 `embedding`。还有第八个角色
`judge_fallback`：评审模型的输出额度用尽时，评估换用它把这一条再评一次；不设就不重评。每个角色用哪个模型由管理员选。
没有人选过的对话类角色跟随 `agent_default`，`judge_fallback` 不跟随。

契约：[model-registry.md](cn/interfaces/model-registry.md)、
[model-credential.md](cn/interfaces/model-credential.md)。

## 创建 Agent

### 三种方式，一条流水线

`AgentSpec.method` 有三个取值。三种方式都汇到 `backend/app/deployer/pipeline.py` 里同一串
有序的阶段：

```
generate → package → provision → deploy → register
```

| 方式 | 部署的是什么 | 模块 |
|---|---|---|
| `harness` | 平台的 Harness：声明式的 Agent，带原生工具、技能、记忆和知识库。有两种 Agent 循环，创建时由 `harness_template` 定下：`launchpad`（Strands）和 `deepseek`。 | `deployer/harness_local.py`、`deployer/harness_dsh.py` |
| `zip_runtime` | 平台的 Strands 模板，走 HTTP 或 A2A。 | `deployer/zip_runtime.py` |
| `byoc` | 成员自己写的代码：一个 Python zip、一个 Dockerfile 上下文，或者账号 ECR 里已有的镜像。 | `deployer/byoc.py` |

一种方式用 `register_method()` 给每个阶段登记一个函数，并在一份 `MethodCapabilities` 里声明
自己能渲染什么：工具类型、认证方式、协议、记忆、知识库。`services/method_validation.py` 拿
每一个创建请求对这份声明，所以不支持的组合在请求时就是 422，不会变成一次失败的部署。
`GET /api/capabilities` 把同一份声明发给向导。

平台渲染的两种方式，各阶段做的事：

1. `generate` 从 `app/templates/` 渲染入口文件和配套模块。
2. `package` 为 linux/aarch64 解析并安装依赖，把目录打成 zip，上传到制品桶。
3. `provision` 创建或对齐这个 Agent 自己的执行角色。
4. `deploy` 调 `CreateAgentRuntime` 或 `UpdateAgentRuntime`，轮询到 READY。
5. `register` 把这个 Agent 的 A2A 记录写进资产目录并提交。

BYOC 的 `generate` 只核对上传的东西，不渲染代码；Dockerfile 上下文在 `package` 阶段交给
CodeBuild 构建成镜像。

### 版本只在一个地方组装

`deployer/version_build.py` 给出包、zip 和发布一个版本的那次调用的全部参数。部署的各阶段用
它，灰度发布的两个版本（候选版本和回滚时恢复的版本）也用它。一个版本带着什么，是从它的包里
读出来的，在这个版本成为线上版本时盖到 Agent 上（`version_build.stamp_live`）。
`tests/test_version_build_is_one_place.py` 会扫描：出现第二个渲染或打包的地方就红。

### 任务和事件模型

创建 Agent 返回 `202` 和一个 `job_id`。部署任务在后台线程里跑，每次阶段状态变化往
`Job.log` 追加一条 JSONL 事件。`GET /api/jobs/{id}` 返回这些事件，`GET /api/agents/{id}`
返回 `Deployment.stages` 数组。任务结束时 Agent 从 `deploying` 变成 `active`（或 `failed`）。

阶段进度是落盘的，所以后端重启后从第一个没有成功的阶段接着跑（启动时执行
`resume_pending_jobs()`）。各阶段因此都写成幂等的。

更新失败时保留线上版本。重新发布（`POST /api/agents/{id}/redeploy`）在 `deploy` 阶段开始
之前失败，或者在它结束之后失败，`Job` 和 `Deployment` 是 `failed`，而 `Agent` 回到
`active`，继续由上一个版本服务，读出来的对象带 `last_deploy_failed: true` 和
`last_deploy_error`。第一次部署、对一个 `failed` 的 Agent 重新发布（此时没有版本在服务）、
以及 `deploy` 阶段本身失败，仍然把 Agent 标成 `failed`。

构建子进程被信号杀掉的阶段记为 `interrupted`，不算失败。后端正在关闭时，任务在下次启动时
接着跑。后端还在运行时，这个阶段重跑一次，再被杀掉任务就失败。

契约：[agents.md](cn/interfaces/agents.md)。

### 执行角色

每个 Agent 有自己的 IAM 角色，由 `services/agent_iam.py` 按它的规格推导出来。规格用到什么
就授什么，别的不授。带技能的 Agent 只能读自己的技能前缀。带记忆的 Agent 只能写自己的快照
前缀、查本环境的记忆索引。模型访问只有一条语句，授在本环境的凭据提供方这一族上
（`ModelCredentialApiKey`），因为没有哪条语句点名模型。

角色在 `provision` 阶段创建，每次重新发布都重写（去掉的能力会让它变小），在运行时之后删除。
控制台主机只能在本环境的权限边界之下创建角色（`services/role_boundary.py`）。边界没有覆盖的
授权，IAM 会接受但不生效，所以新动作要先加进边界。规则见
[deploy.md](cn/interfaces/deploy.md) §14。

每个 Agent 一个角色并不隔离记忆。记忆是按 actor id 分区的（见[记忆](#记忆)）。

### 一次构建里有什么

依赖先解析、再锁定、再校验。`package` 阶段为部署目标（aarch64，只在
`app/core/runtime_target.py` 定义一次）运行 `uv pip compile --generate-hashes`，只取 wheel，
再用 `--require-hashes` 安装同一批候选。锁文件以 `requirements.lock` 的名字随 zip 发出去。
解析失败，这个阶段就失败。

成员写的文字不会变成构建工具的选项。`spec.requirements` 的一项，或者上传的
`requirements.txt` 的一行，必须整个解析成一条 PEP 508 依赖
（`schemas/requirements.requirement_line`）。直接写 URL 的被拒绝。`uv`、`pip`、`git` 只带允许清单
里的环境变量运行（`core/build_env.build_env()`），不用后端自己的环境，那里面有密钥。

技能路径必须是本环境的技能：`s3://<制品桶>/skills/_v/<id>/<name>/` 是资产目录里一个技能的
某一个版本，`…/agent-skills/<id>/<name>/` 是没有记录、直接挂上的技能包。规格只能点名记录
处于 APPROVED 的技能，而且每次发布时存下来的规格都被钉到批准的那个版本
（`method_validation.require_approved_skills`）。

容器镜像按摘要部署，ECR 的扫描结果是部署的闸门（`image_scan_enabled`、
`image_scan_block_severities`）。读不到的扫描结果如实记录，不当成“干净”。

留给人看的失败文字（任务日志、各个 `error` 列）都经过 `core/secret_mask.py`，进程知道的密钥
会被换成 `[redacted]`。

### BYOC：自带代码

BYOC 的 Agent 是满足 Runtime 约定的代码：ARM64、8080 端口、`POST /invocations` 和
`GET /ping`。它回答什么，对话页、`/v1` 和评估回放都用同一个解析器来读
（`services/agentcore/runtime.py`）：优先认 `{"result": …}` 或平台的 SSE 事件，否则取第一个
常见的文本键。

走哪条路由 `spec.byoc.artifact_kind` 定。`code_zip` 用 `POST /api/agents/uploads` 上传，它的
`requirements.txt` 和平台构建一样解析，主机上不执行任何成员代码。`container_source` 是一个
Dockerfile 上下文，在 CodeBuild 里构建。`container_image` 必须在本环境自己的账号和区域里。

平台在请求体里给出 `actor_id`：人发起的一轮是 `<agent id>__<调用者的用户名>`，每一个回放的
会话是它自己的分区。要保存记忆的 BYOC 代码应该按这个值分区。平台不审查也不扫描这些代码，
也没法替它接上工具、技能和知识库。示例见 [`samples/byoc/`](../samples/byoc/README.md)。

### 系统预置

系统预置是规格归平台所有的 Agent。只有一个：评估 worker（`launchpad-eval-worker`），用
`templates/eval_worker/` 渲染成一个裸的 `zip_runtime` Runtime。`Agent.system_key` 标记这一行，
请求里设不了它。普通的重新发布和删除路由在调用 AWS 之前就拒绝预置，管理员只经
`/api/system-agents` 安装、修复和卸载。启动时和读取时都不会安装任何东西。换了新构建或者模型
目录变了之后，一次巡检会修复已安装的预置（`system_agents/auto_repair.py`）。

### 规格快照

`Agent.spec` 每次发布都被覆盖。`services/snapshots.py` 在 `spec_snapshots` 里为每次发布留
一行，每个 Agent 有自己的 `seq`。`deployer.pipeline.create_deployment` 在写 Deployment 和 Job
的同一个事务里写这一行。成功后，这一行盖上 AWS 的版本号和任务实际打包的那份规格，而不是当时
Agent 行上的规格。灰度发布的晋升和回滚各写各的一行。

评估把 `seq` 当作一次运行测的是哪个版本，Agent 页面比较两个快照
（`GET /api/agents/{id}/snapshots/diff`）。没有回滚路由：重新发布可以发布任何规格。

## 调用链

对话页（`/api/chat/{id}`）和公开 API（`/v1/agents/{id}/invoke` 与 `/invoke-stream`）共用
**一个**入口 `app.services.invoke.invoke_agent_text`（SSE 是
`app.services.chat.chat_stream`），所以两个入口的行为完全一样。`/v1` 只多一层自己的认证：
调用者本人的访问凭证。

```
控制台 /api ─┐
             ├─▶ invoke_agent_text / chat_stream ─▶ InvokeAgentRuntime（SigV4）
公开   /v1 ──┘                                          │
                                                        ▼
                                          这个 Agent 的运行时会话
                                            ├─ 模型网关
                                            ├─ 记忆（S3 快照、召回）
                                            ├─ 网关工具（MCP，SigV4）
                                            │     └─ 拦截器 → 策略引擎
                                            └─ span → CloudWatch
```

每个入口都成立的几条规则：

- 带 `session_id` 续一段对话，只有开启这段对话的人和管理员可以。别人的 id 是
  `404 chat.session_not_found`（`invoke.own_session`）。
- 这一轮是谁的，取自调用者，不取自请求。任何入口都不接受 `actor_id`。记忆分区是
  `scoped_actor(agent, <调用者的用户名>)`。
- 一轮失败时，发送者只被告知是哪一类失败，看不到出错的服务写了什么。应答由
  `services/turn_errors.turn_failure` 生成，原文进后端日志。
- AgentCore 在运行时会话空闲约 15 分钟后结束它。正好这时被拒的一轮，平台渲染的方式由后端
  自己再发一次，其他方式回 `503 agent.runtime_starting`。

平台渲染的 Agent 是流式的。模板用异步生成器驱动 Agent，产出 `delta`、`tool`、`complete`
事件，后端不等结束就按 SSE 转发。A2A Agent 的回答在完整之后才转发。控制台的一轮是脱离请求的
后台工作
（`services/chat_turns.py`），关掉浏览器标签页不会让它停下。要停，得发请求：
`POST /api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop`。

附件在每个入口都是同一个约定：`attachments: [{name, media_type, data}]`。
`services/attachments.py` 统一校验一次。台账只存文件名、类型和大小，不存内容。

契约：[assistant-turns.md](cn/interfaces/assistant-turns.md)、
[api-access.md](cn/interfaces/api-access.md)。

## 工具、网关和策略

### 网关

bootstrap 给每个环境建一个网关 `launchpad-gw-<env>`，入站用 AWS IAM，不带任何目标。没有内置
工具：网关上有什么，取决于有人往上挂了什么，途径是资产目录的导入、外部凭证页面，或者数据服务
的接线。Agent 以自己的身份访问网关，用执行角色签名
（`templates/sigv4_gateway_transport.py.tmpl`，[gateway-iam.md](cn/interfaces/gateway-iam.md)）。

一个 AWS 账号里可以有几套环境，所以“账号里有什么”不会原样答给成员。一个网关属于本环境，要么是 bootstrap
记下的，要么是管理员接管的（`services/gateway_ownership.py`，表 `managed_gateways`）。别的网关
不出现在成员的列表里，按 id 访问是 404。「工具与网关」页面（`routers/governance.py`）读本环境
的网关和它们的目标，管理限流，并可以让一个 MCP 服务器目标重新同步。

### 外部凭证

一个 Connection 就是 AgentCore Identity 里的一个凭据提供方（OAuth2 或 API key）。工具或网关
目标点名一个 Connection，密钥只在 AWS 里。有三种代理方式：`as_agent`、`as_user`（本人同意
一次）和 `obo`。后两种用在网关目标上需要入站是 JWT 的网关，本构建没有。完整的模型见
[identity.md](identity.md)。

### 策略

策略引擎是环境里的一项资源。策略属于某个引擎。一个网关最多挂一个引擎，模式是 `LOG_ONLY` 或
`ENFORCE`；一个引擎可以服务多个网关（`services/policy_engines.py`，路由在
`/api/policy-engines` 下）。

被判定的只有经过网关的工具调用。拦截器 Lambda（`app/policy/interceptor/`）收到每个 MCP
请求，校验中枢为这一轮签发的主体令牌，再去问主机上的 Cedar 引擎（`policy-engine/`，Rust）。
挂了引擎而没有策略，结果是拒绝。`ENFORCE` 下引擎出错也是拒绝。没挂引擎的网关不设防。每一次
判定是 `policy_decisions` 的一行，并由 `services/policy_audit.py` 同步到 CloudWatch 的一个
日志组。

同一个拦截器还负责把提问人本人的数据服务令牌放到对数据目标的调用上。中枢把令牌封进主体令牌
（`services/coa_seal.py`），拦截器再打开。运行时手里从来没有明文的令牌。没带本人令牌的查数
调用一律拒绝。

契约：[policy-engines.md](cn/interfaces/policy-engines.md)、
[policy-principal-contracts.md](cn/interfaces/policy-principal-contracts.md)、
[coa-delegation.md](cn/interfaces/coa-delegation.md)。

## 记忆、知识库和资产目录

### 记忆

`SelfHostedMemoryBackend`（`services/memory_selfhosted.py`）实现 `MemoryBackend` 这个
Protocol。短期状态是运行时经渲染进去的 `launchpad_memory` 库写到 S3 的会话快照。每一轮之后
运行时往队列里放一条消息，`memory-extractor` Lambda（`infra/stacks/memory_stack.py`）把对话
变成本环境 OpenSearch 域里的长期记录：事实、偏好和每个会话的摘要。

记忆的命名空间只按 actor 分，所以平台把 Agent 折进 actor 里：
`scoped_actor(agent_id, human)` 得到 `<agent>__<human>`。平台发起的回放有它自己的分区
`<agent>__replay-<job>-<session>`，任务结束后由中枢删除。

契约：[memory-backend.md](cn/interfaces/memory-backend.md)、
[memory-runtime.md](cn/interfaces/memory-runtime.md)。

### 知识库

`SelfHostedKnowledgeBackend`（`services/knowledge_selfhosted.py`）把文档放在制品桶的
`kb/<kb_id>/` 下，分块放在每个知识库各自的 OpenSearch 索引里。知识库这一行在台账里
（`knowledge_bases`），AWS 上没有对应的知识库资源。挂了知识库的 Agent 得到两个工具
`kb_search` 和 `kb_deep_search`，用登记的向量模型做 k-NN 检索。

索引里还有文档时换当前的向量模型会被拒绝：`409 embedding.reindex_required`。

契约：[knowledge-backend.md](cn/interfaces/knowledge-backend.md)、
[kb-runtime.md](cn/interfaces/kb-runtime.md)。

### 资产目录

资产目录登记三类记录：A2A Agent、MCP 服务器和技能（`services/registry_local.py`，表
`registry_records`）。一条记录按 `DRAFT → PENDING_APPROVAL → APPROVED` 走，由管理员决定。
每次部署都登记这个 Agent 的 A2A 记录。一个网关可以整体导入成一条 MCP 记录，里面是它的工具
目录。

Agent 能挂什么，由审批把关。技能内容的每一次写入都落到一个新的 S3 前缀，Agent 在下一次
发布之前读的一直是批准过的那个版本。

契约：[registry-backend.md](cn/interfaces/registry-backend.md)。

## 评估和灰度

评估引擎跑在评估 worker 上，它自己是一个 Runtime。中枢把任务写到 S3，调用 worker，再把结果
读回来（`evaluation/runtime_executor.py`、`services/strands_eval/`）。同时执行的运行最多
`eval_max_concurrent_runs` 个。

一次运行评三种范围之一：一个数据集（worker 对着 Agent 回放每个场景）、指定的会话，或者一段
时间窗口里已有的流量。评估器有内置评审、自定义评审和代码评估器。在线评估按计划对线上会话
抽样打分。SCORE NOW 在进程内给一个会话打分。

评估以谁的身份做、谁能读，有两条规则：

- 回放以发起人的身份发送。任务带着发起人的主体令牌；查数 Agent 的回放还带着发起人被封装的
  数据服务令牌。不能以发起人身份发送的回放会被拒绝。
- 一次评估由发起人、被评 Agent 的创建者和管理员读（`evaluation/eval_access.py`）。成员评的
  是自己开启的对话。评所有人的对话要由管理员发起。

评估方案向导（`evaluation/plan/`）用 `agent_default` 的模型为一个 Agent 起草测试场景和
评估器。生成的每个场景都要人看过，之后才会创建任何东西。

运行时灰度拿新版本和线上版本比。中枢把候选发布成同一个 Runtime 的一个版本，把两个版本钉在
两个具名端点后面，按会话 id 的哈希把每个会话分到一臂（`optimization/routing.py`）。放量按
90/10、50/50、1/99 走。结论要说谁胜出，每一臂要有 `verdict_min_arm_n` 条已打分的记录。
候选版本和回滚时恢复的版本都由 `version_build` 构建。晋升不发布任何版本，只把候选的规格记为这个 Agent 的规格。

契约：[evaluation-engine.md](cn/interfaces/evaluation-engine.md)。

## 运行监控

运行监控页面用 Logs Insights 读 CloudWatch：`aws/spans` 和各运行时的日志组
（`observability_spans_source` 可以收窄到其中一个）。链路和会话的列表、span 树、token 数都
来自 span。会话的对话记录来自记忆和对话台账。各视图缓存 60 秒。

遥测的存储是账号的，所以每一次读都要问这次调用是谁的
（`services/observability_access.CallRule`）。台账记在某个人名下的调用，由这个人和管理员读。
台账没有记在任何人名下的调用，由提供服务的那个 Agent 的创建者和管理员读。仪表盘是从调用者
自己的列表里的行算出来的，所以没有哪个数字比列表多算。

契约：[observability.md](cn/interfaces/observability.md)。

## 登录、账户和授权

所有人都在共用的身份源登录。后端是依赖方（`services/oidc.py`：授权码加 PKCE）。登录之后
后端签发自己的会话 cookie，身份源的令牌不到浏览器。第一次登录创建一个 `pending` 的账户，
由管理员在用户页批准。控制台管理员来自身份源的 `launchpad-admins` 组。

本地账户只有一个：内置管理员 `local-admin`，写在主机的配置里。它在台账里没有行，在身份源
没有身份。身份源不可用时靠它进来，最初的账户也由它批准。

授权每次请求都从 `users` 行解析，不从 cookie 读，所以禁用一个账户在下一个请求就生效。
`backend/app/core/route_policy.py` 这一张表给每条 `/api` 路由分类，表里没有的路由不提供
服务。刚批准的成员是业务用户：可以和 Agent 对话，管理自己的 `/v1` 凭证。其余权限由管理员
按名字授予（`agents.deploy`、`eval.run`、`identity.manage`、`policy.manage` 等）。

程序以某个人的身份调用 Agent：在 `/v1` 上带 `Authorization: Bearer lpat_…`
（`services/api_access.py`）。这个凭证是账户的，账户没了它也没了。只凭控制台会话拿不到凭证：
每一次确认都要回身份源重新认证。

契约：[users-and-ownership.md](cn/interfaces/users-and-ownership.md) §9、
[api-access.md](cn/interfaces/api-access.md)。

## 谁能看到什么

用户管理的每项资源都记着创建者（`created_by`，`services/creators.py`）。在这一列上有三条
规则：

- 修改和删除一项资源，是创建者或管理员的事（`services/ownership.py`）。
- 一个环境是 `shared` 或 `isolated`。`isolated` 下，成员只看得到自己的、没有创建者的、或者
  属于现任管理员的资源（`services/visibility.py`）。看不到的 id 回的是这类资源平常的
  “不存在”。
- 对话在两种模式下都是私有的。对 Agent 说了什么，只有开启这段对话的人和管理员能读
  （`services/session_visibility.py`）。

契约：[users-and-ownership.md](cn/interfaces/users-and-ownership.md) §7。

## 环境：多账号、多区域

控制台管理的每个环境在代码里叫 **workspace**：一个 `(account_id, region)` 对（有唯一约束），
在台账的一行上（`workspaces` 表）带着自己的 AgentCore 资源表。中枢自己的环境是保留的
`default`，它的行每次启动都按 `config/launchpad.yaml` 对齐。其他环境以行为准，由控制台发起
的、可以续跑的 **bootstrap 任务**来开通（`POST /api/workspaces/{id}/bootstrap`）。任务有十一个
幂等的阶段：

```
validate-access → iam → model-credential → storage → codebuild → gateway →
registry → memory → observability → policy → finalize
```

其中几个阶段的行为：

- `model-credential` 把每个模型提供方的 API 密钥登记成该环境所在区域的 AgentCore Identity
  提供方。没有密钥的提供方只是报告出来，不算错误；目录是空的就什么都不做。密钥内容不写进行，
  也不写进任务日志。
- `gateway` 创建入站为 IAM、不带目标的 MCP 网关。目标之后来自资产目录和外部凭证页面。
- `registry` 记下本地资产目录的标识 `local-<workspace_id>`，并尽力导入默认记录。
- `memory` 只有和中枢同账号同区域的环境才沿用中枢的自建记忆；其他环境记下
  `memory_unavailable_reason`。
- `observability` 和 `policy` 出问题时带着原因降级，不让任务失败。

`validate-access` 用中枢的凭据，在这个环境的区域里探一遍后面各阶段依赖的服务（AgentCore
控制面、S3、ECR、CodeBuild、IAM）。ECR、CodeBuild 和 IAM 按名字探，对着后面阶段要创建的那个
仓库、项目和区域执行角色，答“不存在”也算可用。有一个被拒绝，任务就在创建任何东西之前失败，
详情里有服务、操作、区域和错误码；服务在那个区域没有端点也一样。探测没有得到可用的回答
（超时、限流、5xx）时重试一次，然后把这个阶段记成暂时性失败，不下“区域不支持”或“没有权限”
的结论。它还拒绝已经有另一套 Launchpad 部署的区域；IAM 角色只有带 `launchpad:workspace`
标签的才会被接管。

每个阶段边做边把自己产生的标识记到环境的行上。所以某个阶段失败时，任务是 `failed`，带着这个
阶段的详情，环境是 `failed`，资源表停在上一个阶段留下的样子。下一次
`POST /api/workspaces/{id}/bootstrap` 是续跑：上一次完整任务已完成的阶段直接记为
`succeeded`，从第一个没完成的阶段接着做。被打断的任务（后端重启）保持 `running`，
`resume_pending_jobs()` 在启动时接手，读出被打断的那次已经记下的标识，所以不会有资源被开通
两次。任务占着环境时（`bootstrapping`），以及环境已经 `ready` 之后，再发起 bootstrap 会被
拒绝：`409 workspace.bootstrap_conflict`。请求体带 `{"validate_only": true}` 时只跑
`validate-access`：它不开通任何东西，结束时把环境的状态还原，之后的完整任务也不会沿用它。

另一个账号里的环境带着 `role_arn` 和 `external_id`。中枢扮演这个角色，为这个环境做的每一次
调用都用它签名：bootstrap、构建、调用、读 CloudWatch。这个角色以一份普通的 CloudFormation
模板提供（`infra/spoke/launchpad-workspace-role.yaml`）。怎么配、信任边界在哪，见
[cross-account-workspaces.md](cross-account-workspaces.md)。`POST /api/workspaces/preflight`
在记下任何东西之前先用一次 AssumeRole 探一下这一对值。

**请求的边界。** 控制台的请求用 `X-Workspace` 头点名环境。解析在路由策略的依赖里做：先查
授权（成员要有 `user_workspaces` 的一行，管理员不用），再对写方法查环境是否就绪，然后把结果
放到 `request.state.workspace` 给处理函数用。路由默认都是按环境划分的。每张按环境划分的台账
表都有 `workspace_id` 列，查询都按它过滤，所以别的环境的资源 id 回 404。`/v1` 不看这个头：
访问凭证只对确认它时所在的那个环境有效。后台工作（部署阶段、评估运行、灰度）从它所属的行
重建 `WorkspaceContext`，不取当前进程的设置。

**移除。** `DELETE /api/workspaces/{id}` 是解除登记：行和它的授权没了，AWS 上什么都不动。
还有按环境划分的行指着这个环境时，它被拒绝。这也会卡住一次*失败的*登记：bootstrap 留下的
那一行任务挡住了解除，也占着 `(account, region)` 这个位置，这个环境就没法重新登记。
`POST /api/workspaces/{id}/purge`（管理员；`?dry_run=true` 先看行数）在一个事务里删掉这些
行、授权和环境的行。它只对从来没有可用过的环境开放：`registered` 或 `failed`、没有 Agent、
不是 `default`。失败的那次已经开通的东西留在目标账号里，应答的 `resource_keys` 说明是哪几类
资源。

## 台账

便宜的、本地的状态放在 SQLite 里，文件是 `data/launchpad.db`
（`backend/app/models/ledger.py`，加上评估、优化和策略各自的模型）。在主机上，`data/` 是绑定
挂载到一块保留的加密数据卷上的，所以实例重建后台账还在。台账没有备份：丢了就重新部署控制台。

主要的表，按领域：

| 领域 | 表 |
|---|---|
| Agent 和部署 | `agents`、`deployments`、`jobs`、`spec_snapshots` |
| 对话 | `chat_sessions`、`chat_messages`、`chat_turn_events` |
| 账户 | `users`、`user_workspaces`、`oidc_sessions`、`api_credentials`、`api_pairings`、`pending_revocations` |
| 环境和设置 | `workspaces`、`platform_settings`、`managed_gateways` |
| 模型 | `model_providers`、`models`、`model_catalog_changes`、`workspace_model_settings` |
| 记忆、知识库、资产目录 | `memory_stores`、`managed_memories`、`knowledge_bases`、`registry_records` |
| 外部凭证 | `identity_providers`、`user_grants`、`oauth_pending_sessions`、`user_token_revocations` |
| 策略 | `policy_engines`、`policies`、`policy_versions`、`policy_engine_attachments`、`policy_decisions`、`policy_changes` |
| 评估 | `eval_datasets`、`eval_evaluators`、`eval_runs`、`eval_results`、`online_eval_configs`、`eval_plan_sources`、`eval_asset_plans`、`replay_sessions` |
| 灰度 | `runtime_canaries`、`experiment_assignments` |

表结构的变化是启动时执行的增量迁移（`app/core/db.py`）。API 给出的时间都换到显示时区
（`Settings.display_timezone`，默认 `Asia/Shanghai`）。存储用 UTC。

## 控制台

控制台是 React 加 Vite 和 `react-router-dom`（`frontend/src/App.tsx`）。页面在
`src/v2/pages/` 下，路由是 `/v2/*`，都在一个外壳里（`v2/V2Shell.tsx`）。一个页面的子页面是
同一条路由的 `?view=` 状态，不是嵌套路由。`src/lib/api.ts` 是唯一的类型化客户端。

导航是顶栏上的几个中心（`src/v2/nav.ts`）：工作台、对话、Agent 中心、数据语义中心、评估中心、
配置中心和帮助。它跟着看的人变。每个入口声明打开它需要的权限，这些权限就是它自己的 API 在
`route_policy.py` 里要求的权限，有一个测试把两张表对在一起。直接输入一个自己无权打开的地址，
出来的是“没有权限”页，目标页面不会被挂载。

数据语义中心的页面是数据服务自己的页面（`frontend/src/coa`，由 `src/coa-shell/` 挂进来）。
它们的请求只带会话 cookie。nginx 转发之前先问后端（`GET /api/coa/authorize`），后端答出这个
人的令牌，令牌是用留存的登录换来的。退出登录，数据页面当即不可用。

每一段给用户看的文字都是一个 i18n 键，英文和简体中文必须成对（`scripts/i18n_check.py`）。
控制台默认用中文打开，读者选了英文才用英文。

## 错误

每个错误都以 `{code, message, detail}` 的形状离开后端，出口是 `app/core/errors.py` 里的处理
函数。控制台用 `apiErrors.*` 的文案翻译 `code`，找不到就用 `message`。预料到某种失败的服务
自己抛 `AppError`，带自己的代码。

没有人预料到的 AWS `ClientError` 在一个地方映射。`AWS_ERROR_MAP` 是一张封闭的表：
`ResourceNotFoundException` 变成 `404 aws.not_found`，`ValidationException` 变成
`400 aws.validation`，拒绝访问变成 `403 aws.access_denied`，限流变成 `429 aws.throttled`，
冲突变成 `409 aws.conflict`。其他错误码仍然是 500，堆栈在日志里。应答里是每个代码对应的一句
通用的话，`detail` 里有 AWS 错误码和操作名。AWS 的原文只进后端日志，因为里面有本部署的角色、
账号和资源名。

后端重启期间，nginx 回的 502、503、504 没有这个信封。类型化客户端对幂等的 GET 重试最多
20 秒，写请求只发一次。

## 进程和入口

在主机上，`launchpad-backend` 是一个 systemd 单元，在 `127.0.0.1:8000` 上运行 uvicorn。nginx
在控制台端口（8443）上终结 TLS，提供构建好的控制台（`frontend/dist`），把 `/api` 和 `/v1`
转给后端（为 SSE 关掉缓冲），并把数据页面的请求转到数据服务的入口。策略引擎是本机的第二个
服务。

主机由 `scripts/deploy_cn.py` 创建。它先建主机状态栈（数据卷和权限边界，两者都保留），再建
主机栈，并给两个栈打开终止保护。控制台端口前面可以再放一个固定地址的 Network Load Balancer。
运行中的主机用 `scripts/host-update.sh` 更新。每个环境都有名字，所有固定的资源名都以
`-<env>` 结尾，没有默认环境。操作步骤是仓库根目录 `docs/deployment-guide/` 里的部署手册，
契约是 [deploy.md](cn/interfaces/deploy.md)。

本地开发时，`make dev` 在前台启动后端（8000 端口）和 Vite（5173 端口）。`./start.py` 把两者
放到后台，并记在 `.run/` 下，`./stop.sh` 停掉它记下的进程。没有设置管理员密码时，控制台只对
本机回环地址开放，不需要登录。步骤见 [setup.zh-CN.md](setup.zh-CN.md)。
