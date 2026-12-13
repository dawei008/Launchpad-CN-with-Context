# 常见问题

[安装](install.md)、[升级](upgrade.md)、[卸载](uninstall.md)三篇只写一切正常时的步骤。出了那三篇没写的情况、想知道一步为什么这样做、装好之后平时要做什么，都在这里查，一问一答，分成五组：[安装](#安装)、[登录和账户](#登录和账户)、[升级](#升级)、[卸载](#卸载)、[其他](#其他)。

## 安装

### 装出来的是什么，在账户里建了哪些东西

全部在宁夏区域的一个 AWS 账户里、一个 VPC 里。新建 VPC 时是 25 个 CloudFormation 栈，装进已有的 VPC 时是 24 个。以前缀 `coa3`、环境名 `v3` 为例：

| 范围 | 建了什么 |
|---|---|
| 地址 | 栈 `lpcoa-v3-addresses`：三个固定的公网地址，分给数据入口、控制台和控制台主机 |
| VPC | 栈 `lpcoa-v3-vpc`：一个 VPC，两个可用区各一个公有子网和一个私有子网，一个 NAT 网关和它的弹性 IP，S3 和 DynamoDB 两个网关端点，execute-api 一个接口端点。到 AWS 别的服务的调用经 NAT 走各服务的公网端点。下面三样都装在它里面。装进已有的 VPC 时没有这个栈 |
| 构建主机 | 栈 `lpcoa-v3-buildhost`：一台 EC2 和制品桶。COA 的镜像在它上面构建，COA 的栈从它上面部署。它在私有子网里，没有公网地址和入站端口，只在部署和升级时开机，做完自动关 |
| COA | 16 个栈 `coa3-v3-…`：统一登录（Keycloak）和数据入口两个容器服务，数据接口、问答服务、图数据库、搜索域和 DynamoDB 表，都在私有子网里；数据入口的负载均衡在公有子网里 |
| 控制台 | 6 个栈 `launchpad-…-v3`：公有子网里的一台 EC2 主机跑后端、前端和 nginx，前面是网络负载均衡。账户的批准和权限、Agent 的记录、对话存在主机的一块单独的数据卷上，叫台账 |
| Agent | 每个 Agent 是 AgentCore 上的一个运行时，由用户在控制台里建，名字由用户定。工具经 AgentCore 的网关接进来 |
| 栈之外 | 私有发布桶；参数库里 `/coa3/`、`/launchpad/v3/` 下的参数；Secrets Manager 里 `coa3-v3-idp/` 下的密钥 |
| 账户共用的，它动四处 | 往 CDK 引导栈的资产桶和镜像仓库里发布资产；加一条 CloudWatch Logs 的资源策略；加一个 Lake Formation 的数据湖管理员条目；打开 X-Ray 的事务搜索 |

对外的入口是两个公网地址各自的 8443 端口，一个是控制台，一个是数据入口，登录页在数据入口上。控制台主机另有一个直连入口，是控制台主机那个地址的 8443 端口，只对输入文件里填的出口地址开放。控制台和数据服务在同一个 VPC 里，它们之间仍走这两个公网入口，不走 VPC 内部。两台主机不连 GitHub，代码由操作机打成代码包放进制品桶，它们从桶里取。

名字不带这个前缀和环境名的资源它不碰。这层隔离靠的是名字，不是权限：构建主机能扮演 CDK 的部署角色，CDK 引导栈默认让这个角色以管理员权限部署。所以能经 Systems Manager 登录这两台主机的人，要和有这个 AWS 账户管理员权限的人同样对待。

公开的这一版是测试和开发环境的参考实现，是在两个开源项目上改出来的非官方衍生版本，不要直接用于生产。

### 会产生哪些费用

从部署命令建地址栈那一步起开始计费，栈在就在花钱，和有没有人用无关。

| 类别 | 计费的东西 |
|---|---|
| 固定开销 | COA 里本体引擎的常驻容器，图数据库，两个搜索域，NAT 网关，控制台主机，两个负载均衡，一个接口端点。NAT 网关另按经过它的流量计费 |
| 随数据域增加 | 每多一个数据域多一份查询服务的固定开销 |
| 按用量 | 每个 Agent 的运行时间、Agent 的构建、日志。模型调用在模型网关那边计费 |
| 构建主机 | 开着就计费。部署和升级的命令做完都会关它，停在半路时要[自己关](#命令停在半路构建主机怎么关) |

### 密钥都放在哪

| 密钥 | 存在哪 | 谁存的 |
|---|---|---|
| 模型网关的密钥，数据问答用 | Secrets Manager 的对象 `coa3-v3-llm-api-key`，或者[账户里已有的对象](#账户里已经有存着这把密钥的对象能不能直接用) | 你，安装第 5 步 |
| 内置应急管理员 `local-admin` 的密码 | 参数库的 SecureString 参数 `launchpad-console-password-v3` | 你，安装第 5 步 |
| 第一个管理员的临时密码 | Secrets Manager 的对象 `coa3-v3-idp/initial-admin-password` | 部署命令 |
| 统一登录的客户端凭据、重置出来的用户临时密码 | Secrets Manager 里 `coa3-v3-idp/` 前缀下 | 部署命令和身份源的管理函数 |
| 模型网关的密钥，控制台调模型用 | 参数库的 SecureString 参数：你已有的那一个（安装第 4 步的 `LPCOA_MODEL_KEY_PARAMETER`），或者 `launchpad-litellm-v3-api-key`，中间是提供方的名字 | 你。[为什么放两处](#模型网关的密钥为什么放两处能不能在界面上敲) |

部署命令不读这几样的值。输入文件、工作目录和参数库里的部署输入都没有密钥的值，只有名字、地址和 ARN。它们带着账户号和公网地址，不要提交进任何仓库。

### 账户里已经有存着这把密钥的对象，能不能直接用

两份都能。数据问答的那一份：安装第 4 步把 `UP_LLM_API_KEY_SECRET` 填成那个对象的名字或 ARN，第 5 步不敲第三条 `aws secretsmanager create-secret`，其余照敲。那个对象里存的要是密钥这一串字本身，没有引号、换行和 JSON。部署只给这套环境的角色读它的权限，不改它。卸载第 6 步里删模型网关密钥对象的那一条不要敲，它不是这套环境建的。用账户里已有的对象从零部署，在真实环境上验证过。控制台的那一份指向参数库里已有的参数，做法见下一条。

### 模型网关的密钥为什么放两处，能不能在界面上敲

两个产品各读各的。数据问答的服务读 Secrets Manager 的对象，控制台读参数库的 SecureString 参数，指不到那个对象上。控制台读哪个参数有三种做法。最省事的是指向已有的参数：模型网关不属于任何一个环境，参数库里已经有一个存着这把密钥的参数时，安装第 4 步把它的名字填进 `LPCOA_MODEL_KEY_PARAMETER`，第 5 步不敲第四条，第 7 步添加提供方时在“SSM 参数（名称）”里填同一个名字。这个参数要在同一个账户和区域，名字不带斜杠，类型是 SecureString，用账户默认的密钥 `alias/aws/ssm` 加密。部署命令在建任何东西之前只读核对这几样，不读它的值，不合要求就停下并说明原因。部署只让控制台主机的角色多读这一个参数，控制台不改它、不删它，卸载也不删它。读它的提供方不能在界面上敲密钥：要换密钥，把新值存进这个参数，再点一次“注册凭证”。这一项在安装时定，装好的环境不改它，继续读自己的那一份。第二种是照第 5 步为这套环境存一份 `launchpad-<提供方名>-v3-api-key`：`<提供方名>` 是在控制台里给提供方起的名字，安装一篇用的是 `litellm`；要用别的名字，把第 5 步第四条的参数名和第 7 步填的名字一起换掉。第三种是不由你存：第 5 步不敲第四条，第 7 步添加提供方时把密钥敲进“API 密钥”，控制台把它写进同名的参数，这时不用点“注册凭证”。

验收工具在提供方没登记过时自己登记，它只要这个参数在，不经手密钥；指向已有参数的环境，它登记时填的就是那个参数。刚装完就用它验“提供方可达、Agent 答 42”，照 `integration/acceptance/README.md` 的“只跑一部分”：把样例参数文件复制到工作目录填好，还没有数据域时照样例里写的把数据域那几行在行首加 `#`，跑第 25、26 两项。用最小权限的部署身份跑它，还要另加几个动作，清单在同一份说明的“凭证和权限”里。

### 前缀和环境名有什么规矩

它们进了每一个资源的名字和登录的签发者地址，部署之后不能改。前缀是小写字母开头的 2 到 16 个小写字母或数字，必须是这个账户里没用过的，因为 COA 的部署配置 `/coa3/config` 只按前缀命名。环境名是小写字母开头、不超过 3 个字符的小写字母或数字。有几个名字是保留的：前缀 `coa`，环境名 `default`、`kb`。名字不合规矩时 `init` 就拒绝并说明原因，不写文件。账户里另有要保护的环境时，把它们的名字写进自己的名单 `~/.lpcoa/frozen-environments.json`，工具同样拒绝；写法见 `platform/guard/README.md`。

### 装进已有的 VPC 要满足什么

部署不改这个 VPC 的属性、子网、路由、网关、端点和网络 ACL，不给它们打标签，卸载时也不删它们。它在里面建的是这套环境自己的安全组和网卡、第一个公有子网里的两个负载均衡、数据库的子网组，和一个关联在这个 VPC 上的私有域名 `coa3-v3-services.local`，VPC 里别的东西也解析得到它。所以下面每一项由你事先备好：

| 项 | 要求 | 为什么 |
|---|---|---|
| 位置 | VPC 属于这个账户，在宁夏区域 | 别的账户共享过来的子网，部署拒绝 |
| 网段 | 每一个网段都不和 `192.0.2.0/24` 重叠。四个子网都在 VPC 的主网段里 | 前一条见 [VPC 的网段为什么不能碰 192.0.2.0/24](#vpc-的网段为什么不能碰-19202024)。数据服务有几条安全组规则按主网段放行 VPC 里来的流量，子网在后来加的网段里时，这些规则放不进它自己的流量 |
| DNS | `enableDnsSupport` 和 `enableDnsHostnames` 都开 | 接口端点的私有 DNS、服务之间互相找的私有域名、数据库的主机名都靠 VPC 自带的解析 |
| 私有子网 | 两个，在两个不同的可用区。各有一条 `0.0.0.0/0` 的路由，目标不是互联网网关。不给实例自动分配公网地址。各空着至少 64 个地址 | 数据库的子网组要两个可用区。里面的东西要出公网，见[为什么不支持没有 NAT 的 VPC](#为什么不支持没有-nat-的-vpc)。数据服务的容器、函数、数据库和运行时的网卡，构建主机，都落在这两个子网里 |
| 公有子网 | 两个，和私有子网在同样的两个可用区，各有一条 `0.0.0.0/0` 指向互联网网关 | 两个负载均衡和控制台主机放在你给的第一个公有子网里，各带一个固定的公网地址，数据入口的任务放在同一个可用区的私有子网里。第二个不放东西，数据服务读 VPC 时要每组子网都是两个 |
| 出网地址 | 私有子网出公网时的公网地址，一个。两个私有子网的默认路由指向同一个 NAT 网关、它只有一个公网地址时，部署自己读出来。别的情形由你填 `LPCOA_GIVEN_VPC_EGRESS_CIDR`，写成 `<地址>/32` | 登录服务在私有子网里，它发给控制台的登出通知从这个地址出去，控制台只按这一个地址放行 |
| execute-api 接口端点 | 一个，在这个 VPC 里，私有 DNS 开着，状态可用，它的安全组按网段放行两个私有子网来的 TCP 443 | 数据服务的私有接口只从这个端点进。只引用别的安全组的规则不算，环境自己的安全组这时还不存在 |
| 第一个私有子网 | 和第一个公有子网同一个可用区的那个，不含 `172.17.0.1` 这个地址 | 构建主机放在这个子网里，见 [VPC 的网段为什么不能碰 192.0.2.0/24](#vpc-的网段为什么不能碰-19202024) |
| KMS 接口端点 | 可以没有。有并且开着私有 DNS 时：它的安全组放行两个私有子网和第一个公有子网来的 TCP 443，端点策略不挡这个账户里的角色对数据服务那把钥做 `kms:Encrypt` 和 `kms:Decrypt` | 从 1.0.11 起，控制台主机（在第一个公有子网里）用 KMS 加密提问人的数据令牌，数据服务的专用运行时（在私有子网里）用 KMS 解密。开了私有 DNS 的端点接管 KMS 的整个域名，这两处的调用都从它走；它不放行时，经 Agent 查数全部被拒。这一行部署不查，下面的只读命令也不查，自己核对的命令在[这一节](#agent-查数被拒原因里写着令牌封不上或打不开) |
| 别的 | 别的接口端点、S3 网关端点、标签都不要求。VPC 里有 `bedrock-agentcore` 的接口端点并且开着私有 DNS 时，要同时有 `bedrock-agentcore.gateway` 的。网络 ACL 不挡上面这些流量，DHCP 选项里 DNS 用 VPC 自带的解析 | 没有那些端点时，对应的调用经 NAT 出去。开了私有 DNS 的端点接管它那个服务的整个域名：只有前一个端点时，网关的主机名在这个 VPC 里解析不到，控制台连不上网关，部署拒绝。网络 ACL 和 DHCP 选项部署不查 |

填输入文件之前自己查一遍。下面这条只读，只发 describe 调用，`<账户号>` 是安装第 3 步打印的那个。都满足时它先打印七行摘要（VPC、可用区、子网、出网地址、端点），再打印八行 `名字=值`，以 0 结束。有不满足的，它逐条说明是哪个资源、差什么、怎么补，以 1 结束。它要你给出网地址时，在命令末尾加上 `--egress-cidr <地址>/32` 再查，同一个值填进 `LPCOA_GIVEN_VPC_EGRESS_CIDR`。部署到 `network` 一步做同一遍核对，那时地址栈已经建好、在计费，所以先在这里查过。两个私有子网经不同的地址出网时，它照样要你给一个出网地址，并打出一句 `note:` 开头的提示：控制台入口对所有人开放（默认）时没有影响；入口限制了来源时，从另一个地址来的登出通知到不了，那些会话到自己的期限才结束。

```sh
AWS_PROFILE=lpcoa python3 platform/network/network.py given --region cn-northwest-1 --account-id <账户号> \
  --vpc-id <VPC 的 ID> --public-subnet-ids <公有子网 1>,<公有子网 2> \
  --private-subnet-ids <私有子网 1>,<私有子网 2> --execute-api-vpc-endpoint-id <端点的 ID>
```

VPC 里还没有 execute-api 的接口端点时，由管这个 VPC 的人建一个，`lpcoa-admin` 是他的配置名。第一条建安全组，打印它的 ID。第二条放行两个私有子网的网段到 443。第三条建端点，打印的 ID 就是要填的那一个，它的状态变成 `available` 之后上面的只读命令才过。开了私有 DNS 的 execute-api 端点对整个 VPC 生效：VPC 里别的程序调 API Gateway 上公开接口的默认地址时会解析到这个端点上，调不通。这是 API Gateway 的行为，VPC 里有这样的程序时先和它们的所有者商量。

```sh
aws ec2 create-security-group --profile lpcoa-admin --region cn-northwest-1 --vpc-id <VPC 的 ID> \
  --group-name execute-api-endpoint --description "execute-api endpoint" --query GroupId --output text
aws ec2 authorize-security-group-ingress --profile lpcoa-admin --region cn-northwest-1 --group-id <安全组的 ID> \
  --ip-permissions "IpProtocol=tcp,FromPort=443,ToPort=443,IpRanges=[{CidrIp=<第一个私有子网的网段>},{CidrIp=<第二个私有子网的网段>}]"
aws ec2 create-vpc-endpoint --profile lpcoa-admin --region cn-northwest-1 --vpc-id <VPC 的 ID> \
  --vpc-endpoint-type Interface --service-name cn.com.amazonaws.cn-northwest-1.execute-api \
  --subnet-ids <私有子网 1> <私有子网 2> --security-group-ids <安全组的 ID> \
  --private-dns-enabled --query VpcEndpoint.VpcEndpointId --output text
```

装进已有的 VPC 在这样一个 VPC 上从头装过：网段 `172.17.0.0/16`，两个可用区各一个公有子网和一个经 NAT 出网的私有子网，只有 execute-api 一个接口端点，没有 S3 和 DynamoDB 的网关端点。安装、读数据的冒烟和验收都过了，卸载没有在这样的环境上做过。部署放行、没有验过的情形有这几种：私有子网的默认路由指向中转网关或防火墙；两个私有子网走不同的 NAT 网关，或者出网地址不止一个；DHCP 选项里换了 DNS 解析器；收紧的网络 ACL。工具逐条核对什么、出网地址怎么定，细节在 `platform/network/README.md`。

### 为什么不支持没有 NAT 的 VPC

私有子网没有 `0.0.0.0/0` 的路由时，部署在 `network` 一步拒绝。这套环境有几处要出公网：数据问答的服务调你的模型网关；两台主机启动时从软件包的镜像源装东西，构建主机还要拉基础镜像；登录服务把登出通知发到控制台的公网地址；连 VPC 之外的数据库。只有接口端点、没有 NAT 的 VPC 这些都做不了。这是从代码读出来的，没有在这样的 VPC 上试过。

### VPC 的网段为什么不能碰 192.0.2.0/24

构建主机上有两个固定的地址，由此有两条拒绝。第一条：主机上 docker 的网桥钉在 `192.0.2.0/24`，这是文档用的网段，公网上不路由；VPC 里落在这一段的地址从构建主机上够不着，所以 VPC 的任何一个网段和它重叠，部署就拒绝。第二条：镜像构建用的文件服务绑在 `172.17.0.1` 上，由主机上一个单独的接口带着；构建主机所在的子网含有这个地址时，它是这个子网的路由器的地址，主机不能自己占，部署也拒绝。新建的 VPC 只会碰上第一条，读输入文件时就拒绝，这时什么都没建。已有的 VPC 两条都在 `network` 一步核对时拒绝，这时只建了地址栈；碰上第二条，换一个同可用区的私有子网，或者把两个公有子网的顺序倒过来给。VPC 用 `172.17.0.0/16` 里的网段不受影响，只要第一个私有子网不从 `172.17.0.0` 开始。

### 操作机为什么要 Ubuntu 24.04

部署命令要 Python 3.11 以上，Ubuntu 22.04 自带的是 3.10。安装第 2 步的 `--break-system-packages` 是 24.04 的 pip 装用户级包时要求带的。

### 账户里的前置不满足怎么办

| 现象 | 处理 |
|---|---|
| `CDKToolkit` 那一条报找不到栈 | 这个账户没做过 CDK 引导，敲表下面的两条。它们改的是整个账户共用的资源，敲的时候不要有别的 CDK 部署在跑 |
| Lambda 的未预留并发不到 20 | 在 Service Quotas 里提 Lambda 的并发配额，配额码 `L-B99A9384`，批下来再部署 |
| 部署命令在建第一个栈之前停下，说弹性 IP、VPC 或某个可用区的 NAT 网关配额不够 | 新建 VPC 的环境要 4 个弹性 IP、1 个 VPC，和区域列出的第一个可用区里 1 个 NAT 网关；装进已有的 VPC 时要 3 个弹性 IP，不占 VPC 和 NAT 网关的配额。新账户这三项的默认配额都是 5，NAT 网关按每个可用区算。NAT 网关的位置不能选，命令说的就是它要落的那个可用区。到 Service Quotas 提弹性 IP（配额码 `L-0263D0A3`）、VPC（`L-F678F1CE`）或每个可用区的 NAT 网关（`L-FE5A380F`）的配额，批下来再重敲部署命令；NAT 网关的那一项也可以改成装进已有的 VPC |
| 它说 CloudWatch Logs 的资源策略满了 | 这一项上限是 10，不能提。用 `aws logs describe-resource-policies --profile lpcoa --region cn-northwest-1` 列出来，策略的名字里带着建它的环境或服务。请它的所有者确认不再用，用 `aws logs delete-resource-policy --profile lpcoa --region cn-northwest-1 --policy-name <策略名>` 删掉一条 |
| 它说 `LPCOA_VPC_CIDR` 与账户里已有的 VPC 的网段重叠 | 新建的 VPC 默认用 `10.1.0.0/16`，账户里已经有 VPC 占着这一段。在 `~/lpcoa/v3/up.env` 里去掉 `LPCOA_VPC_CIDR` 那一行行首的 `#`，换一个不和它列出的网段重叠的私有地址段，/16 到 /22，再部署 |

`<账户号>` 是安装第 3 步打印的那个：

```sh
sudo apt-get install -y nodejs npm
npx --yes aws-cdk@2.1127.0 bootstrap aws://<账户号>/cn-northwest-1 --profile lpcoa
```

### 账户不允许发放 AdministratorAccess 怎么办

改挂仓库里 `integration/deploy/iam/` 下的策略文件。`lpcoa-deploy-1.json` 和 `lpcoa-deploy-2.json` 是安装和升级要的最小权限，`lpcoa-uninstall-1.json` 是卸载另外要的，都由仓库里的工具从部署工具的代码和模板算出。用这组策略从零装过，新建 VPC 和装进已有的 VPC 各一次，部署命令没有一次调用被拒。升级用它做过一次，升级命令没有一次调用被拒。卸载用它在一套新建 VPC 的环境上做过一次，查出的缺口补进了 `lpcoa-uninstall-1.json`，补上之后重做了没做成的几步，没有一次调用被拒；用补好的文件从头卸一次没有做过。验收工具另要一份 `lpcoa-acceptance-1.json`，验收之前加挂、验完摘掉，用法见 [`integration/acceptance/README.md`](../../integration/acceptance/README.md) 的“凭证和权限”。每个动作用在哪一步、哪些只能放在全部资源上，见 [`integration/deploy/iam/README.md`](../../integration/deploy/iam/README.md)。文件里的 `COA_PREFIX` 和 `ENV_NAME` 是占位，`sed` 把它们换成资源前缀和环境名。账户管理员在仓库目录里敲，建一个只用来部署的 IAM 用户 `lpcoa-v3-deploy`，把两份策略挂上。`<账户号>` 是这个账户的 12 位账户号，最后一条打印的访问密钥和私有密钥就是安装第 3 步要填的：

```sh
mkdir -p ~/lpcoa/v3/iam
sed -e 's/COA_PREFIX/coa3/g' -e 's/ENV_NAME/v3/g' integration/deploy/iam/lpcoa-deploy-1.json > ~/lpcoa/v3/iam/lpcoa-deploy-1.json
sed -e 's/COA_PREFIX/coa3/g' -e 's/ENV_NAME/v3/g' integration/deploy/iam/lpcoa-deploy-2.json > ~/lpcoa/v3/iam/lpcoa-deploy-2.json
aws iam create-user --profile lpcoa-admin --region cn-northwest-1 --user-name lpcoa-v3-deploy
aws iam create-policy --profile lpcoa-admin --region cn-northwest-1 --policy-name lpcoa-v3-deploy-1 --policy-document file://~/lpcoa/v3/iam/lpcoa-deploy-1.json
aws iam create-policy --profile lpcoa-admin --region cn-northwest-1 --policy-name lpcoa-v3-deploy-2 --policy-document file://~/lpcoa/v3/iam/lpcoa-deploy-2.json
aws iam attach-user-policy --profile lpcoa-admin --region cn-northwest-1 --user-name lpcoa-v3-deploy --policy-arn arn:aws-cn:iam::<账户号>:policy/lpcoa-v3-deploy-1
aws iam attach-user-policy --profile lpcoa-admin --region cn-northwest-1 --user-name lpcoa-v3-deploy --policy-arn arn:aws-cn:iam::<账户号>:policy/lpcoa-v3-deploy-2
aws iam create-access-key --profile lpcoa-admin --region cn-northwest-1 --user-name lpcoa-v3-deploy
```

这组策略不含建 CDK 引导栈和提配额的权限：[账户里的前置不满足怎么办](#账户里的前置不满足怎么办)里建引导栈的两条由管理员敲，`--profile` 换成 `lpcoa-admin`，Service Quotas 里的申请也由管理员做。卸载之前，管理员把卸载的那一份也挂上：

```sh
sed -e 's/COA_PREFIX/coa3/g' -e 's/ENV_NAME/v3/g' integration/deploy/iam/lpcoa-uninstall-1.json > ~/lpcoa/v3/iam/lpcoa-uninstall-1.json
aws iam create-policy --profile lpcoa-admin --region cn-northwest-1 --policy-name lpcoa-v3-uninstall-1 --policy-document file://~/lpcoa/v3/iam/lpcoa-uninstall-1.json
aws iam attach-user-policy --profile lpcoa-admin --region cn-northwest-1 --user-name lpcoa-v3-deploy --policy-arn arn:aws-cn:iam::<账户号>:policy/lpcoa-v3-uninstall-1
```

### 怎么确认 AgentCore 在这个账户里能用

敲下面这条，它只读。打印一个数就是能用，这个数是账户里现有的 AgentCore 运行时的个数。它报错时，Bedrock AgentCore 在这个账户的宁夏区域不能用，联系 AWS 开通，开通后再部署。

```sh
aws bedrock-agentcore-control list-agent-runtimes --profile lpcoa --region cn-northwest-1 --query 'length(agentRuntimes)'
```

### 部署每一步要多久

`up --plan` 给的时间是不出错 2 小时到 2 小时 15 分。两次从零部署实测，全部步骤加起来是 95 分钟和 130 分钟，耗时在 30 秒以上的步骤如下，其余每步不到 35 秒。这两个总数不含 `network` 这一步：新建 VPC 实测 4 分 50 秒，其中建栈 2 分 22 秒；装进已有的 VPC 时它的核对实测 42 秒。`buildhost`、`host-setup`、`coa-diff`、`coa-phase-1`、`launchpad-apply` 另量过两次，都在表里的范围之内，或只多一分钟上下。`build-inputs-upload` 取决于操作机的上行，慢的线路上用过 18 分钟；同一个账户里同时装两套时，`coa-phase-2` 用过 69 分钟。

| 步骤 | 做什么 | 耗时 |
|---|---|---|
| `addresses` | 地址栈 | 79 秒 |
| `engine-artifact` | 在操作机上交叉编译策略引擎 | 73 秒到 2 分 21 秒 |
| `buildhost` | 构建主机栈 | 4 分 9 秒到 4 分 11 秒 |
| `build-inputs-upload` | 下载三个构建输入，校验，放进制品桶 | 1 分 20 秒到 3 分 54 秒 |
| `send-bundle` | 把标签的代码包（63 MB）送进制品桶 | 2 到 6 分钟 |
| `host-setup` | 构建主机装工具链和依赖 | 3 分 35 秒到 3 分 38 秒 |
| `coa-diff` | COA 的只读差异 | 4 分 48 秒到 5 分 49 秒 |
| `coa-phase-1` | 网络、身份源和入口 | 18 到 31 分钟 |
| `launchpad-apply` | 控制台的四个栈和主机首次启动 | 33 到 45 分钟，实测到过 61 分钟（同一个账户里同时在升级另一套环境；另一次 56 分钟，主机自己建三个支撑栈用了约 49 分钟，同时阶段二也在建搜索域），线路慢时也会更久 |
| `coa-phase-2` | 数据语义层的全部服务 | 从启动到结束 43 到 63 分钟，大部分与上一步重叠 |
| `protect-2` | 打开表和数据库的删除保护并读回 | 3 分 8 秒到 3 分 47 秒 |
| `service-policy-verify` | 验证专用运行时的资源策略挡住了别人 | 86 到 89 秒 |

要看现在做到哪一步、那一步是不是还在进行中，另开一个终端敲：

```sh
integration/deploy/lpcoa-deploy status --work ~/lpcoa/v3 --tag v$(cat VERSION)
```

### 部署中途停下了怎么接着做

只读的核对不过、调用超时、要人确认，部署命令都停，并在末尾写明原因和接着做的命令。它不重试、不回滚、不解除保护、不删除，已经建好的都留着。处理完原因，把安装第 6 步的那条 `nohup setsid … up …` 原样再敲一遍，它从停的那一步接着做。处理之前不要删栈、不要重启服务、不要换一个工作目录重来。原因写在日志 `~/lpcoa/v3/up.log` 的最后一段。停下时构建主机开着、在计费，当天不接着做就[把它关掉](#命令停在半路构建主机怎么关)。按它写的原因处理：

| 它说 | 处理 |
|---|---|
| 调用超时，或者操作机断过网 | 不用处理，原样再敲。断网期间主机上的作业照常在跑，重敲是接着看同一个作业 |
| 一开头就以退出码 2 拒绝运行，检出不在标签上 | 回到仓库目录敲 `git checkout v<版本>`，用 `git status` 确认检出是干净的 |
| 输入文件里还有没填的 `<…>` | 它逐项列出缺哪个，照安装第 4 步填上 |
| 第二步就停，缺密钥或类型不对 | 安装第 5 步没做完，它一次说完缺哪几样 |
| 第二步就停，撞名 | 账户里已经有这个前缀或环境名的资源，而工作目录里没有它们是这次部署建的记录。那些资源是你上次建到一半的，就用回上次的工作目录。不是，就换一组前缀和环境名，用一个新的工作目录从安装第 4 步重做 |
| 配额不够，或者网段重叠 | 见[账户里的前置不满足怎么办](#账户里的前置不满足怎么办) |
| 停在 `network`，逐条列出你给的 VPC 哪里不满足 | 照[装进已有的 VPC 要满足什么](#装进已有的-vpc-要满足什么)补齐，原样再敲。这时地址栈已经建好、在计费 |
| 一个栈没建成、已经回滚，它叫你删掉这个失败的栈 | 先读栈的事件找到原因。删它要 `cloudformation:DeleteStack`，[最小权限的两份部署策略](#账户不允许发放-administratoraccess-怎么办)里没有：加挂卸载的那一份再删，或者由账户管理员删。删了之后原样再敲 |
| COA 的两个阶段之一停下，输出里有 `already exists in the 'cdk-…-container-assets-…' repository and cannot be overwritten because the tag is immutable` | 同一个账户里另一套环境同时在装同一个版本，两边发布了同一个镜像。命令遇到这句话会自己把这一步重做一次；它仍然停下时，原样再敲 |
| 停在 `snapshot-phase-1` 或 `snapshot-after` | 见[停在快照比对](#停在快照比对说账户里原有的东西变了怎么办) |
| 这套环境上另有一次运行还没有结束 | 那次运行还在跑就等它做完。在敲那次运行的机器上 `pgrep -f lpcoa-deploy` 没有输出，它就不在跑了，照提示的编号带 `--break-lock` 重敲 |

原因不是上面几种，或者照它写的做了、重敲仍停在同一步时，不要删栈，[带着这几样](#提问时带上什么)到 issue 页问。维护者发了修好的新版本后，把检出切过去，把上一个标签编译出来的引擎制品挪出仓库，再带 `--continue-from` 说明是从哪个版本接过来的：

```sh
git fetch --tags && git checkout v<新版本>
mkdir -p ~/lpcoa/v3/old-engine && mv launchpad/policy-engine/dist/* ~/lpcoa/v3/old-engine/
nohup setsid integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 --profile lpcoa \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --continue-from v<原来的版本> > ~/lpcoa/v3/up.log 2>&1 &
```

新版本在开始之前有一次性步骤时，这条命令先停在开始那一关，那时什么都还没有动。照它列的条目做完，带上它给的确认再敲。

### 停在快照比对，说账户里原有的东西变了怎么办

部署在 `snapshot-phase-1` 和 `snapshot-after` 两步、升级在 `snapshot-after` 一步，拿账户现在的样子和命令开始前拍的快照比。别的环境的栈、网关、运行时、工作负载身份、弹性 IP，账户共用的数据湖管理员名单和日志资源策略在这期间有变化，它就停，要你确认不是这次部署改的。账户里有别的环境在活动时，从零部署在这两步各停一次。停下时它说“与部署前的快照比，有要人看的差异”，下面一行一项，写成 `原有的变了：gateways 的 <别的环境的网关>（updated_at …）`、`原有的没了：runtimes 的 <别的环境的一个运行时>` 或 `多出来、归不到这套环境名下：stacks 的 <另一套环境的栈>` 这样。同一个账户里两套同时装时，停下的每一行都是最后一种。

在 CloudTrail 里按事件名查清每一项是谁改的。网关变了查 `UpdateGateway`，网关没了查 `DeleteGateway`，运行时变了查 `UpdateAgentRuntime`，运行时没了查 `DeleteAgentRuntime`，工作负载身份没了查 `DeleteWorkloadIdentity`，栈变了查 `UpdateStack`，栈没了查 `DeleteStack`，弹性 IP 变了或没了查 `AssociateAddress`、`DisassociateAddress`、`ReleaseAddress`，数据湖管理员的名单变了查 `PutDataLakeSettings`，日志的资源策略变了查 `PutResourcePolicy`、`DeleteResourcePolicy`。多出来的：栈查 `CreateStack` 和 CDK 用的 `CreateChangeSet`，弹性 IP 查 `AllocateAddress`，VPC 查 `CreateVpc`，网关查 `CreateGateway`。一次查一个事件名，时间对得上的那一条就是这一项。`--start-time` 填你敲部署命令的时刻，用 UTC，写成下面这个样子：

```sh
aws cloudtrail lookup-events --profile lpcoa --region cn-northwest-1 --lookup-attributes AttributeKey=EventName,AttributeValue=UpdateGateway --start-time 2026-12-03T08:00:00Z --query 'Events[].[EventTime,Username]' --output text
```

第二列是调用者。是一个人的名字，就去问那个人。是一个 `i-` 开头的实例 ID，就是某套环境的主机在改，拿它和你这套环境的两台主机对一下，它们的实例 ID 用[怎么登录构建主机和控制台主机](#怎么登录构建主机和控制台主机)里的前两条查，控制台主机还没建时第二条报找不到栈。

调用者不是你、也不是这两台主机，就不是这次部署改的。在原来的命令末尾加上放行的两个选项再敲，理由连同你的身份、时间和当时的差异一起记进部署记录：

```sh
integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 --tag v$(cat VERSION) --work ~/lpcoa/v3 --profile lpcoa --override snapshot-phase-1 --reason "三处变化都是另一套环境的控制台主机在这期间做的，CloudTrail 里查过"
```

一次放行只管一步。`snapshot-phase-1` 放行过，到了 `snapshot-after` 看到同样的差异它还会再停，再放行一次，步骤名换成 `snapshot-after`。升级时把命令里的 `up` 换成 `upgrade`。放行只对只读的核对有效，并且只能放行上一次停下的那一步。调用者是你自己，或者是你这套环境的主机，就是部署碰了别人的东西。不要放行，把停下时屏幕上的那一段和这条查询的结果[带去问](#提问时带上什么)。

### 安装时别的现象

| 现象 | 处理 |
|---|---|
| 部署的日志很久没有新行 | COA 第二阶段头一次要冷构建六个镜像，整个阶段 63 分钟，下大文件时日志没有新行。用[上面的 `status`](#部署每一步要多久) 看这一步是不是“进行中” |
| 日志说 `data-smoke` 和 `interceptor-smoke` 跳过了 | 不用处理。通道冒烟 `channel-smoke` 是做了的，跳过的这两步是读数据的冒烟，要一个已经开放给 Agent 的数据域，部署那时还没有。跳过不影响以后的升级，读数据照[交给别人用之前验收什么](#交给别人用之前验收什么)的第 4 条验。专用服务这时已经只认加密的令牌，第 4 条那一问也就验了加密的路 |
| 探测模型提供方，状态不是“可达” | 探测是从控制台主机发出去的。核对两样：地址是公网可达的 https，密钥没有填错 |
| 第一个 Agent 构建失败 | 在它的详情页看失败那一阶段的日志，再在这个 Agent 的页面上点“保存并重新部署”。第二次还失败，[带着日志去问](#提问时带上什么) |
| 对话时报模型错误 | 回“配置中心”的“模型”对那个模型点“探测” |

## 登录和账户

### 浏览器说证书不受信任怎么办

这台电脑没有导入这套环境的 CA 证书，或者导入之后没有重开浏览器。照安装第 7 步导入 `entry-ca.pem`。Firefox 在设置里搜“证书”，在“证书颁发机构”里导入。Linux 上的 Chrome 在设置里搜“证书”，在“管理证书”的“授权机构”里导入。控制台和登录页的证书是同一个 CA 签的，导入一次两边都不再告警。

别的用户从 `https://<控制台的地址>:8443/downloads/coa-entry-ca.pem` 自己下载证书。那次下载走的是一条浏览器还不信任的连接，所以你要把指纹经别的渠道发给他们。两边的指纹一致他们再导入。你用下面两条取指纹。macOS 和 Linux 的用户对下载的文件敲第一条，比 SHA-256 的那一个。Windows 的用户把下载的文件改名成 `.crt` 双击，在“详细信息”页看“指纹”，它和第二条打印的 SHA-1 指纹相同：

```sh
openssl x509 -in ~/lpcoa/v3/entry-ca.pem -noout -fingerprint -sha256
openssl x509 -in ~/lpcoa/v3/entry-ca.pem -noout -fingerprint -sha1
```

以前正常、某一天所有人同时开始告警，是服务器证书到期了，照[证书什么时候到期，怎么续期](#证书什么时候到期怎么续期)做。

### 忘了密码怎么办

统一登录没有自助找回，由你在操作机上重置。重置出来的都是临时密码，登录后必须改。改过之后密钥对象里留着的那个值就无效了，当前的密码任何人都取不出来，再忘了就照下面再重置一次。

第一个管理员 `admin` 忘了密码时，第一条往密钥对象 `coa3-v3-idp/initial-admin-password` 放一个新的随机值，第二条让身份源的管理函数把 `admin` 的密码重置成这个值：

```sh
aws secretsmanager put-secret-value --profile lpcoa --region cn-northwest-1 --secret-id coa3-v3-idp/initial-admin-password \
  --secret-string "$(openssl rand -base64 18)" --query VersionId --output text
aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"initialize","resetAdminPassword":true}' /dev/stdout
```

第二条打印的内容里没有 `"FunctionError"` 就是做成了。然后到 AWS 控制台的 Secrets Manager 里打开这个对象看新值，用它登录，按提示换成自己的密码。

普通用户忘了密码时敲下面这条，`<登录名>` 换成那个人的登录名。登录名先在“配置中心”的“用户”里核对：敲错了，这一条会新建一个账户。它生成一个新的临时密码，存进密钥对象 `coa3-v3-idp/users/<登录名>`，打印的内容里 `"passwordSecretName"` 是这个对象的名字。到 AWS 控制台的 Secrets Manager 里打开它，把值当面或经电话交给本人。

```sh
aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"add-user","username":"<登录名>","resetPassword":true}' /dev/stdout
```

重置只换密码，不启用账户。打印的内容里 `"enabled": false` 说明这个账户在统一登录里是停用的：新密码登录不了，控制台、数据服务和命令行客户端都进不去。停用的账户只有下面这一条能启用，重置密码、再开一次户、加用户组、重新部署和升级都不会启用它。要让这个人重新进得去，敲这一条，再到“配置中心”的“用户”里把他那一行启用，两处都启用了才进得去。第一个管理员 `admin` 也一样：重置它的那一条打印的内容里 `"adminEnabled": false` 说明它是停用的，这一条的 `<登录名>` 换成 `admin`：

```sh
aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"enable-user","username":"<登录名>"}' /dev/stdout
```

内置管理员 `local-admin` 的密码不在统一登录里，见下一条。

### 统一登录出故障时怎么进控制台

在浏览器里打开 `<控制台地址>/?auth=local`，就是控制台地址后面加上 `/?auth=local`。打开的是“内置管理员应急登录”，它不经过统一登录，只给运维用。平时打开控制台看不到它；统一登录连不上时，控制台的提示页上有它的链接。这台电脑的浏览器打不开统一登录的地址时（CA 证书没导入、网络不通），每次打开控制台看到的都是浏览器自己的错误页，控制台显示不了提示，这时也直接打开这个地址。账户名 `local-admin`，密码是安装第 5 步随机生成、存在参数库里的那一个。它只在统一登录出故障时用，进去之后看不了数据页面。用下面第一条读出密码。应急登录返回 429 时，是公网入口上的登录被限速了，所有经公网入口来的人算同一个来源。这时从操作机走控制台主机的直连入口，它只对输入文件里填的出口地址开放：第二条打印控制台主机的地址，在浏览器里打开 `https://<这个地址>:8443/?auth=local`。

```sh
aws ssm get-parameter --profile lpcoa --region cn-northwest-1 --name launchpad-console-password-v3 --with-decryption --query Parameter.Value --output text
integration/deploy/lpcoa-deploy inputs show --coa-prefix coa3 --env v3 --profile lpcoa --values | grep SCL_LAUNCHPAD_HOST_ADDRESS
```

### 怎么给别人开账户

别人打开控制台地址，会直接到统一登录的登录页。他们在这一页上点“申请账户”，填登录名、密码和邮箱。你在“配置中心”的“用户”里看到申请，批准之后他们才能登录。新批准的账户是业务用户，能对话、能用别人建好的 Agent。建 Agent 和别的管理权限，由你在同一页上逐项开。

要让一个业务的人自己建数据域、管自己建的，又不把所有人的数据域交给他：批准他的申请时，在对话框最下面的“数据服务”里勾上“自建数据域”；已经批准的账户，在“用户”里点开他，同一栏里勾。勾上之后他是数据服务里的“数据域创建者”：建的人就是那个数据域的所有者，所有者能做的他在自己的数据域里都能做；别人的数据域他看不到、改不了，也不能给人授平台角色。一个人同时最多有 5 个自己建的数据域，要改这个数，或者授给一个用户组，从这个账户页上“数据服务里的角色”一栏的“全部持有人”进“数据服务的平台角色”，那里按登录名授。这一项记在数据服务里，勾它的人自己得是数据服务的平台管理员，`admin` 是。

一个人的全部权限在他的账户页上：有效期、控制台的各项权限，和“数据服务里的角色”：平台角色，以及他在每个数据域里的角色。授给他本人的和授给他所在用户组的都列在那里，后者标着来自哪个组。在这一栏里授予和撤销角色；把一个角色限制到某些表和列，在那个数据域自己的权限页做，每一行有链接。每个人在右上角账户菜单的“我的权限”里看自己的这些，管理员在“配置中心”的侧栏里找到这一页。

### 谁能申请账户，怎么把申请关掉

控制台和数据入口两个地址默认对全网开放，登录页上的“申请账户”默认开着。打得开登录页的人都能提交申请：填登录名、密码和邮箱，申请页没有验证码，也不验证邮箱。申请的人在管理员批准之前登录不了，不在任何用户组里，什么权限都没有；批准和拒绝都在“配置中心”的“用户”里做。等待批准的申请不限条数，没有人处理的申请也不会被删，一直等到管理员批准或拒绝。入口对申请限次：同一来源每小时 10 次，所有来源合计每小时 60 次。所以陌生人做得到的是一直提交，让“用户”里等着的申请越堆越多，一天最多 1,440 条；这些账户登录不了，登录和已有的账户不受影响。“用户”里的申请一页 50 条，写着一共多少条，可以按登录名查找；勾上一页再点“拒绝所选”，这一页一次拒绝。管理员要定期处理申请。不要陌生人申请，或者正在被人刷申请，就用下面这一条把申请关掉：

```sh
aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"set-applications","open":false}' /dev/stdout
```

打印的内容里有 `"open": false` 和 `"reason": "closed by an operator"` 就是关上了。不用重新部署：统一登录的申请页当时就打不开，登录页上的“申请账户”也当时就不再出现。控制台自己的登录页（退出登录之后看到的那一页）上的“申请账户”，一分钟之内不再出现。已经提交的申请还在“用户”里，照常批准或拒绝。升级和重新部署不会把它打开。要给人开账户时把 `false` 换成 `true` 再敲一次，申请批准之后再关上。

### 删除一个账户之后，他在数据服务里的权限还在吗

不在了。在“配置中心”的“用户”里删除一个账户时，他在数据服务里的角色和授权先全部收回（平台角色、每个数据域里的角色、带表名单和列限制的授权；授给用户组的不动），然后统一登录里的账户和控制台里的账户一起删除，页面提示收回了几条。登录名可以重新申请，重新申请到它的人只有批准时给他的东西。这个人是某个数据域唯一的所有者时删不掉：页面列出数据域的编号（在数据域页面的地址里），什么都不改，先由数据服务的平台管理员在那个数据域的权限页再加一位所有者，或者删掉它。数据服务暂时答不上来时账户不会删除，稍后再删一次。

批准一条申请时，这个登录名以前的账户留在数据服务里的授权也先收回，页面提示“这个登录名名下有 N 条以前留下的数据授权，已收回”。所以给一个还没有账户的人提前按登录名授权没有用，等他的账户批准之后再授。批准时问不到数据服务里的授权，页面说“操作失败：暂时问不到数据服务里的授权（数据服务正在更新或暂时不可用），什么都没有改动。请稍后再试。”，申请还在，稍后再批；升级期间数据服务的栈还没有更新完时看到的也是这一句。

要看还有没有记在已经没有账户的登录名或邮箱名下的授权，敲下面这一条，它只读，`"ownerless"` 是空的就是没有。列出来的 `"principal"` 是地址的，不要就把同一条命令的 `--payload` 换成 `'{"action":"delete-user","email":"<地址>"}'` 再敲一次：账户不存在时它只收回授权。不是地址的是账号编号，不会再发给别人，留着无妨。

```sh
aws lambda invoke --profile lpcoa --region cn-northwest-1 --function-name coa3-v3-idp-init \
  --cli-binary-format raw-in-base64-out \
  --payload '{"action":"list-ownerless-grants"}' /dev/stdout
```

## 升级

### 升级会中断多久，用户会碰到什么

升级不停机。下面几个时刻用户碰到错误，重试就好。这个版本动不动 COA、入口和身份源的镜像，写在[版本说明](release-notes.md)里它那一节的“会变的资源”：

| 什么时候 | 用户碰到什么 | 多久 |
|---|---|---|
| 每次升级，控制台主机更新到最后重启后端 | 控制台的接口不可用，正在流式输出的对话会断。打开着的页面在下一次切换页面时自动刷新一次 | 不到 15 秒 |
| COA 有改动的版本，第二阶段里问答服务和数据工具原地换镜像 | 换的那一刻正在进行的提问中断，换完后的第一次调用因为冷启动而慢 | 整个第二阶段实测 24 分钟，每个服务受影响的是其中换镜像的那一刻 |
| 入口的镜像变了的版本，入口的服务滚动更新 | 连在旧任务上的连接断一次，登录页报错时刷新。始终有一个健康的任务在服务 | 实测一次没有探到中断 |
| 身份源的镜像变了的版本，版本说明会写明 | 身份源只有一个任务，旧的停了新的才起。这段时间谁都登录不了，数据页面和 Agent 查数据报连不上，新任务起来后恢复，已经登录控制台的人不用重新登录 | 实测 86 到 112 秒 |

不受影响的是已经部署的 Agent 的运行时、统一登录里的账户和会话、所有数据。有 Agent 的发布或修复在跑时，控制台主机的更新拒绝开始，等它跑完再重敲。

### 差异里会看到什么

差异文件是 `~/lpcoa/v3/logs/v<新版本>/coa-diff.log`。它末尾“删除、替换”那一段里，行首是 `[-] AWS::…` 或 `[~] AWS::…` 的是资源一级的删除和替换，一行一个资源。前面带 `├─`、`└─` 的是属性一级的改动，占这一段的大多数：实测一次升级里这一段 188 行，资源一级的 13 行。

三类资源一级的行是正常的，不带数据：

- `AWS::ECS::TaskDefinition` 的替换。任务定义的镜像或配置变了，出一个新修订。
- 接口栈里 `AWS::ApiGateway::Deployment` 删一个、建一个。接口定义变了的版本都有。
- 接口栈里 `AWS::Lambda::Permission` 的替换。新版本加了函数时，排在它后面的权限跟着换。

函数、运行时、自定义资源和表是原地修改，行首是 `[~]`，不带 `replace`。属性一级的行里有两处每次都出现，COA 一行代码没改也一样。一处是授权栈里预置角色的那个自定义资源，是一长串 `ROLE#…` 的删除和新增。另一处是入口站点的部署资源：`Source` 开头的四个属性各少一项，另有一行 `[~] Prune`。读差异时要上传的那个文件包还没有构建，合成出来的模板里没有它；部署时先构建再合成，站点桶里的文件不会被去掉。在构建过的检出里读差异，这一处是两个 `.zip` 的名字换了。

### 差异里有版本说明没写的删除或替换怎么办

不要确认，到仓库的 issue 页把那几行贴出来问。下面任何一条出现而版本说明里没有写，都算：

- 身份源的数据库、图数据库集群、搜索域、任何一张表或桶被替换或删除；
- 负载均衡、弹性地址、证书或 CA 的资源有变化；
- 运行时显示为替换，而不是原地更新；
- 名字里带 `mcp_svc` 的那个专用运行时整项消失；
- [三类正常的替换](#差异里会看到什么)之外的资源一级的删除或替换。

停在这一关时环境还是旧版本，照常能用。等回音时[把构建主机关掉](#命令停在半路构建主机怎么关)，以后敲确认的那一条时它自己把构建主机开起来。决定不升这个版本时就停在这里，等更新的版本出来，照[升级中途停下了怎么办](#升级中途停下了怎么办)带 `--supersede` 直接升到那一个。

### 升级命令停在别的关口，列出几条要我做的事

有的版本另有只做一次的事，比如升级前清点一项数据、升完跑一次检查。这些事写成一份清单随版本发出来，升级命令在四个地方核对它：开始之前，更新 COA 之前，更新控制台之前，全部做完之后。更新 COA 之前的这一关和读差异是同一关。

哪一关有没确认的条目，命令就停在那一关，逐条写明做什么、为什么、怎么做、谁来确认，最后一行是做完之后要加的 `--confirm <版本>:<条目>`。照着做完，把它给的那一段加到命令末尾再敲。确认过的它记在工作目录里，下次不用再给。一次可以给几个 `--confirm`。确认不能预先给，那一关停下、说过它问的是什么之后，带的确认才算数。开始那一关的条目，有的要你改参数库里的部署输入，比如去掉这一版不再有的项、写进核对要用的账户。照条目做，值要先记下来的它会写明。改完带上确认再敲，升级用的就是改过之后的输入。过了开始那一关不要再改部署输入，改了命令会停在读输入那一步，改回去才接着做。

### 版本说明要求更新主机栈时怎么做

平时的升级不动控制台主机的 CloudFormation 栈，只更新主机上的代码，主机栈的模板停在首次部署时的版本。版本说明写明“主机栈要更新”时，升级命令停在对应的关口提醒你。在操作机上用部署时留在工作目录里的那一对文件做这一步，做完把它给的 `--confirm` 加到升级命令末尾再敲：

```sh
cd launchpad/backend
uv sync --frozen
uv run python ../scripts/host_stack_update.py plan --config ~/lpcoa/v3/deploy-cn.json --state ~/lpcoa/v3/launchpad-deployment.json --stack host --current-template
uv run python ../scripts/host_stack_update.py apply --config ~/lpcoa/v3/deploy-cn.json --state ~/lpcoa/v3/launchpad-deployment.json --stack host --current-template
cd ../..
```

这个脚本用 `deploy-cn.json` 里记着的 AWS 配置名，就是部署时 `--profile` 给的，不用另给凭证和区域。`plan` 只生成变更集给你读，不执行。逐行读它，里面只有版本说明里写的那几项时再敲 `apply`。模板新要的参数用 `--set 名字=值` 给，给什么写在那个版本的版本说明里。

`apply` 的退出码：0 是做完了或没有变化，1 是变更集被它拒绝，2 是还没建变更集就拒绝，3 是执行了但失败、已经回滚到更新之前。它让所有参数沿用原值，拒绝任何会替换实例的变更，做完读回核对实例没变、终止保护还开着。不要绕过它直接用 `aws cloudformation` 更新主机栈。

有两种情形脚本停下来要你多给一个选项，它的输出里写着是哪一种。选项加在 `plan` 和 `apply` 两条上，从 `plan` 重新敲：

- 变更集里实例只有首启脚本变了。CloudFormation 把它标成“有条件的替换”，实际是停机、换上新的首启脚本、再开机，实例和数据卷不变，控制台中断，实测 33 到 52 秒。加 `--allow-instance-change` 表示你知道会停机。
- 模板要建的一条内联策略，主机角色上已经有同名的。CloudFormation 不接管它，照做会整次回滚。脚本比出两条策略逐字相同时，在输出里给出要加的 `--replace-role-policy <逻辑名>`，加上再敲，由它先删后建。

栈上一次更新失败并回滚过时，脚本照常接受。版本说明要你用 `--owned-network` 把自己建过网络的主机栈换到按 ID 接收网络的模板时，主机地址是栈自己持有的弹性 IP 的那种主机栈，执行的时候栈事件里还有一条 `ElasticIp` 的原地更新，`plan` 的两种读法都不列它：它只少了一个指向已经离开栈的网关挂接的依赖，地址、分配号和关联都不变。

### 停在权限核对，说有文件其他用户读不了怎么办

COA 部署之前有一道核对，要发布的镜像和代码包里不能有权限是 0600 的文件。停在这里时照核对的输出里写的做：[登录构建主机](#怎么登录构建主机和控制台主机)，敲 `sudo -i`，进 `/opt/lpcoa/src/<新版本的提交号>/coa`，再跑一次 `scripts/cn-inregion-setup.sh`，然后回操作机把升级命令重敲一遍。

### 升级中途停下了怎么办

升级命令失败就停，不重试、不回滚、不解除任何保护。最后几行写着停在第几步、为什么、全部输出存在哪。处理完原因，把同一条命令再敲一遍，通过的步骤它跳过，从停下的那一步接着做。停下时构建主机开着、在计费，当天不接着做就[把它关掉](#命令停在半路构建主机怎么关)。要知道做到哪了，敲 `integration/deploy/lpcoa-deploy status --work ~/lpcoa/v3 --tag v$(cat VERSION)`。

操作机断网、终端被关时，两个阶段和控制台主机更新照常在主机上跑。再敲同一条命令是接着看同一个作业，不会起第二个。停在最后的快照比对 `snapshot-after` 时，照[停在快照比对](#停在快照比对说账户里原有的东西变了怎么办)那一条查和放行。

上一次升级没做完又出了更新的版本时，直接用新标签升级会被拒绝，因为参数库里记着另一个标签的升级还在进行中。在新标签的命令末尾加 `--supersede v<没做完的那个版本>` 越过它。新版本的差异关口要重新确认，上一次的确认不带过来。升级不读 `launchpad/policy-engine/dist`，换标签时不用挪它。

某一步命令做不了、由你手工做完时，在升级命令末尾加 `--plan`，它打出每一步的命令原文和在哪台机器上做，照它做。做完之后重敲时加 `--done-by-hand <步骤名> --reason "<做了什么、为什么>"`。这一步它不再执行，记下是谁和为什么，后面的核对照常做，手工做得对不对由它们判断。

### 升级之后能退回旧版本吗

升级命令不回退，目标标签比现在部署的旧，它拒绝。升级出了问题，等修好的新版本往前升。某个版本能退时，退法写在那个版本的版本说明的“回退”一小节里。那里没写的不要自己试，尤其不要只把统一登录那一半退回去。发布的标签不会移动，修了就发新版本号。同一个标签换了提交时，两处会拒绝：在升级到这个标签时用过的那个工作目录里，升级命令拒绝；主机上已经有这个标签时，主机拒绝。从零安装之后没有升级过的环境，换一个新的工作目录加 `--redo` 时这两处都拦不住，所以只从发布的标签检出。

## 卸载

### 怎么把一套环境卸干净

照[卸载](uninstall.md)那一篇从头做到尾，它把控制台、构建主机、COA、部署新建的 VPC、三个公网地址和数据全部删掉，最后用清点和快照比对确认账户里没有留下这套环境的东西。环境装在你给的 VPC 里时，那个 VPC 原样留着。卸载不可恢复，动手之前取得环境所有者的同意。

### 每个组件各有一个 VPC 的环境怎么卸

更早的版本装出来的环境里，数据服务、构建主机、控制台主机各有一个 VPC，在栈 `coa3-v3-network`、`lpcoa-v3-buildhost`、`launchpad-cn-ec2-v3` 里，没有栈 `lpcoa-v3-vpc`。卸载第 1 步那条只读命令的栈名换成 `coa3-v3-network`，打印一个 `vpc-` 开头的 ID，就是这种环境。先照[升级](upgrade.md)把它升到这份检出的版本，再照卸载一篇做，差三处：第 6 步不敲第五行；跳过第 7 步；三个 VPC 随各自的栈删掉。

升级时照版本说明转换过主机栈的，控制台主机原来的 VPC 和另外 12 个网络资源离开了主机栈，不属于任何栈。卸载第 4 步删掉主机栈之后它们还在，没有脚本删它们，由你删。它们的 ID 记在工作目录的 `launchpad-deployment.json` 里，第一条打印出来。能带标签的七个，各用第二条读一遍，打印的是 `launchpad-cn-ec2-v3` 才删。然后按下面的先后删：端点，三个子网（子网和路由表的关联随子网删掉），公有路由表上的默认路由，两个路由表，网关先分离再删，最后删 VPC。删 VPC 报错时，VPC 里还有网卡，[带着报错去问](#提问时带上什么)。

```sh
jq .network_left_behind ~/lpcoa/v3/launchpad-deployment.json
aws ec2 describe-tags --profile lpcoa --region cn-northwest-1 --filters "Name=resource-id,Values=<ID>" "Name=key,Values=aws:cloudformation:stack-name" --query "Tags[].Value" --output text
aws ec2 delete-vpc-endpoints --profile lpcoa --region cn-northwest-1 --vpc-endpoint-ids <PolicyS3GatewayEndpoint 的 ID>
aws ec2 delete-subnet --profile lpcoa --region cn-northwest-1 --subnet-id <三个子网的 ID，逐个>
aws ec2 delete-route --profile lpcoa --region cn-northwest-1 --route-table-id <PublicRouteTable 的 ID> --destination-cidr-block 0.0.0.0/0
aws ec2 delete-route-table --profile lpcoa --region cn-northwest-1 --route-table-id <两个路由表的 ID，逐个>
aws ec2 detach-internet-gateway --profile lpcoa --region cn-northwest-1 --internet-gateway-id <InternetGateway 的 ID> --vpc-id <Vpc 的 ID>
aws ec2 delete-internet-gateway --profile lpcoa --region cn-northwest-1 --internet-gateway-id <InternetGateway 的 ID>
aws ec2 delete-vpc --profile lpcoa --region cn-northwest-1 --vpc-id <Vpc 的 ID>
```

### teardown.py 以退出码 1 结束，说拦截器的网卡还在

末尾是 `network interface(s) of the policy interceptor are still there`。策略拦截器这个 Lambda 函数删掉后，它的网卡由 Lambda 放掉。脚本等 20 分钟，放掉了却没删的由它删，网卡还在时它不动拦截器的角色和主机栈。列出这些网卡：

```sh
aws ec2 describe-network-interfaces --profile lpcoa --region cn-northwest-1 \
  --filters "Name=description,Values=AWS Lambda VPC ENI-launchpad-policy-interceptor-v3*" \
  --query "NetworkInterfaces[].[NetworkInterfaceId,Status]" --output text
```

状态是 `in-use` 的，Lambda 还没放，等 20 分钟把卸载第 4 步里 `teardown.py … --yes` 那一条原样再敲。状态是 `available` 的，用下面这条逐个删掉，再把那一条原样再敲：

```sh
aws ec2 delete-network-interface --profile lpcoa --region cn-northwest-1 --network-interface-id <网卡的 ID>
```

它以退出码 1 结束而原因是别的时，末尾列出了没做成的步骤和原因，处理之后原样再敲，已经删掉的它跳过。

### destroy.sh 没有以 0 结束

| 退出码或现象 | 处理 |
|---|---|
| 退出码 2 | 有栈还开着终止保护，卸载第 3 步没有做完。回去做完再跑 |
| 退出码 1，末尾说联邦目录或授权没删掉 | 见[下一条](#destroysh-说联邦目录删不掉) |
| 退出码 3 | AgentCore 还占着运行时的网卡。运行时删掉之后平台放掉它们，官方说最长 8 小时，实测见过一个多小时的，也见过略超过 8 小时的。这时数据服务自己持续计费的资源都已经删掉；VPC 是部署新建的，它的 NAT 网关、接口端点和弹性 IP 一直计费到卸载第 7、8 步删掉 VPC 栈和地址栈。隔一小时原样再跑一次，直到退出码 0 |
| 退出码 1，前面说 `Security group sg-… was made for one of this deployment's stacks, which is gone. Not deleted:` | 这是这套环境的栈建的安全组，那个栈已经删了，安全组还在。下一行说 VPC 不知道时，运行命令前加上 `SCL_VPC_ID=<VPC 的 ID>`（卸载第 1 步记下的那个）再跑；说它不在这套环境的 VPC 里时，不要删它，查清它是谁的 |
| 退出码 1，末尾说 `GuardDuty Runtime Monitoring left`，后面是 `Not deleting them:` 和原因 | VPC 里还有这套环境之外的网卡，比如构建主机栈还没删（卸载第 5 步）。照它写的原因处理，等 VPC 里没有别的网卡了，照它打印的那一行再跑 |
| 其他退出码，栈停在 `DELETE_FAILED`，事件里说表删不掉 | 表的删除保护还开着。脚本末尾列出了表名，用 `aws dynamodb update-table --profile lpcoa --region cn-northwest-1 --table-name <表名> --no-deletion-protection-enabled` 逐张关掉，再原样跑 |

### destroy.sh 说联邦目录删不掉

每登记一个数据库类型的数据源，数据服务就建一个联邦目录、一条 Lake Formation 登记和一个 Glue 连接。Lake Formation 只让创建者删这个目录，创建者是数据服务里 `coa3-v3-sources-federation-provisioner` 这个函数的角色。脚本在第 5/7 步调用这个函数去删，再让它撤掉它在你的 Glue 库上发给查询角色的授权。

末尾是 `Stopping before any stack is deleted` 时，函数还在，有一项没做成，脚本一个栈都没删。这时表的删除保护已经关掉，各数据域的查询服务已经删掉，查询角色在你的 Glue 库上的授权已经撤掉，再跑时这几步不再做事。它列出了每一项和原因，原因消除后把卸载第 6 步的命令原样再敲。它说 `The function is from a version that has no teardown call` 时，部署的版本比这份检出旧，照[升级](upgrade.md)升到检出的版本再卸。

末尾是 `The function whose role created these catalogs is gone` 时，创建者已经随它的栈删掉了。脚本在第 5/7 步发现就停下，一个栈都不动。剩下的路是让账户管理员把操作身份临时加进 Lake Formation 的数据湖管理员。这份设置全账户共用，整份读、整份写，别的环境的部署和卸载也写它，所以挑它们都不在跑的时候做。`<操作身份>` 是角色的 ARN，形如 `arn:aws-cn:iam::<账户号>:role/<角色名>`，不是会话的 ARN。前四条存下原件、只加一条、写回、读回比对：

```sh
aws lakeformation get-data-lake-settings --profile lpcoa-admin --region cn-northwest-1 --query DataLakeSettings > ~/lpcoa/v3/lake-before.json
jq '.DataLakeAdmins += [{"DataLakePrincipalIdentifier": "<操作身份>"}]' ~/lpcoa/v3/lake-before.json > ~/lpcoa/v3/lake-add.json
aws lakeformation put-data-lake-settings --profile lpcoa-admin --region cn-northwest-1 --data-lake-settings file://$HOME/lpcoa/v3/lake-add.json
diff <(jq -S 'walk(if type == "array" then sort else . end)' ~/lpcoa/v3/lake-add.json) \
  <(aws lakeformation get-data-lake-settings --profile lpcoa-admin --region cn-northwest-1 --query DataLakeSettings \
  | jq -S 'walk(if type == "array" then sort else . end)')
```

第四条什么都不打印，名单就是原来的每一条加上操作身份。Lake Formation 读回时会把名单里条目的先后换掉，所以两边都先把数组排好再比。然后把卸载第 6 步的命令原样再敲，脚本给自己授权、删掉目录和连接，等 Glue 放掉网卡，删掉网络栈。它的第 5/7 步对每个目录和连接都打印了 `Deleted federated` 之后就不再用到这一条，这时另开一个终端把它撤掉，不用等脚本结束：重新读出来，只去掉操作身份，写回，再和原件比对。实测 7 个数据源从加进去到撤出 7 分钟。

```sh
aws lakeformation get-data-lake-settings --profile lpcoa-admin --region cn-northwest-1 --query DataLakeSettings > ~/lpcoa/v3/lake-after.json
jq 'del(.DataLakeAdmins[] | select(.DataLakePrincipalIdentifier == "<操作身份>"))' ~/lpcoa/v3/lake-after.json > ~/lpcoa/v3/lake-remove.json
aws lakeformation put-data-lake-settings --profile lpcoa-admin --region cn-northwest-1 --data-lake-settings file://$HOME/lpcoa/v3/lake-remove.json
diff <(jq -S 'walk(if type == "array" then sort else . end)' ~/lpcoa/v3/lake-before.json) \
  <(aws lakeformation get-data-lake-settings --profile lpcoa-admin --region cn-northwest-1 --query DataLakeSettings \
  | jq -S 'walk(if type == "array" then sort else . end)')
```

最后一条什么都不打印，设置就和动手之前一样。它打印出差别时，是这段时间里别的环境改过名单，核对那几条确实是它们的。

写入被拒绝的情形在真实环境上没有遇到过，下面这一段的处理办法没有走过。写入报错时名单没有变。先查名单里有没有指向已删除角色的条目，对要写的文件里每个角色敲一遍下面这条，报 `NoSuchEntity` 的角色已经不存在。有这样的条目，把它也从要写的文件里去掉再写一次，并告诉当初加它的人。每个角色都在，或者去掉之后仍然报错，就不再改这份设置，[带着报错去问](#提问时带上什么)。

```sh
aws iam get-role --profile lpcoa-admin --region cn-northwest-1 --role-name <角色名> --query Role.Arn --output text
```

### VPC 栈删不掉

卸载第 7 步等待的那一条报错，栈 `lpcoa-v3-vpc` 停在 `DELETE_FAILED`：VPC 里还有网卡，CloudFormation 删不掉它们所在的子网。运行时的网卡在运行时删掉之后由平台放掉，官方说最长 8 小时（实测见过一个多小时的，也见过略超过 8 小时的），Glue 连接的 20 分钟。用卸载第 7 步里列网卡的那一条看 VPC 里还剩哪些，`<VPC 的 ID>` 是卸载第 1 步打印的那个。类型是 `agentic_ai` 的是运行时的，等它们没了，把卸载第 7 步删栈和等待的两条再敲一遍。剩下的是 GuardDuty 的端点时，卸载第 6 步没有带第五行的两个开关，带上再跑一次那一步。不要手工删 VPC 和它里面的东西。

网卡都没了、栈还是删不掉，而卸载第 7 步列安全组的那一条里有一行的第三列是这套环境的栈名时，原因是那个安全组：它由这套环境的栈建出来，栈删掉时它被留下了。常见的是身份栈 `coa3-v3-identity` 的 `JwksClientSG`：运行时也用它，网卡没赶在身份栈删除之前放掉时，`destroy.sh` 删身份栈时把它留下。1.0.9 及以前的脚本留下它之后就不再管它，1.0.10 起的脚本记住它，之后每一遍都去删。用 1.0.10 或更新的检出，带卸载第 6 步的同样的变量再跑一次 `destroy.sh`。环境装在你给的 VPC 里时，还要带上 `SCL_VPC_ID=<VPC 的 ID>`。脚本只在这套环境的 VPC 里、只找这套环境的栈建出来的、栈已经删掉的安全组。它还被网卡占着时，脚本列出它和删它的命令，以 3 结束；网卡放掉后，脚本删掉它。之后再把第 7 步删栈和等待的两条敲一遍。卸载第 7 步在真实环境上做过一次，栈一次删成，没有遇到这个报错，所以这里没有 CloudFormation 报错的原文。

### 卸载之后账户里还留着什么

整个账户共用的三样不属于任何一次卸载，留着：CDK 引导栈 `CDKToolkit`、OpenSearch 的服务关联角色、X-Ray 事务搜索的设置。CDK 引导桶和引导镜像仓库里这套环境发布的资产按内容的哈希命名，同一份代码部署的别的环境用的是同一批对象，不删。注销之后的 ECS 任务定义以 INACTIVE 状态留在账户里：六个任务定义族，加上每个建过查询服务的数据域一个，不计费，不妨碍重新安装；要清掉由账户管理员用 `aws ecs delete-task-definitions` 删，卸载的策略文件里没有这个动作。每个数据域的 Athena 工作组连同其中的查询历史、开了事件触发重扫的数据源的事件规则，由卸载第 6 步的脚本删掉，不留。主机栈里给令牌签名的 KMS 密钥在 30 天的等待期里还查得到。环境装在你给的 VPC 里时，那个 VPC 和它原有的子网、路由、网关、端点原样留着，包括为这套环境建的那个 execute-api 端点。

### 卸载用的检出为什么不能再拿来部署

卸载第 1 步的 `make setup` 在检出里留下没跟踪的文件，`up` 和 `upgrade` 会因此拒绝这份检出。这份检出还要用来部署或升级别的环境时，另克隆一份做卸载。

## 其他

### 平时要做什么

四件事：把工作目录 `~/lpcoa/v3` 备份好，[丢了能做的事就少了](#工作目录丢了怎么办)；构建主机不用时[关着](#命令停在半路构建主机怎么关)；服务器证书到期前[续期](#证书什么时候到期怎么续期)；几样[保护不要关](#怎么确认数据的保护都开着)。

### 工作目录丢了怎么办

`~/lpcoa/v3` 记着这套环境的部署做到了哪、每一步的输出、控制台主机栈的配置和状态文件、入口的 CA 证书。里面没有密钥的值，有账户号和公网地址。部署做完就把整个目录打一个包，存到你们放运维资料的地方，以后每次升级完再存一次。换操作机时把整个目录搬过去，不要两台机器同时用同一份。

目录丢了，升级还能做。`--work` 给一个还不存在的目录，升级命令自己建它，只有你能进，它从参数库读部署输入和上一次升级的记录。找不回来的是 `deploy-cn.json` 和 `launchpad-deployment.json` 这一对主机栈的文件，和部署前的账户快照。没有它们，改主机栈做不了。卸载照常能做，最后一步的快照比对做不了，用清点命令确认栈都删了。

部署输入的正本在参数库的 `/coa3/v3/deploy/inputs/` 下，每一项一个明文参数。看现在的值，敲 `integration/deploy/lpcoa-deploy inputs show --coa-prefix coa3 --env v3 --profile lpcoa --values`。

### 命令停在半路，构建主机怎么关

构建主机只在部署和升级时用，两条命令开始时自己开它，做完自己关。命令停在半路、而你当天不接着做时，它开着、在计费，用下面这条关掉。这个脚本没有 `--profile` 选项，凭证从环境变量取，所以配置名写在命令前面。`<账户号>` 是安装第 3 步打印的那个，用 `aws sts get-caller-identity --profile lpcoa --region cn-northwest-1 --query Account --output text` 能再查出来：

```sh
AWS_PROFILE=lpcoa python3 platform/buildhost/buildhost.py stop --stack-name lpcoa-v3-buildhost --region cn-northwest-1 --account-id <账户号>
```

接着做时不用先开，重敲部署或升级命令，它自己开。

### 证书什么时候到期，怎么续期

两个入口的服务器证书有效期是 397 天，CA 是十年，都不会自动续期。服务器证书到期那天，所有人的浏览器同时开始告警，数据页面连不上。部署那天就设一个提醒，到期前两个月续期。

到期日用下面这条看，`<控制台地址>` 是不带 `https://` 和端口的那个地址。两张服务器证书同时签发，同一天到期，看这一张就够：

```sh
openssl s_client -connect <控制台地址>:8443 -CAfile ~/lpcoa/v3/entry-ca.pem </dev/null 2>/dev/null | openssl x509 -noout -enddate
```

续期不换 CA：新证书由原来的 CA 签发，导入过 CA 的浏览器不用重新导入。照这一条续期的实测：全程 16 分钟，到读差异的关口 4 分钟，确认之后 12 分钟；统一登录和入口没有探到中断，入口的任务轮换着换上新证书，半分钟里新旧两张交替，每一次握手都用原来的 CA 验得过；控制台在主机更新末尾重启后端，6 秒不可用；续期之前登录着的会话接着用。续期之后原来那份 CA 文件用 curl、Python 和程序调用的示例客户端都验得过，没有另开一个导入过 CA 的浏览器看。通知用户时说控制台有几秒不可用。做法是把部署输入里的证书代数 `SCL_ENTRY_CERTIFICATE_GENERATION` 换成一个没用过的值，再把当前这个版本重新部署一遍。代数第一次续期填 `2`，以后每次加 1。

在当前部署的那个标签的检出里敲下面三条。第一条只打印它要改什么，第二条写入，第三条和一次升级一样，停在读差异那一关。第三条和后面带确认的那一条，工作目录用一个新的空目录，两条用同一个，下面写的是 `~/lpcoa/v3-cert-2`：用升级到当前版本时的那个工作目录，命令会停在第 2 步，说部署输入在开始关口之后变了。这个目录由升级命令自己建，只有你能进，里面不用放任何文件。续期之后 `~/lpcoa/v3` 照旧留着，主机栈的那一对文件和部署前的账户快照只在那里。

```sh
integration/deploy/lpcoa-deploy inputs set --coa-prefix coa3 --env v3 --profile lpcoa SCL_ENTRY_CERTIFICATE_GENERATION=2
integration/deploy/lpcoa-deploy inputs set --coa-prefix coa3 --env v3 --profile lpcoa SCL_ENTRY_CERTIFICATE_GENERATION=2 --execute
integration/deploy/lpcoa-deploy upgrade --coa-prefix coa3 --env v3 --tag v$(cat VERSION) --work ~/lpcoa/v3-cert-2 --profile lpcoa --redo
```

这一次的差异里，身份源那个栈里签发证书的资源有一个属性变了，就是你改的代数。CA 的资源没有变化，带数据的资源没有替换和删除。差异是这样，就带上确认再敲一遍：

```sh
integration/deploy/lpcoa-deploy upgrade --coa-prefix coa3 --env v3 --tag v$(cat VERSION) --work ~/lpcoa/v3-cert-2 --profile lpcoa --redo --confirm $(cat VERSION):coa-diff-read
```

做完再看一次到期日，它是 397 天之后的日期。差异不是这样，或者到期日没有变，不要再敲，[带着差异去问](#提问时带上什么)。

### 怎么确认数据的保护都开着

部署命令做完时，带数据的八个 COA 栈、控制台的主机栈和主机状态栈、构建主机栈、VPC 栈、地址栈都开着终止保护，COA 的每张表和两个数据库开着删除保护。不要关。下面第一条只读地看表和数据库的删除保护，退出码 0 就是都开着。退出码不是 0 时它列出没开着的，在命令末尾加 `--enable` 再敲一遍把它们打开。第二条看一个栈的终止保护，打印 `true` 就是开着，打印 `false` 时敲第三条：

```sh
AWS_PROFILE=lpcoa python3 coa/scripts/cn_data_protection.py --prefix coa3 --env v3 --region cn-northwest-1
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name <栈名> --query 'Stacks[0].EnableTerminationProtection'
aws cloudformation update-termination-protection --profile lpcoa --region cn-northwest-1 --enable-termination-protection --stack-name <栈名>
```

控制台的台账没有备份，产品不做，也没有恢复的步骤。账户的批准和权限、Agent 的记录、全部对话都在控制台主机的那块数据卷上，卷没了就没了。所以主机状态栈 `launchpad-cn-host-state-v3` 和它的卷，除了照[卸载](uninstall.md)那一篇卸掉整套环境，任何时候都不要删。

### 网关的应用日志会不会记下提问人的数据令牌

会，在有人给 Gateway 开了应用日志投递的时候；照这本手册装出来的环境没有开，安装和升级也不开。提问人的数据令牌由 Gateway 上的拦截器写在发给数据服务的那一次请求上，15 分钟内有效。产品自己的代码不把它写进任何日志，AgentCore 默认也不记请求的内容。给 Gateway 开了 `APPLICATION_LOGS` 的日志投递之后（AgentCore 控制台里这个 Gateway 的“Log delivery”一栏，或者 CloudWatch Logs 的 `put-delivery-source` 加 `create-delivery`），Gateway 的应用日志逐条记下它发出去的请求，请求体在 `body.requestBody` 里，令牌就在其中：每次查数调用一行，读得到投递目标（日志组、S3 桶或 Firehose 流）的人都读得到。这一点在真实环境上验过，第一个公开发布的版本起就是这样；同一次验证里，Gateway 的追踪（`TRACES`）、`aws/spans`，拦截器函数、Agent 运行时和数据服务运行时各自的日志组里都没有令牌。AgentCore 的文档写明运行时的应用日志也带请求体，所以数据服务的专用运行时开了这种投递按同样对待；这一处在真实环境上也验过，令牌在请求体 `body.request_payload` 里。

**怎么查。** 三处都只读，读的是投递的配置，不读日志。部署和升级命令的预检里有一项 `gateway.application_logs_not_delivered`，在挂拦截器之前跑，升级时在开始关口之后还先跑一遍：有投递时这一项不过，命令停下；读不到投递的配置时摘要里另有一行“没能确认的”，命令不因此停，但那不是“没有开”。控制台主机上敲 `sudo scripts/attach-interceptor.sh --root <控制台的检出目录> --check`：有投递时打印 `NOT WHOLE: AgentCore delivers application logs …`，退出码不是 0，读不到时打印 `NOT CONFIRMED: …`；挂接（`--apply`）遇到投递也拒绝。控制台的“工具与网关”里打开这个 Gateway：有投递时“策略引擎”一栏有一条红色的提示，写着是哪个资源、投到哪一类目标，没能读到时是一条黄色的提示。也可以自己列：第一条列出账户里的投递源，找 `logType` 是 `APPLICATION_LOGS`、`resourceArns` 是这个 Gateway（`…:gateway/launchpad-gw-v3-…`）或专用运行时（`…:runtime/coa3_v3_mcp_svc_launchpad-…`）的；第二条列出投递，`deliverySourceName` 是那个投递源的就是它。

```sh
aws logs describe-delivery-sources --profile lpcoa --region cn-northwest-1
aws logs describe-deliveries --profile lpcoa --region cn-northwest-1
```

**开着怎么关。** 先删投递，再删投递源。改的是账户里的日志设置，由账户的管理员敲，`lpcoa-admin` 是他的配置名；不动 Gateway，不影响查数。第三条看这项投递投到了哪（日志组、桶或流的 ARN）。删完再查一遍，三处都不再报。排障时确实要看 Gateway 的应用日志：这一版没有不记请求体的开法，只能短时间开、用完就删，开着的时候把日志目标的读权限收到排障的人；开着期间三处核对都会报，挂接和升级会停。

```sh
aws logs delete-delivery --profile lpcoa-admin --region cn-northwest-1 --id <投递的 id>
aws logs delete-delivery-source --profile lpcoa-admin --region cn-northwest-1 --name <投递源的名字>
aws logs get-delivery-destination --profile lpcoa-admin --region cn-northwest-1 --name <投递目标的名字>
```

**已经记下的日志怎么办。** 记下的令牌签发 15 分钟之后失效，过了这段时间不能再拿来查数；令牌里另有那个人的邮箱和所在的用户组。先收读权限：账户里对这个日志组有 `logs:GetLogEvents`、`logs:FilterLogEvents`、`logs:StartQuery` 的身份都读得到，挂着 `CloudWatchLogsReadOnlyAccess` 或 `ReadOnlyAccess` 的也在内，由管理员看一遍，不该读的收掉；投到 S3 或 Firehose 的，看那个桶和下游的读权限。再定留不留：不用留的删掉日志组（第二条）或桶里那一段对象；要留作排障记录的，给日志组设一个短的保留期（第一条，这里是 1 天）。日志组的默认名字是 `/aws/vendedlogs/bedrock-agentcore/gateway/APPLICATION_LOGS/<Gateway 的 ID>`；开投递的人另起了名字的，以上面第三条打印的为准。

```sh
aws logs put-retention-policy --profile lpcoa-admin --region cn-northwest-1 --log-group-name <日志组名> --retention-in-days 1
aws logs delete-log-group --profile lpcoa-admin --region cn-northwest-1 --log-group-name <日志组名>
```

### Agent 查数被拒，原因里写着令牌封不上或打不开

从 1.0.11 起，提问人的数据令牌由控制台主机用数据服务的一把 KMS 钥加密，由数据服务的专用运行时解密（[版本说明](release-notes.md)的“数据令牌封给数据服务”）。哪一头用不了这把钥，经 Agent 查数就被拒，控制台不会退回去发明文。数据页面和 MCP 接入不走这条路，不受影响。

| 现象 | 是哪一头 | 常见的原因 | 怎么查 |
|---|---|---|---|
| 对话里写着 `seal_unavailable` | 控制台主机封不上 | 主机到不了 KMS；钥被停用；主机角色没有这一版主机栈模板里的那条 `kms:Encrypt`；这个网关没有记钥而环境里别的网关记过 | 在控制台主机上敲 `sudo scripts/attach-interceptor.sh --root <控制台的检出目录> --check --require-data-key`：它当场用那把钥加密一次，不通时写出 KMS 的错误码，没有记钥时也写明 |
| 对话里写着 `coa.identity.unavailable`，专用服务的审计行里原因是 `user_token_sealed_unavailable`，每一次都是 | 专用运行时打不开 | 运行时所在的私有子网到不了 KMS；钥被停用或排了删除；运行时的角色被换过，不再是钥策略里点名的那一个 | 专用运行时的日志里有 `sealed_token_decrypt_failed`，带着 KMS 的错误码；到不了 KMS 时那里写的是 `ConnectTimeoutError` 或 `EndpointConnectionError` |

网络这一条只会出在装进已有 VPC 的环境里：部署新建的 VPC 没有 KMS 的接口端点，主机经互联网网关、运行时经 NAT 到 KMS 的公网端点。已有的 VPC 里有 KMS 的接口端点并且开着私有 DNS 时，两处的调用都改从端点走，端点的安全组要放行两个私有子网和第一个公有子网来的 TCP 443，端点策略不能挡这两个动作。部署命令不核对这一条（见版本说明 1.0.11 的已知问题）。下面这条只读，列出这个 VPC 里 KMS 的端点、私有 DNS 开没开和它的安全组；什么都没列出来就是没有这个端点；列出了端点时，由管这个 VPC 的人看它的安全组的入站规则和端点策略，改好之后不用重新部署，下一次提问就读得到：

```sh
AWS_PROFILE=lpcoa aws ec2 describe-vpc-endpoints --region cn-northwest-1 --filters Name=vpc-id,Values=<VPC 的 ID> \
  --query 'VpcEndpoints[?ends_with(ServiceName, `.kms`)].[VpcEndpointId,PrivateDnsEnabled,State,Groups[].GroupId]'
```

### 怎么让 Agent 查业务数据

Agent 查数据的通道在部署时已经接好，剩下的都在控制台里做。

在“数据语义中心”点“创建数据域”，照引导接上数据源，等它扫描完、本体生成好。数据源是 Glue 数据目录、JDBC 数据库，或者 S3 上的文档。接 JDBC 数据库之前要在库那一侧做的事见[怎么准备一个 JDBC 数据源](#怎么准备一个-jdbc-数据源)。创建的表单里“开放给 Agent”默认勾着，新建的数据域建好就能被 Agent 查。已有的数据域在它自己的页面上有“Agent 访问”一栏，点“开放给 Agent”或“收回”，下一次查询起生效。这两个按钮，数据域的所有者、维护者和平台管理员能点。查询要带数据域的 ID 才读数据。Agent 没带 ID，或者带的是标识符、显示名，工具什么都不读，回一份这个人能查的数据域清单，对上名字的那一个标出 ID，Agent 带上 ID 再查，对话页上不出现失败的调用。提问的人在问题里说查哪个，Agent 选得更准。让 Agent 读数据域里的文档，见[让 Agent 读文档](agent-documents.md)。

Agent 用提问人自己的身份去查，这个人在数据域里没有授权，查询就被拒绝。授权在数据域的“权限”页上做，点“授予访问权限”，把角色授给人或用户组。只读的角色有两个，“数据分析师”能问数、看指标、检索文档，“本体分析师”还能看本体。要让所有已批准的用户都能问，就授给用户组 `launchpad-users`。

新建 Agent 的第一步“选择方式”是 Agent 的构建方式，默认的“自建 Harness（基于运行时）”在页面上配置模型、提示词、工具、技能和记忆，别的方式用来部署自己写的 Agent 代码。然后让 Agent 带上数据工具：新建 Agent 时在“网关工具”一栏里勾上 `coa` 这一条，它把数据服务的七个数据工具（名字以 `coa___` 开头）一起挂上。已有的 Agent 在它的配置里勾上，再点“保存并重新部署”。

### 怎么准备一个 JDBC 数据源

在库这一侧备好三样：一个只读的登录，一个存着它的用户名和密码的密钥，一条从这套环境到库的网络通路。

登录只给读的权限，不要把库的属主或者带写权限的登录交给产品。扫描用这个登录读表和视图的清单、列、主键、外键和注释，并从文本列里取样。各引擎要授的权限如下，授了这些，主键、外键和注释都读得出来，不用再加别的。

| 引擎 | 给这个登录授什么 |
|---|---|
| PostgreSQL、Redshift | 要扫的 schema 的 `USAGE`，其中的表和视图的 `SELECT` |
| MySQL | 要扫的库的 `SELECT` |
| SQL Server（2017 或更高） | 在库里给这个登录建用户，授要扫的 schema 的 `SELECT` |

扫描读不出某个 schema 的主键或外键时照常完成，数据源的页面上方有一条提示，写着是哪个 schema、哪一种键。这时表上显示的键是推断出来的，批准之前到每张表上核对；给登录补上上表里的权限，再点“重新扫描”。

密钥放在这套环境所在账户的 Secrets Manager 里，值是一段 JSON，带 `username` 和 `password` 两个键。密钥要带一个标签：键是 `<前缀>:namespace`，前缀是安装时的 `SCL_PREFIX`，照手册的名字装出来的环境是 `coa3:namespace`；值是数据域的 ID，就是数据域页面的地址里 `/namespaces/` 后面那一段。一个密钥给几个数据域用，值里把几个 ID 用一个空格隔开。没有这个标签，添加数据源时被拒绝，报错里写着要加的键和值。扫描时数据服务往这个密钥上加一条资源策略，让问答服务在标签列着这个数据域的时候能读它；密钥上已有的资源策略保留。RDS 托管的主密钥可以直接填：标签加得上，扫描和问数都通。它默认 7 天轮换一次，轮换之后问答服务已经建好的连接能不能自己恢复没有验过；主密钥是带写权限的登录，能另建只读登录时用只读登录。

网络上，连库的有三处：扫描函数、问答运行时、Athena 联邦的连接器，都在环境的 VPC 的私有子网里。库的安全组要放行这个 VPC 的主网段到库的端口的入站，它是部署输入里的 `SCL_VPC_CIDR_BLOCK`，新建的 VPC 默认是 `10.1.0.0/16`。扫描和联邦连得到任意地址。问答直连库，只连得到这个网段里的地址，所以库要有一个落在这个网段里的地址；环境装进了库所在的 VPC 时，这一条就满足了。出站只放行了各引擎的默认端口：PostgreSQL 5432，MySQL 3306，SQL Server 1433，Redshift 5439。

### 给一个人限了表或列之后，他问数被拒怎么办

授权里带“表允许名单”或“列拒绝名单”的人，只能读这个数据域的数据源扫描出来并且批准过的表。问到别的表被拒绝时，他看到的只有 403 `Access denied`，经 MCP 是 `CM 403: Access denied`，都不带原因；查询历史里这条记录的状态是“被拒绝”，对任何查看的人都不存步骤明细。原因只写在问答服务的日志里（事件 `sql_firewall_evaluate`，`decision=deny`）。管理者照这个顺序自查：

1. 这张表在数据源的页面上是不是扫描出来并且批准了。没有就重新扫描、批准，一分钟之内他就能读。
2. 它是不是视图。视图要在他的列拒绝名单里有自己的一项，见下一条。
3. 表名的大小写和 schema 是不是和登记的一样。数据域里有 MySQL、SQL Server 或 Redshift 直连数据源时，表名要照登记的小写原样写：`FROM Orders` 被拒，`FROM orders` 通过。
4. 他得到的是 400 而不是 403：数据源有两个以上 schema，语句里不写 schema 的那张表在两个 schema 里都登记了，或者哪个 schema 里都没登记。带限制的人看到的提示里没有表名和 schema 名；有“查看数据源”权限、没有限制的人问同一句，原因里写着是哪张表、登记在哪几个 schema。把表名写成 `schema.表` 再问（指标就改表达式）；没登记的表写上 schema 之后回到第 1 条。

不写 schema 的表名由问答服务按登记补上 schema 再判，对所有人都一样：MySQL、SQL Server，和扫描出两个以上 schema 的 PostgreSQL、Redshift、联邦数据源。只登记在一个 schema 里的表，不写 schema 也读得到，读的就是登记的那一张；所以带限制的人在多 schema 的数据源上用自然语言提问照常出数，不用把同名的表在每个 schema 里都登记。没有限制的人不受前三条影响，第 4 条对他一样。

### 表允许名单和列拒绝名单管不管数据域里的文档

不管。两种名单只对表格类的数据源起作用，带名单的人照常读得到这个数据域里的全部文档。不想让某些人读到的文档，不要放进他有授权的数据域。

### 一个数据域里放了两个数据源，跨源的问题有什么限制

跨两个数据源的问题走 Athena 联邦，有两点限制。对联邦里 MySQL 一侧的列写中文的等值条件（`WHERE status = '已支付'`）回 502：AWS 托管的 MySQL 连接器准备下推语句时失败。没有条件的联接、带小数的条件、ASCII 常量、日期和 `LIKE` 都出数；只问一个 MySQL 数据源时走直连，中文条件是对的。联邦的第一条语句冷启动超过 29 秒，非流式的问数接口回 504，再问一次就正常；控制台的页面用流式接口，不受影响。

### 怎么让带列限制的人读一个视图

带列拒绝名单的人读不了视图，除非名单里有这个视图自己的一项。在数据域的“权限”页点“授予访问权限”，在“列拒绝名单”里加了一行之后，下面列出这个数据域登记并批准过的全部视图，每个都标着“对这个主体关闭”。点视图旁边的“添加一项”，再按视图自己的列名填上不让他读的列；一列都不拒绝就留空。自己填这一行时，名字要和视图登记的 `schema.视图名` 一字不差，只写视图名或者大小写不同都放行不了。MySQL 没有 schema 这一层，这一项写 `库名.视图名`。扫描不记录视图读了哪些表，页面也就不知道哪个视图会把你拒绝的列换个名字带出来：放行之前先到数据库里看这个视图的定义。已有的授权不能改：撤销它，再授一次，把视图的一项带上。他在这个数据域只有这一条授权时，两步之间什么都读不了；他还有别的授权时，两步之间那些授权不带这一条的限制，先把它们也撤销。

### 带表或列限制的人为什么看不到指标的表达式

表达式是人写的文本，里面可以有他不该看到的列的值。授权里带表允许名单或列拒绝名单的人，在指标页、`list_metrics` 和本体浏览里只看到指标的名字和说明，也不能在页面上编辑已有的指标，导出指标定义是 403；他问到指标能答的问题时照常得到数，回答和查询历史里不带那条语句；问题比指标多出条件时也是这样，数和别人问的相同。指标的语句读了他读不了的表或列时，这条指标他问不了，带不带条件都被拒绝。要让他看到表达式，只能去掉他的表和列的限制。

### 带表或列限制的人问数被拒，原因是 `Not available under a table or column restriction`

授权里带表允许名单或列拒绝名单的人，他的语句不是照原文交给数据库的。防火墙检查的是语句解析出来的结构；交给数据库的文本从这个结构只写一遍，授权判的就是写出这份文本的那个结构，文本里不许有结构里没有的东西。这样语句原文里有、检查没看到的东西到不了数据库。

代价是少数写法对他关闭，回答是 403，原因里写着是哪一种：`MATCH_RECOGNIZE`、`PIVOT`、`TABLESAMPLE`、参数占位符（`?`、`:name`）、`U&'…'` 字符串、提示注释；有被拒绝列的表旁边读数据库自带的列（`"$path"`、`"$partition"`、MySQL 的 `_rowid`）。`U&'…'` 字符串有一处不拒：数据服务要先给表名补库名的数据源上（直连的 MySQL 和 SQL Server 总是这样），表名没带库名的语句在检查之前先重写一遍，这时它已是普通的字符串常量，检查的和执行的仍是同一份文本；同一句把表写成“库.表”时仍是 403。另有少数语句，直连数据库的写法会比检查过的结构多出东西（SQL Server 上给集合运算加行数上限时多包的一层查询、按下标取数组元素），对他不直连执行，改经 Athena 联邦执行，和“写出后丢了去重或排序的语句改经 Athena”是同一条路。`U&'…'` 字符串有一种情况不被拒。数据服务要先给表名补库名的数据源上（直连的 MySQL 和 SQL Server；有不止一个 schema 的 PostgreSQL、Redshift 和带自己目录的数据源），语句里的表名没带库名时，语句在检查之前先重写一遍，这时 `U&'…'` 字符串已经写成它代表的普通字符串常量。检查的和执行的仍是同一份文本，所以不拒。同一句把表名带着库名写，仍是 403。

平常的查询（联接、分组、小计、窗口函数、日期和时区、`CASE`、小数）不受影响，数和没有限制的人问到的相同。要给这样的人用的指标，表达式里不要用上面被拒的写法；没有限制的人不受任何影响。

### 交给别人用之前验收什么

下面四件事都看到了，这套环境就可以交给人用：

1. 换一台没装过证书的电脑，从控制台地址下载 CA 证书、核对指纹、导入之后，控制台和登录页都不告警。
2. `admin` 能登录，“配置中心”的“模型”里提供方是“可达”，“模型角色”页签里“Agent 默认模型”和“向量模型”有值，别的角色写着“跟随 Agent 默认”。
3. 安装第 7 步的 Agent 答出了 42。
4. 一个有授权的人问 Agent 一句数据域里的数，得到答案，“数据语义中心”的“查询历史”里有这一问的记录。另一个没有授权的人问同一句，Agent 的工具调用被拒绝，它回答没有权限。

第 4 条要一个开放给 Agent 的数据域和两个普通账户。不要拿 `admin` 当有授权的人，它在数据服务里是平台管理员，什么都能读，验不出授权有没有生效。没有业务数据源时不做第 4 条，把环境交出去时说明：Agent 查数据的通道部署时接好了、通道冒烟过了，没有用真实的数据域验过。交出去之前记下两件事：工作目录 `~/lpcoa/v3` 放在哪，升级和卸载都用它；入口证书的到期日。

### 某个功能说没有指定模型怎么办

平台自己的每项工作用哪个模型，在“配置中心”的“模型”里的“模型角色”页签上定。一个角色没有单独指定模型时跟随“Agent 默认模型”，“裁判备用”和“向量模型”除外。页面提示“请先让管理员给某个角色指定模型”，是这个角色和“Agent 默认模型”都没有模型：管理员到这个页签给“Agent 默认模型”选一个支持工具调用的对话模型，或者只给提示里的那个角色选一个，保存后再做一次刚才的操作。记忆页写“最近一次长期记忆抽取失败了”时，照它说的角色指定模型，再把那个 Agent 重新部署一次，抽取用的模型是部署时写给 Agent 的。

### 用的时候别的现象

| 现象 | 处理 |
|---|---|
| 控制台的后端有一天自己重启了，正在流式输出的对话断了 | 控制台主机上系统的自动更新 `apt-daily-upgrade.timer` 每天跑一次。装了更新的那一天，主机上的 needrestart 重启用到被更新的库的服务，后端在其中。没有可装的更新的日子后端不重启。装了内核这类要重启系统的更新时，主机在 20:00 UTC（北京时间 04:00）没有人登录着的时候自己重启，后端随开机起来。重试就好。下一次什么时候跑，[登录控制台主机](#怎么登录构建主机和控制台主机)敲 `systemctl list-timers apt-daily-upgrade.timer` 看。这个时间每次开机重新抽，主机停开之后要重新看。升级和更新主机栈避开它前后各一小时 |
| 第一次提问很慢，或者断了，再问一次就好 | 数据问答的服务一段时间没人用之后要冷启动。再问一次 |
| 从 Git 导入技能超时 | 控制台主机最多用 60 秒把仓库克隆下来；连不上那台 Git 主机（5 秒内没有应答），或它连着 8 秒传得不到每秒 100 kB，几秒后就放弃，不等满 60 秒。页面提示改用“上传 ZIP”，在自己电脑上把仓库下成压缩包传上去 |
| Amazon Quick 桌面版的连接器报“客户端会话没有在运行” | 两种情况会这样：代理要下载的 Python 依赖还没下完（从国内连 PyPI 慢，超过了 Quick 等连接器启动的时间），或者代理在登录到期之后退出了。先关掉连接器再打开。还不行，就用同样的环境变量在终端里手工运行一次代理（`node <代理的目录>/dist/index.js`），等它打出 `Authenticated.` 和一行带 `200 OK` 的输出，按 Ctrl+C，再打开 Quick。在中国内地可以把 `UV_INDEX_URL` 设成你用的 PyPI 镜像地址，终端里和连接器的环境变量里都设 |
| Amazon Quick 的云端连接器这类在云上运行的 MCP 客户端连不上 | 暂时连不上。入口的证书由本环境自己的 CA 签发，只信任公开 CA 的客户端在握手时就失败；入口在 MCP 地址上也只接受经代理程序登录得到的 ID 令牌，按 OAuth 拿到的访问令牌会被拒绝（401）。在自己电脑上运行的客户端（Amazon Quick 桌面版的本地连接器、Kiro、Claude Code、Cursor 等）照控制台“MCP 接入”页经代理程序接入。页上 Amazon Quick 的页签写了它比别的客户端多填的三项：环境变量 `PATH`、node 的安装路径、300 秒的启动超时 |
| Agent 或演练场说没有权限，管理员问同一句却能答 | 这是对的。Agent 用提问人自己的身份查数据，问到这个人授权之外的表、列或指标就被拒。“数据语义中心”的“查询历史”里这一问的记录状态是“被拒绝”，不带原因和步骤明细；原因怎么查见[给一个人限了表或列之后，他问数被拒怎么办](#给一个人限了表或列之后他问数被拒怎么办)。要让他看，由数据域的所有者在“权限”页上调授权 |

### 怎么登录构建主机和控制台主机

两台主机都没有 SSH，经 Systems Manager 进去，操作机上要装 `session-manager-plugin`，照 [AWS 的安装说明](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html)装。前两条分别打印构建主机和控制台主机的实例 ID，第三条登录。构建主机关着时先重敲部署或升级命令让它开机，或者照卸载第 3 步开它。

```sh
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name lpcoa-v3-buildhost --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 --stack-name launchpad-cn-ec2-v3 --query "Stacks[0].Outputs[?OutputKey=='InstanceId'].OutputValue" --output text
aws ssm start-session --profile lpcoa --region cn-northwest-1 --target <实例 ID>
```

### 手册和命令输出里的词各指什么

| 词 | 指什么 |
|---|---|
| 操作机 | 你敲命令的那台 Linux 机器 |
| 构建主机、控制台主机 | 部署建的两台 EC2。前一台只在部署和升级时开机，后一台一直跑着控制台 |
| 统一登录、身份源 | 随部署建的 Keycloak。界面上叫统一登录，工具的输出里叫身份源 |
| 入口、数据入口、COA 入口 | COA 对外的那个公网地址，登录页在它上面 |
| 账户 | 一个人在控制台里的身份。AWS 的 account 写成“AWS 账户”，“账户里的栈”“账户号”说的也是它 |
| 参数库 | AWS Systems Manager 的 Parameter Store，命令里是 `aws ssm` |
| 制品桶 | 构建主机栈里的 S3 桶，放代码包和构建用的大文件 |
| 发布桶 | 不属于任何栈的那个 S3 桶，放控制台主机栈的模板 |
| 服务身份 | 统一登录里的一个客户端，名字是 `launchpad`，控制台的工具入口用它调数据服务 |
| 专用运行时 | COA 在 AgentCore 上给服务身份用的运行时，名字里带 `mcp_svc` |
| 接线 | 在控制台的工具入口上建通往专用运行时的网关目标，把数据工具登记进工具目录 |
| 网关拦截器、策略拦截器 | 挂在工具入口上的一个 Lambda 函数，名字是 `launchpad-policy-interceptor-` 加环境名 |

### 提问时带上什么

到仓库的 [issue 页](https://github.com/dawei008/Launchpad-CN-with-Context/issues)求助时带这几样：

- 部署的版本（发布标签），和 `integration/deploy/lpcoa-deploy status --work ~/lpcoa/v3 --tag v<版本>` 的输出；
- 停下的那一步的日志，在 `~/lpcoa/v3/logs/v<版本>/<步骤名>.log`；
- 谁、什么时候（带时区）、做了什么、看到了什么，报错的文字原样贴。

日志里有账户号和公网地址，贴之前遮掉。密钥、密码、令牌、浏览器的 Cookie 一律不要带。
