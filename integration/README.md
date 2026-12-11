# integration/：Launchpad 网关接 COA 的接线工具

`scripts/coa-wiring` 把"在 Launchpad 网关上接入 COA 专用 MCP 服务"的每一步做成一个子命令。每一步先核对环境标识、
再做事，结果是一份可以按名字断言的 JSON。部署和升级的命令（`integration/deploy/lpcoa-deploy`）调的就是它；
单独用时照下面的顺序。它的限制见"限制"一节。

## 三条规矩

1. **所有环境标识必须显式传入，没有任何默认值。** 区域、Launchpad 环境名、网关名、目标名、runtime ARN、COA 前缀、
   COA 环境名、服务身份名，漏一个就不运行。凭证也要明说：`--profile <名字>` 或 `--ambient-credentials`。
   网关给的是名字，ID 由工具按名字查；名字对应零个或多个网关都拒绝。
2. **拒绝名单在创建任何客户端之前生效**（退出码 2）。冻结的名字只有一个来源：仓库顶层的 `platform/guard`
   （仓库里的 `frozen-environments.json` 和操作者自己的那一份，经 `frozen_guard.py` 读，见 `platform/guard/README.md`）；
   本工具不存名单，`coa_wiring/guard.py` 只问它。名单读不了，工具不运行。规则：

   | 拒绝 | 规则 | 来自 |
   |---|---|---|
   | 冻结的网关 | 名单里的网关名；任何"网关名加 10 位后缀"的 ID | 名单 |
   | 只存哈希的标识 | 按值再拦一次：必须认得出、又不能写下来的标识（例如另一套环境的网关 ID），名单里只存它的 sha256（`hashed.sha256`），比较时对输入取哈希；本工具不另存 | 名单 |
   | 冻结的网关角色 | `<名单里的角色名>-<区域>`，不带环境后缀 | 名单 |
   | 冻结的 COA 前缀 | 名单里的前缀和它的一族（`<前缀>-…`、`<前缀>_…`），不论环境名、不分大小写；它下面的 runtime（`<前缀>_…`） | 名单 |
   | 冻结的 Launchpad 环境 | 名单里的环境名，空环境名就是 default | 名单 |
   | 不属于这套环境 | 网关名、网关角色名不以 `-<Launchpad 环境名>` 结尾；存控制台密码的参数名不以它结尾 | 本工具 |
   | 商业区 | 区域不是 `cn-…`；runtime ARN 的分区不是 `aws-cn` | 本工具 |
   | 互相不一致 | runtime 名不等于 `<COA 前缀>_<COA 环境名>_mcp_svc_<身份名>`；ARN 的区域不等于 `--region`；ARN 的账号不等于操作者的账号；runtime 环境变量里的主体、命名空间、计数表与传入的不符 | 本工具 |

   形状检查一律整串匹配（末尾带换行的值过不了）。COA 前缀和环境名的形状也取自 `frozen_guard.py`，与部署脚本是同一个。
   runtime 名不要求以 `coa_` 开头：`coa3_v3_mcp_svc_launchpad` 和任何别的前缀都可以，只要与显式给出的三个标识一致。
3. **默认是演练。** 不加 `--execute`，工具只做只读的控制面读取（`get`/`list` 和 `sts:GetCallerIdentity`），把执行模式会做的事
   列在结果的 `planned` 里；不建、不改、不删，也不经网关发工具调用（工具调用会计数、会留审计行）。
   `validate` 完全不连云。

## 步骤

上线顺序就是部署命令接线那一段的顺序（`integration/deploy/lpcoa-deploy up --plan` 逐条打出来），COA 一侧的步骤见
`coa/docs/cn/interfaces/mcp-service-identity.md` §4。本工具做的是 Launchpad 一侧的事：建网关目标、冒烟和检查、登记进资产目录，
以及把专用服务开放的数据域写进服务身份的控制项（见下面“开放的数据域”一节）；
建服务身份、放资源策略、`verify`、启用、看令牌和授权不在这里。

| 子命令 | 什么时候跑 | 执行模式做什么 | 改什么 |
|---|---|---|---|
| `validate` | 任何时候 | 不连云，只跑标识规则和拒绝名单 | 不改 |
| `precheck` | 建目标之前；每次重建网关角色或重放资源策略之后 | 只读：操作者、网关、runtime、目标的现状；给了 `--principal` 还核对 COA 的资源策略认的是不是网关**现在的**角色（见下一节） | 不改 |
| `set-namespaces` | 运维命令：平时不用——开放和收回在控制台的数据域页面上做 | 读控制项里现在开放的数据域 → 调初始化函数的 `set-service-identity-namespaces`，条件是“现在还是刚读到的那个值” → 读回。写入之后开放的只有 `--namespace-id` 一个；`--clear` 是清空。已经是这个值时什么也不做 | 改控制项里的 `namespaces`（不部署，下一次调用生效） |
| `check-namespaces` | **升级时部署阶段二之前**；任何时候想看现在开放的是哪些 | 只读：控制项里开放的数据域读得懂，结果里列出现在开放的是哪些、最后一次是谁在何时改的。开放哪些是在控制台里定的，所以不和部署输入比，一个都没开放也通过。给了 `--namespace-id` 另外核对开放的恰好是它（运维命令换数据域之后的读回）。不过时退出码 1 | 不改 |
| `create-target` | 接线的第一步 | 建目标（MCP 服务器，出站用网关的 IAM 角色），轮询到 READY。**不需要数据域**：部署时一个都没开放也照建；给了 `--namespace-id` 另外核对它在开放的数据域里 | 建一个网关目标 |
| `smoke-channel` | 建完目标之后；之后任何时候 | **不需要数据域，也不需要任何人的令牌**。`tools/list` 恰好七个工具；只读地读控制项里现在开放了什么；经网关调一次 `list_data_domains`、不带用户令牌，**必须被拒**：一个都没开放时文字包含 `This service endpoint serves no namespace`（它来自专用服务读控制项的那一步，所以同时说明网关 → 目标 → 专用服务 → 控制项这一路是通的），已有开放的时包含 `coa.identity.no_user`；文字里**不含**主体的 sub 和任何数据域的 ID。网关上已经挂着拦截器时（升级之后，或以后重跑），这样的调用被拦截器先拒、到不了 COA：核对的是拦截器的拒绝（文字包含 `coa_identity_required`，原因是 `no_principal`），COA 一侧的这两种原因记为跳过并写明为什么 | 不改 |
| `smoke-ungranted` | 建完目标之后；之后任何时候 | 要一个已经开放的数据域（`--namespace-id`）。`tools/list` 恰好七个工具；一次**不带用户令牌**的工具调用**必须被拒**，文字包含 `coa.identity.no_user`，并且**不含**主体的 sub 和命名空间 ID（拒绝的文字会给到调用方的模型和用户）。专用服务只按一次调用所替的那个人读数据（没有服务身份后备），所以数据域里给谁授了权都不影响这一步；它被拒在启用开关和限额之后，说明开关开着、计数可写。`--coa-checks` 另外只读核对日计数加一、日志里有 `refused`/`user_token_missing` 的审计行，行里是传入的主体和命名空间。网关上已经挂着拦截器时，这次调用被拦截器先拒、到不了 COA：核对的是拦截器的拒绝（文字包含 `coa_identity_required`，原因是 `no_principal`，同样不含主体和命名空间的标识），计数和审计行两项记为跳过并写明为什么，给了 `--coa-checks` 也一样；这时它不再说明开关开着、计数可写 | 不改（发一次调用） |
| `smoke-granted` | 合成账号开通、统一登录可用之后 | **以身份源里一个有授权的合成账号的身份**（登录控制台，由控制台“试调一个工具”带上它的令牌）：六个工具各一次成功并与夹具比对；五种必须被拒的调用（换命名空间、`deep-reasoning`、超时 120 秒、未声明的参数、伪造的翻页令牌），外加夹具里自定的，每一种都核对“不是因为没带用户被拒的”。另外直接经网关发一次不带令牌的调用，必须被该拒它的那一方拒掉：网关上没有拦截器时是专用服务（`coa.identity.no_user`），挂着时是拦截器（`coa_identity_required`，原因 `no_principal`；调用到不了 COA） | 不改（发 12 次以上调用） |
| `smoke-user-token` | 账号开通、统一登录可用之后；每次重新部署 COA 或 Launchpad 之后 | 最终用户身份的三种情形：**没带令牌**——直接经网关调两次（一次只带调用方引用，一次再自报 `noUserReason: system_task`），都必须以 `coa.identity.no_user` 被拒，服务主体有没有授权都一样；**无效令牌**——直接经网关，`_meta` 里一枚伪造的令牌、一个空串，必须分别以 `coa.identity.token_invalid`、`token_malformed` 被拒；**有效令牌**——以身份源里的一个合成账号登录控制台，由控制台“试调一个工具”，按 `--user-granted` 应当成功或以 `coa.identity.not_authorized` 被拒。`--coa-checks` 另外只读核对五行审计行（没带令牌的两行 `refused`/`user_token_missing`、两种无效令牌的拒绝原因、`identity=user` 且 `caller_agent_id=hub`）。网关上已经挂着拦截器时，直接经网关的四次（没带令牌的两次、无效令牌的两次）都被拦截器先拒、到不了 COA：四次核对的都是拦截器的拒绝（文字包含 `coa_identity_required`，原因是 `no_principal`），它们的四行审计行记为跳过并写明为什么；经控制台的那一次照旧核对，审计行也照旧（给了 `--coa-checks` 时）。`--require-interceptor`（挂接之后的那一次用）要求网关上挂着拦截器，没挂着这一步不通过：有拦截器、直连的四次拿到的是它的拒绝、经控制台的一次按这个人读到了数据，三件事一起成立才算走了密封路 | 不改（发 5 次调用，登录一次） |
| `register-catalog` | 冒烟通过之后；COA 改了工具定义、`sync-target` 之后 | 登录控制台，`POST /api/registry/import-gateway`（带 `refresh`），记录应当是 `APPROVED`；再把目录里的七个工具定义与网关 `tools/list` 逐个比对。目录里已有这条记录、工具清单与网关现在列出的不一致时，控制台把它改写成网关列出的并重新批准，记录还是那一条——不删记录，已经挂着它的 Agent 不受影响；控制台不肯改（管理员否决或停用过的记录、网关当下列不出工具）时这一步不通过 | 建一条目录记录，或更新已有的那一条 |
| `check-limits` | 账号开通之后 | 读回生效的限额；临时设每分钟 3 次，连发 6 次（前 3 成功、后 3 `Rate limit reached`），下一分钟恢复；`--include-daily` 再验证每日限额；最后恢复原值并读回 | 临时改限额，结束时恢复 |
| `check-killswitch` | 账号开通之后 | 基线调用成功 → 停用 → 第一次调用被拒（`This service identity is not enabled`）并记下秒数 → 启用 → 调用成功、读回为启用 | 临时停用，结束时启用 |
| `check-pin` | 账号开通之后 | 基线调用成功 → 清空 → 调用被拒（`This service endpoint serves no namespace`），点名原数据域同样被拒 → 改成一个**不存在的**数据域（工具现生成的随机 ID，不由操作者给）→ 对原数据域的调用因“没有开放”被拒、对那个 ID 的调用因“没有授权”被拒 → 写回原值 → 调用成功、读回是原值。每一段之间都没有部署 | 临时改开放的数据域，结束时写回；写不回就清空 |
| `sync-target` | COA 改了工具定义之后 | `synchronize_gateway_targets`，轮询到 READY | 触发一次同步 |
| `delete-target` | 建错了重来 | 删目标；`--confirm-target-id` 必须等于按名字查到的目标 ID | 删一个网关目标 |

**读数据的几步，每一次调用都点名 `--namespace-id`。** `smoke-ungranted`、`smoke-user-token`、`smoke-granted`、`check-limits`、
`check-killswitch` 发的调用都带 `namespaceId`（`smoke-granted` 的夹具里自己点名了数据域的调用照夹具的）。1.0.11 起专用服务只按
数据域 ID 读数据：不点名的调用先验身份，再回一份可选的数据域清单（`namespaceRequired`，不是错误），开放一个时也一样；1.0.10 和更早，
开放的多于一个时它答 `namespaceId is required`，开放一个时替调用用那一个。所以这几步一律点名（`check-pin` 的基线和恢复也点名），在开放一个和开放几个数据域的环境上做法相同；
`smoke-user-token` 读到的是那份清单时 `valid.read_named_domain` 不过，说明点名的数据域没有到专用服务。`--namespace-id` 不在开放的数据域里时，它们在发任何调用之前停在
`runtime.namespace_pinned`，这一项的 `detail` 写着现在开放的是哪些、该怎么办；数据域开放着而测试账户在它上面没有授权时，
`smoke-user-token` 的 `valid.succeeded` 不过，`detail` 写着由谁、在哪里授权。`check-pin` 不一样：它要改写开放的数据域，
所以仍然要求开放的恰好是 `--namespace-id` 一个。

**这三步的调用怎么发，取决于网关上有没有拦截器。** `check-limits`、`check-killswitch`、`check-pin` 都靠同一种调用判断：它过了专用服务的
开关、数据域、限额这几关没有。网关上没有拦截器时，调用直接经网关发、不带用户令牌：专用服务先过这几关（并计数），然后才以
`coa.identity.no_user` 把它拒掉，所以“以这个码被拒”就是“过了这几关”，而且一次数据都没读。网关上挂着拦截器时（部署和升级会
挂上），这样的调用被拦截器先拒、到不了 COA，这三步就做不了；所以这时它们**以一个在数据域里有授权的测试账户登录控制台**，由控制台
“试调一个工具”发调用（与 `smoke-granted` 同一条路，同一组六个参数：`--console-url`、`--console-ca-file`、`--console-workspace`、
`--idp-issuer`、`--user-login`、`--user-password-parameter`）。专用服务的这几关对谁的调用都一样（计数算在服务身份上）：过了的那几次
按这个人的授权读到数据，被拦住的那几次得到的是专用服务同一句拒绝，核对的文字不变。挂着拦截器而没给这组参数时，工具在改任何东西
之前拒绝运行（退出码 2，演练也是）；没挂拦截器时给了也不用，照旧。这个账户要用一个只在这个数据域有授权的普通账户：`check-pin` 的第二段
要看到它在那个不存在的数据域上被拒，到处都有授权的管理员账户过不了这一条。`check-limits` 在这条路上调低限额之前先以这个账户调
一次，读不到数据就不动限额。

**拦截器的拒绝长什么样。** 它答的是一个 JSON-RPC 错误（HTTP 200，`error.code` 是 `-32002`，原因写在 `message` 的方括号里：
`coa_identity_required: no data was read (reason: <词>). …`），不是工具结果；运行时把它交给模型时才压平成工具结果里的一段文字。
本工具两种形状都认，并核对原因词：操作者自己的凭证直接发的调用不带主体令牌，词是 `no_principal`。

**独占**：`check-limits`、`check-killswitch` 和 `check-pin` 的执行模式会让所有经这个网关调 COA 的调用短暂受限或失败；计数按主体算，
与真实用户共用。要在没有别人调用的时段跑，三个不要同时跑。它们在 `finally` 里恢复：限额恢复成测试前的值（包括原先的覆盖值），
开关重新启用，开放的数据域写回原值（按表里读到的现值写，不按工具自己记的）；写不回就清空，清空也做不到时
`restore.cleared_instead` 不过，并写明控制项里现在是什么、补哪两条命令。
`check-pin` **只撤销它自己的改动**：控制项里的值、“谁改的”、“何时改的”都对得上这次运行的某一次写入，才写回或清空。
运行期间别人改过控制项（比如有意清空），它不动，`restore.pin_untouched_by_others` 不过，写明现在是什么、表里记的是谁在什么时候改的；
清空之后发现已被别人动过，第二段也不做。认的是表里的记录，读和写之间的那几毫秒仍然防不住。调低限额、停用的那一次调用本身出错（比如函数已经生效之后才超时）也会走到恢复；
恢复用的调用没有拿到应答时再试一次。恢复的结果是一项检查：`minute.limit_restored`、`day.limit_restored`、`enable.control`、`restore.namespaces`。
它不过就说明限额可能还停在测试值上，或者接入停在"停用"这一侧（安全的一侧），按检查里写的手工恢复。

## 开放的数据域

专用服务开放哪些数据域，不在 COA 的部署配置里，也不在 runtime 的环境变量里：它是服务身份控制项（计数表里
`pk=SERVICE#<主体>`、`sk=CONTROL`）的 `namespaces` 属性，runtime 每次工具调用都读一次，不缓存
【`coa/docs/cn/interfaces/mcp-service-identity.md` §2b】。所以：

- **部署之后才写，换它不用部署。** `set-namespaces --execute` 之后的下一次调用就按新值；正在进行的调用按它开始时读到的值做完。
- **没写就是什么都不开放。** 控制项里没有这一项（或那一项不是一组数据域 ID），每次调用都被拒
  （审计原因 `no_namespace_pin` / `bad_namespace_pin`），没有默认数据域，也没有“全部”。
- **它只是第二道锁。** 写进去的数据域，要它的所有者给调用所替的那个人（或他所在的组）授了权才读得到；
  `check-pin` 验证的就是这一点：控制项指向一个没有授权的数据域，调用过了“开放”这一关，被“没有授权”挡住。
- **它还决定“问的是哪个数据域”。** 控制项指着谁，用户的调用就按**本人**在那里的授权判定；
  1.0.10 和更早，网关的调用不带命名空间时，只开放一个就是它（1.0.11 起不带的调用不读数据，带着 ID 的照样按控制项判定）。所以把控制项指向一个真实的数据域，就是对平台管理员和在那里有授权的人
  开放了它，而且是不声不响地换了数据域。`check-pin` 的第二段因此不用真实的数据域，用工具现生成的、不存在的 ID；
  **只有清空（什么都不开放）才是对所有人都读不到数据的状态**，恢复不了时退到的就是它。
- **谁能改。** 写入有两个入口。平时用的那个：控制台的数据域页面（COA 的 agent-access 接口），数据域的所有者、维护者和平台管理员可以开放或收回**自己有管理权的那个数据域**；接口后面的函数只动得了开放的数据域和它的记录这几个属性，日志里每次改动一行 `agent_access_changed`，带着经验证的本人身份。运维用的那个：初始化函数的 `set-service-identity-namespaces` 动作，谁能调用这个函数谁就能改
  （账号管理员；控制台主机的角色**直接**不能）。runtime 自己的角色只能改计数（`calls`、`expiresAt`），改不了这一项。
  每次改动在函数的日志里留一行 `idp_set-service-identity-namespaces`：改之前、改之后、时间，以及本工具从 STS 读到并报给它的操作者。
  “谁”是自报的：函数看不到调用它的是谁。
- **两个人同时改不会互相覆盖。** 本工具把刚读到的现值作为条件交给函数；到写的时候已经不是这个值，函数不写、报错，
  工具退出码 3，表里是另一个人的值。

`precheck` 和每个带 `--principal`、`--namespace-id` 的步骤都核对 `runtime.namespace_pinned`：控制项里开放的数据域里有
`--namespace-id`。

没有做成一条"全部跑完"的命令：建目标和带授权的冒烟之间隔着 COA 一侧的授权，要由命名空间所有者来做。

## 重建了 Launchpad 网关角色之后

网关角色被同名重建之后，COA 资源策略里的放行认的还是
旧角色，策略里的主体可能变成一串 `AROA…` 的内部 id。调用暂时还通，只是因为角色自己的身份策略里有调用权限；
一旦有人收紧它，所有调用立刻 403。所以**每次重建 `launchpad-gateway-role-…`（Launchpad 基础栈删掉重建、失败后重来），
COA 一侧都要对专用 runtime 重新 `put`、`verify`、`enable`**，然后回来跑一次 `precheck --principal …`。

凡是带 `--principal` 的步骤（`precheck`、`set-namespaces`、`check-namespaces`、`create-target`、两个冒烟、`check-limits`、`check-killswitch`、`check-pin`）都会先只读核对下面四项，
有一项不过就不往下做：

| 检查 | 通过标准 | 抓的是什么 |
|---|---|---|
| `caller_role.verified_for_gateway_role` | COA 的 `verify` 记下的调用方角色等于网关的角色 ARN | 策略是为别的角色放的；`put` 之后还没 `verify` |
| `caller_role.verified_after_role_creation` | `verify` 的时间不早于角色的创建时间 | 角色在 `verify` 之后被重建过（ARN 没变，别的都看不出来） |
| `resource_policy.runtime_allows_gateway_role`、`…endpoint_allows_gateway_role` | runtime 和 DEFAULT 端点上的策略，放行的主体恰好是网关的角色 ARN | 主体已经变成内部 id；某一份策略不在了 |

重放策略本身不在这个工具里（那是 `coa/scripts/cn_service_runtime_policy.py`）；本工具只负责发现"该重放了"。
角色还不存在时放策略会被拒（`Invalid principal in policy`），所以 Launchpad 基础栈要先于 COA 的 `put`。

## 用法

**参数文件、夹具、CA 和结果文件都放在 git 检出之外。** 参数文件和结果里有带账号 ID 的 ARN；留在检出里是未跟踪文件，
COA 的部署脚本会因为"检出不干净"拒绝之后的每一次部署，也迟早被误提交。工具对检出里的这些文件一律拒绝（退出码 2）：
`@参数文件`、`--fixture`、`--console-ca-file`、`--output`。下面用 `$WORK` 表示检出之外的一个工作目录
（就用部署时的工作目录），`$REPO` 是检出的根。

参数可以写进文件（每行一个参数），用 `@文件` 引用：

```text
# $WORK/v3.args：这套环境的标识。值从两边的栈输出里抄，不要从别的脚本或结果文件里抄。
--region
cn-northwest-1
--launchpad-env
v3
--gateway-name
launchpad-gw-v3
--target-name
coa
--runtime-arn
arn:aws-cn:bedrock-agentcore:cn-northwest-1:<ACCOUNT_ID>:runtime/coa3_v3_mcp_svc_launchpad-<后缀>
--coa-prefix
coa3
--coa-env
v3
--identity-name
launchpad
```

```bash
REPO=<检出的根>
WORK=/仓库之外/lpcoa-v3                      # 参数文件、夹具、CA、结果都在这里
export COA_WIRING_OUTPUT_DIR="$WORK/wiring"  # 每一步的结果存成 <步骤>-<UTC 时间>.json；不设就是 ~/.local/state/lpcoa/coa-wiring
CW="$REPO/integration/scripts/coa-wiring"
A="@$WORK/v3.args"
P="--principal <主体>"                        # 接线不需要数据域
N="--namespace-id <一个已经开放的数据域的ID>"   # 只有读数据的冒烟和运维命令要
C="--profile <配置名>"

$CW validate        $A                    # 不连云
$CW precheck        $A $P $C              # 只读，连同资源策略与网关角色的核对
$CW create-target   $A $P $C              # 演练：看 planned
$CW create-target   $A $P $C --execute    # 不需要数据域
$CW smoke-channel   $A $P $C --execute    # 七个工具；没有用户令牌的调用被拒（一个都没开放时：没有数据域开放）
#   …… 在控制台的数据语义中心建数据域（“开放给 Agent”默认勾着），或在已有数据域的页面上开放 ……
$CW check-namespaces $A $P $C             # 只读：现在开放的是哪些
$CW smoke-ungranted $A $P $N $C --execute --coa-checks
#   …… COA 一侧授权：给身份源的 launchpad-users 组（或给合成账号本人），不给服务主体 ……
$CW register-catalog $A $C --execute \
    --console-url https://<控制台地址>:8443 --console-ca-file "$WORK/ca.pem" --console-workspace <工作区ID> \
    --console-user local-admin --console-password-parameter <存密码的SSM参数名>   # 内置管理员只叫 local-admin；参数名要以 -v3 结尾
#   这三步：网关上挂着拦截器时，每一条后面再加 smoke-granted 的那六个登录参数（见上文），以测试账户本人发调用
$CW check-limits    $A $P $N $C --execute --expect-calls-per-minute 300 --expect-calls-per-day 50000
$CW check-killswitch $A $P $N $C --execute
$CW check-pin       $A $P $N $C --execute    # 第二段指向工具现生成的、不存在的数据域；不接受操作者给的 ID
#   …… 统一登录可用、在身份源里开了一个合成账号（在数据域里有授权）之后 ……
$CW smoke-granted   $A $P $N $C --execute --fixture "$WORK/fixture.json" --unpinned-namespace-id <另一个命名空间ID> \
    --console-url https://<控制台地址>:8443 --console-ca-file "$WORK/ca.pem" --console-workspace <工作区ID> \
    --idp-issuer https://<入口地址>:8443/idp/realms/platform \
    --user-login <合成账号的登录名> --user-password-parameter <存密码的SSM参数名>
$CW smoke-user-token $A $P $N $C --user-granted <yes或no> \
    --console-url https://<控制台地址>:8443 --console-ca-file "$WORK/ca.pem" --console-workspace <工作区ID> \
    --idp-issuer https://<入口地址>:8443/idp/realms/platform \
    --user-login <合成账号的登录名> --user-password-parameter <存密码的SSM参数名> --coa-checks   # 演练；加 --execute 才发调用
```

`smoke-granted` 和 `smoke-user-token` 的“有效令牌”为什么经控制台：用户的令牌由控制台的后端用它存着的刷新令牌向身份源换，不出现在任何
接口的应答里，登录客户端的密钥也只在控制台主机上，操作者手里拿不到一枚真令牌。所以工具像一个登录了的用户那样调控制台的
`POST /api/tools/call`，由后端带上令牌——这正是部署后要验的整条通路（控制台 → 网关 → 拦截器 → COA）。要用**身份源里的
账号**，不能用内置管理员（它不在身份源里，没有用户令牌，它的调用到 COA 会以 `coa.identity.no_user` 被拒）；账号要先登录过
一次并被批准进了工作区。存密码的参数名同样要以 `-<Launchpad 环境名>` 结尾。`--user-granted` 没有默认值：工具不知道数据域
所有者给这个账号授了什么，由操作者说，说错了检查就不过。
`check-limits`、`check-killswitch`、`check-pin` 在没有拦截器的网关上仍然不带用户令牌发调用：
它们把“通过了开关和限额、随后以 `coa.identity.no_user` 被拒”当作“放行”，把限额和开关自己的拒绝文字当作“拦住”；挂着拦截器时改为以测试账户本人发，“成功”是“放行”（见步骤表下面的说明）。无效令牌是工具自己造的（声明照契约写，签名是一串固定的字节），不含任何真实凭证。

`register-catalog` 会往控制台的工具目录里写一条记录，所以它先确认控制台属于这套环境，两道：
存密码的参数名必须以 `-<Launchpad 环境名>` 结尾（不带后缀的是默认部署的，连云之前就拒绝）；
登录之后、导入之前读一次导入预览（只读），控制台自己的网关必须就是按名字查到的那个网关，否则不导入（`console.platform_gateway`）。

夹具（`--fixture`）是这套环境的数据集上的问题和期望，不进仓库；形状见 `examples/granted-fixture.example.json`。
`calls` 要恰好有六个工具，每个给 `arguments` 和可选的 `contains`（返回文字里必须出现的子串）；字符串里的
`{namespace_id}` 会换成 `--namespace-id`。`extra_refusals` 放数据集相关的、必须被拒的调用（比如问到命名空间里没有的数据）。

## 输出

每一步往标准输出写一份 JSON，同时存成文件，标准错误里有一行摘要（写着存到了哪）。文件的位置：`--output <文件>`；
不给就是 `$COA_WIRING_OUTPUT_DIR/<步骤>-<UTC 时间>.json`，变量没设时目录是 `~/.local/state/lpcoa/coa-wiring/`。
文件权限 600（里面有带账号 ID 的 ARN）。位置落在某个 git 检出里时工具拒绝运行。

```json
{
 "tool": "coa-wiring", "step": "create-target", "mode": "execute", "ok": true,
 "started_at": "…Z", "finished_at": "…Z",
 "inputs": {"region": "…", "gateway_name": "…"},
 "checks": [{"id": "target.ready", "ok": true, "expected": "READY", "actual": "READY"}],
 "skipped": [],
 "data": {"gateway": {}, "runtime": {}, "target": {}, "created": true, "waited_seconds": 11.0}
}
```

- `ok` 为真当且仅当每一项 `checks` 都通过且没有 `error`。检查的 `id` 是稳定的，编排可以按名字断言。
- `skipped` 是没法做的检查（没给 `--coa-checks`、控制面没返回 runtime 的环境变量），不算通过也不算失败。
- 演练模式多一个 `planned`。

| 退出码 | 含义 |
|---|---|
| 0 | 检查全部通过 |
| 1 | 有检查没过 |
| 2 | 拒绝运行：参数不合法、标识不一致、在拒绝名单里、夹具形状不对 |
| 3 | 运行出错：云上的调用报错、控制台或初始化函数没有按预期作答 |

密码、会话 Cookie、凭证不进任何输出。控制台密码只从 SSM 参数里读，不接受命令行或环境变量传入。

## 需要的权限

| 步骤 | 调用 |
|---|---|
| 全部（除 `validate`） | `sts:GetCallerIdentity`；`bedrock-agentcore:ListGateways`、`GetGateway`、`ListGatewayTargets`、`GetGatewayTarget`、`GetAgentRuntime` |
| 带 `--principal` 的步骤 | 计数表的 `dynamodb:GetItem`；`iam:GetRole`（网关角色）；`bedrock-agentcore:GetResourcePolicy`（runtime 和 DEFAULT 端点） |
| `create-target` / `sync-target` / `delete-target` | `bedrock-agentcore:CreateGatewayTarget` / `SynchronizeGatewayTargets` / `DeleteGatewayTarget` |
| 经网关调用的步骤 | 对该网关的 `bedrock-agentcore:InvokeGateway`（入站是 IAM） |
| `smoke-ungranted --coa-checks`、`smoke-user-token --coa-checks` | 专用 runtime 日志组的 `logs:FilterLogEvents` |
| `smoke-user-token`、`smoke-granted`；网关上挂着拦截器时的 `check-limits` / `check-killswitch` / `check-pin` | 密码参数的 `ssm:GetParameter`（带解密）；到控制台地址和入口地址的 HTTPS |
| `register-catalog` | 密码参数的 `ssm:GetParameter`（带解密） |
| `check-limits` / `check-killswitch` / `set-namespaces` / `check-pin` | `lambda:InvokeFunction`（`<前缀>-<环境>-idp-init`） |

## 测试

```bash
python3 -m pytest integration/tests -q
```

不访问 AWS，不需要凭证。要 Python 3.11 以上和 pytest；`boto3` 只在真实运行时才引入
（签名传输的那两个用例用到 `botocore`）。结果文件的默认目录在用例里指到临时目录，不碰家目录。

- `tests/wiring_fakes.py` 里的桩：一个假的控制面、一个按接口文档建模的假专用服务（固定命名空间和选项
  → 开关 → 两个计数 → 授权，初始化函数可以注入"生效之后超时""没生效就断开""函数报错"三种故障）、一个假的控制台。
- `tests/test_wiring_contract.py`：工具按字面依赖的另一边的常量（COA 的拒绝文字、初始化函数的动作名、计数表的键、
  资源名的拼法；最终用户身份的两个键名、拒绝代码和审计行的字段；Launchpad 控制台的四个接口和“试调一个工具”）在
  `coa/` 和 `launchpad/` 的源码里还找得到。那边改了字面，这里会红，
  提醒把 `coa_wiring/coa.py` 或 `console.py` 跟上。
- `tests/test_wiring_docs.py`：本文里的每条示例命令，交给真正的参数解析器
  和离线规则；示例引用的脚本路径在仓库里；示例不把文件放进检出。

## 限制

- **`sync-target` 的 `target.resynchronized`** 看的是同步之后目标的 `lastSynchronizedAt` 变了没有。服务没有更新这个时间时
  这一项不过，要人看目标的状态。
- **`get_agent_runtime` 没有返回环境变量时**，主体、命名空间、计数表与 runtime 配置的核对记为 `skipped`，
  `check-limits` 读不到配置里的限额而失败。
- **资源策略里放行的主体**照 COA 策略脚本写的文档形状读（`Principal: {"AWS": …}`）。角色重建之后读到的主体有时还是 ARN、
  有时是内部 id，所以另有按创建时间的那一项检查，不只靠它。
- **审计行按子串匹配。** `--coa-checks` 找的是 `mcp_service_call`、工具名、`refused` 和拒绝原因这几个词，
  `"identity": "user"` 按两种空格的写法找；平台换了包装容器日志的方式就会漏。
- **未声明的参数、伪造的翻页令牌。** `smoke-granted` 对前者要求拒绝的文字含 `Unknown argument`，对后者只要求 `isError`。
  网关先按自己的结构拦下时，文字会不同。
- **网关目标上的 MCP 会话**没有设置。`precheck` 只报告网关级的会话配置是否存在（`data.gateway.mcpSessionsConfigured`）。

## 不在这个工具里的

- COA 一侧的步骤（`cn_service_runtime_policy.py`、初始化函数的 `add-`、令牌声明检查、授权），包括重建网关角色之后的重放。
- 取一枚真实的用户令牌、带着它直接经网关调 COA：工具做不了（见上文），有效令牌只经控制台验。因此“有效令牌被篡改”
  “甲的令牌配乙的引用”“已停用的用户”这几种只在 COA 的单元测试和本机真令牌演练里验过（`coa/idp/scripts/verify_end_user.py`）；
  部署后的人工核对见 `coa/docs/cn/interfaces/mcp-service-identity.md` 第 3a 节末尾的 8 步。
- 把工具挂到测试 Agent 上、两种 Harness 各问七题，以及耗时基准、拒绝告警。
- 配置读回里的 `defaultMaxResults`、`defaultIncludeProperties`、两个告警、日志保留期。
- 地址栈：在 `platform/addresses/`。
