# 故障排查 / Troubleshooting

在 AWS 上运行本平台时可能遇到的问题，以及各自的处理办法。

English: [troubleshooting.md](troubleshooting.md)

## 账号与环境

- **平台只部署在 `cn-northwest-1`。** 部署脚本拒绝其他区域。这里的 Harness、Registry、
  记忆与 Cedar 策略都是平台自建的实现，其他分区托管服务的部署说明不适用。
- **没有内置模型。** 模型来自管理员在「配置中心 → 模型」登记的模型网关。新建 Agent 默认使用
  模型角色 `agent_default` 的模型，已有 Agent 保留各自的 `model_id`。还没有登记模型时，需要
  模型的请求被拒绝，代码是 `model.none_registered`；登记了模型而没有选默认模型时是
  `model.default_unset`。可在 AgentSpec 中用 `model_id` 逐个覆盖。
- **`config/launchpad.yaml` 不进版本库。** 里面是账号 id 和本环境各项资源的标识，所以不提交。
  文件不在时（刚克隆，或者删掉了），重新运行 `make bootstrap`。bootstrap 是幂等的，会按已有的
  资源把文件重写出来。
- **内置管理员登录返回 `429 auth.rate_limited`。** 这个来源地址在 5 分钟内登录失败了 20 次。
  之后从这个地址来的每一次尝试都被拒绝，密码正确也一样，直到最早的那次失败移出窗口。请等
  `Retry-After` 给出的秒数。在主机自己的地址上，来源是真实客户端（nginx 转发）。在控制台 NLB
  之后，所有调用者共用 NLB 的私有 IP，一个失控的客户端就能让内置管理员经 NLB 登录不了。请改用
  主机自己的地址登录，或者调大 `LAUNCHPAD_AUTH_LOGIN_IP_LIMIT`（设为 `0` 即关闭窗口）。计数在
  后端进程里，重启即清空。每次触发都会在 `journalctl -u launchpad-backend` 的 `launchpad.auth`
  记录一行 `WARNING`。这个窗口不作用于在身份源登录的人，他们的密码由身份源保护。在 `/v1` 上，
  无效的访问凭证（`Authorization: Bearer`）总是回 401。同一个 IP 在 5 分钟内发来 20 次，只记一行
  `WARNING`，不拒绝任何人。
- **登录之后回到登录页，页面上有一条提示。** 这时地址里带着 `?auth_error=<代码>`。
  `auth.account_pending` 表示账户在等管理员在用户页批准，第一次登录的正常结果就是这个。
  `auth.account_disabled` 或 `auth.account_expired` 时，由管理员启用账户或延长有效期。
  `auth.oidc_unavailable` 表示后端连不上身份源，或者不信任它的证书（`LAUNCHPAD_OIDC_CA_BUNDLE`）。
  其余代码见 [api.zh-CN.md](api.zh-CN.md) 的「控制台账户 API」一节。
- **打开控制台停在控制台自己的登录页。** 没有会话时，控制台直接到身份源的登录页。
  它有话要说时先停在自己的页面：刚退出登录、会话因为某个原因结束了（页面上写着原因）、
  登录被拒绝后回来了、身份源连不上。点登录按钮就往下走。一分钟里自动去了好几次身份源之后，
  它也停在自己的页面，并说明原因。地址带 `?auth=local` 时，显示的是内置管理员的表单。
- **每次打开控制台看到的都是浏览器自己的错误页。** 控制台把浏览器送到身份源的地址，而这台电脑
  打不开它（CA 证书没有导入、网络或者域名解析不通），控制台的后端却连得上。这时控制台没有机会
  显示自己的页面。打开 `<控制台地址>/?auth=local`，走内置管理员的入口，再去解决浏览器到身份源的访问。
- **登录页只有管理员的表单，或者没有“申请账户”的链接。** 看 `GET /api/auth/status`。
  `sso_login_url: null` 表示没有配置身份源（`LAUNCHPAD_OIDC_ISSUER`），这时只有内置管理员能登录。
  `apply_url: null` 表示本控制台不受理申请，或者身份源的申请页已关闭。
- **所有人被注销。** 会话 cookie 由 `data/session_secret`（或 `LAUNCHPAD_SESSION_SECRET`）中的
  随机密钥签名。密钥一换，所有会话都结束。要有意注销所有人，删除 `data/session_secret`（或设置新的
  `LAUNCHPAD_SESSION_SECRET`）后重启后端。单个账户的会话在这几种情况下结束：账户登出、管理员禁用
  账户、身份源通知此人的会话已结束。换一个新的 `LAUNCHPAD_AUTH_PASSWORD` 会结束内置管理员的会话。
- **内置管理员不会被锁定。** 这是有意的设计。内置的 `LAUNCHPAD_AUTH_USERNAME` 是应急凭证，所以
  控制台不按名字锁定它。它有上面说的按 IP 窗口，和一个生成的密码。密码不足 20 个字符时，生产模式的
  进程拒绝启动。
- **用户页返回 `409 users.last_admin` / `users.self_delete`。** 你正在降级、禁用、设为过期或
  删除最后一个有效的管理员*账户*（配置里的内置管理员不算），或者在删除自己的账户。先把另一个
  账户提升为管理员，再重试。
- **uv 管理的 venv 要用 `uv run`。** 后端和 infra 的命令都经 `uv run …` 运行（Makefile 就是
  这样做的）。zip 的 package 阶段还要用 venv 里的 `pip`。uv 的 venv 不自带它，所以它被写成
  一项显式依赖。

## 部署与更新

- **部署的时间花在哪。** `harness` 和 `zip_runtime` 的 Agent 花在 `package` 阶段：解析并安装
  ARM64 的 wheel，再上传 zip。BYOC 的 `container_source` 花在 CodeBuild 上（docker build 和
  push）。进度看 `GET /api/jobs/{id}`，或者 Agent 的 `deployment.stages`。
- **评估运行在一次 `internalServerException` 之后以"完成但有错误"结束（评审记录上的
  `EventStreamError`，或某个场景 `failed after 1/3 attempts: RuntimeError: runtime returned
  error: An error occurred (internalServerException)…`）。** 评估 worker
  对场景重放和评审调用都会在瞬时上游错误（5xx / 限流 / 读超时，
  `runtime_invoke.is_upstream_transient`）上重试，最多 3 次尝试，之间等待
  `LAUNCHPAD_EVAL_TRANSIENT_RETRY_BACKOFF_SECONDS`（默认 `5,15`）。仍然失败的记录会列出
  每一次尝试：重放失败显示为 `failed after 3/3 attempts: … (retried after: #1 …, waited 5 s;
  #2 …)`，评审失败显示为 `judge <id> errored on every one of 3 attempts (transient upstream;
  waited 5 s, 15 s): EventStreamError: …`（记录的 `error_type` 为原因的类名）。等待列表在
  安装 / 修复 `launchpad-eval-worker` 预置时写入 worker；进程内执行器和 SCORE NOW 实时读取。
- **发起评估运行、灰度流量或提示词优化时返回 `503 evaluation.worker_outdated`。** 正在服务的
  评估 worker 比这个控制台要求的旧（`detail.worker_release` 是正在服务的版本，`detail.needs` 是
  要求的版本）。这样的 worker 不会以发起人的身份发送回放，所以平台不把回放交给它。更新会重新
  发布 worker：默认环境在 bootstrap 里，其他环境在启动一分钟后的自动修复里。那一步失败了的话，
  到**系统预置**面板（`/agents/new`）修复 `launchpad-eval-worker` 预置。对已有会话打分和
  SCORE NOW 不受影响。
- **每次 bootstrap 都打印 `shared replay partition … holds … — would be deleted`。** 本环境的
  记忆里有共用的回放分区（`launchpad-eval`、`launchpad-experiment-traffic`）名下的记录。回放是每个会话写自己的分区，
  这些记录没有人读。bootstrap 只清点（数量、分区名、S3 前缀），什么都不删。环境的负责人看过
  清单之后，带着环境变量 `LAUNCHPAD_RETIRE_REPLAY_PARTITIONS=delete` 跑**一次** bootstrap。
  经 `host-update.sh` 时把变量写在命令前面，不要写进 `/etc/launchpad/env`：文件里有这一行时
  `host-update.sh` 拒绝运行。那一次先打印清单、再打印实际删掉的数量，之后每次只打印一行
  `shared replay partitions: nothing to delete`。其他任何取值（大小写不同、多一个空格）都只
  清点，并会说明。以 `NOT to be deleted` 结尾的一行说明有账号正好叫这个分区的名字。
- **主机更新后控制台页面空白，或某个功能（浏览器实时画面、视频播放）失效，
  DevTools 显示 `Refused to load … Content Security Policy`。** nginx 对每个响应都下发强制
  CSP 及其他浏览器安全头（`infra/ec2/nginx-site.sh`）。新增的第三方 CDN、
  iframe 或非 `wss:` 的 WebSocket 需要把来源加进该文件的指令表（`infra/tests/test_nginx_site.py`
  会钉住它），再运行 `scripts/host-update.sh`。逐条指令的理由与回滚见
  `docs/cn/interfaces/deploy.md` §11。

## 资产目录

- **`DEPRECATED` 是终态。** 生命周期是 `DRAFT → PENDING_APPROVAL → APPROVED`，`APPROVED` 就是
  生效状态。被拒绝的记录可以再次提交。停用一条已批准的记录会把它置为 `DEPRECATED`，之后只能删除。
- **技能的 git 导入报 `returned error: 301`（或 302 / 307 / 308）。** 导入不跟重定向：公网地址
  检查查的是你填的主机，重定向可以指向任何地方。请填仓库重定向之后的地址。改过名的仓库填新
  地址；会把 `…/repo` 重定向到 `…/repo.git` 的主机，填以 `.git` 结尾的那个。主机必须写成普通的
  名字或地址（不能有百分号编码），并且在控制台主机上解析得出来。
- **明明装了 git，技能的 git 导入却回 `registry.git_unavailable`。** 信息里写了版本：导入需要
  git 2.37 或更新，这样 git 才会连到公网地址检查判断过的那个地址。主机镜像（Ubuntu 24.04）自带
  2.43；更旧的 git 只能导入已知主机上按完整提交号下载的归档。
- **技能的 git 导入回 `registry.git_clone_timeout`。** 一次克隆有 60 秒；明摆着取不到时几秒就
  放弃：那台主机 5 秒内不接受连接，或者连着 8 秒传得不到每秒 100 kB。从中国区访问公网上的
  git 主机，https 是通的，但很慢。宁夏区的控制台主机上，只有几十 KB 的仓库来得及。
  在连得上那台主机的机器上把仓库下载下来，把技能的目录打成 zip，用**上传 ZIP**导入。
  上传是从浏览器到控制台，不等任何别的主机。

## 评估与优化

- **运行一直是 `queued`。** 同时执行的运行最多 `eval_max_concurrent_runs` 个（默认 3）。超出的
  排队，并报告自己的 `queue_position`，有空位时开始。
- **灰度的结论是 `insufficient-n` 或 `insufficient-data`。** 每一臂要有 `verdict_min_arm_n` 条
  已打分的记录（默认 10），结论才会说谁胜出。不够时不管 p 值是多少，结论都如实说样本不足。让更多
  流量经过灰度，再要一次结论。
- **需要参考答案的评审在运行开始前就被拒绝。** 自定义评审的提示词引用了 `{expected_response}`、
  `{expected_tool_trajectory}` 或 `{assertions}` 时，这些值来自数据集的场景。运行范围是时间窗口
  或指定的会话，或者数据集里没有这些内容时，每一次评判都会失败。所以控制台直接拒绝提交：
  `422 run.judge_needs_ground_truth`（只涉及轨迹匹配时是 `run.trajectory_needs_ground_truth`）。
  给数据集的场景补上参考答案（`turns[].expected_response` / `expected_trajectory` /
  `assertions`），或者改评审的提示词，去掉占位符。
- **cn-northwest-1 里的 TypeScript（Node.js）Agent 经平台的导出层得到链路。** ADOT Node
  （<= 0.13.0）在中国区不能为链路导出签名，所以对 Node 容器 Agent，部署会在你的镜像上加一层
  平台的中国区链路导出层（默认开启；向导里的开关或 `byoc.cn_trace_exporter: false` 可以关掉）。
  Agent 详情显示你的镜像、实际部署的镜像和 **Traces** 徽标。运行时日志启动时打印一行，状态有：
  `attached`（导出已为 `.amazonaws.com.cn` 端点签名）、`native`（你的 ADOT 版本自己会签名，
  导出层不做事）、`skipped (no ADOT Node in the app)`（请加上
  `@aws/aws-distro-opentelemetry-node-autoinstrumentation`，并以 `--require …/register` 启动）、
  `skipped (traces disabled by the app: OTEL_TRACES_EXPORTER=…)` /
  `skipped (… OTEL_SDK_DISABLED=true)`（以你自己的设置为准，去掉它才有链路）、
  `unavailable (no exporting span processor: …)`（ADOT 没有装任何会导出 span 的处理器）、
  `unavailable (<原因>)`（新的 ADOT 版本改了导出层挂接的地方；Agent 照常运行，但没有链路，请反馈）。
  “链路没有到达”是说导出层挂上了，而最新的会话没有留下 span：请检查执行角色的 X-Ray / Logs
  权限。只管链路：导出层会关掉 OTLP 日志导出器。见 evaluation-engine.md §33.7。

## 本地开发

- **Vite 会自动换前端端口。** `5173` 被占用时，前端落到 `5174`（或下一个空闲端口）。设
  `PLATFORM_UI_PORT` 可以固定它。后端保持在 `8000`。这是 `make dev` 的行为；`start.py` 用严格
  端口，任何一个配置的端口被占用，它在启动前就失败。

## 策略

- **被拒绝的工具调用会写明是哪条策略拒绝的。** 网关的引擎处于 `ENFORCE` 模式并拦下一次工具
  调用时，决策里带着起决定作用的策略的 id。对话页的策略拒绝卡片会显示它们，`/v2/policy` 上该引擎
  的“决策”页签里也有这条决策。用这个 id 找到触发的语句。

## 身份

- **创建 `obo` 网关目标返回 `409 identity.obo_needs_jwt_gateway`，创建 `as_user` 网关目标返回
  `409 identity.consent_portal_required`。** 两者都要求网关有 JWT 授权方，而环境的网关只接受
  IAM。把 `as_user` 放在 Agent 的工具上（[identity.md §7](identity.md#7-as_user-3lo)）。

## 对话与 `/v1` 的一轮

- **一轮以“Agent 的运行时报告了错误”（`agent.runtime_error`）或“这一轮没有完成”
  （`agent.turn_failed`）结束，没有更多说明。** 这是有意的：发起一轮的人——在对话
  页、经 `/v1`、经测试调用——只被告知是哪一类失败（`detail.error_type`，值得重试时
  `detail.transient: true`），不会看到出错的服务写的原文：那段文字里有本部署的角色、账号和接口名。
  原因在后端日志里，每个失败的轮次一条 WARNING，logger 是 `launchpad.turn`，带 Agent id、会话
  id、错误码和原文（`journalctl -u launchpad-backend | grep "turn failed"`；`agent.turn_failed`
  那一行后面跟着堆栈），也在可观测页面里该 Agent 自己的日志和链路中。
- **一轮以“Agent 正在启动，请稍后再试。”（`agent.runtime_starting`）结束，或者隔了一刻钟左右再问、
  第一个回答要等半分钟。** AgentCore 在对话空闲约 15 分钟后结束它的运行环境；正好在这时发出的一轮，
  在 Agent 执行任何东西之前就被拒绝，新环境要 10–20 秒才起来。平台模板的 Agent 由后端自己把这一轮
  再发（被拒后最多 30 秒），发送者只是多等一会儿；BYOC 和 A2A 的 Agent 不重发——后端无法确认这一轮
  一点都没有执行——立即以这句话结束。过几秒再问一次即可。后端日志里这段等待是 logger
  `launchpad.turn` 上的三种行，都带运行时和会话：`agentcore_runtime_not_ready … sent_again=true|false`
  （带 AgentCore 的原话）、`agentcore_runtime_not_ready_recovered … agentcore_resends=N total_ms=…`
  和 `agentcore_runtime_not_ready_failed … agentcore_resends=N waited_ms=…`
  （`journalctl -u launchpad-backend | grep agentcore_runtime_not_ready`）。同一个 Agent 反复出现这句话，
  说明它的运行时根本起不来：请看该 Agent 自己的日志。
- **控制台的一次请求失败，只说“AWS access denied”“AWS rejected the request as invalid”，没有
  更多内容。** 这是有意的：任何路由都不把 AWS 写的原文交给调用方（里面有本部署的
  角色、账号和资源名）。应答的 `detail` 里有 AWS 错误码和操作名；AWS 的原句在后端日志里，每次失败
  一行，logger 是 `launchpad.errors`
  （`journalctl -u launchpad-backend | grep "launchpad.errors: aws"`）；路由自己报告的失败
  （记忆查询、策略写入、数据集发布……）另有一条 WARNING 写明是哪一步失败。
