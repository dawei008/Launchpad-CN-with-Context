# Launchpad-CN with Context（中国区专用）

一个以 Agent 为中心的平台，建在 Amazon Bedrock AgentCore 上，部署在你自己的 AWS 中国区账户里。在控制台里建 Agent、把它部署到 AgentCore Runtime、和它对话、看它的运行监控、给它做评估。Agent 要用的配套也在里面：工具和工具策略、数据（Context）、评估和灰度发布、模型网关的接入。它是在两个开源项目上改出来的非官方衍生版本，定位是测试、开发环境的参考实现。

部署工具只接受 AWS 中国（宁夏）区域。从零部署、升级、卸载在这个区域的真实账户上各走通过一遍，哪些只在本机测试过见[版本和验证范围](#版本和验证范围)。

仓库不带模型，也不带数据源。模型只经你自备的 LiteLLM 网关接入。入口是公网 IP 加 8443 端口，证书由随部署生成的 CA 签发，每个用户的浏览器要导入一次，不涉及域名和备案。整套环境是单台控制台主机、单个区域，不做备份，出了问题用代码重新部署。没有内容筛查。

[![版本](https://img.shields.io/github/v/release/dawei008/Launchpad-CN-with-Context?label=版本&color=2563eb)](https://github.com/dawei008/Launchpad-CN-with-Context/releases)
[![许可](https://img.shields.io/badge/许可-Apache--2.0%20·%20MIT--0-64748b)](#来源与许可证)

## 功能概览

| 能力 | 内容 | 边界 |
|---|---|---|
| Agent 的创建、部署和运行 | 建 Agent 有三种办法：填表（自建 Harness，不写代码），让平台生成 Strands 代码，自带代码（zip 包、Dockerfile 或已有的 ECR 镜像）。三种都部署到 AgentCore Runtime。之后在“对话”里流式对话，在“运行监控”里看会话、链路、延迟和 Token 用量 | 一个 Agent 第一次构建要 5 到 15 分钟。升级平台不动已经部署的 Agent |
| 记忆 | 记忆按 Agent 和人分开存，有短期事件和长期记录。要 Agent 读你的文档，把文档接进 Context 的数据域，见[让 Agent 读文档](docs/deployment-guide/agent-documents.md) | 记忆是平台自建的，存在这套环境的 S3 和 OpenSearch 里，没有用 AgentCore Memory。有了长期记录之后向量模型不能换 |
| 工具、技能和工具策略 | 工具经 AgentCore Gateway 接进来，建 Agent 时从工具目录里勾。调外部工具用的凭证存在 AgentCore Identity 里。“资产目录”登记 Agent、MCP 工具和技能。谁能调哪个工具用 Cedar 策略定，每次判定都有记录 | 策略只判定经 Gateway 的调用，可以先只记录、不拦截。技能要批准之后才能挂到 Agent 上。你的业务系统的网络和凭证由你自己配 |
| 数据（Context） | 控制台里是“数据语义中心”。按数据域管企业数据：接 Glue 数据目录（经 Athena 查询）、JDBC 数据库，或者 S3 上的和直接上传的文档。JDBC 数据库里，PostgreSQL、MySQL、SQL Server、Redshift 在真实的实例上验证过。接上之后扫描表结构、归纳本体，指标的口径由你定。Agent 经 MCP 查它，每一问在“查询历史”里留一条记录 | Agent 用提问人本人的身份查，这个人在数据域里没有授权就被拒绝。授权按角色、表的允许名单、列的拒绝名单给。这两种名单由 SQL 防火墙在语句执行之前实施，不是数据库层面的权限。它拦住的是已知的绕过写法，不保证没有别的，所以它不能当作敏感列的唯一防线：敏感的列在数据库里也不要授权给数据服务的连接身份。结构性的加固在下一版。“演练场”只用于测试 |
| 评估和灰度发布 | 用数据集和评估器给 Agent 打分，线上的对话持续抽样来评。“生成评估方案”替你起草评估场景和评估器。新版本先灰度，和当前版本比过再放量 | 评估的裁判是模型网关上的一个模型，要先在“模型角色”里指定。起草的方案你确认之后才创建 |
| 模型接入 | 在“配置中心”登记模型网关和上面的模型，再指定平台各项工作用哪一个：Agent 的默认模型、评估的裁判、记忆抽取、向量模型 | 平台不内置模型，不调 AWS 的模型接口 |
| 账户和权限 | 所有人在随产品部署的 Keycloak 上登录。没有账户的人在登录页申请，管理员批准之后才能进。新批准的账户是业务用户，能对话、能用别人建好的 Agent，别的权限由管理员一项一项开 | 没有自助找回密码，由管理员用命令重置 |
| 程序调用 | 在控制台确认一次，取一枚访问凭证，程序凭它用你本人的身份调公开接口。仓库里有一个[命令行的示例客户端](launchpad/samples/api-client/README.md) | 凭证最长 7 天，3 天不用或者你登出就失效 |

控制台里每一页做什么，见[页面清单](docs/features.md)。

控制台顶栏有六个标签页，下面每个一张图。

“工作台”是登录后的第一页：看运行中的 Agent、数据域和评估通过率，从这里进各个模块。

![工作台：六个数、Agent 生命周期的六个入口、公告和服务状态](docs/assets/readme/workbench.png)

在“对话”里选一个运行中的 Agent 提问，回答流式返回，它调了哪个工具也列在回答上面。

![对话页：选中的 Agent、历史会话，和一轮调了数据工具的对话](docs/assets/readme/chat.png)

“Agent 中心”列出这套环境里的全部 Agent，新建、查看、编辑和删除都从这里进。

![Agent 中心的列表：名称、创建方式、状态、版本、创建者](docs/assets/readme/agents.png)

“数据语义中心”按数据域管数据：一个数据域有自己的数据源、本体和指标，开不开放给 Agent 也在这一页定。

![一个数据域的摘要和它的数据源](docs/assets/readme/data-domain.png)

“评估中心”的评估总览汇总各次评估的结果，按评估器看均分和不通过的条数。

![评估总览：评估数量、均分、通过率和各评估器的分数](docs/assets/readme/eval-overview.png)

“配置中心”登记模型网关、管账户：下图是管理员的“用户”页，账户申请在这里审批。

![配置中心的用户页：账户的统计和一条待审批的申请](docs/assets/readme/users.png)

## 架构

仓库里是两个产品合成的一个，共用一个登录和一个版本号。Launchpad 是控制台，管 Agent 的创建、部署、对话和评估。Context 管数据，命令和资源名里叫 COA。

```mermaid
flowchart TB
    user["用户的浏览器或程序"]
    idp["Keycloak<br/>统一登录"]
    llm["模型网关<br/>LiteLLM，自备"]
    store["记忆<br/>平台自建"]
    others["你接进来的别的工具"]
    sources[("企业数据源")]

    subgraph lp["Launchpad"]
        console["控制台和后端<br/>建 Agent、对话、评估"]
    end

    subgraph agentcore["Amazon Bedrock AgentCore"]
        runtime["Runtime<br/>Agent 在这里跑"]
        gateway["Gateway<br/>工具入口，工具策略在这里判定"]
    end

    subgraph coa["Context（COA）"]
        mcp["MCP 服务<br/>验提问人的令牌"]
        serve["问答和数据层<br/>生成查询，鉴权后执行"]
    end

    user -->|1 提问| console
    console -.->|2 换提问人的令牌| idp
    console -->|3 部署、调用| runtime
    runtime -->|模型| llm
    runtime --> store
    runtime -->|4 调工具| gateway
    gateway --> others
    gateway -->|5 带着提问人的令牌| mcp
    mcp -->|6 查询| serve --> sources
    serve -->|模型| llm
```

图上编了号的六步是一次带数据的提问。后端用提问人的登录向 Keycloak 换一枚 15 分钟的令牌，令牌随调用带给 Agent。数据工具的调用经 Gateway 转给 Context 的 MCP 服务，MCP 服务自己验这枚令牌，Context 再按这个人在数据域里的授权生成查询、执行。

## 部署

部署是一条命令 `lpcoa-deploy up`，它把整套环境装在一个 VPC 里：新建一个 VPC 时建 25 个 CloudFormation 栈，装进已有的 VPC 时建 24 个。它的计划给的时间是不出错 2 小时到 2 小时 15 分，第 1 到第 5 步是它之前的准备。这些资源从建地址栈那一步起计费，固定的开销主要在本体引擎的常驻容器、VPC 接口端点和图数据库上。会建哪些资源见手册的[常见问题](docs/deployment-guide/faq.md#装出来的是什么在账户里建了哪些东西)，每一步的细节见[安装](docs/deployment-guide/install.md)一篇。

命令都在一台 Linux 机器上、仓库目录里敲，这台机器下面叫操作机。

### 1. 准备条件

| 项目 | 要求 |
|---|---|
| AWS 账户和权限 | 一个 AWS 中国区账户，和这个账户里挂着 AdministratorAccess 策略的 IAM 用户的访问密钥。账户不允许发放这份策略时改挂仓库里的策略文件，见手册的[账户和权限](docs/deployment-guide/install.md#账户和权限)。全部资源建在宁夏区域，部署命令不接受别的区域 |
| 账户里的前置 | CDK 引导栈（CDKToolkit）要先有，部署命令不替你建，第 3 步核对。OpenSearch 的服务关联角色在第 3 步建 |
| 配额 | 4 个弹性 IP，1 个 VPC，CloudWatch Logs 的资源策略空出 1 条，Lambda 的未预留并发至少 20。装进已有的 VPC 时是 3 个弹性 IP，不占 VPC 的配额 |
| 操作机 | 一台 x86_64 的 Ubuntu 24.04，磁盘留 15 GB。它要能访问 GitHub、PyPI、crates.io、PyTorch 的下载站和 AWS 中国区的接口，部署期间一直开着 |
| 模型网关 | 一个 LiteLLM 网关，接口是 OpenAI 兼容的，地址是公网上能访问的 HTTPS 地址、以 /v1 结尾，上面有一个支持工具调用的对话模型和一个向量模型。准备好它的地址、一把密钥和这两个模型的名字 |
| 要预先存的密钥 | 两样，第 5 步由你存进账户：模型网关的密钥，内置应急管理员的密码 |
| 仓库访问 | 能从 GitHub 克隆这个仓库。公开的仓库不用登录；从一份没有公开的副本部署时，要有它的读权限，找那份副本的所有者要 |
| 四个名字 | 命令里的资源前缀是 coa3，环境名是 v3，工作目录是 ~/lpcoa/v3，AWS 配置名是 lpcoa。这四个名字你来定，换了就把命令里的一起换掉，由它们拼出来的名字跟着变，比如存应急管理员密码的那个参数。前缀是小写字母开头的 2 到 16 个小写字母或数字，必须是这个账户里没用过的。环境名是小写字母开头、不超过 3 个字符的小写字母或数字。两个名字部署之后都不能改 |

### 2. 克隆仓库，装工具

把仓库取下来，切到要部署的版本。`<版本>` 换成[发布页](https://github.com/dawei008/Launchpad-CN-with-Context/releases)上最新的版本号。

```sh
sudo apt-get install -y git
git clone https://github.com/dawei008/Launchpad-CN-with-Context.git
cd Launchpad-CN-with-Context
git checkout v<版本>
```

部署命令只认标签，检出要在标签上、没有没提交的改动。不要下载发布页上的源码压缩包。从这里起，所有命令都在仓库目录里敲。

再装工具。最后一行装 Rust 时会问装哪一种，按回车选默认的。AWS CLI 要第 2 版，照 [AWS 的安装说明](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)装。装完开一个新终端。

```sh
sudo apt-get install -y git make curl unzip openssl python3-pip gcc-aarch64-linux-gnu
python3 -m pip install --user --upgrade --break-system-packages boto3
curl -LsSf https://astral.sh/uv/install.sh | sh
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
```

### 3. 配 AWS 凭证，核对账户里的前置

第一条把这个用户的访问密钥存成一份配置，它依次问访问密钥、私有密钥和区域，区域填 `cn-northwest-1`。后面四条看账户，其中倒数第二条建 OpenSearch 的服务关联角色。

```sh
aws configure --profile lpcoa
aws sts get-caller-identity --profile lpcoa --region cn-northwest-1 \
  --query '[Account,Arn]' --output text
aws cloudformation describe-stacks --profile lpcoa --region cn-northwest-1 \
  --stack-name CDKToolkit --query 'Stacks[0].StackStatus' --output text
aws iam create-service-linked-role --profile lpcoa --region cn-northwest-1 \
  --aws-service-name opensearchservice.amazonaws.com
aws lambda get-account-settings --profile lpcoa --region cn-northwest-1 \
  --query AccountLimit.UnreservedConcurrentExecutions
```

| 命令 | 看到什么算对 |
|---|---|
| 看身份的一条 | 打印的账户号是要部署的那个账户，ARN 以 `arn:aws-cn:` 开头 |
| 看 CDK 引导栈的一条 | `CREATE_COMPLETE` 或 `UPDATE_COMPLETE` |
| 建服务关联角色的一条 | 建出角色。账户里已经有这个角色时它报 `InvalidInput`，接着往下做 |
| 看 Lambda 并发的一条 | 不小于 20 |

弹性 IP、VPC 和日志资源策略这三项配额，由部署命令在建第一个栈之前核对，哪一项不够它就停下说差多少。

### 4. 生成输入文件，填五项

下面这条不连云，它建出工作目录，在里面写一份输入文件 `up.env`。工作目录部署之后要留着，升级和卸载都要它。

```sh
integration/deploy/lpcoa-deploy init --coa-prefix coa3 --env v3 --work ~/lpcoa/v3
```

用编辑器打开这份文件，把五处尖括号里的占位换成你的值，别的项不动。

| 变量 | 填什么 |
|---|---|
| `SCL_LLM_BASE_URL` | 模型网关的地址，以 /v1 结尾，不带凭证 |
| `UP_LLM_API_KEY_SECRET` | `coa3-v3-llm-api-key`。第 5 步用这个名字存模型网关的密钥 |
| `UP_MODEL_LLM` | 对话模型在网关上的名字，数据问答和生成 SQL 用它 |
| `UP_MODEL_EMBEDDING` | 向量模型在网关上的名字，建成之后不能换 |
| `UP_OPERATOR_CIDR` | 操作机的公网出口地址加 /32，地址用 `curl -s https://checkip.amazonaws.com` 查。控制台主机另有一个直连入口，只对这个地址开放 |

别的不填，部署就新建一个 VPC，网段是 10.1.0.0/16。要换网段，或者要装进已有的 VPC，照手册[安装](docs/deployment-guide/install.md#4-生成输入文件填五项)一篇第 4 步的“网络：新建还是用已有的 VPC”填。

### 5. 存两样密钥

这两样由你本人存进账户，部署命令只看它们在不在，不读它们的值。

第一样是模型网关的密钥，同一把要放两处：数据问答的服务读 Secrets Manager 的对象，控制台调模型时读参数库里带着环境名和提供方名字的参数。下面第二条停下来等你粘贴密钥，屏幕上不显示，粘贴后按回车，只粘贴这一次。第三条打印一个 ARN，第四条打印 1，就是两处都存好了。参数名里的 `litellm` 是提供方的名字，第 7 步登记提供方时填同一个。最后一行不能省。

```sh
umask 077
read -rs -p '模型网关的密钥：' K && printf '%s' "$K" > ~/lpcoa/v3/.llm-key && unset K && echo
aws secretsmanager create-secret --profile lpcoa --region cn-northwest-1 \
  --name coa3-v3-llm-api-key --secret-string file://$HOME/lpcoa/v3/.llm-key \
  --query ARN --output text
aws ssm put-parameter --profile lpcoa --region cn-northwest-1 --name launchpad-litellm-v3-api-key \
  --type SecureString --value file://$HOME/lpcoa/v3/.llm-key --query Version --output text
rm -f ~/lpcoa/v3/.llm-key
umask 022
```

第二样是内置应急管理员（local-admin）的密码，统一登录出故障时用它进控制台。下面这条随机生成密码，存成参数库的一个 SecureString 参数，打印 1 就是存好了。

```sh
aws ssm put-parameter --profile lpcoa --region cn-northwest-1 \
  --name launchpad-console-password-v3 --type SecureString \
  --value "$(openssl rand -base64 30)" --query Version --output text
```

### 6. 看计划，部署

`v$(cat VERSION)` 会变成这份检出的版本号，不用改。操作机不要休眠。

```sh
integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 --profile lpcoa \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --plan
nohup setsid integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 \
  --profile lpcoa --tag v$(cat VERSION) --work ~/lpcoa/v3 > ~/lpcoa/v3/up.log 2>&1 &
tail -f ~/lpcoa/v3/up.log
```

| 命令 | 作用 |
|---|---|
| 第一条，带 --plan | 不连云，什么都不改。列出 83 步、要建的栈和每一步的命令 |
| 第二条，真的部署 | 先做只读的核对，全过了才建东西。它在后台跑，终端断了照常跑 |
| 第三条 | 看日志。按 Ctrl-C 退出它，部署不受影响 |

做完时日志的最后一段以“两个产品都起来了”开头，前面一行是 `[83/83] finish`。停下时最后一段以“停在第 N 步”开头，后面写着原因和接着做的命令。它不重试也不回滚，已经建好的都留着。处理完原因，把第二条命令原样再敲一遍，它从停下的那一步接着做。

### 7. 登录控制台，登记模型网关

控制台的地址用下面这条查，打印出来的那个以 :8443 结尾的地址就是。

```sh
integration/deploy/lpcoa-deploy inputs show --coa-prefix coa3 --env v3 --profile lpcoa \
  --values | grep SCL_LAUNCHPAD_ORIGIN
```

1. 导入 CA 证书。证书在 `~/lpcoa/v3/entry-ca.pem`，把它拷到你用浏览器的那台电脑上。Windows 上把它改名成 `entry-ca.crt` 再双击，装进“受信任的根证书颁发机构”。macOS 上拖进“钥匙串访问”，设为“始终信任”。导入后重开浏览器。
2. 打开控制台地址，浏览器直接到统一登录的登录页。登录名填 `admin`。临时密码在 Secrets Manager 的对象 `coa3-v3-idp/initial-admin-password` 里，到 AWS 控制台的 Secrets Manager 里打开它看。登录后按提示换成自己的密码，至少 12 位。
3. 在“配置中心”的“模型”里点“添加提供方”，名字填 `litellm`，填模型网关的地址，“API 密钥”留空，保存。在它的卡片上点“注册凭证”，卡片显示“已配置”：控制台用的是第 5 步存进参数库的那一份。再点“探测”，状态是“可达”才往下做。
4. 点“添加模型”，登记对话模型和向量模型。再到“模型角色”页签，给“Agent 默认模型”选对话模型，给“向量模型”选向量模型，Agent 的长期记忆要用它。评估裁判、记忆抽取这些别的角色跟随“Agent 默认模型”，页面上写着“跟随 Agent 默认”，想给哪一项单独指定模型，在同一个页签里选。
5. 到“Agent 中心”新建一个 Agent，“选择方式”和模型都用默认的。第一次构建要 5 到 15 分钟。部署完在“对话”里选它，问“17 加 25 等于多少”，它答 42。

要让 Agent 查业务数据，在“数据语义中心”创建数据域，表单里“开放给 Agent”默认勾着。再由数据域的所有者在“权限”页上把角色授给人。别人在登录页点“申请账户”，你在“配置中心”的“用户”里批准。要让 Agent 读公司的文档，见部署手册的[让 Agent 读文档](docs/deployment-guide/agent-documents.md)。

## 首次部署验收

下面四件事都看到了，这套环境就可以交给人用：

1. 换一台没装过证书的电脑，从 `<控制台地址>/downloads/coa-entry-ca.pem` 下载 CA 证书，核对指纹、导入之后，控制台和登录页都不告警。指纹用 `openssl x509 -in ~/lpcoa/v3/entry-ca.pem -noout -fingerprint -sha256` 取。
2. 第一个管理员 admin 能登录，“配置中心”的“模型”里提供方是“可达”，“模型角色”页签里“Agent 默认模型”和“向量模型”有值，别的角色写着“跟随 Agent 默认”。
3. 第 7 步建的 Agent 答出了 42。
4. 一个有授权的人问 Agent 一句数据域里的数，得到答案，“数据语义中心”的“查询历史”里有这一问的记录。另一个没有授权的人问同一句，Agent 的工具调用被拒绝，它回答没有权限。

第 4 条要一个开放给 Agent 的数据域和两个普通账户，做法在手册的[怎么让 Agent 查业务数据](docs/deployment-guide/faq.md#怎么让-agent-查业务数据)和[怎么给别人开账户](docs/deployment-guide/faq.md#怎么给别人开账户)。不要拿 admin 当有授权的人，它在数据服务里什么都能读。没有业务数据源时只做前三条。

## 升级和卸载

升级是把检出切到新版本的标签，再敲下面这条，工作目录不变。它算出新版本会改动哪些资源，然后停下等你读，这时两个产品都还没有被改动。怎么读、怎么确认，照手册的[升级](docs/deployment-guide/upgrade.md)一篇，先读[版本说明](docs/deployment-guide/release-notes.md)里目标版本的一节。

```sh
integration/deploy/lpcoa-deploy upgrade --coa-prefix coa3 --env v3 \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --profile lpcoa
```

卸载不是一条命令，实测 2 小时 24 分钟，删掉的数据和三个公网地址拿不回来。照手册的[卸载](docs/deployment-guide/uninstall.md)一篇做。

## 常见问题

部署命令停下时，日志的最后几行写着停在哪一步、为什么、下一步敲什么，先照它做。不要删栈，不要换一个工作目录重来。

| 现象 | 优先核对 |
|---|---|
| 部署命令一开头就拒绝运行 | 日志里是“拒绝运行”和一条条原因，这时账户里什么都没动。核对四样：检出在标签上并且干净；输入文件里没有剩下的尖括号占位；两样密钥都存了，应急管理员的密码是 SecureString 参数；前缀在这个账户里没用过 |
| 说找不到 CDK 引导栈，或者配额不够 | 账户没做过 CDK 引导，或者弹性 IP、VPC、Lambda 并发的配额不够。引导的命令和配额码在手册的[常见问题](docs/deployment-guide/faq.md#账户里的前置不满足怎么办) |
| 账户里已经有 VPC 用着 10.1.0.0/16 | 新建的 VPC 默认用这一段。在输入文件里去掉 `LPCOA_VPC_CIDR` 那一行行首的井号，换一个不重叠的网段 |
| 停在 `snapshot-phase-1` 或 `snapshot-after`，说账户里原有的东西变了 | 部署期间账户里别的环境的栈、网关或运行时有变化。在 CloudTrail 里查清是谁改的，不是这次部署改的才放行。查法和放行的命令在手册的[常见问题](docs/deployment-guide/faq.md#停在快照比对说账户里原有的东西变了怎么办) |
| 一次调用超时，或者操作机断网了 | 把同一条命令原样再敲一遍，不加别的选项 |
| 浏览器说证书不受信任 | 这台电脑导入 CA 证书了没有，导入之后重开浏览器了没有 |

别的现象查手册的[常见问题](docs/deployment-guide/faq.md)。命令停下了、当天不接着做时，构建主机开着、在计费，关它的命令在[这一条](docs/deployment-guide/faq.md#命令停在半路构建主机怎么关)里。

## 版本和验证范围

| 项目 | 说明 |
|---|---|
| 当前版本 | 见页首的徽章和[发布页](https://github.com/dawei008/Launchpad-CN-with-Context/releases)。本文的部署做法适用于 1.0.8 和之后的标签。从 1.0.11 升到 1.0.12 照手册的[升级](docs/deployment-guide/upgrade.md)一篇做，先读[版本说明](docs/deployment-guide/release-notes.md)里 1.0.12 的一节 |
| 真实环境 | 在真实环境上验证过的，都在宁夏区域的真实账户上。**用 1.0.12 的代码做的**：一套装进已有 VPC 的 1.0.11 环境照手册升到这一版，41 步做完，统一登录和入口没有探到中断，控制台后端重启时约 4 秒不可用；从零安装一套新建 VPC 的环境，83 步装成；两次都只挂仓库里的策略文件，部署身份没有一次调用被拒，验收工具的各项都过。这一版修的几处记忆越权，升级之前都做得成，升级、收窄之后和新装的环境上都被拒。细节和没有验到的在手册版本说明 1.0.12 一节的[验证到什么程度](docs/deployment-guide/release-notes.md#验证到什么程度)里。**用 1.0.11 的代码做的**：一套装进已有 VPC 的 1.0.10 环境照手册升到这一版，最后一遍 41 步做完，统一登录和入口没有探到中断，控制台后端重启时约 4 秒不可用，只挂仓库里的策略文件；数据令牌在 Gateway 和数据服务运行时的应用日志里只有密文；从零安装一套新建 VPC 的环境，83 步装成，验收工具的各项都过。细节和没有验到的在手册版本说明 [1.0.11 一节](docs/deployment-guide/release-notes.md#1011)的“验证到什么程度”里。**用 1.0.10 的代码做的**：从零安装一套新建 VPC 的环境，79 步一次做完，只挂仓库里的策略文件，部署工具没有一次调用被拒，验收工具的各项第一次就过；这一套照手册卸到底，其中 8 小时多是等平台放掉运行时的网卡，卸载脚本的一处毛病在这一次查出、这一版改了。一套装进已有 VPC 的 1.0.9 环境照手册升到这一版，37 步做完，一次性步骤逐条照做，只挂仓库里的策略文件，升级命令没有一次调用被拒；换统一登录的任务时统一登录不可用约 90 秒，已经登录的人不用重新登录，入口没有探到中断，控制台后端重启时 6 秒不可用。升级之后这一版改了的每一项都在这套环境上验过，验收工具的各项通过；Gateway 和运行时开了应用日志时令牌会被记下，这一版认得出、拦得住，也在这套环境上验过。细节和没有验到的在手册版本说明 [1.0.10 一节](docs/deployment-guide/release-notes.md#1010)的“验证到什么程度”里。**用 1.0.9 的代码做的**：从零安装一套新建 VPC 的环境，79 步一次做完，只挂仓库里的策略文件，部署工具没有一次调用被拒，验收工具的各项第一次就过；这一套再照手册卸到底，没有一次调用被拒，账户共用的设置回到装之前。一套装进已有 VPC 的 1.0.8 环境照手册升到这一版，37 步做完，一次性步骤逐条照做，统一登录和入口没有探到中断，控制台后端重启时不到 6 秒不可用，只挂仓库里的策略文件，升级命令没有一次调用被拒；升级之后这一版改了的每一项都在这套环境上验过；只差大小写的 CTE 名字在一个真实的 SQL Server 实例上重放过。细节和没有验到的在手册版本说明 [1.0.9 一节](docs/deployment-guide/release-notes.md#109)的“验证到什么程度”里。**用 1.0.8 的代码做的**：从零安装，两套同时装，一套新建 VPC，一套装进已有的 VPC，各 79 步做完，只挂仓库里的策略文件，部署工具没有一次调用被拒。升级命令在一套用更早的代码装的环境上走通：37 步，一次性步骤逐条照清单做完，没有一步绕过或由人替做，环境的 VPC 和固定地址没有变；换统一登录的任务时统一登录不可用 88 秒，入口没有探到中断，已经登录的人不用重新登录。控制台主机栈换到按 ID 接收网络的模板真执行了一次，45 秒，主机没有停、没有被替换。升级之后以用户的身份在控制台里走了十二条功能，十一条通过，一条只看到一部分；Agent 按提问人的身份读到了数据，不带提问人令牌的调用被拒绝。表的允许名单和列的拒绝名单在 Glue 数据目录、PostgreSQL 17、MySQL 8.4、SQL Server 2019、Redshift Serverless 五种真实实例上问了 177 问，带限制的账户得到的回答里没有被禁的值。两套装好之后各做了一遍验收，每一项都通过；验收工具不做的几步（第一个管理员的首次登录和浏览器里的几步）由一个人在装进已有 VPC 的那一套上用浏览器做过，没有发现问题。装进已有 VPC 的那一套把同一个版本重新部署了一遍，一个镜像在构建主机上构建并推送，统一登录和入口没有探到中断。新建 VPC 的那一套照手册卸到底：2 小时 10 分钟，VPC 栈一次删成，账户共用的设置没有被动过。每一项的细节和没有验到的部分在手册版本说明的 [1.0.8 一节](docs/deployment-guide/release-notes.md#108)的“验证到什么程度”里。**用 1.0.8 发布之前的代码做过、之后没有重做的**：入口证书的续期照手册做过一次：16 分钟，没有一步放行或由人替做，统一登录和入口没有探到中断，控制台后端重启时 6 秒不可用，CA 不变，续期之前登录着的会话接着用。数据服务的每一种数据来源都接过真实的实例：Glue 数据目录里的普通表、Iceberg 表和视图，RDS 上的 MySQL 8.4、PostgreSQL 17、SQL Server 2019，Redshift Serverless，S3 上的和直接上传的文档，以及跨两个数据源的问题。每种都照页面接入、扫描、归纳本体、定带小数的指标，在演练场的两种模式和 Agent 里提问，问出来的数字和手算的逐项对过；要求改数据的提问都被拒绝。语句里的小数字面量、SQL Server 上的排序和分组、PostgreSQL 和 Redshift 上取日期的一部分、MySQL 和 Redshift 上去重后拼成一行都出数且对。首页的六张截图拍自发布之前的一次构建，图上右上角的构建号是那次构建的提交 |
| 本机测试 | 1.0.9 改了的部分里只在本机测试过的，写在版本说明 1.0.9 一节。1.0.8 只在本机测试过的：卸载的策略文件和脚本里这一次补上的动作中，删运行时的端点和删数据源的事件规则；别的几处在真实环境上重做了没做成的那几步，没有用补好的文件从头卸过一次。重置密码的两条命令。主机栈更新的 `--replace-role-policy` 选项。Ubuntu 24.04 这个操作机版本，装工具和看计划在容器里做过，完整的部署没有在它上面做过。资产目录里把一条六个工具的记录改写成七个。没有在真实环境上验证过的：两套同时装时，两边同时写数据湖管理员名单、被对方盖掉之后重写的那一段，两次安装里两边的写入都错开了；两套撞上同一个镜像标签之后的重做；在一个没有构建过这些镜像的账户里从零构建全部镜像的用时，这次的两套安装用的镜像已经在账户里；主机地址是栈自己持有的弹性 IP 的那种主机栈换模板；升级之后退回上一个版本；Redshift 的预置集群，Glue 里自建的联邦目录（包括 DynamoDB），跨账户的角色，PDF 和 DOCX 文档 |
| 自动测试 | 发布标签打在整套 `make verify` 通过的提交上。它覆盖两个产品的测试、宁夏区域的模板合成和部署工具 |

## 来源与许可证

这个产品是在两个开源项目上改出来的，谢谢它们的作者。现在它独立开发，不跟上游同步。它是非官方的衍生版本，与两个上游项目的发布方没有关联，也不代表它们。

| 目录 | 上游 | 许可 |
|---|---|---|
| launchpad/ | [aws-samples/sample-agentcore-launchpad](https://github.com/aws-samples/sample-agentcore-launchpad) | MIT-0（[launchpad/LICENSE](launchpad/LICENSE)） |
| coa/ | [aws/context-ontology-accelerator](https://github.com/aws/context-ontology-accelerator) v0.3.11 | Apache-2.0（[coa/LICENSE](coa/LICENSE)、[coa/NOTICE](coa/NOTICE)） |

整个仓库按 Apache-2.0 发布（[LICENSE](LICENSE)），版权所有 2026 dawei008。它覆盖新写的部分（platform/、integration/、tools/、docs/ 四个目录），以及对两个上游的修改和新增。上游各自的许可文件留在所在目录，来源和署名见 [NOTICE](NOTICE)，改过而带不了声明的上游文件列在 [MODIFICATIONS.md](MODIFICATIONS.md)。Context 的依赖里有一项 LGPL-3.0 的组件，见 [coa/README.md](coa/README.md)。

改代码之前读 [CONTRIBUTING.md](CONTRIBUTING.md)，安全问题照 [SECURITY.md](SECURITY.md) 报告。

*In English: an agent platform on Amazon Bedrock AgentCore for the AWS China (Ningxia) Region. Build, deploy, run and evaluate agents, with tools and policy, a governed data layer and a model gateway. An unofficial derivative, a reference implementation for test and development environments. The docs are in Chinese.*
