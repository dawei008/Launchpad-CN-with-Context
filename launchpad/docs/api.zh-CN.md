# 公开 API(/v1) / Public API

English: [api.md](api.md)

每个已部署的 Agent 都可通过平台的 `/v1` 接口调用——与 Chat 交互页面使用的是同一
条调用链。交互式文档:**`/api/docs`**。

## 以你本人的身份调用：访问凭证

程序把访问凭证放在 `Authorization: Bearer lpat_…` 里调用 Agent，这次调用就算在**运行它的人**名下
（契约：[`cn/interfaces/api-access.md`](cn/interfaces/api-access.md)）：能调的是你看得到的 Agent，对话记在你
名下，Agent 去 COA 查数据时用的是你本人的数据权限。

最省事的办法是随产品提供的命令行工具（只用标准库）：

```bash
python3 samples/api-client/lpapi.py --server https://<控制台地址> --ca-file coa-entry-ca.pem agents
python3 samples/api-client/lpapi.py --server https://<控制台地址> --ca-file coa-entry-ca.pem \
  invoke <AGENT_ID> "2+2 等于几？"
```

第一次调用会先配对：工具在你的浏览器里打开控制台的确认页（没有浏览器时显示一个地址和一个码），你看清页面上
写的是哪个程序、从哪里发起，点确认，再在统一登录页输入一次密码；工具随后拿到凭证，存在
`~/.config/launchpad/credentials.json`（只有你能读），以后直接用。也可以在控制台的 **API 访问** 页里自己
取一枚，自己放进请求头：

```bash
curl -s --cacert coa-entry-ca.pem https://<控制台地址>/v1/agents \
  -H "Authorization: Bearer $LP_CREDENTIAL"
```

凭证最长 **7 天**，连续 **3 天没有调用**就失效；你在控制台登出、账号被停用或到期、或者在 API 访问页里
作废它，立即失效（只是关掉浏览器不会）。失效后 `/v1` 返回 `401 auth.invalid_token`，命令行工具会自己重新
配对；无效的凭证一律是 `401`，不会是 `429`。大约每 30 天一次——你在那个浏览器里对统一登录的会话到了上限——
在这次会话里确认过的凭证会一起失效，需要重新配对。每人每分钟最多调用 60 次（`429 api.rate_limited`）。`GET /v1/me` 返回凭证代表的是谁、何时到期；
`POST /v1/auth/logout` 交还凭证。

自己写客户端：`POST /v1/auth/pairings` → 把 `verification_uri` 和 `user_code` 显示给人（或打开
`verification_uri_complete`）→ 每隔 `interval` 秒带着 `device_code` 调 `POST /v1/auth/pairings/token`，
直到返回 `200` 和 `access_token`（`202` 表示还没有人确认，`410` 表示被拒绝或已过期）。

**没有 API 密钥。**`/v1` 只读 `Authorization: Bearer`，不读 `X-Api-Key` 头。
访问凭证代表一个人，要本人输入密码确认，所以每个程序配对一次。

**时间(契约说明)。** API 返回的每个日期时间——`/v1` 与控制台 `/api`
一样，JSON 响应体与流式事件均包括——都是部署显示时区(`display_timezone`，默认 `Asia/Shanghai`)
下的 ISO 8601，例如 `"2026-10-24T18:29:54.079198+08:00"`。请解析偏移量(任何 ISO 8601
解析器都支持)，需要 UTC 时再换算，切勿去掉偏移量。只有平台自己的时间戳字段会被换算(`*_at`、
`*At`、`at`、`ts`、`time`、`timestamp`、`start` / `end`、`since` / `until`、`first` / `last`、
`bucket` / `bin` 等)。由你或 Agent 写入的内容原样返回，即使它是一个日期时间字符串：数据集条目与
场景、方案内容、对话消息文本与流式文本增量、工具参数与结果、span 属性、记忆 / 知识库元数据、
评估器配置、Agent spec。存储、日志与 AWS 仍为 UTC。`GET /api/capabilities`
给出该时区(`display_timezone`)。调用方发送的时间可带任意偏移量(`Z`、`+00:00`、`+08:00`)，
平台会换算而不是改写标签。

## 同步调用 / Sync invoke

```bash
curl -s -X POST localhost:8000/v1/agents/<AGENT_ID>/invoke \
  -H "Authorization: Bearer $LP_CREDENTIAL" -H 'Content-Type: application/json' \
  -d '{"prompt": "What is 2+2?", "session_id": null}'
# → {"agent":"…","text":"4","session_id":"…","latency_ms":1234}
# 可选字段 "truncated": true —— 回合在模型 token 上限处被截断时出现，完整回答时不出现
```

每一次 `/v1` 调用（同步与流式）都会像控制台回合一样写入会话账本，因此该会话会出现在控制台的
Chat 会话列表、历史与可观测性中，并标记 `source: "public_api"`；行内的 `actor_id`
是调用者的用户名。

**一轮调用属于调用者本人。**请求体只接受 `{prompt, attachments?, session_id?}`：多出来的键
返回 `422 validation.invalid_request`，`detail[].loc` 里点出该键（`extra_forbidden`），与
`POST /api/chat/{id}` 一致——尤其是 `actor_id`。一轮调用读写的
分区固定为 `scoped_actor(agent, <调用者的用户名>)`——与这个人在 Chat 里的对话是同一个——请求里没有
任何字段能指定它。`session_id` 只有在调用者本人开启了这段对话（在控制台或经 `/v1`）或调用者是管理员时
才会续聊：别人的对话在两种可见性模式下都返回 `404 chat.session_not_found`，与按 id 的聊天路由对未知
id 的回答完全相同——在 Agent 状态与任何 runtime 调用之前、在流打开之前以普通响应返回，不会向其中追加
任何轮次。续聊的一轮沿用该对话自己的分区，无论由谁发送（管理员在成员对话里发的一轮，用的是该成员的
分区）。台账里还没有任何记录的 id 会以该 id 开启一段新对话。控制台的测试调用
（`POST /api/agents/{id}/invoke`）对已登录的人遵循同样的规则，并且它的轮次也写入会话账本
（`source: "console"`）：它开启的对话记在发送者名下，会出现在 Chat 页的会话列表里。该门禁位于共享的调用链中（`services.invoke.own_session`：各入口
自己先问一次，`chat_stream` 在发出 `meta` 事件之前问一次——被拒的流式轮次只有一个 `error` 事件、不写
任何东西——`invoke_agent_text` / `invoke_agent_events` 一进来再问一次），任何入口都绕不开。

调用方自带的 `session_id` 必须为 **33–100 个字符**（AgentCore Runtime `runtimeSessionId` 的
长度约束）。不满足时在 `/v1/agents/{id}/invoke`、`/v1/agents/{id}/invoke-stream`、
`POST /api/chat/{id}` 与控制台测试调用上一律前置拒绝，返回
`422 chat.session_id_invalid`（`detail {length, min_length: 33, max_length: 100}`）——在策略网关
记录决策之前、在任何 AWS 调用之前。id 还必须匹配
`[a-zA-Z0-9][a-zA-Z0-9-_]*`（botocore 会话 id 形状；含 CJK 或空白的 id 能通过长度校验，却会在 AWS 侧
以 SigV4 签名不匹配失败）——同一 422，`detail` 多出 `pattern`；按 id 的聊天路由（history / memory /
stop / 重新接入）在读取台账之前同样做字符类校验。省略该字段（或传 `null`）即开启新会话：
平台生成的 id 为 64 个字符，不受此校验影响。同理，`AgentSpec.env` 最多接受 22 个变量：Runtime
`environmentVariables` 上限为 50，平台为自身键预留 28 个（`deployer/environment.PLATFORM_ENV_KEYS`）；
`422 validation.invalid_request` 会点明这一预算，而不是跑完整条流水线后才收到 ValidationException；`generate` 阶段还会在任何 AWS 调用之前推导合并后的环境（spec + 平台键），超过 50 时以 `agent.env_budget_exceeded {user, platform, limit}` 使任务失败。

`session_id` 对应的聊天会话已被结束（`POST /api/chat/{id}/sessions/{sid}/stop`）时，
`/v1/agents/{id}/invoke` 与 `/v1/agents/{id}/invoke-stream` 与 `POST /api/chat/{id}`完全一致地返回
`409 chat.session_ended {session_id, ended_at}`——在策略网关与任何 runtime 调用之前、在流打开之前以普通响应返回，
台账行不被触碰（标记保留）。该门禁位于共享的调用链中
（`chat_ledger.require_session_open`，由 `invoke_agent_text` / `invoke_agent_events` 调用），因此两个入口不可能不一致；请改用新的 `session_id`（或不带 id）继续。

## 流式调用(SSE) / Streaming invoke

```bash
curl -N -s -X POST localhost:8000/v1/agents/<AGENT_ID>/invoke-stream \
  -H "Authorization: Bearer $LP_CREDENTIAL" -H 'Content-Type: application/json' \
  -d '{"prompt": "Tell me a two-sentence story."}'
# event: meta   → {"session_id": "…", "mode": "stream"}
# event: delta  → {"text": "Once"} … (增量分片)
# event: done   → {"latency_ms": 2100}
#   （本轮没有任何可渲染内容——无文本、工具调用、授权询问、
#    策略卡片或截断提示——时带 `"empty_turn": true`，例如仅推理的 end_turn；
#    此时聊天历史会多一条 `empty_turn: true` 的空 `agent` 行）
```

在下一次调用时传回返回的 `session_id` 即可延续对话(session 上下文与
记忆随之而来)。

流中还可能出现 `tool`(`{name, id}`,一次工具调用开始)、紧随其后的摘要事件 `tool_input` / `tool_result`(见“控制台 Chat API”; `{id, name, input ≤ 512 字符}` / `{id, status, summary ≤ 256 字符}`),以及托管 Harness 的
`policy_denied`——Cedar 策略拒绝了一次 Gateway 工具调用:
`{tool, tool_use_id, reason, policy_id, gateway_id}`(经登录用户的 Gateway 别名调用时,
`tool` 为目录名 `<target>___<tool>`,`gateway_id` 为环境网关;否则为 Harness 工具名与
`null`;仅当原因中指明判定策略时才有 `policy_id`)。Agent 自己的回答仍会继续输出;
客户端可忽略这两类事件。

## Python

```python
import requests

BASE, CREDENTIAL, AGENT = "http://localhost:8000", "lpat_…", "<AGENT_ID>"
AUTH = {"Authorization": f"Bearer {CREDENTIAL}"}

# 同步
r = requests.post(
    f"{BASE}/v1/agents/{AGENT}/invoke",
    headers=AUTH,
    json={"prompt": "How many vacation days does EMP-1024 have left?"},
    timeout=120,
)
print(r.json()["text"])

# 流式(SSE)
with requests.post(
    f"{BASE}/v1/agents/{AGENT}/invoke-stream",
    headers=AUTH,
    json={"prompt": "Summarize our HR policy in one line."},
    stream=True, timeout=300,
) as stream:
    for line in stream.iter_lines(decode_unicode=True):
        if line.startswith("data:"):
            print(line[5:].strip())
```

错误使用平台统一信封 `{code, message, detail}`——例如
`auth.missing_token`(401)、`auth.invalid_token`(401——未知、已作废或已失效的访问凭证，`/v1` 不说明是哪一种)、`agent.not_active`(409)、`agent.not_found`(404)、
`agent.runtime_error`（502——运行时的流以 AgentCore SDK 的终止错误帧 `{"error", "error_type", "message"}` 结束——Agent 内部的模型超时、限流或校验错误、过期的 bearer、单体 `{"error": …}` 拒绝、残缺帧或结构化的 `REJECTED` 响应体——发生在**同步**入口 `/v1/agents/{id}/invoke` 与控制台 `POST /api/agents/{id}/invoke` 上时（这里没有流可以承载 Chat 的 `error` 事件）；`message` 是平台自己的一句话 `the agent's runtime reported an error (<error_type>)`，`detail` 为 `{error_type, transient}`——帧里写的异常类名（帧没有写就不带）和这次失败值不值得重试；帧的原文是运行时自己写的，不转给调用方，见下文“一轮失败时告诉发送者什么”；不写任何账本，会话的轮次数不变）、
`agent.empty_answer`（502——运行时结束了却没有产出任何可展示的内容——空的 `complete` / `{"result": ""}` 响应体（例如 BYOC 的模型把全部 token 预算花在推理上、没有返回文本块），或没有任何帧就结束的流。同步入口返回错误信封而不是 `text: ""` 的 `200`：运行时跑了却没有回答，调用方必须能把它与成功的一轮区分开——在这个协议上，无话可说的运行时会输出 `error` 或提示，绝不会沉默。Chat 中同样的情况以带该错误码的 `error` 事件结束这一轮，控制台因此显示一条错误行；流出过工具卡片、授权请求、策略卡片或 `truncated: true` 提示的一轮不算空）。
无效的访问凭证一律返回 `401`，不会变成 `429`。访问凭证校验返回的每个 401 只按调用方源 IP 计数并写日志：在 `LAUNCHPAD_AUTH_API_CREDENTIAL_IP_WINDOW_SECONDS`（默认 300）内累计到 `LAUNCHPAD_AUTH_API_CREDENTIAL_IP_LIMIT`（默认 20）次时记一条 `WARNING`。在 nginx 或 NLB 之后所有调用方共用一个对端地址，如果这个窗口会拒绝请求，任何人发几个乱写的凭证就能让别人看不到“凭证已失效，请重新配对”；访问凭证是 256 位随机数，放慢猜测没有意义。

平台没有映射成自有服务错误码(`kb.not_found`、`memory.unavailable` 等)的 AWS 侧失败,
同样以信封返回,而不是裸的 `500 Internal Server Error` 或 botocore 的
`An error occurred (…) when calling the … operation:` 原文。`app/core/errors.py` 中的全局
`ClientError` 处理器按 AWS 错误码映射:

| AWS 错误码 | HTTP | `code` |
|---|---|---|
| `ResourceNotFoundException` | 404 | `aws.not_found` |
| `ValidationException` | 400 | `aws.validation` |
| `AccessDeniedException`、`UnauthorizedException` | 403 | `aws.access_denied` |
| `ThrottlingException`、`TooManyRequestsException`、`ServiceQuotaExceededException` | 429 | `aws.throttled` |
| `ConflictException`、`ResourceInUseException`、`RetryableConflictException` | 409 | `aws.conflict` |

`message` 在每条路由上都是按错误码固定的通用句子（`AWS resource not found`、`AWS rejected the
request as invalid`、`AWS access denied`、`AWS is throttling this request`、`AWS resource
conflict`），不是 AWS 的原句：那段文字里有本部署的角色 ARN、账号、实例 id 和资源名，而控制台对
这些错误码显示的是自己的文案（`apiErrors.aws.*`）。AWS 说了什么在后端日志里（logger
`launchpad.errors`，每次失败一行，带 AWS 错误码、操作名和原句）。`detail` 在控制台上是
`{"aws_error_code": "<AWS 错误码>", "operation": "<boto 操作名>"}`；`/v1` 和控制台两个发起一轮的
入口 `POST /api/chat/{agent_id}`、`POST /api/agents/{agent_id}/invoke` 只带 `aws_error_code`。
其他 AWS 错误码（如 `InternalServerException`）仍是未处理的 500，后端日志保留完整堆栈。跨账号角色
扮演失败保持自己的答复 502 `workspace.assume_role_failed`，带 `detail.aws_error_code`：控制台上
`message` 是平台自己的提示（`cannot assume this workspace's role (<code>) — check the spoke
role's trust policy …`），`/v1` 和发起一轮的入口上是固定的一句 `this workspace's role could not be
assumed`；STS 的原句只进日志。路由自己围着数据面调用拼的
信封和逐项的 `error` / `detail` / `failure_reason` 字段同理（`kb.unavailable`、
`registry.live_card_failed`、`dataset.publish_failed`、`policy.bundle_write_failed`、
`policy.s3_copy_failed`、`demo.browser_failed`、技能导入或挂载的逐项结果、灰度清理的步骤、建索引
失败的知识库、from-sessions 与管线作业）：它们带的是 `core/errors.reported_error`——异常类型加
AWS 错误码和操作名，或 OpenSearch 应答的 HTTP 状态——从不是 `str(exc)`。唯一有意保留的例外是管理员
的 `POST /api/workspaces/preflight`：它的 `diagnostic` 就是用来说明角色为什么扮演不了的，会引用
STS 的原句。作业日志（部署、bootstrap 阶段、评估运行、Agent 清理报告）是给能读该作业的人看的
记录，不是对一次请求的答复，不在这条规则之内。

**一轮失败时告诉发送者什么。** 在发起一轮的每个入口上——对话、`/v1 …/invoke`、
`/v1 …/invoke-stream`、控制台的测试调用——失败的答复是按 `code` 固定的平台句子，`detail` 里只有分类
用的标记，不带任何上游写的文字：没有 botocore 的套话，没有 AWS 的原句，没有传输错误里的端点
URL，也没有 Agent 运行时失败时写的文字（AgentCore SDK 的终止错误帧是 Agent 循环抛出的异常的
`str(exc)`；失败的 A2A Task 的 `status.message` 同理）。由一个函数决定：
`services/turn_errors.turn_failure`：

| 失败 | `code` | `detail` |
|---|---|---|
| 错误码在上表里的 `ClientError` | 上表的 `aws.*`（状态码相同） | `{aws_error_code}` |
| 角色扮演失败 | `workspace.assume_role_failed`（502） | `{aws_error_code}` |
| 传输层失败（见下） | `aws.timeout`（504）/ `aws.unreachable`（502） | `{error_type}` |
| 运行时的终止错误帧、残缺帧、`REJECTED` 响应体；Harness 模板自己的 `{"event": "error"}` 帧（`error_type: RuntimeEventError`）、Converse 的 `runtimeClientError` / `internalServerException` 事件（`error_type` 即事件名）、A2A 的 JSON-RPC `error` 应答（`error_type: A2AError`） | `agent.runtime_error`（502） | `{error_type, transient}` |
| 失败、被拒绝或被取消的 A2A Task | `agent.invoke_failed`（502） | `{state}` |
| AgentCore 还没有给这个对话的运行时会话准备好环境——空闲约 15 分钟后它会结束环境，正好在这时到的一轮在任何应答之前就被拒绝（`RuntimeClientError`，HTTP 424，“Received error (502) from runtime”）。平台模板的 Agent（`harness`、`zip_runtime`，不含 A2A）由后端先把同一轮再发——被拒后 1 秒发第一次，之后每次被拒后 2 秒，第一次被拒 30 秒之后不再开始新的一次——通常能答上，只是比平时晚 10–35 秒；这个信封是在这段时间里环境仍没来时剩下的结果，也是 BYOC 和 A2A 的 Agent 立即得到的结果 | `agent.runtime_starting`（503） | `{transient: true, sent_again}`——这一轮被再发了几次 |
| 其它（上表之外的 AWS 错误码、本地异常） | 流上是 `agent.turn_failed`（502）；同步入口仍是上面说的未处理 500 | `{error_type[, aws_error_code]}`——异常的类名 |

在流上，这个信封就是终止 `error` 事件的数据；对话记录里的 `error` 行和这一轮的事件日志都由它写出，
所以历史和重连看到的是同一句话。异常的原文只写一次，进后端日志（logger `launchpad.turn`，
WARNING：Agent、会话、错误码和原文——截到 600 字符，凭据键值对已遮蔽；`agent.turn_failed` 带堆栈）；
运行时自己的链路里也有，能读这段对话链路的人可以看到。

**传输层失败。** AWS 根本没有应答的调用不是 `ClientError`，上表看不到它；
botocore 传输层异常族有自己的处理器，同样**绝不会是裸 500**：超时（`ReadTimeoutError`、
`ConnectTimeoutError`——请求已发出、限时内无回应）为 **504 `aws.timeout`**；无法建立或被中断的连接
（`EndpointConnectionError`、`ConnectionClosedError`、`SSLError`、`ProxyConnectionError`、
`ResponseStreamingError`、`IncompleteReadError` 等）为 **502 `aws.unreachable`**。控制台与 `/v1`
的 `message` 都是固定句子（`AWS did not answer in time` / `AWS could not be reached`）——botocore
原文内嵌端点 URL，即运行时 ARN——`detail` 为 `{"error_type": "<botocore 类名>"}`，原文只进后端日志。
调用（invoke）遇到它时，调用方无法判断运行时是否已跑完这一轮（长轮次后的 504 通常意味着已跑完）：
请换新会话重试或读取历史。其他 `BotoCoreError`（`ParamValidationError`、`NoCredentialsError`）属于
编程/配置错误，仍是上文所述的未处理 500。

**无法继续翻页的列表。** 后端分页读取的每一个 AWS 列表都经过同一个循环（`core/paging.pages`）。
不带下一页令牌的一页就是最后一页；令牌只有是非空文本、且不同于刚刚发出的那个时才会被跟进，最多
10,000 页。其余情况——以及声称还有下一页却没给令牌的一页——为 **502 `aws.bad_response`**，
`detail` 为 `{"operation", "reason"}`（`token_not_text`、`token_repeated`、`token_missing`、
`too_many_pages`），而不是一个永不结束的请求。评估 worker 里也要跑的两个列表（制品桶里一个作业的对象、
一个会话的日志事件）用不了这个循环——worker 的 zip 里没有 `app` 包——各自按同样的三条规则判断；
在那里被拒绝是一个 `RuntimeError`，要这份列表的那一步随之失败。

## 健康检查 / Health

| 方法 | 路径 | 鉴权 | 响应 |
|---|---|---|---|
| `GET` | `/api/health` | 公开（无需会话） | `{status: "ok", version, region, build{sha, short, built_at, source, dist_sha}}`——`build` 为**本后端进程启动时所在的提交**：`sha` / `short`（8 位）/ `built_at`（ISO-8601 UTC）/ `source` 在进程启动时读取一次，重启之前不变——`scripts/host-update.sh` 每次更新都会重写 `data/build-info.json`，不重启后端的更新（`--no-restart`、有任务在跑、只改了 COA）也一样，此时仍在运行的进程不能报出新的提交。`source` = `env`（`LAUNCHPAD_BUILD_SHA` [+ `LAUNCHPAD_BUILD_AT`]）\| `file`（`data/build-info.json`，由 `scripts/host-update.sh` 第 7 步每次更新时写入）\| `dist_stamp`（`frontend/dist/.launchpad-build`，`built_at` 取其 mtime）；主机没有任何构建戳时各键均为 null。V2 控制台据此在顶栏下面的那一条里显示「构建 <short>」（每一页都有），演示视频的 `recorded_version`可直接与运行中的控制台核对。`dist_sha` 为当前**所服务的**控制台前端包的构建提交：取 dist 戳，否则取 `data/build-info.json` 的 `dist_built_from`，否则为 null（从不取环境变量 / HEAD 的 sha：`frontend/` 未变时 host-update 保留 `dist/`，仅后端更新时 `sha` 会变而前端包不变）。已打开的 V2 页面将其与自身编译进的 sha 比较，不一致时显示不阻塞的新版本横幅与「刷新」按钮（从不自动刷新）。这个「构建 <short>」标签显示**本页**前端包的 sha（仅开发服务器页面回退为部署的 sha），提示为「本页 … · 服务器 <dist_sha> · 部署的提交 <sha>，时间 <built_at>」，与横幅判定一致时标注「有新版本」。控制台（30 s 轮询）、nginx / NLB 目标组与 host-update 第 14 步均轮询此接口 |

## 控制台系统 Agent API——托管预置 / Console System Agents API

系统托管预置（见架构文档“系统托管预置”）只能在这里安装、修复与移除。读取不触达 AWS；
安装是显式、计费的操作员动作，走标准部署管道。

| 方法 | 路径 | 角色 | 结果 |
|---|---|---|---|
| `GET` | `/api/system-agents` | 成员 | `{workspace_id, presets[{key, name, label, description, method, update_available, status, requirements[{code, message}], name_collision, agent_id, agent_status, error, last_deploy_failed, job_id, deployment_id, deployment_status, version, release, release_error, installed_release, catalog_version{installed, current}, snapshot_behind, last_job, model_id, default_changed, operation, can_install, can_repair, can_uninstall, updated_at}]}`——每个预置的 `method` 都是 `zip_runtime`；`status ∈ configuration_required | not_installed | deploying | uninstalling | active | failed`；`model_id` 是已安装 spec 指定的模型——上次安装/修复时 `agent_default` 模型角色的取值（未安装时为 `null`）——`default_changed`在已安装预置的模型不是该角色当前解析结果时为 true；`catalog_version.installed` 是最新一次**未失败**部署固定的模型目录版本（尚无时为 `null`；失败的重新发布所固定的版本不计），`snapshot_behind`在该版本旧于台账的目录戳时为 true——与模型提供方页面的 `preset_snapshot_behind` 横幅是同一判定；`update_available` 在已安装版本出自与本构建不同的模板版本时为 true；`operation` 在拆除任务持有该行时为 `{kind: uninstall, job_id, job_status, attempt, error, retryable}`，否则为 `null`；条件代码 `bootstrap_not_ready | missing_artifacts_bucket | missing_execution_role | per_agent_roles_disabled`；仅读台账 |
| `POST` | `/api/system-agents/{key}/install` | 管理员 | 必需的 JSON 请求体 `{force?}`（`{}` = 安装，或修复；其他任何成员 → 在创建任何行、任务或 AWS 调用之前返回 `422`——预置 spec 的任何部分都无法从请求触达）→ 有任务在进行时 `202 {agent, job_id, deployment_id, created, changed, preset}`（对部署中的预置修复返回其已有任务，`changed: false`；竞争的首次安装返回胜出者的任务；修复以带行版本条件的声明对该行判定，行变化后重新判定，三次之后返回 `409 system_agent.conflict`），运行中的预置已一致时 `200` 并带上次任务的 id——`snapshot_behind` 为 true 的运行中预置绝不算“已一致”：`{}` 像 `force` 一样重新发布（`202`，任务载荷 `repair_reason: "catalog snapshot behind v<installed> < v<current>"`）；`default_changed` 为 true 的预置同理：`{}` 从 `agent_default` 角色重新解析 `model_id` 并重新发布（`202`，`repair_reason: "model default changed <old> -> <new>"`）；`force: true` 在服务端比较的内容都没有变化时重新发布（部署失败后的重试）。目录推导出的 spec 当前无效——`agent_default` 角色没有模型——时返回 `422 system_agent.not_publishable {errors, preset}`，不写入任何内容 |
| `DELETE` | `/api/system-agents/{key}` | 管理员 | `202 {agent, job_id, operation: uninstall, attempt, started, preset}`——在一次提交中声明该行（`uninstalling`，乐观条件更新）并排入拆除任务；同时到达的请求共享一个任务（落败方 `started: false`）；独占（按 Agent 的建议锁，单主机）且带围栏的 worker 核实 Runtime 与专用角色均已消失之前（任务上有含精确资源 ID 的逐步 `progress`，仅在已核实时继承到下一次尝试）该行保留身份；拆除失败则进入第 N+1 次尝试；部署进行中返回 `409 agent.deploy_in_progress`。当一个状态尚未终结的 Runtime 金丝雀仍以该预置为 arm 时返回 `409 agent.in_use {canaries}`（创建路由拒绝预置作为 arm，所以只有仍然点着预置的金丝雀行会触发）——先结束金丝雀再卸载 |

`GET /api/system-agents` 另外报告 `release`（本构建对该预置的发布版本 `{version, digest, tag}`，不可用时为
`null`）、`release_error`（`release` 为 `null` 的原因——本构建无法读取该预置的模板；可用时为
`null`）、`installed_release`（已存 spec 钉住的标签）与 `version`（当前 Runtime 版本）。在这样的构建上
`POST /api/system-agents/{key}/install` 返回
`409 system_agent.bundle_invalid {preset_key, version, reason}`，携带同一条消息，
且发生在任何行、任务或 AWS 调用之前——绝不会是 500。

`GET /api/system-agents[].last_job` 另外携带 `trigger`（`auto` = 主机的自动修复巡检，`null` = 卡片或
API 操作）与 `repair_reason`：主机会在**所有** Workspace 中自行重新发布每个 `_repair`
判定为落后的已安装、运行中预置——启动后 60 秒，以及最后一次影响目录或模型角色的注册表写入后 180 秒
（去抖），逐个声明并部署，上次重新发布失败的预置留给管理员处理（`system_presets_auto_repair`，
model-registry.md §9）；预置面板把运行中任务为
`trigger: auto` 的 `deploying` 卡片显示为「自动修复中」。

Registry 记录（`GET /api/registry/records[/{id}]`、搜索、action/update/reimport 的响应）不携带 `system`
成员：没有任何记录因预置而受平台保护。以平台示例技能的名称（`expense-report-writer`）进行普通 Skill 注册/导入，对所有调用方返回 `409 registry.sample_name_reserved`（由默认同步注册）；在名称检查与占用之间出现的同名记录返回 `409 registry.name_exists` 且不上传任何文件——记录在任何文件上传之前先被占用。技能的文件每写一次内容就放在一个新的前缀下（`skills/_v/<id>/<名>/`，即记录定义里的 `path`）：注册、导入、编辑、重新导入各写一个新版本，从不写进已有的前缀。每条记录还携带创建者——`created_by`（`users.id`；Gateway 导入、`sync-defaults` 和配置管理员为 `null`；部署登记的 A2A 记录带它的 Agent 的创建者）与 `created_by_name`——在 `POST /api/registry/records` / `POST …/skills/import` 时写入；`PUT`、`POST …/reimport` 与 `DELETE` 仅限创建者或管理员（`403 registry.forbidden {created_by, created_by_name, record_id, action}`，`null` 创建者视为管理员的记录），读取对所有成员开放（users-and-ownership.md §8）。`POST /api/registry/records/{id}/action`（`{action: submit | approve | publish | reject | disable}`）：能看到该记录的任何成员都可以 `submit`；`approve`、`publish`、`reject` 与 `disable` 是管理员的决定——成员调用时在可见性检查与任何后端调用之前返回 `403 registry.approval_admin_only {action}`（隐藏、可见与不存在的记录返回相同结果），状态不会改变。请求体带 `version`——调用方读到的记录版本（控制台带的是页面上显示的那一个）：此后内容被写过的记录返回 `409 registry.record_changed {record_id, expected_version, record_version}`，状态不动，所以决定针对的是读到的那份内容；决定写入的同时落下的内容修改也是这个回答。对技能记录做 `approve` / `publish` 时 `version` 必填（`400 registry.version_required {action, record_id}`），其他情况可以不带。写内容的请求（带 `url` / `skill_md` / `staging_id` 的 `PUT`、`POST …/reimport`）以它读到的那条记录为条件：被另一次写入抢先的那一次返回 `409 registry.record_changed`，什么都不写。平台自有记录（共享 Gateway 的 Target、`sync-defaults`、示例技能）在各自路径内由 `system` 执行者批准。平台 Target 记录指服务器 URL 为本 Workspace 的 Gateway **且**没有任何账户创建的记录；`system` 对齐绝不接管成员创建的记录，导入时把它报告为 `registry.name_held`。示例技能遵循同样的来源规则：只有没有创建者的记录才属于平台。`POST /api/registry/records` 与 `PUT …/{id}` 拒绝等于本 Workspace 平台 Gateway URL 的 MCP `url`（忽略协议与主机大小写、末尾斜杠及查询串），对所有调用方返回 `422 registry.platform_gateway_url_reserved`——这类记录只来自导入路径。

错误码：`system_agent.unknown`（404）、`system_agent.workspace_not_ready`（409，
`detail.requirements[{code, message}]`）、`system_agent.name_collision`（409，普通 Agent
占用保留名称——绝不接管）、`system_agent.not_installed`（卸载不存在的预置时 404）、
`system_agent.uninstalling`（拆除任务持有该行或上次尝试失败时，安装/修复返回 409，
`detail.job_id/job_status/error`）、`system_agent.bundle_invalid`（409）、`system_agent.not_publishable`（422）、
`system_agent.conflict`（409）、`agent.deploy_in_progress`（部署中卸载时 409）。普通 Agent 路由上，预置在任何 AWS 调用之前返回
`agent.system_managed`（403，`detail.action ∈ redeploy | delete | convert |
canary | promote | …`，`detail.maintenance_route`）；运行时金丝雀的 action 路由对引用预置的
记录返回同样的错误；`DELETE /api/knowledge-bases/{kb_id}` 在预置的已存 spec 挂载该知识库时返回
`kb.attached_to_system_agent`（409，`detail.agents`），无论是否 `force`（本构建定义的预置都不挂载知识库）；用保留名称
`POST /api/agents` 返回 `agent.name_reserved`（422，`detail {name, reserved_for}`——预置名、其基础名及所有 `<基础名>-<后缀>`，如 `launchpad-eval-worker`，`docs/cn/interfaces/agents.md` §3）。**创建期校验。**`POST /api/agents`、每次重新发布
（`POST /api/agents/{id}/redeploy`、推荐采纳）都会先按方式的声明域校验规格——
即该方式 generate 阶段能渲染什么（`deployer.pipeline.MethodCapabilities`，由
`GET /api/capabilities.methods` 下发）——**在任何 Agent 行、任务或 AWS 调用之前**：
`422 agent.method_unsupported {method, field, value, supported}` 对应内置工具
（`field: tools.builtin`）、该方式任何通道都不渲染的工具类型（`tools.type`，例如 `zip_runtime`
上未认证的 `mcp`）、代理模式（`tools.auth.mode`）、原生工具、协议、记忆、知识库、byoc 制品种类，
以及不在本环境账号/区域内的容器镜像（`byoc.image_uri`）；当环境缺少部署首阶段就需要的资源时
（`artifacts_bucket`；网关工具还需 `gateway_id`）返回 `409 workspace.resource_missing
{resource, how_to_fix}`。当规格引用了本环境不存在的行时返回 `422 agent.reference_missing {field, value, kind, how_to_fix}`
（`knowledge_bases[].kb_id` → `kind: knowledge_base`——否则一个虚构的 id 会部署为 ACTIVE
并在首次检索时失败；被隔离模式隐藏的知识库仍先返回 404 `kb.not_found`）。`skills[]` 里不在本环境
制品桶中的路径得到同样的回答，`kind: skill`；本环境的资产目录里没有哪条技能记录对应的
资产目录技能路径也是这个回答。**Agent 只能挂已批准（APPROVED）的资产目录技能**：
路径对应的记录处于其他任何状态——DRAFT、PENDING_APPROVAL、REJECTED、
DEPRECATED——时返回 `422 agent.skill_not_approved {field: skills, value, kind: skill, skill,
status, record_id, decided_by: administrator, how_to_fix}`，对管理员和成员一样，不写入任何
内容，也不启动作业。每次发布都检查整个列表（本路由、重新发布、接受或修订一条优化建议、
`POST /api/runtime-canaries`），所以挂上之后才离开 APPROVED 的技能在这个 Agent 下一次发布时
被拒绝；已经部署的 Agent 不受影响。**存下来的规格钉在被批准的那份内容上**：资产目录技能的
那一项会被换成这次发布时已批准记录的 `path`，不管请求里写的是哪个版本；一个版本的文件
写好之后不再被写，所以已部署的 Agent 读到的技能内容只在它下一次发布时才变，变成那时
已批准的版本。回答里的 `agent.spec.skills` 是钉住之后的路径。不建记录直接挂载的技能文件
（`agent-skills/<id>/<名>/`）没有审批，不在这条规则之内（`cn/interfaces/registry-backend.md`，
“What an agent may attach”）。技能路径只有三种形状——`s3://<制品桶>/skills/_v/<16 位十六进制>/<名>/`
（资产目录里技能记录的 `path`，文件的一个版本）、`s3://<制品桶>/skills/<名>/`（记录的 `path`
是不带版本的前缀）或 `s3://<制品桶>/agent-skills/<id>/<名>/`（`POST
/api/agent-skills/import` 返回的 `path`）；其他任何字符串——通配符、别的前缀、只有桶名——都是
schema 422。`requirements[]` 的每个条目是写在一行里的**一条**固定版本的依赖，只有
`name==version` 一种写法（可带 extras 和环境标记）：换行、选项（`-r`、`--index-url`）、`$`、反斜杠、
注释或直接引用（`name @ <网址>`——wheel 的网址、VCS 引用、路径；平台只从自己的包索引安装）都是
schema 422。
`agent.builtin_unsupported` 在线上保留为别名：`tools.builtin` 的拒绝会在
`detail.legacy_code` 中携带它。成员提供的、会被模板嵌入的任何文本（提示词、描述、名称）中出现
`__LAUNCHPAD_` 子串会被 schema 以 422 拒绝并标明字段；`container_source` 制品需要环境的
`codebuild_project`（409 `workspace.resource_missing`，与 `gateway_id` 同理）。两个内置工具（`code-interpreter`、`browser`）在 Harness
上均可渲染；每种方式的权威列表是 `GET /api/capabilities.methods[m].builtin_tools`（同时镜像为
`GET /api/tools` 内置工具行的 `methods` 字段）。契约：`docs/cn/interfaces/testing.md` §6。`POST /api/agents` 与
`POST /api/agents/{id}/redeploy` 的请求体是 `AgentSpecRequest`：未知的顶层键
（`frobnicate`、`system_key`、`owner` 等）返回 `422 validation.invalid_request`，`detail[].loc`
指明该键（`extra_forbidden`），与 `OnlineConfigPatch` / `UserPatch` 一致；`created_by` /
`created_by_name` 保留各自的说明——仍是 `422 validation.invalid_request`，`detail[].msg` 带
`created_by: the creator is recorded by the server and cannot be set by the client`（此路由
从不返回 `validation.creator_not_settable`，那是调用 `creators.reject_client_creator` 的字典请求体路由的码）。
从台账读回的规格容忍已经不是参数的键。
`POST /api/agents/{id}/redeploy` 以编辑后的规格重新发布（名称与方式不可变→ `400 agent.redeploy_immutable`）：
返回 `202 {agent, job_id, deployment_id}`（与 `POST /api/agents` 同形），并在更新模式任务运行期间把该行翻为
`deploying`——期间 Chat 返回 `409 agent.not_active`，重新发布 / 入站认证 / 删除返回 `409 agent.deploy_in_progress`；这几分钟里 Agent 的投影带 `redeploying: true`（首次部署为 `false`，由任务的模式区分），对话页据此把它留在选择器里、写明暂时不能对话，并每隔几秒再问一次直到它回到 `active`；该 Agent 上有 `running` 的 Runtime 金丝雀时，重新发布返回 `409 agent.in_use {canaries: [{id, name, status, stage}]}`——与删除相同的信封，成员与管理员一致，不写入任何内容；先用 `cleanup` / `rollback` / `complete` 结束金丝雀（`docs/cn/interfaces/agents.md` §1.1）；
上一版本继续提供服务。`failed` 的 Agent（尚无在线版本）以同样方式重新发布（冷重新发布：deploy 阶段退回 Create；
失败则再次标为 `failed`）。已有在线版本的 Agent 更新失败时留在 `active`、继续以上一版本服务，投影带
`last_deploy_failed: true` / `last_deploy_error`（`docs/cn/interfaces/agents.md` §4）。
`DELETE /api/agents/{id}` 返回 200 时在同一次提交中把该行标为 `deleted` 并释放其名称占用，因此同名的
`POST /api/agents` 再次返回 202（新 id；`409 agent.name_exists` 只针对未删除的行——agents.md §4.4）。
`DELETE /api/agents/{id}` 在该 Agent 的部署任务仍为 `queued` / `running` 时返回
`409 agent.deploy_in_progress {job_id, stage, job_status}`（成员与管理员一致，无 force；
等任务成功或失败后再删除）；在一个状态尚未终结（`running`）的 Runtime 金丝雀以它为 champion 或
challenger 时返回 `409 agent.in_use {canaries: [{id, name, status, stage}]}`（成员与管理员
一致，无 force；`completed` / `rolled_back` / `cleaned` 的金丝雀不会阻止；先用 `cleanup` / `rollback` /
`complete` 结束金丝雀再删除）。两项守卫都在任何
AWS 调用之前判定，且不触碰该行、名称占用与金丝雀（`docs/cn/interfaces/agents.md` §1、§1.1）。
`DELETE /api/agents/{id}` 的结果 `{deleted, agent_id, aws_resource_deleted, removed[], skipped[],
failed[], failed_detail{}, steps[]}` 中只有确实存在过的资源才计入 `removed`：部署从未
到达 provision 的 Agent 返回 `aws_resource_deleted: false`，`runtime` 与 `execution_role` 列在
`skipped`（原因见 `steps[].detail`），不写成 "deleted"。package 阶段留在本机的
`data/builds/<name>` 暂存目录是又一个残留步骤 `build_dir`（位于 `registry_record` 与 `log_groups` 之间；
`deleted` 带字节数，不存在时 `skipped`，主机拒绝删除时 `failed` 带原因——绝不阻塞删除）。调用 `DeleteAgentRuntime` 之前先读回
Runtime——已不存在则 `runtime` 记为 `skipped`（"already gone"），台账行照常删除；控制面对已不存在 id 的删除
返回的 `AccessDeniedException` 会再读一次，Runtime 已消失则按已删除处理——只有 Runtime 仍在时的 AccessDenied
才返回 `403 aws.access_denied`。每个 Agent 投影都带
`system: {managed, key, label, version, protected_actions} | null`（`version` = 已存 spec 钉住的模板版本）。
`AgentSpec.allowed_tools`（仅 Harness）接受 1–64 字符、匹配 `*|@?name(/tool)?` 的条目。
该 Agent 上有进行中（`queued` / `invoking` / `waiting` / `evaluating`）的评估运行时，删除同样返回 `409 agent.in_use`，`detail.runs: [{id, name, status}]` 列出这些运行（`detail.canaries` 与 `detail.runs` 总是同时存在，可为空）；先停止运行或等其结束再删除（`docs/cn/interfaces/agents.md` §1.3）。运行的 worker 在调度时会重新读取 Agent：Agent 已删除则运行以 `agent.not_found` 失败，不记录任何版本。

## 控制台“生成评估方案”向导 API——`/api/eval/plan-sources` / Console Evaluation-plan Wizard API

“生成评估方案”（评估中心第二项；Agent 详情页另有直达入口）：选一个 Agent → 模型起草测试场景和评估器建议 →
平台把它们整理成计划 → 本人修改并确认 → 一次建出数据集和评估器。一个**来源（source）**就是为某个 Agent
做的一次生成；经审阅的计划版本和建出资产的操作都挂在它下面。

**谁能用。** 每条写路由都要求 `eval.run`；读路由按评估中心的读规则（`eval.run` 或 `agents.deploy`）——否则 403 `auth.permission_required`。一个来源属于发起它的人：
本人和管理员可以读、可以操作；其他人一律 `404 eval_plan.source_not_found`，`shared` 和 `isolated`
环境都一样（草稿可能引用创建人自己的对话）。由计划建出来的数据集和评估器是普通的环境资源，按平常的可见范围；
点创建之前本人要确认这一点。所选 Agent 必须是调用者看得见的（`404 agent.not_found`），不能是平台预设
（`422 eval_plan.system_agent`）；作为参考的对话必须是调用者本人与该 Agent 的对话（管理员可选任何人的）——
否则 `404 eval_plan.seed_session_not_found`。所有路由都限定在当前环境。

**生成**是控制台后端的一个后台任务：`collect`（Agent 的存量规格、其运行时工具名的快照、所选对话的文本——
只读账本，并按创建人账号此刻的身份再判一次：已不属于创建人可读范围的对话不读并留备注；创建人账号已停用则
这次生成失败，`eval_plan.creator_inactive`）→ `generate`（经后端唯一的模型构造入口，以调用者的身份调用一次 `agent_default` 模型角色）→
`validate`（回答必须通过来源契约和“起草成计划后会遇到的检查”；不合格的回答连同错误退回模型重试一次）→
`draft`（平台起草第一个计划版本）。每人每个环境同时只能有一次生成（`409 eval_plan.generation_in_progress`）。
重启会把没跑完的生成标为失败并写明原因；此时什么都没建，本人重新发起即可。生成的每个场景都标
`review_required`——逐个确认、改写或阻止之前不能创建——期望回答可以留空。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/eval/plan-sources?agent_id=&limit=&offset=` | `{sources[…], total}`——调用者自己的生成（管理员：所有人的），新的在前，每行带 `plans` / `operations` 计数 |
| `POST` | `/api/eval/plan-sources` | 请求体 `{agent_id, should_do?, must_not?, language?: zh\|en, session_ids?[≤5]}`（两段要求各 ≤ 2000 字符；未知字段 422）→ `202 {source}`（`queued`） |
| `GET` | `/api/eval/plan-sources/{id}` | `{source}`——任务到哪一步、为什么失败、产出了什么 |
| `POST` | `/api/eval/plan-sources/{id}/generate` | 在同一行上重新发起一次**失败的**生成 → `202 {source}`；否则 `409 eval_plan.generation_not_failed` |
| `DELETE` | `/api/eval/plan-sources/{id}` | 丢弃一次生成及其计划草稿 → `{ok: true}`；生成中 `409 eval_plan.generation_in_progress`；已有未清理的操作 `409 eval_plan.source_in_use` |
| `GET` | `/api/eval/plan-sources/{id}/plan` | `{source, golden_tests[…], plans[…], operations[…], disclosure}`——只读账本 |
| `POST` | `…/plan/prepare` | 按来源重新起草一份平台草稿（当前草稿的修改不带过去）→ `201 {plan, …}`；生成未完成时 `409 eval_plan.source_not_ready` |
| `PUT` | `…/plan` | 请求体 `{content}`（计划契约；`content.source_revision` 指明来源版本）→ `{plan, …}`——一个**新**版本，`draft` 或带 `validation_errors` 的 `invalid`（不会被自动修正）；超过 160 000 字节 `413 eval_plan.evaluation_plan_too_large` |
| `POST` | `…/plan/materialize` | 请求体 `{plan_revision, plan_hash, acknowledge_disclosure: true}` → 本次调用原子地认领了计划（仍是草稿、哈希一致、是最新版本；已启动 worker）时 `202 {operation, started: true}`；重复或并发请求 `200 … started: false`（同一个操作）。`422 eval_plan.disclosure_required`、`409 eval_plan.evaluation_plan_stale`、`409 eval_plan.evaluation_plan_not_approvable`（无效 / 已被取代）、`409 eval_plan.evaluation_plan_invalid`、`409 eval_plan.workspace_not_ready`、`409 eval_plan.evaluation_plan_name_taken`、`422 model.not_allowed` / `models.model_not_visible`（评审模型）；调用者和环境身份在认领事务内从数据库重新解析，并钉在操作上 |
| `GET` | `…/plan/operations/{operation_id}` | `{operation}`——只读账本，不调用 AWS |
| `POST` | `…/plan/operations/{operation_id}/retry` | `{operation, started}`——从持久化的意图继续一个 `partial` / `failed` 的操作；5 次之后 `409 eval_plan.evaluation_assets_exhausted`；worker 还在跑时 `409 eval_plan.evaluation_assets_running` |
| `DELETE` | `…/plan/operations/{operation_id}/assets` | `{operation}`——只删除身份仍然吻合的、本操作自己建的东西（先删评估器行；某个代码评估器链上已没有自有评估器时才删它的函数 / 日志组 / 角色）；数据集保留；`409 eval_plan.evaluation_assets_running`；创建人的授权或环境身份变了 `409 eval_plan.evaluation_assets_stopped` |

写请求体超过 512 000 字节时在接收过程中即拒绝（`413 eval_plan.request_too_large`）。

来源：`{id, agent_id, agent_name, agent_method, created_by, created_by_name,
requirements{should_do, must_not, language}, seed_sessions[{session_id, turns}]（只有 id 和轮数，
绝不含对话文本）, revision（这是该 Agent 的第几次生成）, content_hash | null, status:
queued|generating|ready|failed, stage: collect|generate|validate|draft, stages[], attempts,
max_attempts（2）, model_id, error, error_code（`eval_plan.generation_invalid` |
`…generation_interrupted` | `…agent_gone` | `…generation_error` | 模型拒绝码）,
error_details[{code, params, message}]（没通过的地方）, notes[]（平台自动处理的地方：Agent 没有的工具名、
不在候选清单里的评估器）, summary, golden_tests（条数）, evaluator_recommendations（条数）,
tool_catalog{open, names, patterns} | null, created_at, updated_at}`。

计划：`{id, source_id, source_revision, source_content_hash, revision, origin:
platform|member, status: draft|invalid|approved|superseded, content, content_hash,
validation_errors[], validation_error_details[], note_details{evaluators, recommendations,
scenarios}, summary{…} | null, created_by, created_at, operation_id}`。操作：`{id, source_id,
plan_id, plan_revision, plan_hash, source_revision, approved_by, account_id, region,
pinned{…}, status: queued|running|succeeded|partial|failed|cleaning|cleaned, attempts,
max_attempts, dataset_id, error, resources[{kind: dataset|lambda_role|log_group|
lambda_function|evaluator|existing, key, plan_key?, code_group?, name, status, …}],
created_at, updated_at, running, requires_new_plan（恒为 false）}`。

云账户号只给管理员：对方案的所有者，操作里 `account_id` 为 null、`pinned` 为 `{}`，
`resources[].result`、`resources[].error` 和 `error` 里的每个 ARN 都只留资源的名字
（`function:<名字>:<版本>`、`role/<名字>`；`evaluation/cloud_names.py`）。
`GET /api/eval/evaluators/{id}` 对代码评估器的 `lambda_arn` 用同一条规则：可以编辑这个评估器的人
（创建人、管理员）拿到 ARN，其他人拿到函数的名字。生成的测试（`golden_tests[]`）可以带
`earlier_messages[]`，即同一场对话里 `input` 之前用户说过的话；平台起草时把它们作为同一个场景里靠前的几轮。

> **落地方式。** 评估器成为 `eval_evaluators` 行，数据集是绑定到该 Agent 的账本行；
> **代码**评估器的 Lambda（`launchpad-evalfn-*`，独立角色 + 日志组 + 一个已发布版本，运行经审阅的静态处理程序）
> 只有在 `Settings.eval_code_evaluators_enabled` 打开时才创建——否则代码链和代码评估器记为 `skipped`，
> 操作仍然成功。每个代码评估器有自己的单规则包和资源链（`code_group`）。

## 控制台 Registry API——实时名片 / Console Registry API: live agent card

`GET /api/registry/records/{record_id}/live-agent-card` 是 Registry 抽屉「AGENT 名片」区块中「实时名片」按钮背后的读取：
该记录背后的运行时*此刻*实际提供的 A2A 名片，与记录在部署时存储的名片并列展示。这是一次按需的数据面调用（`GetAgentCard`），
只在操作者点击时发起——打开抽屉不会触发——且不落任何状态。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/registry/records/{record_id}/live-agent-card` | `{agent_id, runtime_arn, status_code, card, diff}`——`card` 是运行时提供的 JSON 文档（`GetAgentCard.agentCard`，即 A2A 客户端在 `/.well-known/agent-card.json` 读到的内容），`status_code` 为 `GetAgentCard.statusCode`；`diff` = `{identical, fields[{field, record, live}], skills_only_in_live[], skills_only_in_record[]}`，将 `name`/`url`/`version`/`protocolVersion` 与技能 id 集合同记录的 `descriptors.a2a.agentCard.inlineContent` 比较（描述、capabilities 与平台 `metadata` 块不参与比较）。路由在服务端完成 记录 → 账本 Agent（`Agent.registry_record_id`，同 workspace，未删除）→ `Agent.arn` 的解析；浏览器从不提供 ARN。不发送 `runtimeSessionId`；AWS 为提供名片而打开的会话随即以 `StopRuntimeSession` 结束，失败时仅记录日志，名片仍会返回 |

错误码（均在调用 AWS 之前由账本判定）：`registry.record_not_deployed`（404，没有 Launchpad Agent 拥有该记录）、
`registry.record_not_a2a`（409，Agent 的 `spec.protocol` 不是 `a2a`）、`registry.agent_not_ready`（409，Agent 不处于
`active` 或尚无运行时 ARN）。数据面 `ClientError` 映射为标准 4xx 信封（`aws.not_found`、`aws.access_denied`、
`aws.throttled` 等）；没有映射的运行时侧失败（`RuntimeClientError`）为 `registry.live_card_failed`（502），并带
`detail.aws_error_code`——绝不会是裸 500。这次调用在控制台角色的 `bedrock-agentcore:*` 之内。

## 控制台 Registry API——消费者视图 / Console Registry API: consumer view

Registry 页面从两个侧面展示同一个注册中心。**发布者列表**（`GET /api/registry/records`）是运维者管理的全集：该 workspace 所有状态的全部记录。**消费者视图**（`?view=discoverable`）则是提供给消费者或 Agent 的记录：状态为 `APPROVED` 的那些。两者都从账本读取，这个构建的注册中心记录就存在账本里。出现在前者而不在后者中的记录，就是尚未经批准对外暴露的记录；两份列表都拿到后，控制台会给它们打上「不可发现」标签。只读，不落任何数据。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/registry/records/counts` | `{pending, approved, draft, rejected, deprecated, total}`——发布者列表的分状态计数：用于 Registry 页面的状态标签页，以及侧边栏「注册中心」入口上的待审批角标（仅管理员可见，为 0 时隐藏；路由切换时以及批准／驳回／提交／删除之后重新读取，不轮询）。MEMBER，按 workspace 划分，可见性与 `GET /api/registry/records` 相同：隔离模式下，成员的计数不包含对其隐藏的 Agent 的 A2A 记录。服务端对一次 `list_records` 读取计数（不做逐条投影，不返回载荷）；`total` 也计入五个分类之外的状态 |
| `GET` | `/api/registry/records/discoverable?type=` | `{records[{record_id, name, display_name, description, type, descriptor_types[], status, status_reason, version, created_at, updated_at}], count}`——该 workspace 中状态为 `APPROVED` 的记录，按名称排序，一次账本查询（`LocalRegistryBackend.list_discoverable_records`）；隔离模式下，成员的列表不包含对其隐藏的 Agent 的 A2A 记录；可选的 `type` 收窄到一种记录类型，接受平台名（`A2A`/`MCP`/`AGENT_SKILLS`）或 GA 名（`agent`/`mcp`/`skill`）；行内的 `type` 始终是平台名。摘要从不包含 `descriptors`——需要载荷时读取 `GET /api/registry/records/{record_id}`。`count` 为行数 |

错误码：`registry.bad_type`（422，未知的 `type`）、`feature.unavailable`（503，未注册 Registry 后端）。路由策略为 MEMBER，与其他 Registry 读接口一致。

**删除技能记录会一并删除其文件。**`DELETE /api/registry/records/{record_id}` 作用于
AGENT_SKILLS 记录时，先删除记录行，再删除 artifacts 桶中它指向的前缀（记录的 `path`：最后一次写内容时上传的那个版本）下的当前对象——除非仍有其他记录或
存活 Agent 的 `spec.skills` 引用该前缀，此时文件保留，`objects.kept_for` 列出持有者。清理为尽力而为（`objects: {objects_deleted, prefix, kept_for?, error?}`）；开启版本控制的
桶中，非当前版本遵循桶的生命周期规则。被拒绝删除的对象同样算作 S3 失败：清理经由唯一的
上报型删除器（`services/s3_sweep.py`——分批 `DeleteObjects` 并读取其 `Errors[]`），因此无论 `DeleteObjects` 抛错，
还是 200 应答中被 S3 拒绝的 key，都回答 `objects_deleted: false` 并附带脱敏的 `error`（`ClientError: AccessDenied
(DeleteObjects)` / `1 of 1 objects refused (AccessDenied)`——只有类型、错误码、操作，绝不带 S3 消息）；
`objects_deleted: true` 表示列出的每个对象都已删除。

## 控制台 Registry API——导入 Gateway Target / Console Registry API: Import Gateway targets

Registry →「导入 Gateway Target」打开一个对话框，背后是这两条路由：选择一个已接入的 Gateway（治理清单，平台 Gateway 排第一）、勾选 Target（默认全选）、导入、逐条查看结果。平台 Gateway 沿用 `sync-defaults` 的语义（实时 `tools/list`、由 `system` 即时批准、卡在草稿／待审批的记录被对齐）——**仅限管理员发起的请求**；成员导入平台 Gateway 时只创建新记录并提交审批（PENDING_APPROVAL，之后由管理员决定），不对齐任何记录；响应中的 `auto_approved` 说明属于哪种情况。其他 Gateway 走成员导入（创建并提交，PENDING_APPROVAL，由管理员批准）。细节见 [docs/cn/interfaces/registry-backend.md](cn/interfaces/registry-backend.md#import-gateway-targets--selective-gateway--mcp-record-import)。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/registry/import-gateway/preview` | `{gateways[{gateway_id, name, gateway_arn, gateway_url, auth, auth_warning, platform, live_error, will_approve, member_submissions_to_approve, targets[{target_id, target, target_status, tools, tool_source, record_id, status, imported, held, held_by, endpoint, endpoint_kind, origin, will_approve}]}]}`——只读；`auth` ∈ `aws_iam \| none \| oauth \| unmapped`，授权方式没有 Launchpad 托管凭证时给出 `auth_warning`；`tool_source` ∈ `live \| schema \| none`；`record_id`/`status` 为已占用该 Target 名称的记录，属于本 Gateway 时 `imported`，被其他服务器占用时 `held`（导入将拒绝）；`held` 时 `held_by`说明占用者，否则为 `null`——`{record_id, name, status, origin, gateway_id?, gateway_name?}`：占用记录的服务器 URL 是同一清单中某个 Gateway 时 `origin: gateway`（附其 id 与名称，不额外调用 AWS），成员注册的外部 MCP 服务器则为 `member`。`endpoint` 为 Target 指向的端点，取自已列出的清单，不额外调用 AWS。它是 MCP 服务器 URL、Lambda 函数 ARN、API Gateway 的 `restApiId/stage`，仅有 schema 的 Target 为 `null`。`endpoint_kind` 为 `targetConfiguration` 的成员名。`origin` 针对本 Gateway 自己的记录：因成员的同步 / 导入只提交了它而处于 PENDING_APPROVAL 时为 `member`，否则为 `platform`，没有此类记录时为 `null`。调用者的导入会批准该 DRAFT / PENDING_APPROVAL 记录时 `will_approve` 为 true，这只发生在管理员导入平台 Gateway 时。Gateway 级的 `will_approve` / `member_submissions_to_approve` 统计所有 Target 中的这类行 |
| `POST` | `/api/registry/import-gateway` | 请求体 `{gateway_id?, target_ids?, refresh?}`（省略 `gateway_id` = 平台 Gateway，省略 `target_ids` = 全部 Target）→ `{gateway_id, gateway_name, gateway_arn, auth, platform, live_error, results[{name, target, target_id, gateway_id, record_id, created, reconciled, refreshed?, status, tool_source, auth_warning?, error?, error_code?, held_by?}]}`——每个 Target 一条：已创建／已导入过（`created: false`）／已对齐／失败（`error`，`error_code: registry.name_held`，并带同样的 `held_by`——此处只按 URL 识别平台 Gateway 与本次请求的 Gateway，平台 Gateway 以其 id 作名称）。幂等；绝不产生重复或覆盖。带 `refresh: true`（仅限管理员，成员的请求是 403 `registry.refresh_admin_only`）时，本次导入自己的记录如果工具清单与 Gateway 现在列出的不一致，就改写它，并按该 Gateway 新记录的规矩重新走审批（平台 Gateway：由 `system` 批准；其他 Gateway：PENDING_APPROVAL，等管理员批准），`refreshed` 说明改写了没有；REJECTED／DEPRECATED 的记录（`registry.not_refreshable`）和读不到的工具清单（`registry.refresh_unavailable`）是失败项，记录不动。记录携带 `descriptors.mcp.gateway = {gateway_id, gateway_arn, auth, runtime_tools[, auth_note]}` |
| `POST` | `/api/registry/sync-defaults` | `{results[{name, type, record_id, created, reconciled, status}], auto_approved}`——整个平台 Gateway 的导入（全部 Target + 示例技能）。只有主机初始化（`make bootstrap`、Workspace 初始化作业）与管理员调用会自动批准——新 Target 记录由 `system` 批准、卡住的草稿／待审批平台记录被对齐、成员调用只创建新记录并**提交**给管理员审批（PENDING_APPROVAL），不对齐任何记录；`auto_approved: false`。示例技能无论由谁触发都遵循自己的规则：新记录提交给管理员审批；技能包版本变化时，已批准的平台记录由 `system` 重新批准，因为其文件来自仓库本身；仍在审批中的记录重新提交。成员以示例技能名称创建的技能绝不会被刷新或批准，其结果行带 `name_held: true`（技能结果行另有 `updated`、`removed_duplicates`）。成员可以向平台 Gateway 添加 Target（身份 → Gateway Target），因此成员发起的同步不能直接发布它们。成员运行留下的待审批平台记录会在之后的管理员同步／导入或主机初始化时被批准；管理员也可以先在「待审批」标签页中逐条批准或驳回 |

错误码：`registry.gateway_target_not_found`（404，`detail.target_ids`，写入前即返回）、`governance.gateway_not_found`（404）、`gateway.not_bootstrapped`（503，没有平台 Gateway 且未传 `gateway_id`）、`feature.unavailable`（503，未注册 Registry 后端）。

## 控制台治理 API / Console Governance API

以下 `/api` 路由支撑需要鉴权的控制台，不属于公开的 `/v1` Agent 调用契约。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/tools` | 工具目录 → `{gateway_url, gateway_error, tools[]}`：共享 Gateway 的实时 MCP 工具（`source: gateway`，`target`），其后是内置工具行（`source: builtin`：`code-interpreter`、`browser`），每个内置工具带 `methods: string[]`——会渲染它的部署方式（`["harness"]`；未列出的方式在创建时返回 `422 agent.builtin_unsupported`）。`?refresh=true` 绕过 60 秒的 Gateway 缓存 |
| `GET` | `/api/governance/gateways` | `gateways`：本环境的 MCP 网关（部署时建的那一个和管理员纳管的，每个 `managed: true`，`origin: environment \| adopted`）。`unmanaged_gateways`：云账户里其他的 MCP 网关，只发给管理员，成员拿到的是空列表 |
| `GET` | `/api/governance/gateways/{id}` | 目标（每个带 `kind: {protocol, variant}`）、actions 与 `actions_uncovered_targets`、Registry、Engine、IAM 以及可挂接性详情 |
| `POST/DELETE` | `/api/governance/gateways/{id}/manage` | 仅管理员：把云账户里的一个网关纳入本环境 / 移出（记在台账里，不改网关本身）。环境自己的网关不能移出（409 `governance.gateway_platform`），挂着策略引擎的也不能（409 `governance.gateway_in_use`） |
| `GET` / `PUT` / `DELETE` | `/api/governance/gateways/{id}/policy-engine` | 网关挂接的策略引擎：读取（成员）；挂接一个引擎并给出网关模式 `LOG_ONLY` \| `ENFORCE`，或改其中一项（管理员）；解除挂接（管理员）。引擎和它的策略在 `/api/policy-engines` 下，契约见 [policy-engines.md](cn/interfaces/policy-engines.md) |
| `GET` | `/api/governance/gateways/{id}/rate-limits` | `{rate_limits: [...]}`：该 Gateway 的全部限流规则（跟完所有 `nextToken` 分页）。除详情外，每条按网关的路由对不属于本环境的网关都返回 404 `governance.gateway_not_found`，管理员也一样 |
| `POST` | `/api/governance/gateways/{id}/rate-limits` | 创建 → `201` 返回创建的记录 |
| `PUT` | `/api/governance/gateways/{id}/rate-limits/{rate_limit_id}` | 整体替换 `entries`（可带 `description`）；`dimensionKeys` 不可变，携带则 `422` |
| `DELETE` | `/api/governance/gateways/{id}/rate-limits/{rate_limit_id}` | 删除 → `{deleted: true, id, status}` |
| `POST` | `/api/governance/gateways/{id}/targets/{target_id}/synchronize` | 对单个动态 MCP 服务器目标执行 `SynchronizeGatewayTargets` → `202` 返回目标投影（`status` = `SYNCHRONIZING`，`kind` 与详情一致）；不属于本环境的 Gateway 返回 `404 governance.gateway_not_found`；目标不可同步 → `409 governance.target_not_synchronizable`，`detail.reason` ∈ `not_mcp_server`、`static_tool_schema`、`pending_auth`、`synchronizing`、`not_ready`；审计操作名 `target.synchronize` |

`GET /api/governance/gateways/{id}` 详情与同步响应中的每个目标都是同一投影
`{id, name, status, status_reasons, description, kind, listing_mode, last_synchronized_at,
synchronizable, not_synchronizable_reason}`。`kind` 为 `{"protocol": "mcp" | "http" | "inference" |
"unknown", "variant": <联合成员键> | null}`，即 AWS 实际设置的 `TargetConfiguration` 成员（`mcp/lambda`、
`mcp/mcpServer`、`mcp/openApiSchema`、`http/passthrough`、`http/agentcoreRuntime`、`inference/provider` 等）；
空配置为 `unknown`/`null`，未识别的成员映射为 `protocol: <key>` / `variant: null`。详情还带有
`actions_uncovered_targets: [name, …]`，即没有工具 schema、因此绝不会出现在 `actions` 中的 `http` /
`inference` 目标。

限流路由是**同步**的。
一条限流规则为 `{id, gateway_id, description, dimension_keys, entries, status, created_at, updated_at}`，
`status` ∈ `CREATING | ACTIVE | UPDATING | DELETING`。创建请求体：

```json
{
  "dimension_keys": ["targetName", "$.context.jwt.sub"],
  "entries": [
    {"dimensions": {"targetName": "orders-api", "$.context.jwt.sub": "*"},
     "requests": [{"rate": 10, "period": "second"}],
     "tokens": [{"rate": 5000, "period": "minute"}]},
    {"dimensions": {"targetName": "*", "$.context.jwt.sub": "*"},
     "requests": [{"rate": 60, "period": "minute"}]}
  ],
  "description": "per-target RPS with a default bucket"
}
```

校验在任何 AWS 调用之前完成，失败返回 `422 governance.rate_limit_invalid`，`detail.reason` ∈
`dimension_keys_count | dimension_key_unknown | dimension_key_duplicate | entries_count | entry_dimensions_mismatch |
entry_dimension_empty | wildcard_not_trailing | entry_no_metric | rate_config_count | rate_out_of_range |
period_not_allowed | description_too_long | dimension_keys_immutable`：1–10 个键，取自 `targetName`、`toolName`、
`qualifiedModelId`、`$.context.jwt.<claim>`、`$.context.iam.principal`、`$.context.iam.sourceIdentity`；1–1000 个条目，
每个条目的 `dimensions` 恰好包含父级键；`*` 只能出现在尾部位置；每个条目至少一个指标；`rate` 0–10 000 000；
`requests` 按 `second`/`minute`，`tokens` 仅 `minute`，`connections` 仅 `second`；描述 ≤ 512 字符。
不属于本环境的 Gateway 返回 `404 governance.gateway_not_found`；键集合重复或 Gateway 正忙时 AWS 抛出
`ConflictException` → `409 aws.conflict`。每次变更都以 `rate_limit.create` / `rate_limit.update` / `rate_limit.delete`
记入变更日志（`before` = 变更前记录或 `{}`，`requested` = 载荷，`after` = AWS 响应，状态 `succeeded`/`failed`）。

## 控制台知识库 API / Console Knowledge Bases API

`/api/knowledge-bases/*` 支撑知识库页面。知识库是自建的：文档在制品桶里，分块在它自己的
OpenSearch 索引里，向量由登记的向量模型生成。知识库这一行在台账里，AWS 上没有对应的知识库
资源。详见 [architecture.zh-CN.md](architecture.zh-CN.md)「知识库」一节和
`docs/cn/interfaces/knowledge-backend.md`。

读只需要登录。修改知识库（编辑、删除、上传、数据源、全量重建）是创建者或管理员的事，否则
`403 auth.forbidden`。调用者看不到的知识库是 `404 kb.not_found`。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/knowledge-bases?status=` | `{items}`：本环境里调用者看得到的全部知识库，每项为 `{kb_id, name, description, status, updated_at, data_source_count, attached_agents, created_by, created_by_name}`；`status` 是读取后再施加的可选精确匹配过滤（例如 `ACTIVE`） |
| `POST` | `/api/knowledge-bases` | `202`。请求体 `{name, description?, source: {mode: "upload"\|"existing", bucket?, prefix?}}`。台账行、索引和第一个数据源都在这次请求里建好，应答就是详情：`status` 为 `ACTIVE`；索引建不出来时为 `FAILED`，带 `failure_reasons`。名称已被占用是 `409 kb.name_exists`。`existing` 数据源必须指向本环境的制品桶，前缀在 `kb/<kb_id>/` 之下（`422 kb.external_bucket_unsupported` / `kb.external_prefix_unsupported`） |
| `GET` | `/api/knowledge-bases/{kb_id}` | 详情：状态、时间戳、`failure_reasons`、`attached_agents`，以及每个数据源的桶/前缀、状态、最近的 ingestion 作业、`jobs_degraded` 与 `has_objects`（前缀下存在 `_text/` 以外的对象为 `true`，没有为 `false`，列举失败为 `null`——控制台的自动首次同步仅在 `true` 时执行） |
| `PATCH` | `/api/knowledge-bases/{kb_id}` | `{description}`（≤1000 字符）更新描述，应答是刷新后的详情 |
| `DELETE` | `/api/knowledge-bases/{kb_id}?force=` | 先删台账行，再尽力清掉索引和 S3 前缀（`cleanup` / `cleanup_job_id`）。仍有 Agent 挂载时返回 `409 kb.has_attached_agents`。`force=true` 会在共享的路由层、在调用任何后端之前，于同一事务内把该知识库从**每个**挂载它的 Agent 规格中剥离（包括因可见性而对调用者隐藏的 Agent）；被剥离的 Agent 标记为 `kb_stale`（投影上的 `last_strip {kb_ids, at, by}`）——已部署的 Runtime 在下一次重新发布之前仍带着检索工具，重新发布后标记清除；剥离不是发布（不写快照，记入该 Agent 最近一次部署任务的日志）；响应新增 `stripped_agents: [{id, name}]`。**`force` 是管理员覆盖：**成员带 `?force=true` 无论是否有 Agent 挂载都返回 `403 auth.forbidden`（否则会剥离其他成员的 Agent 规格）；成员的普通删除保持原路由策略（挂载中返回 `409 kb.has_attached_agents`）。挂载该知识库的某个 Agent 的部署任务为 `queued` / `running` 时，整个强制删除返回 `409 agent.deploy_in_progress {kb_id, agents: [{id, name, job_id, stage, job_status}]}`，不写入任何内容（`docs/cn/interfaces/agents.md` §1） |
| `POST` | `/api/knowledge-bases/{kb_id}/files` | `multipart/form-data`，一个或多个名为 `files`（或 `file`）的部件 → `{keys, job}`：artifacts 桶 `kb/{kb_id}/` 下已存储的键，以及全部文件落地后由服务端发起的 ingestion 同步——`job` 为 `{job_id, status, coalesced, covers_upload}`；该数据源仍在运行的作业会被直接返回（`coalesced: true`）而不再排队第二个，若它早于本次上传开始则 `covers_upload: false`（早于本次上传开始的同步可能不含这些文件；下一次上传或手动同步会覆盖）；文件已存储但同步无法启动时 `job: null`（需手动同步）。文件存储成功即为 200。没有 `upload` 模式数据源的知识库（最后一个被移除，或数据源全为 `existing`）由本次上传自动创建一个——一条新的 `kb/{kb_id}/{ds_id}/` 前缀记录，与 `POST …/data-sources {mode: "upload"}` 所建相同——此时响应另带 `data_source: {ds_id, name, mode, bucket, prefix, status, created_at}`（已有上传数据源时不带；`keys` 位于该前缀下；两次并发的首次上传只创建一个数据源） |
| `POST` | `/api/knowledge-bases/{kb_id}/data-sources` | 请求体 `{mode, bucket?, prefix?}`。应答是数据源本身加 `created`；`upload` 模式按知识库幂等——已有 `upload` 模式数据源的知识库返回 **200**、即该数据源且 `created: false`，新建时返回 **201**、`created: true`（并发调用只建一个）；`existing` 模式每次都追加，返回 201、`created: true` |
| `DELETE` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}` | `{ds_id, deleted, cleanup, cleanup_warnings, cleanup_job_id}`。这个数据源在索引里的条目，以及 `upload` 模式数据源的 S3 前缀，尽力清除；当时清不掉的交给清理作业。允许移除知识库最后一个 `upload` 模式数据源，下一次上传会建一个新的 |
| `POST` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}/sync` | 可选 JSON 请求体 `{full: bool}`（默认 `false`；未知字段 → 422）。写入一条 `STARTING` ingestion 作业并把前缀投递给抽取 Lambda → `{job_id, status}`。默认同步为增量：自上次索引以来未变化的文档（S3 ETag 与大小相同）被跳过；`{"full": true}` 强制全量重建，重新切片并生成每个文档的向量（即控制台的「全量重建」）。增量同步是每个看得到这个知识库的人都可以做的；全量重建是创建者或管理员的事。该数据源有未过期的作业正在运行（或该检查超时）时，全量重建返回 409 `kb.sync_in_progress {job_id}`，不投递任何消息；增量同步不做此检查。已完成作业的 `statistics` 含 `numberOfDocumentsScanned` / `numberOfNewDocumentsIndexed` / `numberOfDocumentsUnchanged` / `numberOfDocumentsFailed`（大于 0 时另有 `numberOfDocumentsDeleted`），列举到的前缀为空时另带 `prefix_empty: true`。作业文档的 PUT 若超时未确认，hub 会先 GET 一次确认再放弃（写入已落地时同步照常返回）；作业文档已存在而队列投递失败时，作业标为 `FAILED`、`failure_reasons: ["enqueue_failed: <异常类名>"]`，路由返回 502 `kb.unavailable` |
| `GET` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}/ingestion-jobs` | 最近 50 个 ingestion 作业，最新优先，投影同上。启动 30 分钟后仍为 `STARTING` 且 `statistics` 为空的作业，会被呈现并持久化为 `FAILED`、`failure_reasons: ["never_dispatched: no worker picked the job up within 30 min"]`（详情里的作业列表同样适用） |
| `GET` | `/api/knowledge-bases/{kb_id}/data-sources/{ds_id}/documents?page_size=&token=` | 这个数据源的文档的一页（`page_size` 1–100，默认 50），形如 `{documents, next_token, page_size}`；每个文档带知识库侧的 `status`/`status_reason`/`indexed_at`，以及按对象 key 联结进来的 S3 侧 `size_bytes`/`uploaded_at`（后端无权列举该桶时为空） |
| `POST` | `/api/knowledge-bases/{kb_id}/query` | 检索 Playground。`{text, number_of_results?}`（1–100，默认 8）用登记的向量模型做一次 k-NN 检索，应答 `{results}`，元素为 `{text, score, location_uri, metadata}`。知识库不是 `ACTIVE` 时返回 `409 kb.not_active` |

错误码：`kb.not_found`（404）、`kb.data_source_not_found`（404）、`kb.name_exists`（409）、
`kb.has_attached_agents`（409，阻塞的 Agent 名在 `detail.agents` 里）、
`kb.attached_to_system_agent`（409）、`kb.not_active`（409）、`kb.sync_in_progress`（409）、
`kb.no_files`（400）、`kb.too_many_files`（422）、`kb.upload_too_large`（413）、
`kb.external_bucket_unsupported` / `kb.external_prefix_unsupported`（422）、
`kb.not_provisioned`（503：环境还没有记忆底座）和 `kb.unavailable`（502：索引或队列没有应答）。
AWS 的 `ClientError` 都走上文的全局映射。

## 控制台 Memory API / Console Memory API

`/api/memory/*` 支撑只读的 Memory 控制台，底层是共享的 `launchpad_memory` 单例。
控制台的路由除一条之外都是读操作：没有任何接口会写事件或触发抽取，唯一的记录写操作是下面的
`DELETE /api/memory/records/{record_id}?actor_id=`。另一组会写的接口是下面的
`/api/memory/resources*`——管理记忆*资源*本身，位于独立的路由模块（`routers/memory_resources.py`）。
记录路由返回自己的错误码而非 AWS 映射：未知、属于其他 actor 或其他 store 的记录返回
`404 memory.not_found`，删除时还有 `403 memory.record_forbidden`（`docs/cn/interfaces/memory-backend.md`「Error codes」）。详见
[architecture.zh-CN.md](architecture.zh-CN.md)「记忆」一节。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/memory/overview` | 资源配置、长期策略、有界的 actor 计数、同级记忆 |
| `GET` | `/api/memory/actors` | actor 列表，复合 id `<agent_id>__<human>` 已解码并解析出 Agent 名称 |
| `GET` | `/api/memory/sessions?actor_id=` | 单个 actor 的会话；由控制台写入的会话会关联到 ChatSession 台账 |
| `GET` | `/api/memory/events?actor_id=&session_id=` | 短期事件；每条载荷的 `kind` 为 `conversational`（角色 + 全文）、`json`（JSON 值无损序列化到 `text`，含 `null`、`false`、`0` 与 `""`）或 `blob`（只带字节数）；未知类型省略。`session_id` 可以是对话页所用的对话 id：先读对话自己的 id，再依次读它派生的按主体运行时会话（`lpp-…`），此时 `next_token` 为 `src:<序号>:<令牌>`（指向本次读取之外的会话时返回 `400 memory.invalid_page_token`）；其他成员的对话无论用哪个 id 都返回 `404 memory.actor_not_found`（见 `docs/cn/interfaces/memory-backend.md`） |
| `GET` | `/api/memory/namespaces?actor_id=` | 已替换 `{actorId}` 的策略命名空间模板；尾部的 `{sessionId}` 段折叠为 actor 级前缀（`prefix: true`），其他位置的占位符则产生 `resolvable: false` |
| `GET` | `/api/memory/records?actor_id=&strategy_id=` 或 `?namespace=` | 解析所得命名空间下的长期记录。被合并策略替代、软删除或过期的记录默认隐藏，`include_superseded=true` 时一并列出；每条记录带 `updated_at`、`confidence`、`superseded_by`、`superseded_at`、`supersedes[]`、`deleted_at`、`expired_at`、`last_op`、`active` |
| `POST` | `/api/memory/records/search` | 对有效记录做语义检索（`{query, actor_id, strategy_id?, namespace?, top_k}`）；`score` = 相似度 × 时效衰减 × 置信度下限，`similarity` = 原始余弦相似度 |
| `DELETE` | `/api/memory/records/{record_id}?actor_id=` | 记忆页的读取权限（`memory.manage` 或 `agents.deploy`）。删除一条长期记录；后端先确认该记录属于该 actor 与本环境的 store 再删除——未知 id、其他 actor 或其他 store 的记录返回 `404 memory.not_found`，且不删除任何内容。归属由处理器判定：管理员可删任意记录，成员可删自己的记忆——actor 为 `<agent>__<本人用户名>`（`decode_actor`），不论该 Agent 由谁创建；否则 `403 memory.record_forbidden {actor_id, agent_id}`（未限定 Agent 的 actor 仅管理员可删）；被隐藏的 actor 先返回 404。`GET /api/memory/records` 与 `POST /api/memory/records/search` 的返回带 `can_delete`（调用者能否删除所查 `actor_id` 的记录），控制台据此只在能删的地方提供删除。同一次操作中解除该记录在 merge-v2 历史链上的邻居链接。`200 {record_id, actor_id, namespace, strategy_id, deleted: true}` |
| `GET` | `/api/memory/extraction-jobs` | 环境默认记忆的抽取作业行，新的在前，可按 `actor_id`/`session_id`/`strategy_id`/`status` 过滤（`status` 是抽取函数写在行上的状态，失败的是 `FAILED`）。**控制台未展示** |

记忆资源管理（`?view=resources`）：

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/memory/resources` | 本环境的记忆库,默认记忆排首位,每条附带 spec 绑定了它的在线 Agent 与 `managed`(见下文)。一个记忆库是账本里的一行(`memory_stores`),不是 AWS 资源;默认记忆在第一次编辑之前没有行,照样列出 |
| `POST` | `/api/memory/resources` | `perm:memory.manage`。写入记忆库的账本行(`{name, description?, event_expiry_days?, strategies?, namespace_keys?}`;id 为 `<name>-<8 位十六进制>`)→ `201`,返回详情投影,`status: "ACTIVE"`;新 id 登记为已纳管。环境里已有同名的返回 `409 memory.name_exists`,策略不在目录里返回 `422 memory.unknown_strategy`,记忆的 bootstrap 还没跑过返回 `503 memory.not_provisioned` |
| `GET` | `/api/memory/resources/{memory_id}` | 详情投影:描述、状态、事件过期、策略、命名空间键(`arn` 和 `execution_role_arn` 恒为 `null`) |
| `POST` | `/api/memory/resources/{memory_id}/adopt` | **admin**。将本环境账本里已有的记忆库登记为纳管(先读这个记忆库,未知 id 返回 `404 memory.not_found`);幂等;响应为详情投影 |
| `GET`/`POST`/`PUT` | `/api/memory/resources[/{memory_id}]`——`merge` | 详情带 `merge {recall_half_life_days 90, max_facts_per_actor 200, max_preferences_per_actor 100, long_term_ttl_days null, actor_summary_interval 1}`（已填默认值；`actor_summary_interval` 为 1 时每次抽取后都会重写按参与者滚动的摘要，召回还会直接读取该参与者最近的按会话摘要，新会话因此能立即看到上一场对话）。`POST` 与 `PUT` 接受部分 `merge` 对象；`PUT` 中 `null` 表示把该项重置为默认。未知键或越界值（1–3650 / 10–10000 / 10–10000 / 7–3650 / 1–100）返回 `422`。只提交 `merge` 补丁也满足“至少提供一项”的规则 |
| `PUT` | `/api/memory/resources/{memory_id}` | `perm:memory.manage`。编辑记忆库的账本行,仅限 `{description?, event_expiry_days?}` 和 `merge`(见上)——至少提供一项(否则 422),`description` 1–4096 字符(只能替换、不能清空),`event_expiry_days` 7–365(越界 422)。只写给出的字段:策略和命名空间键不变,默认记忆第一次编辑时写入它的行。响应是写入后那一行的详情投影。不会因被 Agent 引用或是平台默认而被阻止;已纳管而记忆库的行已不在的 id → `404 memory.not_found` |
| `DELETE` | `/api/memory/resources/{memory_id}` | `perm:memory.manage`。删除记忆库的账本行(不可逆),再清理它的 S3 前缀和记忆索引里它的记录;环境默认记忆返回 `409 memory.default_protected`,仍被在线 Agent 的 spec 绑定时返回 `409 memory.in_use`(附 Agent 列表);同时删除纳管登记。响应 `{id, deleted: true, cleanup: {s3, index: ok\|skipped}, cleanup_warnings: [...]}`——返回 200 即表示账本行已删除；两步存储清理（S3 前缀、记忆索引的 `delete_by_query`）均为尽力而为，失败的一步记为 `skipped` 并附带脱敏告警（异常类型 + 状态码 / 错误码 + 操作名，绝不带响应体） |

**归属。** 一个 id 不会因为有记忆库应答它就被信任。只有环境的 bootstrap 记忆,或 `managed_memories` 账本行登记的记忆(由上面的 `POST` 或管理员纳管写入——从不取自客户端请求)才算*已纳管*。其余 id 在读记忆库之前,所有按 id 的路由都返回 `404 memory.not_managed`;列表只对管理员以 `managed: false` 展示它们。spec 的 `memory.memory_id` 必须已纳管:`POST /api/agents` 和重新发布会以 `422 agent.memory_not_managed` 拒绝其他 id,部署作业在任何阶段之前再次校验。这项检查只读账本,不探测记忆的状态。对绑定了未纳管 id 的 spec,Chat 记忆侧栏返回 `409 agent.memory_not_managed`。

上面控制台 API 的每条列表路由都接受并返回 `next_token`，并接受 `max_results`（1–100，越界 `422`；
不给时一页是 100 个 actor、会话或事件，20 条记录或作业）。不会有任何静默截断。记忆库列表不分页，
返回本环境的全部记忆库。`/records` 与 `/records/search` 的命名空间解析顺序：显式的 `namespace` 优先，
否则由 `actor_id`（+ 可选的 `strategy_id`）推导。

错误码：`memory.not_configured`（409，尚未运行 bootstrap——`/overview` 例外，它改为返回
`{"configured": false, …}`，以便页面渲染初始化状态）、`memory.namespace_required`（400，无法推导出
命名空间）、`memory.unavailable`（502，底层 AWS / OpenSearch 调用以控制台无法翻译的方式失败；`message`
固定为 `memory lookup failed` / `memory operation failed`，`detail.error_type` 给出异常类型——绝不携带后端
自身的文本，OpenSearch 403 / 400 的文本就是原始响应体）。

## 控制台 Chat API / Console Chat API

`/api/chat/*` 支撑 Chat 交互页面，与 `/v1` 共用同一条调用链（`app.services.invoke`）。
这里的会话就是 AgentCore Runtime 会话：控制台作为 `runtimeSessionId` 发出的 id，正是台账所记录的 id。

| 方法 | 路径 | 结果 |
|---|---|---|
| `POST` | `/api/chat/{agent_id}` | 一轮对话，SSE 形式（`meta` → `delta`/`tool`/`auth_required`/`policy_denied`/`error` → `done`）；无论本连接如何，这一轮都在服务端运行到终态——每帧带 `id: <seq>`，`meta` 带 `turn`，关闭响应只是断开订阅，`GET …/sessions/{session_id}/turns/{turn}/stream` 可重新接入；该会话上一轮仍在运行时，流打开前返回 `409 chat.turn_in_progress {active_turn}`（每会话单轮在途）。`{prompt?, attachments?, session_id?}`，不带 id 即开启新会话（自带的 id 必须为 33–100 个 `[a-zA-Z0-9][a-zA-Z0-9-_]*` 字符，否则在策略网关与任何 AWS 调用之前返回 `422 chat.session_id_invalid`；且必须是调用者自己的会话——管理员可续聊任何会话——其他成员的闲置会话在两种可见性模式下都返回 `404 chat.session_not_found`，绝不会把轮次追加进去）。请求体只接受这几个键——未知键（`as_user`、`actor_id`、拼写错误）返回 `422 validation.invalid_request`，`detail[].loc` 指明该键（`extra_forbidden`），不会静默丢弃。`session_id` 对应的会话已被 `…/stop` 结束时，在任何 runtime 调用之前返回 `409 chat.session_ended {session_id, ended_at}`，标记保留；请开启新会话。`auth_required` `{provider, tool, scopes[], url, agent_id}` 是工具发起的 as_user（3LO）授权请求：`url` 为一次性授权 URL（控制台仅在其为 `https:` 时显示链接），`sessionUri` 留在服务端，回答会在其前后继续流式输出。历史中该请求保存为不含 URL 的 `role: "auth"` 行（`text` 为凭证名，`name` 为工具），因此恢复后只能重试；轮询 `GET /api/identity/grants/{connection}/status` 可得知授权何时完成。`policy_denied`（Harness；字段见“流式调用”）保存为 `role: "policy"` 行（`text` 为原因，`name` 为工具），恢复后显示为 V2 Chat 的策略拦截卡片，此时链接指向治理首页而非某个网关。生成的运行时还会在所属 `tool` 事件之后流式输出 `tool_input {id, name, input}`（调用参数，≤ 512 字符，空白折叠，超长以 `… [+N chars]` 标记截断——从不解析）与 `tool_result {id, status, summary}`（≤ 256 字符；`browser` 内置工具为 `title: … | url: … | text: N chars`——最终 URL、标题与文本长度，绝不包含页面正文；其余工具为结果的前若干字符；形如凭证的 `name=value` / `name: value` 键值对与裸 `Bearer <value>` 在两个字段中都会被替换为 `<name>=[redacted]`，原生 `shell` / `file_operations` 工具只输出 `status`、`summary: ""`），按 `id` 匹配（运行时未给 id 时按 `name`、再按最新的工具行）。两者都不关闭回答气泡；不认识这两个事件的 hub 或控制台会直接忽略 |
| `GET` | `/api/identity/connections/oidc-sources` | 成员——`{sources[{name, vendor, discovery_url, issuer, derived_from: discovery_url\|issuer}]}`：存储的 `oauthDiscovery` 可推导出 OIDC 发现 URL 的 OAuth2 凭证（入站 JWT 表单的“从凭证选择”）。不含系统凭证与 GitHub，从不返回凭证的 client id |
| `POST` | `/api/identity/connections/oauth2` | `identity.manage`——可选 `obo{grant_type: TOKEN_EXCHANGE\|JWT_AUTHORIZATION_GRANT, actor_token_content?: NONE\|M2M, actor_token_scopes?[]}` 设置 `onBehalfOfTokenExchangeConfig`：仅限 CustomOauth2（`422 identity.obo_vendor_unsupported`），Cognito 或发现文档未声明该授权类型的 IdP 返回 `422 identity.obo_unsupported`，`obo_invalid` 表示字段非法 |
| `DELETE` | `/api/identity/connections/{kind}/{name}` | `identity.manage`——`{deleted: true}`；被某个 Agent 的工具鉴权或网关目标引用时拒绝 `409 identity.connection_referenced`；作为模型注册表某提供方的 `credential_provider` 使用时拒绝 `409 identity.in_use {referenced_by[≤20]{type: agent\|model_provider, id, name}, total, truncated}`（已登记提供方的 `launchpad-<provider>-<env>` 返回的是它而不是 `identity.external_connection`；Agent 只指明模型，从不指明凭证；隔离隐藏的 Agent 从列表中去掉，`total` / `truncated` 随脱敏后的列表重算，成员不会得知有多少隐藏 Agent 引用它；即使可见项为空也仍拒绝删除——`referenced_by: []`、`total: 0`）。在线评估配置不持有凭证引用。无人引用的仅存在于 vault 的提供方仍是 `409 identity.external_connection` |
| `POST` | `/api/identity/gateway-targets` | `identity.manage`——`mode: obo` 设置 `grantType: TOKEN_EXCHANGE`，需要 CUSTOM_JWT 网关（`409 identity.obo_needs_jwt_gateway`）与已配置 OBO 的凭证（`422 identity.obo_unsupported`）。凭证的 issuer 与网关 JWT 授权器的 issuer 不同时仍会创建目标，响应的 `warnings` 带有 `identity.obo_issuer_mismatch` `{connection, connection_issuer, gateway_issuer}`：该 IdP 必须信任网关的入站 issuer。完整说明见英文版 |
| `POST` | `/api/identity/oauth/complete` | `identity.grant`——as_user（3LO）绑定环节，由 `/auth/return` 页面调用。请求体 `{session_id}`（AgentCore Identity 附加到返回 URL 上的 `session_id`，一次性的不透明凭据）→ 为该会话记录的用户执行 `CompleteResourceTokenAuth` 后返回 `{completed: true, provider, agent_id, agent_name, tool}`；调用者必须就是该用户。`404 identity.session_unknown`（从未签发、已用过或已被撤销清除）、`409 identity.session_expired`（超过 15 分钟）、`403 identity.session_user_mismatch`、`502 identity.session_completion_failed`。见 [identity.md §7.4](identity.md#74-routes-permission-and-errors) |
| `GET` | `/api/identity/grants` | 成员——调用者**自己**的 as_user 授权，绝不返回其他成员的：`{grants[{connection, agent_id, agent_name, tool, scopes[], status: pending\|authorized\|revoked, force_reauth, created_at, updated_at, authorized_at, revoked_at}]}`，按时间倒序（我的授权） |
| `GET` | `/api/identity/grants/{connection}/status?agent_id=` | 成员——`{connection, agent_id, status: none\|pending\|authorized\|revoked, force_reauth, authorized_at}`；Chat 授权卡片轮询此接口直到授权完成（记录到请求前为 `none`）。只有 `authorized` 且 `force_reauth: false` 时授权才可用 |
| `DELETE` | `/api/identity/grants/{connection}` | `identity.grant`——撤销（强制重新授权）：`{revoked: true, provider, agents}`；之后经此凭证的调用会带上 `forceAuthentication=true` 并再次请求授权，只有新的授权完成后撤销才解除 |
| `GET` | `/api/identity/consent-portal` | 成员——`{gateway_id, portal: {id, name, status, status_reason, portal_url, execution_role_arn, connection, scopes[], audience, created_at, …} \| null}`，每次都从 AWS 读回环境网关的 Consent Portal（无网关时 `gateway_id: null`） |
| `POST` | `/api/identity/consent-portal` | **管理员**——`202 {gateway_id, portal}`。请求体 `{name, description?, connection, scopes[]（默认 [openid]）, audience?, execution_role_arn}`：为 as_user 网关目标创建门户（`connection` 为入站 IdP，与网关 JWT 授权器同一 issuer；执行角色由运维提供，名字必须是 `launchpad-gateway-role-<名字>-<env>`——控制台主机只能把这一种运维自建的角色交给 AgentCore，见 identity.md §7.6）。不可授予成员：`identity.manage` 不覆盖此接口。`409 identity.gateway_missing`／`identity.consent_portal_exists`，`422 identity.invalid_portal_name`／`identity.invalid_role_arn`／`identity.role_account_mismatch`／`identity.portal_scopes`；见 [identity.md §7.6](identity.md#76-consent-portal-as_user-gateway-targets) |
| `DELETE` | `/api/identity/consent-portal` | **管理员**——`{deleted: true}`；`404 identity.consent_portal_not_found` |
| `GET` | `/api/chat/{agent_id}/sessions` | 该 agent 可回放的会话：`{session_id, actor_id, turns, last_at, ended_at, preview, source, live_turn}`——`ended_at` 在控制台显式结束 runtime 会话后写入，仍存活或只是空闲时为 `null`；`source` 为 `console` 或 `public_api`（经 `POST /v1/agents/{id}/invoke[-stream]` 发起的会话——此类行的 `actor_id` 是调用者的用户名） |
| `GET` | `/api/chat/{agent_id}/history?session_id=` | 某会话已渲染的对话条目，按回放顺序——取最新的 500 条：更长的对话返回最新的那些行，`omitted`（装得下时为 `0`）是它们之前还有多少条更早的行，控制台在第一行上方写明；`live_turn` 在仍有控制台轮次在服务端运行时为 `{turn, seq, started_at, state: running\|finishing, author}`，否则为 `null`——页面加载时据此重新接入。仅本人会话或管理员，两种可见性模式下一致：其他成员的会话返回 `404 chat.session_not_found`；尚无台账行的 id 为空线程。**仅 `role: "tool"` 行：**`tool_input`（≤ 512 字符）、`tool_result_summary`（≤ 256 字符）与 `tool_result_status`（`success` \| `error`），仅在运行时流式输出了对应帧时出现（`chat_messages.tool_call`）；运行时没有输出摘要的行三者皆无。被发送者停止的那一轮，其 `agent` 行带 `stopped: true`（已经流出的内容，或一条空行）；顶层 `ended_at` 是会话被结束的时间，未结束为 `null`——对已结束的会话，控制台给出“开启新会话”而不是输入框 |
| `GET` | `/api/chat/{agent_id}/memory?session_id=` | **Chat 检查器 → 记忆栏**：该会话在已注册记忆后端中的短期事件与长期记录，并附 `actor_id` = 控制台深链所用的复合 actor `<agent_id>__<会话所有者>`。仅本人会话或管理员，两种可见性模式下一致：`404 chat.session_not_found`；无后端时 `503 feature.unavailable`；外部固定记忆 `409 agent.memory_not_managed` |
| `GET` | `/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stream?from=<seq>` | 重新接入某一控制台轮次：重放 `seq > from`（默认 0）的已持久化事件，这一轮仍在运行时持续跟随，最后给出终态 `done`/`error`。未知 id、其他 agent / workspace 的会话，以及——两种可见性模式下——其他成员的会话一律 `404 chat.session_not_found`（在查看任何轮次之前解析，因此既不泄露会话存在也不泄露作者）；`404 chat.turn_not_found`；`409 chat.turn_not_yours {author}` 只会出现在调用者可读的会话上、且该轮由另一账号发送时（管理员在成员会话中发送的轮次，或反之——归属按轮次计；`meta.author` 即该轮的发送者）；`from` 不是 `0..2^63-1` 范围内的整数时 `422 chat.invalid_seq`，`turn` 超出该范围时 `422 validation.invalid_request`（无界的值会以 Python int 到达 SQLite 并抛出 `OverflowError`）。通过同一会话上的 `POST /v1/agents/{id}/invoke`（同步、无事件日志）产生的轮次也算会话轮次，重新接入它返回 `200`，且只有一帧裸的 `event: done {"turn": n}`——没有 `meta`、没有 `delta`（答案在 `…/history` 中）。契约见 [docs/cn/interfaces/assistant-turns.md §8](cn/interfaces/assistant-turns.md) |
| `GET` | `/api/traces/{session_id}?lookback_hours=` | **Chat 检查器 → 链路追踪栏**：通过与可观测页相同的多日志组 Logs Insights 数据源（`services/traces.py`）读取该会话的 span → `{session_id, span_count, spans[{name, category: model\|tool\|memory\|policy\|runtime\|other, start_ms, duration_ms, trace_id}], log_groups[], log_group, lookback_hours, cloudwatch_url, log_group_url, unavailable_reason}`。`lookback_hours` 取值 1–336，默认 3。span 按开始时间排序，时间相对于最早的 span。该 id 必须是调用者所在 workspace 的某个 chat 会话（任一 agent——与聊天历史相同的归属规则），否则在任何查询之前返回 404 `chat.session_not_found`；id 形状沿用可观测页的会话 id 字母表（否则 422）。失败降级：Logs Insights 查询失败时返回 200、空追踪栏并带 `unavailable_reason`（如 `observability.query_failed`）。**控制台链接按分区生成**：`cloudwatch_url` 是环境控制台主机上的 CloudWatch **Logs Insights** 深链（aws-cn 为 `cn-northwest-1.console.amazonaws.cn`，aws 为 `<region>.console.aws.amazon.com`），预填本追踪栏自身的查询（`filter @message like "<session_id>" \| filter ispresent(name) or ispresent(spanName)`），以贡献 span 的日志组为数据源（无结果时为共享的 `aws/spans`），并以 `lookback_hours` 为相对时间窗；`log_group_url` 打开主日志组（贡献 span 最多的那个） |
| `POST` | `/api/chat/{agent_id}/sessions/{session_id}/stop` | **结束会话**——数据面 `StopRuntimeSession(agentRuntimeArn, runtimeSessionId)` → `{session_id, ended: true, already_ended, ended_at}`。AWS 回 `ResourceNotFoundException`（会话早已结束或因空闲过期）时 `already_ended: true`，视为成功而非错误。台账行保留（历史仍可回放）并打上 `ended_at`；之后若在同一 id 下再发一轮，会被拒绝（`409 chat.session_ended`）——控制台的下一条提示词会开启新会话。只有 runtime 支撑的 agent 才可结束（`zip_runtime`、`container`、已发现的 runtime）；托管 Harness——无论自建还是导入——没有结束会话的操作，返回 409 `chat.session_stop_unsupported`，`detail.reason_code` 为 `harness`。其他 agent 或其他 workspace 的会话——以及两种可见性模式下其他成员的会话（成员只能结束自己开启的会话，管理员可结束任何会话）——返回 404 `chat.session_not_found`。撑过 botocore 重试仍然出现的 `RetryableConflictException` 映射为 409 `aws.conflict` |
| `POST` | `/api/chat/{agent_id}/sessions/{session_id}/turns/{turn}/stop` | **停止生成**——结束正在回答的这一轮，对话保留。控制台的一轮在服务端运行，与浏览器的连接无关，关掉流什么也停不下来；由这一轮的发送者在这里提出。`200 {session_id, turn, stopping}`：有正在运行的轮次被通知到时 `stopping: true`，它已经结束时为 `false`（不算错误）。之后这一轮在所有跟着它的流上以 `done {stopped: true}` 结束：Agent 运行时的响应被关闭（立即——是结束读取，不是等它读完），**运行时会话的环境被结束**（对这场对话的运行时会话调用 `StopRuntimeSession`，尽力而为——只关响应停不住 Agent：AgentCore SDK 不管有没有人在读都会把入口函数跑完），已经流出的内容保留为回答（历史行上 `stopped: true`；什么都还没写出时是一条带标记的空行），占用被释放。会话**没有**结束：下一条消息在同一个 id 下启动新的运行时环境（Agent 只放在旧环境里的东西——会话存储挂载之外的文件、BYOC 运行时的进程内状态——不再保留，与空闲 15 分钟过期之后一样）。只有这一轮的发送者可以停：`404 chat.session_not_found` / `404 chat.turn_not_found` / `409 chat.turn_not_yours`，与重新接入相同。属于业务用户可做的写操作（`BUSINESS_USER_WRITES`）。Agent 会被告知这条被停下的回答——这场对话的下一次 `POST /api/chat/{agent_id}` 发给运行时的内容，在用户的消息前面带一段纯文本说明（被停那一轮的问题、已经流出的内容、调用过的工具的名字；`docs/cn/interfaces/assistant-turns.md` §8.6）。这段说明不是对话记录里的一行：请求、流和历史里是用户自己输入的内容。这一轮的结束（`done {stopped: true}`、占用释放）在环境结束**之前**就交给页面，所以可以马上发下一条；下一轮被接受（`meta`）后在服务端等环境结束完（约十秒）再发给运行时，等了 120 秒环境还没有结束完时以 `error` `chat.previous_turn_stopping` 结束（什么都没有发给运行时） |

**残缺与拒绝型的运行时应答。** 运行时的应答由所有入口共用的同一
归一化器解析（`services/agentcore/runtime._runtime_payload_events`）。以下两种形状属于协议错误，不是助手的回复：这一轮以终止 `error` 事件结束（Chat；`detail` 带 `error_type`），或在同步入口返回
502 `agent.runtime_error` 信封——绝不会成为文本，也绝不会以 `done` 结束：（1）**不是 JSON** 的 SSE
`data:` 行——AgentCore SDK 用 `json.dumps` 序列化每一帧，因此解析失败的行意味着连接在帧中途断开
（例如 Agent 模板自身的错误帧被截到 300 字符）或运行时在协议之外写了别的东西；
`error_type: MalformedFrame`（被截断的文本进后端日志），无论该行是整个响应还是跟在
正常的 delta 之后（这些 delta 保留，见 assistant-turns.md §8.2）；（2）带 **`code` 且带 `state` 或
`error` 键**的 JSON 响应体——结构化拒绝，例如评估 worker 的 `{"state": "REJECTED", "code":
"evaluation.kind_unsupported", "message": …}` 应答（运行时拒绝了收到的载荷）——`error_type:
RuntimeRejected`（它的 code、state 与 message 进后端日志）；自由格式的 `message` 键不胜出。纯文本
`text/plain` 响应体、开发指南的 `{"answer": …}` / BYOC 的 `{"result": …}` 响应体以及 SDK 的
JSON 字符串帧按文本渲染。

结束是显式动作：控制台的「新会话」只在本地忘掉 id，留下的 runtime 会话会自行空闲过期。
重新发布之后应当按「结束会话」——AgentCore 会把存活的会话钉在首次服务它的版本上，
验证新版本需要一个全新的会话。

## 控制台 Agent API——BYOC 上传 / Console Agents API: BYOC uploads

`byoc` 创建方式部署成员自己编写的代码。两种 zip 构件类型（`code_zip`、
`container_source`）先在此暂存归档；返回的 `upload_id` 填入创建请求体的
`spec.byoc`。

| Method | Path | Result |
|---|---|---|
| `POST` | `/api/agents/uploads?python_version=PYTHON_3_13` | `perm:agents.deploy`——`multipart/form-data`，单个名为 `file` 的部件，仅限 `.zip`，≤250 MiB（解压后 ≤750 MiB、条目 ≤2 万；zip-slip/绝对路径/符号链接会被拒绝）。存入制品桶 `byoc/{workspace_id}/{upload_id}/source.zip` + `manifest.json` → `201` `{upload_id, sha256, size_bytes, original_filename, uploaded_by, uploaded_at, entries_count, uncompressed_bytes, detected: {entrypoint_candidates[], has_requirements, has_dockerfile, agentcore_sdk_detected, requirements: {status: ok\|failed\|skipped, package_count, error}}}`——`requirements` 是对 zip 内 requirements.txt 针对部署目标（linux/aarch64 + 可选 `python_version`，默认 PYTHON_3_13）的上传期干跑解析；`failed` 表示部署的 package 阶段会以同样方式失败，`skipped`（无 requirements.txt、解析超时约 90 秒、`uv` 不可用）不代表任何结论 |
| `GET` | `/api/agents/uploads/{upload_id}` | member——已存储的清单（同一形状，另含 `uploaded_by_id`：上传者的 `users.id`，配置文件管理员为 `null`）；其他环境的 upload_id 返回 404 `byoc.upload_not_found`。套用环境可见性规则（users-and-ownership §7）——`isolated` 模式下成员只能读取自己上传、管理员上传或未记录上传者的清单；被隐藏的清单与不存在的清单同为 404。`shared` 模式下按 id 读取保持开放 |
| `GET` | `/api/agents/name-check?name=` | 这个名称能不能用来新建 Agent？只就名称本身回答创建时会怎么说，规则相同，不写入任何东西：`200 {name, available, reason, agent_id}`——`reason` 为 `exists`（本环境里有一个未删除的 Agent 用着它；只有调用者看得见持有者时 `agent_id` 才给出，与 409 相同）、`reserved`（属于某个系统预置的名称族）或 `null`。新建表单在输入名称时询问；最终仍由 `POST /api/agents` 判定。`perm:agents.deploy` 或 `perm:agents.delete`（“Agent”入口的权限） |

错误码：`byoc.invalid_upload`（400，缺少部件/非 zip/空文件）、
`byoc.invalid_python_version`（422）、
`byoc.upload_too_large` / `byoc.upload_request_too_large`（413）、
`byoc.zip_invalid`、`byoc.zip_empty`、`byoc.zip_entry_unsafe`、
`byoc.zip_too_many_entries`、`byoc.zip_uncompressed_too_large`（422）、
`byoc.upload_not_found`（404）。

zip 内的 `requirements.txt` 按 pip 文件格式解析（反斜杠续行、行内注释、环境标记
均被支持）；`--hash=` 选项会被丢弃——平台会针对自己的部署目标重新锁定并生成新的
hash。以下内容会被明确报错拒绝：`-r`/`-c` 引用、`-e`/可编辑安装、本地路径、直接
URL/VCS 条目、索引选项（`--index-url`/`--extra-index-url`/`--find-links`——平台
只从自己的索引安装），以及超过 500 条的清单。去掉这些之后，一行必须是一条依赖：`$`
（不会从环境变量展开任何东西）或其他不能整行解析为一条 PEP 508 依赖的内容同样被拒绝。

`POST /api/agents` 使用 `method: "byoc"` 时携带 `spec.byoc`：
`{artifact_kind: code_zip|container_source|container_image, upload_id?,
image_uri?, entrypoint?（code_zip，默认 main.py）, python_version?
（PYTHON_3_10…PYTHON_3_13，默认 PYTHON_3_13）, install_requirements?（默认
true）, invoke_contract?（launchpad_prompt|raw）, allowed_models?（1–20 个不重复的
目录模型 ID）}`——zip 类型必须提供
`upload_id`，`container_image` 必须提供本环境账户+区域内的私有 ECR
`image_uri`。该方式的 `system_prompt` 可选（作为描述使用）；不接受
tools/toolkits/skills/knowledge_bases 与 `a2a` 协议。部署时服务端会把
`spec.byoc.provenance` 写入 spec（来自上传清单）。

**允许的模型。** `byoc.allowed_models` 是代码可以调用的目录模型列表：部署器为每个条目
向运行时传入一份描述（环境变量 `LAUNCHPAD_MODEL_DESCRIPTOR`——端点、上游模型名、凭证
提供方），用户代码只拿得到这些模型的调用信息。第 `[0]` 个条目是**主模型**，必须等于 `spec.model_id`：
只发送 `allowed_models` 时服务端把 `model_id` 设为第一个条目；两者都发送时
`model_id` 必须在列表中（会被移到最前）。没有 `allowed_models` 的 spec 按 `[spec.model_id]` 处理。重新发布会重写这些描述，
因此编辑后的列表在下次部署生效。部署器把主模型 ID 以环境变量 `MODEL_ID`、完整
列表以环境变量 `ALLOWED_MODEL_IDS`（逗号分隔，主模型在前）传入运行时——两个变量
只要 `spec.env` 已自行设置就以用户值优先。

### 中国区的 TypeScript(Node)容器 Agent

上传结果的 `detected.telemetry` 也会识别 Node zip:`{"adot": "node", "runtime": "node",
"adot_node": "<ADOT Node 版本范围>", "cn_exporter": "will_apply" | "not_applicable"}`：依赖
`@aws/aws-distro-opentelemetry-node-autoinstrumentation` 的 `package.json` 读出的就是这个结果。
在中国区，Node 的 `container_source` / `container_image` Agent 部署时会在其镜像之上加上平台的中国区
trace 导出层(ADOT Node 自身无法为中国区导出签名——见 evaluation-engine.md §33.7);
`byoc.cn_trace_exporter: false`(默认 `true`)可关闭。该行会记录 `spec.byoc.telemetry.cn_exporter`
(`applied` | `not_aws_cn` | `opted_out` | `not_node` | `unknown_runtime`)、`member_image` 与
`layer_image`。

`GET /api/agents/{id}/trace-status`(成员可读，只读)返回 `{cn_exporter, member_image, layer_image,
hook: {state, reason, at} | null, traces: {session_id, arriving} | null, badge}`:`hook` 是导出层在
运行时日志中的启动行(`attached` | `native` | `skipped` | `unavailable` | `not_started`),`traces`
表示最新会话(7 天内)是否在 `aws/spans` 中留下 span;`badge` = `ok` | `unavailable` |
`not_arriving` | `unknown`。不存在时返回 404 `agent.not_found`。

## 部署任务对金丝雀发布动作的占有 / Deploy-job ownership of canary publishes

`POST /api/runtime-canaries/{id}/action` 的 `action: complete`（晋升）或 `rollback`，在 champion Agent 存在
`queued` / `running` 的部署任务时返回 `409 agent.deploy_in_progress {job_id, stage, job_status}`——与
`DELETE /api/agents/{id}` 相同的信封：二者都会发布该 Agent 的线上版本，因此任务在终结之前占有该 Agent
（`docs/cn/interfaces/agents.md` §1.2）。不写入任何内容（Agent 行、金丝雀行、快照、A/B 分流均不变）；该检查在
`canary.stage_not_ready` 之后、裁决门禁之前。`setup`、`traffic`、`verdict`、`advance`、`cleanup` 只作用于分流，照常进行。
任务终结后，同样的 `complete` / `rollback` 照常返回 202，且重新发布的快照记录的是该任务实际打包的 spec——绝不会是任务进行中
其他写入者放到行上的 spec。自金丝雀 `setup` 以来 champion 的版本已变化时，`complete` / `rollback` 返回 `409 canary.stale_base {setup_version, current_version, action}`（候选版本所基于的基线已不再是生产版本）；金丝雀保持 `running`——请 `cleanup` 后重新发起。

## 变更的所有权 / Ownership of mutations

Agent 重新发布 / 删除所用的「仅创建者或管理员」规则由 `services/ownership.require_creator_or_admin`
统一实现，并覆盖每一类用户管理资源的变更：Runtime 金丝雀除 `verdict` 外的全部动作（`POST
/api/runtime-canaries/{id}/action` → 403 `canary.forbidden` `{canary_id, action, created_by, created_by_name}`）、
数据集的 PUT / DELETE（`dataset.forbidden`）、自定义评估器的 PUT / DELETE
（`evaluator.forbidden`）。没有创建者记录（`created_by` 为 NULL）的行归管理员。`GET /api/auth/status` 与登录响应携带
调用者的 `user_id`，供控制台镜像该规则。契约：`docs/cn/interfaces/users-and-ownership.md` §8。

## 拒绝优先级——各路由组的门禁顺序 / Refusal precedence

当多个门禁都可能拒绝同一请求时，代码按此顺序作答。
**所有权优先于一切——所有权门禁不放行的调用者不得获知任何状态。**某路由组偏离通用顺序时，偏离在此记录并即为契约；矩阵（`backend/tests/graph/refusal_matrix.py` 的
`KNOWN_ORDER` / `REGISTERED_PAIRS`）引用本节。通用顺序从左到右：schema 422（框架；任何 id 的信封相同）→ 可见性 404
（users-and-ownership.md §7：隐藏 id 得到该类资源原有的 not-found）→ 所有权 403（§8 创建者或管理员）→ 系统 / 预置拒绝 →
`agent.deploy_in_progress` 409（agents.md §1）→ `*.in_use` 409（agents.md §1.1 / §1.3、evaluation-engine.md §22）→ 对象自身的
查找（404 / 422）→ Agent 状态 400 → 语义性请求体校验 422 → 范围查找 404。

| 路由组 | 有序门禁（代码 → 契约） | 相对通用顺序的偏离 |
|---|---|---|
| `POST /api/chat/{id}` 及所有 `/api/chat/{id}/sessions/{sid}/*` 发送 | schema 422 → 隐藏 / 已删除 Agent `404 agent.not_found`（§7、api.md Chat）→ **会话所有权 `404 chat.session_not_found`**→ Agent 状态 `409 agent.not_active`→ 会话自身状态（`409 chat.turn_in_progress`、`409 chat.session_ended`） | 无偏离：其他成员向正在部署的 Agent 的会话发送读到会话的 404，而非状态 409；所有者的发送为 409 |
| `/v1/agents/{id}/invoke[-stream]` | 访问凭证 401 → 按人限流 `429 api.rate_limited` → 凭证所属环境 / 隐藏 Agent `404 agent.not_found` → **会话归属 `404 chat.session_not_found`**（别人的对话） → Agent 状态 `409 agent.not_active` → `409 chat.session_ended`（在任何 AWS 调用之前） | 与 Chat 路由相同（`services/invoke.py` 中先 `own_session`，再查状态，再 `chat_ledger.require_session_open`，`invoke_agent_text` 与 `invoke_agent_events` 皆然；控制台的测试调用 `POST /api/agents/{id}/invoke` 在自己的可见性 404 之后按同样的顺序回答）。调用 Agent 不是策略判定：策略只在 Gateway 判定工具调用 |
| `DELETE /api/agents/{id}` | 隐藏 `404 agent.not_found`（§7）→ **创建者或管理员 `403 agent.forbidden`**（§8）→ 预置 `403 agent.system_managed` → `409 agent.deploy_in_progress`（agents.md §1）→ `409 agent.in_use {canaries, runs}`（§1.1 / §1.3）→ 拆除 | **所有权先于部署任务门禁**：其他成员删除正在重新发布的 Agent 读到 403 而非 409——与 Chat 系列"状态优先"相反 |
| `POST /api/agents/{id}/redeploy`（所有 `republish_agent` 调用方） | 隐藏 404 → 创建者或管理员 403 → 预置 403 → `409 agent.deploy_in_progress` → `409 agent.in_use {canaries}`（§1.1；回滚已经开始、且没有动作在跑的金丝雀不挡，见 evaluation-engine.md §30.11；运行不阻止重新发布，§22）→ 方式 / 引用 / 工具认证校验 422 / 409 | 与删除相同 |
| `POST /api/runtime-canaries` | schema 422 → **Agent 状态 `400 canary.agent_not_active`**（隐藏 Agent 同样）→ `400 canary.agent_unsupported`（能力，含预置）→ `409 canary.already_running` | **状态先于 already-running 门禁** |
| `POST /api/runtime-canaries/{id}/action` | 隐藏金丝雀 `404 canary.not_found` → 隐藏对照 Agent `404 agent.not_found` → `403 canary.forbidden`（§8，除 `verdict`）→ 系统对象 403 → `409 canary.action_in_flight`（每个金丝雀同一时刻只有一个动作，用比较并设置认领；后面的门禁都在认领之下执行）→ `409 canary.stage_not_ready` → 仅 `cleanup`：`409 canary.cleanup_requires_decision`（运行中且已初始化的金丝雀须先推广或回滚；回滚已经开始的金丝雀：Agent 有部署任务在跑时是 `409 agent.deploy_in_progress`，否则要等 DEFAULT 在重新发布出来的版本上 READY 之后才能清理，见 evaluation-engine.md §30.11）→ `409 agent.deploy_in_progress`（agents.md §1.2）→ `409 canary.stale_base` → 动作自身门禁（`verdict_blocked` / `override_required`、`422 dataset_required`） | ——（已写于 agents.md §1.2） |
| `POST /api/eval/runs` | schema 422 → `422 run.target_required` → **Agent 状态 `400 agent.not_active`**（隐藏 / 部署中 / 已删除同样，§23）→ 语义性请求体（`422 run.no_evaluators`、范围规则）→ 范围查找（`404 dataset.not_found`） | **状态先于语义性请求体校验与数据集查找** |
| `POST /api/eval/runs/{id}/rerun` | 隐藏 / 不存在的运行 `404 run.not_found` → 运行自身规则 `422 run.rerun_unsupported` → Agent 状态 `400 agent.not_active` → 存储请求体校验 `422 run.no_evaluators` → 数据集 `404 dataset.not_found` | **运行自身的拒绝先于 Agent 状态门禁**（rerun 同样） |
| `DELETE /api/eval/datasets/{id}` / `…/evaluators/{id}`（`?force=`） | 隐藏 404 → **创建者或管理员 `403 dataset.forbidden`**（§8）→ 成员 force `403 auth.forbidden`（§22）→ `409 *.in_use`（§22）→ 删除 | **所有权先于 force 门禁**：非创建者成员无论是否带 `force` 都读到 `dataset.forbidden` |
| `DELETE /api/knowledge-bases/{kb}`（`?force=`） | 隐藏 404 → 成员 force `403 auth.forbidden`→ 预置挂载 `409 kb.attached_to_system_agent` → `409 kb.has_attached_agents`（除非 force）→ 挂载 Agent 部署中 `409 agent.deploy_in_progress`→ 剥离 + 删除 | —— |

本表蕴含的经验法则：（1）隐藏或已删除的 id 总是先得到该类资源的 not-found（§7）；（2）所有权紧随其后，在每条路由上——**Agent 变更**路由（删除 / 重新发布）上
创建者或管理员 403 先于部署任务 409 与 in_use 409（agents.md §1 的“成员与管理员一致”指所有权门禁放行的每个调用者），**Chat** 路由上个人会话的 404 先于状态 409；
（3）对所有权门禁放行的调用者，在**创建与发送**路由（Chat、`/v1`、金丝雀创建、运行创建）上 Agent 状态门禁先于对象自身的会话 / 金丝雀 / 运行门禁，但在 `rerun` 上后于运行自身的查找；
（4）成员的 `force` 在数据集 / 评估器上于所有权之后被拒绝，在知识库上则最先被拒绝。

## 控制台 Agent API——版本与端点 / Console Agents API

`GET /api/agents/{agent_id}/versions` 是 Agent 详情「版本与端点」面板背后的只读 AWS 视图。它对该 Agent
所属资源族的两个列表操作跟随每一页 `nextToken`,并返回允许名单投影——不含环境变量、制品位置、执行角色或
鉴权配置。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/agents/{agent_id}/versions` | `{kind: "runtime", resource_id, versions[{version, status, description, last_updated_at}], endpoints[{name, live_version, target_version, status, description, created_at, last_updated_at, failure_reason}], latest_version, ledger_version, canary_endpoints[]}`——`versions` 最新在前;`endpoints` 先 `DEFAULT` 再按名称;`latest_version` 是 AWS 报告的最高版本,`ledger_version` 是最近一次 Launchpad 部署记录的版本(`Agent.version`),带外更新或金丝雀候选版本铸造后二者可能不同;`canary_endpoints` 列出仍然存在的 `stable`/`treatment` 端点名。资源族:平台部署的每一种方式(包括 `harness`,它背后也是 Runtime)以及 `spec.discovery.resource_type` 缺省或为 `runtime` 的导入行 → `ListAgentRuntimeVersions` + `ListAgentRuntimeEndpoints`;`resource_type == "harness"` 的导入行没有可读的版本 → 409 `agent.no_resource`。不改变任何状态 |

**规格快照（上游 #277，只读）。** 每次发布都会在台账（`spec_snapshots`，按 workspace 划分）留下一条带编号的 Agent 规格快照：创建、重新发布、接受推荐与预置发布都经 `create_deployment` 写入；Runtime 金丝雀的晋升自行记录一条。没有快照的 Agent 会在启动时获得快照 #1（`note: "baseline"`）。发布成功后，快照会盖上它上线的 AWS 版本，并把规格替换为**实际部署**的规格；失败的发布保持 `aws_version: null`。评估记分卡把 `seq` 读作某次运行所评估的 Agent 版本。已删除 Agent 的历史仍可读取（其运行保留版本）；其他 workspace 的 Agent 或调用者看不到的 Agent → `404 agent.not_found`。没有回滚路由：重新发布即可发布任意规格。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/agents/{agent_id}/snapshots` | 成员——`{snapshots[{seq, agent_id, aws_version, deployed, state, deployment_id, note, created_by, created_by_name, created_at}]}`，最新在前，不含 `spec`。`state` 为 `deployed` \| `deploying` \| `failed` \| `not_deployed` |
| `GET` | `/api/agents/{agent_id}/snapshots/diff` | 成员——`?from_seq=&to_seq=`。省略的一侧即 Agent 的**当前**规格；两侧都省略 → `422 snapshot.diff_side_required`。结果 `{from, to, changes[{path, group, kind, before, after, added?, removed?, elided?}]}`，其中 `from`/`to` 是快照或 `null`（当前）。`group` 为 `prompt` \| `model` \| `tools` \| `skills` \| `knowledge_bases` \| `memory` \| `guardrail` \| `other`，`kind` 为 `added` \| `removed` \| `changed`。嵌套字段按点号路径比较，列表按成员比较（`added`/`removed`），`code_bundle` 与 `system_prompt` 整体比较；超过 2 KB 的内容以 `{length}` 返回并带 `elided: true` |
| `GET` | `/api/agents/{agent_id}/snapshots/{seq}` | 成员——单条快照，含 `spec`。`404 snapshot.not_found` |

错误码:`agent.not_found`(404,未知 id 或其他 workspace 的 Agent)、`agent.no_resource`(409,该行没有可查询的
AWS 资源——部署仍在进行、首次部署失败、已删除,或既非 Runtime 也非 Harness 的形态;`message` 即面板展示的
人类可读原因)。AWS `ClientError` 映射为标准 4xx 信封。

## 控制台 Tools API —— 内置工具演示 / Console Tools API — builtin demos

`/api/demos/*` 以 hub 自身凭证从 Tools 页驱动两个 AgentCore 内置工具（跨账号环境会被提前拒绝：`409 workspace.cross_account_tool_unavailable`）。

| 方法 | 路径 | 结果 |
|---|---|---|
| `POST` | `/api/demos/browser` | `{url, web_bot_auth?, browser_identifier?, profile_identifier?, save_profile?}` → 启动一个 `aws.browser.v1`（或所选 Web Bot Auth 浏览器）会话，通过会话的 CDP 自动化流打开一次 `url`，返回 `{url, title, session_id, latency_ms, live_view_url, live_view_expires_in, viewport, browser_identifier, web_bot_auth, profile_identifier, save_profile}`；会话为 DCV 实时画面保留至 `DELETE` 或 300 s 到期。流与实时画面 URL 由 hub 按 boto3 为环境区域解析出的数据面端点自行签名（`services/agentcore/browser_stream.py`——与 Harness `browser` 内置工具相同的做法；SDK 1.17.0 自带的构造器会拨向仅 Global 存在的主机，在 aws-cn 为 `ENOTFOUND`）。`422 tools.url_blocked`（私网／链路本地／字面 IP 目标）、`422 tools.browser_profile_required`、**`409 browser.signing_unsupported_in_partition {partition}`**（在没有 Web Bot Auth 签名服务的分区——即所有 aws-cn 环境——请求 `web_bot_auth: true`；先于任何 AgentCore 调用判定；`GET /api/capabilities` 带 `tools: {browser_signing}`，控制台据此在该分区隐藏开关）、`409 tools.browser_required` / `tools.browser_web_bot_auth_unavailable` / `tools.browser_profile_unavailable`、`502 tools.browser_configuration_failed`；**`502 demo.browser_failed {reason}`**：会话启动后的任何失败（启动、拨流、导航——`reason` 为一行有界的 `Type: message`，≤ 300 字符，绝无堆栈），且 SDK 会话总是先被停止 |
| `DELETE` | `/api/demos/browser/{session_id}` | 停止保留中的演示会话 → `{session_id, stopped, profile_saved}`；未知、已过期或属于其他环境的 id 返回 `stopped: false`（从不 404）。`502 tools.browser_stop_failed` |
| `GET` | `/api/demos/browser/options` | 演示表单可选的 Web Bot Auth 浏览器与浏览器配置档。`502 tools.browser_options_failed` |
| `POST` | `/api/demos/code-interpreter` | `{code}` → 在环境的 `aws.codeinterpreter.v1` 会话中执行并返回输出 |

## 控制台评估数据集 API / Console Evaluation Datasets API

`/api/eval/datasets` 保存本地 scenario 数据集(SQLite,可编辑的事实来源)及其各自对应的一份云端副本。云端副本是 workspace 制品桶里的一个快照存储(`eval-datasets/<cloud_id>/`:`meta.json`、`draft.json`,每个版本一个 `v<n>.json`),背后没有托管的数据集服务。它由一份**草稿(DRAFT)**加若干不可变的编号**版本**组成:「同步 AWS」首次创建副本,之后原地替换草稿;「发布版本」把草稿快照为版本。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/eval/datasets` | `{datasets[]}`——本地行,含 `items`、`kind`、`has_ground_truth` 与 `cloud` blob |
| `POST` | `/api/eval/datasets` | 由条目创建(devguide scenario、模拟 persona 或旧式 prompt;kind 自动推断)→ 201 |
| `PUT` · `DELETE` | `/api/eval/datasets/{dataset_id}` | **仅创建者或管理员**（403 `dataset.forbidden` `{dataset_id, action, created_by, created_by_name}`；无创建者记录的行归管理员）。编辑(kind 不可变 → 400 `dataset.kind_immutable`)/ 删除本地行;已同步的云端副本保留。删除时若仍有**进行中**的运行在回放它，或某个数据处理任务以它为输出 → **409 `dataset.in_use`** `{id, referrers[{kind, id, name, status}], total, truncated, force_allowed: "admin"}`（已结束的运行只保留快照，永不阻止）；管理员可加 `?force=true` → `{deleted, forced: true}`（成员带 `force` → 403 `auth.forbidden`）。契约：`docs/cn/interfaces/evaluation-engine.md` §22**两个 403 的先后：**先是创建者或管理员门禁——非创建者的成员无论是否带 `force` 都得到 `403 dataset.forbidden`——再是 force 门禁：创建者自己带 `?force=true` 得到 `403 auth.forbidden`（该标志是管理员覆盖）。 |
| `POST` | `/api/eval/datasets/{dataset_id}/sync-to-aws` | **仅创建者或管理员**（403 `dataset.forbidden {dataset_id, action: "sync"}`——它会重写该行的 `cloud` 块与共享的云端草稿）。没有存活云端副本时:存储在一个新 id 下写入 `draft.json`(归一化后的 scenario)和 `meta.json`。有副本时:**原地替换草稿**;id 与已发布版本保留,草稿变为 `MODIFIED`。存储里已经没有的副本,或标为 `deleted` 的副本,会重新创建。返回该行;存储调用失败 → 502 `dataset.sync_failed`,带原因,并记录到 blob(`status` 为 `CREATE_FAILED` / `UPDATE_FAILED`,`failure_reason`);workspace 没有制品桶 → 503 `dataset.store_unavailable` |
| `POST` | `/api/eval/datasets/{dataset_id}/publish-version` | **仅创建者或管理员**（403 `dataset.forbidden {dataset_id, action: "publish"}`）。把该行云端副本的草稿快照为下一个编号的版本(比发布过的最高编号大一:删掉的版本的编号不再使用)→ 返回该行,新版本位于 `cloud.versions` 首位且 `cloud.draft_status == "UNMODIFIED"`。无存活副本 → 409 `dataset.not_synced`;存储调用失败 → 502 `dataset.publish_failed`(原因记录到 blob,版本列表保留) |
| `GET` | `/api/eval/datasets/cloud` | workspace 的全部云端数据集(指向它的本地行对调用者全部隐藏的那些不列出):`{datasets[{datasetId, name, status, schemaType, exampleCount, draftStatus, updatedAt}]}` |
| `GET` | `/api/eval/datasets/cloud/{cloud_id}` | 草稿详情:`{datasetId, name, status, schemaType, exampleCount, draft_status, failure_reason, versions[{version, example_count, created_at}], runnable, has_ground_truth}`——版本最新在前 |
| `POST` | `/api/eval/datasets/cloud/{cloud_id}/publish-version` | **派生的创建者或管理员规则**：调用者必须对指向该存储的每一个本地行都有变更权（403 `dataset.forbidden {cloud_id, dataset_id, action}` 指出第一个不允许的行）；没有任何本地行指向的存储保持开放。仅云端数据集的「发布版本」→ 返回上述刷新后的详情;失败语义与本地路由相同 |
| `DELETE` | `/api/eval/datasets/cloud/{cloud_id}` | **派生的创建者或管理员规则**（对每个指向它的本地行，403 `dataset.forbidden {cloud_id, dataset_id, action}`，先于 409）。从存储里删除草稿与全部版本;指向它的本地行标为 `cloud.status = "deleted"`,下次同步重新创建 |
| `DELETE` | `/api/eval/datasets/cloud/{cloud_id}/versions/{version}` | **派生的创建者或管理员规则**（对每个指向它的本地行，403 `dataset.forbidden`，先于 `dataset.version_pinned` 409）。删除单个已发布版本;草稿与其他版本保留,缓存列表随之刷新 |

本地行上的 `cloud` blob:`{dataset_id, arn, status, synced_at, failure_reason, draft_status (MODIFIED|UNMODIFIED), example_count, versions[{version, example_count, created_at}]}`(`arn` 是副本前缀的 S3 ARN)。它只缓存展示状态——存储里的 `meta.json` 是事实来源,每次变更都按它重写 blob。

## 控制台数据处理 API（V2）/ Console Data Processing API (V2)

控制台 V2 的评估数据把已观测的会话（Agent 轨迹）转换为本地评估数据集。下面两类路由共用同一个提取器（`app/evaluation/pipelines.py`）：通过可观测服务读取会话对话，把每条用户输入与其后的 Agent 回复配对，每个会话写入一个 **predefined** 场景（`scenario_id = trace-<session>`、`turns[{input, expected_response}]`、`metadata.source = "trace"`）；目标为 **legacy** 数据集时写入首轮的 `{prompt, expected}`。模拟用户数据集会被拒绝（400 `dataset.kind_unsupported`）。合并时跳过已存在的 scenario id、可选跳过相同的首轮输入（`dedupe`），并遵守 200 条上限；这里不调用任何模型。

| 方法 | 路径 | 行为 |
|---|---|---|
| `POST` | `/api/eval/datasets/from-sessions` | `{session_ids[1..50], range, dataset_id 与 name 二选一, description?, first_turn_only?, dedupe?}`；可选 `?sync=true|false`。**≤ 10 个会话（或 `?sync=true`）** → 201 `{dataset, added, skipped[{session_id, reason}], timing{elapsed_ms, sessions, read, workers}}`（逐会话的 span 读取在 4 个工作线程上并发执行；条目保持请求顺序）。**> 10 个会话（或 `?sync=false`）** → 202 `{job_id, status: "queued", sessions, poll: "/api/jobs/{job_id}"}`——数据集由任务（`type: eval_dataset_from_sessions`）写入；轮询 `GET /api/jobs/{job_id}`：先是 `payload.progress{read, total}`，`succeeded` 时给出 `payload.result{dataset{id, name, kind, item_count}, added, skipped, timing}`，`failed` 时给出 `payload.error{code, message, detail}`。超过 10 个会话仍带 `?sync=true` → 400 `from_sessions.sync_too_large`。原因：`not_found`、`no_transcript`、`no_exchange`，以及（`session_id` 为空时）`duplicate` / `dataset_full`。新建数据集却没有可用内容 → 422 `dataset.nothing_extracted`，`detail.skipped` 给出原因（任务路径下见 `payload.error`） |
| `GET` · `POST` | `/api/eval/pipelines` | 列出 / 创建保存的处理任务：`{name, description, source{agent, range, status: all\|ok\|error, max_sessions ≤ 50}, processing{first_turn_only, dedupe, min_input_chars}, output{dataset_id 与 dataset_name 二选一}}`（输出数据集不存在或为模拟用户 → 404 / 400） |
| `GET` · `PUT` · `DELETE` | `/api/eval/pipelines/{pipeline_id}` | 读取 / 整体替换（运行中 → 409 `pipeline.running`）/ 删除——输出数据集保留 |
| `POST` | `/api/eval/pipelines/{pipeline_id}/run` | 返回 `202` 与状态为 `running` 的行（已在运行 → 409 `pipeline.running`），有界的运行在后台进行：列出时间窗口内的会话，按 Agent / 状态过滤，读取最新的至多 `max_sessions` 个，提取并合并。结果写入该行的 `last_run{at, scanned, matched, added, skipped, dataset_id, error}`，`status` 为 `succeeded` / `failed`（服务重启中断的运行读回为 `failed`）；`dataset_name` 输出在首次运行时创建，之后该 Pipeline 指向其 id |
| `GET` | `/api/eval/log-services?hours=1..336&log_group=…` | 在 `aws/spans`（以及所给的 `log_group`——span 发往 Agent 自身日志组的情形）的 span 中出现过的服务名称，一次 Logs Insights 查询 → `{services[{service_name, spans, sessions, last_seen, log_group_names, agent}], log_groups, hours}`。`log_group_names` 是建议的批量评估输入：`aws/spans` 加 span 资源属性（`aws.log.group.names`）指向的内容日志组；`agent` 为拥有该服务的平台 Agent，没有则为 `null`；`scopes` 为其 span 的插桩 scope，`evaluable` 表示 AgentCore Evaluation 是否会把其中任一 scope 作为 Agent span 读取（受支持框架的 scope，或通用前缀 `opentelemetry.instrumentation.*` / `openinference.instrumentation.*`，但不含 botocore、starlette 等传输层插桩；`null` 表示未知）——只有自定义 scope 的服务每个会话都会以「No evaluable agent spans found」失败 |
| `GET` | `/api/eval/log-groups?q=` | 名称包含 `q` 的日志组（不区分大小写的 `logGroupNamePattern`），最多 150 个 → `{log_groups[{name, created_at, retention_days, stored_bytes}], truncated}` |
| `GET` | `/api/eval/log-sessions?service_name=&log_group=…&hours=&q=` | `log_source` 任务的「日志」数据源：所给日志组（1–10 个）中 `service_name` 的会话，从其 span 中发现（span 是同时带有 `service.name` 与 `session.id` 的记录），按最近活动倒序，最多 500 个；行结构与 `/agents/{id}/log-streams` 相同（`stream` 为会话最近一条记录所在的日志组 · 日志流，另有 `traces`）。`q` 保留任意记录（span 或内容日志）包含该关键字的会话（不区分大小写的正则匹配，附命中数与摘录） |
| `GET` | `/api/eval/agents/{agent_id}/log-streams?hours=1..336&q=` | 评估任务向导的「日志」数据源（`app/evaluation/log_streams.py`）：Agent 运行日志组中在时间窗口内有事件的日志流，按最近事件倒序 → `{log_group, streams[{stream, session_id, kind, first_event, last_event, match, matches, snippet}], truncated, hours, q}`。`kind`：`session`（代码运行时的 `[runtime-logs-<sessionId>]` 日志流）、`otel_session`（某会话在 `otel-rt-logs` 中的切片——Harness 运行时按 microVM 命名日志流，会话只存在于该共享流）或 `shared`（不属于单个会话，不可选）。`q` 保留流名包含该关键字（不区分大小写）或事件中包含该完整词（`FilterLogEvents`，区分大小写；`otel-rt-logs` 中的命中归到事件所属会话）的行，`match` 为 `name` / `content`，并给出命中数与摘录。两类扫描都有上限（500 个日志流、10 页过滤结果），`truncated` 表示上限遮住了部分会话。选中的 `session_id` 以普通 `POST /api/eval/runs`（`session_ids` + `session_source: "logs"`）发起评估 |

所有路由均为 `MEMBER` 且按环境隔离（`eval_pipelines.workspace_id`）。

## 控制台评估器 API / Console Evaluators API

`/api/eval/evaluators` 是 `?view=evaluators` 子页背后的自定义评估器 CRUD。自定义评估器就是账本里的一行（`eval_evaluators`）：这些路由写它，评估引擎读它的定义，背后没有托管的评估器服务。内置与第三方的 id 只读。一个自定义评估器恰好有三种**定义**之一，由载荷里出现的字段决定——`instructions`（LLM 评审）、`base_evaluator_id`（派生）或 `lambda_arn`（代码评估器）；同时给出两个或一个都没有 → 400 `evaluator.definition_ambiguous`。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/api/eval/evaluators` | `{evaluators[], builtin_count}`——先是本地内置目录（`source: builtin`，轨迹匹配器标 `requires_ground_truth`），再是本 workspace 账本中的自定义评估器行（`eval_evaluators`；`source: custom`、`name`、`evaluator_type`、`provider`、`status`、`definition: judge \| derived \| code`、创建者字段；按 workspace 隔离过滤）。没有部分失败标记（上游的 `custom_unavailable`，上游 #257）：账本读取失败即 500，控制台显示为加载错误，绝不会显示为空的自定义区 |
| `POST` | `/api/eval/evaluators` | 创建 → 201 `{evaluator_id, arn}`。公共字段：`name`（`^[a-zA-Z][a-zA-Z0-9_]{0,47}$`）、`description`。**评审**：`instructions`（10–4000 字符，至少一个 `{placeholder}`，否则 422 `evaluator.missing_placeholder`；用了该级别填不出的占位符 → 422 `evaluator.placeholder_not_allowed`）、`rating_scale[≥2]`（默认 pass/fail）、`model_id`（省略 = `judge` 模型角色）、`level`（TOOL_CALL \| TRACE \| SESSION，默认 TRACE）。**派生**：`base_evaluator_id`（`Builtin.*` \| `ThirdParty.*`；不存在 → 400 `evaluator.base_not_found`）、`model_id`；级别取自基础评估器。**代码评估器**：`lambda_arn`（`arn:aws[-partition]:lambda:<region>:<account>:function:<name>[:qualifier]`）、`lambda_timeout_s` 1–300（默认 60）、`level`；要由运维开启（`eval_code_evaluators_enabled`，默认关 → 403 `evaluation.code_evaluators_disabled`）；Lambda 必须与 workspace 同区域，否则 422 `evaluator.lambda_region_mismatch`（`detail: {lambda_region, workspace_region}`）。派生或代码载荷携带 `rating_scale` → 400 `evaluator.rating_scale_not_allowed` |
| `GET` | `/api/eval/evaluators/{evaluator_id}` | `{id, name, level, description, definition, instructions, rating_scale, model_id, base_evaluator_id, lambda_arn, lambda_timeout_s, evaluator_type, provider, status}`——其他定义的字段为空/null（代码评估器的 `instructions: ""`、`rating_scale: []`、`model_id: null`） |
| `PUT` | `/api/eval/evaluators/{evaluator_id}` | **仅创建者或管理员**（403 `evaluator.forbidden` `{evaluator_id, action, created_by, created_by_name}`；无创建者 → 仅管理员）。全量配置替换（这一行的定义整体重写，因此每个字段都要回传），载荷与创建相同但不含 `name` → 返回刷新后的详情。载荷必须与评估器**当前**定义一致：用评审/派生载荷更新代码评估器，或用代码载荷更新评审/派生评估器 → 400 `evaluator.definition_mismatch`（`detail: {current, payload}`）——评估器绝不会被转换。托管 id → 400 `evaluator.builtin_immutable` |
| `DELETE` | `/api/eval/evaluators/{evaluator_id}` | **仅创建者或管理员**（403 `evaluator.forbidden`）。→ `{deleted: true}`（强制删除时附加 `forced: true`）；托管 id → 400 `evaluator.builtin_immutable`；由评估资产操作托管的 → 409 `evaluator.managed_by_operation`（最先判定，带不带 `force` 都一样）。若仍被进行中的运行、任意状态的在线评估配置或运行中的金丝雀引用 → **409 `evaluator.in_use`** `{id, referrers[{kind: run\|online_config\|canary, id, name, status}], total, truncated, force_allowed: "admin"}`（已结束的运行永不阻止）；管理员可 `?force=true`（引用方保留悬空 id），成员带 `force` → 403 `auth.forbidden`。契约：`docs/cn/interfaces/evaluation-engine.md` §22 |

**代码评估器（Lambda）契约。** 调用函数时传 `{schemaVersion, evaluatorId, evaluatorName, evaluationLevel, evaluationInput.sessionSpans, evaluationReferenceInputs, evaluationTarget}`，函数返回 `{label, value?, explanation?}` 或 `{errorCode, errorMessage}`——这是为 AgentCore Evaluations 写的函数所用的信封，所以这样的函数可以原样运行（evaluation-engine.md §28）。单次调用受所配置的超时（≤ 300 秒）与 6 MB 载荷限制。谁运行评估器，谁调用函数：评估运行和在线评估是评估 worker，即时评分是后端。开启 `eval_code_evaluators_enabled` 后，这两个角色可以调用名字是 `launchpad-evalfn-*` 的函数（评估方案创建的那些）。**其余函数的 IAM 控制台不管**：由函数的运维把 `lambda:InvokeFunction` 授给这两个角色。创建时不做检查——针对调用不了的函数发起运行，会像任何评估器错误一样按评估单元失败。

## 控制台评估运行 API / Console Evaluation Runs API

**回放的轮次算谁的。** 回放数据集的运行（`dataset_id` / `cloud_dataset_id`，含人设场景）、灰度的 `traffic` 动作、使用 `optimize` 提供方的优化建议，都会向 Agent 发轮次。这些轮次算**调用者本人**的：Agent 调网关工具时，按发起这次回放的人过策略；经 COA 查数据时，按这个人的授权。评估不豁免于策略，也不会以系统身份或 COA 的服务身份运行。请求体里没有任何字段能指定这个人（多余的键被忽略）。
不能这样发出的回放会被拒绝：请求时就能判断的回 `409 evaluation.replay_*`——`replay_initiator_inactive`（账户不能在这个环境里操作）、`replay_coa_no_identity`（内置管理员回放经 COA 查数据的 Agent）、`replay_coa_interceptor_missing`（这类 Agent 所在的网关没有挂拦截器：发起人的数据令牌只封存后交给拦截器）、`replay_coa_unsupported`（这类 Agent 是自带容器、转换来的代码包、A2A Agent，或部署时没有主体携带模块）；任务下发时才能判断的，运行 / 灰度动作 / 建议记录失败并写同样的代码（`replay_coa_sign_in`：发起人已没有在世的登录；`replay_credential_unavailable`；升级之后 `replay_interrupted_by_upgrade`）。
因此没有发出的场景记在 `session_failures` 里，类别是 `not_sent`。回放被平台中途停下——任务还在跑的时候凭据被结束（发起人已不能操作，或被测 Agent 变了），之后的场景因此没有发出——运行的终态是 `failed`，原因就是那个代码（`error` 是 `<代码>: …`，`error_code` 为 `app_error`，`error_params.code` 是代码），已回放部分的评分保留；灰度的一轮流量同样以这个原因失败。系统预设（评估 worker 自己的运行时）和后端自己读网关，仍然豁免于策略。契约：`cn/interfaces/policy-principal-contracts.md` 修订 16、`cn/interfaces/evaluation-engine.md` §39、`cn/interfaces/coa-delegation.md` §4.1。

**回放说了什么，谁能读。** 回放是用发起人的权限跑的，所以它的内容按“发起人本人开的对话”对待：只有发起人和管理员能读。对其他人：观测页的列表里没有这条会话，按 id 读（会话、对话记录、链路、立即评分、对话页的各个接口、记忆事件）一律 `404`；`…/results`、`/runs/compare`、`insights` 和优化建议里，评委关于它的文字不显示（`withheld: "other_members_conversation"`，分数、标签和数量保留），别人发起的优化器写出的建议整条不显示；会话选择器不提供它，它也不能被别人转成数据集或拿去评估。数据集本身仍按环境的共享设置共享。在这样的会话号下发起对话，每个入口都是 `404 chat.session_not_found`。
`GET /api/eval/replay-identity?agent_id=`（持有 `eval.run` 或 `agents.deploy` 的成员）在发起之前回答：回放会以调用者的身份发出、能不能发（`sendable`、`refusal {code, message}`）、每一轮带哪两部分（`needs {principal, coa}`），以及对经 COA 查数据的 Agent，调用者当前的登录到什么时候为止（`sign_in_expires_at`）——到点或登出之后回放不再发出。契约：`cn/interfaces/users-and-ownership.md` §7.3。

**回放发出的是谁写的提问。** 提问是评估数据里的，而评估数据是共享的：它可能是别人写的，也可能在你上次运行之后被改过——回放却是以**调用者**的身份发出的。调用者既没有写过、也没有运行过的提问，回放会被拒绝：`409 evaluation.replay_questions_unconfirmed`，`detail.questions {dataset_id, fingerprint, count, author, author_known, mine, needs_confirmation}`；请求里带上 `confirm_questions: "<这个 fingerprint>"` 才会发出。适用于 `POST /api/eval/runs`、`POST /api/eval/runs/{id}/rerun`、灰度的 `traffic` 动作，以及 `provider: harness_optimizer` 的建议（它的试跑发出的是调优集）。fingerprint 对应的正是将要发出的内容（取哪一部分、每一条提问）：任何人改过之后，旧的 fingerprint 不算确认。`GET /api/eval/replay-identity` 也接受这个范围——`dataset_id` | `cloud_dataset_id`（加 `dataset_version`）、`split`，重新评估时给 `run_id`——并返回同一个 `questions` 块（没有评估数据时为 `null`），控制台发起前的那一条提示据此写明是谁写的，并带上确认。只有每一条都是同一个人写的，才认得出是谁写的：别人追加过、改过其中一部分的评估数据，从创建者没有开过的对话里收集来的评估数据，以及台账里那一行已经删掉、或那一行现在的内容已经不是这一份的云端数据集，`author_known` 都是 `false`，所有人都要确认，管理员也一样。创建之后没有再动过、又没有创建者的评估数据，算管理员自己的。契约：`cn/interfaces/users-and-ownership.md` §7.4。

**发起人不能再操作之后，回放还会跑多久。** 盯着任务的线程轮询一次（评估运行是 15 秒），加上已经发出的那一轮。每次轮询都确认：账户仍然有效、角色没变、仍被授权这个环境、仍持有发起时用的那项权限（`eval.run`；灰度流量是 `agents.deploy`），以及被测 Agent 有没有变得需要这个任务没有拿到的凭据（它多了经 COA 查数据的工具：`evaluation.replay_target_changed`）。剩下的场景记为 `not_sent`，带着这个代码。登出只会停掉经 COA 查数据的 Agent 的回放；其余的回放会跑到任务结束。

**Agent 查数据要带着本人的令牌。** COA 只替一次调用所代表的那个人回答；没有点名任何人的调用会被拒绝（工具的错误里有 `coa.identity.no_user`），不按 COA 的服务身份回答。所以发布方式带不了提问人身份的 Agent（转换来的代码包、自带容器；网关没有挂拦截器时，平台的 `zip_runtime` 模板也算）、内置管理员发起的轮次、被别的 Agent 经 A2A 调起的 Agent，以及身份源连不上期间所有人的轮次，都从 COA 的工具拿不到数据；轮次本身照常应答。契约：`cn/interfaces/coa-delegation.md` §3、§4。

`/api/eval/runs` 通过有界运行队列(`eval_max_concurrent_runs`,上限 20)驱动评估 / insights 分析。一次运行是自托管评估 worker 上的一个作业(运行被分片时是几个):后端做计划;worker 回放数据集、等遥测落地、评审;评审记录写进账本(`eval_results`)。不调用任何托管的批量评估接口,行上的 `batch_eval_id` 就是作业 id。运行状态:`queued → invoking → waiting → evaluating → completed | failed | stopped`。每一行都带 `stop_requested`(操作员已请求停止,作业还没有停下)。

**一次评估覆盖谁的对话。** 被动范围（`session_ids` 或 `lookback_hours`）覆盖发起人的对话：
管理员发起的覆盖所有人的；成员（`eval.run`）发起的只覆盖该成员自己开的对话（连同派生的运行时会话，以及这个成员自己发起的回放的会话）。
成员给出的 `session_ids` 会被收窄到这些——别人的、无归属的、不存在的 id 一样被丢掉；成员的时间窗口从对话账本读取，不从遥测读取；
范围里没有自己的对话时返回 `409 run.no_own_sessions {scope: "own", requested}`，什么都不读。`log_source` 运行对成员返回 `403 run.log_source_admin_only`。
运行载荷带 `session_scope: {mode: "own" | "all", requested, evaluated}`（数据集回放和没有记录范围的运行为 null）。
在线评估由管理员发起：`POST /api/eval/online`、`PATCH`、`…/resume`、`POST …/reports` 为 `ADMIN`（403 `auth.forbidden`）；`…/pause` 与 `DELETE` 仍是创建者或管理员；
调度器每次扫描都按配置创建者当时的身份取样（成员创建的配置只抽该成员自己的对话；创建者账号失效的配置什么都不抽）。
`POST …/recommendations` 的证据取自同一范围（`409 recommendation.no_own_sessions`；`result.scope: {mode, left_out}`）。
**读取：**对非管理员，`GET /api/eval/runs/{id}/results`、`/runs/compare`、`GET /api/eval/online/{id}/results` 与 `…/reports/{batch}`、每个运行载荷的 `insights`、
`GET …/recommendations` 不返回涉及其他成员对话的文字——`explanation`、抽取摘录、洞察聚类的 `description` / `subCategories` / 各会话的行、建议的 `result` 文本——
并标记 `withheld: "other_members_conversation"`；分数、标签和计数保留。采纳或修改被保留的建议返回 `403 recommendation.withheld`。
契约：`docs/cn/interfaces/users-and-ownership.md` 第 7.2 节。

`POST /api/eval/runs` 还接受可选的 `name`（1–64）与 `description`（≤ 1000）——控制台 V2 以命名的评估任务列出运行——每一行都带这两个字段（未命名时为 null）以及 `updated_at`。每一行还带 `hidden: {agent, dataset}`：当 Workspace 隔离对调用方隐藏了该运行引用的数据集（本地行或云端存储）或 Agent 时，引用保留 id，`dataset_name` / `agent_name` 为 `null` 且该标志为 `true`——控制台渲染占位符；管理员、运行的创建者与 shared 模式始终读到名称。

每个运行行（列表、详情、创建、停止、重新检查、再评一次）还带 `snapshot`：该运行评估的 Agent 版本，`{seq, source}`，`seq` 是 Agent 配置快照的序号（Agent 页面上的「快照 #N」）。`source` 取 `stamped`（提交时记录：已部署到 AWS 的最新快照——仍在部署中的快照并不是运行实际调用的版本）、`inferred`（没有记录版本的行，按快照时间线推断：运行创建时已部署的最新快照，没有则取最早的快照）或 `observed`（时间窗口 / 选定会话 / 日志流运行，其会话早于运行本身：取运行创建时线上的版本）。日志来源运行、没有已部署快照的 Agent，以及早于所有快照、且在该运行与最早快照之间 Agent 又成功部署过的运行（无法确定评估的是哪个版本）为 `null`。推断出的版本从不回写。

| Method | Path | 用途 |
|---|---|---|
| `GET` | `/api/eval/runs?limit&offset&mode&agent_id` | 最新在前的分页 `{runs, total, limit, offset}` |
| `GET` | `/api/eval/runs/{run_id}` | 单个运行(分数 / insight 树 / `batch_eval_id` / `budget_stops` / `scenario_failures`——重试后仍失败而被跳过的模拟用户场景，其余场景照常运行，`[{scenario_id, retries, code, error}]`（无则为 `[]`；所有场景都失败时运行才失败——回放失败的预定义场景记在 `session_failures` 中）/ `errors` / `session_failures` / `error` / `stop_requested`)。 |
| `GET` | `/api/eval/scorecard?agent_id=` | **Agent 评分卡**，只读账本（不调用 AWS）→ `{runs, agents, truncated}`。`runs` = 环境中查看者可见的评估器模式运行（不含 insights 运行；环境隔离时按运行创建者的规则过滤，且查看者看不到的 Agent 的运行会被去掉），取最新的 1000 个，按时间正序（截断了更早的运行时 `truncated: true`）：`{id, name, agent_key, status, error, created_at, updated_at, evaluators, scores, sessions, scope, dataset_name, dataset_version, benchmark, snapshot, created_by_name}`。`agent_key` 为 Agent id，日志来源运行为 `logs:<service_name>`。`scope`：`dataset` \| `cloud` \| `window` \| `sessions` \| `logs`。`benchmark` = `{kind, key, label, dataset_id, revision, size}`：本地数据集为 `dataset` / `ds:<id>`，label 为其当前名称（数据集已删除时为运行上存储的名称），`revision` 为运行所回放用例的指纹（对规范化后的场景做 sha256 取前 16 位十六进制；没有记录的行为 null）；云端数据集为 `cloud` / `cloud:<id>`，`revision` 为 `v<N>`（固定版本）或 `draft:<fingerprint>`；所有被动运行（时间窗口、会话、日志）都归入该 Agent 的 `live` 基准（`key: "live"`，label / revision 为 null）。`size` 为回放的场景数。`agents`（按最近评估倒序）= `{key, agent_id, name, method, log_source, deleted, current_seq, versions: [{seq, aws_version, created_at, created_by_name, note}]}`——`current_seq` 是已部署的最新快照；已删除的 Agent 保留其运行，使用存储的名称，版本时间线为空。带 `agent_id` 时只读该 Agent（可见时即使还没有运行也会列出），每个版本另带 `changes`：相对其之前已部署的最新快照的差异分组（`prompt`、`model`、`tools` 等）。**隔离：** 数据集对查看者不可见的运行保留 `dataset_id` / `benchmark.key`，但 `dataset_name: null`、`benchmark.label: null`、`benchmark.hidden: true`、`hidden: {agent: false, dataset: true}`（`benchmark.hidden` / `hidden` 始终存在）；管理员、创建者与共享环境看到名称 |
| `GET` | `/api/eval/runs/compare?a=&b=` | **并排比较两次运行** → `{runs: {a, b}, alignment, alignment_reason, cases, results, config}`。两次运行都必须是已结束的评估器运行（否则 422 `run.compare_unsupported`）；不存在、属于其他环境或被隐藏 → 404 `run.not_found`。`runs.*` 为运行行加上其 `benchmark`。`alignment`：`scenario`（两次运行都记录了每个会话回放的场景——`EvalRun.scenario_map`）、`order`（没有该映射的运行，仅当它没有跳过任何场景、且会话数恰好等于其数据集当前用例（或其固定的云端版本）的场景数时按位置配对）或 `none` 并附 `alignment_reason`（`live_traffic`、`different_benchmark`、`scenarios_skipped`、`session_count_mismatch`、`dataset_unavailable`——已删除、无法读取或对查看者隐藏）：只比较总体分数，不读取任何结果。对齐时，`cases` = `[{scenario_id, input, a: {session_id, results} \| null, b: …}]`，按 B 的场景顺序排列，其后是只有 A 有的场景（`input` ≤ 200 个字符），带每一侧的评审记录（每侧读一次账本，与 `GET /runs/{id}/results` 相同）；`results` = `{a: {available, reason?, detail?, truncated?}, b: …}`——某一侧无法读取时只影响该侧（其用例的 `results` 为空）。两个版本都已知且不同时，`config` = `{agent_id, from_seq, to_seq, between: [{seq, aws_version, note, created_at, created_by_name}]}`（`between` 为较小序号之后直到较大序号的快照）；同一版本时为 `{same: true, agent_id, seq}`；版本未知、不是同一个 Agent 或该 Agent 对查看者隐藏时为 `null`。差异本身由 `GET /api/agents/{id}/snapshots/diff?from_seq=&to_seq=` 提供。每一侧为运行负载（隔离下 `dataset_name` / `agent_name` 按 `GET /api/eval/runs` 的规则遮蔽）加 `benchmark`；数据集对查看者隐藏时其 `label` 为 null、`hidden` 为 true |
| `GET` | `/api/eval/runs/{run_id}/results` | **终态评估器运行的逐会话评审记录** —— `{available, sessions: [{session_id, results: [{evaluator_id, level, score, label, explanation, error_type, error_message}]}], count, truncated}`。运行行只保存每个评估器的平均分;每个评估单元的评审记录(分数、标签、理由)是 `eval_results` 里的一行,运行评审期间从作业的结果写入,该路由读的就是这些行。会话顺序与运行的 `session_ids` 一致。无可读内容时返回 `available=false` + `reason`(`insights_run` \| `no_batch`——没有下发过作业 \| `run_active` \| `stream_missing`——这次运行没有结果行 \| `unreadable` + `detail`)而非错误。不存在 → 404 `run.not_found` |
| `POST` | `/api/eval/runs` | 启动运行(范围四选一:`dataset_id` \| `cloud_dataset_id` \| `session_ids` \| `lookback_hours`)→ 201。`session_source: "logs"`（仅用于展示，只能搭配 `session_ids` 范围，否则 422 `run.session_source_scope`）把范围记为 `dataset_name` `logs:<n>`，与 `window:<N>h` 相同。**评估对象**：`agent_id` 与 `log_source {service_name, log_group_names[1..10]}` 二选一（否则 422 `run.target_required`）。`log_source` 运行评估已在 CloudWatch 中的遥测，不指定平台 Agent：作业从所给的日志组里读 `service_name` 的 span，只支持被动范围（`session_ids` / `lookback_hours`；数据集范围 → 422 `run.log_source_scope`），每个日志组必须存在（422 `run.log_group_missing`，`detail.missing`），开启登录时这个来源还必须是本环境的（422 `run.log_source_not_in_environment`；`cn/interfaces/users-and-ownership.md` §7.5）。运行行回显 `log_source`，`agent_id` 为 `""`，`agent_name` 为服务名称。`cloud_dataset_id` 范围可附带 `dataset_version`(已发布版本号,如 `"2"`,绝不是 `DRAFT`;省略即草稿):版本必须是该副本已发布的版本之一(否则 422 `run.dataset_version_unknown`,不创建运行行),运行回放的就是这份快照里的示例。`dataset_version` 搭配其他范围 → 422 `run.dataset_version_scope`。每个运行行都回显 `dataset_version`(草稿、本地、session 与时间窗口运行为 `null`)。**评估器**（`evaluators` 模式，默认）：省略 → 内置集合；显式 `evaluators: []` → 在创建任何行之前 422 `run.no_evaluators`（什么都不评分的运行会被拒绝；insights 运行忽略该字段）。**insights 时间窗口**（`mode: insights` + `lookback_hours`）：窗口在请求时即解析为 session id（一次 Logs Insights 查询）；零个 session → 在创建任何行或作业之前 409 `run.no_sessions`（`detail.lookback_hours`），否则运行行从创建起就带有解析出的 `session_ids`。evaluators 模式的窗口仍在队列 worker 上解析。**拒绝优先级：**先判目标状态——`deploying` / `failed` / `deleted` / 不可见的 `agent_id` 返回 `400 agent.not_active`——再校验请求体（显式 `evaluators: []` 返回 `422 run.no_evaluators`、`422 run.target_required` 等），最后查找范围（`404 dataset.not_found`）；因此非活跃 Agent 上的 `evaluators: []` 读到的是 400 而非 422。 |
| `POST` | `/api/eval/runs/{run_id}/stop` | **停止活跃运行** → 202 返回该运行。作业已经下发(`batch_eval_id` 非空)的运行,写入该作业的取消标记:worker 在下一个检查点停下(回放时在两条提示词之间,评审时在两个会话之间),已评判的会话保留结果,轮询器把运行记为 `stopped`,附带这些部分分数 / insight 树以及 `error = "stopped by operator"`。过了宽限期 worker 还没停,就结束它的运行时会话。仍在 `queued` 的运行在本地取消(队列跳过它,什么都不下发),立即返回 `stopped`。终态运行(`completed` / `failed` / `stopped`)→ 409 `run.not_active`;不存在 → 404 `run.not_found` |
| `POST` | `/api/eval/runs/{run_id}/recheck` | `eval.run`——**重新读取失败运行的作业** → 202 返回该运行。仅适用于下发过作业（`batch_eval_id` 非空）的 `failed` 运行：把作业写在制品桶里的东西再读一遍。作业已结束时按轮询器的方式落定该行（例如带分数的 `completed`，或带作业自身原因的 `failed`），仍在运行时该行回到 `evaluating` 并重新开始轮询，什么都没留下的作业让运行彻底失败。只读——不会重新运行。其他运行 → 409 `run.not_recheckable`；不存在 → 404 `run.not_found`。每次等作业都受 `eval_batch_wait_s` 限制（默认 7200 秒，每 15 秒轮询一次）；超时的运行以「evaluation job still running after the N-minute wait …」失败，可在 V2 任务详情中重新检查 |
| `POST` | `/api/eval/runs/{run_id}/rerun` | `eval.run`——**在相同范围上再次评估该运行的对象** → 201 返回新运行，与 `POST /api/eval/runs` 的启动方式完全相同：相同的校验与可见性拒绝（包括源运行存储的评估器列表为空时的 422 `run.no_evaluators`）；调用者即新运行的创建者（没有按人预算门）。请求体 `{name?}`（1–64；默认 `<原名称> · 再评`）。评估对象（Agent 或 `log_source`）、评估器和描述保持不变，数据集也相同（云端运行固定的 `dataset_version` 仍然固定，草稿仍是草稿——用例会重新读取），或使用相同的时间窗口长度（`window:<N>h` → `lookback_hours: N`）。模拟用户数据集使用平台当前的用户模拟模型（`eval_actor_model_id`）。选定会话或日志流运行（只会重复给同一批会话打分）以及 insights 运行 → 422 `run.rerun_unsupported`；不存在 → 404 `run.not_found`**拒绝优先级：**与 `POST /api/eval/runs` 相同——先是源 Agent 的状态门禁（`400 agent.not_active`），再是存储请求体的校验（`422 run.no_evaluators`），最后是数据集查找（数据集已删除时 `404 dataset.not_found`）。 |
| `DELETE` | `/api/eval/runs/{run_id}` | `eval.run`——**移除没有产出结果的运行**（`failed` / `stopped`）的账本行 → `{deleted, run_id, status, aws_batch_left_in_place}`。只删账本行：下发过的作业写在制品桶里的东西保持不动，`aws_batch_left_in_place` 是那个作业的 id（没有下发过为 null）。`completed` 运行是评估历史，活跃运行须先停止 → 409 `run.not_deletable`；不存在 → 404 `run.not_found`。评估页运行表和评估资产 NEXT STEPS 历史在这类行上显示 ✕ |
| `GET` | `/api/eval/recommendation-providers` | **控制台可提供的推荐生成器** → `{providers: [{id, label, requires_source, supports, models: [{model_id, label, available}], default_model_id, enabled}]}`（默认 `gepa_lite`；`harness_optimizer` 仅在环境开启后 `enabled`）。不调用 AWS |
| `GET` | `/api/eval/runs/{run_id}/recommendation-inputs` | **基于该运行的优化建议将改写的内容** → `{source, system_prompt, tools: [{name, description, origin}], notes, agent_method, accept_eligible, accept_ineligible_reason, evaluators, excluded_evaluators, default_evaluator, eligible, reason_code, tools_eligible}`。`source: "spec"` = Launchpad Agent 配置（它的系统提示词，以及配置里点到的工具：注册表里挂的工具、平台工具包、代码包里 `@tool` 的文档字符串）；`"manual"` = 无可读内容（配置里两样都没有、日志来源的运行、已删除或对调用者隐藏的 Agent），控制台要求用户填写两项输入。网关提供的工具只在运行时存在，要手工添加。`evaluators` = 所有可作为优化目标的评估器，形如 `[{id, name, level, group: run\|builtin\|custom, recommended}]`：该运行自身的评估器在前，其后是两个推荐的目标（`Builtin.GoalSuccessRate` / `Builtin.Helpfulness`，`recommended: true`），再是其余内置评估器和本 workspace 的自定义评估器。`excluded_evaluators` = `[{id, reason}]`，列出不能作为目标的评估器：`lower_is_better`（惩罚型分数）、`ground_truth`（轨迹匹配器、读取 `{expected_response}` 等占位符的评审、读取参考答案的托管代码评估器）、`categorical`（非数值评分）、`unavailable`（该运行用过但已不存在）。`POST` 使用相同规则（422 `recommendation.evaluator_<reason>`）。`accept_eligible` 说明接受系统提示词建议时能不能重新发布该运行的 Agent（`accept_ineligible_reason`：`agent_missing` · `method` · `system_preset` · `converted_locked`）。`eligible` 为 false 时 `reason_code` 是 `run_not_completed`，已完成但没有结果行的运行是 `run_no_batch`。没有会话 id 的运行（时间窗口运行）`tools_eligible` 为 false |
| `GET` | `/api/eval/runs/{run_id}/recommendations` | 从该运行启动的优化建议，最新在前 → `{recommendations: [{id, kind, recommendation_id, status, input_source, system_prompt, evaluator, optimized_toward, tools, skipped_tools, result, error, accepted, edits, final_prompt, …}]}`。一条建议是评估 worker 上的一个提供方作业，`recommendation_id` 是它的作业 id。每次读取时按作业的状态刷新未终态的行（无后台轮询）；结束但没有产出文本的作业显示为 `FAILED` 并附作业自身的错误 |
| `POST` | `/api/eval/runs/{run_id}/recommendations` | `eval.run`——**启动优化建议** `{kinds: ["system_prompt" \| "tool_descriptions"], input_source, system_prompt?, evaluator?, tools?: [{name, description}], provider?, model_id?, confirm_questions?}` → 201 `{recommendations}`（证据里去掉了留出集的场景时另带 `held_out_excluded`）。每种类型在评估 worker 上起一个提供方作业：`gepa_lite`（默认）对该运行评判过的会话做反思；`harness_optimizer` 还会以调用者的身份回放数据集的调优集。证据是该运行的会话和它们的 `eval_results` 行。仅限有结果行的 `completed` 运行，否则 409 `recommendation.run_not_completed` / `run_no_batch`；没有 Agent 的运行 → 422 `recommendation.provider_needs_agent`；提供方不存在或没开启 → 422 `recommendation.provider_unknown` / `provider_disabled`；提供方不生成的类型 → 422 `recommendation.kind_unsupported_by_provider`；提示词为空 / 无工具 / 工具缺描述 → 422 `recommendation.system_prompt_required` / `tools_required` / `tool_description_required`；会话全是对抗场景或全在留出集里的运行 → 409 `recommendation.only_adversarial_sessions` / `only_held_out_sessions`。所有拒绝都发生在提交第一个作业之前，不会出现一种类型已启动、另一种未启动的情况；不能当目标的评估器 → 422 `recommendation.evaluator_<reason>`（不存在 → 400 `recommendation.evaluator_unknown`）。结果供查看和复制；只有下面的接受路由会应用建议 |
| `POST` | `/api/eval/runs/{run_id}/recommendations/{rec_id}/accept` | `agents.deploy`——**接受**一条 `COMPLETED` 的系统提示词建议，发布为该运行的 Agent 的新版本 → 202 `{agent, job_id, deployment_id, recommendation}`。请求体 `{system_prompt?}`：审阅后的文本，省略即按生成的建议。与 `POST /api/agents/{id}/redeploy` 使用相同的校验和 update 模式部署任务，带着这份提示词重新发布该 Agent（新版本，`DEFAULT` 随之切换）。建议改写的是*线上*提示词，其中已含平台追加的 `## Knowledge bases` 段落，因此会先剔除该段。行上记录 `accepted {by, at, agent_id, previous_version, job_id, deployment_id}`（列表路由随之返回）；只能接受一次 → 409 `recommendation.already_accepted`；工具描述建议 → 400 `recommendation.accept_kind`；未完成或无文本 → 409 `recommendation.not_completed`；重新发布也改不了提示词的 Agent（方式不是 `harness` / `zip_runtime`、系统预置、转换来的代码包）→ 400 `recommendation.accept_not_harness` `{method, reason}`；Agent 不是 `active` → 409 `recommendation.agent_not_active` |
| `POST` | `/api/eval/runs/{run_id}/recommendations/{rec_id}/revise` | `agents.deploy`——**发布对已接受建议的手动修改**，请求体 `{system_prompt, expected_version}` → 202 `{agent, job_id, deployment_id, recommendation}`：经与接受相同的路径（相同的适用条件、创建者或管理员、预置 / 已转换的拒绝；快照备注 `recommendation edited`）在线上版本之上发布该 Agent 的新版本，记录到 `accepted.edits[] {by, at, version_before, job_id, deployment_id, system_prompt}`。按版本锁定：Agent 必须仍为 `active` 且处于 `expected_version`——先校验，再在发布事务中以比较并设置占用，因此并发发布会得到 409 `recommendation.version_moved {expected_version, current_version}`；尚未接受 → 409 `recommendation.not_accepted`（由接受承载修改）；为空 → 422 `recommendation.accept_prompt_empty`。行数据新增 `edits` 与 `final_prompt`（修改的起点文本） |
| `GET` | `/api/eval/queue` | `{running, queued, locked, max_concurrency}`——取消的运行立即离开队列,计数只覆盖活跃运行 |

## 控制台在线评估 API / Console Online Evaluation API

`/api/eval/online/*` 管理**在线评估配置**:按采样比例持续给真实会话打分。账本里的行就是配置:评估器、采样率、
会话超时、过滤条件、模式和执行状态都是它的列,不从任何托管服务读回。后端里的调度器扫描每个 ENABLED 配置的日志组,
找出空闲的会话、抽样,把作业下发给评估 worker;评审记录写进账本(`eval_results`)。契约:evaluation-engine.md §17。
配置按 `owner` 归类:`agent`(在这里创建)、`experiment`(`can_*` 金丝雀 arm，以及名字是 `exp_*` 的配置（本构建不创建），只读)。

| 方法 | 路径 | 结果 |
|---|---|---|
| `GET` | `/api/eval/online?scope=mine\|all` | `{configs, total}`:最新在前,含 `owner`、双状态、`failure_reason`、evaluators、采样率、超时、`duplicate_enabled`(同一个 agent 上有两个 ENABLED 的 agent 配置)、`results_log_group`。成员默认(`mine`)只列自己创建的配置;`all` 再加上自己创建的 Agent 上的配置;管理员两种都列全部 |
| `POST` | `/api/eval/online` | 为活跃 agent 创建,或用 `log_source {service_name, log_group_names[1..10]}` 代替 `agent_id`、为本环境的一个日志来源创建:`{agent_id, mode: scores\|insights(默认 scores), evaluators[1..10](scores 模式), insights[1..3] ⊆ Builtin.Insight.FailureAnalysis\|UserIntent\|ExecutionSummary + clustering_frequencies[0..3] ⊆ DAILY\|WEEKLY\|MONTHLY(insights 模式), sampling_percentage 0.01–100(省略 → scores 10 / insights 100), session_timeout_minutes 1–1440(15), filters[0..5], description?, enable_on_create(true)}` → 201 行(`status: ACTIVE`;`execution_status` 为 `ENABLED`,没有 `enable_on_create` 时为 `DISABLED`)。配置在创建时固定 `judge` 模型角色当时的模型。混用两类 → 422 `online_eval.mode_conflict`;行带 `mode`(由 `insights` 非空推导) |
| `GET` | `/api/eval/online/{config_id}` | 完整详情(`filters`、`data_source {log_groups, service_name}`、`judge_model_id`;`execution_role_arn` 恒为 null:作业以评估 worker 的角色运行) |
| `PATCH` | `/api/eval/online/{config_id}` | 仅 `owner=agent`:`description, sampling_percentage, session_timeout_minutes, filters` 之任意,加上本模式自己的分析字段——`evaluators`(scores)或 `insights` / `clustering_frequencies`(insights;完整列表,`[]` 频率即清除聚类);另一类 → 422 `online_eval.mode_conflict`,模式不可变。请求体是**封闭的**：任何其他键——受保护的 `agent_id` / `mode` / `config_id` 或拼写错误——都是 422 `validation.invalid_request`（`detail[].type: extra_forbidden`，指明该键），且行不变；不会静默忽略 |
| `POST` | `/api/eval/online/{config_id}/pause` · `/resume` | 切换 `execution_status`(`agent` 持有的配置;`experiment` 的 arm 要等所属金丝雀结束)。恢复之后从那一刻起抽样:暂停期间活跃过的会话不补 |
| `DELETE` | `/api/eval/online/{config_id}` | 删掉 ledger 行和它的抽样记录(`agent` 持有的配置);结果行保留,响应里带 `results_log_group` |
| `GET` | `/api/eval/online/{config_id}/results?range=1h\|6h\|24h\|7d` | 按时间窗口读该配置的 `eval_results` 行:每个 evaluator 的均值 / 计数 / 会话数 / 标签分布、按时间分桶的趋势、最近 ≤50 条带 judge 解释的记录、错误计数 |
| `GET` | `/api/eval/online/{config_id}/reports` | insights **报告** = 对该配置抽样过的会话做的 insights 运行:`{config_id, mode, reports[{batch_id, name, status, run_status, created_at, updated_at, insights, sessions{completed, failed, in_progress, total}, origin: console, run_id, error}], aws_unavailable}` 最新在前——运行账本里 `EvalRun.dataset_name == "online:<config_id>"`、调用者有权读的那些行(`aws_unavailable` 恒为 `false`:不查任何远端) |
| `POST` | `/api/eval/online/{config_id}/reports` | 立即出报告 `{range: 1h\|6h\|24h\|7d(24h)}` → 202 `{run_id, status, queue_position}`:仅 agent 持有的 insights 配置(否则 403 / 422);经有界运行队列提交 `EvalRun(mode=insights, dataset_name="online:<config_id>")`,覆盖该配置在窗口内**采样过**的会话,用配置的 insights;窗口内没有抽到会话 → 409 `online_eval.no_sampled_sessions` |
| `GET` | `/api/eval/online/{config_id}/reports/{batch_id}` | `{batch_id, name, status, created_at, updated_at, time_range, sessions, insights{failures, userIntents, executionSummaries}, error_details}`(该运行的 insight 树,与运行页的 insights 运行相同);这个 id 不是该配置的报告时 404 `online_eval.report_not_found` |

错误码:`online_eval.no_telemetry`(400,agent 还没有遥测日志组,先跑一次会话;或点到的日志组不存在)、`online_eval.evaluator_unsupported`(400)、
`online_eval.read_only`(403; 实验/金丝雀臂配置只读——其所属金丝雀或实验结束后可暂停/恢复; 实验配置附带 `owner_run`)、`online_eval.not_found`(404)、`online_eval.no_sampled_sessions`(409)、
`online_eval.target_required` / `online_eval.log_source_not_in_environment` / `online_eval.invalid_filter` / `online_eval.bad_range`(422)。
结果最早在会话空闲 `session_timeout_minutes` 之后出现;ENABLED 配置用来打分的自定义 evaluator 不能做影响打分的修改,任何配置点到的自定义 evaluator 不能删除(409 `evaluator.in_use`,见评估器 API)。

在线评分也出现在查看会话的地方:

| Method | Path | Result |
|---|---|---|
| `GET` | `/api/observability/sessions/{session_id}` | 会话详情附带 `online_scores: {configs[{config_id, config_name, owner, agent{id,name}?, records[{time, evaluator_id, level, score, label, explanation, trace_id}]}], total, unavailable, configs_exist}`——该会话在所有配置下的结果记录(agent 持有的块排在最前),从账本的 `eval_results` 行读取。失败降级:读取失败只置 `unavailable: true`,绝不影响追踪与对话记录;`configs_exist` 表示 workspace 是否有 agent 持有的配置(结果与配置都没有时 UI 隐藏该区块) |
| `GET` | `/api/observability/sessions/{session_id}/transcript` | 只取对话内容——返回 `{session_id, transcript}`，`transcript` 结构与会话详情相同（控制台对话的 `turns` 是对话台账里最新的 500 条 user / agent 行，从一条提问开始；`omitted` 是它们之前还有多少条更早的行，页面在第一轮上方写明），**不**跑 Logs Insights 查询（V2 评估结果抽屉用它）。可选 `agent_id` 用于归属没有账本记录的会话（其他 workspace 的 id 会被忽略）；再加上可选的 `since`（其首个 span 的 ISO 时间），Memory 中没有内容的会话可从该 Agent 的 runtime 内容日志重建对话——会话详情也以自身的首个 span 时间这样回退。没有 Memory 事件的评估会话从 runtime 的 otel-rt-logs 内容记录重建对话；Harness 读其 backing runtime 的日志组（`harness_<name>-<id>-DEFAULT`），关闭记忆的 Harness 只有这一份记录。评估运行回放出的会话（其 `scenario_map` 的键）两个参数都不需要：由该运行提供 Agent 与开始时间，`transcript` 带 `source: "eval"` 与 `run_id`；看不到该运行的成员得到 `404 observability.session_not_found` |
| `GET` | `/api/observability/traces/{trace_id}?range=` | 链路瀑布图 `{trace_id, range, meta{root_operation, service, agent, session_id, session_ids[], start, duration_ms, span_count, llm_count, status: ok\|error, tokens{input,output,cache_read,cache_write,total}, malformed{rows, attrs, status, resource}}, tree[], spans[]}`。**`meta.malformed`：**Logs Insights 结果中不是 OTEL span 对象的行绝不会导致 500——非 JSON 或非对象的 `@message` 行被跳过（`rows`），`attributes` / `status` / `resource` 不是对象的 span 以空值渲染（`attrs` / `status` / `resource`）——每次跳过或降级都在此计数，并在后端日志中按 trace 打印一条 `WARNING`，只列形状、绝不含行内容。干净的导出四项均为 `0`；非零意味着瀑布图显示的 span 比该 trace 实际拥有的更少或更简。 |
| `POST` | `/api/observability/session-previews` | 只读（用 POST 只是为了携带每个会话的开始时间）。请求体 `{sessions: [{session_id, first?}]（1–20 个）, agent_id?}` → `{previews: [{session_id, available, reason, input, output, user_turns}]}`——每个会话的首条用户输入、最后一条 Agent 回复（各截断至 600 字符）与用户轮次数。数据来源与 `/transcript` 相同，并行读取，但不统计长期记忆记录（V2 创建评估任务里「Agent 轨迹」选择器用它，每次读一页）。`agent_id` 用于归属没有账本记录的会话；`first`（会话列表中的首个 span 时间）让这类会话可回退到该 Agent 的 runtime 内容日志。调用方无权查看或读取失败的会话仍保留该行，`available: false` 并给出 `reason`（`not_found` · `read_failed` · `not_platform_session` · `memory_unavailable` · `no_turns`） |
| `GET` | `/api/overview/online-quality` | 「在线质量 · 24h」tile:`{range: "24h", mean, scores, sessions, agents, configs, evaluators[{evaluator_id, mean, count, polarity}], cached}`——对每个 (evaluator, agent 持有配置) 组合按计数加权求均值,lower-is-better 的 evaluator 取 `1 − mean`,因此 tile 始终「越高越好」;`evaluators[].mean` 保持原始值;`configs` 统计 workspace 内 agent 持有的配置数(账本),`agents` 统计有评分的 agent 数,因此「已配置但尚无评分」与「没有配置」可区分。按 workspace 缓存 120 秒并单飞,`force=true` 绕过;没有 agent 持有配置的 workspace 直接返回空载荷。数字只统计调用者有权查看的配置（自己创建的、以及自己创建的 Agent 上的；管理员是全部），按成员缓存，`scope: own \| environment` 写明是哪个范围 |

## 控制台可观测 API——会话即时评分 / Console Observability API

可观测会话详情(`/observability?session=<id>`)可以**立刻**对会话打分:后端在自己的进程里运行评估引擎。
这是评估运行(异步、持久化、按数据集 / 会话 id / 时间窗口取范围)与
在线评估(抽样、持续)之外的第三种评分模式:

| 模式 | 由什么发起 | 在哪里运行 | 时延 | 结果存放 |
|---|---|---|---|---|
| 评估运行 | `POST /api/eval/runs` | 评估 worker 上的一个作业 | 分钟级,轮询 | 账本 `EvalRun` + `eval_results` |
| 在线 | `POST /api/eval/online` | 调度器下发到评估 worker 的作业 | 持续,在会话空闲超时之后 | 账本 `eval_results`,按配置和按会话读回 |
| **即时** | **`POST /api/observability/sessions/{id}/evaluate`** | **后端进程** | **同步,每个 evaluator 一次 judge 推理** | **仅响应体——不持久化** |

| Method | Path | Body / Result |
|---|---|---|
| `POST` | `/api/observability/sessions/{session_id}/evaluate` | Body `{evaluator_ids: string[](1..5,内置或自定义的 id), range?: "1h"\|"6h"\|"24h"\|"7d"(默认 24h)}`。先用一条 Logs Insights 查询找出该会话的 span 所在的日志组,再由引擎读出会话、用每个 evaluator 评审。返回 `{session_id, range, span_count, results[{evaluator_id, evaluator_name, evaluator_arn, value, label, explanation, span_context{traceId} \| null, token_usage{input,output,total}, error_code, error_message}], extraction_check}`。带 `error_code` 的结果是该 evaluator 的**部分失败**(仍返回该行,请求仍为 200)。线上会话没有 ground truth,读它的 evaluator 会被拒绝。 |

错误:`observability.session_spans_missing`(409——所选范围内尚无该会话的 span 记录;
`detail.hint` 说明调用完成后 span 需要几分钟才会落地)、`observability.too_many_evaluators`(422)、
`observability.evaluator_needs_ground_truth`(422)、`run.evaluator_not_found`(422——evaluator id 不存在)、
标准的 `validation.invalid_request`(422——超过 5 个 id、空列表、范围或 id 形状不合法)、
`observability.query_failed`(502——Logs Insights 失败/超时)。别的成员的对话回 `404 observability.session_not_found`。结果**绝不写入台账**;
可随时重跑(每次运行按 evaluator 各计一次 judge 推理)。

## 控制台 Workspaces API——成员可见性 / Console Workspaces API: member visibility

决定成员在一个 workspace 里创建的资源对谁可见（上游 #262 / #263）。中枢全局、
仅管理员；目标是路径参数，与 grants 相同。

| 方法 | 路径 | 权限 | 结果 |
|---|---|---|---|
| `GET` | `/api/workspaces/{workspace_id}/settings/visibility` | 管理员 | `{resource_visibility: "shared" \| "isolated"}`——缺失或未知的存储值按 `shared` 读取。未知 id 返回 `404 workspace.not_found`。`GET /api/workspaces` 的每一行同样带 `resource_visibility` |
| `PUT` | `/api/workspaces/{workspace_id}/settings/visibility` | 管理员 | 请求体 `{resource_visibility: "shared" \| "isolated"}` → 存储后的值；其他值返回 `422`。不改动任何资源，自每位成员的下一次请求起生效（workspace 行每次请求重新读取）。对尚未 bootstrap 的 workspace 同样可用 |

**`isolated` 改变了什么。** 成员只有在资源的 `created_by` 是自己的 `users.id`、为 `null` 或指向一位
*当前*管理员时才能看到它；管理员看到全部。被隐藏的资源返回该种类**既有**的 not-found——
`dataset.not_found`、`run.not_found`、`pipeline.not_found`、`online_eval.not_found`、
`evaluator.not_found`、`canary.not_found`、`kb.not_found`、`memory.not_managed`、`agent.not_found`（所有
`/api/agents/{id}*` 与 `/api/chat/{id}*` 路由、`/v1`）、`job.not_found`、`registry.record_not_found`
（被隐藏 Agent 的 A2A 记录）、`memory.actor_not_found`——因此被隐藏的 id 与不存在无法区分，且在任何
AWS 调用之前、在策略门禁之前就返回。列表在 SQL 中先过滤再计算 `total` / 分页（`GET /api/eval/runs`、
`/api/runtime-canaries` 过滤后再截断）；创建时的引用会被校验（`POST /api/eval/runs`、
`/api/eval/pipelines`、`/api/eval/datasets/from-sessions`、金丝雀动作：被隐藏的数据集或运行视同
不存在；被隐藏的自定义评估器视同未知——`run.evaluator_not_found`、`online_eval.evaluator_unsupported`、
`canary.evaluator_unsupported`）。Agent：`POST /api/agents` 与
`…/redeploy` 拒绝调用者看不到的知识库 / 记忆绑定（`kb.not_found` / `agent.memory_not_managed`；重新发布
只校验相对已存 spec **新增**的绑定），以及只有调用者看不到的 Agent 才带着的、不建记录直接挂载的技能文件
（`agent-skills/<id>/<名>/`；422 `agent.reference_missing`，`kind: skill`——与别的桶的路径回答相同）；持有者被隐藏时 `agent.name_exists` 409 的 `agent_id` 为 `null`；
知识库摘要 / 详情在 `attached_agents`（仅可见名称）旁
带 `attached_agent_count`（全部挂载 Agent 数）；`memory.in_use` / `kb.has_attached_agents` /
`identity.connection_referenced` 的 409 保留真实数量但只列出可见 Agent。`/v1`：访问凭证看到的就是它的**账户当前**
看得到的——被隐藏的 Agent 调用时返回 `404 agent.not_found`、不出现在 `GET /v1/agents`；管理员的访问凭证
不受限制。可归属于被隐藏 Agent 的可观测行（trace、会话、Chat 链路追踪栏
`GET /api/traces/{session_id}`）被丢弃，其详情返回 `404`；Memory 控制台中 `<被隐藏 Agent>__<human>` 的
actor 及携带它们的会话 / 命名空间被丢弃或返回 `404`。概览：`registry_assets.agents` 按 viewer 计算；`active_sessions`
在两种模式下都只数调用者自己发起的对话（`sessions_scope: own`；管理员的是本环境的全部，`environment`——
users-and-ownership §7.5）。评估的数字在两种模式下
都只统计调用者有权查看的评估——自己发起的、以及自己创建的 Agent 上的；管理员是本环境的全部
（users-and-ownership §7.6）——并写明范围：`eval_runs` / `eval_pass_rate` / `services.evaluation`
带 `eval_scope: own | environment`，`GET /api/overview/online-quality`（按成员缓存）带 `scope`。内部路径（部署、恢复、worker、purge、预置）永不过滤。成员自己的 `/v1` 访问凭证和
自己的聊天会话在两种模式下都只属于本人；策略保持共享。**按 id 访问聊天会话。** 聊天会话在两种模式下都是个人的：
`GET …/history`、`GET …/memory?session_id=`、`POST …/sessions/{sid}/stop`、重新接入流以及携带已有
`session_id` 的 `POST /api/chat/{agent}`，在 `shared` 与 `isolated` 下一律对其他成员的会话返回
`404 chat.session_not_found`（本人会话，或管理员的任何会话——同一解析器 `routers/chat._session_for`）。
可观测的按 id 界面（`GET /api/traces/{sid}`、可观测会话 / 对话记录 / 链路详情、预览、即时打分）、
可观测的 `traces` / `sessions` 列表和记忆页按用户的读取，在**两种模式下**都受同一“自己的会话”谓词约束：
其他成员的会话返回 `observability.session_not_found` / `observability.trace_not_found` / `chat.session_not_found`，其行被丢弃；管理员读得到全部。
评估页的两个会话选择器（`GET /api/eval/agents/{id}/log-streams`、`GET /api/eval/log-sessions`）同样丢弃这些行；账本行没有创建者的会话归它的第一个 actor。
可观测、评估和记忆的读取接口同时要求成员权限（`agents.deploy | eval.run`、`eval.run | agents.deploy`、`memory.manage | agents.deploy`；
403 `auth.permission_required`，`detail.any_of`）——见 `docs/cn/interfaces/users-and-ownership.md` 第 7.1 节。没有账本行的会话只有为它提供服务的 Agent 的创建者（到这个 Agent 删除为止）和管理员看得到（同一文档第 7.5 节）。
`GET /api/policy-engines/{engine_id}/entities` 对成员保持可读（编写策略需要这些 id；id 不是秘密）。

## 控制台运行时金丝雀 API——阶段与拒绝 / Console Runtime Canary API: stages and refusals

运行时金丝雀背后的引擎见 `docs/cn/interfaces/evaluation-engine.md`（§9a 准入条件，§30 裁决）。下表是各阶段动作和创建路由的应答；后端的状态图测试逐字引用的是英文版 `api.md` 里的对应行。

| 输入 | 期望 |
|---|---|
| `advance` 到 50/50，再到 1/99（打平或样本不足时带 `allow_non_significant`） | `setup.ramp_stage 1 → 2`，`weights [50,50] → [1,99]`；新一轮开始时清掉上一轮的 `verdict` |
| 以 BYOC Agent、预置（`system_key`）或 A2A Agent 作对照 | `400 canary.agent_unsupported {agent_id, canary_capability {reason, reason_code}}`；Agent 未激活或被隐藏 → `400 canary.agent_not_active` |
| 同一 Agent 上已有 `running` 的金丝雀时再建一个 | `409 canary.already_running` |
| `setup` 之前 `traffic`；发流量之前 `verdict`；在阶段 0 / 1 `complete`；在 1/99 `advance` | `409 canary.stage_not_ready`，说明依次是 "run canary setup first" / "send traffic at the current weights first" / "reach the final 1/99 stage first" / "the final 1/99 stage must be completed, not advanced" |
| `traffic` 不带 `dataset_id`；带的是 `simulated` 数据集 | `422 canary.dataset_required` / `422 canary.dataset_unsupported` |
| `cleanup` 两次；对已是 `cleaned` 的行 `cleanup` | 两次都是 202，删除时遇到 not-found 不报错，各类别记为 `skipped` |

## 控制台 Workspaces API——路由、环境解析、删除与清除 / Console Workspaces API: routes, resolution, deletion and purge

- **路由（都是 hub 全局的，不属于任何环境）：** `GET /api/workspaces` = `MEMBER`（只返回调用者自己的环境，`all_workspaces false`，不带 `role_arn`）；`POST /api/workspaces`、`GET …/hub-identity`、`POST …/preflight`、`PATCH/DELETE …/{id}`、`POST …/{id}/purge`、`POST/GET …/{id}/bootstrap`、`GET/PUT …/{id}/grants`、`GET/PUT …/{id}/settings/visibility` = `ADMIN`。
- **按环境划分的路由怎样定环境：** 看 `X-Workspace` 头；管理员不带头时落在 `default`；只有一个授权的成员不用带头；有多个授权 → `400 workspace.header_required {available}`；没有授权 → `403 workspace.forbidden`；未知 id → `404 workspace.not_found`；成员点名一个没被授权的环境 → `403 workspace.forbidden`（**不**告诉他哪个角色进得去）。`bootstrap_status != ready` 的环境只能读（写入返回 `409 workspace.not_ready`）；`default` 除外，它从不受这条限制。

| 输入 | 期望 |
|---|---|
| 登记 → 授权 → 清除 | `POST /api/workspaces {id "hr-spoke", name, account_id, region "cn-north-1"}` 201，`bootstrap_status "registered"`；`PUT …/hr-spoke/grants {grant:[<成员 id>]}` 200 `{added 1, removed 0, granted_total 1}`（初始化之前就可以授权）；`POST …/hr-spoke/purge?dry_run=true` 200 `{purged false, rows {...}, resource_keys []}`；`POST …/purge` 200 `purged true`；这个 `(account_id, region)` 位置随即空出 |
| `DELETE /api/workspaces/default`；`DELETE` 一个在按环境划分的表里还有行的环境 | `400 workspace.reserved_id` / `409 workspace.in_use {rows:{table: count}}`，列出还剩什么 |
| 对 `default` 发 `POST …/purge`；对 `ready` 或 `bootstrapping` 的环境；环境里还有存活的 Agent；与另一次清除撞在一起 | `400 workspace.purge_refused {reason "default"}` / `409 … {reason <bootstrap_status>}` / `409 … {reason "agents"}` / `409 workspace.purge_refused`（"changed while preparing"），什么都没删；`?dry_run=true` 不删任何东西 |

## 控制台模型提供方 API——属主绑定的提供方/ Console Model Providers API

模型提供方是属主绑定的资源。任一已登录成员都可以登记自己的提供方
（`scope: personal`——仅本人与管理员可见），读取、修改、删除它、添加模型、探测并登记密钥；管理员
可以做一切，可把提供方共享给环境（`scope: workspace`），也可以修改或删除成员的行。中枢全局
（`/api/settings` 前缀）。契约：`docs/cn/interfaces/model-registry.md` §4 / §4.1；所有权规则
`docs/cn/interfaces/users-and-ownership.md` §10。

| 方法 | 路径 | 权限 | 结果 |
|---|---|---|---|
| `GET` | `/api/settings/model-providers` | 成员 | `{catalog_version, providers[], models[], workspaces[], warnings[]}`，按调用者可见范围收窄：环境范围的提供方 + 调用者自己的个人提供方（以及仅这些提供方的模型 / 探测告警）；成员的 `workspaces` 为 `[]`。每个提供方带 `created_by`（users.id）、`created_by_name`、`scope`、`owned` |
| `POST` | `/api/settings/model-providers` | 成员 | 请求体 `ProviderCreate` + `scope?` + `api_key?`（只写——先用该密钥探测端点，`422 model_provider.probe_failed` 时不保存任何内容；随后由控制台主机写入该行的 SSM SecureString 并登记到 Identity；响应只带密钥末四位（`ProviderOut.key_last4`；`ProviderOut` 只有一种扁平的凭据字段形状）；`502 model_provider.ssm_write_failed` 指明 IAM 语句）。成员创建的行为 `personal`（省略或显式；`workspace` → `403 model_provider.forbidden {scope, action: scope}`）；管理员默认 `workspace`。个人提供方的 SSM 参数 / Identity 提供方由所有者派生（`launchpad-user-<uid>-<name>-api-key` / `launchpad-user-<uid>-<name>`，无主机环境变量回退）——传入其他 `credential_ssm_parameter` 为 `422 model_provider.invalid_ssm_parameter {expected}`。管理员的共享提供方可以指向部署时给定的、运维人员自己保管的模型网关密钥参数（`model_key_parameter`）；它只被读取，所以同时带 `api_key` 为 `409 model_provider.key_parameter_read_only {ssm_parameter, own}`，此时既不探测也不保存 |
| `GET` | `/api/settings/model-providers/{provider_id}` | 成员 | 该行；不存在或属于其他成员的个人提供方时均为 `404 model_provider.not_found`（不可区分） |
| `PUT` / `DELETE` | `/api/settings/model-providers/{provider_id}` | 成员（创建者或管理员） | `DELETE`：当未删除的 Agent 规格（含系统预设）、平台角色覆盖或评估器仍引用其模型时为 `409 model_provider.in_use {referrers, agents[{id, name, workspace_id, system_key}], roles[{role, field, model_ids}]}`。可见性 404 之后：非创建者且非管理员为 `403 model_provider.forbidden {provider_id, action, created_by, created_by_name}`，在请求体校验之前返回；创建者为 NULL 的行属于管理员。`PUT` 的 `scope` 仅管理员可用；**共享（`personal → workspace`）会把该行转交给环境——`created_by` 变为 NULL，原创建者失去全部修改权**；环境范围行上的 `base_url`、`credential_ssm_parameter` 与 `api_key` 同样仅管理员可改——非管理员创建者更改其中任一项为 `403 model_provider.forbidden {action: base_url \| credential_ssm_parameter \| api_key, scope: workspace}`（原样回传同一值不算更改）；个人行的 `credential_ssm_parameter` 不可更改（422）。持有已登记密钥的行更改 `base_url` 时需在同一请求体中带上 `api_key`，否则已保存的密钥会被清除（控制台写入的 SSM 参数、Identity 提供方、中枢记录、缓存——尽力而为），该行在再次输入密钥前为 `configured: false`；日志备注记录新旧主机 |
| `POST` | `…/{provider_id}/credential`、`…/probe`、`…/models`；`…/models/{model_ref}` 上的 `PUT` / `DELETE` / `POST …/probe` | 成员（对该提供方为创建者或管理员） | 同样两道门；模型的 `is_default` 仍仅管理员可改（`403 … action: is_default`）；环境范围行上的 `POST …/credential`（有无请求体均然）仅管理员可用（`403 … action: credential`——无请求体的调用会把运维的参数登记到该行的 Identity 提供方，带密钥的调用会覆盖该参数）。`POST …/credential {api_key}`（或 `PUT /{id} {api_key}`）= 「替换密钥」：探测 → 写入 SSM → Identity 轮换，返回 `CredentialOut.last4`；空请求体保持读 SSM 的登记方式。`DELETE /{id}` 尽力删除由控制台写入的参数（残留写入日志备注），同时丢弃中枢为该名称缓存的密钥，并把中枢 / 分支环境的 `model_credentials[<name>]` 记录置为 `configured: false`——同名的后继提供方从未配置状态开始 |
| `GET` | `/api/settings/model-providers/changes?target_id=` | 管理员 | 变更日志；`target_id` 收窄为某一提供方的审计轨迹（每次创建 / 修改 / 范围切换 / 录入密钥 / 删除各一行——控制台用户、提供方、动作、时间，`before` / `after` 中含主机与范围，密钥最多记末四位） |
| `PUT` | `/api/settings/model-providers/workspaces/{workspace_id}/models` | 管理员 | 按环境的启用开关 |

**用户可以使用什么。** `GET /api/capabilities` 对调用者列出环境范围提供方的模型
加上调用者自己个人提供方的模型（管理员：全部）——所有选择器都读它。凡是点名其他成员个人提供方的模型，
都在点名处被拒：`POST /api/agents` / `POST /api/agents/{id}/redeploy` → `422 agent.model_not_visible
{model_id}`（其所有者或管理员仍可部署）；评估运行的 `actor_model_id` → `422 run.model_not_visible`；
平台角色 → `422 models.model_not_allowed`，reason 为 `personal_scope`；评审器 / 派生评估器的 `model_id`
（`POST /api/eval/evaluators`、`PUT /api/eval/evaluators/{id}`）、评估资产计划审批时的评审器模型、推荐任务的 `model_id`
（`POST /api/eval/runs/{id}/recommendations`）→ `422 models.model_not_visible {model_id}`
（否则中枢会替调用者花掉其他成员的密钥）。

`base_url` 不需要运维允许列表：任何公网 https 主机都可通过；控制台主机在每次请求前
解析主机名，拒绝回环 / 私网 / 链路本地 / IMDS 地址与内部域名（`422 model_provider.invalid_base_url`）。
`model_provider_allowed_hosts`（非空 = 锁定模式）与 `model_provider_denied_hosts` 是运维侧 yaml / 环境变量
设置；被拒时为 `422 model_provider.host_not_allowed {host, setting, mode: lock | deny}`。

## 控制台模型角色 API——平台各项工作所用模型/ Console Model Roles API

平台自身各项工作所使用或预选的目录模型（上游 #275 子集：仅角色——不含价格表、Claude SDK 与
codex 角色）。中枢全局；页签位于 Settings → Model Providers（`?view=roles`）。契约：
`docs/cn/interfaces/model-registry.md` §12。

| 方法 | 路径 | 权限 | 结果 |
|---|---|---|---|
| `GET` | `/api/model-defaults` | 成员 | `{roles: [{role, field, model_id, default, overridden_by, updated_at, needs_tools, allow_empty, default_disabled, kind, calibration}]}`（`calibration` 只有 `judge` 角色有，其余为 `null`——`{state: unset\|calibrated\|uncalibrated, fingerprint, model_id, recorded_at, below_bar[{tier, evaluator, kappa, false_pass_rate, false_fail_rate, note}]}`：本版本的内置评审提示词有没有用该角色的模型校准过，以及那次校准里未达标的评估器）——角色为 `agent_default`、`judge`、`judge_fallback`、`failure_detection`、`actor`、`prompt_opt`、`memory_extract`（均为 Settings 字段，`kind: chat`）与 `embedding`（注册表当前启用的向量模型行，`field: ""`、`kind: embedding`）；成员读取同样的行，但被覆盖时 `overridden_by` 脱敏为 `""`（模型角色页对成员只读；写操作仍为管理员）；`model_id` 为管理员覆盖值，否则为环境变量 / `launchpad.yaml` / 内置默认（`default`）；未覆盖时 `overridden_by` 为 null。V2 各选择器从此处预选 |
| `PUT` | `/api/settings/model-roles/{role}` | 管理员 | 请求体 `{model_id, accept_uncalibrated?}` → 该角色行；把 `judge` 指向没有校准记录的模型时返回 `409 model_role.judge_uncalibrated {role, model_id, fingerprint, calibrated_models}`，带上 `accept_uncalibrated: true` 重发才生效（日志行记下这次接受）（`embedding`：走注册表受保护的默认切换——任一向量索引含文档时 `409 embedding.reindex_required`）。`404 models.unknown_role`；`422 models.model_not_allowed {role, model_id, reason}`（`empty \| not_in_catalog \| not_chat \| not_embedding \| disabled \| personal_scope \| no_tool_use`——角色只接受注册表中已启用的对话模型，运行工具的角色还需支持工具调用；仅 `judge_fallback` 可为 `""`）。写入 `platform_settings`，立即生效（无需重启），记入 `model_catalog_changes` 的 `model_role.set`（仅审计：目录版本不变） |
| `DELETE` | `/api/settings/model-roles/{role}` | 管理员 | → 恢复默认后的该角色行；记入 `model_role.reset`（无覆盖时为空操作，不写记录） |

被某个角色指向的模型（或提供方）既不能删除，也**不能停用**——返回 `409 model.in_use` /
`model_provider.in_use`，附带设置类引用方（`{kind: setting, id: <field>, role, model_ids}`，
`suggest: "repoint"`），直到角色被重新指向。探测角色所用模型即注册表自身的
`POST /api/settings/model-providers/{provider_id}/models/{model_ref}/probe`。

## 控制台账户 API / Console Accounts API

`/api/auth/*` 负责登录控制台，`/api/users/*` 管理账户。所有人都在统一的身份源（OpenID Connect）登录，
登录之后控制台签发自己的会话 cookie。控制台没有注册接口，没有本地密码，没有密码策略，也没有按账户名的
锁定。唯一的本地密码是内置管理员的。契约见
[cn/interfaces/users-and-ownership.md](cn/interfaces/users-and-ownership.md) §9，概述见
[architecture.zh-CN.md](architecture.zh-CN.md)「登录、账户和授权」一节。

| 方法 | 路径 | 鉴权 | 结果 |
|---|---|---|---|
| `GET` | `/api/auth/status` | 开放 | `{auth_required, authenticated, sso_login_url, apply_url, session_ended, username, user_id, role, email, account_expires_at, permissions}`。登录之前身份字段为 null（`permissions` 为 `[]`）。配置了身份源时 `sso_login_url` 是 `/api/auth/oidc/login`，否则为 null。身份源的申请页开放时 `apply_url` 是 `/api/auth/oidc/apply`，否则为 null。`session_ended` 说明这个请求带的会话 cookie 为什么不再被接受：`auth.account_disabled`、`auth.account_expired`、`auth.account_removed` 或 `auth.session_ended`。请求没有带本控制台签发的 cookie 时它是 null。 |
| `GET` | `/api/auth/oidc/login?next=<路径>` | 开放 | 开始登录。回 `302` 到身份源的授权端点（授权码加 PKCE）。`next` 是登录后回到的控制台路径。浏览器要跳转到这个地址，不能用 fetch 请求它。 |
| `GET` | `/api/auth/oidc/callback` | 开放 | 接收身份源的回答。后端校验 ID 令牌，把身份对应到 `users` 表的一行，设置 `launchpad_session` cookie，再回 `302` 到 `next`。登录被拒时回 `302 /?auth_error=<代码>`。 |
| `POST` | `/api/auth/oidc/backchannel-logout` | 开放 | 由身份源调用，表单字段是 `logout_token`。令牌有效时结束该账户在控制台的全部会话。 |
| `GET` | `/api/auth/oidc/apply` | 开放 | 把还没有账户的人送到身份源自己的申请页（`302`）。本控制台不受理申请时回 `404 applications.not_supported`。 |
| `POST` | `/api/auth/login` | 开放 | 只供内置管理员使用。请求体 `{username, password}`。设置 `launchpad_session` cookie，回 `{ok, auth_required, expires_at}` 和身份字段。别的用户名与密码错误一样，回 `401 auth.invalid_credentials`。 |
| `POST` | `/api/auth/logout` | 会话 | 结束调用者账户的全部会话并清除 cookie。回 `{ok: true, logout_url}`。`logout_url` 是身份源结束会话的地址，有值时控制台跳转过去。内置管理员登出时它是 null。 |
| `GET` | `/api/users?q=&status=all\|pending\|active\|expired\|disabled&limit=&offset=` | 管理员 | `{items, total, limit, offset}`。每一项是 `{id, username, email, role, role_source, status, state, expires_at, days_remaining, created_at, last_login_at, login_count, permissions, workspaces}`。因身份源的用户组而成为管理员的账户，`role_source` 是 `idp_group`，其他账户为 null。 |
| `GET` | `/api/users/stats` | 管理员 | `{total, pending, active, expired, disabled, expiring_soon, registered_last_7d, active_last_7d, registrations, top_domains, valid_days, deletes_identity}`。`expiring_soon` 是剩余不超过 3 天的有效账户数。`registrations` 是最近 14 天每天新建的账户数。`deletes_identity` 说明在这里删除账户时是否同时删除身份源里的账户。 |
| `GET` | `/api/users/{user_id}/groups` | 管理员 | `{known, groups[]}`——该账户在身份源里所属用户组的名字，当场向身份源的目录查询（不保存、不写入）。`known: false` 表示目录没有答出来（该身份源没有目录、调用失败、账户不在其中，或这个地址在身份源里现在属于另一个账户），此时 `groups` 为空，不等于“不属于任何组”。用户页用它显示账户经用户组得到的数据服务角色。`404 users.not_found` |
| `PATCH` | `/api/users/{id}` | 管理员 | 以下任意字段：`status`（`pending`\|`active`\|`disabled`；对待审批账户设为 `active` 即批准并启动其有效期）、`role`、`extend_days`、`expires_at`（`null` = 永不过期）、`permissions`（`{permission_key: bool}` 只改写它点名的键；`null` 让账户回到默认权限）、`workspaces` 或 `workspace_ids`（整体替换该账户的环境授权；两个同时发是 422）。未知的键是 422。回这个账户，形状与列表里的一项相同。 |
| `DELETE` | `/api/users/{id}` | 管理员 | 两边一起删除该账户，否则都不删：过了下面两项保护之后，先删除身份源里的账户，再删除控制台的行。`{"ok": true, "identity": "deleted" \| "absent" \| "unmanaged"}`（`unmanaged`：这个身份源的账户不归控制台删除，只删了控制台账户）。删除自己的行 → `409 users.self_delete`；该行是最后一个有效且未过期的管理员 → `409 users.last_admin`（配置文件中的内置 admin 不计入）；身份源的账户没有删掉时 → `409 users.identity_kept` / `users.identity_function_outdated`，此时什么都不改动。此人在数据服务里的授权由身份源的函数先收回：回答里 `data_grants_revoked` 是条数；此人是某个数据域唯一的所有者 → `409 users.sole_data_owner`（`detail.namespaces`），什么都不改动；函数没有做完 → `503 users.delete_unfinished`，控制台账户保留，授权可能已经收回了一部分或全部，再删除一次即可做完（`cn/interfaces/users-and-ownership.md` §9） |
| `GET` | `/api/users/applications?offset=&limit=&q=` | 管理员 | 在身份源等待审批的申请的一页，按登录名排（`limit` 1 到 100，默认 50；`q` 只留登录名里含这段文字的）：`{items: [{id, username, contact_email, applied_at, source, approvable, problem}], total, offset, limit, unclassified, unclassified_total, groups, registration: {open, reason}}`。`total` 是一共有多少条在等（带 `q` 时是对得上的条数）。身份栈比控制台旧时是 `409 applications.function_outdated`。 |
| `POST` | `/api/users/applications/reject` | 管理员 | 请求体 `{applications: [{id, username}]}`，1 到 100 条，每条一次。一次拒绝这些申请：`{rejected, not_found, refused}`，每项是 `{id, username}` 的列表；`refused` 里的每条带 `why`（身份源留下了这一条）。 |
| `POST` | `/api/users/applications/{application_id}/approve` | 管理员 | 请求体 `{groups?, workspace_ids?, extend_days?, expires_at?, permissions?}`。未知的键是 422。在身份源批准这份申请，同时建好已批准的控制台账户，并回这个账户。 |
| `POST` | `/api/users/applications/{application_id}/reject` | 管理员 | `{ok, rejected}`。在身份源删除这份申请，登录名可以再次被申请。 |

没有配置身份源时，`/api/auth/oidc/` 下的三个登录接口回 `404 auth.oidc_disabled`，这时只有内置管理员能登录。

个人的 `/v1` 访问凭证（`/api/auth/api-credentials`、`/api/auth/pairings/*`）见
[cn/interfaces/api-access.md](cn/interfaces/api-access.md)。

**账户。** 控制台不经 `/api/users` 创建账户。一个人第一次在身份源登录时，控制台建一行 `pending` 的成员账户，并回
`auth.account_pending`。管理员用 `PATCH /api/users/{id} {"status": "active"}` 批准。批准时开始计算有效期，长度是
`auth_account_valid_days` 天（默认 90），除非同一个请求另外指定了到期时间。在身份源还没有账户的人到身份源自己的
页面上申请，管理员经 `/api/users/applications` 决定。刚批准的成员只有一项权限 `identity.grant`。其余权限由管理员
逐项授予：`agents.deploy`、`agents.delete`、`agents.convert`、`eval.run`、`identity.manage`、`memory.manage`、
`policy.manage`。

**登录被拒**（`302 /?auth_error=<代码>`）：

| 代码 | 含义 |
|---|---|
| `auth.account_pending` | 账户在等管理员批准。第一次登录的正常结果就是这个。 |
| `auth.account_disabled`、`auth.account_expired` | 账户被禁用，或已过期。 |
| `auth.oidc_unavailable` | 连不上身份源，不信任它的证书，或它回了 5xx。 |
| `auth.oidc_no_email` | ID 令牌里没有可用的邮箱地址。 |
| `auth.oidc_identity_conflict` | 这个邮箱地址已经属于另一个身份的账户，或者没有可用的用户名。 |
| `auth.oidc_denied` | 身份源回了 `error=`，例如本人取消了登录。 |
| `auth.oidc_state_mismatch` | 登录事务不存在、已过期，或不是这个浏览器的。 |
| `auth.oidc_exchange_failed` | 身份源以 4xx 拒绝了授权码的交换。 |
| `auth.oidc_invalid_token` | ID 令牌没有通过校验。 |
| `auth.oidc_misconfigured` | 身份源的发现文档不可用。 |

**最后管理员 / 自身保护**（`PATCH` 与 `DELETE /api/users/{id}`，写入前检查）：若变更会使有效且未过期的 `role=admin` 行数归零——降级（`role=member`）、禁用、改回待审批、设置已过去的 `expires_at` 或删除唯一一个，包括管理员对自己这样做——返回 `409 users.last_admin`。配置文件中的内置 admin **不计入**：它是应急凭证，因此至少必须保留一个真实管理员行（先提升另一个账户）。管理员删除自己的行 → `409 users.self_delete`（内置 admin 没有行）。`detail {user_id, username}`。因身份源的用户组而成为管理员的账户，改它的角色或有效期回 `409 users.role_from_provider`。

**内置管理员的登录**（`POST /api/auth/login`）。这个账户名叫 `local-admin`，在 `users` 表里没有行。身份源不可用时靠它
进入控制台，最初的几个账户也由它批准。用户名或密码错误回 `401 auth.invalid_credentials`。这个接口不按账户名锁定。
它按来源地址统计登录失败，`LAUNCHPAD_AUTH_LOGIN_IP_WINDOW_SECONDS`（默认 300）秒内允许失败
`LAUNCHPAD_AUTH_LOGIN_IP_LIMIT`（默认 20）次。窗口在核对密码之前检查。一个来源地址的失败达到上限之后，从这个地址来的
每一次尝试都回 `429 auth.rate_limited`，密码正确也一样，直到最早的那次失败移出窗口。上限设为 `0` 即关闭窗口。429 带
`Retry-After` 响应头和 `detail: {retry_after}`（秒）。在控制台 NLB 之后，所有调用者共用 NLB 的私网地址，这时运维人员
改用主机自己的地址登录。计数在后端进程里，重启即清空。每次触发窗口，`launchpad.auth` 日志里有一条 `WARNING`，其中
不含密码。

**会话。** `launchpad_session` cookie 带 `HttpOnly`、`SameSite=Lax` 和 `Path=/api`。生产模式下、配置了身份源时、
或设置了 `LAUNCHPAD_AUTH_COOKIE_SECURE=true` 时，它带 `Secure`。寿命是 `LAUNCHPAD_AUTH_SESSION_TTL_SECONDS`，
默认 8 小时，最长也是 8 小时。这是绝对寿命，活动不会延长它，cookie 也不会比账户的有效期活得更久。cookie 里没有角色。
每个请求都读 `users` 表的行，所以被禁用、降级、过期或删除的账户在下一个请求就失去访问。账户登出时、身份源通知该身份
的会话已结束时、身份源的目录说此人不能再登录时，会话也随之结束。

**会话密钥。** cookie 由首次启动时生成并持久化到 `data/session_secret`（0600；`LAUNCHPAD_SESSION_SECRET_FILE`）的
随机 32 字节密钥签名，设置了 `LAUNCHPAD_SESSION_SECRET` 时用它。要让所有人登出，换一个新值，或者删除这个文件再重启
后端。

请求没有有效的会话，或者无权访问某个接口时，得到下面的错误之一：

- `auth.required`（401）。cookie 缺失、被篡改或已过期，或者账户此后被禁用、过期或删除。会话是被结束的时，
  `detail.reason` 带 `session_ended` 的代码。
- `auth.forbidden`（403）。成员会话访问了管理员的接口。
- `auth.permission_required`（403）。`detail.permission` 是缺少的成员权限。
- `users.not_found`（404）。路径里的 id 没有对应的账户。
