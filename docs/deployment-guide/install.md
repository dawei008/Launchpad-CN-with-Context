# 安装

照这一篇，在自己的 AWS 中国区账户里把 Launchpad-CN with Context 从零装起来，做到管理员登录、第一个 Agent 答话为止。它对应 1.0.8 和之后的版本。这里只写一切正常时要做的步骤，别的情况都在 [FAQ](faq.md) 里。装出来的是两个产品：Launchpad 是控制台，Context 管数据，命令和资源名里叫它 COA。

## 1. 准备条件

| 项目 | 要求 |
|---|---|
| AWS 账户 | 一个中国区账户。全部资源建在宁夏区域（cn-northwest-1）。不需要域名和 ICP 备案 |
| 权限 | 见下面的[账户和权限](#账户和权限) |
| 账户里要先有的 | CDK 引导栈（CDKToolkit）和 OpenSearch 的服务关联角色，第 3 步核对。Bedrock AgentCore 在这个账户的宁夏区域能用，核对的命令在 [FAQ](faq.md#怎么确认-agentcore-在这个账户里能用) |
| 配额 | 空出 4 个弹性 IP、1 个 VPC、1 条 CloudWatch Logs 资源策略，Lambda 的未预留并发不小于 20。装进已有的 VPC 时是 3 个弹性 IP，不占 VPC 的配额。新建 VPC 时，区域列出的第一个可用区里还要空出 1 个 NAT 网关的名额，每个可用区默认 5 个 |
| VPC | 一套环境装在一个 VPC 里。部署新建一个；要装进已有的 VPC，第 4 步填它的 ID，对它的要求见 [FAQ](faq.md#装进已有的-vpc-要满足什么)，其中 KMS 接口端点那一行部署命令不替你核对 |
| 模型网关 | OpenAI 兼容，地址是公网可达的 HTTPS 地址、以 /v1 结尾。地址不能是宁夏区域 API Gateway 公开接口的默认地址（`….execute-api.cn-northwest-1.amazonaws.com.cn`）：环境的 VPC 里这类名字都解析到只服务私有接口的端点，连不上，给它配自定义域名（[已知问题](release-notes.md)）。要它的地址、一把密钥、一个支持工具调用的对话模型的名字和一个向量模型的名字 |
| 操作机 | 一台 x86_64 的 Ubuntu 24.04 机器，磁盘留 15 GB，部署期间一直开着。所有命令都在它上面敲。它要能从 GitHub 克隆这个仓库：公开的仓库不用登录；从一份没有公开的副本部署时，用在那份副本上有读权限的 GitHub 身份克隆 |
| 网络 | 操作机直接访问公网，出口不按地址限制。它要访问 Ubuntu 的软件源、GitHub、PyPI、crates.io、astral.sh、sh.rustup.rs、awscli.amazonaws.com、checkip.amazonaws.com、download.pytorch.org 和 AWS 中国区的接口。用户的浏览器要能访问控制台和数据入口两个公网地址的 8443 端口，地址在第 7 步查 |
| 四个名字 | 命令里的 coa3、v3、~/lpcoa/v3、lpcoa 是示例，依次是资源前缀、环境名、工作目录、AWS 配置名。你来定，换了就把命令里的一起换掉。前缀是小写字母开头的 2 到 16 个小写字母或数字，环境名是小写字母开头、不超过 3 个字符的小写字母或数字，部署之后都不能改。前缀在这个账户里不能和别的环境重复，同版本的第二套环境也要另起一个；每套环境用自己的工作目录 |

### 账户和权限

部署、升级、卸载都用同一个身份做：这个账户里挂着 AWS 托管策略 AdministratorAccess 的 IAM 用户，第 3 步要它的访问密钥。账户管理员用自己的 AWS 配置敲下面这一条把策略挂上，命令里的 `lpcoa-admin` 是管理员的配置名。账户不允许发放这份策略时，改挂仓库里的策略文件，命令在 [FAQ](faq.md#账户不允许发放-administratoraccess-怎么办)。

```sh
aws iam attach-user-policy --profile lpcoa-admin --region cn-northwest-1 \
  --user-name <部署用的用户名> --policy-arn arn:aws-cn:iam::aws:policy/AdministratorAccess
```

## 2. 克隆仓库，装工具

部署命令在仓库里，它只认发布标签。`<版本>` 换成[发布页](https://github.com/dawei008/Launchpad-CN-with-Context/releases)上最新的版本号。

```sh
sudo apt-get install -y git
git clone https://github.com/dawei008/Launchpad-CN-with-Context.git
cd Launchpad-CN-with-Context
git checkout v<版本>
```

最后一条打印 `HEAD is now at` 开头的一行就对了。克隆的是一份没有公开的副本时，把地址换成它的，用 SSH 地址或访问令牌都可以；部署命令不连 Git 的远程，只看这份检出在不在标签上。之后的命令都在这个目录里敲。部署命令是 Python 写的，还要在操作机上交叉编译控制台主机用的一个 ARM64 程序，所以装下面这些。最后一行问装哪一种时按回车。

```sh
sudo apt-get install -y git make curl unzip openssl python3-pip gcc-aarch64-linux-gnu
python3 -m pip install --user --upgrade --break-system-packages boto3
curl -LsSf https://astral.sh/uv/install.sh | sh
curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh
```

再照 [AWS 的安装说明](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)装 AWS CLI 第 2 版，它的安装包用上面装的 `unzip` 解开。然后开一个新终端，回到仓库目录，看三样，第二条打印 True：

```sh
aws --version                # 以 aws-cli/2 开头
python3 -c "import boto3; print('bedrock-agentcore-control' in boto3.Session().get_available_services())"
uv --version && cargo --version    # 两个版本号
```

## 3. 配 AWS 凭证，核对账户里的前置

部署命令用你的身份建资源。第一条依次问访问密钥、私有密钥和区域，区域填 `cn-northwest-1`。后四条核对账户，其中倒数第二条建 OpenSearch 的服务关联角色。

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
| 看身份的一条 | 要部署的那个账户的账户号，和一个以 `arn:aws-cn:` 开头的 ARN |
| 看 CDK 引导栈的一条 | `CREATE_COMPLETE` 或 `UPDATE_COMPLETE` |
| 建服务关联角色的一条 | 新建的角色，或者报 `InvalidInput` 说角色名已被占用 |
| 看 Lambda 并发的一条 | 不小于 20 的数 |

哪一条不是这样，见 FAQ 的[账户里的前置不满足怎么办](faq.md#账户里的前置不满足怎么办)。弹性 IP、VPC、日志资源策略和 NAT 网关那个可用区的配额由部署命令在建第一个栈之前核对，不够就停下，说差几个、配额码是哪个。

## 4. 生成输入文件，填五项

输入文件告诉部署命令模型网关在哪、环境装进哪个 VPC。下面这条建出工作目录，在里面写一份输入文件 `up.env`，打印“写好了”。

```sh
integration/deploy/lpcoa-deploy init --coa-prefix coa3 --env v3 --work ~/lpcoa/v3
```

用编辑器打开这份文件，把五处尖括号里的占位换成你的值，别的不动。有没填的项，第 6 步看计划时会拒绝运行并列出来：

| 变量 | 填什么 |
|---|---|
| `SCL_LLM_BASE_URL` | 模型网关的地址，以 /v1 结尾 |
| `UP_LLM_API_KEY_SECRET` | `coa3-v3-llm-api-key`，第 5 步用这个名字存模型网关的密钥 |
| `UP_MODEL_LLM` | 对话模型在网关上的名字 |
| `UP_MODEL_EMBEDDING` | 向量模型在网关上的名字，建成之后不能换 |
| `UP_OPERATOR_CIDR` | 操作机的公网出口地址加 /32，在操作机上用 `curl -s https://checkip.amazonaws.com` 查 |

**模型网关的密钥：控制台读已有的参数。** 参数库里已经有一个存着这把密钥的 SecureString 参数时（另一套环境在用的那一个就行），去掉 `LPCOA_MODEL_KEY_PARAMETER` 那一行行首的 `#`，填它的名字。这是更省事的做法：第 5 步不用为控制台再存一份。对这个参数的要求见 FAQ 的[模型网关的密钥为什么放两处](faq.md#模型网关的密钥为什么放两处能不能在界面上敲)。

**网络：新建还是用已有的 VPC。** 整套环境装在一个 VPC 里，是哪一个也在这份文件里定。两种做法选一种：

- 新建一个 VPC：什么都不用填。部署建一个栈 `lpcoa-v3-vpc`，网段是 `10.1.0.0/16`。它里面到 AWS 各服务的调用经一个 NAT 网关走公网端点，NAT 按流量计费，这一条和只有一个 NAT 网关的后果见[已知问题](release-notes.md)。要换网段，去掉 `LPCOA_VPC_CIDR` 那一行行首的 `#` 填上：/16 到 /22 的私有地址段，不和账户里已有的 VPC 重叠，不和 `192.0.2.0/24` 重叠。
- 装进已有的 VPC：先照 FAQ 的[装进已有的 VPC 要满足什么](faq.md#装进已有的-vpc-要满足什么)备好这个 VPC，用那里的只读命令查过。要求里有一个开了私有 DNS 的 execute-api 接口端点，它对整个 VPC 生效：VPC 里别的程序调 API Gateway 公开接口的默认地址会调不通（[已知问题](release-notes.md)），这个 VPC 和别的程序共用时先看这一条。然后去掉 `LPCOA_GIVEN_VPC_ID`、`LPCOA_GIVEN_PUBLIC_SUBNET_IDS`、`LPCOA_GIVEN_PRIVATE_SUBNET_IDS`、`LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID` 四行行首的 `#` 填上，四项都填。那条只读命令要你给出网地址时，再填 `LPCOA_GIVEN_VPC_EGRESS_CIDR`。

## 5. 存两样密钥

部署出来的服务要用两样密钥，值由你存进账户，部署命令只看它们在不在。第一样是模型网关的那一把密钥，它要放两处：数据问答的服务从 Secrets Manager 的对象里读，控制台调模型时从参数库里按环境名和提供方的名字找，两个产品各读各的。下面第二条停下来等你粘贴，屏幕上不显示，粘贴后按回车，只粘贴这一次：第三条把它存成对象，打印一个 ARN；第四条存成参数，打印 1。参数名里的 `litellm` 是提供方的名字，第 7 步在控制台里登记提供方时填同一个。第 4 步填了 `LPCOA_MODEL_KEY_PARAMETER` 的不敲第四条。第二样是最后一条随机生成的密码，打印 1 就是存好了。它是内置应急管理员（local-admin）的，统一登录出故障时才用，和第 7 步登录的 admin 不是同一个账户。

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
aws ssm put-parameter --profile lpcoa --region cn-northwest-1 \
  --name launchpad-console-password-v3 --type SecureString \
  --value "$(openssl rand -base64 30)" --query Version --output text
```

## 6. 看计划，部署

第一条只看方案，不连云，不改任何东西。新建 VPC 时它列出要建的 25 个栈和 83 步，装进已有的 VPC 时是 24 个栈，没有 `lpcoa-v3-vpc`；它给的时间是不出错 2 小时到 2 小时 15 分。第二条才部署，从它建地址栈起开始计费。它在后台跑，终端断了也不停。第三条看它的日志，按 Ctrl-C 退出看日志，部署不受影响。

```sh
integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 --profile lpcoa \
  --tag v$(cat VERSION) --work ~/lpcoa/v3 --plan
nohup setsid integration/deploy/lpcoa-deploy up --coa-prefix coa3 --env v3 \
  --profile lpcoa --tag v$(cat VERSION) --work ~/lpcoa/v3 > ~/lpcoa/v3/up.log 2>&1 &
tail -f ~/lpcoa/v3/up.log
```

日志的最后一段以“两个产品都起来了”开头、前一行是 `[83/83] finish`，就是部署好了。最后一段以“停在第 N 步”开头时，见 FAQ 的[部署中途停下了怎么接着做](faq.md#部署中途停下了怎么接着做)。

## 7. 登录控制台，登记模型网关

```sh
integration/deploy/lpcoa-deploy inputs show --coa-prefix coa3 --env v3 --profile lpcoa \
  --values | grep SCL_LAUNCHPAD_ORIGIN
```

它打印的那个以 :8443 结尾的地址是控制台地址。把命令末尾的词换成 `LPCOA_ENTRY_ORIGIN`，打印的是数据入口的地址，登录页在它上面。两个地址默认对全网开放，登录页上的“申请账户”默认开着：谁能申请、怎么关掉，见[谁能申请账户，怎么把申请关掉](faq.md#谁能申请账户怎么把申请关掉)。

1. 导入 CA 证书。证书是这套环境自己的 CA 签的，文件是 `~/lpcoa/v3/entry-ca.pem`，把它拷到你用浏览器的电脑上。Windows 上把它改名成 `entry-ca.crt` 再双击，装进“受信任的根证书颁发机构”。macOS 上拖进“钥匙串访问”，设为“始终信任”。别的浏览器见 [FAQ](faq.md#浏览器说证书不受信任怎么办)。重开浏览器，打开控制台地址，看到登录页、浏览器不告警就对了。
2. 打开控制台地址就到统一登录的登录页，登录名、密码和“申请账户”都在这一页上。登录名填 `admin`。临时密码在 Secrets Manager 的对象 `coa3-v3-idp/initial-admin-password` 里，到 AWS 控制台的 Secrets Manager 里打开它看。登录后按提示换成自己的密码，至少 12 位。回到控制台的“工作台”就是登录成功。
3. 在“配置中心”的“模型”里点“添加提供方”，名字填 `litellm`，地址填第 4 步的那个模型网关地址，“API 密钥”留空，保存；第 4 步填了 `LPCOA_MODEL_KEY_PARAMETER` 的，保存之前在“SSM 参数（名称）”里填那个参数的名字。在这个提供方的卡片上点“注册凭证”，卡片显示“已配置”：控制台用的是参数库里的那一份。再点“探测”，状态是“可达”。
4. 点“添加模型”，登记第 4 步填的对话模型和向量模型。再到“模型角色”页签，给“Agent 默认模型”选对话模型，给“向量模型”选向量模型，Agent 的长期记忆要用它。评估裁判、记忆抽取这些别的角色跟随“Agent 默认模型”，页面上写着“跟随 Agent 默认”，想给哪一项单独指定模型，在同一个页签里选。
5. 到“Agent 中心”新建一个 Agent。第一步“选择方式”保持默认的“自建 Harness（基于运行时）”，模型用默认的，起个名字，提交。构建和部署要 5 到 15 分钟，页面上显示进度。部署完在“对话”里选它，问“17 加 25 等于多少”，它答 42。

## 验收

1. 部署的日志以 `[83/83] finish` 和“两个产品都起来了”结束。导入 CA 证书之后，控制台和登录页都不告警。
2. 第一个管理员 admin 能登录，“配置中心”的“模型”里提供方是“可达”，“模型角色”页签里“Agent 默认模型”和“向量模型”有值，别的角色写着“跟随 Agent 默认”。
3. 第 7 步的 Agent 答出了 42。

三条都成立，安装就完成了。还有一件要在交给别人用之前做：确认提问人的数据令牌经加密的路走得通。部署时输入里没有测试账户和数据域，部署命令跳过了经拦截器读一次数的两步（`data-smoke`、`interceptor-smoke`，日志里写着留给人做），专用服务却已经只认加密的令牌。两种做法任选一种：照 FAQ 的[交给别人用之前验收什么](faq.md#交给别人用之前验收什么)第 4 条问一次数，再在数据服务的审计日志里看这一问的记录是 `user_token_form=sealed`；或者照[附录 A](appendix-a-variables.md) 填上“部署之后才有”的那三项，再敲一次同一条 `up`，这两步会做，日志里写着通过。
