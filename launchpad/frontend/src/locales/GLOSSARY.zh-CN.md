# 控制台（外壳和 Launchpad 自己的页面）简体中文用词

`zh-CN/common.json` 按这张表写。它是数据页面那份术语表
（`../coa/i18n/GLOSSARY.zh-CN.md`）的补充：两个产品都用到的词以那份为准，这里只列
Launchpad 一侧特有的、以及两边叫法不同、统一成一个的。`catalogue.test.ts` 检查其中的固定叫法和禁用词，
并用同一份禁用词去查数据页面的文案表，所以一个词不会只在一边改。

写法（称呼用“你”、全角标点、中英文之间留空格、省略号用“…”）与数据页面那份的第三节相同；
全角标点另有 `scripts/i18n_zh_punct.py` 把关。

## 两边统一的叫法

| 概念 | 叫法 | 不用 | 英文 |
|---|---|---|---|
| 一个 AWS 账户加区域 | 环境 | 工作区、工作空间、Workspace | Workspace |
| Agent 调外部工具用的凭证（菜单、页面、权限名） | 外部凭证 | 身份、出站凭证 | Outbound credentials |
| 评估用的 Agent 轨迹、数据集、数据处理 | 评估数据 | 数据中心 | Evaluation data |
| 和 Agent 对话的页面 | 对话 | 对话演练场、Chat | Chat |
| 网关页（网关列表、工具目录） | 工具与网关 | 治理模块、网关与工具 | Gateways & tools |
| Agent 一次运行的 span 树 | 链路（功能名可写“链路追踪”） | 追踪、trace、轨迹 | Trace |
| 数据页面的数据范围 | 数据域 | 命名空间 | Namespace（数据页面） |
| 直接向数据提问的页面（只用于测试和演练，正式使用走 Agent） | 演练场 | 问数试验台、游乐场；“对话”页不叫演练场 | Playground（数据页面） |

两个容易混的词各自保留：

- **命名空间**只指记忆功能里的记录分组（`memoryPage.*`、`v2.memory.*`，以及记忆接口的报错 `apiErrors.memory.*`），别处不出现。
- **轨迹**只指评估里 Agent 的工具调用序列（“Agent 轨迹”“期望工具轨迹”，英文 trajectory）；
  数据页面的“查询轨迹”不出现在这份文案里。

## 菜单和页面的名字

菜单是顶栏的四个中心：Agent 中心、数据语义中心、评估中心、配置中心（英文
Agents、Data semantics、Evaluation、Configuration）。菜单项的名字就是页面的标题，正文里提到
这一页时也用这个名字。“数据中心”不用（容易被读成机房）。

| 页面 | 叫法 | 不用 | 英文 |
|---|---|---|---|
| Agent 列表 | Agent | Agent 管理 | Agent Management |
| 注册的 Agent、工具、技能记录 | 资产目录 | 注册中心 | Registry |
| 看板、会话、链路 | 运行监控 | 可观测（“可观测性”作为一种能力仍然可以说） | Observability |
| 谁能调哪个工具 | 工具策略（菜单和页面标题；正文里的“策略”不变） | | Policy |
| 候选版本与当前版本的对比和放量 | 灰度发布（单说时“灰度”） | 金丝雀实验、金丝雀 | Canary experiments |
| 模型来源和模型 | 模型（菜单和页面标题；“模型提供方”仍指一个来源） | | Model Providers |
| 账户管理 | 用户 | 用户管理 | User Management |
| 数据页面的 MCP 说明页 | MCP 接入 | 外部接入 (MCP) | External access (MCP) |

## 与数据页面术语表对齐的

| 英文 | 中文 | 不用 |
|---|---|---|
| Agent | Agent（不译） | 智能体 |
| Account | 账户 | 账号 |
| Credential | 凭证 | 凭据 |
| Allowlist / Denylist | 允许名单 / 拒绝名单 | 白名单、允许列表、拒绝列表 |
| Tab | 选项卡 | 标签页、页签 |
| Disable / Disabled | 停用 / 已停用 | 禁用 |
| Reject / Rejected | 拒绝 / 已拒绝 | 驳回 |
| Pipeline | 管道 | 流水线、Pipeline |
| Filter | 筛选 | 过滤 |
| Chunk | 分块 | 切片、chunk |
| Ingestion | 摄取 | ingestion |
| Preset | 预置 | 预设 |
| External ID / assume a role | 外部 ID / 代入角色 | external id、扮演角色 |

“Agent”两边都不译，都不写“智能体”。

## 中文里写中文的四个词

| 英文 | 中文 | 保留英文的情形 |
|---|---|---|
| Gateway | 网关（Gateway target = 网关目标，Target = 目标） | `AgentCore Gateway`、`API Gateway` |
| Runtime | 运行时 | `AgentCore Runtime` |
| Registry | 资产目录（模型的那一个叫“模型注册表”） | `AgentCore Registry`、`Agent Registry` |
| Skill | 技能 | 文件名 `SKILL.md` |

规则：这个词是产品专有名词的一部分（前面带着 AgentCore、API 这样的产品名）或者是标识符的
一部分时保留英文，其余一律写中文。工作台“服务状态”和环境初始化阶段里的几项也按菜单的叫法写
（运行时、网关、记忆、资产目录、评估、运行监控、策略）。

## 保留英文的

产品名带前缀的专有名词（上表）、Harness、Span、Token、协议与缩写（MCP、A2A、OAuth、ARN、JWT、
SSE）、代码标识符和示例值。

## 英文界面

英文的名字见上面各表的“英文”一列。Workspace 在英文里仍叫 Workspace：后端接口、
文档和代码都叫 workspace。数据页面的英文原文就是文案键，仍叫 Namespace、Playground。
