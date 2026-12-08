# integration/acceptance：Launchpad 与整合层的验收驱动

`lpcoa-acceptance` 一条命令按序跑完 Launchpad 和接线部分的二十三项验收，产出与 COA 12 项
（`coa/e2e-cn/run.py`）同一种格式的 `summary.json`。COA 自己的 12 项不在这里，两边的项号不重（COA 是 1 到 12，这里是 21 到 43）。

验证有两层：整个流程在假的控制台、假的入口和身份源、假的 AWS 上走通，并且逐个缺陷验证过"哪一项、红在哪一条检查上"
（`integration/tests/test_acceptance_*.py`）；十一项（21 到 24、28、32 到 37）和 27 项的后一半在本机的真 Keycloak、
真 Launchpad 后端和产品自己的 nginx 配置上跑（`launchpad/tests/e2e/oidc-local/acceptance.py`；COA 的入口是一个用 COA 自己的
入口验签代码把关的替身；27 项后一半接的是 COA 自己的专用服务，网关是替身）。别的项要 AWS 或真的 COA。
数据页面由控制台后端代持令牌：这些项只带控制台的会话调数据接口，不向身份源要任何令牌。驱动的限制见"限制"一节。

## 二十三项

| 项 | 做什么 | 通过标准（摘要） | 会改什么 |
|---|---|---|---|
| 22 | 第一个管理员首次登录改密码 | 带 `--first-admin-login`：临时密码登录时身份源先要新密码；不带：临时密码已经登不上、选定的密码能登。控制台里首次登录是"待批准"，内置管理员（`local-admin`）批准后进入；控制台里它的账号名就是登录名（`admin` 就是 `admin`，不是 `admin-2`），也不是内置管理员的名字 | 带 `--first-admin-login` 时选定管理员的密码；控制台里它的账号（没有时建并批准） |
| 23 | 新用户首次登录等批准 | 身份源开户 → 临时密码被要求换掉 → 控制台答"待批准"、没有会话、数据请求 401 → 用户表里一条 pending 的成员 → 批准并给工作区 → 再登录进入，是成员，用户管理接口 403，数据请求有回答；本地表单拒绝身份源的账号 | 身份源和控制台里各一个 `lpcoa-acc-<运行号>@example.com` |
| 24 | 停用后会话和访问凭证失效 | 程序发起一次配对；成员先试着**不输密码**确认（把授权地址里的 `prompt=login` 和 `max_age=0` 去掉，让身份源拿刚登录的会话答复）——控制台必须不确认、程序必须还在等；再照常确认并在身份源**重输一次密码**（没有重输就红），程序取到 `/v1` 访问凭证（同一个设备码取第二次是 404）并确认可用 → 在身份源停用（管理函数的 `disable-user`）→ 等待时间内会话 401、访问凭证 401、数据请求 401、控制台账号变成 disabled、身份源拒绝再登录；记下各用了几秒 | 那个账号在身份源被停用；一枚访问凭证（随账号失效） |
| 32 | 登出后另一边的会话 | 在控制台登出：控制台自己结束会话（旧 Cookie 放回去是 401），**数据请求立刻 401**，不出确认页就回到控制台，再登录要重新输密码。这个人在身份源那一侧登出（身份源自己的登出页，点确认）：控制台的会话在等待时间内失效，数据请求跟着 401，记下秒数 | 一个 `…-out` 账号，它的会话被结束两次 |
| 33 | 到期账号 | 管理员把账号设成已到期：下一个请求 401，**数据请求立刻 401**（不等后端手里的令牌过期）；再登录被拒（控制台说已到期，或身份源先拒），重新登录这一趟之后数据请求仍然 401；用户表里是 expired。延期之后登录和数据请求都恢复 | 一个 `…-exp` 账号，到期后再延 7 天 |
| 34 | 一样凭据只打开它该打开的 | 浏览器里只有控制台的会话 Cookie（它打开数据请求是对的），另一样是程序手里的、成员本人的 `/v1` 访问凭证（配对取得，同 24）。访问凭证放在 Bearer 或会话 Cookie 里都打不开数据请求，也不是控制台的会话（当 Cookie、当 Bearer 调控制台接口都是 401）；会话 Cookie 的值当访问凭证不认；绕过控制台直接找 COA 的入口，不带凭据、带会话 Cookie、把 Cookie 的值或访问凭证当 Bearer，都被拒。每样凭据调自己那一边是通的 | 一个 `…-mix` 账号，一枚访问凭证（作废） |
| 35 | 身份源的暴露面：自己注册进不来 | 入口上 `/idp/admin/` 和 master realm 是 404；登录页没有找回密码的链接；一个这一轮开的账号连续输错 `--lockout-failures` 次（默认 30，realm 的设置）之后，对的密码也登不上。**申请页开没开，取身份源在发现文档里自己说的（`prompt_values_supported` 里有没有 `create`），两种状态各有一套标准。** 关着：登录页没有申请入口，注册地址不给表单。开着：身份源的登录页和控制台的登录页都有“申请账户”；驱动自己在申请页上提交两条申请——提交不让人登录，建出的账号没有邮箱、不在任何组，出现在管理员的申请列表里；**批准之前这个账号什么都拿不到**：输对密码，控制台、MCP 客户端、账号自助页都不发授权码，向令牌端点直接递密码八个客户端都拒绝，控制台的本地表单和 COA 的入口都不认；一条由管理员在控制台拒绝，身份源里随即没有这个账号；做一次定时在做的那种检查（它只按规矩开合申请页，不删任何账号）：检查之前等着的申请——这一轮的和别人早先提交的——一条不少，运维开的还没登录过的账号、第一个管理员都还在，申请页还开着；另一条由管理员在控制台批准，之后同一个密码登得进控制台、同样的请求拿得到授权码，在控制台里是普通成员 | 一个 `…-lock` 账号，被锁住（清理时删）。申请页开着时另有两条申请：`lpcoa-acc-<运行号>-ap1`（被批准，身份源和控制台里各一个账号，清理时都删）、`…-ap2`（被拒绝，当场删掉）；一次定时的检查（和每 15 分钟做的是同一个动作，不改动任何账号） |
| 36 | 多人同时登录 | `--concurrent-sign-ins` 个账号同时从这台机器登录：每个都走到控制台（待批准），没有 429，全部在 5 分钟内 | 这么多个 `…-cNN` 账号和同样多的待批准账号（清理时删） |
| 37 | 成员之间 | 访问凭证只列给本人（成员要“所有人的”也只拿到自己的）、别的成员作废不了；成员调用户管理接口（列、改、删）都是 403；撤掉工作区授权后下一个请求 403，还回去恢复；新批准的成员默认没有“建 Agent”的权限，真去建被拒（403）。成员看得到账号里多少个不属于这套环境的网关：只记录 | `…-a`、`…-b` 两个账号，一枚访问凭证（作废），一次工作区授权的撤销和恢复 |
| 38 | 没有 COA 授权的控制台用户 | 只带控制台的会话：读自己的授权是 200、列表为空（控制台放行了这个会话）；数据域列表、授权列表、角色列表、系统健康都是 403，按地址打开命名空间被拒。把这个账号在控制台里升成管理员再看一遍：还是这样 | `…-a` 账号临时当一会儿控制台管理员 |
| 25 | 登记模型提供方并能对话 | 提供方已登记（没有就登记）、地址相符、凭据名带环境后缀、密钥已配置、探测连通且认证通过；模型已登记（没有就登记）、探测时答了一次对话请求、支持工具调用 | 提供方和模型没有时登记（留着，是环境自己的） |
| 26 | 建一个 Agent 并跑一轮 | 建 Harness Agent → 部署完成 → 问"17 + 25"，回答含 42 且不是回声 → 删除并读回 | 一个 `lpacc-<运行号>` 的 Agent（一次构建、一个 runtime），用完删 |
| 41 | 网关上的工具、记忆、追踪，成员之间的对话 | 建一个挂着 COA 目标的工具（平台不自带样例工具）、带短期记忆的 Agent；**身份源的第一个管理员**（在 COA 里有授权）在对话页问 `--agent-questions` 的第一题，回答里有那一题的值（COA 按人授权，验收开的成员在 COA 里没有授权；内置管理员没有用户令牌，由它提问读不到数据，所以这一问和 43 项一样由第一个管理员来问，Agent 带着他的令牌查。工具替登录的人调用另见 27 项的后一半）；成员在同一个 Agent 上说一句话，同一对话里第二问记得第一问；调过工具的那一轮的追踪在等待时间内出现并有模型活动；对话只有开它的人列得到、别的成员读不了——经对话页读不了，经追踪栏和可观测页的几个地址也读不到对话里的字（对照是开对话的人自己在同样地址上读到的）。这一条对两场对话各验一遍：成员记颜色的那一场，和调过工具的那一场（找的是问题本身和那一题里够长的值，即工具的入参和返回） | 一个 `lpacc-<运行号>-tool` 的 Agent（一次构建），用完删；第一问的工具调用计入这条通道的限额 |
| 27 | 经网关调 COA：六个工具各一次，必须被拒的调用，和"这一次是替谁做的" | 前一半是接线工具 `smoke-granted` 的每一项检查：**以 `--data-user-login` 这个合成账号的身份**（它在数据域里有授权，角色要在 `ontology-analyst` 以上——`data-analyst` 按设计看不到本体，六个工具里读本体的会被拒；它在控制台里要有“部署”这项权限，经控制台调工具要它；接线工具登录控制台，由控制台带上它的令牌）六个工具各一次并与夹具比对、几种必须被拒的调用，外加一次不带用户令牌的调用必须被拒——专用服务只按一次调用所替的那个人读数据，没有服务身份后备；网关上没有拦截器时是专用服务以 `coa.identity.no_user` 拒的，挂着时是拦截器先拒的（`coa_identity_required`，原因 `no_principal`）。后一半是三次经控制台“试调一个工具”的调用和 COA 的审计行：有授权的人（第一个管理员）按他的授权成功、记在他名下；没有授权的成员以 `coa.identity.not_authorized` 被拒；**内置管理员（没有令牌）读不到数据**，由谁拒取决于网关（驱动先读 `GetGateway`，两种各只认自己那一种答法）：没有拦截器时是 COA，以 `coa.identity.no_user` 被拒，审计行是 `refused` / `user_token_missing`、原因 `builtin_admin`；挂着拦截器时（部署和升级会挂上）是拦截器，控制台答 `gateway.data_identity_required`、原因 `builtin_admin`，COA 一侧这段时间**没有**任何一行说明有一次没点名任何人的调用到了它那里。给了 `--without-end-user-identity` 时没有人读得到数据：只做 `smoke-ungranted`（不带令牌被拒），这一项记 not-run | `…-a` 账号；14 次以上调用计入服务身份的限额 |
| 42 | COA 服务身份的令牌声明 | 用服务身份的凭据取一枚令牌，只看声明：`sub` 是给定的主体，受众含 `coa-mcp-service`、不含替用户取令牌才有的三个受众（`launchpad-web`、`coa-console`、`coa-mcp-delegated`），没有 `groups` 和 `email`，有效期 300 秒 | 不改 |
| 43 | 两种 Harness 各答一遍题 | 自建 Harness 和 DeepSeek 模板各建一个挂着 COA 目标的 Agent，把 `--agent-questions` 里的每道题问一遍，回答里有期望的值。建 Agent 的是内置管理员，**提问的是第一个管理员**（经统一登录；要它在控制台有一个已批准的账号，见 22 项）：Agent 带着提问的人的令牌查 COA，专用服务按这个人的授权答。内置管理员没有用户令牌，由它提问读不到数据（没有服务身份后备） | 两个 Agent（两次构建），用完删；工具调用计入这条通道的限额 |
| 28 | 并入控制台的数据页面能取到数据，令牌不到浏览器 | 控制台地址上：数据页面的地址返回入口文档；`/runtime-config.json` 里请求要去的是本地址上的路径；**只带控制台的会话**读到数据域列表（含给定的命名空间）、这个数据域、它的数据源，全程没有向身份源要过令牌。被拒的：没有会话（带不带自己编的令牌都是 401，带着会话时编的令牌不算数）、内置管理员（403）、不带标记头的写请求和别的站点发来的请求（403）、旧的转发前缀（404）。问后端要令牌的那个地址对外是 404，每个应答里都搜不到令牌 | 不改 |
| 31 | 备份能恢复到最近的时间点（只读） | 这套 COA 部署的栈里每张 DynamoDB 表的时间点恢复是开的；身份源数据库和图数据库集群的自动备份至少留 7 天；三种资源最近可恢复的时间点都在 24 小时之内。书面说明过不需要的表用 `--backup-exempt` 列出。 Launchpad 主机的台账不在其中：它没有备份，丢了或坏了用代码重新部署 | 不改 |
| 39 | 保留和保护的成套读回（只读） | 带数据的八个 COA 栈和 Launchpad 主机栈开了终止保护；主机实例开了终止保护，另有一块不随实例删除的数据卷；控制台和入口的两个地址在账号里并且挂着；专用 runtime 的日志组保留 90 天；身份源栈里的密钥和数据库删栈时保留（读模板） | 不改 |
| 40 | 控制台主机的网络面和角色（只读） | 主机的安全组里对所有人开放的只有控制台的端口；主机角色没有挂管理员一类的托管策略 | 不改 |
| 29 | 切断开关 | 接线工具 `check-killswitch`：停用后第一次调用被拒，启用后恢复，读回为启用。网关上没有拦截器时调用不带用户令牌；挂着时以 `--data-user-login` 这个账户本人经控制台发（不带令牌的调用到不了 COA），这一轮没有这个账户就做不了，并说明该给什么 | **独占**：停用到启用之间所有经网关调 COA 的调用被拒 |
| 30 | 限额 | 接线工具 `check-limits`：读回等于期望值；临时调低后前几次成功、接着被拒、下一分钟恢复；恢复原值并读回。`--include-daily` 加每日限额。调用怎么发同 29 项 | **独占**：约一分钟内别的调用方被限流 |
| 21 | 内置管理员应急登录 | 没登录时接口 401；错密码 401；本地表单登录成功、是管理员；会话 Cookie 是 HttpOnly、Secure、在 `/api` 下、不超过 8 小时；登出后把旧 Cookie 放回去是 401 | 内置管理员的所有会话失效（它登出一次就是这样）；一次失败的登录计数 |

一轮的顺序就是表里的顺序：独占的两项在后面，21 项在最后（它的登出会结束内置管理员的所有会话，所以等别的都做完）。39、40、31、42 只读；26、41、43 要建 Agent，一共四次构建；27、37、38、41 共用 `…-a` 这个成员（每次重新开户、重新登录）。每一项自己准备前提，可以单独重跑（`--items`），重跑不覆盖上一次的证据。

## 规矩

1. **所有环境标识必须显式给，没有默认值。** 区域、两边的环境名、网关、runtime、服务身份、主体、命名空间、控制台地址、
   签发者、CA 文件、工作区、内置管理员的用户名和存它密码的参数名、结果目录：漏一个就不运行。有默认值的只有等待时间和两个选项
   （提供方的类型、Harness 模板）。凭证也要明说：`--profile <名字>` 或 `--ambient-credentials`。
2. **拒绝名单在创建任何客户端之前生效**（退出码 2）。规则就是接线工具的那一套（`coa_wiring/guard.py`，名单的唯一来源是
   `platform/guard`），外加这个驱动自己的：控制台地址和签发者必须是不带多余路径的 https 地址，并且是两个不同的地址；
   存密码的参数名以 `-<Launchpad 环境名>` 结尾；CA、夹具、结果目录、`@参数文件` 都在 git 检出之外；控制台和入口的地址不在
   `LAUNCHPAD_E2E_FROZEN_HOSTS`（机器上记的冻结环境的地址，与 `launchpad/tests/e2e` 是同一个变量）里，哈希也不在冻结名单里。
3. **默认是演练。** 不加 `--execute` 不发任何请求：不建 AWS 会话，不连控制台，不连身份源；打印一份 JSON 计划，
   写明每一步会发的调用和会改的东西。
4. **执行模式先问目标"你是哪套环境"，对不上就一项都不跑**（退出码 2）：接线工具的 `precheck` 按名字查到网关；
   签发者的发现文档报的就是它自己；控制台把登录交给这个签发者、用的是它自己的客户端和回调地址；内置管理员（密码取自那个带
   环境后缀的参数）登录后，控制台自己的网关就是按名字查到的那一个。这一步只读。

## 总验收：`lpcoa-round`

`lpcoa-round` 按固定的顺序跑三部分，汇成一份总的 `summary.json`：预检的 post 检查（`integration/deploy/lpcoa-preflight`，
每个有 post 的步骤一行，71 到 81；预检的步骤代号 `p`、`1`、`4b`、`5e` 这些是哪一步，见部署手册附录 A 的“预检步骤代号”）→ COA 的 12 项（`coa/e2e-cn/run.py --round`，另起进程，1 到 12）→ 这里的二十三项（21 到 43）；
给了 `--snapshot-before` 时最后再拍一张账户快照与它比对（90）。环境的名字全部取自部署的变量文件，命令行上只有文件路径；
默认演练。命令和要准备的见下面的“运行总验收”。

与 COA 那一轮的三条约定是代码里的规则：

| 约定 | 怎么落实 |
|---|---|
| 第一个管理员首次登录只做一次 | `--first-admin-login` 只交给先登录的那一部分（有 COA 就是 COA）。后一部分不带它，它的 22 项反过来核对"临时密码已经登不上、选定的口令能登" |
| 两边用同一个口令、同一种取法 | `E2E_ADMIN_USER`、`E2E_ADMIN_PASSWORD` 只从环境变量取，原样传给两部分；登录名不等于变量文件的 `SCL_IDP_ADMIN_USERNAME` 就拒绝；口令不上命令行、不进汇总 |
| 内置管理员登出会结束它的所有会话 | 21 项排在这一轮的最后，COA 的一轮在它之前已经跑完 |

拒绝在任何一部分开始之前：变量文件过预检的规则（拒绝名单、互相一致、总验收要用的都已填，即 `validate --step 6`）和这个驱动的规则；这个检出里 COA 的驱动
不认识要传给它的参数时也拒绝，并说出是哪几个。任何一部分自己拒绝运行（退出码 2），总验收停在那里，后面的部分记为没跑；
一部分有检查没过不影响后面的部分。总的 `summary.json` 的键与各部分的相同，多一个 `parts`（每部分过没过、它自己的汇总在哪），每一行多一个 `part`。

### 运行总验收

总验收会改动环境，结束时清理自己建的东西。它不是日常部署的一步（那一步的验收见部署手册 `docs/deployment-guide/install.md` 的“验收”），是发版时拿来证明一套环境符合交付标准的。

#### 要准备的

| # | 要有什么 | 在哪 |
|---|---|---|
| 1 | 一份变量文件，用 `integration/deploy/lpcoa-deploy inputs export` 从参数库导出，放在仓库之外。验收用的几项要先填进去（`inputs set`）：`LPCOA_MODEL_PROVIDER_NAME`、`LPCOA_MODEL_BASE_URL`、`LPCOA_MODEL_NAME`（要支持工具调用）、`LPCOA_CLASS_SIZE`、`LPCOA_CONSOLE_WORKSPACE_ID`、`LPCOA_CONSOLE_ADMIN_USER` | `$PF validate --env-file "$ENVF" --step 6` 会说还缺哪个 |
| 2 | 入口 CA 的证书 | `$WORK/entry-ca.pem` |
| 3 | 第一个管理员的登录名和密码 | 环境变量 `E2E_ADMIN_USER`、`E2E_ADMIN_PASSWORD`，不落盘 |
| 4 | 夹具和题目文件 | `$WORK/granted-fixture.json`、`$WORK/agent-questions.json`，样例在 `integration/examples/` |
| 5 | COA 12 项要的四样：测试数据的清单、部署之后在构建主机上做的一次 `cdk diff --no-change-set` 的输出、装了验收依赖的 Python、一份为测试装好依赖的检出 | 做法见 `coa/e2e-cn/RUNBOOK.md` 第 1、2、6 节 |
| 6 | 模型提供方已登记 | 控制台“配置中心”的“模型” |
| 7 | （可选）环境变量 `LAUNCHPAD_E2E_FROZEN_HOSTS`：绝不能被验收碰到的其他环境的地址（逗号或空白分隔）。设了之后，验收拒绝对其中任何一个地址运行。AWS 账户里有别的环境时设上 | 操作机 |
| 8 | 一个没人调用 COA 的时段，并提前告知用户 | — |

**知情**：验收会改动环境，结束时清理自己建的东西。

- 它会开若干合成账户（名字以 `lpcoa-acc-<运行号>` 开头），其中“一堂课”那一项开 `LPCOA_CLASS_SIZE` 个；会把其中一个故意输错密码到被锁；申请页开着时还会提交两条申请。
- 它会建四次 Agent（每次 5 到 15 分钟）。
- **整轮的最后一项会登出内置应急管理员。** 内置应急管理员在所有设备上的会话都失效，包括别人浏览器里正开着的。
- 运行号是一轮验收的标识。不给的话工具按日期和时间自己起一个并打印出来，要自己定就加 `--run-id <运行号>`。不要超过 18 个字符，不要包含 `admin`、`launchpad` 这类保留字样。

#### 运行

```bash
REPO=<检出的根>; WORK=<工作目录，仓库之外>; ENVF=<导出的变量文件>; PROFILE=<配置名>
PF="$REPO/integration/deploy/lpcoa-preflight"
set -a; . "$ENVF"; set +a                                # 载入变量：下面用到 $SCL_IDP_ADMIN_USERNAME 等
LR="$REPO/integration/acceptance/lpcoa-round"
$PF validate --env-file "$ENVF" --step 6                 # 不连云：验收要用的变量都已填
export E2E_ADMIN_USER="$SCL_IDP_ADMIN_USERNAME"          # 必须等于变量文件里的第一个管理员
read -rs E2E_ADMIN_PASSWORD && export E2E_ADMIN_PASSWORD # 第一个管理员的密码；不回显、不落盘
R=(--env-file "$ENVF" --ca-file "$WORK/entry-ca.pem" --evidence-dir "$WORK/acceptance"
   --wiring-fixture "$WORK/granted-fixture.json" --agent-questions "$WORK/agent-questions.json"
   --coa-python "<装了 COA 验收依赖的 python>" --coa-fixtures "$WORK/coa-fixtures.json"
   --coa-diff-log "$WORK/cdk-diff-after.log" --coa-regression-repo "<为测试装好依赖的检出>/coa")
#  拍过部署前快照的，再加：--snapshot-before "$WORK/snapshot-0-before.json"

"$LR" "${R[@]}"                                          # 演练：打印三部分的计划，什么都不调
"$LR" "${R[@]}" --execute --profile "$PROFILE"           # 真正运行
"$LR" "${R[@]}" --run-id <运行号> --summary              # 只按盘上的结果重新汇总
```

- 第一个管理员**从没登录过**时，第一次运行加 `--first-admin-login`。验收自己读临时密码登录，并把密码设成 `E2E_ADMIN_PASSWORD` 的值（至少 12 位）。这个参数整套环境只带一次。
- 退出码：`0` 全部通过；`1` 有没通过或没跑的；`2` 拒绝运行；`3` 运行出错。
- 结果在 `$WORK/acceptance/<运行号>/`：`summary.json`，以及三部分各自的目录。密码、Cookie、令牌不进任何输出。
- “一条命令跑三部分”的这个总入口只在模拟环境上运行过。在真实环境上，三部分是用各自的命令分别运行并通过的（下一小节），判定标准相同。第一次验收建议按下一小节分开跑，更容易定位问题。

#### 分三部分运行（真实环境上用过的做法）

```bash
# 变量同上一段；E2E_ADMIN_USER 和 E2E_ADMIN_PASSWORD 已设
# 第一部分：预检的 post 检查（只读），每条退出码 0。代号是预检自己的步骤名，见部署手册附录 A 的“预检步骤代号”
for s in p 1 2 3 4a 4b 5b 5c 5d 5e; do $PF post "$s" --env-file "$ENVF" --execute --profile "$PROFILE" > "$WORK/acceptance-post-$s.json" || echo "post $s 没有通过"; done

# 第二部分：COA 的 12 项。在装了验收依赖的那份检出的 coa/e2e-cn/ 目录里运行
cd <为测试装好依赖的检出>/coa/e2e-cn
D=(--prefix "$SCL_PREFIX" --env "$LPCOA_COA_ENV" --region "$LPCOA_REGION" --profile "$PROFILE"
   --base-url "$LPCOA_ENTRY_ORIGIN" --ca-file "$WORK/entry-ca.pem"
   --console-url "$SCL_LAUNCHPAD_ORIGIN" --console-user "$LPCOA_CONSOLE_ADMIN_USER" --console-workspace "$LPCOA_CONSOLE_WORKSPACE_ID"
   --console-password-parameter "$LPCOA_CONSOLE_PASSWORD_PARAMETER" --launchpad-env "$LPCOA_LAUNCHPAD_ENV"
   --evidence-dir "$WORK/acceptance" --fixtures "$WORK/coa-fixtures.json"
   --diff-log "$WORK/cdk-diff-after.log" --expect-stacks 16 --regression-repo "<为测试装好依赖的检出>/coa")
"<装了 COA 验收依赖的 python>" run.py "${D[@]}" --round                 # 演练
"<装了 COA 验收依赖的 python>" run.py "${D[@]}" --round --execute       # 实测一轮约 35 分钟

# 第三部分：控制台与整合层的 23 项。参数文件的写法见“只跑一部分”
"$REPO/integration/acceptance/lpcoa-acceptance" "@$WORK/acceptance.args" --round                                  # 演练
"$REPO/integration/acceptance/lpcoa-acceptance" "@$WORK/acceptance.args" --round --execute --profile "$PROFILE"
```

- 每一部分各自产出一份 `summary.json`，格式相同。COA 那一部分的全部参数、每一项判什么、测试数据怎么建，见 `coa/e2e-cn/RUNBOOK.md`。
- 第一个管理员从没登录过时，`--first-admin-login` 只加在**先运行**的那一部分上。
- 控制台那一部分的最后一项会登出内置应急管理员，所以它排在最后运行。

#### 只跑一部分

只验控制台和整合层、不跑 COA 的 12 项时，在上面的命令后加 `--parts preflight,launchpad`。这时 COA 的 12 项在汇总里是“没跑”，不要当成通过。

只重跑某几项，用那一部分自己的命令。控制台一侧的参数写在检出之外的一个文件里（每行一个参数，格式见 `integration/examples/acceptance.args.example`，复制到 `$WORK/acceptance.args` 再填）。文件里空行和以 `#` 开头的行是说明，不算参数：样例带着的说明不用删，暂时没有值可填的参数，把它的两行在行首加 `#`。

```bash
"$REPO/integration/acceptance/lpcoa-acceptance" "@$WORK/acceptance.args" --items 25,26 --expect 25,26 --execute --profile "$PROFILE"   # 例：登记模型并建一个 Agent
"$REPO/integration/acceptance/lpcoa-acceptance" "@$WORK/acceptance.args" --run-id <运行号> --teardown --execute --profile "$PROFILE"    # 删掉那一轮自己建的东西
```

刚装完的环境接好了线，但还没有数据域：`--namespace-id` 和 `--unpinned-namespace-id` 没有值可填。照样例里写的把这四行在行首加 `#`，上面第一条命令原样就能跑，不用另加开关——点名数据域的只有 27、28、29、30、38 五项，选了其中的才要求 `--namespace-id`；建好数据域、开放给 Agent 之后填回来再跑这五项。

接线还没做、只想先验控制台时，加 `--without-coa-wiring "<原因>"`；数据页面还没接通时加 `--without-data-pages "<原因>"`。被跳过的项记为 `not-run`，不是通过。

#### 什么算通过

- `summary.json` 里 `ok` 为真，`not_run` 为空。
- **验收没通过时先看是哪一项、没过的是哪一条检查**，再判断是环境问题还是产品问题。

## 用法

参数写进检出之外的一个文件，每行一个参数（形状见 `integration/examples/acceptance.args.example`；空行和以 `#` 开头的行不算参数）：

```bash
REPO=<检出的根>
WORK=/仓库之外/lpcoa-v3                         # 部署时的工作目录
LA="$REPO/integration/acceptance/lpcoa-acceptance"
A="@$WORK/acceptance.args"
C="--profile <配置名>"
export E2E_ADMIN_USER=<身份源第一个管理员的登录名>     # 与 COA 的验收同名；只从环境变量取
export E2E_ADMIN_PASSWORD=<它的密码；首次登录时是它将要选定的密码，至少 12 位>

$LA $A --round                                   # 演练：打印计划
$LA $A --round --execute $C                      # 二十三项按序；全部通过后删掉这一轮自己建的
$LA $A --round --execute $C --first-admin-login  # 第一个管理员从没登录过的那一次（与 COA 的一轮只有先跑的那边带）
$LA $A --run-id <运行号> --items 24 --execute $C   # 在同一轮里把一项重跑
$LA $A --run-id <运行号> --teardown --execute $C   # 删掉那一轮自己建的账号、访问凭证、Agent
$LA $A --run-id <运行号> --summary                 # 只按盘上的结果重新生成 summary.json，不连任何东西
$LA $A --items 21,23,24 --expect 21,23,24 --execute $C   # 只想跑一部分：--expect 说明汇总和退出码针对哪些项
$LA $A --round --execute $C --without-coa-wiring "<为什么还没有>" --without-data-pages "<为什么还没有>"   # 分阶段，见下
```

- `--teardown-after pass|always|never`：`--round` 之后什么时候清理，默认全部通过才清理（没过时留着现场）。
- 单独 `--teardown`：删的是这一轮记下的全部（各项开的账号、申请的账号、访问凭证、Agent）。它不重判，汇总仍然针对这一轮上一次说的那些项；要换就带 `--expect`。
- 第二种 Harness：再跑一次 `--items 26 --expect 26 --agent-harness-template deepseek`（另起一个运行号）。
- 内置管理员登出一次，它的所有会话都失效：跑 21 项时，正用内置管理员在浏览器里操作的人会被登出。

### 分阶段：控制台建好了，接线和数据页面还没接通

部署命令（`lpcoa-deploy up`）停在半路时可能是这个状态：控制台已经建好能用（`launchpad-apply` 一步通过了），COA 的专用 runtime 和网关目标（`coa-phase-2` 做完到 `gateway-target` 的这几步）还没有，数据页面也可能还没接通（入口还不认得主机的地址）。这时先验控制台，用两个参数说明"还没有"，各带一句理由（上面命令里的最后一条）：

| 参数 | 可以不给的标识 | 整项不执行（not-run） | 只有一部分不执行（其余检查照常跑，整项 not-run） |
|---|---|---|---|
| `--without-coa-wiring` | `--runtime-arn`、`--principal`；这几项自己的夹具和题目文件 | 27、29、30、42、43（42：服务身份的客户端建出来是停用的，接线时启用之后才发得出令牌） | 39（专用 runtime 日志组的保留期）、41（Agent 不挂工具，问数据的那一轮和那场对话的检查不做；记忆、追踪、对话的私密照常验） |
| `--without-data-pages` | — | 28、38 | 23、24、32、33、34 里的数据请求 |
| `--without-end-user-identity` | 第一个管理员的口令（只为这一半要的时候） | — | 27 的后一半（"这一次是替谁做的"） |
| `--keep-builtin-admin-sessions` | — | — | 21 的登出三条（内置管理员登出一次，它在别处的会话也都失效；别人正在用它的时候给这个参数） |
| `--test-administrator` | — | 22（它验的是第一个管理员自己的临时密码和首次登录，别的账号替不了） | — |
| `--without-exclusive-items` | — | 29、30（它们让所有经网关调 COA 的调用短暂被拒或限流） | — |

后三个是给**环境正有人在用**的时候的（各带一句理由）。`--test-administrator`：第一个管理员有人在用，这一轮不以它登录——先用管理函数开一个测试管理员
（`add-user`，放进 COA 的管理员组，不进控制台管理员的组；让它登录一次选定密码，内置管理员在控制台里批准它），`E2E_ADMIN_USER`、`E2E_ADMIN_PASSWORD` 给它的，
`--first-admin-email` 给它在控制台里登记的邮箱（必须给：不给时工具拒绝，因为它会按第一个管理员的地址去认人）；它在控制台里是成员，内置管理员批准它之后还要在“用户”页给它“部署”这项权限（经控制台调工具要它）；27 的后一半和 28 项以它登录，第一个管理员的口令和临时密码一次也不读。不能与 `--first-admin-login` 同时给。
`lpcoa-round` 认同样的三个参数（测试管理员的邮箱用 `--test-administrator-email` 给），COA 那一部分也以这个账号登录；用完先在统一登录把它移出组、删掉（管理函数的 `remove-from-group`、`delete-user`），再在控制台“用户”页删它那一行。顺序反过来时控制台的删除回 409 `users.identity_kept`：管理函数开的账户，控制台不替它在统一登录里删。它建过数据域、还是某个数据域唯一的所有者时，管理函数拒绝删它（`this person is the only owner of …`）：先在数据服务里把那些数据域交给别的所有者或删掉，再删它。

- 没有一项因此记成通过：不执行的是 not-run，理由进 `summary.json`；一轮的退出码是 1。不依赖它们的检查照常执行，红了这一项就是 fail。
- `--namespace-id` 不跟着这两个参数走：点名数据域的五项（27、28、29、30、38）里有要执行的才要求它，没有数据域的环境不给它，别的项照常跑。
- 没有接线时第一步不跑接线工具的 `precheck`，只按名字查到网关（只读）、过拒绝名单，仍然要求它就是这个控制台自己的网关。
- 接通之后去掉这两个参数重跑；判定没有两套。

## 输出

`<结果目录>/<运行号>/`：每项一个 `itemNN/result.json`（每次尝试另有 `attempt-NN/`），`summary.json`，`steps.json`（驱动自己做的步骤），
`state.json`（这一轮建的东西的名字，不含密码），`identify/` 和 27、29、30 项目录里有接线工具那一步的完整结果。
格式与 COA 的相同：每项 `pass` / `fail` / `not-run`，任何一部分没做就是 `not-run`；`summary.json` 的 `ok` 只有期望的项全部 `pass` 才为真，
`not_run`、`items[]`（每项的 `status`、`reason`、`seconds`、`evidence`、`attempts`）、`deployment`、`steps`、`left_behind`。
`integration/tests/test_acceptance_summary.py` 拿两边各写一份逐键比对。

| 退出码 | 含义 |
|---|---|
| 0 | 期望的项全部通过 |
| 1 | 有没通过或没跑的 |
| 2 | 拒绝运行：参数、拒绝名单、目标不是说的那套环境 |
| 3 | 运行出错 |

密码、会话 Cookie、授权码、令牌、密钥不进任何输出；结果里出现的 12 位数字和 JWT 会被遮掉。

## 凭证和权限

- 控制台内置管理员的密码：只从 `--console-password-parameter` 那个 SSM 参数读（`ssm:GetParameter`，带解密）。
- 身份源第一个管理员：登录名和密码只从环境变量 `E2E_ADMIN_USER`、`E2E_ADMIN_PASSWORD` 取（22、27、28 项）；
  它的临时密码从 `<前缀>-<环境>-idp/initial-admin-password` 读（22 项）。27 项的后一半也用它登录控制台。
- 这一轮的成员：管理函数 `<前缀>-<环境>-idp-init` 的 `add-user`、`disable-user`、`get-user`、`delete-user`（`lambda:InvokeFunction`），
  临时密码从它存的 `<前缀>-<环境>-idp/users/…` 读（`secretsmanager:GetSecretValue`）；存到别的前缀下就拒绝，不去读。
- 35 项在申请页开着时：这一轮自己申请的两个账号按登录名读回和删除，也是管理函数的 `get-user`、`delete-user`；另调一次“申请”那个函数
  `<前缀>-<环境>-idp-applications` 的 `check-applications`（`lambda:InvokeFunction`）。批准和拒绝走控制台的接口，用内置管理员的会话。
- 27、29、30 项和第一步的 `precheck`：接线工具要的权限，见 `integration/README.md`。27 项的后一半另要 `logs:FilterLogEvents`（专用 runtime 的日志组）和第一个管理员的登录名、密码（同 22、28 项）。

### 驱动发的 AWS 调用，和最小权限的部署身份

驱动自己发的调用只有下面这些；27、29、30 项和第一步的 `precheck` 另由接线工具发，清单在 `integration/README.md` 的“需要的权限”。

| 动作 | 作用在什么上 | 哪些项 |
|---|---|---|
| `ssm:GetParameter`（带解密） | `--console-password-parameter` 那个参数 | 每一次执行：内置管理员登录 |
| `ssm:DescribeParameters` | 提供方的密钥参数（只看版本号，不读值） | 25 |
| `lambda:InvokeFunction` | `<前缀>-<环境>-idp-init`；35 项另有 `<前缀>-<环境>-idp-applications` | 开合成账号的项：23、24、32 到 38、41，27 的后一半；清理 |
| `secretsmanager:GetSecretValue` | `<前缀>-<环境>-idp/users/…`（这一轮自己开的账号的临时密码）；`<前缀>-<环境>-idp/initial-admin-password`（22 项带 `--first-admin-login` 时）；`<前缀>-<环境>-idp/service/<服务身份名>`（42） | 同上一行，加 22、42 |
| `bedrock-agentcore:ListGateways`、`bedrock-agentcore:GetGateway` | 按名字找这套环境的网关 | 没有接线时的第一步；27 的后一半 |
| `logs:FilterLogEvents` | 专用 runtime 的日志组 | 27 的后一半 |
| `cloudformation:DescribeStacks`、`cloudformation:ListStacks`、`cloudformation:ListStackResources` | 31 项不带栈名列出全部的栈再按 `<前缀>-<环境>-` 挑，所以要 `ListStacks`；39、40 项按名字读 | 31、39、40 |
| `cloudformation:GetTemplate` | 这套环境带数据的栈 | 39 |
| `dynamodb:DescribeContinuousBackups` | 这套 COA 部署的每张表 | 31 |
| `rds:DescribeDBInstances`、`rds:DescribeDBClusters` | 身份源的数据库、图数据库 | 31 |
| `ec2:DescribeInstances`、`ec2:DescribeInstanceAttribute`、`ec2:DescribeAddresses`、`ec2:DescribeSecurityGroups` | 控制台主机、两个固定地址 | 39、40 |
| `logs:DescribeLogGroups` | 专用 runtime 的日志组（保留期） | 39 |
| `iam:GetInstanceProfile`、`iam:ListAttachedRolePolicies` | 控制台主机的角色 | 40 |

**用部署手册里的最小权限身份跑验收**：`integration/deploy/iam/` 的 `lpcoa-deploy-1.json`、`lpcoa-deploy-2.json` 只算了安装和升级。验收比它们多两个动作，在单独的一份 `lpcoa-acceptance-1.json` 里：验收之前加挂，验完摘掉（和卸载那一份的用法一样）。

| 动作 | 哪些项撞上 | 为什么不在部署的那两份里 |
|---|---|---|
| `secretsmanager:GetSecretValue`（`<前缀>-<环境>-idp/*`） | 开合成账号的每一项，22、42 | 部署身份有意不读任何密钥的值，验收要读自己开的测试账号的临时密码 |
| `dynamodb:DescribeContinuousBackups`（`<前缀>-<环境>-*` 的表） | 31 | 部署不看备份 |

上表其余的动作部署的那两份都放行，包括 31 项要的 `cloudformation:ListStacks` 和 27、29、30 项要的 `bedrock-agentcore:InvokeGateway`。这一份是从验收工具的代码算出来的，还没有挂着它真跑过一轮。
只读的三项里，39、40 项用只挂着部署那两份的身份在真实环境上通过过；31 项要这一份里的 `dynamodb:DescribeContinuousBackups`。

## 测试

```bash
python3 -m pytest integration/tests -q          # 不访问 AWS，不需要凭证，不需要浏览器
```

- `acceptance_fakes.py`：假的控制台（登录、用户、`/v1` 访问凭证的配对和确认、模型、Agent、试调工具，以及数据页面那一半：主机的 nginx 加后端，会话决定放不放）、假的入口（Keycloak 的登录页和登出页、
  COA 的接口）、假的 AWS（参数、密钥、管理函数、日志组、表和数据库的备份设置）；网关和 COA 专用服务那一半就是接线工具的假环境，
  "替谁做的"和审计行里多出来的字段加在它上面。
- `test_acceptance_flow.py`：整轮、每项单独跑、同一轮里重跑、清理、汇总、等定时核对的那条路。
- `test_acceptance_items.py`：假环境里关掉一个开关（一种产品缺陷），对应的项必须红在说得清的那条检查上（192 种）；临时改过的账号（到期、升管理员、撤工作区）不论检查过没过都改回去。
- `test_acceptance_cli.py`：没有默认值、演练什么都不调、29 种被拒的标识、目标不是说的那套环境时 9 种拒绝。
- `test_acceptance_contract.py`：一轮里发给控制台的每个请求都在后端的路由表里（数据请求对的是主机 nginx 的转发前缀）；驱动认的字面在两边源码里还在；驱动不用身份源保留的客户端名（`RESERVED_CLIENT_IDS`）；内置管理员的名字只写一处。
- `test_acceptance_identity.py`：27 项的后一半：审计行被包了几层也认得出、晚到的等得到、别人的行和窗口之前的行不算、证据里没有令牌；两边约定的字面在两边源码里还在。
- 本机真环境：`launchpad/tests/e2e/oidc-local/acceptance.py`（真 Keycloak、真后端、产品的 nginx 配置；21 到 24、28、32 到 37 项；它自己的 `end-user-identity` 开关另跑 27 项的后一半：COA 的专用服务是真的代码，起在本机，网关是替身）。

## 运行之前要人准备的

前提是部署命令已经做完（接线是它的最后一段）。用总验收（`lpcoa-round`）时这些都从变量文件取，要准备的见上面的“运行总验收”；下面是单独用 `lpcoa-acceptance` 时的清单。

| # | 要有什么 | 哪一项要 | 说明 |
|---|---|---|---|
| 1 | 检出之外的参数文件 `$WORK/acceptance.args` | 全部 | 值从变量文件抄：`LPCOA_REGION`、`LPCOA_LAUNCHPAD_ENV`、`LPCOA_GATEWAY_NAME`、`LPCOA_TARGET_NAME`、`LPCOA_SERVICE_RUNTIME_ARN`、`SCL_PREFIX`、`LPCOA_COA_ENV`、`LPCOA_IDENTITY_NAME`、`LPCOA_SERVICE_PRINCIPAL`、`LPCOA_NAMESPACE_ID`、`LPCOA_UNPINNED_NAMESPACE_ID`、`SCL_LAUNCHPAD_ORIGIN`（控制台地址）、`LPCOA_ENTRY_ORIGIN` 加 `/idp/realms/platform`（签发者；realm 是定死的）、`LPCOA_CONSOLE_WORKSPACE_ID`、`LPCOA_CONSOLE_ADMIN_USER`、`LPCOA_CONSOLE_PASSWORD_PARAMETER`、`LPCOA_CALLS_PER_MINUTE`、`LPCOA_CALLS_PER_DAY` |
| 2 | 入口 CA 的证书 `$WORK/entry-ca.pem` | 全部 | 部署命令写在工作目录里的那一份（它登记工具目录时用的也是它）；两个地址的证书都由它签发 |
| 3 | 能读参数和密钥、能调管理函数、能调网关、能读专用 runtime 的日志的 AWS 配置 | 全部 | 权限清单见“凭证和权限”一节 |
| 4 | 环境变量 `E2E_ADMIN_USER`、`E2E_ADMIN_PASSWORD` | 22、27、28 | 第一个管理员的登录名是部署时的 `SCL_IDP_ADMIN_USERNAME`（默认是 `admin`）。它从没登录过时，这一轮或 COA 的那一轮带 `--first-admin-login`，只带一次；之后两边用同一个密码 |
| 5 | 接线工具的夹具 `$WORK/granted-fixture.json` | 27 | 这套环境的数据集上六个工具的参数和期望，和接线工具 `smoke-granted` 用的是同一份（样例是 `integration/examples/granted-fixture.example.json`）。后一半用其中 `list_metrics` 的参数和期望 |
| 5a | 第一个管理员在 COA 的 `Admin` 组里（部署出来就是） | 27 的后一半 | 这一半核对"审计行记的是这个用户"和"没有授权的成员被拒"。接线时目标名不是 `coa` 的，主机的环境文件要有 `LAUNCHPAD_COA_GATEWAY_TARGET` |
| 6 | 模型网关的地址、提供方的名字、模型在网关上的名字 | 25、26 | 变量文件里是 `LPCOA_MODEL_BASE_URL`、`LPCOA_MODEL_PROVIDER_NAME`、`LPCOA_MODEL_NAME`。已经在控制台登记过时（部署手册安装一篇的第 7 步“登录控制台，登记模型网关”），25 项只核对；没登记过时，先把密钥放进 SSM 参数 `launchpad-<提供方名>-<环境名>-api-key`（SecureString），驱动不经手密钥，存的命令是部署手册安装一篇第 5 步“存两样密钥”里的第四条。部署时指定了已有的参数（变量 `LPCOA_MODEL_KEY_PARAMETER`）的环境不用存：总验收把这个名字交给驱动（`--model-key-parameter`），25 项登记提供方时指向它，已经登记过的提供方读的不是它就判不过 |
| 7 | 一个没人调 COA 的时段，并提前告知 | 29、30 | 这两项会让所有经网关调 COA 的调用短暂被拒或限流 |
| 8 | 知情：21 项会登出所有内置管理员的会话 | 21 | 挑没有人正用内置管理员操作的时候 |
| 9 | 机器上记下冻结环境的地址：`LAUNCHPAD_E2E_FROZEN_HOSTS` | 全部 | 别的环境的地址不在仓库里；记了，驱动就拒绝指向它们的地址 |
| 10 | 主机是按带入口地址的配置部署的 | 28 | 主机栈的配置（部署命令写在工作目录里的 `deploy-cn.json`）里有 `CoaEntryOrigin`（`deploy_cn.py` 要求它，预检核对它等于 `LPCOA_ENTRY_ORIGIN`）：主机据此生成 `/runtime-config.json`，并把 `/api/coa/data/` 等在问过后端之后转给入口。**COA 要先知道主机的地址（`SCL_LAUNCHPAD_HOST_ADDRESS`）**：入口只认从主机地址来的控制台令牌，没告诉它之前数据请求全部 401，23、24、28、32、33、34、38 项都会红在"数据请求有回答"上。身份源要有范围 `coa-console`（初始化函数在阶段一建） |
| 11 | 构建产能和时间 | 26 | 建一个 Agent 要一次构建，5 到 15 分钟 |
| 11a | 申请页开着时：运行号不超过 18 个字符，不含 `admin`、`root`、`support`、`security`、`sysop`、`helpdesk`、`official`、`launchpad` | 35 | 申请人的登录名是 `lpcoa-acc-<运行号>-ap1`，要过入口和身份源对登录名的规则（3 到 32 位）；不合规时这一项停在 `applicants.login_names_fit_the_providers_rule`，什么都不提交。入口对申请表单按来源地址限次（每小时 10 次），这一项每跑一次用 2 次：一小时里从同一个地址重跑超过 5 次会被入口挡住（429） |
| 12 | 一个人、一个真实浏览器 | 不在驱动里 | 导入 CA 后走一遍登录进两个产品、看数据页面渲染、证书不告警 |

## 限制

1. 换一套环境第一次跑，先看 `identify` 那一步。
2. **登录页是直接提交表单走的，不是浏览器。** 驱动按 `username`、`password` 两个字段名填 Keycloak 的登录表单，认得登录、
   被要求换密码、被拒、停用后被拒这几种页面。realm 加了别的必需动作（比如更新资料），驱动会停下来报"没有认识的表单"，不会乱填。
3. **32 项里"在身份源那一侧登出"走的是身份源自己的登出页**（浏览器手里没有 ID 令牌，所以身份源先出一张确认页）。
   对 Keycloak 26 验证过；换版本后这张页的表单变了，驱动会停在 `provider_sign_out.accepted`。
4. **24 项等的是这条链路**：身份源停用 → 登出通知到达控制台 → 后端调身份源的只读函数（`<前缀>-<环境>-idp-directory`）→
   账号停用、访问凭证随之失效。驱动开户、停用、读回用的是管理函数（`<前缀>-<环境>-idp-init`）。
   登出通知没到时最迟 15 分钟（`--disable-wait-seconds` 默认 960）。
5. **26 项的 Agent 规格**只给了模型、模板、提示词和"不带记忆"，其余用后端的默认值。
6. **Python 3.13 默认按严格模式校验证书链**（要密钥标识等扩展）。入口的证书带着这些扩展。
7. 接线工具的限制（`integration/README.md` 的"限制"一节）对 27、29、30 项和 `identify` 同样成立。
8. **27 项后一半读的审计行**：驱动认"一行 JSON、前面有别的字符、或者包在另一层 JSON 的字符串字段里"三种写法，平台换了包装
   容器日志的方式就认不出；认不出来时它把时间窗里这个工具的每一行原样留在证据里（`audit-lines.json`）。行最多等 120 秒
   （`--audit-wait-seconds`）。第一个管理员的邮箱在管理函数的 `get-user` 里查不到时，审计行里的 `sub` 只看有没有，不比对。
9. **31 项不读 Launchpad 主机的台账**：台账没有备份（这是测试、开发环境的参考实现，出问题用代码重新部署），
   所以 31 项只回答 COA 的数据能不能恢复到最近的时间点；控制台的用户、Agent 记录这些丢了回不来。
10. **内置管理员能作废任何人的访问凭证**这一条不在驱动里（列表默认只给本人），由后端的权限矩阵测试覆盖。

## 32 到 43 项：哪些只有部署出来的环境才验得了

| 项 | 本机的真环境（`oidc-local`）跑不跑 | 只有部署出来的环境才验得了的 |
|---|---|---|
| 32、33、34、35、37，27 的后一半 | 跑（27 接的是 COA 自己的专用服务，起在本机；网关是替身；35 在申请页开着和关着两种状态下各跑） | 身份源到控制台的登出通知要过真的网络；35 的锁定次数是 realm 的设置（30）；35 提交申请要过入口对申请表单的筛查和限次（本机的入口是 nginx，没有这一层），主机角色调“申请”那个函数的权限 |
| 36 | 跑 | 本机的入口是 nginx，没有限流：真正要验的"一堂课的人从同一个出口地址登录不被入口挡住"只有真入口才有。从哪台机器跑，验的就是哪个出口地址 |
| 38 | 不跑：本机的 COA 入口替身不分授权，谁来都给同一份数据 | 整项。没有任何授权的人对数据域列表、角色列表、系统健康都是 403，读自己的授权是 200 且为空 |
| 39、40 | 不跑（只读 AWS） | 整项。读回用到的调用：`cloudformation:DescribeStacks`、`ListStackResources`、`GetTemplate`（只读身份源栈的模板，看删除策略），`ec2:DescribeInstances`、`DescribeInstanceAttribute`、`DescribeAddresses`、`DescribeSecurityGroups`，`logs:DescribeLogGroups`，`iam:GetInstanceProfile`、`ListAttachedRolePolicies` |
| 41 | 不跑（要建 Agent） | 整项。记忆那一问的说法取自 `launchpad/backend/scripts/e2e_golden_path.py`；追踪按 `/api/traces/<对话>` 读，同 `e2e_traces.py` |
| 42 | 不跑 | 整项。令牌端点的地址取自服务身份的凭据，操作者的机器要够得着它 |
| 43 | 不跑 | 整项。Agent 规格里 COA 目标写成 `{"type": "gateway", "name": "<目标名>"}`，与 41 项相同（都取注册中心里可挂载的那条记录） |

**数据页面这一半怎么验。** 驱动不取 COA 的令牌：登录控制台之后，数据请求只带控制台的会话 Cookie 发到控制台地址，
用"读自己的授权"当探针（COA 对每个已登录的人都答 200 加一个列表；只认 200 不够，没有转发时单页应用的入口文档也是 200）。各种账号应得的结果分在各自的项里：

| 谁 | 应得的结果 | 在哪一项 |
|---|---|---|
| 已批准、已登录的成员 | 200 | 23、24、32、33、34 的前提，38 |
| 没有会话的访客（带不带自己编的令牌） | 401 `auth.required` | 28 |
| 待批准 | 401 | 23 |
| 在身份源被停用 | 等待时间内 401 | 24 |
| 在控制台登出、在身份源那一侧登出 | 立刻 401；等待时间内 401 | 32 |
| 到期（身份源那边的账号和会话照旧） | 立刻 401，重新登录也拿不到 | 33 |
| 内置管理员 | 403 `data_pages.no_identity` | 28 |
| 别的站点替用户发的请求、不带标记头的写请求 | 403 `data_pages.cross_site` | 28 |
| `/v1` 访问凭证、会话 Cookie 的值挪到别的位置 | 401 | 34 |

## 不在这个驱动里的

- COA 的 12 项和部署预检：它们各有自己的命令，由 `lpcoa-round` 按序调起并汇总。并行编排没有做，三部分是串行的。
- 全链路轨迹对账（成员经 Agent 问一题，Launchpad 的对话、追踪与 COA 的审计行、查询轨迹记录按调用方引用对得上）：没有做。
- 恢复演练（把身份源数据库、授权表按时间点恢复出来核对）：没有做，31 项只读回备份在不在、能不能恢复到最近的时间点。
- 身份源停掉时的应急登录演练（独占、人工）。
- COA 里带数据级限制的分析员：要 COA 一侧的一份带限制的授权和对应的题目，归 COA 的验收；这里没有做。27 项后一半里"按他的授权执行"因此只验到两头：有授权的人做成、没有授权的人被拒，中间"只看得到一部分表和指标"没有验。
- 跨环境里要"试着改一下别的环境的东西看会不会被拒"的那一半：对别的环境连尝试都不做，37 项只记录成员看得到什么。
- 知识库和长期记忆、策略引擎：只有 `launchpad/tests/e2e/cn` 的浏览器用例。
- 主机角色的内联策略、从外面的端口扫描；部署脚本该拒绝的事；换 Launchpad 主机（有脚本，要人做一次）。
- 浏览器里的渲染和证书告警：`launchpad/tests/e2e/cn` 的用例，和人工走查。
