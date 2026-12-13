# 部署身份要的权限

在自己的 AWS 账户里部署这个平台的人，用来敲 `lpcoa-deploy` 的那个身份要哪些权限。清单和策略文件都是从仓库里算出来的，不是手工列的。怎么挂到身份上，见部署手册的[账户和权限](../../../docs/deployment-guide/install.md#账户和权限)和常见问题的[账户不允许发放 AdministratorAccess 怎么办](../../../docs/deployment-guide/faq.md#账户不允许发放-administratoraccess-怎么办)。

在真实账户上走通的做法有两种：给部署身份挂 `AdministratorAccess`，或者挂这里的策略文件。策略文件是按代码列出的最小权限，用它从零部署过，新建 VPC 和装进已有的 VPC 各一次，部署命令没有一次调用被拒。升级用最小权限的身份做过一次，升级命令没有一次调用被拒。卸载用它在一套新建 VPC 的环境上做过一次，查出的缺口补进了 `lpcoa-uninstall-1.json`，补上之后重做了没做成的几步，没有一次调用被拒；用补好的文件从头卸一次没有做过。光读代码算不到的调用见[算法够不着的四类调用](#算法够不着的四类调用)。

## 这里有什么

| 文件 | 是什么 |
|---|---|
| `lpcoa-deploy-1.json`、`lpcoa-deploy-2.json` | 从零部署和升级要的动作。两份都挂 |
| `lpcoa-uninstall-1.json` | 只有卸载才要的动作，和卸载时要放宽到的资源。卸载之前加挂 |
| `lpcoa-acceptance-1.json` | 只有验收（`integration/acceptance`）才要的动作：读统一登录那一组密钥的值、读表的备份设置。验收之前加挂，验完摘掉 |
| `required-actions.json` | 算出来的清单：每个动作哪几件事要（`up`、`upgrade`、`down`、`acceptance`）、从哪个文件看出来的；去掉了哪些、为什么 |
| `reference.json` | AWS 公开的两份定义里用到的部分：CloudFormation 每种资源类型的建、读、改、删各要哪些动作；IAM 每个动作作用在哪种资源上 |
| `cdk-resource-types.json` | 两个产品的 CDK 应用合成出来的栈里有哪些资源类型。这些栈由执行角色建，不由部署身份建 |
| `lpcoa-permissions`、`lpcoa_permissions/` | 算清单、生成策略文件、与 CloudTrail 对照的工具 |

策略文件里的 `COA_PREFIX` 和 `ENV_NAME` 是占位，挂之前换成自己的资源前缀和环境名。账户号写成 `*`，分区是 `aws-cn`，区域是 `cn-northwest-1`。每一份都不超过一份托管策略的上限 6,144 个字符，用 IAM 的策略校验接口校验过，没有错误和警告。

## 三层权限

1. **部署身份**：操作机上的那个身份。它直接调用 AWS（参数库、命令通道、接线、保护开关），并直接建 6 个栈：地址、环境的 VPC（装进已有的 VPC 时没有这一个）、构建主机、控制台主机的数据卷、控制台主机、控制台的负载均衡。这 6 个栈不带执行角色，CloudFormation 用部署身份自己的权限建资源，所以模板里每种资源要的动作都算在它头上。本目录的策略文件管的是这一层。
2. **CDK 引导栈的角色**：其余 19 个栈（COA 的 16 个、控制台的 3 个）由构建主机和控制台主机用 CDK 部署，资源由引导栈的执行角色建。部署工具不做引导，只核对账户里有 `CDKToolkit` 栈；引导由读者照手册做一次，默认给执行角色 `AdministratorAccess`。部署身份只在卸载时碰这一层：`coa/scripts/destroy.sh` 在操作机上跑 `cdk destroy`，要能扮演引导栈的角色（`sts:AssumeRole`）。要给执行角色换一份收紧的策略，从 `cdk-resource-types.json` 的资源类型出发，这里没有做。
3. **主机的角色**：构建主机和控制台主机各自的实例角色，写在各自的模板里，随栈建出来。读者不用另外授权。

部署身份能建角色、给角色写策略、把角色交给实例（都收在带环境名的名字上）。这足以让拿到它的人给自己造出更大的权限，所以收紧的策略缩小的是误操作波及的范围，不是一道防住恶意操作者的边界。

## 清单

逐个动作哪几件事要、放在什么资源范围上，在 `required-actions.json` 里，`integration/deploy/iam/lpcoa-permissions list` 按服务打印，末尾有总数。三件事的差别：升级要的都在从零部署要的里面，只多三个只读的动作（更新主机栈的工具读模板摘要、读栈的事件；升级清单里读记忆的域的服务软件版本，`es:DescribeDomain`）；从零部署比升级多的是升级不碰的四个栈（地址、构建主机、数据卷、负载均衡）、建发布桶、专用运行时的日志组和资源策略、存模型网关的密钥；验收比部署多两个动作，单独一份，理由见下；只有卸载要的是删除类的动作和 `destroy.sh` 清理用的 9 个服务，放在 `lpcoa-uninstall-1.json`。

| 服务 | 用在哪 | 资源范围 |
|---|---|---|
| `cloudformation` | 建、改、删部署身份自己的 6 个栈；读所有栈的状态查撞名；卸载时删栈 | 写操作收在 `lpcoa-<环境>-*`、`launchpad-*-<环境>`、`<前缀>-<环境>-*` 三类栈名上 |
| `ec2` | 6 个栈里的 VPC、子网、NAT 网关、安全组、实例、卷、弹性 IP、VPC 端点；核对给定的 VPC；开关构建主机；卸载时删留下的网卡、卷、安全组，释放地址 | `*` |
| `elasticloadbalancing` | 控制台的负载均衡栈；部署后查目标健康 | `*` |
| `iam` | 两台主机的角色、实例配置、权限边界策略；OpenSearch 的服务关联角色；卸载时删每个 Agent 的角色和代码评估器的角色 | 角色、策略、实例配置都收在带环境名的名字上；卸载加 `launchpad-agent-*`、`launchpad-evalfn-*`（只删） |
| `kms` | 控制台主机栈里给令牌签名的密钥和别名；卸载时安排删除 | `*` |
| `s3` | 构建主机的制品桶、私有发布桶：建桶、传代码包和构建输入；往控制台的制品桶里传策略引擎的制品；卸载时清空删桶 | `lpcoa-<环境>-*`，和控制台制品桶里的对象 `launchpad-artifacts-<账户>-<区域>-<环境>/*`；卸载加 `<前缀>-<环境>-*` |
| `ssm` | 部署输入和部署记录存在参数库里；向两台主机发命令、取结果；读公开的镜像参数；登录构建主机 | 参数收在 `/<前缀>/*`、`/launchpad/<环境>/*`、`launchpad-*-<环境>`；命令只能用 `AWS-RunShellScript` |
| `bedrock-agentcore` | 接线：建网关目标、放专用运行时的资源策略、经网关发冒烟请求；预检拍快照；卸载时删网关、运行时（连它的端点）、凭据提供方 | 网关 `launchpad-gw-<环境>-*`、运行时 `<前缀>_<环境>_*`；卸载加 `launchpad_*` 和凭据库 |
| `lambda` | 调身份源的初始化函数（服务身份的启用、停用、删除）；卸载时删拦截器函数 | `<前缀>-<环境>-*`；卸载加 `launchpad-*` |
| `dynamodb` | 开关表的删除保护；读写服务身份的控制项；卸载时删查询轨迹表 | `<前缀>-<环境>-*` |
| `rds` | 开关身份源数据库和图数据库的删除保护；卸载时删留下的库 | `<前缀>-<环境>-*` |
| `logs` | 建专用运行时的日志组、设保留期、读审计行；卸载时删留下的日志组 | 专用运行时的日志组；卸载加函数的日志组，和名字以 `<前缀>-<环境>-` 开头的四种（`/ecs/`、`/aws/ecs/containerinsights/`、`/aws/events/` 下的和不带路径的） |
| `secretsmanager` | 存模型网关的密钥；查两样密钥在不在；卸载时删，连这套环境的凭据提供方背后的对象一起。部署、升级、卸载都不读密钥的值 | `<前缀>-<环境>-*`；卸载加 `bedrock-agentcore-identity!default/` 下这套环境的提供方的对象（只删）；验收读值，只到 `<前缀>-<环境>-idp/*` |
| `sts` | 核对账户；卸载时扮演 CDK 引导栈的角色 | `cdk-*-role-*-cn-northwest-1` |
| `ecs`、`servicediscovery`、`route53`、`glue`、`lakeformation`、`es`、`ram` | 只在卸载：`destroy.sh` 停服务、注销任务定义、清服务发现和数据目录里的登记，删保留下来的搜索域。`es:DescribeDomain` 升级之后也用一次：读记忆的域的服务软件版本（只读） | ECS 的服务收在 `<前缀>-<环境>-*`，其余 `*` |
| `athena`、`events` | 只在卸载：`destroy.sh` 删运行中的服务在栈之外建的两样，每个数据域的 Athena 工作组（连查询历史）和开了事件触发重扫的 Glue 数据源的事件规则 | 工作组 `<前缀>-<环境>-*`，规则 `<前缀>-<环境>-glue-rescan-*`；只删，列举和读标签在 `*` 上 |
| `apigateway`、`cloudwatch`、`servicequotas`、`cloudtrail`、`cognito-idp`、`s3tables` | 只读：预检的快照、配额、查是谁改的；CloudFormation 读资源时顺带读的 | `*` |

## 只能放在全部资源上的

- **动作不支持资源级权限**：各服务的 `Describe*`、`List*`，`sts:GetCallerIdentity`，`kms:CreateKey`，`ecs:DeregisterTaskDefinition`，Lake Formation 的全部动作。
- **只读的描述和列举**：工具要在整个区域里查撞名、拍部署前后的快照。读内容的动作不在此列，收在名字上：读参数、读对象、列桶、读表项和扫表、读日志、取函数、取模板。
- **资源的标识是创建时生成的**：`ec2`、`elasticloadbalancing`、`kms` 的密钥，卸载时的 `servicediscovery`、`route53`、`glue`、`es`。VPC、实例、密钥的 ARN 里只有生成的标识，没有名字。
- 其余的写操作和读内容的操作都收在带前缀和环境名的名字上。IAM 的写操作没有一个放在 `*` 上。

名字的规矩来自部署工具自己：`<前缀>-<环境>-`（COA）、`lpcoa-<环境>-`（集成层）、`launchpad-…-<环境>`（控制台）。有三种情形名字不在这个范围里，用收紧的策略时要守：环境名超过 3 个字符、另给了控制台环境名的，`launchpad-*` 那几行要换成控制台的环境名；部署输入里另给了发布桶名的，桶不在 `lpcoa-<环境>-*` 里；读数据冒烟用的测试账户密码参数，名字要起成 `launchpad-…-<环境>`。

## 算法够不着的四类调用

清单是读代码算出来的。有四类调用只看调用的名字算不到，各有一条规则，同类的下一处要么自己算出来，要么让核对变红：

| 类 | 例子 | 规则在哪 |
|---|---|---|
| 一个操作带着或不带某个参数时，IAM 另外要一个动作 | 不带栈名的 `DescribeStacks` 是列出全部的栈，另要 `cloudformation:ListStacks`。查撞名和拍快照都这么读 | `scan.py` 的 `BY_PARAMETER`：每一条的出处是 AWS 的接口说明里那个参数的文字，有测试对着。看不出参数给没给的调用按“不带”算 |
| 工具写的桶不在策略的名字范围里 | 部署把策略引擎的制品传进控制台的制品桶，桶名是控制台的基础栈起的 | `policy.py` 的 `NAMED`；一个测试把部署写的每个桶的名字放进范围里比 |
| 手写签名的请求 | 接线工具向网关的 MCP 地址发的请求是自己签名的 HTTP 请求，不是 boto3 调用，也不是 `aws` 命令，要 `bedrock-agentcore:InvokeGateway` | `scan.py` 的 `SIGNED`：扫描认得出“这里手签了一个请求”，认不出是哪个动作，所以每一处都要登记，没登记的报出来 |
| 服务删一个资源时，拿调用者的身份接着去删别的东西，那个东西的名字是服务起的 | 拆除脚本删模型提供方的凭据，AgentCore Identity 接着去删密钥库里的 `bedrock-agentcore-identity!default/apikey/<提供方的名字>-<随机>`，要 `secretsmanager:DeleteSecret` 落在这个名字上。删运行时连它的端点一起删，要 `bedrock-agentcore:DeleteAgentRuntimeEndpoint`，判的资源是运行时自己 | `scan.py` 的 `IMPLIED_BY_TYPE`：出处是 CloudFormation 公开的类型定义里同一种资源的删除阶段，有测试对着；拆除工具新加一种 AgentCore 资源的删除不登记，测试就红。范围在 `policy.py` 的 `NAMED`，一个测试把这套环境的和别的环境的名字放进去比 |

与 CloudTrail 对照（最后一节）也查不出这几处：第一处在事件历史里记成一次被拒的 `DescribeStacks`，看不出缺的是哪个动作；中间两处是数据面的调用，事件历史里没有；最后一处记成一次被拒的删除，同样不说缺的是哪个动作，只有命令自己的报错里有。所以算法和对照都过了，不等于够用。只有用这份策略真做一遍才知道。

## 验收单独的一份

部署、升级、卸载都不读任何密钥的值，部署身份因此没有 `secretsmanager:GetSecretValue`。验收要读它自己开的测试账号的临时密码，所以这个动作不并进部署的策略，单独放在 `lpcoa-acceptance-1.json` 里，资源只到统一登录的那一组密钥。用法和卸载那一份一样：验收之前加挂，验完摘掉。这一份只有部署的策略没有的动作，要和部署的两份一起挂才够。

## 从清单里去掉的

CloudFormation 的资源类型定义把一个类型所有可选功能要的动作都列出来。模板没用到的功能里会改东西的动作去掉了，有测试核对模板里确实没有那些写法：挂到用户和用户组的策略（`iam:PutUserPolicy` 这一类）、桶的元数据表、VPC 端点接服务网络、实例的 SSM 关联。只读的不去：CloudFormation 读一个资源时不管模板写没写都会读一遍。

## 重算

```sh
integration/deploy/iam/lpcoa-permissions check      # 文件是不是最新的、合不合规矩。测试跑的就是它
integration/deploy/iam/lpcoa-permissions write      # 工具或手册的命令变了：重写清单和策略文件，不联网
integration/deploy/iam/lpcoa-permissions refresh    # 模板加了资源类型、出现了新动作：重新下载公开定义再重写，不要凭证
```

`integration/deploy/tests/test_deploy_permissions.py` 在轻量检查里跑：模板加了资源类型、工具或手册加了调用而文件没跟上，它就红，并说该跑哪一条。新加的下层工具要登记在 `lpcoa_permissions/scan.py` 的 `SOURCES` 里，也有测试核对。

`cdk-resource-types.json` 要两个产品的工具链才能重算，不在轻量检查里。在 `coa` 目录里 `scripts/cn-synth.sh -o <目录一> cn-northwest-1 resource_prefix=coa3 env=v3`，在 `launchpad/infra` 目录里带 `CDK_OUTDIR=<目录二>` 和 `CDK_CONTEXT_JSON='{"env_name":"v3"}'` 跑 `uv run python app.py`，再 `integration/deploy/iam/lpcoa-permissions cdk-types <目录一> <目录二>`。

## 用收紧的策略跑过之后

```sh
integration/deploy/iam/lpcoa-permissions trail --profile lpcoa --start <开始，UTC> --end <结束，UTC> --coa-prefix coa3 --env v3
```

只读地查 CloudTrail 事件历史里这个身份在时间窗里发过的调用，打印两段：出现过而策略文件没放行的动作，被拒绝的调用。它只留“服务:动作”和次数，不输出账户号、地址和资源名。事件历史只有管理事件：读写对象、调用函数、读日志这类数据调用不在里面，这一部分只有代码这一头的证据。
