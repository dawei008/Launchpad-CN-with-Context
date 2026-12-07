# 资源清理 / Teardown

清理分为两个截然不同的范围：你在使用平台过程中创建的 **演示资源**（Agent、
数据集、灰度），以及 bootstrap 一次性配置的**本环境的基础设施**。先退役演示
资源，再清理基础设施。

English: [teardown.md](teardown.md)

> **安全准则。** 绝不要删除不是你创建的资源。teardown 只触及你指明的那一个环境里名为
> `launchpad*` / `launchpad_*` 的资源；它不会删除别的环境或账号里的任何其他东西。确认前
> 请先审阅 dry-run 输出。

## 1. 演示资源（逐 Agent，可从平台可逆地移除）

这些通过控制台或 API 创建，并以同样方式移除——不影响任何共享基础设施。

| 资源 | 如何移除 |
|---|---|
| **Agent** | 控制台 Agent 列表，或 `DELETE /api/agents/{id}`。这会拆除该 Agent 的运行时资源，软删除台账行，并删除这个 Agent 自己的 A2A 资产目录记录。 |
| **评估数据集** | 控制台 Evaluation 页面，或 `DELETE /api/eval/datasets/{id}`。 |
| **评估运行 / 运行时灰度** | 运行与灰度是覆盖在 AWS 侧产物之上的台账行。没有产出结果的运行（`failed` / `stopped`）用 `DELETE /api/eval/runs/{run_id}` 删除；已完成的运行是评估历史，保留。灰度用它的 **cleanup** 操作（`POST /api/runtime-canaries/{id}/action`，body `{"action":"cleanup"}`）移除两个端点、每一组的在线评估配置和被替换下来的 zip。 |
| **注册记录** | 在 Registry 控制台禁用某条记录，或 `POST /api/registry/records/{id}/action`，body `{"action":"disable"}`——这会将其置为 `DEPRECATED`（终态）。 |
| **`/v1` 访问凭证** | 各人在 **API 访问** 页作废自己的（`DELETE /api/auth/api-credentials/{id}`，或用 `DELETE /api/auth/api-credentials` 一次全部作废）；停用或删除账户也会让它们失效。 |

用完演示 Agent 后请删除它们，以停止为其 runtime 与存储产物付费。golden-path E2E
（`backend/scripts/e2e_golden_path.py`）在其 cleanup 步骤正是这么做的：删除数据集、
禁用它登记的那条记录、删除 Agent。

## 2. 本环境的基础设施（bootstrap 配置，一条命令）

`make bootstrap` 为**一个命名环境**创建的一切由 `scripts/teardown.py` 移除，按创建的
逆序进行，让依赖方先删。它还会清扫本环境的逐 Agent IAM 角色，包括 Agent 删除失败时
可能遗留的孤儿角色。

没有默认环境。同一个账号里可能还有一套资源名不带后缀的部署，所以脚本必须被
告知自己在哪个环境里，而且要说两次：命令行的 `--env <环境名>` 和进程的
`LAUNCHPAD_ENV_NAME`（在主机上就是 `/etc/launchpad/env` 里的值）。缺一个、两者不一致，
或者名字是保留的（空、`default`），脚本在枚举和删除之前就以退出码 2 结束。
下面每个名字都以 `-<环境名>` 结尾：

```
launchpad-gw-<env> 的网关 target                          # 网关的依赖方
   → 网关 launchpad-gw-<env>                               # 按名称匹配；等待 target 从列表消失
      → 凭据提供方 launchpad-gw-m2m-<env>                  # OAuth2
         → 评估 worker 运行时，随后是它的日志组
            → 策略拦截器                                   # 函数 launchpad-policy-interceptor-<env> 及其日志组
               → 评估代码函数、角色、日志组                # launchpad-evalfn-*，带 launchpad:managed 且 launchpad:env=<env>
            → 逐 Agent IAM 角色                            # launchpad-agent-*，带 launchpad:agent-id 标签且 launchpad:env=<env>
               → 模型凭据，随后是连接                      # launchpad-*-<env>、lpconn-<env>-*
               → 策略决策日志组 /launchpad/policy/decisions-<env>
                  → （等拦截器的网卡被释放）
                  → 拦截器的角色                           # 等完再删：Lambda 用它删网卡
                  → 主机栈                                 # 仅当 LAUNCHPAD_EC2_STACK_NAME 指明；必须以 -<env> 结尾；等它删完
                     → CDK 栈 launchpad-memory-<env>        # 队列、抽取 Lambda
                        → CDK 栈 launchpad-base-<env>        # S3 自动清空，ECR 强制删除
                           → CDK 栈 launchpad-memory-domain-<env>   # 本环境自己的 OpenSearch 域
                              → 日志组 /aws/lambda/<三个栈名之一>-…   # 栈自己的函数的日志组，最后删
```

**务必先 dry-run**，看清究竟会删除什么：

```bash
cd backend
uv run python ../scripts/teardown.py --env <环境名> --dry-run   # 列出目标，不删除任何东西
uv run python ../scripts/teardown.py --env <环境名> --yes       # 删除
```

参数：`--env <环境名>`（必填）、`--region <region>`（默认使用配置的区域）、`--dry-run`
（仅列出）、`--yes`（真正删除所必需，不带它时与 dry-run 相同）。

控制台的 NLB 栈不在这个脚本里。先用
`scripts/delete_console_nlb.py --env <环境名> --stack-name launchpad-cn-console-nlb-<环境名>`
删除它（不带 `--yes` 只演练）。控制台的弹性 IP 属于地址栈，两个脚本都不会释放它。

说明：

- 删除**依赖方优先**：网关 target 先于网关删除（删网关时会有上限地等待
  target 消失，API 不再报冲突后重试），一切先于 CDK 栈。某一步失败不挡住后面的步骤，
  但这次运行以 `teardown NOT complete` 结束，逐条列出失败的步骤和原因，退出码 1。
  全部删完才打印 `teardown complete`、退出码 0。失败之后再跑一次：已经删掉的会跳过。
- 主机栈的删除会等到结束（最多 40 分钟）。栈停在 `DELETE_FAILED` 时这一步失败，并列出
  CloudFormation 没能删掉的资源和各自的原因。
- 基础栈用带本环境上下文的 `cdk destroy --force` 删除；S3 制品桶自动清空，ECR 仓库
  强制删除。记忆栈和搜索域栈经 CloudFormation 删除并等待完成。Lambda 为这三个栈自己的
  函数建的日志组（`/aws/lambda/<栈名>-…`，自定义资源的处理函数）不属于任何栈，排在最后删。
- 五个不带后缀的栈名（`launchpad-base`、`launchpad-memory`、
  `launchpad-memory-domain`、`launchpad-cn-ec2`、`launchpad-cn-console-nlb`）在删除
  这一步本身就被拒绝，不管配置怎么写。
- 目标按精确名称或精确的名称形状发现：网关按**名称**（不用 `config/launchpad.yaml`
  里可能过期的 id）、凭据提供方、各个栈，以及评估 worker 运行时带环境后缀的名字加
  `_<6 位十六进制>` 的形状。这些名称之外的资源不会被触及。
- 模型凭据**只删本环境的**：名为 `launchpad-*-<env>` 的 AgentCore Identity API 密钥凭据
  提供方（每个已登记提供方的 `launchpad-<provider>-<env>`），以及控制台写入的
  SSM 密钥参数 `launchpad-*-<env>-api-key`（带 `launchpad:managed` 标签）。没有这个标签的
  密钥参数是操作者手建的，会列为保留，需要手工删除。别的环境的名称（不带后缀的、其他
  后缀的）绝不会被匹配；部署时指定用来存放模型网关密钥的那个操作者自己的参数
  （`ModelKeyParameter`）也不会：本环境只读过它，从不拥有它，它原样留下。
- 连接**只删本环境的**：名为 `lpconn-<env>-…` 的 Identity 凭据提供方（API 密钥和 OAuth2
  两种）。前缀就是规则，每次删除之前再核对一遍。
- 策略拦截器按精确名字删除：函数和角色 `launchpad-policy-interceptor-<env>`，日志组
  `/aws/lambda/<函数名>`。函数和角色还必须带引导时打上的 `launchpad:managed` 标签，没有
  的会列为保留。函数挂在本环境 VPC 的两个私有子网里，用的是主机栈的一个安全组；函数删掉几分钟之后 Lambda 才放掉它的网卡，
  而且是用函数自己的角色去删，所以角色排在等待之后，不和函数一起删。脚本最多等 20 分钟，
  直到函数的安全组里一块网卡都不剩。Lambda 已经放掉却没有删的网卡（未挂接，描述是
  `AWS Lambda VPC ENI-<函数名>-…`）由脚本删掉：角色在 Lambda 放掉网卡之前被删掉，就会留下这种网卡，
  脚本从主机栈的安全组找到它们。等不到时，角色和主机栈原样留下，这次运行失败。
- 评估代码函数（`launchpad-evalfn-…`，只有打开 `eval_code_evaluators_enabled` 才会建）
  以及它们的角色和日志组，名字里没有环境名。每一个都按自己的标签匹配：
  `launchpad:managed` **并且** `launchpad:env` 等于本环境，删除之前再核对一遍。没有
  `launchpad:env` 标签的永远不会被匹配。
- 主机栈有意保留它的令牌签名 KMS 密钥（`DeletionPolicy: Retain`），只删指向它的别名。
  主机栈在删除之列时，脚本打印密钥 ID 和安排删除的命令，自己从不删密钥。
- 逐 Agent IAM 角色只有同时满足三条才会被清扫：名字以 `launchpad-agent-` 开头，带
  `launchpad:agent-id` 标签，并且 `launchpad:env` 标签是本环境。栈自己的
  `launchpad-agent-execution-role-…` 不会被匹配。每个逐 Agent 角色创建时就打了标签，
  所以清扫也会列出尚未删除的 Agent 的角色。先删演示 Agent（第 1 节），确认前审阅
  dry-run。
- 已部署的 Agent 运行时属于演示范围（第 1 节），脚本不碰。X-Ray Transaction Search
  是账号级的可观测性设施，不在清理范围内。

## 脚本跑完之后：还要手工清什么

`teardown.py` 只删它能证明属于本环境的东西。它留下的，以及怎么找：

| 是什么 | 为什么留下 | 怎么清 |
|---|---|---|
| 控制台的 NLB 栈 `launchpad-cn-console-nlb-<env>` | 由另一个脚本负责，而且必须在主机栈**之前**删 | `scripts/delete_console_nlb.py --env <env> --stack-name …`（不带 `--yes` 只演练） |
| 主机栈的令牌签名 KMS 密钥 | 模板有意保留；栈删掉之后它没有别名 | 脚本会打印它的 ID：`aws kms schedule-key-deletion --key-id <id> --pending-window-in-days 30` |
| 存控制台密码的 SSM 参数，以及手工建的模型密钥参数 | 前一个脚本不知道名字；后一个没有 `launchpad:managed` 标签（脚本列为保留） | `aws ssm delete-parameter --name <本环境配置里用的名字>`，绝不是不带后缀的那个 |
| 没有先删掉的 Agent 的运行时和日志组（`/aws/bedrock-agentcore/runtimes/<id>-*`） | 记着它们的台账随主机一起没了 | 拆除之前先在控制台删 Agent（第 1 节） |
| 名为 `launchpad-policy-interceptor-<env>` 却没有 `launchpad:managed` 标签的函数或角色；没有 `launchpad:env` 标签的 `launchpad-evalfn-…` 资源 | 无法证明是本环境的（前一种脚本会列为保留） | 先查清是谁建的，再手工删 |
| `eval_results_log_group_prefix` 下的日志组（用过这项设置的话） | 前缀是操作者定的，不带环境名 | 逐个 `aws logs delete-log-group` |
| 其他区域或账号里追加环境的资源（制品桶 `launchpad-artifacts-<账号>-<区域>-<env>`、ECR 仓库 `launchpad-agents-<env>`、CodeBuild 项目 `launchpad-agent-builder-<env>`、三个 `launchpad-…-role-<区域>-<env>` 角色、网关） | 脚本只处理一个区域，用的是调用者自己的凭据 | 到那个账号和区域按名字删；每个名字都以 `-<env>` 结尾 |
| 策略拦截器的网卡（等待超时的话） | Lambda 还占着（`in-use`） | 不用删：再跑一次拆除，它删掉 Lambda 已放掉的网卡，再删角色和主机栈 |
| 主机状态栈 `launchpad-cn-host-state-<env>`、它的数据卷和权限边界 `launchpad-role-boundary-<env>` | 从不在删除之列（脚本会说明）；栈保留这两样 | 关掉栈的终止保护，删栈，再按栈资源里列的两个标识 `aws ec2 delete-volume`、`aws iam delete-policy` |

不属于任何一次环境拆除的：地址栈（控制台的弹性 IP）、账号的 CDK 引导栈、X-Ray
Transaction Search、发布桶，以及一切不带后缀的名字。身份源和 COA 一侧另有
清单：`coa/scripts/destroy.sh` 会报告每个栈保留了什么。

## 建议的操作顺序

1. 删除演示 **Agent**（控制台或 `DELETE /api/agents/{id}`）。
2. 禁用你登记的**资产目录记录**，删除**评估数据集**，对每个灰度运行它的 **cleanup**。
3. 删除控制台的 NLB 栈（`scripts/delete_console_nlb.py`，先演练）。
4. 运行 `scripts/teardown.py --env <环境名> --dry-run`，审阅后再 `--yes`。
5. 对照上面"脚本跑完之后"一节逐项处理。
