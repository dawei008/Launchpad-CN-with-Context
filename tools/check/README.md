# tools/check：常设检查

## gates.py：顶层的统一门禁

`make verify` 调的就是它。各段、顺序、分组、排队、输出和退出码写在脚本开头，`tools/check/gates.py --list` 列出各段；
提交前和发布前各跑哪些见根目录 [CONTRIBUTING.md](../../CONTRIBUTING.md) 的"门禁"一节。

```sh
tools/check/gates.py                        # 全部
tools/check/gates.py light                  # 轻的五段
tools/check/gates.py coa --skip coa-setup   # 一组里去掉一段
```

`summary.json` 的要点：`result`（`passed` / `failed`，说的是点名的那些段）、`complete`（是不是每一段都跑了）、`commit`、
`dirty`（开跑时工作树有没有改动）、`sections[]`（每段的 `status`：`passed` / `failed` / `blocked` / `not-run`，以及 `rc`、`seconds`、`log`、`steps[]`）。
发布标签脚本要求 `result` 是 `passed`、`complete` 是 `true`、`commit` 是当前提交、`dirty` 是 `false`。

## tests/ 里按最长的名字读模板的检查：AWS 接口才拒绝、cfn-lint 查不出的约束

有几类约束只有建栈时服务才拒绝，被拒的那个资源所在的栈整个回滚：安全组说明里的字符、随前缀和环境名变长的资源名、
IAM 角色和托管策略说明里的字符、实例 UserData 的大小。cfn-lint 看到的是 `Fn::Sub`，判断不了。这几份测试把每个值按最长的情况算出来再查：

| 测试 | 查什么 |
|---|---|
| `test_cloudformation_api_constraints.py` | 安全组和规则的说明只用 EC2 接受的字符，不超过 255 个 |
| `test_aws_name_length_limits.py` | 每个带长度上限的资源名（桶 63、角色 64、函数 64、运行时 48、搜索域 28、负载均衡和目标组 32 等，表在文件开头）在最长的名字下不超限；部署工具推出的名字、交给主机模板的参数也查 |
| `test_iam_description_characters.py` | IAM 角色和托管策略的说明只用 IAM 接受的字符（ASCII 和 Latin-1 的可打印字符），不超过 1000 个 |
| `test_instance_user_data_size.py` | 实例的 UserData 在各参数取最长值时不超过 16 KB |

“最长的名字”不是写死的：`templates_at_their_longest.py` 拿部署工具自己的静态检查去问，哪些前缀、环境名它肯收，取其中最长的。
模板里的参数按它自己的 `AllowedPattern`、`MaxLength` 取最长值。

读的东西有两层。仓库里的模板和部署工具推出的名字随时能读，在 `tools` 段里跑。两个 CDK 应用的合成结果要先装产品的依赖，
所以读合成结果的那几条平时跳过，门禁在 `coa-synth` 和 `lp-verify` 两段里带着 `LPCOA_SYNTHESIZE` 再跑一遍。装好依赖的检出里手工跑：

```sh
LPCOA_SYNTHESIZE=coa,launchpad $HEAVY_RUN python3 -m pytest tools/check/tests/test_aws_name_length_limits.py \
  tools/check/tests/test_iam_description_characters.py tools/check/tests/test_instance_user_data_size.py -q -p no:cacheprovider
```

模板里新加一种带名字的资源而表里没有它的上限时，测试会红：到那个服务的 API 参考里查到上限填进 `LIMITS`，查不到或者它不是这次部署起的名字，
就连同原因填进 `NOT_A_LIMITED_NAME`。都不联网，不访问 AWS。

## hooks/pre-commit 和 install-hooks.sh：可选的提交钩子

钩子只做一件事：`scan-sensitive.py --staged`。安装是每个工作树自己的事：

```sh
tools/check/install-hooks.sh              # 给当前工作树装
tools/check/install-hooks.sh --status
tools/check/install-hooks.sh --uninstall
```

- 它把 `core.hooksPath` 指到这个工作树的 `tools/check/hooks`，写在这个工作树自己的配置里（`git config --worktree`）。
  不往 `.git/hooks` 里放任何东西：那个目录所有工作树共用。
- 为了让配置能只属于一个工作树，要打开 git 的 `extensions.worktreeConfig`。这一项写在共用的配置里，本身不改变任何行为；
  还没打开时安装脚本会打开它并说明。卸载不会把它关掉。
- 装了以后，这个工作树只运行 `tools/check/hooks` 下的钩子，共用目录里已有的钩子在这个工作树里不再运行。
- `core.hooksPath` 已经指向别处时，安装脚本不改它，报出来由你决定。
- 临时不想跑：`git commit --no-verify`。门禁里的整仓库扫描不受影响。

## scan-sensitive.py：仓库里不能有账号 ID、真实邮箱、公网 IP、没人看过的主机名、密钥、真实环境的资源标识

```sh
tools/check/scan-sensitive.py                    # 扫整个仓库里 git 跟踪的文件；有命中退出码 1
tools/check/scan-sensitive.py coa launchpad      # 只扫这些路径
tools/check/scan-sensitive.py --walk launchpad   # 扫磁盘上的目录，含还没 git add 的文件（提交前用）
tools/check/scan-sensitive.py --staged           # 只扫这次提交暂存的内容（读暂存区，不读磁盘）；提交钩子用的就是它
tools/check/scan-sensitive.py --show-context     # 把命中行打到标准错误，值已换成 sha256 的前 12 位
tools/check/scan-sensitive.py --needles-from <真实环境的文档目录> ...
                                                 # 另外拿那里文档里的真实值逐个比对
```

第一种是顶层门禁的第一段（`make scan`）；`--staged` 接在提交钩子上（见上）。不访问 AWS，不联网。

`--staged` 只看这次提交动到的文件，所以"同一个账号 ID 在别的文件里的每次出现也算"这种跨文件的判断要靠整仓库的那一种；
这样的数在 `--staged` 里多数会落到"没看过的 12 位数"而被拦住；形状像时间戳或挨着时长字样的不会，要靠整仓库的那一种。

判定规则在 `sensitive_rules.py`。

| 类别 | 算命中的 | 不算的 |
|---|---|---|
| 账号 ID | 出现在 ARN、ECR 地址、桶名或 "account" 字样旁边的 12 位数，以及同一个数在别处的每次出现 | 占位数字：用到的数字种类不超过 4 种（`111122223333`、`100000000001`），或顺序数字（`123456789012`） |
| 没看过的 12 位数 | 不在账号上下文里、也不在放行名单里的 12 位数 | 形如 `YYYYMMDDhhmm` 的时间戳、UUID 的尾段、键名是时长或大小的字段值 |
| 邮箱 | 域名不是示例域名的地址 | `example.com` 一类保留域名、测试里惯用的假公司域名、"拦截个人邮箱"测试的输入 |
| 公网 IP | 公网地址 | 私有、保留、文档网段（`192.0.2.0/24`、`198.51.100.0/24`、`203.0.113.0/24`）、公共 DNS、四段都是一位数的（版本号）、X.509 的标准对象标识符、SVG 路径数据 |
| 主机名 | URL 里的主机，和最后一段是公网顶级域的裸主机名（`.top`、`.io`、`.app` 这类同时是普通单词的，只在文档的引号或反引号里、至少三段时认） | 保留的示例域名（`example.com`、`*.example`、`*.test`、`*.invalid`）、上游的测试里惯用的几个假公司（`corp.com`、`x.com`）；新写的例子用保留的名字（`api.other-host.example`）；放行名单里的公开站点，按后缀放行（写 `github.com`，`api.github.com` 也过）。一套真实部署的域名不能放行，只能改掉 |
| 密钥样字符串 | AWS 访问密钥、私钥块、各家令牌、JWT、带引号的长密钥值 | 带 `EXAMPLE`、`FAKE` 等字样的；分页游标和幂等键；几个字符的假私钥块 |
| 资源标识与主机名 | `i-0…`、`vpc-0…`、`vpce-0…` 这类标识，CloudFront、API Gateway、搜索域的主机名 | 随机段像示例的（字符种类不超过 6 种，或带 `0123456789`、`abcdef` 这类顺序串） |
| 平台生成的资源名（也记在"资源标识与主机名"里） | `<名字>-<10 位后缀>`：Agent 运行时、网关、记忆库的编号，网关工具的全名（后面跟 `___<工具>`） | 后缀没有数字或没有字母；带 `abcd`、`1234`、`0123`、`example`、`test` 这类字样或字符种类不超过 5 种；只有一种大小写时：十六进制的一截、"一个词加一个数"（`target0001`）、字母数字逐个交替（`a1b2c3d4e5`）；所在的一整串超过 80 个字符（编码过的数据）。测试里要写这种名字，后缀用 `AbCdEf1234`、`abc1234567` |
| 已知真实值 | 只在给了 `--needles-from` 时检查：那里的文档里出现过的账号 ID、公网 IP、资源标识、主机名 | 没有例外，不能放行 |
| 冻结名单里的值 | 任何一个词（包括嵌在主机名、ARN、带前后缀的名字里的那一截），sha256 落在 `platform/guard/frozen-environments.json` 的 `hashed.sha256` 里。有些资源标识（例如另一套环境的网关 ID）不能写进仓库，名单里只存它们的哈希；这一类查的是原值有没有进来 | 没有例外，不能放行。名单读不了时不扫描，退出码 2 |

只靠模式的扫描会漏。往仓库里搬任何真实环境的材料（台账、手册、运行记录）时，带上 `--needles-from`，拿那些材料里的值逐个比对着再扫一遍。

## sensitive-allowlist.tsv：放行名单

每行三列，用制表符分隔：类别、值（或 `sha256:` 加值的 sha256 前 12 位）、理由。

- 只放公开的或本来就是假的值：上游公开文件里的角色邮箱、测试里的边界地址、测试里编的资源标识。
- 真实的账号 ID、密钥、个人邮箱不能放行，只能改掉。类别"账号 ID"、"已知真实值"和"冻结名单里的值"不读放行名单。
- 加一条之前先用 `--show-context` 看命中行，确认它是什么。`sha256:` 的写法就是为了不把原值再抄一遍。

## 没有覆盖的

- 二进制文件、锁文件、非 UTF-8 文件不扫内容。
- "冻结名单里的值"按词比对：值被拆开写（换行、拼接、转义、编码过）就认不出；只查现行文件，不查提交历史。
  短于 8 个字符的值不查。测试在 `tools/check/tests/`，用的是编造的值和它们的哈希。
- 主机名只认 CloudFront、API Gateway、搜索域三种形状；别的服务的主机名、内部域名不认。
- 人名、用户提问的原文这类没有固定形状的内容不认，需要人看。

## doc_facts.py：文档里说到的路径、命令、配置和路由，仓库里都要有

```sh
tools/check/doc_facts.py                            # 查全部对外的文档；有已知清单之外的"不对"退出码 1
tools/check/doc_facts.py --review                   # 再列出规则认不准、要人看的
tools/check/doc_facts.py --all                      # 已知清单里记着的也列出来
tools/check/doc_facts.py launchpad/docs/setup.md    # 只查点名的文档
```

读哪些文档写在脚本开头的 `DOCUMENTS` 里：根目录和各产品的 README、`docs/deployment-guide/`、两个产品的 `docs/`、
`integration/`、`platform/`。夹具、样例数据、术语表不读。只读 git 跟踪着的文件，不联网，不导入产品代码。

| 类 | 从文档里找什么 | 对着什么核对 | 算"不对"的 | 只列给人看的 |
|---|---|---|---|---|
| 站内链接和锚点 | 正文里的 `[文字](路径#标题)` | 跟踪着的文件；目标文档的标题按 GitHub 的规则生成的锚点 | 文件不在、标题不在 | — |
| 文件和路径 | 行内代码和代码块里带源文件扩展名的路径、从顶层目录写起的三段以上的路径、`文件.py::测试名` | 跟踪着的文件和目录。按仓库根、文档所在目录和各级上层目录读，再按"仓库里有没有以它结尾的路径"读 | 哪种读法都找不到；文件里没有那个测试 | 第一段不是仓库里任何目录名的路径 |
| 命令和开关 | 代码块和行内代码里叫仓库脚本的命令、`make`、`npm run` | 脚本和它导入的本地模块里写着的 `--开关` 和子命令；Makefile 的目标；`package.json` 的 `scripts` | 开关、子命令、目标、包脚本不在 | 脚本把参数原样转给别的程序；子命令的名字不是字面量 |
| 配置键和默认值 | `LAUNCHPAD_`、`LPCOA_`、`SCL_`、`COA_` 开头的变量名；表头是"Setting / 配置项"的表；带"Default / 默认值"一列的表里的设置项和变量 | Launchpad 的设置模型（字段和默认值）；文档以外的文件里出现过的名字；代码里紧挨着变量名的默认值 | 没有这个变量或设置项；默认值和代码里的不一样 | 不带产品前缀、别处也找不到的大写名字；代码里找不到默认值的 |
| 接口路由和错误码 | `GET /api/…`、接口表里方法和路径各占一格的行、COA 文档里的 `POST /namespaces/…`（入口挂在 `/api` 下的写法也算）；带着状态码写的错误码（`409 agent.deploy_in_progress`） | Launchpad 后端声明的路由和授权表；COA 的 Smithy 模型；产品代码里写着的错误码 | 没有这条路径；路径有、方法不是这个；代码里没有这个错误码 | 代码里只有错误码的最后一段单独写着 |
| 中英两版的命令 | `x.md` 和 `x.zh-CN.md` 代码块里的命令 | 互相比 | 同一条命令，一版带的开关另一版没有 | 只在一版里出现的命令 |

不在版本库里是对的东西不算：`.gitignore` 管着的文件（操作员自己写的配置）、生成和安装出来的目录、模板渲染出来的文件
（`x.py` 在仓库里是 `x.py.tmpl`）、主机上的绝对路径、带通配和占位的路径。

查出"不对"时改文档：改成现在的行为。文档对、是代码把东西弄丢了的，改代码。

## doc-facts-known.tsv：已知、还没改的

每行四列，制表符分隔：类（`links` / `paths` / `commands` / `config` / `routes` / `pairs`）、文件、东西、理由。
测试要求检查查出来的和这份清单正好一致：文档新写错一处会红，清单里的一条改好了而没有删也会红。

## doc_facts.py 没有覆盖的

- 整段讲一个已经没有的功能、而没有点到任何路径、命令、变量和路由的文字。
- JSON、YAML 示例里的键；前端的页面地址；别的系统（身份源、模型网关、AWS）的接口；`nx` 的目标。
- 不带目录、只写文件名的文件（`test_x.py`）；写成 `模块.函数` 的名字。
- 命令的位置参数和开关的取值；只认 `--长开关`。
