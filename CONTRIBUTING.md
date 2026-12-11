# 参与和开发

产品是什么、怎么部署，见 [README](README.md)。

- [参与](#参与)
- [准备](#准备)
- [门禁](#门禁)
- [版本号](#版本号)
- [发布：钉住版本](#发布钉住版本)
- [提交钩子（可选）](#提交钩子可选)
- [规矩](#规矩)

## 参与

第一个公开版本暂时不接受合并请求（PR）。提了也不会被合并，不是嫌改得不好，是还没准备好接。

欢迎提议题：缺陷、部署时卡住的地方、想要的功能都可以。写上版本号（根目录的 [`VERSION`](VERSION)）、区域、做了什么、看到了什么。贴日志和截图之前把账户 ID、地址、令牌去掉。

安全问题不要提议题，按 [SECURITY.md](SECURITY.md) 报告。在议题和讨论里怎么相处，见[行为准则](CODE_OF_CONDUCT.md)。

什么时候开始接 PR、要不要签贡献协议，定了会写在这里。本页余下的部分是给在这个仓库里改代码和发版本的人看的。

## 准备

门禁在本机跑，不依赖任何 CI 服务。要装好的工具：

| 要跑什么 | 需要 |
|---|---|
| `make verify-light`（前五段） | Python 3.11 以上，`pytest`、`PyYAML` |
| COA 的段 | `mise`（由它带出 python、java、node、pnpm）和 `uv` |
| Launchpad 的段 | `uv`、node 与 npm、`cargo` |

git 低于 2.36 时 Launchpad infra 有 9 个用例跳过。两个产品各自的开发说明在 [`launchpad/README.md`](launchpad/README.md) 和 [`coa/README.md`](coa/README.md)。

## 门禁

一个入口：

```sh
make verify-light    # 提交前：约 20 分钟（integration 一段约 18 分钟）
make verify          # 发布前：整套，机器不忙时约一小时
make <段>            # 单独一段，名字见下表；make coa、make launchpad 是一个产品的全部段
```

各段按固定顺序跑，一段失败不停；装依赖的段失败时，靠它的几段记为 blocked。可以不跑的一步（只有 `lp-verify` 里走控制台的那一步）以 77 退出时，它那一段记为 skipped：不算通过，也不算整套。

| 顺序 | 段 | 内容 | 重 |
|---|---|---|---|
| 1 | `scan` | 敏感串扫描，整个仓库（`tools/check/scan-sensitive.py`） | |
| 2 | `version-check` | 版本号只有一个来源（`tools/release/version.py check`） | |
| 3 | `tools` | `tools/check`、`tools/release` 的测试 | |
| 4 | `platform` | 冻结名单、地址栈、构建主机、VPC 栈的测试 | |
| 5 | `integration` | 接线工具、部署预检的测试；数据服务自带验收的脚本测试（`coa/e2e-cn/tests`，系统的解释器，要 playwright 和 chromium，约 4 分钟） | |
| 6 | `coa-setup` | COA 按锁文件装依赖、Smithy 代码生成 | 是 |
| 7 | `coa-lint` | `make lint`：版本副本、分区检查、Dockerfile 来源、各项目 lint；`ruff check e2e-cn`（它不是 nx 项目） | 是 |
| 8 | `coa-test` | 各项目的测试（`nx run-many -t test`） | 是 |
| 9 | `coa-infra-py` | infra 的 Python 测试 | 是 |
| 10 | `coa-test-repo` | 仓库级测试 `coa/tests/unit` | 是 |
| 11 | `coa-synth` | 宁夏区整套合成（前缀 `coa3`、环境名 `v3`、占位地址）；再按部署工具允许的最长名字合成，查名字长度、IAM 说明的字符、UserData 的大小 | 是 |
| 12 | `lp-setup` | Launchpad 按锁文件装依赖 | 是 |
| 13 | `lp-verify` | Launchpad 的 `make verify`（含并入的数据页面的测试）；再按最长的环境名合成，查同样三项；再在这个检出的控制台和真的 Keycloak 上走数据服务验收里由浏览器走的九项（`coa/e2e-cn/tests/console_local/gate.sh`，要 Docker 和 nginx；没有时这一步记为没跑，这一段记为 skipped，不算通过） | 是 |

**提交前**：`make verify-light`，再加上你改到的那个产品的段：改了 `coa/` 跑 `make coa`，改了 `launchpad/` 跑 `make launchpad`，
两边都改（`x:` 提交）两边都跑。依赖已经装过时加 `SKIP="coa-setup lp-setup"`。

**发布前**：在干净的 `main` 上跑 `make verify`，整套、不跳段、全部通过，然后 `make release-tag`（见[发布](#发布钉住版本)）。

- **排队**：重的段经排队脚本跑，几个工作区同时跑门禁时不互相挤占。脚本取自环境变量 `HEAVY_RUN`，没有就找 `PATH` 上的 `heavy-run`；
  两处都没有时重的段拒绝运行。机器只有你一个人在用时：`make verify NO_QUEUE=1`。
- **手工跑 pytest 也经它**：在几个工作区共用的开发机上，任何 pytest 都经排队脚本跑，它给命令加内存上限（默认 32G，
  `LPCOA_HEAVY_MEM` 可改）。整套或一个大目录用 `$HEAVY_RUN <命令>`（等 6 个名额之一）；只跑一个文件或一个小目录用
  `$HEAVY_RUN --now <命令>`（不排队，上限照旧）。仓库里自己起 pytest 的入口（Launchpad 的 `make verify` 和几个测试目标、
  `samples/byoc/check.sh`，COA 的 `make test-unit`、各项目的 nx `test` 目标和 `e2e-cn`、`idp/scripts` 下起测试的三个脚本，门禁轻的几段）在设了 `HEAVY_RUN` 时
  自己这样做（`tools/check/via-heavy-run.sh`），没设就和原来一样直接跑；所以直接起它们就行，不用外面再套一层。
- **单个测试的时限**：每个测试最多跑十分钟（各处 pytest 配置里的 `timeout = 600`），到时结束它所在的进程（并行时是那一个
  工作进程），而不是只把它记成失败：失败的测试留下的后台线程还会接着跑。确实要更久的测试自己写
  `@pytest.mark.timeout(<秒数>)` 和一句理由，不改全局的数。
- **结果**：`.gates/summary.json`（换位置用 `GATES_OUT=<目录>`）记着提交号、每一段的结果、退出码、秒数和日志位置，日志在 `.gates/logs/`。
  退出码 0 是点名的段都通过，1 是有失败，2 是没跑起来。
- **入口自己处理掉的环境问题**：所有段都不带 AWS 凭证；并行数封顶（pytest 6、vitest 4、cargo 6）；测试的临时目录用短路径，跑完即删
  （Launchpad 策略引擎的测试把套接字放在临时目录下，路径一长就成片失败）；开跑前清掉被删的包留下的、只剩字节码的目录。

入口脚本的细节（分组、输出格式）见 [`tools/check/README.md`](tools/check/README.md)。

## 版本号

两个产品共用一个版本号，在根目录的 [`VERSION`](VERSION) 里。改版本号：改 `VERSION`，跑 `make version-sync`，提交。

清单和锁文件里的版本号是它的副本（包管理器要求清单里写死），由 `tools/release/version.py` 写入和核对。README 页首的版本徽章不是副本：它读公开仓库最新的发布，公开之前显示上一版。
运行时显示的版本直接读 `VERSION`：COA 的 `runtime-config.json`，Launchpad 的 `/api/health`、接口文档和控制台侧栏。
COA 上下文服务的镜像标签默认是 `v<VERSION>-<短提交号>`。
仓库里出现第二个 `VERSION`、某个副本不一致、或者新加的清单没有归类，`make version-check` 都会失败。

## 发布：钉住版本

一个标签同时确定两个产品：`v<VERSION>`，附注标签，不移动。发新版本先改 `VERSION`。

```sh
make verify                  # 干净的 main 上，整套通过
make release-tag             # 演练：核对，打印要打的标签和要钉的提交，什么都不动
make release-tag EXECUTE=1   # 在本地打标签；不推送
```

只有在 `main` 上、工作树干净、版本副本一致、门禁汇总是这个提交的整套通过、标签还不存在时才打。打完按它打印的填：

| 用在哪 | 填什么 |
|---|---|
| 部署变量文件（`integration/deploy`） | `LPCOA_RELEASE_TAG` 填标签，`SCL_EXPECT_COMMIT` 填标签指向的 40 位提交号 |
| COA 部署（`coa/scripts/deploy.sh`） | `SCL_EXPECT_COMMIT`：只从这个提交的干净检出部署 |
| 构建主机取代码 | `platform/buildhost/buildhost.py send-bundle … --ref <标签> --commit <提交号>` |
| Launchpad 主机 | `scripts/host-update.sh --ref <标签>` |

热修是唯一不在 `main` 上打的情形：已发布的版本要单独修一处、而 `main` 已经往前走了，就从上一个发布标签开一个分支，修复和新的 `VERSION` 提交在这个分支上，在它上面跑整套 `make verify`，再 `make release-tag HOTFIX_OF=<上一个发布标签>`（可与 `EXECUTE=1` 同用）。它另外核对：那个标签是附注的发布标签，`HEAD` 是它的后代并且它是历史里最新的发布标签，`VERSION` 比它大。其余各条不变。

脚本自己从不推送。标签推不推、什么时候推，由仓库的维护者定。

## 发布：版本说明和升级清单

1.0.8 是这个仓库公开发布的第一个版本，没有更早的公开版本可以升级上来。

- **版本说明**在 [`docs/deployment-guide/release-notes.md`](docs/deployment-guide/release-notes.md)，每个版本一节，写给要部署或升级的人：这一版是什么，验证到什么程度，已知问题。上一版的已知问题还成立的，逐条带到这一版。从 1.0.9 起另写升级的人要读的三样：会变的资源、升级时要多做的、升级后要验的。
- **升级清单**每个版本一份，在 `integration/deploy/upgrades/<版本>.json`：从上一个公开版本升上来时要人做的一次性步骤，升级命令到了关口逐条打出来。从 1.0.9 起每个版本都有一份；没有一次性步骤的版本也留一份空的。
- 发布过的版本说明和升级清单不再改。写错了的，在下一版的说明里更正。

## 提交钩子（可选）

```sh
make hooks-install      # 给当前这个工作树装；make hooks-uninstall 卸掉
```

装了以后，这个工作树每次提交前跑 `tools/check/scan-sensitive.py --staged`：只扫这次提交暂存的内容，不到一秒，有命中就不让提交。
它只写这个工作树自己的 git 配置（`core.hooksPath` 指到 `tools/check/hooks`），不往所有工作树共用的 `.git/hooks` 里放东西；
细节见 [`tools/check/README.md`](tools/check/README.md)。它不代替 `make verify-light` 里的整仓库扫描。

## 规矩

- 账户 ID、邮箱、密钥、真实的地址不进仓库，用占位符。`make scan` 守着这一条。
- 测试不访问 AWS：门禁的每一段都不带 AWS 凭证。对真实环境的任何操作都按生产对待，照[部署手册](docs/deployment-guide/README.md)做。
- 部署、接线和验收工具没有默认环境，每次都要明确给出环境；遇到[拒绝名单](platform/guard/README.md)里冻结的名字，工具会在发出任何调用之前拒绝。不要给它们加默认值或绕过的参数。
- 这是独立演进的版本，不跟进上游。
