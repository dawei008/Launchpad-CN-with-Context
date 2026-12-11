# 附录 A 部署变量

部署要 74 个变量。你只填输入文件里的五项，见[安装的第 4 步](install.md#4-生成输入文件填五项)；要装进已有的 VPC 时另填 `LPCOA_GIVEN_` 开头的几项。其余的由部署命令推出来，或者在某一步建好东西之后写进参数库。命令的输出里提到某个变量时，在这里查它。

## 部署输入在参数库里

部署命令把已经有值的变量都存在参数库的 `/<前缀>/<环境名>/deploy/inputs/<变量名>` 下，每个变量一个明文参数。里面没有密钥的值，密钥只以名字或 ARN 的形式出现。升级命令从这里读，构建主机也用自己的角色从这里读。工作目录里的 `inputs-<标签>.env` 是它的导出物，以参数库为准。

读和改都用 `integration/deploy/lpcoa-deploy inputs`，后面跟子命令，再跟 `--coa-prefix coa3 --env v3 --profile lpcoa`：

| 子命令 | 做什么 |
|---|---|
| `show [--values]` | 列出参数库里有哪些输入；带 `--values` 才显示值 |
| `export --output <仓库之外的路径>` | 导出成一份变量文件，权限 600。卸载时用 |
| `set 名字=值 … [--execute]` | 改一项或几项。不带 `--execute` 只演练。改完的整组先过静态检查，过了才写 |
| `remove 名字 … [--execute]` | 去掉一项 |

参数库里另有两个参数不要手工改：`/<前缀>/<环境名>/deploy/record/release` 是部署和升级的记录（标签、提交、进行中还是完成），`…/record/overrides` 记着放行过哪些核对。

## 命名规则

五个名字决定这套环境里每一个资源的名字，部署之后不能改。你定的是前缀和环境名两个，另外三个默认由它们推出。

| 变量 | 规则 | 不能用的值 |
|---|---|---|
| `LPCOA_REGION` | 中国区的区域 | 其他分区的区域 |
| `LPCOA_COA_ENV` | 小写字母开头，只含小写字母和数字，不超过 12 个字符 | `default` |
| `LPCOA_INTEGRATION_PREFIX` | 必须恰好是 `lpcoa-<LPCOA_COA_ENV>-`（构建主机从栈名的中间一段读出 COA 的环境名） | — |
| `SCL_PREFIX` | 小写字母开头，2 到 16 个小写字母或数字 | `coa` |
| `LPCOA_LAUNCHPAD_ENV` | 1 到 3 个小写字母或数字 | `default`、`kb` |

`init` 的 `--env` 给的环境名同时用作 `LPCOA_COA_ENV` 和 `LPCOA_LAUNCHPAD_ENV`，所以不超过 3 个字符。

`SCL_PREFIX` 和 `LPCOA_COA_ENV` 还互相限制：两项合起来在 `cn-northwest-1` 最多 23 个字符，在 `cn-north-1` 最多 27 个。数据服务里名字最长的桶是 `<前缀>-<环境名>-entry-site-<账户 ID>-<区域>`，S3 的桶名最多 63 个字符。超了的话 `init` 和预检就拒绝，不会等到建桶时才失败。

由名字推出、不用你填的：COA 的栈名 `<前缀>-<环境名>-<栈>`，运行时名 `<前缀>_<环境名>_<服务>`，Launchpad 的栈名 `launchpad-<栈>-<环境名>`。

## 预检步骤代号

部署命令在每个大步骤前后各跑一次只读的预检，工具是 `integration/deploy/lpcoa-preflight`。预检有自己的一套代号，列在下面。部署命令的步骤 `pre-3`、`post-4b` 跑的是预检的 `pre 3`、`post 4b`。“前”“后”两栏说这个代号有没有做之前（`pre`）和做之后（`post`）的检查。

| 代号 | 是哪一步 | 前 | 后 |
|---|---|---|---|
| `p` | 账户里的前置：配额、CDK 引导栈、两样密钥、发布桶 |  | ✓ |
| `1` | 地址栈 | ✓ | ✓ |
| `1n` | 网络：新建环境的 VPC，或者核对给定的 VPC。做完之后的核对并在构建主机的“前”里 | ✓ |  |
| `2` | 构建主机 | ✓ | ✓ |
| `3` | COA 第一阶段：网络、统一登录、入口 | ✓ | ✓ |
| `4a` | COA 第二阶段：数据那一半的全部服务 | ✓ | ✓ |
| `4b` | 控制台（Launchpad） | ✓ | ✓ |
| `5a` | 准备一个数据域（在控制台里做，没有检查） |  |  |
| `5b` | 建服务身份 | ✓ | ✓ |
| `5c` | 带着服务身份配置的第二阶段：专用运行时 | ✓ | ✓ |
| `5d` | 专用运行时的日志保留期 |  | ✓ |
| `5e` | 专用运行时的资源策略 | ✓ | ✓ |
| `5h` | 服务身份停用一次再启用（没有检查） |  |  |
| `5i` | 取一枚服务身份的令牌看声明（没有检查） |  |  |
| `5p` | 运维命令：把开放的数据域直接写进服务身份的控制项。平时不做，在控制台里开放 | ✓ |  |
| `5j` | 建网关目标，通道冒烟 | ✓ |  |
| `5k` | 数据域的所有者给人授权（在控制台里做，没有检查） |  |  |
| `5l` | 带数据的调用、切断开关、限额、数据域的开关 | ✓ |  |
| `5m` | 登记工具目录 | ✓ |  |
| `5n` | 网关角色被重建之后重放资源策略 | ✓ | ✓ |
| `6` | 总验收（只用于 `validate --step 6`） |  |  |

## 变量总表

顺序与导出的变量文件相同。“来源”一栏是这个值从哪来。“必填”一栏是预检工具对一份完整变量文件的要求，你要填的只有安装第 4 步的五项，来源是“只有总验收用”的那几项一直空着。“用到它的预检步骤”一栏里的代号见上一节，这些步骤运行之前这个变量必须已经有值。

| 变量 | 含义 | 来源 | 示例 | 必填 | 用到它的预检步骤 |
|---|---|---|---|---|---|
| `LPCOA_REGION` | 区域 | 输入文件，有默认值 | `cn-northwest-1` | 必填 | 全部 |
| `LPCOA_INTEGRATION_PREFIX` | 整合层前缀：地址栈、构建主机栈和制品桶的名字以它开头。必须是 `lpcoa-<COA 环境名>-` | 由前缀和环境名推出 | `lpcoa-v3-` | 必填 | 全部 |
| `SCL_PREFIX` | COA 资源前缀：COA 的栈、运行时、参数的名字以它开头 | 输入文件 | `coa3` | 必填 | 全部 |
| `LPCOA_COA_ENV` | COA 环境名 | 输入文件 | `v3` | 必填 | 全部 |
| `LPCOA_LAUNCHPAD_ENV` | Launchpad 环境名：Launchpad 的每个资源名以 `-<它>` 结尾 | 输入文件，有默认值 | `v3` | 必填 | 全部 |
| `LPCOA_RELEASE_TAG` | 发布标签：`v` 加版本号。必须等于检出里 `VERSION` 的内容 | 命令行的 `--tag` | `v1.0.8` | 必填 | `3` `4a` `4b` `5c` |
| `SCL_EXPECT_COMMIT` | 发布标签指向的完整提交号（40 位）。COA 只从这个提交的干净检出部署 | 标签指向的提交，部署命令自己取 | `<40 位十六进制>` | 必填 | `3` `4a` `5c` |
| `SCL_ENTRY_EIP_ALLOCATION_ID` | COA 入口地址的分配 ID | 部署命令写入（`addresses` 一步） | `eipalloc-<…>` | 必填 | `1` `3` `4a` `4b` `5c` |
| `SCL_ENTRY_IP_ADDRESS` | COA 入口的公网地址 | 部署命令写入（`addresses` 一步） | `<入口地址>` | 必填 | `1` `3` `4a` `4b` `5c` |
| `SCL_LAUNCHPAD_ORIGIN` | 控制台的来源：用户打开的控制台地址 | 部署命令写入（`addresses` 一步） | `https://<控制台地址>:8443` | 必填 | `1` `3` `4a` `4b` `5c` `6` |
| `SCL_LAUNCHPAD_HOST_ADDRESS` | 控制台主机自己的公网地址。COA 入口只接受从它来的控制台令牌：**不带它数据页面完全不能用**，每次 COA 部署都要带着 | 部署命令写入（`addresses` 一步） | `<控制台主机地址>` | 可选 | `1` `3` `4a` `4b` `5c` |
| `LPCOA_CONSOLE_EIP_ALLOCATION_ID` | 控制台地址的分配 ID | 部署命令写入（`addresses` 一步） | `eipalloc-<…>` | 必填 | `1` `3` `4a` `4b` `5c` |
| `LPCOA_CONSOLE_IP_ADDRESS` | 控制台的公网地址 | 部署命令写入（`addresses` 一步） | `<控制台地址>` | 必填 | `1` `3` `4a` `4b` `5c` |
| `LPCOA_ENTRY_ORIGIN` | COA 入口的来源：登录页和外部 MCP 客户端走它；控制台的数据页面经主机转发到这里 | 部署命令写入（`addresses` 一步） | `https://<入口地址>:8443` | 必填 | `1` `3` `4a` `4b` `5c` `6` |
| `LPCOA_HOST_EIP_ALLOCATION_ID` | 控制台主机地址的分配 ID：主机栈把这个地址关联到实例上，自己不分配 | 部署命令写入（`addresses` 一步） | `eipalloc-<…>` | 可选 | `1` `4b` |
| `LPCOA_VPC_CIDR` | 新建的 VPC 的网段，/16 到 /22，在私有地址段里（10.0.0.0/8、172.16.0.0/12、192.168.0.0/16、100.64.0.0/10）。不能与 AWS 账户里现有的 VPC 重叠。装进已有的 VPC 时没有这一项 | 输入文件，有默认值 | `10.1.0.0/16` | 可选 | `1n` |
| `LPCOA_GIVEN_VPC_ID` | 装进已有的 VPC：它的 ID。这一项和下面三项要么都给，要么都不给 | 输入文件 | `vpc-<…>` | 可选 | `1n` |
| `LPCOA_GIVEN_PUBLIC_SUBNET_IDS` | 已有 VPC 的两个公有子网，逗号分隔，在两个可用区。第一个放两个负载均衡和控制台主机 | 输入文件 | `subnet-<…>,subnet-<…>` | 可选 | `1n` |
| `LPCOA_GIVEN_PRIVATE_SUBNET_IDS` | 已有 VPC 的两个私有子网，逗号分隔，和公有子网在同样的两个可用区，各有一条经 NAT 出网的默认路由 | 输入文件 | `subnet-<…>,subnet-<…>` | 可选 | `1n` |
| `LPCOA_GIVEN_EXECUTE_API_VPC_ENDPOINT_ID` | 已有 VPC 里开了私有 DNS 的 execute-api 接口端点的 ID | 输入文件 | `vpce-<…>` | 可选 | `1n` |
| `LPCOA_GIVEN_VPC_EGRESS_CIDR` | 已有 VPC 的私有子网出网时的公网地址（一个 `/32`）。默认路由指向 NAT 网关时不用给 | 输入文件 | `<出网地址>/32` | 可选 | `1n` |
| `SCL_VPC_ID` | 环境的 VPC。数据服务、构建主机、控制台主机都装在它里面 | 部署命令写入（`network` 一步） | `vpc-<…>` | 可选 | `1n` `2` `3` `4a` `4b` `5c` |
| `SCL_VPC_CIDR_BLOCK` | 这个 VPC 的主网段 | 部署命令写入（`network` 一步） | `10.1.0.0/16` | 可选 | `1n` `2` `3` `4a` `4b` `5c` |
| `SCL_VPC_AZS` | 两个可用区，逗号分隔 | 部署命令写入（`network` 一步） | `cn-northwest-1a,cn-northwest-1b` | 可选 | `1n` `2` `3` `4a` `4b` `5c` |
| `SCL_VPC_PUBLIC_SUBNET_IDS` | 两个公有子网，顺序同可用区 | 部署命令写入（`network` 一步） | `subnet-<…>,subnet-<…>` | 可选 | `1n` `2` `3` `4a` `4b` `5c` |
| `SCL_VPC_PRIVATE_SUBNET_IDS` | 两个私有子网，顺序同可用区。第一个放构建主机 | 部署命令写入（`network` 一步） | `subnet-<…>,subnet-<…>` | 可选 | `1n` `2` `3` `4a` `4b` `5c` |
| `SCL_VPC_PRIVATE_ROUTE_TABLE_IDS` | 私有子网的路由表。只有新建的 VPC 才有：已有的 VPC 我们不写它的路由表 | 部署命令写入（`network` 一步） | `rtb-<…>,rtb-<…>` | 可选 | `3` `4a` `5c` |
| `SCL_EXECUTE_API_VPC_ENDPOINT_ID` | 这个 VPC 里 execute-api 接口端点的 ID：数据接口只接受经它来的调用 | 部署命令写入（`network` 一步） | `vpce-<…>` | 可选 | `1n` `2` `3` `4a` `4b` `5c` |
| `LPCOA_S3_PREFIX_LIST_ID` | 这个区域 S3 的前缀列表：控制台的策略拦截器只许往它出站 | 部署命令写入（`network` 一步） | `pl-<…>` | 可选 | `1n` `4b` |
| `SCL_VPC_CIDR` | 只属于数据服务的网络栈自己拥有 VPC 的已有环境：那个 VPC 的网段，每次部署原样带着。VPC 不属于任何组件的环境没有这一项 | 那种环境的部署输入里原有的 | `10.1.0.0/16` | 可选 | `3` `4a` `5c` |
| `SCL_IDENTITY_PROVIDER` | 用哪一个身份源。不填或 `bundled` 是随产品部署的那一个。`external` 是接其他 OIDC 身份源，一条命令的部署不覆盖，见 `coa/docs/cn/interfaces/external-idp.md`。部署之后不能换 | 不填 | 不填 | 可选 | `3` `4a` `5c` |
| `SCL_IDP_ADMIN_USERNAME` | 统一登录第一个管理员的登录名（不是邮箱；3 到 32 位小写字母、数字、点、下划线、连字符）。部署之后不能改 | 输入文件，有默认值 | `admin` | 必填 | `3` `4a` `5c` `6` |
| `SCL_IDP_ADMIN_EMAIL` | 第一个管理员的邮箱。不填时是 `<登录名>@platform.invalid` | 不填；要用时写进输入文件 | `<邮箱>` | 可选 | `3` `4a` `5c` `6` |
| `SCL_ENTRY_CERTIFICATE_GENERATION` | 两张服务器证书的代数（不填就是 1）。换一个值再部署阶段一就是续期。填了之后每次 COA 部署都要带着 | 不填；只在续期证书时改 | `2` 或 `2027-11` | 可选 | `3` `4a` `5c` |
| `SCL_ENTRY_CA_GENERATION` | CA 的代数（不填就是 1）。**平时不要动**，换值就是换 CA | 不填；只在换 CA 时改 | 不填 | 可选 | `3` `4a` `5c` |
| `SCL_ENTRY_CA_REPLACE_CONFIRM` | 确认换 CA：只在换 CA 的那一次部署填，值与上一项相同 | 不填；只在换 CA 时改 | 不填 | 可选 | `3` `4a` `5c` |
| `SCL_LLM_BASE_URL` | 模型网关的地址（含版本段） | 输入文件 | `https://<模型网关>/v1` | 必填 | `3` `4a` `5c` |
| `SCL_LLM_API_KEY_SECRET_ARN` | 存着模型网关密钥的 Secrets Manager 密钥对象的 ARN。只填 ARN，不填密钥 | 部署命令按输入文件里的 `UP_LLM_API_KEY_SECRET` 查出 | `arn:aws-cn:secretsmanager:cn-northwest-1:<账户号>:secret:<名字>-<后缀>` | 必填 | `p` `3` `4a` `5c` |
| `SCL_DATA_RETENTION` | 数据保留。`retain`：删栈时保留数据并开启保护。`ephemeral`：只用于用完即弃的试验环境，或拆除之前 | 固定写入 `retain` | `retain` | 必填 | `3` `4a` `5c` |
| `SCL_QUERY_TRACE_HISTORY` | 查询历史开关。每次阶段二都要带 | 固定写入 `true` | `true` | 必填 | `4a` `5c` |
| `SCL_IMAGE_PIP_INDEX_URL` | 镜像构建用的 PyPI 镜像源 | 仓库里的常数 | `https://pypi.tuna.tsinghua.edu.cn/simple` | 必填 | `3` `4a` `5c` |
| `SCL_IMAGE_NGINX_IMAGE` | 一个基础镜像的区内可达地址（带摘要） | 仓库里的常数 | `public.ecr.aws/nginx/nginx-unprivileged:1.28-alpine@sha256:<摘要>` | 必填 | `3` `4a` `5c` |
| `SCL_IMAGE_TORCH_FIND_LINKS` | PyTorch 的 CPU 版 wheel 文件的地址：构建主机文件服务上那个文件自己的地址，带校验值 | 按仓库里构建输入的清单写出 | `http://172.17.0.1:8765/torch/<文件名>#sha256=<校验值>` | 必填 | `3` `4a` `5c` |
| `SCL_IMAGE_TORCH_INDEX_URL` | PyTorch 依赖的索引。填 PyPI 镜像源 | 仓库里的常数 | 同 `SCL_IMAGE_PIP_INDEX_URL` | 必填 | `3` `4a` `5c` |
| `SCL_IMAGE_SPACY_MODEL_URL` | spaCy 模型的地址：构建主机的文件服务，带校验值 | 按仓库里构建输入的清单写出 | `http://172.17.0.1:8765/spacy/<文件名>#sha256=<校验值>` | 必填 | `3` `4a` `5c` |
| `SCL_IMAGE_ONTOP_BASE` | Ontop 压缩包的地址前缀：构建主机的文件服务 | 仓库里的常数 | `http://172.17.0.1:8765` | 必填 | `3` `4a` `5c` |
| `SCL_IMAGE_MAVEN_BASE` | Maven 镜像源 | 仓库里的常数 | `https://maven.aliyun.com/repository/public` | 必填 | `3` `4a` `5c` |
| `SCL_BUNDLING_PIP_INDEX_URL` | 合成时给函数打包依赖用的 PyPI 镜像源 | 仓库里的常数 | `https://pypi.tuna.tsinghua.edu.cn/simple` | 必填 | `3` `4a` `5c` |
| `LPCOA_LAUNCHPAD_STACK_NAME` | 控制台主机栈的名字。必须以 `-<Launchpad 环境名>` 结尾 | 由前缀和环境名推出 | `launchpad-cn-ec2-v3` | 必填 | `4b` `6` |
| `LPCOA_LAUNCHPAD_RELEASE_BUCKET` | 私有发布桶：放控制台主机栈的模板。没有时部署命令建 | 由环境名、账户号和区域推出 | `<桶名>` | 必填 | `p` `4b` |
| `LPCOA_CONSOLE_PASSWORD_PARAMETER` | 存着内置应急管理员密码的 SSM 参数的**名字**。必须以 `-<Launchpad 环境名>` 结尾 | 输入文件，有默认值 | `launchpad-console-password-v3` | 必填 | `p` `4b` `5m` `6` |
| `LPCOA_MODEL_KEY_PARAMETER` | 控制台读模型网关密钥的参数：参数库里一个已有的 SecureString 参数的**名字**，不带斜杠，用账户默认的密钥加密。给了它，控制台主机的角色只多读这一个参数，不改它、不删它，安装第 5 步不用为控制台再存一份。不给，控制台读自己的 `launchpad-<提供方名>-<Launchpad 环境名>-api-key` | 输入文件，可以不填 | `<已有参数的名字>` | 可选 | `p` `4b` `6` |
| `LPCOA_IDP_EGRESS_CIDR` | 身份源的出站地址（一个 `/32`）。控制台入口放行它，登出通知才送得到 | 部署命令写入（`network` 一步） | `<出网地址>/32` | 必填 | `4b` |
| `LPCOA_IDP_DIRECTORY_FUNCTION` | 身份源的只读函数名。控制台主机只能调用它。它不是管理函数 | 由前缀和环境名推出 | `coa3-v3-idp-directory` | 必填 | `3` `4b` |
| `LPCOA_GATEWAY_NAME` | 控制台的 AgentCore 网关名 | 由前缀和环境名推出 | `launchpad-gw-v3` | 必填 | `4b` `5p` `5j` `5l` `5m` `5n` `6` |
| `LPCOA_GATEWAY_ROLE_ARN` | 网关角色的 ARN。COA 的专用运行时只放行它 | 由环境名、账户号和区域推出；控制台建好之后与栈的输出逐字比 | `arn:aws-cn:iam::<账户号>:role/launchpad-gateway-role-cn-northwest-1-v3` | 必填 | `4b` `5c` `5e` `5p` `5j` `5l` `5m` `5n` |
| `LPCOA_TARGET_NAME` | 网关上指向 COA 的目标名 | 固定写入 `coa` | `coa` | 必填 | `5p` `5j` `5l` `5m` `5n` `6` |
| `LPCOA_IDENTITY_NAME` | 服务身份名（小写字母开头，2 到 16 个字母数字） | 固定写入 `launchpad` | `launchpad` | 必填 | `5b` `5c` `5d` `5e` `5p` `5j` `5l` `5m` `5n` `6` |
| `LPCOA_SERVICE_PRINCIPAL` | 服务身份的主体（一个 UUID） | 部署命令写入（`service-identity` 一步） | `<UUID>` | 必填 | `5b` `5c` `5p` `5j` `5l` `5m` `5n` `6` |
| `LPCOA_NAMESPACE_ID` | 一个已经在控制台里开放给 Agent 的数据域的 ID：读数据的冒烟和总验收查它。开放哪个数据域不由它决定 | 控制台里数据域的页面；要做读数据的冒烟时写进输入文件 | `<UUID>` | 必填 | `5p` `5l` `6` |
| `LPCOA_UNPINNED_NAMESPACE_ID` | 另一个没有开放给 Agent 的数据域的 ID：验证“查没开放的数据域应当被拒”用。不能与上一项相同 | 只有总验收用，跑它之前写进输入文件 | `<UUID>` | 必填 | `5l` `6` |
| `LPCOA_CALLS_PER_MINUTE` | 经网关调用 COA 的每分钟限额（所有用户合计） | 固定写入 `300` | `300` | 必填 | `5c` `5l` `6` |
| `LPCOA_CALLS_PER_DAY` | 经网关调用 COA 的每日限额 | 固定写入 `50000` | `50000` | 必填 | `5c` `5l` `6` |
| `SCL_MCP_SERVICE_IDENTITIES` | 服务身份的配置（一行 JSON 数组）：名字、主体、调用方角色、限额，1.0.11 起还有数据令牌由谁加密（`userTokenSealerRoleArn`，控制台主机的角色）和那把钥的别名（`userTokenKeyAlias`），两项都由环境的名字决定。**里面没有数据域**（带着 `namespaces` 的会被拒绝）。**此后每次阶段二都要带**，漏了的话部署会删掉专用运行时 | 部署命令写入（`service-identity` 一步） | `[{"name":…}]` | 必填 | `5c` |
| `LPCOA_SERVICE_RUNTIME_NAME` | 专用运行时的名字：`<前缀>_<环境>_mcp_svc_<服务身份名>` | 由前缀和环境名推出 | `coa3_v3_mcp_svc_launchpad` | 必填 | `5c` `5d` `5e` `5p` `5j` `5l` `5m` `5n` |
| `LPCOA_SERVICE_RUNTIME_ARN` | 专用运行时的 ARN | 部署命令写入（`service-runtime` 一步） | `arn:aws-cn:bedrock-agentcore:cn-northwest-1:<账户号>:runtime/<名字>-<后缀>` | 必填 | `5c` `5d` `5e` `5p` `5j` `5l` `5m` `5n` `6` |
| `LPCOA_MODEL_PROVIDER_NAME` | 模型提供方在控制台里的名字 | 只有总验收用，跑它之前写进输入文件 | `litellm` | 必填 | `6` |
| `LPCOA_MODEL_BASE_URL` | 控制台一侧登记模型网关时填的地址 | 只有总验收用，跑它之前写进输入文件 | `https://<模型网关>/v1` | 必填 | `6` |
| `LPCOA_MODEL_NAME` | 验收用的模型在模型网关上的名字（要支持工具调用） | 只有总验收用，跑它之前写进输入文件 | `<模型名>` | 必填 | `6` |
| `LPCOA_CLASS_SIZE` | 一堂课的人数（2 到 100）：验收让这么多账户同时登录 | 只有总验收用，跑它之前写进输入文件 | `30` | 必填 | `6` |
| `LPCOA_CONSOLE_WORKSPACE_ID` | 控制台里“环境”的 ID：登记工具目录和验收用 | 固定写入 `default` | `default` | 可选 | `5m` `6` |
| `LPCOA_CONSOLE_ADMIN_USER` | 内置应急管理员的登录名。固定值 | 固定写入 `local-admin` | `local-admin` | 可选 | `5m` `6` |
| `LPCOA_SMOKE_USER_LOGIN` | 读数据的冒烟用的测试账户的登录名：统一登录里的一个个人账户（不是内置应急管理员），登录过控制台、已被批准，在控制台里有“部署”这项权限（经控制台调工具要它，新批准的成员默认没有，由管理员在“用户”页给），并在开放的数据域上有授权。不给时只验“不带用户令牌被拒”。和下一项要么都给，要么都不给 | 要做读数据的冒烟时写进输入文件 | `smoke-reader` | 可选 | `5l` |
| `LPCOA_SMOKE_USER_PASSWORD_PARAMETER` | 存着这个测试账户密码的 SSM 参数的**名字**（SecureString；工具只读取，不输出） | 要做读数据的冒烟时写进输入文件 | `lpcoa-smoke-reader-password-v3` | 可选 | `5l` |

## 每次 COA 部署都带着的变量

CDK 的配置不落盘，每次部署 COA 都从参数库里的这一份重新读，少带一个就等于把它改回默认值。部署和升级的命令每次都带齐。漏带的后果如下，卸载的第 3 步有意改掉其中两项：

| 变量 | 漏带的后果 |
|---|---|
| `SCL_LAUNCHPAD_HOST_ADDRESS` | COA 入口不再接受控制台的令牌，数据页面全部 401 |
| `SCL_MCP_SERVICE_IDENTITIES` | 专用运行时被删除，Agent 调不到数据 |
| `SCL_DATA_RETENTION` | 部署脚本要求它；改成 `ephemeral` 会关掉数据保护 |
| `SCL_QUERY_TRACE_HISTORY` | 查询历史被关掉 |
| 全部 `SCL_IMAGE_*`、`SCL_BUNDLING_PIP_INDEX_URL` | 镜像的指纹改变，全部重建；区内构建失败 |
| `SCL_ENTRY_CERTIFICATE_GENERATION`（填过的话） | 两张服务器证书被重签回上一代 |
| `SCL_ENTRY_CA_GENERATION`（填过的话） | 部署脚本当成要换回原来的 CA，拒绝运行 |
