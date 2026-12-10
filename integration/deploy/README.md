# integration/deploy/：部署变量、只读预检与快照

这里的东西配着部署手册（`docs/deployment-guide/`）用：

| 文件 | 是什么 |
|---|---|
| `up.example.env` | 从零部署的输入模板：十来项，其余的变量由 `lpcoa-deploy up` 推出或由部署的各步产生。`lpcoa-deploy init` 写出的就是它（有测试） |
| `env.example.env` | 变量文件模板。一套环境要填的每个值一项，都是占位符；每项注明由哪一步产生、被哪些步骤使用 |
| `lpcoa-preflight` | 只读的预检与快照工具：每一步"做之前要成立的条件"和"做之后的验证"，以及账户的部署前后快照比对 |
| `lpcoa-deploy` | 一条命令从零部署（`init`、`up`）、一条命令升级（`upgrade`），和存在参数库里的部署输入。它调用上面的预检和别处的部署脚本，自己不含部署逻辑。**说明在 `lpcoa-deploy.md`**，本文只讲预检 |
| `upgrades/` | 各版本特有的一次性升级步骤的清单，`lpcoa-deploy upgrade` 在四个关口核对（`upgrades/README.md`） |
| `tests/` | 离线单元测试，不访问 AWS |

## 四条规矩

1. **没有默认环境。** 每个连云的子命令都必须显式给 `--env-file`；环境变量里摆着同名的值不算数。
   一个步骤要用的变量没填（还是 `<…>` 占位符），这个步骤拒绝运行。
2. **内置拒绝名单，没有绕过的参数。** 变量文件的任何一项里出现冻结的名字，工具在创建任何客户端之前退出（退出码 2）。
   冻结的名字是默认部署用的那些：COA 前缀 `coa`（不论环境名）和它的一族 `coa-…`、`coa_…`、`/coa/…`；
   Launchpad 的空环境名、`default`，不带后缀的 `launchpad-base`、`launchpad-memory`、`launchpad-memory-domain`、
   `launchpad-cn-ec2`、`launchpad-cn-console-nlb`、`launchpad-gw`（以及它的网关 ID 形状）、`launchpad-gateway-role-<区域>`、
   `launchpad-cn-ops-<区域>`、`lp-memory-<区域>`。另外拒绝非 `cn-` 的区域和非 `aws-cn` 的 ARN。
   账号里别的要保护的环境写在操作者自己的名单里，同样拒绝；`validate` 会说读了哪一份（`platform/guard/README.md`）。
   **只有一项例外，写在代码里，不是开关**：`SCL_LLM_API_KEY_SECRET_ARN`（模型网关的密钥对象）不查冻结的名字。
   模型网关不属于任何一个环境，它的密钥对象可以几套环境共用一个，名字也就可能以另一套环境的名字开头。
   部署对这个对象只做一件事：给这套环境的角色读它的权限；不改它，不删它。这一项仍然要是 Secrets Manager 密钥的 ARN、
   分区和区域要对、对象要存在（只看元数据）。值确实指向共用的对象时，`validate` 的结果里有一条 `notes`，
   `post p`、`pre 3`、`post 6` 的 `manual` 里有同一条提醒：那一套环境退役时不要把它一起删掉。
   冻结的名字读自 `platform/guard`（仓库里的名单和操作者自己的那一份）；与 `integration/scripts/coa_wiring/guard.py`、
   `launchpad/scripts/env_guard.py` 对齐，有对照测试。
3. **只读，而且是一张封闭的清单。** 能发出的调用列在 `lpcoa_preflight/aws.py` 的 `READ_ONLY_OPERATIONS` 里，都以 Describe、List、Get 开头；
   清单之外的调用在发出之前被拒绝。不读任何密钥、参数、对象、日志的内容：密钥和参数只看元数据（`DescribeSecret`、`DescribeParameters`）。
4. **默认是演练。** 不加 `--execute`，工具只打印将要发出的只读调用，不创建客户端、不导入 boto3。加了才真正调用，
   并且要明说凭证：`--profile <配置名>` 或 `--ambient-credentials`。执行时先核对凭证所属的账号就是变量文件里那些 ARN 的账号。

输出里不落账号 ID：已知的账号逐字替换成 `<ACCOUNT_ID>`，任何单独成段的 12 位数字也替换。结果文件和快照拒绝写进 git 仓库。

## 用法

```bash
cp integration/deploy/env.example.env /仓库之外/v3.env      # 填它；不进提交
PF=integration/deploy/lpcoa-preflight ENVF=/仓库之外/v3.env

$PF validate --env-file "$ENVF"                       # 不连云：写法、拒绝名单、互相一致（含：发布标签是 v 加检出里的 VERSION）
$PF validate --env-file "$ENVF" --step 3 --phase pre  # 另外核对步骤 3 要用的变量都已填
$PF validate --env-file "$ENVF" --launchpad-config /仓库之外/deploy-cn.json   # 另外核对 deploy_cn.py 的配置与变量一致

$PF pre  3 --env-file "$ENVF"                                    # 演练：列出将要发出的只读调用
$PF pre  3 --env-file "$ENVF" --execute --profile <配置名>       # 步骤 3 做之前要成立的条件
$PF post 3 --env-file "$ENVF" --execute --profile <配置名>       # 步骤 3 做之后的验证

$PF snapshot --env-file "$ENVF" --output /仓库之外/before.json --execute --profile <配置名>
$PF snapshot --env-file "$ENVF" --output /仓库之外/after-4b.json --execute --profile <配置名>
$PF compare  --before /仓库之外/before.json --after /仓库之外/after-4b.json    # 不连云

$PF steps        # 步骤表      $PF variables    # 变量表      $PF template     # 重新生成模板
```

变量文件是 shell 能直接 `source` 的一个子集（`名字=值` 或 `名字='值'`，没有展开），所以手册里的命令可以引用 `$变量名`：

```bash
set -a; . <(grep -v "='<" "$ENVF"); set +a      # 只载入已填的项；还是占位符的不载入
```

**`pre` 与 `post` 对变量的要求不同**：某一步自己产生的值（比如步骤 1 的两个地址），`pre` 不要求；`post` 要求你已经把它填进文件，
因为 `post` 核对的正是"你填的值与账号里的一致"。

## 输出与退出码

每个子命令往标准输出写一份 JSON，标准错误里一行摘要。`pre`、`post` 的结果：

```json
{
 "tool": "lpcoa-preflight", "command": "post", "step": "3", "mode": "execute", "ok": false,
 "calls": ["cloudformation:DescribeStacks {}", "…"],
 "checks": [{"id": "coa.issuer_on_entry_address", "ok": false, "expected": "签发者地址在入口的来源之下", "actual": false}],
 "skipped": [], "unconfirmed": [], "manual": ["用入口的 CA 校验入口的健康检查", "…"], "delegated": "", "data": {}
}
```

- `checks` 的 `id` 是稳定的。`manual` 是脚本判断不了、要人确认的事项；`delegated` 说明这一步的检查在别的工具里（多数是 `coa-wiring`）。
- `unconfirmed` 是该查而没能读到的（每项有 `id` 和 `reason`）：不算过，也不算不过，不改退出码；摘要里每项另有一行“没能确认的：…”。
- 演练模式下 `ok` 是 `null`，`checks` 为空，`calls` 是计划。

| 退出码 | 含义 |
|---|---|
| 0 | 检查全部通过；演练模式：计划已列出；`compare`：原有的逐项相同 |
| 1 | 有检查没过；`compare` 有差异或快照不完整；`snapshot` 有读取失败的节 |
| 2 | 拒绝运行：参数不合法、变量没填、互相不一致、在拒绝名单里、输出路径在仓库里 |
| 3 | 运行出错：只读调用报错（权限、限流） |

## 快照比对的标准

`snapshot` 记下区域里全部的栈、网关及其目标、runtime、工作负载身份，以及账号级共享项（API Gateway 账号级日志角色、
`CDKToolkit` 的引导版本、凭据提供方、名字含 `-api-key` 的 SSM 参数的元数据、弹性 IP、Logs 资源策略、Lake Formation 管理员）。
每一项按名字归到"这套环境的"或"原有的"。CDK 生成的 Logs 资源策略名没有分隔符（栈名去掉连字符，接构造路径和哈希，例如 `<前缀><环境名>ontology…`），它按建它的栈归：名字以同一张快照里某个栈的名字连写开头，并且这样对得上的栈都属于这套环境，才算这套环境的；对不上任何栈，或者对得上的栈里有别的环境的，仍然列在"说不清归属"里
（不按"以 `<前缀><环境名>` 连写开头"判断：去掉分隔符之后，`coa3` 加 `v3` 与冻结的前缀 `coa` 加 `3v3` 连写出来是同一串）。
Launchpad 自己的评估 worker 也不带连字符：它的 runtime 叫 `launchpad_eval_worker_<环境名>_<6 位十六进制>`，平台以它命名的工作负载身份再加 `-<10 个字符>`。只有整串正好是这个形状、中间是这套环境的环境名，才算这套环境的；默认环境的 `launchpad_eval_worker_<6 位>` 和别的环境的都以同一串开头，所以不按开头认（升级主机会重新发布评估 worker，它的版本号加一：按开头认，它会被列成“原有的变了”）。
`compare` 通过的条件：

- 原有的每一项逐项相同，一项不少；
- 多出来的每一项都归得到这套环境名下；
- 两张快照都没有读取失败的节。

结果里另有 `new_environment_changed`、`new_environment_removed` 两项：归到这套环境名下的项里变了的、没了的。它们不影响
`compare` 通不通过；`lpcoa-deploy` 的两条命令在比对时读它们（规则见 `lpcoa-deploy.md` 的“快照比对的规则”）。

两处要知情：这套环境里用户建的 Agent，它的 runtime 名不带环境（`<名字>_<6 位随机>`），会列在"说不清归属"里，要人认；
默认部署的 COA（前缀 `coa`、环境 `dev`）的告警状态只作参考（`informational`），这套环境出故障时它们可能跟着变。

快照里没有账号 ID 和公网地址，但有账户里别的资源的名字，所以只能写在仓库之外。它逐项记、按名字分这套环境的和原有的，供部署的每个大步骤之后比对。

## 需要的权限（都是只读）

`sts:GetCallerIdentity`；`cloudformation:DescribeStacks`、`ListStackResources`；`ec2:DescribeAddresses`、`DescribeInstances`、`DescribeVpcs`、
`DescribeVolumes`、`DescribeInstanceAttribute`（只问终止保护这一项）；
`ecs:DescribeServices`；`servicequotas:GetServiceQuota`；`logs:DescribeResourcePolicies`、`DescribeLogGroups`、`DescribeDeliverySources`、`DescribeDeliveries`（日志投递的配置，不是日志）；
`ssm:DescribeParameters`、`DescribeInstanceInformation`；`secretsmanager:DescribeSecret`；`s3:GetBucketLocation`；`iam:GetRole`；
`dynamodb:DescribeTable`；`rds:DescribeDBInstances`、`rds:DescribeDBClusters`（图数据库集群经 Neptune 的接口读，权限名在 `rds:` 之下）；`cloudwatch:DescribeAlarms`；`apigateway:GET`（`/account`）；`lakeformation:GetDataLakeSettings`；
`bedrock-agentcore:ListAgentRuntimes`、`ListGateways`、`GetGateway`、`ListGatewayTargets`、`ListApiKeyCredentialProviders`、
`ListWorkloadIdentities`、`GetResourcePolicy`。

## 测试

```bash
python3 -m pytest integration/deploy/tests -q
```

975 个用例（其中 326 个是 `lpcoa-deploy` 的，见 `lpcoa-deploy.md`），不访问 AWS，不需要凭证。要 Python 3.11 以上和 pytest；有两个对照用例要导入 Launchpad 的部署脚本，本机没有 boto3 和 httpx 时它们跳过，其余不需要 boto3。

- 变量文件的写法（凡是 shell 会解释的都拒绝；shell 读到的值与工具读到的相同）、模板与变量清单逐字一致。
- 拒绝名单逐条；这套环境自己的名字不被误拒；互相不一致的各种情形。
- 不带 `--execute` 时每个步骤、每个阶段和快照都不创建客户端；入口脚本的演练不导入 boto3。
- 执行模式下每个步骤对着"环境已建好"的桩全部通过，输出里没有 12 位数字；账号现状变化时各项检查的结论。
- 快照比对：原有的任何一处变化都算失败；这套环境的新增是预期；读取失败不算"没有变化"。
- 对照测试（`test_preflight_contract.py`）：工具依赖的另一边的名字和规则，仓库里的代码还是那样。那边是 Python 的
  （`platform/addresses/`、`platform/buildhost/`、`coa/scripts/cn_deploy_config.py`、`launchpad/scripts/deploy_cn.py`、三处拒绝名单）
  就导入并调用它的规则，比行为：正则加不加捕获组、常量挪不挪地方都不会让这里变红。那边是 TypeScript、shell、模板的，
  只认名字本身，用宽松的模式找。
- 同一个文件里的 `OPEN_GAPS`：记着“另一边还没改完、改完之后这里要跟”的缺口，每条是一个在那边改完时会失败的用例。现在是空的。

## 删除保护的核对（`post 3`、`post 4a`、`post 5c`）

带数据的表、图数据库集群和身份源数据库的删除保护不在模板里：带保护的资源连首次创建失败的回滚也删不掉，栈会停在 `ROLLBACK_FAILED`。
它由部署之后的一步 `coa/scripts/cn_data_protection.py --enable` 打开。
预检只读回：`post 3` 看 `identity` 栈，`post 4a` 和 `post 5c` 看八个带数据的栈和 `mcp` 栈（带服务身份的那一次阶段二新建 `mcp` 栈的计数表：服务身份建在 4a 之前时是 4a，否则是 5c）；先读栈的资源清单（逻辑名、物理名、类型，不读模板），
再对其中每张表、集群、实例各读一次设置。结果是一项检查 `coa.data_deletion_protection`：有一个没开、账号里找不到、
或者该有的种类一个也没找到（`post 3` 要有数据库实例，`post 4a`、`post 5c` 三类都要有；`post 5c` 另外要求计数表在 `mcp` 栈的资源清单里），都不通过，`actual` 里写明是哪一个。
`SCL_DATA_RETENTION=ephemeral` 时不查，记在 `skipped` 里。查哪些栈、哪三类资源、怎么读，与那个脚本有对照测试。

## 终止保护的核对（`post 3`、`post 4a`、`post 5c`）

COA 八个带数据的栈（`identity`、`storage`、`authnz`、`namespace`、`sources`、`serve`、`metric-service`、`ontology`）的终止保护写在栈定义里
（`coa/infra/lib/utils/environment-policy.ts` 的 `DATA_STACKS`，有对照测试），CDK 每次部署都按定义设一遍，不用手工开。
预检只读回，检查项是 `coa.data_stacks_protected`：`post 3` 看 `identity` 一个栈，`post 4a` 和 `post 5c` 看八个。
`SCL_DATA_RETENTION=ephemeral` 时栈定义里写的是关，不查，记在 `skipped` 里。
`pre 3`、`pre 4a`、`pre 5c` 另有一项 `coa.failed_stacks_deletable`：这套环境的栈停在 `ROLLBACK_COMPLETE`（首次创建失败）而终止保护开着时不通过。
带数据的栈从创建那一刻起就带着保护，CDK 重跑时要先删掉失败的栈，开着保护删不掉；要人先把这个失败的栈的保护关掉，工具不代劳。

## 网关应用日志投递的核对（`post 4b`，之后随时可以重跑）

提问人的数据令牌由网关上的拦截器写在发给数据服务的请求上。AgentCore 在投递这套环境的网关的应用日志（`APPLICATION_LOGS`）时，
那份日志逐条记下网关发出去的请求，令牌就在请求体里；AgentCore 的文档写明 runtime 的应用日志也带请求体，专用 runtime 按同样对待。
这种投递默认没有，部署不建。检查项是 `gateway.application_logs_not_delivered`：先列出账号里的投递源，有投递源点着这个网关或专用 runtime
的应用日志时再列出投递；有这样的投递就不过，`actual` 里是每一项投递的名字和目标的类型。只有投递源、没有投递的不算，`TRACES` 的投递不算。
两次列举读的都是配置，不读任何一行日志。

读不到时（凭证没有这两个动作、接口报错）这一项不记成过，也不记成不过：结果的 `unconfirmed` 里有一条，摘要里另有一行，退出码不变。
不能因为读不到就把没有开投递的环境挡住，也不能把读不到说成没有开。怎么删投递、已经记下的日志怎么处理，见部署手册常见问题的“网关的应用日志”。

## Launchpad 主机状态的核对（`post 4b`，之后随时可以重跑）

主机上要保的状态（台账数据库等）在一块独立的数据卷上；数据卷在一个单独的栈
`launchpad-cn-host-state-<环境名>` 里，先于主机栈建、主机栈删了它还在（`launchpad/docs/cn/interfaces/deploy.md` 第 12 节）。
台账没有备份（这是测试、开发环境的参考实现）：卷丢了或台账坏了，办法是用代码重新部署。
终止保护由 `launchpad/scripts/deploy_cn.py apply` 在建成之后打开并读回。预检在 `post 4b` 里再从账号里读一遍，四项：

| 检查 | 通过的条件 |
|---|---|
| `launchpad.host_stacks_protected` | 主机栈和主机状态栈的终止保护都开着 |
| `launchpad.data_volume_is_the_state_stacks` | 主机栈的输出 `DataVolumeId` 就是状态栈的输出 `DataVolumeId` |
| `launchpad.data_volume` | 那块卷存在、已加密、只挂在主机实例上、不随实例删除 |
| `launchpad.instance_protected` | 主机实例的终止保护开着 |

`post 4b` 不只是部署当天跑一次：保护被谁关了，只有重跑才看得见。建议开放之后每天跑一次（或接进巡检）。
`pre 4b` 只要求状态栈"不存在或处于稳定状态"：第一次部署时它还不存在。

## 限制

- **`GetResourcePolicy` 返回的策略文档**照 COA 策略脚本写的形状读（`Principal: {"AWS": …}`）。读不懂时记为 `skipped`，不算通过。
  角色同名重建后读回的主体有时还是 ARN，所以这一项相同不代表没问题，还要看 `coa-wiring precheck --principal`。
- **构建主机按标签找**：`ssm:DescribeInstanceInformation` 和 `ec2:DescribeInstances` 按 `aws:cloudformation:stack-name` 标签查。
  构建主机自己的 `buildhost.py verify` 按栈输出的实例 ID 查，两者互为对照。
- **删除保护的读取**：数据库实例的应答里有主用户名和口令密钥的 ARN（没有口令），工具只取删除保护这一个字段，不写进输出。
- **COA 的栈清单**（16 个）取自 `coa/infra/bin/app.ts`，有对照测试；那边增删栈时跟着改 `steps.py` 的 `COA_ALL`。
- **Launchpad 配置文件的核对**（`--launchpad-config`）按 `deploy_cn.py` 认的键写：版本在 `parameters.GitCommit`（等于 `SCL_EXPECT_COMMIT`），
  代码包所在的桶在 `parameters.CodeBucket`（这套环境的制品桶）；`MemoryDomainMode`、`GitBranch`、`GitRepoUrl`、`GitRef`、`GitDeployKeyParameter` 出现就拒绝（`deploy_cn.py` 不接受它们，有对照测试）。
- **预检要在操作者的机器上跑**：构建主机角色的权限只够读这套环境自己的东西，预检要读全区域的清单。

## 不在这个工具里的

- 任何会改东西的动作。部署用各自的脚本：`platform/addresses/addresses.py`、`coa/scripts/deploy.sh`、`launchpad/scripts/deploy_cn.py`、
  `integration/scripts/coa-wiring`。
- 12 项验收、登录、建 Agent、带数据的冒烟、限额与切断开关（`integration/acceptance` 和 `coa-wiring`）。
- 合成出来的物理名字与账号里现有名字的比对，那要先做一次合成。
- 读 `/<前缀>/config` 的内容：`deploy.sh` 自己用 `cn_deploy_config.py --check` 核对，这里只确认参数存在。
