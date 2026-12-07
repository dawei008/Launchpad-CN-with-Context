# platform/buildhost：构建主机

排在环境的 VPC 之后、任何产品栈之前。整套顺序见部署手册 `docs/deployment-guide/install.md`。

## 它是什么

- 一个独立的栈，栈名必须是 `lpcoa-<环境>-buildhost`，没有默认值。一台 `m6i.2xlarge`。IMDSv2 必须，磁盘加密，可以停机。
- **栈自己不建网络。** 建栈时给出环境的 VPC 和它的一个私有子网。主机没有公网地址，经这个子网的 NAT 路由出网。**没有任何入站规则**，只经 Systems Manager 进入。对子网的要求见[网络](#网络)。
- 代码经 git bundle 送达，走本栈自己建的制品桶 `lpcoa-<环境>-artifacts-<账号>-<区域>`，不读写别的桶。
- 镜像构建要的三个文件由主机上的文件服务提供。它是 systemd 自启服务，首次启动时就装好。
- 模板给主机角色的直接权限只够读本环境自己的东西。**但它不是隔离边界**：角色能扮演 CDK 的部署角色，而 CDK 的执行角色默认是管理员权限，所以控制这台主机的人在权限上够得着账号里的任何栈。详见[权限](#权限直接给了什么仍然够得着什么)。
- 有的账号里有自动化会给实例角色另挂托管策略 `AmazonSSMManagedInstanceCore`。挂了以后主机读得到全账号的参数。详见[账号给角色另挂了托管策略时](#账号给角色另挂了托管策略时)。

## 文件

| 文件 | 在哪里运行 | 做什么 |
|---|---|---|
| `buildhost.yaml` | CloudFormation | 栈模板 |
| `buildhost.py` | 操作者的机器 | `plan`、`deploy`、`verify`、`start`、`stop`、`send-bundle`。写法照 `platform/addresses/addresses.py` |
| `host/install-toolchain.sh` | 构建主机 | 工具链，版本锁定在 `host/toolchain.env` |
| `host/fetch-bundle.sh` | 构建主机 | 从制品桶取 bundle，检出成一个干净的目录 |
| `host/fetch-build-inputs.sh` | 构建主机 | 取三个构建输入并校验；`--check` 验证文件服务 |
| `host/lpcoa-build-inputs.service` | 构建主机 | 文件服务的 systemd 单元。模板的首次启动脚本里是同一份，测试逐字节比对 |
| `host/build-inputs.sha256` | 构建主机 | 三个构建输入的 SHA-256 |
| `tests/` | 本机 | 静态和行为测试，不访问 AWS |

## 规矩

1. **环境标识都没有默认值。** 栈名、区域、账号、COA 前缀必须给出，凭证必须属于给出的账号。环境名取自栈名中间一段，它同时是 COA 的环境名，所以主机服务的是 `<COA 前缀>-<环境>` 这一套。下面的例子用前缀 `coa3`、环境名 `v3`。
2. **保留的名字在任何 AWS 调用之前被拒。**

   | 拒绝什么 | 规则来自 |
   |---|---|
   | `platform/guard` 的名单里的 COA 前缀，任何环境名 | `platform/guard`，经 `coa/scripts/lib/deploy_target.py` 的 `target_refusal` |
   | 环境名 `default`；区域不是 `cn-…`；COA 前缀或环境名的形状不对 | `integration/scripts/coa_wiring/guard.py` 的 `static_checks`。按检查的 id 取用，id 改名时本工具拒绝运行而不是放行 |
   | 栈名不是 `lpcoa-<环境>-buildhost` | `buildhost.py` 自己的一条，与地址栈同一个写法 |

   模板自己也有一道（`Rules`）：`CoaPrefix` 是名单里的前缀时 CloudFormation 拒绝建栈。测试保证这一道与名单一致。
3. **`deploy` 只创建，不更新、不删除。** 栈已存在而环境名或 COA 前缀不同，拒绝。`start`、`stop` 只对栈自己输出的那个实例操作，没有“传一个实例 ID”的参数。

## 网络

栈在给定的 VPC 里只建一个安全组，不建也不改 VPC、子网、路由、网关。VPC 可以是 VPC 栈建的，也可以是你已有的。

| 要求 | 为什么 | 谁核对 |
|---|---|---|
| 子网在给定的 VPC 里 | 安全组和实例必须在同一个 VPC | `plan`、`deploy`，建栈之前 |
| 子网不给实例自动分配公网地址 | 主机不带公网地址 | `plan`、`deploy`，建栈之前 |
| 子网不含 `172.17.0.1` 这个地址，也就是子网不从 `172.17.0.0` 开始 | 主机把这个地址留给文件服务。在这样的子网里它是子网路由器的地址，主机不能占 | `plan`、`deploy`，建栈之前 |
| VPC 的任何网段都不与 `192.0.2.0/24` 重叠 | 这是主机上 docker 网桥的网段。重叠时主机够不着 VPC 里落在这一段的地址 | `plan`、`deploy`，建栈之前 |
| 子网的默认路由经 NAT 网关（或你自己的出网设备）出公网 | 主机要到软件源、镜像仓库和 AWS 的接口，Systems Manager 也在其中。没有这条路由主机不会在线，也就没有任何办法上去 | 本工具不核对路由。建栈之后 `verify` 等不到主机在线就是这一条 |

- `--vpc-id`、`--subnet-id` 只在栈还不存在时用。栈已存在时不必给，给了也不比较：栈的网络是建栈时定的，而工具从不更新栈。
- 安全组没有固定的名字，靠 Name 标签 `lpcoa-<环境>-buildhost` 辨认。带固定名字的安全组不能被替换，而把主机换到另一个 VPC 就要替换它。
- **VPC 用 `172.17.0.0/16` 也可以。** docker 自己选网桥时用这一段：主机的子网在这一段里时它改用别的网段，文件服务就绑不上 `172.17.0.1`；主机不在这一段而 VPC 另有这一段时，主机够不着 VPC 里这一段的地址。所以主机首次启动时，在装 docker 之前做两件事：`/etc/docker/daemon.json` 把网桥钉在 `192.0.2.1/24`（文档用的网段，VPC 不会用它）；`172.17.0.1/32` 配在主机自己的一个接口 `lpcoa0` 上，由 systemd-networkd 在每次启动时配好。文件服务的单元和地址都没变，所以镜像的指纹不变。
- **自己带一个 VPC 的栈**：一个公有子网，主机带公网地址。这样的栈照旧可用，升级不动它。`verify`、`start`、`stop`、`send-bundle` 只看实例、卷、安全组、角色和栈的输出，不看栈里有没有 VPC。这些主机上 docker 的网桥在默认的 `172.17.0.1`，文件服务绑的是同一个地址，主机上的脚本只认这个地址，所以两种主机用同一套脚本。

## 部署

`<ACCOUNT_ID>` 是账号，`<配置名>` 是有管理员等效权限的本地配置。

```bash
cd platform/buildhost
export AWS_PROFILE=<配置名>
T="--stack-name lpcoa-v3-buildhost --region cn-northwest-1 --account-id <ACCOUNT_ID>"

# 0. 镜像：取一次 Amazon Linux 2023 x86_64 当前的镜像 ID，记下来（只读）
aws ssm get-parameter --region cn-northwest-1 --query Parameter.Value --output text \
    --name /aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64

# 1. 只读：名字过不过得了拒绝名单，栈现在在不在，给的 VPC 和子网主机用不用得了
N="--vpc-id <环境的 VPC> --subnet-id <它的一个私有子网>"
./buildhost.py plan   $T --coa-prefix coa3 $N

# 2. 创建（约几分钟），完成后自动开终止保护，再做一遍 verify
./buildhost.py deploy $T --coa-prefix coa3 --image-id <上面取到的 ami-…> $N

# 3. 只读核对
./buildhost.py verify $T
```

镜像要给 ID，不给“最新镜像”的参数：后者在每次更新栈时会解析成更新的镜像，实例随之被替换，磁盘上的检出和 docker 缓存全没了。

`deploy` 做的事等价于下面两条。这是给看的，不要绕开工具手工跑，手工跑没有拒绝名单。

```bash
aws cloudformation create-stack --stack-name lpcoa-v3-buildhost --region cn-northwest-1 \
    --template-body file://buildhost.yaml --capabilities CAPABILITY_NAMED_IAM \
    --parameters ParameterKey=EnvName,ParameterValue=v3 ParameterKey=CoaPrefix,ParameterValue=coa3 \
                 ParameterKey=ImageId,ParameterValue=<ami-…> \
                 ParameterKey=VpcId,ParameterValue=<vpc-…> ParameterKey=SubnetId,ParameterValue=<subnet-…> \
    --tags Key=lpcoa:component,Value=buildhost
aws cloudformation update-termination-protection --enable-termination-protection \
    --stack-name lpcoa-v3-buildhost --region cn-northwest-1
```

`verify` 核对：栈完成、终止保护已开、栈的 `EnvName` 与栈名一致、实例要求 IMDSv2、每块卷都加密、实例只挂栈自己的安全组且该组没有入站规则、角色上的托管策略。实例在运行时还要求它在 Systems Manager 里是 `Online`。退出码 0 是全部通过。

- **托管策略。** 角色上有 AWS 托管的 `AmazonSSMManagedInstanceCore`（按 ARN 认）时，`verify` 把它报告为账号另挂的策略并继续，不算失败。发现任何别的托管策略，包括账号自己建的同名策略，仍然失败。
- **等代理注册。** 实例刚 running 时代理可能还没注册。`verify` 和 `deploy` 末尾的那次核对在不在线时每 15 秒再查一次，最多等 300 秒才报不在线。`--online-timeout 0` 关掉等待。
- **每条 AWS 调用都带 `--region`**，包括 IAM 和 STS。中国区不带区域的 IAM 调用返回 `InvalidClientTokenId`。测试替身拒绝任何不带区域的调用。

### 终止保护

- `deploy` 在栈创建完成之后打开终止保护。创建失败的栈不保护，这样失败的栈可以直接删掉重来。等待建成失败时（凭证过期、限流、等待超时）工具会再读一次栈的状态：已建成就继续开保护，`ROLLBACK_COMPLETE` 才建议删掉重来，其余状态提示不要删、先跑 `plan`。已建成的栈被删掉的话，制品桶会留成没人管的桶。`verify` 在保护关着时不通过。
- 这道保护挡的是“删错栈”这一类失误，挡不住有意的操作。
- 确实要删这个栈时：先 `aws cloudformation update-termination-protection --no-enable-termination-protection --stack-name lpcoa-v3-buildhost --region cn-northwest-1`，再删栈。**制品桶会留下**（`DeletionPolicy: RetainExceptOnCreate`），要另外清空并删除。不清，下次用同一个环境名建栈会因为桶名已存在而失败。

### 改栈

工具不更新栈。要改模板（比如角色的语句）时用变更集，先看清楚再执行。`Host` 一行如果显示 `Replacement: True`，停下来：替换实例会删掉根卷。镜像 ID 沿用原值（`UsePreviousValue=true`），不要重新取“最新”。

换子网一定替换实例，换 VPC 还要替换安全组。给一个自己带 VPC 的栈套这份模板属于这一种，并且它原来的 VPC 会随之被删。这不是升级的一步。

## 停机与开机

不部署时停机。停机后不再计实例的费用，只剩磁盘，见[费用](#每月费用估算)。

```bash
./buildhost.py stop  $T      # 停机，等到 stopped
./buildhost.py start $T      # 开机，等到 running
```

等价的原始命令如下。实例 ID 取自栈的输出 `InstanceId`，不要从别处抄。

```bash
aws ec2 stop-instances  --region cn-northwest-1 --instance-ids <InstanceId>
aws ec2 start-instances --region cn-northwest-1 --instance-ids <InstanceId>
```

- 停机和开机各约半分钟，开机后十几秒内在 Systems Manager 里重新在线。
- 停机前确认主机上没有部署在跑：停机会打断它。
- 主机没有公网地址。它出网时对外的地址是子网那条 NAT 路由的，停机、开机都不变。
- 开机后、部署前，在主机上跑一次 `host/fetch-build-inputs.sh --check`：它确认文件服务在这次启动后是起着的。

## 上主机

没有入站端口，没有 SSH 密钥。两种方式，都经 Systems Manager：

```bash
# 交互（本机要装 session-manager-plugin）
aws ssm start-session --region cn-northwest-1 --target <InstanceId>

# 不交互：发一段脚本，再取结果
aws ssm send-command --region cn-northwest-1 --instance-ids <InstanceId> \
    --document-name AWS-RunShellScript --parameters file://<脚本.json> --query Command.CommandId --output text
aws ssm get-command-invocation --region cn-northwest-1 --instance-id <InstanceId> --command-id <上一条的输出>
```

发脚本时每一步单独判断，不要写成 `a && b && c`：在 `set -e` 下中间一步失败不会让脚本停。

主机上的脚本都以 root 运行（`sudo -i`）。主机属于哪个环境、用哪个桶，写在 `/etc/lpcoa/buildhost.env`，首次启动时由栈写入。主机脚本只从这里读，没有默认值。

## 代码：git bundle 经制品桶送达

中国区的主机到 GitHub 的连接不可靠，所以主机不自己拉代码。在操作者的机器上，从要发布的标签打包并上传：

```bash
./buildhost.py send-bundle $T --repo <本仓库的检出> --ref <标签> --commit <该标签的完整提交 ID>
```

包里是这个提交的全部历史。控制台主机取的是同一个对象，首次启动和以后的每次更新都是。它首次启动时手里什么都没有，所以没有“只送增量”的做法。

`send-bundle` 核对标签此刻确实指向给出的提交，然后往栈自己的桶里写三个对象：`bundles/<提交>.bundle`、`bundles/<提交>.bundle.sha256`、`host/fetch-bundle.sh`。最后一个取自那个提交，不是工作树。桶名取自栈的输出，没有“传一个桶名”的参数。

在主机上：

```bash
. /etc/lpcoa/buildhost.env
aws s3 cp "s3://$LPCOA_ARTIFACT_BUCKET/host/fetch-bundle.sh" /opt/lpcoa/fetch-bundle.sh --region "$LPCOA_REGION"
bash /opt/lpcoa/fetch-bundle.sh --commit <完整提交 ID>
```

`fetch-bundle.sh` 逐步做，每一步失败就停：取包并比对 SHA-256，`git bundle verify`，包里带的每个标签或分支都必须指向给出的提交，检出到独立的目录 `/opt/lpcoa/src/<提交>`，核对 HEAD 等于该提交、`git status` 为空、每个已跟踪的文件其他用户读得了。输出的最后一行是检出目录。

- **每个提交一个目录，只用来部署，不在里面跑测试。** 测试产物落在镜像的构建上下文里会改镜像指纹。目录已存在时只核对、不修：不干净就拒绝，挪走后重取。
- **检出给别的用户读。** 镜像构建把它拷进容器，容器里跑程序的不是 root。函数的代码包带着这里的文件权限。脚本自己设 `umask 022`，不用调用者的。检出里有已跟踪的文件其他用户读不了时同样拒绝，挪走后重取。
- 部署时把同一个提交给 `SCL_EXPECT_COMMIT`，`coa/scripts/deploy.sh` 会再核对一遍。
- 旧的检出不会自己消失，每个带着自己的 `node_modules` 和 `.venv`。腾地方：`git -C /opt/lpcoa/repo.git worktree remove --force /opt/lpcoa/src/<旧提交>`。
- 上传的时间不稳定：三十多 MB 的包用过 11 秒，六十多 MB 的包用过 6 分钟。主机上 `fetch-bundle.sh` 只要几秒。
- **装依赖用的缓存也带着权限。** pnpm 和 uv 不往检出里写文件，而是把主机上缓存里的文件链接进 `node_modules` 和 `.venv`，链接带着缓存文件写入时的权限。缓存在 077 的 umask 下填过一次，之后每个新检出里装出来的依赖都是 0600，CDK 照原样把它们放进函数的代码包。`coa/scripts/cn-inregion-setup.sh` 装完依赖后给检出里每个文件和目录补上其他用户的读权限，补不上就停。链接和缓存文件是同一个文件，所以缓存跟着改对。只核对、不改：在检出的 `coa/` 里运行 `scripts/cn-inregion-setup.sh --check`。想知道一台主机的缓存里有没有这种文件：`sudo -i` 之后 `find "$(pnpm store path)" "$(uv cache dir)" -type f ! -perm -444 | wc -l`，在 022 下填的缓存是 0。
- `--ref` 必须是标签或分支的名字，不接受提交号，因为包里要带一个引用，主机据此核对。只为走通这条路、还没有标签时，用正指向那个提交的分支名，例如 `--ref main --commit <提交>`。

## 工具链和区内安装

在主机上，拿到检出之后：

```bash
cd /opt/lpcoa/src/<提交>
platform/buildhost/host/install-toolchain.sh          # 装；结尾自己做一遍检查
platform/buildhost/host/install-toolchain.sh --check  # 只检查，什么都不改
export PATH=/usr/local/bin:$HOME/.local/bin:$PATH     # 重新登录后 /etc/profile.d/lpcoa-toolchain.sh 会带上；发脚本时要自己写这一行
(cd coa && scripts/cn-inregion-setup.sh)              # COA 的依赖，走国内镜像源
```

版本锁定在 `host/toolchain.env`，测试保证它与该对齐的地方一致：

| 工具 | 版本 | 必须等于 |
|---|---|---|
| Node | 22.23.4 | `coa/.mise.toml` |
| pnpm | 10.34.5 | `coa/.mise.toml` |
| uv | 0.13.9 | 不低于 `coa/pyproject.toml` 的 `required-version`（0.13.4） |
| AWS CDK 命令行 | 2.1127.0 | `coa/pnpm-lock.yaml` 解析出的 `aws-cdk`，以及控制台主机锁定的 `LAUNCHPAD_CDK_CLI_VERSION`（`launchpad/infra/ec2/cdk-cli.sh`）。两处有一处变了而另一处没变，测试失败 |
| git、make、Python 3.12、Java 17、Maven、docker、`qemu-user-static` | 系统包 | Amazon Linux 2023 的仓库版本跟着镜像走，不升级系统就不变 |

- Node 的压缩包以 root 解包、来自镜像站，所以先比对 SHA-256，不符就不解包。`NODE_SHA256` 为空时脚本拒绝安装。现在填的值是 `node-v22.23.4-linux-x64.tar.xz` 在 `https://nodejs.org/dist/v22.23.4/SHASUMS256.txt` 里的那一行，与镜像站 `https://npmmirror.com/mirrors/node/v22.23.4/SHASUMS256.txt` 里的同一行逐字相同。换 Node 版本时在同一个提交里换它。
- `install-toolchain.sh` 在 Amazon Linux 2023 上约 20 秒装完。`qemu-user-static` 登记的处理器名是 `qemu-aarch64`，脚本认 `qemu-aarch64*` 任意一个，与 COA 的预检一致。重启之后登记还在。
- Amazon Linux 2023 的镜像里没有 `make`，而 COA 的安装是 `make setup`，所以它在系统包的清单里。
- COA 的安装用 `uv tool install` 把 pre-commit 装到 `~/.local/bin` 再直接调用。这个目录不在 PATH 上时 `make setup` 以 127 退出，所以上面那一行 `export PATH` 不能省。
- 不用 mise：它的 Python 和 pnpm 取自 GitHub 的发布包，区内下载不可靠。
- **脚本不跑 `cdk bootstrap`，主机角色也没有这个权限。** 引导栈 `CDKToolkit` 全账号共用，升级它是单独的、要记录的操作。

## 构建输入和文件服务

镜像构建有三个文件从这台主机的文件服务取：

| 文件 | 为什么不直接从镜像源取 |
|---|---|
| spaCy 模型轮子 | 没有国内镜像 |
| Ontop 压缩包 | 没有国内镜像 |
| PyTorch 的 CPU 轮子（192 MB） | 区内的镜像站有，但它对 pip 这类客户端限速：构建里这一步约 180 KiB/s、十六七分钟，同一时刻 curl 取同一个文件是 17 MB/s |

没有 ICP 备案的账号，S3 的匿名和预签名 GET 都回 401，所以镜像构建不能直接拿 S3 地址。主机用自己的角色把文件拷下来，再由本机的文件服务在 `172.17.0.1:8765` 上提供给构建。

**放进制品桶**，在能上 github.com 和 download.pytorch.org 的机器上做一次：

```bash
mkdir -p spacy ontop-5.5.0 torch
curl -fsSL -o spacy/en_core_web_sm-3.8.0-py3-none-any.whl \
    https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl
curl -fsSL -o ontop-5.5.0/ontop-cli-5.5.0.zip \
    https://github.com/ontop/ontop/releases/download/ontop-5.5.0/ontop-cli-5.5.0.zip
curl -fsSL -o 'torch/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl' \
    'https://download.pytorch.org/whl/cpu/torch-2.13.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl'
sha256sum -c <本仓库>/platform/buildhost/host/build-inputs.sha256      # 三行 OK 才继续
B=s3://lpcoa-v3-artifacts-<ACCOUNT_ID>-cn-northwest-1/build-inputs
aws s3 cp spacy/en_core_web_sm-3.8.0-py3-none-any.whl $B/spacy/        --region cn-northwest-1
aws s3 cp ontop-5.5.0/ontop-cli-5.5.0.zip             $B/ontop-5.5.0/  --region cn-northwest-1
aws s3 cp 'torch/torch-2.13.0+cpu-cp312-cp312-manylinux_2_28_x86_64.whl' $B/torch/ --region cn-northwest-1
```

PyTorch 轮子的文件名里有一个 `+`：磁盘上和桶里的名字带 `+`，写成地址时是 `%2B`。它的校验值取自 download.pytorch.org 索引页上这个文件的 `#sha256=`，与从区内镜像站下载的那一份实际算出来的值相同。

**在主机上**：

```bash
platform/buildhost/host/fetch-build-inputs.sh           # 逐个拷贝，校验，核对服务
platform/buildhost/host/fetch-build-inputs.sh --check   # 每次部署前：只校验和核对
```

通过的条件：三个文件的 SHA-256 等于 `host/build-inputs.sha256`；`lpcoa-build-inputs.service` 是 `enabled`（重启后会自己起来）且在运行；`http://172.17.0.1:8765/` 下三个文件都答 200。

部署时这三个变量的值是固定的。地址、端口、路径是镜像指纹的一部分，各次部署之间不能变。

```bash
export SCL_IMAGE_SPACY_MODEL_URL="http://172.17.0.1:8765/spacy/en_core_web_sm-3.8.0-py3-none-any.whl#sha256=1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85"
export SCL_IMAGE_ONTOP_BASE=http://172.17.0.1:8765
export SCL_IMAGE_TORCH_FIND_LINKS="http://172.17.0.1:8765/torch/torch-2.13.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl#sha256=4ca4a9394b0c771238a4f73590fdbbc4debad85ed0fa63d026ae1b085da7d6e2"
```

**`SCL_IMAGE_TORCH_FIND_LINKS` 给的是轮子自己的地址加 `#sha256=`，不是目录。** 用 pip 26.0.1 试过，文件服务绑在 `172.17.0.1`：

- 给目录页（`http://172.17.0.1:8765/torch/`）不行：pip 把不是 https、也不是本机回环地址的页面当作不可信来源直接忽略（"not a trusted or secure host"），找不到包。要它认得加 `--trusted-host`，那就得改 Dockerfile。
- 给轮子的地址行：pip 把它当作一个文件，不当作页面。带上 `#sha256=` 之后下载下来的文件与校验值不符就拒绝安装。不带也能装，但那样就没有人核对内容了，所以 CDK 应用在合成时拒绝不带校验值的明文地址。
- 约束文件里钉的是 `torch==2.13.0+cpu`，只有这个轮子符合。它的依赖（sympy、networkx、jinja2 等）和其余所有包仍然从 PyPI 镜像取（`SCL_IMAGE_PIP_INDEX_URL`、`SCL_IMAGE_TORCH_INDEX_URL`）。第二条 `pip install` 时 torch 已经装好且符合约束，不会再取一次。

这个值是 preprocessing 镜像的构建参数，换它会让镜像的指纹变。torch 换版本时（`coa/packages/sources/documents/preprocessing/constraints.txt`），文件名、校验值、这个变量三处一起换。测试会在它们不一致时失败。

其余的镜像源变量见 `coa/docs/cn/interfaces/dev-setup.md` 第 6.4 节。

服务只绑在 `172.17.0.1` 上。这是主机自己的地址，构建容器够得着，主机之外够不着。它以临时的非 root 用户运行，`Restart=always`：地址还没配好时它每 5 秒重试，不需要人管。

## 验证步骤

三条，前一条通过了才做下一条。先决条件：`./buildhost.py verify $T` 退出码 0，并且显示 `Systems Manager: online`。

| # | 验证什么 | 怎么做 | 通过标准 |
|---|---|---|---|
| 1 | 区内安装脚本通过 | 主机上：`install-toolchain.sh`，然后在检出里 `(cd coa && scripts/cn-inregion-setup.sh)` | 两条都退出码 0；`install-toolchain.sh --check` 每一行都是 `ok:`；`(cd coa && scripts/cn-inregion-setup.sh --check)` 退出码 0。把 `--check` 的输出存下来 |
| 2 | 文件服务是自启的 | 主机上 `fetch-build-inputs.sh` 通过之后：操作者 `./buildhost.py stop $T`，`./buildhost.py start $T`；**不做任何手工启动**，在主机上 `fetch-build-inputs.sh --check` | 退出码 0。另看 `systemctl is-enabled lpcoa-build-inputs.service` 输出 `enabled` |
| 3 | 从主机做一次只读的 `cdk diff` | 见下 | 命令退出码 0，输出里没有 `AccessDenied`、没有 `could not be used to assume`；检出仍然干净 |

第 3 条分两步。先在主机上确认主机角色扮演得了 CDK 的角色。这一步不改任何东西，只打印临时凭证的到期时间，不显示凭证本身。

```bash
aws sts assume-role --region cn-northwest-1 --role-session-name lpcoa-buildhost-check --query Credentials.Expiration \
    --role-arn arn:aws-cn:iam::<ACCOUNT_ID>:role/cdk-hnb659fds-lookup-role-<ACCOUNT_ID>-cn-northwest-1
```

再做 diff。`coa/scripts/deploy.sh` 没有“只做 diff”的模式，下面是按它组装上下文的方式写的：

```bash
export PATH=/usr/local/bin:$HOME/.local/bin:$PATH AWS_REGION=cn-northwest-1 AWS_DEFAULT_REGION=cn-northwest-1
cd /opt/lpcoa/src/<提交>/coa
set -a; . <部署用的变量文件>; set +a   # 放在检出之外，不入库。阶段一至少要：SCL_PREFIX、地址栈的三个变量、
                                       # SCL_VPC_ID 和随它给的几项（SCL_VPC_CIDR_BLOCK、SCL_VPC_AZS、SCL_VPC_PUBLIC_SUBNET_IDS、SCL_VPC_PRIVATE_SUBNET_IDS、
                                       # SCL_EXECUTE_API_VPC_ENDPOINT_ID）、SCL_IDP_ADMIN_USERNAME（可选再加 SCL_IDP_ADMIN_EMAIL）、SCL_LLM_BASE_URL、SCL_LLM_API_KEY_SECRET_ARN
ENV=v3; REPO_ROOT=$PWD; CONTEXT=(--context "env=$ENV"); source scripts/lib/cdk-context.sh
UV_DEFAULT_INDEX=https://pypi.tuna.tsinghua.edu.cn/simple pnpm --filter coa-infra exec cdk diff --no-change-set \
    "${CONTEXT[@]}"                       # 后面可以跟栈名只看几个栈，例如阶段一的 coa3-v3-network coa3-v3-eni-warm coa3-v3-identity
```

- **`--no-change-set` 不能省。** 不带它，这个版本的 `cdk diff` 默认会为已存在的栈建一个变更集再删掉。它的帮助里写着：`--change-set` 用部署角色建变更集来分析替换。那就不是只读了。
- 区内安装之后不需要先 `pnpm nx run-many -t build`：全新的检出里直接跑整个应用的 diff 约一分钟。
- `UV_DEFAULT_INDEX` 只放在这一条命令上，不要在 shell 里导出，否则之后的 `uv sync` 会改写 `uv.lock`。
- 第一次部署之前环境的栈都不存在，diff 显示的是“全部新建”。这一步验证的是主机到 CDK 角色这条路和主机上能合成，不是差异的内容。

## 主机角色做不了的步骤：在操作者的机器上做

分工：**构建主机只做构建和 `deploy.sh`。凡是要写账号里别的东西的步骤，在操作者自己的机器上用管理员等效凭证做。** 主机角色对 `/<COA 前缀>/` 下的参数只读，这是有意的。

### 两阶段之间写 `/<COA 前缀>/config`

顺序是：主机上跑阶段一，**操作者的机器上写配置**，主机上跑阶段二。

```bash
# 操作者的机器。检出与主机上部署的是同一个提交；models.json 是模型网关里的模型名，不入库
cd <本仓库的检出>/coa
export AWS_PROFILE=<配置名> AWS_REGION=cn-northwest-1

# 1. 不带 --write：只读 identity 栈的输出并打印将要写入的内容。人读一遍：
#    签发者地址里是地址栈的那个地址，前缀是 coa3
scripts/cn_deploy_config.py --prefix coa3 --env v3 --models <models.json>

# 2. 写入
scripts/cn_deploy_config.py --prefix coa3 --env v3 --models <models.json> --write
```

- 前缀和环境名必须显式给出，没有默认值。保留的前缀被拒。
- 之后回到主机跑 `scripts/deploy.sh v3 --phase 2`。它开头会自己做一次 `cn_deploy_config.py --check`，把刚写入的配置与 identity 栈、与地址栈的地址比对。这一步只读，主机角色做得了。比对不过就不部署。
- 不给主机加 `ssm:PutParameter` 的理由：这个参数只按前缀命名、不属于任何栈，写错了所有令牌校验都跟着错。它一个环境只写几次，不值得让一台跑下载代码的主机长期拿着写权限。

### 其余几项

| 步骤 | 在哪里做 |
|---|---|
| `cdk bootstrap`（建立或升级全账号共用的 `CDKToolkit`） | 操作者的机器，管理员等效凭证。单独做、单独记录，做的时候没有别的部署在跑。任何主机都不做 |
| `scripts/destroy.sh` | 操作者的机器 |
| `scripts/deploy-serve.sh` | 这台主机上跑不了：它不经 CDK，要主机自己的凭证能推镜像。更新都走 `deploy.sh` |
| 往制品桶放三个构建输入、`send-bundle` | 操作者的机器，见上文 |

## 权限：直接给了什么，仍然够得着什么

### 直接权限（模板里的全部语句）

| 语句 | 动作 | 资源 | 为什么 |
|---|---|---|---|
| `AgentChannels` | `ssm:UpdateInstanceInformation`，`ssmmessages` 的 4 个通道动作，`ec2messages` 的 6 个消息动作 | `*`（这些动作不接受资源） | Session Manager 和 Run Command。AWS 文档给的“最小 Session Manager 权限”加上旧版代理收命令用的 `ec2messages` |
| `AssumeCdkBootstrapRoles` | `sts:AssumeRole` | 四个 CDK 引导角色，逐个写名字，没有通配 | CDK 命令行靠它们发布资产、部署 |
| `ReadDeploymentParameters` | `ssm:GetParameter`、`GetParameters`、`GetParametersByPath` | `parameter/<COA 前缀>/*` | `/<COA 前缀>/config` 等。**只读**，没有 `PutParameter` |
| `ReadOwnStacks` | `cloudformation:DescribeStacks`、`ListStackResources` | `stack/<COA 前缀>-<环境>-*/*` | 部署脚本在 CDK 之前的核对（`coa/docs/cn/interfaces/dev-setup.md` 第 6.5 节） |
| `ReadBootstrapAndTestDatabaseStacks` | `cloudformation:DescribeStacks` | `stack/CDKToolkit/*`、`stack/<COA 前缀>-integ-test-databases/*` | 预检；测试库的对等连接上下文 |
| `ReadQueryTraceTableForGuard` | `dynamodb:DescribeTable` | `table/<COA 前缀>-<环境>-query-traces` | 查询轨迹的守卫 |
| `PreflightOpenSearchServiceLinkedRole` | `iam:GetRole` | OpenSearch 的服务关联角色 | 预检 |
| `PreflightAccountReads` | `lambda:GetAccountSettings`、`ec2:DescribeVpcs`、`DescribeInternetGateways`、`DescribeAddresses`、`DescribeSecurityGroups`、`servicequotas:GetServiceQuota` | `*` | 首次部署的配额预检。EC2 的 `Describe*` 不接受资源 |
| `ListOwnArtifactBucket`、`ReadWriteOwnArtifacts` | `s3:ListBucket`、`GetBucketLocation`、`GetObject`、`PutObject`、`AbortMultipartUpload` | 本栈的制品桶 | 取代码包和构建输入。没有删除对象的权限 |

模板里没有：任何托管策略；任何带通配的动作；IAM、ECR、Secrets Manager、KMS 的任何动作；任何别的桶；`/<COA 前缀>/` 之外的任何参数。

所以下面几件事主机角色**做不了**：两阶段之间写 `/<COA 前缀>/config`（要 `ssm:PutParameter`）；`deploy-serve.sh`（它不经 CDK，用主机自己的凭证推镜像）；`destroy.sh`；`cdk bootstrap`。谁来做、怎么做，见[主机角色做不了的步骤](#主机角色做不了的步骤在操作者的机器上做)。

### 账号给角色另挂了托管策略时

模板不是这个角色的全部。有的账号里有自动化，会在实例角色建好之后给它挂上 AWS 托管的 `AmazonSSMManagedInstanceCore`。`verify` 把它报告出来，不算失败。

这个策略给的是：对 `*` 的 `ssm:GetParameter`、`ssm:GetParameters`，以及 `GetDocument`、`DescribeDocument`、`GetManifest`、关联和清单上报的几个动作，加上模板里已经有的代理通道。

挂了以后：

1. **“主机角色只读 `/<COA 前缀>/` 下的参数”不成立。** 主机上跑的任何进程，只要知道名字，就能读这个账号、这个区域里的任何参数。模板里 `ReadDeploymentParameters` 那条语句只表达意图，不构成限制。
2. **读得到的范围。** 明文参数（String、StringList）读得到。加密参数（SecureString）取决于加密它的密钥：用专门建的 KMS 密钥的，主机角色没有 KMS 权限，解不开。用 Systems Manager 默认密钥的，应当按“主机读得到”来对待。
3. **只是读。** 这个策略里没有写参数、删参数的动作，也没有列参数的动作。按路径列只在 `/<COA 前缀>/` 下，来自模板。
4. **谁因此读得到。** 上得了这台主机的人，以及在主机上执行的下载来的代码：`pnpm install`、`uv sync` 装下来的包的安装脚本，用主机网络的镜像构建。docker 网桥上的构建容器因为 IMDS 跳数为 1 拿不到主机角色的凭证，不在其内。
5. **操作上的结论。** 不要把构建主机不该看到的东西放进明文参数或默认密钥加密的参数里。要挡住构建主机，放 Secrets Manager，主机角色没有它的任何权限。

模板没有改成“自己挂上这个策略”：那样在没有这类自动化的账号里会平白多给。模板里手写的代理权限留着，两者重叠，没有害处。

### 仍然够得着什么（不是隔离边界）

1. **经 CDK 的部署角色，够得着账号里的一切。** 部署角色可以让 CloudFormation 用 CDK 的执行角色干活，而执行角色默认是 `AdministratorAccess`。谁控制了这台主机，谁就能部署任意模板，改、删账号里任何别的栈都在权限之内。上表的“只读本环境”管的只是部署脚本在 CDK 启动之前自己读什么，管不了 CDK 启动之后的事。收窄它要重做引导栈的执行策略，那是对全账号共用资源的改动，不在本栈能做的范围内。
2. **两个发布角色**可以写全账号共用的资产桶和资产镜像仓库（`coa/docs/cn/interfaces/dev-setup.md` 第 6.5 节）。
3. **查找角色**能读账号里的大部分东西。
4. **直接权限里的账号级只读**：能列出全账号的 VPC、互联网网关、弹性 IP、安全组，以及 Lambda 的账号设置和配额。
5. **全账号的参数**，在账号给角色另挂了托管策略时：见上一小节。
6. **主机上跑的任何代码都拿得到主机角色的凭证。** IMDS 跳数设为 1，挡的是 docker 网桥上的构建容器。用主机网络的构建、主机上直接执行的安装脚本挡不住。
7. **出网是全开的**（安全组出站不限），因为镜像源和镜像仓库的地址不固定。
8. **主机和环境的其余部分在同一个 VPC 里。** VPC 里凡是按网段放行的东西，主机在网络上都够得着，比如接口端点。按安全组放行的够不着：主机的安全组不被任何规则引用。
9. **谁上得了主机**：账号里任何有 `ssm:StartSession` 或 `ssm:SendCommand` 权限的身份，对这台实例都等于有上面全部权限。

同一个账号里的几套环境靠名字隔离，不靠权限边界。本栈做到的是：模板自己不多给，没有管理员策略；默认动作够不着别的环境，脚本和工具只认本栈的桶、本栈的实例、本环境的名字；失误有一道拒绝名单。

## 每月费用估算

全部是估算。单价用 `aws pricing get-products` 查的，区域 `cn-northwest-1`，人民币，不含税，每月按 730 小时。

| 项 | 单价 | 一直开着 | 只在部署时开 |
|---|---|---|---|
| 实例 `m6i.2xlarge` | 2.71102 元/时 | 1,979 元 | 每开 1 小时 2.71 元 |
| 磁盘 120 GB gp3 | 60 GB gp3 约 32 元，按同一单价折算 | 约 64 元 | 约 64 元（停机也计） |
| 制品桶 | 没有查价。几百 MB 的包和三个构建输入 | 可以忽略 | 可以忽略 |
| 经 NAT 出网的流量 | 没有查价，也没有量过。NAT 网关按流量另计，基础镜像和软件包都走它 | 不在合计里 | 不在合计里 |
| **合计** | | **约 2,040 元** | **约 64 元 + 每小时 2.71 元**：每月开 10 小时约 91 元，开 30 小时约 145 元 |

## 测试

```bash
python3 -m pytest platform/buildhost/tests -q
```

只需要 Python 3、PyYAML、pytest、git、bash；装了 shellcheck 和 cfn-lint 时多跑两项。不访问 AWS，不联网，约 5 秒。

| 文件 | 断言什么 |
|---|---|
| `test_buildhost_template.py` | 环境标识没有默认值、模板里没有写死任何环境的名字；`Rules` 与 `platform/guard` 的名单一致；资源类型恰好是这 6 个，其中没有任何 VPC、子网、路由、网关；VPC 和子网取自参数；安全组没有固定的名字；实例不要公网地址；六个输出的名字；首次启动的脚本在替身命令下真的跑一遍：`daemon.json` 和 `lpcoa0` 的两个文件写出来的内容、它们排在装 docker 之前、文件服务的单元和环境文件没变、脚本的大小；没有入站规则、没有 SSH 密钥；IMDSv2 必须且跳数为 1；每块卷加密；镜像是 ID 不是“最新”参数；桶名带环境、私有、加密；角色没有托管策略、没有任何带通配的动作（`*`、`*:*`、`服务:*` 都不行）、通配资源只出现在两条不接受资源的语句上、只能扮演那四个角色、只读 `/<前缀>/` 下的参数、只写自己的桶；文件服务的单元与 `host/` 里的逐字节相同且在首次启动时启用；每个引用都能解析；模板不超过内联上限 |
| `test_buildhost_tool.py` | 拒绝发生在任何 AWS 调用之前（名单的每一行、不合规的栈名、`default`、中国区以外的区域）；别的账号的凭证什么都不读；`deploy` 只建一次、不更新、失败的栈不加保护；没给 VPC 和子网不建栈；主机用不了的网络在建栈之前被拒（子网在别的 VPC、子网自动分配公网地址、子网含有 `172.17.0.1`、VPC 有网段与 `192.0.2.0/24` 重叠），`172.17.0.0/16` 的 VPC 放行；文件服务的地址和网桥的网段在工具、模板、单元里相同；栈已存在时不读也不比较给的网络；凡是从已有的栈出发的用例，在按 ID 接收网络的栈和自己带 VPC 的栈上各跑一遍；`verify` 对 11 种不合格逐一报错，账号另挂的那个托管策略只报告不失败，不在线时先等代理注册；每条 AWS 调用都带区域；`start`、`stop` 只动栈自己的实例；`send-bundle` 到 `fetch-bundle.sh` 的整条路用真的 git 走通：完整包、增量包、带附注的标签，以及校验和不符、包里是别的提交、缺基线、检出被弄脏这四种必须拒绝的情形 |
| `test_host_scripts.py` | 版本锁定与 `coa/.mise.toml`、`coa/pyproject.toml`、`coa/pnpm-lock.yaml` 一致；构建输入的校验值与 `coa/packages/vkg/Dockerfile` 和 COA 的安装说明一致；脚本没有默认环境、没有三连的 `&&`、只读本环境的桶、不跑 `cdk bootstrap`；工具链检查在版本不对时失败且不改任何东西；没有校验值不解包 Node |
