// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Simplified Chinese message catalogue (data only), keyed by the English copy
 * (see ./appMessages). Chinese is the product's default language, and this
 * table defines the set of application messages. Keep placeholders identical
 * to the English key, and keep the wording in line with ./GLOSSARY.zh-CN.md.
 */
export const MESSAGES_ZH_CN = {
  Info: "信息",
  "Close info": "关闭信息",
  Scan: "扫描",
  Sources: "数据源",
  Ontology: "本体",
  Induction: "归纳",
  Explorer: "本体浏览",
  Metrics: "指标",
  Home: "首页",
  Serve: "服务",
  Playground: "演练场",
  "For testing and trying out questions on your data only. For real use, go through an Agent.":
    "这里只用于测试和演练数据问答，正式使用请通过 Agent。",
  "MCP Server": "MCP 服务器",
  Administration: "管理",
  Namespaces: "数据域",
  // The root of every breadcrumb trail: the console's menu group these pages sit in.
  "Data semantics": "数据语义中心",
  Identity: "成员与授权",
  "System Health": "系统健康",
  // Breadcrumb labels for the last crumb of create / connect pages.
  Create: "创建",
  Connect: "连接",
  "Namespace: {name}": "数据域：{name}",
  Loading: "正在加载",
  // Switcher text when the namespace asked for cannot be opened.
  "Not found or not accessible": "未找到或无权访问",
  "Could not be loaded": "无法加载",
  "Namespace switcher": "数据域切换器",
  Namespace: "数据域",
  "No namespaces — create one first": "暂无数据域 — 请先创建一个",
  Settings: "设置",
  Language: "语言",
  "English (en)": "英文（en）",
  "Japanese (ja)": "日文（ja）",
  "Chinese (zh)": "中文（zh）",
  "Namespace language": "数据域语言",
  "Set when the namespace was created and cannot be changed.":
    "在创建数据域时设定，无法更改。",
  "Text COA generates (descriptions, synonyms, and labels for document sources) uses this language. Source text and table and column names are kept as-is.":
    "COA 生成的文本（描述、同义词以及文档数据源的标签）使用此语言。数据源原文以及表名、列名保持原样。",
  "The language cannot be changed after the namespace is created, and it must match the language of the sources you connect. To use a different language, create a new namespace.":
    "数据域创建后无法更改语言，且该语言必须与你连接的数据源的语言一致。如需使用其他语言，请创建新的数据域。",
  "Confirm namespace language": "确认数据域语言",
  "Confirm and create": "确认并创建",
  "The language cannot be changed": "语言无法更改",
  "This namespace will be created in this language. The language cannot be changed later, and it must match the language of the sources you connect. To use a different language, you must create a new namespace.":
    "此数据域将以此语言创建。语言之后无法更改，且必须与你连接的数据源的语言一致。如需使用其他语言，必须创建新的数据域。",
  "User menu": "用户菜单",
  Profile: "个人资料",
  "Sign out": "退出登录",
  Breadcrumbs: "面包屑导航",
  "Please select or create a namespace first.": "请先选择或创建一个数据域。",
  "Get started": "快速开始",
  "Close Get started": "关闭“快速开始”",
  "AI Platform · Context Layer": "AI 平台 · 上下文层",
  "The governed context layer for enterprise AI.":
    "面向企业 AI 的受治理的上下文层。",
  "Connect to your Glue and SageMaker catalogs, induce a W3C-standard semantic model, and serve it to analysts and AI agents over MCP.":
    "连接你的 Glue 和 SageMaker 目录，归纳出符合 W3C 标准的语义模型，并通过 MCP 提供给分析师和 AI Agent。",
  "Welcome, {name}.": "欢迎，{name}。",
  "Create a namespace and connect your first source in a few guided steps.":
    "按引导完成几个步骤，即可创建数据域并连接第一个数据源。",
  "View namespaces": "查看数据域",
  "How it works": "工作原理",
  "Point Context Ontology Accelerator at your Glue and SageMaker catalogs. It inventories tables and columns, then previews AI-generated business context for your review.":
    "将 Context Ontology Accelerator 指向你的 Glue 和 SageMaker 目录。它会清点表和列，然后预览 AI 生成的业务上下文，供你审核。",
  "Draft a W3C-standard ontology over scanned catalogs. Author validation rules, define governed metrics, and publish through a versioned workflow.":
    "基于已扫描的目录起草符合 W3C 标准的本体。编写校验规则，定义受治理的指标，并通过带版本控制的工作流发布。",
  "Expose the governed surface to analysts and agents. Every request flows through policy enforcement, with every decision logged.":
    "向分析师和 Agent 开放受治理的接口。每个请求都要经过策略执行，每项决策都会记录在案。",
  Policy: "保单",
  Coverage: "保障",
  Party: "当事方",
  Claim: "理赔",
  Payment: "付款",
  Agent: "代理人",
  Endorsement: "批单",
  "Choose your domain": "选择你的业务领域",
  "Pick the business area you want to model first and what you intend to use it for. You can always expand scope later.":
    "选择你想先建模的业务领域，以及打算用它做什么。之后随时可以扩大范围。",
  "Connect a data source": "连接数据源",
  "Point Context Ontology Accelerator at a Glue catalog, database, or upload a file. It scans your schema and generates a draft set of concepts automatically.":
    "将 Context Ontology Accelerator 指向 Glue 目录或数据库，或者上传文件。它会扫描你的 Schema，并自动生成一组概念草稿。",
  "Curate induced concepts": "整理归纳出的概念",
  "Review what Context Ontology Accelerator found — accept, reject, merge, or refine proposed concepts before they go live. Work through a few at a time.":
    "审核 Context Ontology Accelerator 发现的内容 — 在提议的概念上线之前，接受、拒绝、合并或调整它们。可以每次只处理几个。",
  "Test with a question": "用一个问题测试",
  "Ask a natural-language question and see how your ontology grounds the answer. This is your proof of value — even a few concepts make a difference.":
    "用自然语言提一个问题，看看你的本体如何为回答提供依据。这就是价值的证明 — 哪怕只有几个概念，也能看到效果。",
  "Set up your governed context layer in a few steps.":
    "只需几步即可搭建受治理的上下文层。",
  "Sign in": "登录",
  "Sign in failed. Please try again.": "登录失败。请重试。",
  Standard: "标准",
  "Deep Reasoning": "深度推理",
  "The SPARQL and SQL Deep Reasoning generated and {engine} executed.":
    "由深度推理生成、{engine} 执行的 SPARQL 和 SQL。",
  "Execution mode": "执行模式",
  "New chat": "新对话",
  Rationale: "推理依据",
  "No namespace selected. Choose one from the top navigation.":
    "未选择数据域。请从顶部导航中选择一个。",
  "Previous session history may not have loaded": "之前的会话历史可能未加载",
  Connecting: "正在连接",
  "Restoring session": "正在恢复会话",
  "Loading earlier messages": "正在加载更早的消息",
  "Load earlier messages": "加载更早的消息",
  "Learn more": "了解更多",
  "Context Ontology Accelerator on GitHub":
    "GitHub 上的 Context Ontology Accelerator",
  "Ask a business question in plain language. Context Ontology Accelerator routes through three tiers — cheapest first — and falls through gracefully when a tier can't answer.":
    "用日常语言提出业务问题。Context Ontology Accelerator 会依次经过三层 — 成本最低的优先 — 并在某一层无法回答时平稳转入下一层。",
  "Three-tier resolution": "三层解析",
  "Tier 1 — metric.": "第 1 层（指标匹配）。",
  "Synonym table → pre-compiled SQL → Athena. Zero LLM calls. Deterministic; the number a CFO sees in a dashboard equals the number an agent returns over MCP.":
    "同义词表 → 预编译 SQL → Athena。不调用 LLM。结果具有确定性；CFO 在仪表板上看到的数字，与 Agent 通过 MCP 返回的数字相同。",
  "Tier 2 — ontology.": "第 2 层（结构化查询）。",
  "NL → SPARQL (LLM) → VKG → SQL → Athena. Grounded in the formal data model, not table-name guessing.":
    "NL → SPARQL（LLM）→ VKG → SQL → Athena。以正式的数据模型为依据，而不是靠猜表名。",
  "Tier 3 — knowledge.": "第 3 层（知识检索）。",
  "Parallel vector + graph retrieval → LLM synthesis. Always cites which documents informed the answer.":
    "向量检索与图谱检索并行 → LLM 合成。始终注明回答依据了哪些文档。",
  "Boundary controls (cross-cutting)": "边界管控（贯穿各层）",
  "authorize on (principal, action, resource) before any tier runs.":
    "在任何一层运行之前，对 (principal, action, resource) 鉴权。",
  "content filter on prompts and outputs.": "对提示词和输出进行内容过滤。",
  "Demos to try": "可尝试的演示",
  Status: "状态",
  Created: "创建时间",
  Updated: "更新时间",
  Active: "已启用",
  Archived: "已归档",
  Deleting: "删除中",
  Deleted: "已删除",
  "Delete failed": "删除失败",
  "All statuses": "全部状态",
  Activate: "启用",
  Archive: "归档",
  Delete: "删除",
  selected: "已选择",
  "No namespaces": "暂无数据域",
  "Create your first namespace to start building a semantic context.":
    "创建第一个数据域，开始构建语义上下文。",
  "Create namespace": "创建数据域",
  "No matches": "无匹配项",
  "No namespaces matched the filter criteria.": "没有符合筛选条件的数据域。",
  "Namespace deletion blocked": "数据域删除被阻止",
  "Loading namespaces": "正在加载数据域",
  "Namespace selection": "数据域选择",
  "{count} namespaces selected": "已选择 {count} 个数据域",
  "Select {name}": "选择 {name}",
  "Displaying namespaces {first} to {last} of {total}":
    "正在显示第 {first} 到 {last} 个数据域，共 {total} 个",
  "Namespaces partition the semantic graph into isolated scopes. Each namespace has its own data sources, ontology, and access policies.":
    "数据域把语义图谱划分为相互隔离的范围。每个数据域都有自己的数据源、本体和访问策略。",
  Refresh: "刷新",
  "Change status": "更改状态",
  "Status update failed: {message}": "状态更新失败：{message}",
  "This action is unavailable for the current status.":
    "当前状态下无法执行此操作。",
  "Filter namespaces": "筛选数据域",
  "Find namespaces": "查找数据域",
  "{count} matches": "{count} 个匹配项",
  "Filter by status": "按状态筛选",
  Preferences: "偏好设置",
  Confirm: "确认",
  Cancel: "取消",
  "Page size": "页面大小",
  "10 namespaces": "10 个数据域",
  "20 namespaces": "20 个数据域",
  "50 namespaces": "50 个数据域",
  "Wrap lines": "自动换行",
  "Wrap long text to multiple lines.": "将长文本折成多行显示。",
  "Striped rows": "条纹行",
  "Alternate row background.": "交替显示行背景色。",
  Density: "密度",
  "Use compact density for scanning.": "使用紧凑密度，便于快速浏览。",
  "Column preferences": "列偏好设置",
  "Customize column visibility and order.": "自定义列的显示与顺序。",
  "Delete namespace “{name}”?": "要删除数据域“{name}”吗？",
  "This action cannot be undone": "此操作无法撤销",
  "Deleting this namespace permanently removes all of its resources:":
    "删除此数据域会永久移除其所有资源：",
  "All data sources and their discovered metadata":
    "所有数据源及其已发现的元数据",
  "All metric definitions": "所有指标定义",
  "All ontology data (classes, properties, induced graphs)":
    "所有本体数据（类、属性、归纳生成的图）",
  "Role and permission grants scoped to this namespace":
    "范围限定于此数据域的角色与权限授权",
  "The Athena workgroup and DataZone project": "Athena 工作组和 DataZone 项目",
  "Deletion runs in the background. The namespace remains in Deleting status until it completes, and deleted data cannot be recovered.":
    "删除在后台运行。完成之前，数据域会一直处于“删除中”状态，已删除的数据无法恢复。",
  "Type “{name}” to confirm": "输入“{name}”以确认",
  "Namespace name is required.": "数据域名称为必填项。",
  "Create a new namespace to partition your semantic graph into an isolated scope.":
    "创建新的数据域，把你的语义图谱划分出一个隔离的范围。",
  Unauthorized: "未授权",
  "Error creating namespace": "创建数据域时出错",
  "Namespace details": "数据域详情",
  "Namespace name": "数据域名称",
  "Description - optional": "描述 - 可选",
  "A brief description of the namespace purpose.": "简要描述此数据域的用途。",
  "e.g., Insurance Prod": "例如：客服工单",
  "e.g., Production namespace for insurance domain data":
    "例如：保险领域数据的生产数据域",
  "Failed to load namespace: {message}": "加载数据域失败：{message}",
  "Namespace not found": "未找到数据域",
  Edit: "编辑",
  Permissions: "权限",
  Summary: "摘要",
  "Namespace ID": "数据域 ID",
  // "Open to agents" (components/AgentAccess; the namespace page, the list and the create form).
  "Agent access": "Agent 访问",
  "Open to agents": "已开放给 Agent",
  "Not open to agents": "未开放给 Agent",
  "This environment has no agent channel": "本环境没有接通 Agent 通道",
  "The agent access state could not be read": "读不到 Agent 访问的状态",
  "Opened by {who} on {when}. In effect from the next query.":
    "{who} 于 {when} 开放，下一次查询起生效。",
  "Set by an operator on {when}.": "经运维途径开放（{when}）。",
  "Set by an operator.": "经运维途径开放。",
  "{count} of {limit} namespaces are open to agents.":
    "现有 {count} 个数据域开放给 Agent，最多 {limit} 个。",
  "Open it to agents": "开放给 Agent",
  "Close to agents": "收回",
  "Only an active namespace can be opened to agents.":
    "只有状态为“已启用”的数据域可以开放给 Agent。",
  "This namespace is open to agents. Deleting it also closes it to agents.":
    "这个数据域已开放给 Agent。删除时，它对 Agent 的开放会一并收回。",
  "The namespace was not closed to agents before its deletion. Nothing can be read from a deleted namespace, and its entry is cleared the next time a namespace is opened to agents.":
    "删除之前，这个数据域对 Agent 的开放没有收回成功。已删除的数据域读不到任何数据；下次有数据域开放给 Agent 时，这一项会被自动清掉。",
  "Open this namespace to agents?": "把这个数据域开放给 Agent？",
  "Close this namespace to agents?": "收回这个数据域？",
  "People who may already view this namespace will be able to query it through an agent. Nobody gains access they do not have.":
    "已经有权查看这个数据域的人，可以经 Agent 查询它。没有人因此多出权限。",
  "What they query enters the agent's conversation.":
    "查到的数据会进入 Agent 的对话。",
  "Already open to agents: {count}. Once more than one namespace is open, an agent must say which one it queries, and a query that does not say is refused. An agent can list the namespaces it may query first.":
    "已有 {count} 个数据域开放。开放的数据域多于一个之后，Agent 必须指明查哪个数据域，没有指明的查询会被拒绝。Agent 可以先列出它能查的数据域。",
  "From the next query on, agents cannot query this namespace. A query in progress finishes, and what agents have already received is not affected.":
    "收回后，Agent 从下一次查询起查不到这个数据域；正在进行的查询会做完。已经返回给 Agent 的内容不受影响。",
  "One namespace stays open afterwards, and a query that does not say which namespace it is for is answered from that one.":
    "之后只剩一个数据域开放，没有指明数据域的查询会落到它上面。",
  "You are not allowed to open or close this namespace to agents.":
    "你无权开放或收回这个数据域。",
  "Nothing was changed. The namespace may no longer be active, the limit may have been reached, or somebody else changed the open namespaces at the same moment. Check the state and try again.":
    "没有改动。可能是数据域已不是“已启用”状态、已达到上限，或者别人同时改了开放的数据域。请核对状态后重试。",
  "The request did not succeed. The state shown on this page has been read again; try again if it is not what you asked for.":
    "请求没有成功。页面上的状态已重新读取；如果不是你要的结果，请重试。",
  "Open to agents on creation": "开放给 Agent",
  "People who may view this namespace can query it through an agent once it has data. Clear the box to keep it closed. Either way it can be changed later on the namespace's page.":
    "建完之后，有权查看这个数据域的人就能经 Agent 查询它。不想开放就去掉这个勾；之后在数据域页面上随时可以开放或收回。",
  "Opened once created": "建完即开放",
  "The namespace was created, but it is not open to agents":
    "数据域已创建，但还没有开放给 Agent",
  "Opening it to agents did not succeed. Open it on the namespace's page.":
    "开放给 Agent 没有成功。请到数据域页面上开放。",
  "Go to the namespace": "前往数据域",
  Name: "名称",
  Owner: "所有者",
  "VKG health": "VKG 健康状态",
  Unavailable: "不可用",
  Provisioning: "创建中",
  "The VKG translation service is running and able to translate queries.":
    "VKG 转换服务正在运行，可以转换查询。",
  "A VKG task is running but its health check is failing, so it cannot translate queries (for example, the published mapping could not be loaded). Queries will fail — check the container's health status.":
    "有 VKG 任务正在运行，但其健康检查未通过，因此无法转换查询（例如，无法加载已发布的映射）。查询将会失败 — 请检查容器的健康状态。",
  "The VKG service exists but is not serving — queries will fail.":
    "VKG 服务已存在，但未在提供服务 — 查询将会失败。",
  "The VKG service is starting up (deployment in progress) and is expected to become healthy shortly.":
    "VKG 服务正在启动（部署进行中），预计很快会变为正常。",
  "No VKG service is deployed yet for this namespace, or its state could not be determined.":
    "此数据域尚未部署 VKG 服务，或无法确定其状态。",
  Description: "描述",
  Ontologies: "本体",
  "Source name": "数据源名称",
  Type: "类型",
  Database: "数据库",
  Tables: "表",
  "Loading sources…": "正在加载数据源…",
  "Failed to load sources: {message}": "加载数据源失败：{message}",
  "No sources in this namespace.": "此数据域中没有数据源。",
  "Failed to load ontologies": "加载本体失败",
  Classes: "类",
  Properties: "属性",
  "Loading ontologies…": "正在加载本体…",
  "Failed to load ontologies: {message}": "加载本体失败：{message}",
  "Your role doesn't include access to this namespace's data sources.":
    "你的角色无权访问此数据域的数据源。",
  "Your role doesn't include access to this namespace's ontology.":
    "你的角色无权访问此数据域的本体。",
  "You can still query this namespace in the Playground.":
    "你仍然可以在演练场中查询此数据域。",
  "You can still query this namespace in the {playground}.":
    "你仍然可以在{playground}中查询此数据域。",
  "Your role doesn't include access to this metric's source schema.":
    "你的角色无权访问此指标的数据源 Schema。",
  "Your role doesn't include access to source schemas, so metrics can't be exported.":
    "你的角色无权访问数据源 Schema，因此无法导出指标。",
  "This metric's expression is not shown to you, because your access to this data domain carries a table or column restriction, so it can't be edited here.":
    "你在这个数据域的访问带表或列的限制，这个指标的表达式不向你显示，所以不能在这里编辑。",
  "Your access to this data domain carries a table or column restriction, so this metric's expression is not shown to you.":
    "你在这个数据域的访问带表或列的限制，所以不向你显示这个指标的表达式。",
  "This metric's definition is hidden for your role, so it can't be edited.":
    "此指标的定义对你的角色不可见，因此无法编辑。",
  "No ontologies in this namespace yet.": "此数据域中还没有本体。",
  Metric: "指标",
  "Data source": "数据源",
  Table: "表",
  "Loading metrics…": "正在加载指标…",
  "Failed to load metrics: {message}": "加载指标失败：{message}",
  "No metrics in this namespace yet.": "此数据域中还没有指标。",
  "Failed to update namespace": "更新数据域失败",
  "Edit namespace": "编辑数据域",
  Save: "保存",
  "Display name": "显示名称",
  "Back to namespace": "返回数据域",
  "{name} — Permissions": "{name} — 权限",
  Scope: "范围",
  "Built-in": "内置",
  Yes: "是",
  No: "否",
  None: "无",
  All: "全部",
  "Failed to load members: {message}": "加载成员失败：{message}",
  "No members in this namespace.": "此数据域中没有成员。",
  "No members match the filter.": "没有符合筛选条件的成员。",
  "Failed to revoke {failed} of {total}: {principals}":
    "{total} 项中有 {failed} 项撤销失败：{principals}",
  "Members ({count})": "成员（{count}）",
  "Loading members…": "正在加载成员…",
  "Namespace members": "数据域成员",
  "Member selection": "成员选择",
  "{count} members selected": "已选择 {count} 个成员",
  "Select grant for {principal}": "选择 {principal} 的授权",
  Revoke: "撤销",
  "Grant access": "授予访问权限",
  "Users with access to this namespace": "有权访问此数据域的用户",
  "Filter members": "筛选成员",
  "Find members": "查找成员",
  "Roles ({count})": "角色（{count}）",
  "Loading roles…": "正在加载角色…",
  "Namespace roles": "数据域角色",
  "Failed to load roles: {message}": "加载角色失败：{message}",
  "No roles defined for this namespace.": "此数据域未定义角色。",
  // The built-in roles (utils/role-text.ts): the API stores their names and
  // descriptions in English only.
  "Platform Admin": "平台管理员",
  "Platform Viewer": "平台只读成员",
  "Namespace Creator": "数据域创建者",
  "Namespace Owner": "数据域所有者",
  "Namespace Maintainer": "数据域维护者",
  "Data Steward": "数据管理员",
  "Data Analyst": "数据分析师",
  "Ontology Analyst": "本体分析师",
  "MCP Service Reader": "MCP 服务只读身份",
  "Full access to all resources across all namespaces":
    "对所有数据域的全部资源拥有完全访问权限",
  "Read-only access across all namespaces": "对所有数据域只读",
  "Create namespaces and own the ones created, up to the limit the grant states. No access to namespaces owned by others, and no platform administration":
    "可以创建数据域，并成为自己所建数据域的所有者，数量不超过授权时定的上限。看不到也改不了别人的数据域，不能做平台管理",
  "Full control within a namespace": "对一个数据域拥有完全控制权",
  "Manage data sources, ontologies, metrics, and documents within a namespace":
    "管理一个数据域内的数据源、本体、指标和文档",
  "Query and read access within a namespace": "在一个数据域内查询和读取",
  "Query and read access within a namespace, with the ontology in view: classes and properties, generated SPARQL, graph entities and relationships. Read-only; source tables and generated SQL stay withheld":
    "在一个数据域内查询和读取，并能看到本体：类和属性、生成的 SPARQL、图里的实体和关系。只读；数据源的表和生成的 SQL 仍不显示",
  "Read-only use of the six MCP tools by a service identity. Granting it shares the namespace with everyone who can use the gateway that calls the service runtime, outside per-user restrictions":
    "供服务身份只读使用六个 MCP 工具。授予它等于把这个数据域共享给所有能用那个网关的人，不受按人的限制",
  "Confirm revoke": "确认撤销",
  "Are you sure you want to revoke access for {count} principal?":
    "确定要撤销 {count} 个主体的访问权限吗？",
  "Are you sure you want to revoke access for {count} principals?":
    "确定要撤销 {count} 个主体的访问权限吗？",
  "an unnamed principal": "未命名的主体",
  "Reading the console's accounts. Try again in a moment.":
    "正在读取控制台的账户，请稍后再试。",
  Principal: "主体",
  "Granted by": "授权人",
  "Granted at": "授权时间",
  "Allowed tables": "允许的表",
  "Allowed metrics": "允许的指标",
  "Denied columns": "拒绝的列",
  User: "用户",
  Group: "用户组",
  Grant: "授权",
  Email: "电子邮件",
  "Group name": "用户组名称",
  "Principal ID is required": "主体 ID 为必填项",
  "Please enter a valid email address": "请输入有效的电子邮件地址",
  "Group name may only contain letters, numbers, hyphens, underscores, and dots":
    "用户组名称只能包含字母、数字、连字符、下划线和点",
  "Failed to create grant": "创建授权失败",
  "Failed to load roles": "加载角色失败",
  "Select a role": "选择角色",
  "No roles available": "没有可用的角色",
  "Table allowlist": "表允许名单",
  "Optional. Tables the principal may query. Add one per chip; blank means no table restriction.":
    "可选。主体可以查询的表。每个条目填一张表；留空表示不限制表。",
  "Column denylist": "列拒绝名单",
  "Optional. Per table, the columns the principal may not read. Any entry makes the principal a restricted reader: only tables that were scanned and approved, and a view only when it has an entry of its own here. To open a view without denying a column, add it from the list of views below and leave its columns empty.":
    "可选。按表指定主体不可读取的列。只要这里有一项，主体就是带限制的读者：只能读扫描并批准过的表，视图要在这里有自己的一项才读得了。要放行一个视图而不拒绝它的任何列，从下面的视图列表里添加它，列留空。",
  "No column is denied. This entry opens a view only when its name is the view's registered name, written schema.view.":
    "不拒绝任何列。只有名字是视图登记的名字、写成 schema.视图名，这一项才放行这个视图。",
  "no column denied": "不拒绝任何列",
  "Views registered in this data domain": "这个数据域里登记的视图",
  "The principal cannot read any of these views until the column denylist has an entry for it. The scan does not record which tables a view reads, so treat every view as one that may return the columns you deny under other names. Before you open a view, check its definition in the database and deny, by the view's own column names, the columns that carry restricted data.":
    "下面每个视图，列拒绝名单里有它自己的一项之前，主体都读不了。扫描不记录视图读了哪些表，所以每个视图都要当作可能把你拒绝的列换个名字带出来。放行之前先到数据库里看它的定义，再按视图自己的列名，把带着受限数据的列拒绝掉。",
  "No view is registered in this data domain.": "这个数据域里没有登记视图。",
  "Some tables could not be read, so views may be missing from this list. A view that is not listed stays closed all the same.":
    "有些表没有读出来，这个列表可能缺视图。没列出来的视图同样是关闭的。",
  "The registered views could not be listed. Every registered view stays closed to this principal unless you add an entry for it by name.":
    "登记的视图列不出来。每个登记的视图对这个主体都是关闭的，除非你按名字给它添加一项。",
  "Loading the registered views": "正在加载登记的视图",
  "Closed to this principal": "对这个主体关闭",
  "Open, no column denied": "已放行，不拒绝任何列",
  "Open, denied columns: {count}": "已放行，拒绝 {count} 列",
  "Add entry": "添加一项",
  "Add an entry for {view}": "给 {view} 添加一项",
  "Optional. Metrics the principal may read. Add one per chip.":
    "可选。主体可以读取的指标。每个条目填一个指标。",
  Glue: "Glue",
  JDBC: "JDBC",
  S3: "S3",
  Upload: "上传",
  "10 sources": "10 个数据源",
  "20 sources": "20 个数据源",
  "50 sources": "50 个数据源",
  "Source properties": "数据源属性",
  "Last updated": "最近更新",
  Approved: "已批准",
  Completed: "已完成",
  "Pending review": "待审核",
  "Re-scan review": "重新扫描审核",
  Registered: "已登记",
  Scanning: "扫描中",
  Enriching: "补全中",
  "Approving…": "正在批准…",
  "Rejecting…": "正在拒绝…",
  "Approval failed": "批准失败",
  "Rejection failed": "拒绝失败",
  "Scan failed": "扫描失败",
  Rejected: "已拒绝",
  "No sources": "暂无数据源",
  "Connect a database or document source to get started.":
    "连接数据库或文档数据源，即可开始使用。",
  "Connect source": "连接数据源",
  "Failed to load sources": "加载数据源失败",
  "Loading sources": "正在加载数据源",
  "All sources registered in this namespace.": "此数据域中已登记的所有数据源。",
  "Find sources": "查找数据源",
  "Select visible columns": "选择要显示的列",
  "Wrap long text in table cells": "表格单元格中的长文本自动换行",
  "Alternate row background colors": "隔行交替显示背景色",
  "Source selection": "数据源选择",
  "Metric “{name}” deleted.": "指标“{name}”已删除。",
  "Failed to load metric: {message}": "加载指标失败：{message}",
  "Metric not found.": "未找到指标。",
  Unit: "单位",
  "Return type": "返回类型",
  "Defined by": "定义者",
  "Effective from": "生效日期",
  "Default time grain": "默认时间粒度",
  Source: "数据源",
  "Source table": "源表",
  "Time grain": "时间粒度",
  Expressions: "表达式",
  Dialect: "方言",
  "SQL Expression": "SQL 表达式",
  "AI Context": "AI 上下文",
  Synonyms: "同义词",
  Instructions: "指令",
  Examples: "示例",
  "Ontology Links": "本体关联",
  "No ontology classes linked. Edit this metric to associate it with classes from your ontology.":
    "尚未关联本体类。编辑此指标，将它与本体中的类关联起来。",
  "Delete metric": "删除指标",
  "Permanently delete metric {name}?": "要永久删除指标 {name} 吗？",
  "This action cannot be undone. The metric will be removed from the ontology graph and will no longer be discoverable.":
    "此操作无法撤销。该指标将从本体图中移除，之后无法再被发现。",
  Day: "日",
  Week: "周",
  Month: "月",
  Quarter: "季度",
  Year: "年",
  "Failed to search ontology classes": "搜索本体类失败",
  "Name is required": "名称为必填项",
  "Description is required": "描述为必填项",
  "Data source is required": "数据源为必填项",
  "Source table is required": "源表为必填项",
  "At least one dialect expression is required": "至少需要一个方言表达式",
  "Edit {name}": "编辑 {name}",
  "Create metric": "创建指标",
  "Save changes": "保存更改",
  "Basic information": "基本信息",
  monthly_revenue: "monthly_revenue",
  "Display label (optional)": "显示标签（可选）",
  "Shown in the console instead of the name. Questions are not matched against it; use synonyms for that.":
    "在控制台中代替名称显示。问题不会与它匹配；如需匹配，请使用同义词。",
  "{count}/{max} characters, counted after Unicode NFC normalization":
    "{count}/{max} 个字符，按 Unicode NFC 规范化后计数",
  "Display label must be {max} characters or fewer":
    "显示标签不能超过 {max} 个字符",
  "Monthly revenue": "月度收入",
  "Display label": "显示标签",
  "Display label values": "显示标签值",
  "Total revenue from all orders in a calendar month":
    "一个自然月内所有订单的总收入",
  "Select a data source": "选择数据源",
  "No sources available": "没有可用的数据源",
  "Select a table": "选择表",
  "Loading tables": "正在加载表",
  "No approved tables in this source": "此数据源下还没有已批准的表",
  "Select a data source first": "请先选择数据源",
  "Default time grain (optional)": "默认时间粒度（可选）",
  "Default time granularity for aggregation (e.g., DAY, MONTH). Used when no grain is specified in a query.":
    "聚合使用的默认时间粒度（例如 DAY、MONTH）。查询中未指定粒度时使用。",
  "Unit (optional)": "单位（可选）",
  "Unit of measurement for the metric result (e.g., USD, claims, percentage).":
    "指标结果的计量单位（例如 USD、理赔件数、百分比）。",
  currency: "货币",
  "Return type (optional)": "返回类型（可选）",
  "Data type returned by the expression (e.g., INTEGER, DECIMAL, FLOAT).":
    "表达式返回的数据类型（例如 INTEGER、DECIMAL、FLOAT）。",
  "xsd:decimal": "xsd:decimal",
  "SQL expression to compute this metric. Whatever dialect is selected, the expression is checked and run as Trino SQL (quote a name with double quotes); the product then writes it in the dialect of the data source. A metric on a SQL Server data source is written in Trino syntax as well.":
    "计算这个指标的 SQL 表达式。不论下拉里选哪种方言，表达式都按 Trino 的语法检查和执行（标识符的引号用双引号），再由产品转成数据源的方言。SQL Server 的数据源也按 Trino 语法写。",
  "Add dialect": "添加方言",
  Remove: "移除",
  "SUM(orders.total_amount)": "SUM(orders.total_amount)",
  "AI Context (optional)": "AI 上下文（可选）",
  "Alternative names users might use when asking about this metric.":
    "用户询问此指标时可能使用的其他名称。",
  "Add synonym and press Enter": "输入同义词后按 Enter 键",
  Add: "添加",
  "Guidance for the AI on when and how to use this metric.":
    "向 AI 说明何时以及如何使用此指标。",
  "Use with order_date as time dimension.":
    "使用时以 order_date 作为时间维度。",
  "Example natural language questions this metric answers.":
    "此指标可以回答的自然语言问题示例。",
  "Add example": "添加示例",
  Question: "问题",
  "What was the total revenue last month?": "上个月的总收入是多少？",
  "Ontology Links (optional)": "本体关联（可选）",
  "Ontology classes": "本体类",
  "Search for classes from your ontology to link to this metric.":
    "从本体中搜索要关联到此指标的类。",
  "Type to search classes…": "输入以搜索类…",
  "No classes found": "未找到类",
  "Searching…": "正在搜索…",
  "Use: “{value}”": "使用：“{value}”",
  'Use: "{value}"': "使用：“{value}”",
  "20 metrics": "20 个指标",
  "50 metrics": "50 个指标",
  "100 metrics": "100 个指标",
  Dialects: "方言",
  "Name values": "名称值",
  "Data source values": "数据源值",
  "Source table values": "源表值",
  "Defined by values": "定义者值",
  "No metrics": "暂无指标",
  "No metrics have been defined yet. Import an OSI file to get started.":
    "尚未定义任何指标。导入 OSI 文件即可开始使用。",
  "Import OSI": "导入 OSI",
  "No metrics matched the filter criteria.": "没有符合筛选条件的指标。",
  "Failed to load all metrics for the filtered operation: {message}":
    "未能加载筛选范围内的操作所需的全部指标：{message}",
  "Unknown error": "未知错误",
  "Import started. Processing in the background…": "导入已开始。正在后台处理…",
  "{count} created": "创建 {count} 个",
  "{count} updated": "更新 {count} 个",
  "{count} datasets resolved": "解析 {count} 个数据集",
  "Import successful: {result}.{warnings}": "导入成功：{result}。{warnings}",
  " Warnings: {warnings}": "警告：{warnings}",
  "Import failed: {message}": "导入失败：{message}",
  "Failed to read file: {message}": "读取文件失败：{message}",
  "Download failed: {message}": "下载失败：{message}",
  "Deleted {count} metrics.{notFound}": "已删除 {count} 个指标。{notFound}",
  " {count} not found.": "{count} 个未找到。",
  "Bulk delete failed: {message}": "批量删除失败：{message}",
  "No metrics selected to export.": "未选择要导出的指标。",
  "No metrics match the current filter to export.":
    "没有符合当前筛选条件的指标可导出。",
  "Cancelled filtered {operation}: the metric list failed to load completely ({message}).":
    "已取消筛选范围内的 {operation} 操作：指标列表未能完整加载（{message}）。",
  "Import in progress": "导入进行中",
  "Processing metrics: {processed}/{total} ({created} created, {updated} updated). This page will update automatically.":
    "正在处理指标：{processed}/{total}（创建 {created} 个，更新 {updated} 个）。此页面会自动更新。",
  "Import complete: {created} created, {updated} updated.":
    "导入完成：创建 {created} 个，更新 {updated} 个。",
  "Import failed after processing {processed}/{total} metrics.":
    "处理 {processed}/{total} 个指标后导入失败。",
  " Errors: {errors}": "错误：{errors}",
  "Loading metrics": "正在加载指标",
  "Governed business metrics with pre-compiled SQL expressions.":
    "带有预编译 SQL 表达式的受治理业务指标。",
  "Delete {count} selected": "删除所选的 {count} 个",
  "Export OSI": "导出 OSI",
  "Filter metrics": "筛选指标",
  "Find metrics": "查找指标",
  "Delete metrics": "删除指标",
  "Delete {count} selected metrics": "删除所选的 {count} 个指标",
  "Delete all {count} metrics matching: {filter}":
    "删除符合以下条件的全部 {count} 个指标：{filter}",
  "Permanently delete {count} selected metrics? This action cannot be undone.":
    "要永久删除所选的 {count} 个指标吗？此操作无法撤销。",
  "This action cannot be undone.": "此操作无法撤销。",
  "Export OSI metrics": "导出 OSI 指标",
  Export: "导出",
  "Export all {count} metrics in this namespace":
    "导出此数据域中的全部 {count} 个指标",
  "Export {count} selected metrics": "导出所选的 {count} 个指标",
  "Export all {count} metrics matching: {filter}":
    "导出符合以下条件的全部 {count} 个指标：{filter}",
  "Export filtered metrics (no filter applied)":
    "导出筛选出的指标（未应用筛选条件）",
  "Export failed": "导出失败",
  "Import OSI metrics": "导入 OSI 指标",
  Import: "导入",
  "OSI YAML file": "OSI YAML 文件",
  "Select an OSI v1.0 YAML file containing metric definitions.":
    "选择包含指标定义的 OSI v1.0 YAML 文件。",
  "Accepted format: .yaml, .yml (OSI v1.0)":
    "支持的格式：.yaml、.yml（OSI v1.0）",
  "Import failed": "导入失败",
  "External ID (add to the role's trust policy)":
    "外部 ID（添加到角色的信任策略中）",
  "Context Ontology Accelerator presents this value when assuming the role above. Add it as an sts:ExternalId condition on that role's trust policy — without the condition the role is assumable on behalf of any namespace in this deployment.":
    "Context Ontology Accelerator 在代入上述角色时会提供此值。请将它作为 sts:ExternalId 条件添加到该角色的信任策略中 — 如果没有此条件，就可以代表此部署中的任何数据域代入该角色。",
  "Copy External ID": "复制外部 ID",
  Copy: "复制",
  "External ID copied": "已复制外部 ID",
  "Failed to copy External ID": "复制外部 ID 失败",
  "Loading…": "正在加载…",
  "Glue database": "Glue 数据库",
  "JDBC database": "JDBC 数据库",
  Documents: "文档",
  "Role ARN must match pattern: arn:aws-cn:iam::ACCOUNT:role/{prefix}-datasource-access-*":
    "角色 ARN 必须符合以下格式：arn:aws-cn:iam::ACCOUNT:role/{prefix}-datasource-access-*",
  "Name is required.": "名称为必填项。",
  "Catalog ID is required.": "目录 ID 为必填项。",
  "Database name is required.": "数据库名称为必填项。",
  "Select a database engine.": "请选择数据库引擎。",
  "Host is required.": "主机为必填项。",
  "Port is required.": "端口为必填项。",
  "Secrets Manager ARN is required.": "Secrets Manager ARN 为必填项。",
  "Select at least one file.": "请至少选择一个文件。",
  "Maximum {count} files.": "最多 {count} 个文件。",
  "Unsupported: {files}": "不支持：{files}",
  "Bucket ARN is required.": "存储桶 ARN 为必填项。",
  "Must be a valid S3 bucket ARN.": "必须是有效的 S3 存储桶 ARN。",
  "S3 prefix must not be blank.": "S3 前缀不能为空。",
  "S3 prefix must not start with a slash.": "S3 前缀不能以斜杠开头。",
  'S3 prefix must not contain "..".': "S3 前缀不能包含“..”。",
  'S3 prefix must not start with "s3://".': "S3 前缀不能以“s3://”开头。",
  "S3 prefix contains invalid characters.": "S3 前缀包含无效字符。",
  "Fix the errors above.": "请修正上面的错误。",
  "Upload failed. Please try again.": "上传失败。请重试。",
  "Choose source type": "选择数据源类型",
  "Select the type of source you want to connect.": "选择要连接的数据源类型。",
  "Source type": "数据源类型",
  "Connect to an existing AWS Glue Data Catalog database: tables on S3, Iceberg tables and views, queried through Amazon Athena.":
    "连接到现有的 AWS Glue Data Catalog 数据库：S3 上的表、Iceberg 表和视图，查询经 Amazon Athena 运行。",
  "Connect directly to a relational database. Schema is discovered from information_schema. Supported engines: {engines}.":
    "直接连接到关系数据库。Schema 从 information_schema 中发现。支持的引擎：{engines}。",
  "Ingest unstructured documents from an S3 bucket or by uploading files directly.":
    "从 S3 存储桶摄取非结构化文档，或直接上传文件。",
  "Configure connection": "配置连接",
  "Select the Glue Data Catalog database to connect.":
    "选择要连接的 Glue Data Catalog 数据库。",
  "Source details": "数据源详情",
  "A unique name for this source within the namespace.":
    "此数据源在数据域内的唯一名称。",
  "My Glue Database": "My Glue Database",
  "Catalog ID (AWS account)": "目录 ID（AWS 账户）",
  "The 12-digit ID of the AWS account that holds the Glue Data Catalog. For a database in this deployment's own account, that account's ID.":
    "Glue Data Catalog 所在 AWS 账户的 12 位 ID。数据库就在这套环境所在的账户里时，填这个账户的 ID。",
  Region: "区域",
  "Database name": "数据库名称",
  "Choose a Glue Data Catalog database to connect. All tables within the database will be scanned. Tag the database <prefix>:namespace with this data domain's ID ({id}) as the value, where <prefix> is the resource prefix of this deployment; a database without the tag is refused, and the refusal gives the command to run.":
    "选择要连接的 Glue Data Catalog 数据库。该数据库中的所有表都会被扫描。给这个数据库加标签 <前缀>:namespace，值是这个数据域的 ID（{id}），<前缀> 是这套环境的资源前缀；没有这个标签会被拒绝，拒绝的提示里写着要运行的命令。",
  "Advanced configuration": "高级配置",
  "Table filter": "表筛选",
  "Optional. Passed to Glue as its own table-name expression, which reads neither as a regular expression nor as a glob: orders* matches orders and orders_iceberg, while orders.* matches orders_iceberg and not orders. Write * for any characters.":
    "可选。原样交给 Glue 当作它自己的表名表达式，读法既不是正则也不是通配：orders* 匹配 orders 和 orders_iceberg，orders.* 只匹配 orders_iceberg、不匹配 orders。要表示任意字符，写 *。",
  "Table exclude filter": "表排除筛选",
  "{label} (not verified)": "{label}（未验证）",
  "This engine has not been verified against a real instance.":
    "这一种没有在真实的实例上验证过。",
  "This setting has not been verified in a real environment.":
    "这一项没有在真实的环境上验证过。",
  "Athena DataCatalog name": "Athena DataCatalog 名称",
  "Optional. Required for JDBC-backed Glue databases to enable federated queries.":
    "可选。对于以 JDBC 为后端的 Glue 数据库，启用联合查询时必填。",
  "Cross-account role ARN": "跨账户角色 ARN",
  "Provide connection details for your JDBC database.":
    "提供 JDBC 数据库的连接详情。",
  "My JDBC Database": "My JDBC Database",
  "Connection settings": "连接设置",
  "Database engine": "数据库引擎",
  "Select an engine": "选择引擎",
  Host: "主机",
  "An address inside the data service's VPC network range; the database's security group must allow that range in on the port below. See “How to prepare a JDBC data source” in the FAQ of the deployment guide.":
    "要填落在数据服务 VPC 网段里的地址；库的安全组要放行这个网段到下面这个端口的入站。见部署手册常见问题里的“怎么准备一个 JDBC 数据源”。",
  Port: "端口",
  "Credential secret ARN": "凭证密钥 ARN",
  "AWS Secrets Manager secret whose value is JSON with the keys username and password. Tag the secret <prefix>:namespace with this data domain's ID ({id}) as the value, where <prefix> is the resource prefix of this deployment; a secret without the tag is refused, and the refusal names the exact key. Use a login that can only read.":
    "AWS Secrets Manager 密钥，值是带 username 和 password 两个键的 JSON。给这个密钥加标签 <前缀>:namespace，值是这个数据域的 ID（{id}），<前缀> 是这套环境的资源前缀；没有这个标签会被拒绝，拒绝的提示里写着确切的键。请用只读的登录。",
  "Schema filter": "Schema 筛选",
  "Schema exclude filter": "Schema 排除筛选",
  "Optional glob(s) (* ? [seq]) to include specific schemas. Separate multiple with | or ,. Left empty, every schema is scanned. Once two or more schemas are scanned, a table name written without its schema reads the one approved table of that name, for everyone. If tables of the same name are approved in two or more schemas, that name is refused for everyone until it is written as schema.table.":
    "可选的 glob 模式（* ? [seq]），用于包含特定的 Schema。多个模式之间用 | 或 , 分隔。留空会扫描全部 Schema。扫描了两个以上 Schema 之后，不带 Schema 的表名读的是批准过的那一张，对所有人都一样。同名的表在两个以上 Schema 里都批准了，这个名字对所有人都被拒绝，要写成 schema.表。",
  "Optional glob(s) (* ? [seq]) to exclude specific schemas, in addition to the engine's system schemas (always excluded). Separate multiple with | or ,.":
    "可选的 glob 模式（* ? [seq]），用于在引擎的系统 Schema（始终排除）之外再排除特定的 Schema。多个模式之间用 | 或 , 分隔。",
  "Optional glob(s) (* ? [seq]) to include specific tables. Separate multiple with | or ,.":
    "可选的 glob 模式（* ? [seq]），用于包含特定的表。多个模式之间用 | 或 , 分隔。",
  "Optional glob(s) (* ? [seq]) to exclude specific tables. Separate multiple with | or ,.":
    "可选的 glob 模式（* ? [seq]），用于排除特定的表。多个模式之间用 | 或 , 分隔。",
  "Optional glob(s) (* ? [seq]) to exclude specific tables. Applied after the include filter. Separate multiple with | or ,.":
    "可选的 glob 模式（* ? [seq]），用于排除特定的表。在包含筛选之后应用。多个模式之间用 | 或 , 分隔。",
  "Entity classes and topics (optional)": "实体类和主题（可选）",
  "Entity classes": "实体类",
  "What the extractor calls each thing it finds — a brand, a policy, a material. Each entity is recorded with its class, and those classes become classes in the ontology.":
    "提取器对它找到的每个事物的称呼 — 例如品牌、保单、材料。每个实体都会连同它的类一起记录，这些类会成为本体中的类。",
  "Enter one at a time, or paste several separated by commas. {max} characters each; 15–25 classes works best.":
    "逐个输入，或粘贴多个并用逗号分隔。每个不超过 {max} 个字符；15–25 个类效果最佳。",
  "{count} of {max} classes": "{count}/{max} 个类",
  "Infer from my documents": "从我的文档中推断",
  "Recommended. Classes are derived from a sample of your documents at ingest.":
    "推荐。摄取时从你的文档样本中得出类。",
  "Define my own": "自行定义",
  "Your classes are preferred, and a new one is created when nothing on your list fits. No extra classes are derived from your documents.":
    "优先使用你定义的类；列表中没有合适的类时，会新建一个类。不会从你的文档中另外得出类。",
  "e.g. Loss Ratio, Claim Handler": "例如：赔付率、理赔员",
  "Entity class labels": "实体类标签",
  Topics: "主题",
  "What a passage is about, rather than what a thing is. Topics group related passages together and drive topic-based retrieval.":
    "一段文字讲的是什么，而不是某个事物是什么。主题把相关的段落归在一起，并用于基于主题的检索。",
  "Enter one at a time, or paste several separated by commas. Phrases are fine, and your capitalisation is kept. {max} characters each.":
    "逐个输入，或粘贴多个并用逗号分隔。可以使用短语，大小写会原样保留。每个不超过 {max} 个字符。",
  "{count} of {max} topics": "{count}/{max} 个主题",
  Automatic: "自动",
  "Recommended. Topics are extracted from your documents.":
    "推荐。主题从你的文档中提取。",
  "Topics are still extracted from your documents; your names are used where one matches. Expect topics beyond your list.":
    "主题仍会从你的文档中提取；与你提供的名称匹配时，使用你的名称。结果中会出现列表之外的主题。",
  "e.g. Black Tie Gala, Quiet Luxury": "例如：黑领结晚宴、静奢风",
  "Preferred topic names": "首选主题名称",
  "Enter a label.": "请输入标签。",
  "Labels must be {max} characters or fewer.": "标签不能超过 {max} 个字符。",
  "You can add at most {max} labels.": "最多可添加 {max} 个标签。",
  '"{label}" duplicates a label you have already added.':
    "“{label}”与你已添加的标签重复。",
  "Enter a topic name.": "请输入主题名称。",
  "Topic names must be {max} characters or fewer.":
    "主题名称不能超过 {max} 个字符。",
  "You can add at most {max} topics.": "最多可添加 {max} 个主题。",
  '"{topic}" duplicates a topic you have already added.':
    "“{topic}”与你已添加的主题重复。",
  "{count} classes. Long lists measurably reduce how closely the extractor follows them.":
    "{count} 个类。列表过长会明显降低提取器对列表的遵循程度。",
  "“{typed}” as “{stored}”": "“{typed}”记为“{stored}”",
  "Extraction will record {items}.": "提取时将按如下方式记录：{items}。",
  ", and {count} more": "，以及另外 {count} 项",
  "Extraction will record {items}{more}.":
    "提取时将按如下方式记录：{items}{more}。",
  Role: "角色",
  "Configure source": "配置数据源",
  "Upload files or connect an S3 bucket.": "上传文件或连接 S3 存储桶。",
  "Upload files": "上传文件",
  Files: "文件",
  "PDF, DOCX, TXT, or Markdown. Maximum 100 files.":
    "PDF、DOCX、TXT 或 Markdown。最多 100 个文件。",
  "Uploading files": "正在上传文件",
  "Uploading {count} file(s)…": "正在上传 {count} 个文件…",
  "Triggering ingestion…": "正在触发摄取…",
  "S3 bucket": "S3 存储桶",
  "Source bucket ARN": "源存储桶 ARN",
  "Tag the bucket <prefix>:namespace with this data domain's ID ({id}) as the value, where <prefix> is the resource prefix of this deployment; a bucket without the tag is refused, and the refusal names the exact key and value.":
    "给这个存储桶加标签 <前缀>:namespace，值是这个数据域的 ID（{id}），<前缀> 是这套环境的资源前缀；没有这个标签会被拒绝，拒绝的提示里写着确切的键和值。",
  "S3 prefixes": "S3 前缀",
  "Leave blank to ingest the entire bucket.": "留空则摄取整个存储桶。",
  "S3 prefix {number}": "S3 前缀 {number}",
  "Remove prefix": "移除前缀",
  "Add prefix": "添加前缀",
  "Cross-account access (optional)": "跨账户访问（可选）",
  "Role ARN": "角色 ARN",
  "Advanced options": "高级选项",
  "Chunk size": "分块大小",
  "How much text goes into each unit that is extracted and embedded. A larger chunk keeps a full table row and its header together; raise it for CJK or dense, tabular documents.":
    "每个用于提取和生成嵌入的单元中包含多少文本。分块越大，越能把表格的一整行和表头保留在一起；对于 CJK（中日韩）文本或内容密集的表格类文档，请调大此值。",
  "Default (256 tokens)": "默认（256 个 token）",
  "Suits prose.": "适合以文字叙述为主的文档。",
  "Large, for tabular or CJK text (1024 tokens)":
    "大，适合表格或 CJK 文本（1024 个 token）",
  "Keeps a full table row and its header in one chunk.":
    "把表格的一整行和表头保留在同一个分块中。",
  Custom: "自定义",
  "Set the chunk size and overlap in tokens.":
    "以 token 数设置分块大小和分块重叠。",
  "Chunk size (tokens)": "分块大小（token）",
  "A whole number from 1 to {max}.": "1 到 {max} 之间的整数。",
  "Chunk overlap (tokens)": "分块重叠（token）",
  "Default (25 tokens)": "默认（25 个 token）",
  "Optional. Leave empty to use {overlap}. Must be smaller than the chunk size.":
    "可选。留空则使用 {overlap}。必须小于分块大小。",
  "Enter a whole number from 1 to {max}.": "请输入 1 到 {max} 之间的整数。",
  "Enter a whole number from 1 to {max}, or leave it empty.":
    "请输入 1 到 {max} 之间的整数，或留空。",
  "Must be larger than the overlap ({overlap} tokens).":
    "必须大于分块重叠（{overlap} 个 token）。",
  "Tracks document versions in Neptune.": "在 Neptune 中记录文档的各个版本。",
  "Enable versioning": "启用版本控制",
  "Deletes previous versions after re-ingestion.": "重新摄取后删除以前的版本。",
  "Delete previous versions on re-ingestion": "重新摄取时删除以前的版本",
  "Configure enrichment": "配置补全",
  "Choose AI enrichment features.": "选择 AI 补全功能。",
  "Metadata enrichment": "元数据补全",
  "When disabled, only technical metadata is captured during the scan. AI-generated descriptions, synonyms, glossary terms, and tags are skipped.":
    "停用后，扫描期间只采集技术元数据，并跳过 AI 生成的描述、同义词、术语和标记。",
  "Enable AI metadata enrichment": "启用 AI 元数据补全",
  "Auto-generate descriptions": "自动生成描述",
  "Generate business-friendly descriptions for tables and columns":
    "为表和列生成便于业务人员理解的描述",
  "1–2 sentence business-friendly description per table and column. Tagged AI_GENERATED.":
    "为每张表和每一列生成 1–2 句便于业务人员理解的描述，并标记为 AI_GENERATED。",
  "Generate synonyms": "生成同义词",
  "Generate business-language alternatives for tables and columns":
    "为表和列生成业务用语的别称",
  "2–5 business-language alternatives per table and column.":
    "为每张表和每一列生成 2–5 个业务用语的别称。",
  "Generate glossary terms": "生成术语",
  "Map tables and columns to business domain concepts":
    "将表和列映射到业务领域概念",
  '1–3 business domain concepts (e.g., "Order Management", "Revenue").':
    "1–3 个业务领域概念（例如“订单管理”“收入”）。",
  "Constraint discovery": "约束发现",
  "Enable AI-assisted cross-table relationship inference":
    "启用 AI 辅助的跨表关系推断",
  "AI-inferred relationships are tagged as AI_INFERRED and require steward review before promotion.":
    "AI 推断的关系会标记为 AI_INFERRED，须经数据管理员审核后才能转为正式关系。",
  "Review and connect": "审核并连接",
  "Review your configuration before connecting.": "连接前请审核你的配置。",
  Category: "类别",
  Connection: "连接",
  "Catalog ID": "目录 ID",
  Engine: "引擎",
  Authentication: "身份验证",
  Mode: "模式",
  "File upload": "文件上传",
  "Bucket ARN": "存储桶 ARN",
  "{count} file(s)": "{count} 个文件",
  "Enrichment settings": "补全设置",
  Enabled: "已启用",
  Disabled: "已停用",
  "What happens next": "接下来会发生什么",
  "Context Ontology Accelerator will start the scan and enrichment pipeline. The data source status changes to Scanning while technical metadata is discovered, then to Enriching while AI generates business descriptions, synonyms, glossary terms, and tags. Once complete, the status changes to Pending review — you will be notified to review and approve the enriched metadata before it is used for ontology induction.":
    "Context Ontology Accelerator 将启动扫描与补全管道。发现技术元数据期间，数据源状态会变为“扫描中”；随后在 AI 生成业务描述、同义词、术语和标记期间，状态会变为“补全中”。完成后，状态会变为“待审核” — 你会收到通知，在补全后的元数据用于本体归纳之前对其进行审核和批准。",
  "Context Ontology Accelerator will scan the source and discover technical metadata only. AI metadata enrichment is disabled, so no business descriptions, synonyms, glossary terms, or tags will be generated. The status changes to Scanning, then directly to Pending review for steward approval.":
    "Context Ontology Accelerator 将扫描数据源，并且只发现技术元数据。AI 元数据补全已停用，因此不会生成业务描述、同义词、术语或标记。状态会先变为“扫描中”，然后直接变为“待审核”，等待数据管理员批准。",
  "Upload failed": "上传失败",
  "Failed to connect source": "连接数据源失败",
  "(none)": "（无）",
  "Re-scan triggered.": "已触发重新扫描。",
  "Reject source": "拒绝数据源",
  "Retry approve source": "重试批准数据源",
  "Approve source": "批准数据源",
  "Re-scan": "重新扫描",
  "Back to sources": "返回数据源列表",
  "Failed to start re-scan": "启动重新扫描失败",
  "Bulk approval failed": "批量批准失败",
  "Bulk rejection failed": "批量拒绝失败",
  Processing: "处理中",
  Error: "错误",
  "Metadata may be stale": "元数据可能已过时",
  "Re-scan ready for review": "重新扫描结果待审核",
  "Source summary": "数据源摘要",
  "Tables discovered": "已发现的表",
  "Tables approved": "已批准的表",
  "Last scan": "最近扫描",
  "Source ID": "数据源 ID",
  "Tables ({count})": "表（{count}）",
  Columns: "列",
  Enriched: "已补全",
  "Review status": "审核状态",
  // Foreign-key / relationship review table. The review state itself
  // (PENDING_REVIEW / APPROVED / REJECTED) is a service enum rendered verbatim,
  // so only the column headings and the steward's two actions are translated.
  Review: "审核",
  Approve: "批准",
  "cross-source": "跨数据源",
  "Foreign keys & relationships": "外键与关系",
  New: "新增",
  "Pending deletion": "待删除",
  Keep: "保留",
  "Find tables": "查找表",
  "Filter tables": "筛选表",
  "Reject selected": "拒绝所选项",
  "Approve selected": "批准所选项",
  "Tables will appear here once the scan completes.":
    "扫描完成后，表会显示在这里。",
  "Scan has not started yet.": "扫描尚未开始。",
  "No tables discovered.": "未发现任何表。",
  "Scan history": "扫描历史",
  Auth: "身份验证",
  Versioning: "版本控制",
  "Delete previous versions": "删除以前的版本",
  "Failed to delete source": "删除数据源失败",
  "Delete document source": "删除文档数据源",
  "Delete data source": "删除数据源",
  "Discard the open re-scan review?": "要丢弃尚未完成的重新扫描审核吗？",
  "Discard and re-scan": "丢弃并重新扫描",
  "Source catalog": "数据源目录",
  "3rd-party catalog": "第三方目录",
  "Steward-edited": "数据管理员编辑",
  "Steward-specified": "数据管理员指定",
  "AI-generated": "AI 生成",
  "This description came from a non-AI source, but tags, synonyms, and glossary terms may still be AI-generated.":
    "此描述来自非 AI 来源，但标记、同义词和术语仍可能由 AI 生成。",
  "AI-enriched hint": "AI 补全提示",
  Added: "已添加",
  Removed: "已移除",
  Changed: "已变更",
  "{count} table-level change": "{count} 项表级变更",
  "{count} table-level changes": "{count} 项表级变更",
  "{count} column change": "{count} 项列变更",
  "{count} column changes": "{count} 项列变更",
  "{tableCount}, {columnCount}": "{tableCount}，{columnCount}",
  "Changes since last approved scan": "自上次批准的扫描以来的变更",
  "Table-level changes": "表级变更",
  "Column changes": "列变更",
  "Column changes since last approved scan": "自上次批准的扫描以来的列变更",
  "New table": "新表",
  "This table was discovered during the latest re-scan and did not exist in the last approved scan. There is no before/after to compare — review its generated metadata below and approve to add it.":
    "此表在最近一次重新扫描中发现，在上次批准的扫描中不存在。没有可供对比的变更前后内容 — 请审核下方生成的元数据，批准后即可添加此表。",
  "Dropped table": "已移除的表",
  'This table was not found in the source during the latest re-scan. It will be deleted when you approve the re-scan — use "Keep table" above to retain it if the source removal was unintended (e.g. a partial scan or a changed filter).':
    "最近一次重新扫描时未在数据源中找到此表。批准重新扫描后，此表将被删除 — 如果它并非有意从数据源中移除（例如部分扫描或筛选有变更），请使用上方的“保留表”将其保留。",
  'Keeping column "{name}". Approving the re-scan will no longer drop it.':
    "将保留列“{name}”。批准重新扫描时不会再删除它。",
  "Keeping this table. Approving the re-scan will no longer delete it.":
    "将保留此表。批准重新扫描时不会再删除它。",
  Column: "列",
  References: "引用",
  Confidence: "置信度",
  "Data type": "数据类型",
  Glossary: "术语表",
  "Glossary terms": "术语",
  Tags: "标记",
  "Sample values": "示例值",
  Nullable: "可为空",
  "Description source": "描述来源",
  "No columns found.": "未找到任何列。",
  "No columns match the filter.": "没有符合筛选条件的列。",
  "Failed to load table": "加载表失败",
  "Approved {count} column.": "已批准 {count} 列。",
  "Approved {count} columns.": "已批准 {count} 列。",
  "Rejected {count} column.": "已拒绝 {count} 列。",
  "Rejected {count} columns.": "已拒绝 {count} 列。",
  "Approved {succeeded} of {total} column; {failed} failed.":
    "已批准 {total} 列中的 {succeeded} 列；{failed} 列失败。",
  "Approved {succeeded} of {total} columns; {failed} failed.":
    "已批准 {total} 列中的 {succeeded} 列；{failed} 列失败。",
  "Rejected {succeeded} of {total} column; {failed} failed.":
    "已拒绝 {total} 列中的 {succeeded} 列；{failed} 列失败。",
  "Rejected {succeeded} of {total} columns; {failed} failed.":
    "已拒绝 {total} 列中的 {succeeded} 列；{failed} 列失败。",
  "Table and all columns approved.": "已批准表及其所有列。",
  "Table and all columns rejected.": "已拒绝表及其所有列。",
  'Updated column "{name}".': "已更新列“{name}”。",
  "Table metadata updated.": "表元数据已更新。",
  "Keys & relationships updated.": "键与关系已更新。",
  Back: "返回",
  "Keep table": "保留表",
  "Reject table & all columns": "拒绝表及所有列",
  "Approve table & all columns": "批准表及所有列",
  "Table metadata": "表元数据",
  "Table ID": "表 ID",
  Format: "格式",
  Location: "位置",
  "Edit keys": "编辑键",
  "Keys & relationships": "键与关系",
  "Primary key": "主键",
  "Foreign keys": "外键",
  "No foreign key relationships detected.": "未检测到外键关系。",
  "{count} column pending review": "{count} 列待审核",
  "{count} columns pending review": "{count} 列待审核",
  "AI enrichment produced descriptions, synonyms, and glossary mappings for these columns. Review or edit them before approving.":
    "AI 补全已为这些列生成描述、同义词和术语映射。请在批准前审核或编辑。",
  "Find columns": "查找列",
  "Filter columns": "筛选列",
  "Filter by review status": "按审核状态筛选",
  "No columns discovered yet.": "尚未发现任何列。",
  "Column metadata": "列元数据",
  "Column selection": "列选择",
  "{count} columns selected": "已选择 {count} 列",
  "Remove {value}": "移除 {value}",
  "Edit table: {name}": "编辑表：{name}",
  "Edit column: {name}": "编辑列：{name}",
  "Edit keys: {name}": "编辑键：{name}",
  "Press Enter to add.": "按 Enter 键添加。",
  "e.g. customers_table": "例如：customers_table",
  "e.g. customer_id": "例如：customer_id",
  "e.g. Customer": "例如：Customer",
  "e.g. pii": "例如：pii",
  "Save & approve": "保存并批准",
  "Failed to save keys": "保存键失败",
  "Primary key columns": "主键列",
  "Steward-specified keys override discovered ones.":
    "数据管理员指定的键优先于自动发现的键。",
  "Select primary key columns": "选择主键列",
  "Add foreign key": "添加外键",
  "No foreign keys.": "暂无外键。",
  "Target table": "目标表",
  "Target column": "目标列",
  "No tables found.": "未找到任何表。",
  "No tables match the filter.": "没有符合筛选条件的表。",
  "Failed to load source": "加载数据源失败",
  "Bulk approve started. Status will update when complete.":
    "批量批准已开始。完成后状态会更新。",
  "Bulk reject started. Status will update when complete.":
    "批量拒绝已开始。完成后状态会更新。",
  "{count} table(s) approved.": "已批准 {count} 张表。",
  "{count} table(s) rejected.": "已拒绝 {count} 张表。",
  "{succeeded} of {total} table(s) approved. {failed} failed.":
    "已批准 {total} 张表中的 {succeeded} 张。{failed} 张失败。",
  "{succeeded} of {total} table(s) rejected. {failed} failed.":
    "已拒绝 {total} 张表中的 {succeeded} 张。{failed} 张失败。",
  'Keeping "{name}". Approving the re-scan will no longer delete it.':
    "将保留“{name}”。批准重新扫描时不会再删除它。",
  "Discards this re-scan: restores changed tables to their last approved version, removes newly-added tables, and returns the source to Approved.":
    "丢弃此次重新扫描：将有变更的表恢复到上次批准的版本，移除新增的表，并将数据源恢复为“已批准”状态。",
  "Marks all pending tables and columns in this source as rejected. Already-approved or already-rejected items are not affected.":
    "将此数据源中所有待处理的表和列标记为已拒绝。已批准或已拒绝的项不受影响。",
  "Approves the re-scan's changes and deletes the tables and columns it found were removed from the source. Already-rejected items are not affected.":
    "批准此次重新扫描的变更，并删除重新扫描发现已从数据源中移除的表和列。已拒绝的项不受影响。",
  "Retries approving all pending tables and columns in this source. Already-rejected items are not affected.":
    "重试批准此数据源中所有待处理的表和列。已拒绝的项不受影响。",
  "Approves all pending tables and columns in this source, making them queryable. Already-rejected items are not affected.":
    "批准此数据源中所有待处理的表和列，使其可供查询。已拒绝的项不受影响。",
  'The background worker encountered an error. You can retry by clicking "Retry approve source".':
    "后台工作进程遇到错误。你可以点击“重试批准数据源”重试。",
  'The background worker encountered an error. You can retry by clicking "Reject source".':
    "后台工作进程遇到错误。你可以点击“拒绝数据源”重试。",
  "Bulk approval is in progress. This page will update automatically.":
    "批量批准正在进行中。此页面会自动更新。",
  "Bulk rejection is in progress. This page will update automatically.":
    "批量拒绝正在进行中。此页面会自动更新。",
  "This source was last scanned more than 30 days ago. The underlying schema may have changed since approval. Consider refreshing the source to ensure ontology induction uses up-to-date metadata.":
    "此数据源上次扫描已是 30 多天前。自批准以来，底层 Schema 可能已发生变化。建议刷新数据源，以确保本体归纳使用最新的元数据。",
  "This source was re-scanned. New and changed tables and columns are marked Pending review — edit and approve them just like a first scan. Items the re-scan no longer found in the source are marked Pending deletion; approving the source deletes them. If a removal looks wrong (for example a partial scan or a changed include/exclude filter), use Keep to retain the table or column.":
    "此数据源已重新扫描。新增和有变更的表和列标记为“待审核” — 像首次扫描一样编辑并批准即可。重新扫描在数据源中不再找到的项标记为“待删除”；批准数据源会将其删除。如果某项移除看起来不对（例如部分扫描，或包含/排除筛选有变更），请使用“保留”来保留该表或列。",
  "Approving tables one by one does not end the review. The source stays in Re-scan review until you approve the source (or reject it): questions are answered as before, and no new metric can be created on this source until then.":
    "逐张批准表不会结束这次审核。在点“批准数据源”（或“拒绝数据源”）之前，数据源一直停在“重新扫描审核”：提问照常回答，但不能在这个数据源上新建指标。",
  "1 table could not be loaded due to a data issue. The list below may be incomplete.":
    "有 1 张表因数据问题无法加载。下方列表可能不完整。",
  "{count} tables could not be loaded due to data issues. The list below may be incomplete.":
    "有 {count} 张表因数据问题无法加载。下方列表可能不完整。",
  "{count} column pending deletion": "{count} 列待删除",
  "{count} columns pending deletion": "{count} 列待删除",
  Overview: "概览",
  "S3 Prefixes": "S3 前缀",
  "— (entire bucket)": "—（整个存储桶）",
  "Source Bucket ARN": "源存储桶 ARN",
  "Cross-account Role": "跨账户角色",
  "Last Updated": "最近更新",
  "Ingestion Statistics": "摄取统计",
  "Total Files": "文件总数",
  Skipped: "已跳过",
  "Skipped: not a data query": "已跳过：不是数据查询",
  Errored: "出错",
  "Documents Processed": "已处理的文档",
  "Text Chunks AI Processed": "AI 已处理的文本分块",
  "Text Chunks Embeddings": "已生成嵌入的文本分块",
  "Text Chunks Added To Graph": "已加入图谱的文本分块",
  "File Issues": "文件问题",
  Filename: "文件名",
  Reason: "原因",
  "Permanently delete {name}? This will remove all associated files from S3, the DynamoDB record, and the knowledge graph data from Neptune and OpenSearch.":
    "要永久删除 {name} 吗？此操作会从 S3 移除所有关联文件，并移除 DynamoDB 记录以及 Neptune 和 OpenSearch 中的知识图谱数据。",
  "Permanently delete {name}? This will remove all associated data.":
    "要永久删除 {name} 吗？此操作会移除所有关联数据。",
  " has a re-scan waiting for your review. A new re-scan compares the database against the last version you approved, so anything you already approved, rejected, or edited inside this review is discarded.":
    " 有一次重新扫描正等待你审核。新的重新扫描会将数据库与你上次批准的版本进行比较，因此你在本次审核中已批准、已拒绝或已编辑的内容都会被丢弃。",
  "Your approved tables and columns are not affected. To keep the decisions you have made in this review instead, cancel and finish reviewing it first.":
    "你已批准的表和列不受影响。如果想保留你在本次审核中做出的决定，请取消并先完成审核。",
  "Error: {message}": "错误：{message}",
  "The scan did not complete. Use Re-scan to try again.":
    "扫描未完成。请使用“重新扫描”重试。",
  "The most recent scan did not complete. Use Re-scan to try again.":
    "最近一次扫描未完成。请使用“重新扫描”重试。",
  "Scan in progress": "扫描进行中",
  "The scan or enrichment pipeline is still running.":
    "扫描或补全管道仍在运行。",
  "Scan cancelled": "扫描已取消",
  "The scan was cancelled.": "扫描已取消。",
  "Scan completed": "扫描已完成",
  "Scanned {count} table.": "已扫描 {count} 张表。",
  "Scanned {count} tables.": "已扫描 {count} 张表。",
  "Re-scan approved": "重新扫描已批准",
  "Re-scan rejected": "重新扫描已拒绝",
  "Source approved": "数据源已批准",
  "Source rejected": "数据源已拒绝",
  "{count} table approved.": "已批准 {count} 张表。",
  "{count} tables approved.": "已批准 {count} 张表。",
  "Re-scan discarded; the previously approved tables were kept.":
    "已丢弃重新扫描；此前批准的表保持不变。",
  "Source rejected; no tables were published.": "数据源已拒绝；未发布任何表。",
  "Source registered": "数据源已登记",
  "Source created and queued for initial scan.":
    "数据源已创建，并已排队等待首次扫描。",
  "All tables approved": "所有表均已批准",
  "{approved} of {discovered} tables approved.":
    "{discovered} 张表中已批准 {approved} 张。",
  "Deletion in progress": "删除进行中",
  "The source and all associated data are being removed.":
    "正在移除该数据源及其所有关联数据。",
  Time: "时间",
  Details: "详情",
  Activity: "活动",
  "No activity yet.": "暂无活动。",
  "{count} tables": "{count} 张表",
  "Failed to load data sources": "加载数据源失败",
  "Failed to load foundational ontologies": "加载基础本体失败",
  "Induction failed": "归纳失败",
  "An induction is already in progress or a proposal is awaiting review for this namespace. Finish reviewing it before starting a new one.":
    "此数据域已有归纳正在进行，或有提案等待审核。请先完成审核，再开始新的归纳。",
  "Induce an ontology from your approved sources, review the proposal, then accept it to publish.":
    "从已批准的数据源归纳本体，审核提案，然后接受提案即可发布。",
  "Open Explorer": "打开本体浏览",
  "An induction is already in progress or a proposal is awaiting review. Finish reviewing it before starting a new one.":
    "已有归纳正在进行，或有提案等待审核。请先完成审核，再开始新的归纳。",
  "Start induction": "开始归纳",
  "Induction in progress": "归纳进行中",
  "You'll be redirected to the new proposal as soon as it's ready.":
    "新提案一就绪，就会自动跳转到该提案。",
  "Datasource already inducted": "数据源已归纳",
  "This selection has the same structure as an existing accepted proposal, so no new proposal was created. An accepted proposal can't be edited. To induce again with updated metadata, delete the ontology and induce again (this also removes the classes other sources accepted into it), or induce into a new namespace.":
    "所选内容与一个已接受的现有提案结构相同，因此没有创建新提案。已接受的提案无法编辑。要用更新后的元数据重新归纳，请删除本体后再次归纳（这也会移除其他数据源已接受进该本体的类），或者归纳到一个新的数据域。",
  "View existing proposal": "查看现有提案",
  "Could not load data sources": "无法加载数据源",
  "Induce Ontology": "归纳本体",
  Strategy: "方案",
  "Induction strategies": "归纳方案",
  "Table to Ontology — Maps each database table to an OWL class and columns to properties. Fast, deterministic, and cost-effective. Best for structured relational schemas where the table/column names are meaningful.":
    "表到本体 — 将每张数据库表映射为一个 OWL 类，将列映射为属性。速度快、具有确定性、成本低。最适合表名和列名有实际含义的结构化关系型 Schema。",
  "Unstructured (Lexical Graph) — Extracts concepts and relationships from document sources (PDFs, text) using NLP and builds a lexical knowledge graph. Exclusively for document sources. Supports grounding against loaded ontologies.":
    "非结构化（词汇图谱）— 使用 NLP 从文档数据源（PDF、文本）中提取概念和关系，并构建词汇知识图谱。仅适用于文档数据源。支持与已加载的本体对齐。",
  "Determines how the ontology is constructed from your data.":
    "决定如何根据你的数据构建本体。",
  "Table to Ontology": "表到本体",
  "Unstructured (Lexical Graph)": "非结构化（词汇图谱）",
  "Bridge documents to tables": "将文档桥接到表",
  "Bridge documents to tables — Reads what your documents say about each table and column and proposes definitions for them, so SQL generation knows what a column means. Runs on the accepted ontology after both a table and a document induction; the result is a proposal to review like any other.":
    "将文档桥接到表 — 读取文档中对每张表和每一列的描述，并为它们提出定义，让 SQL 生成了解列的含义。需要在表归纳和文档归纳都完成之后，在已接受的本体上运行；结果是一份提案，和其他提案一样需要审核。",
  "Proposes table and column definitions from what the documents say. Needs an accepted table and document induction.":
    "根据文档内容为表和列提出定义。需要已接受的表归纳和文档归纳。",
  "The bridge runs on this namespace's accepted ontology: it needs an accepted table induction and an accepted document induction. It reads no source selection. When it finishes, its proposal opens for review; nothing changes until you accept it.":
    "桥接在此数据域已接受的本体上运行：需要一次已接受的表归纳和一次已接受的文档归纳。它不读取数据源选择。运行结束后，其提案会打开供你审核；在你接受之前不会有任何更改。",
  "Maps relational tables → OWL classes, columns → properties. Best for structured databases.":
    "将关系表映射为 OWL 类，将列映射为属性。最适合结构化数据库。",
  "Extracts concepts from document sources via NLP and builds a lexical knowledge graph. Exclusively for document sources.":
    "通过 NLP 从文档数据源中提取概念，并构建词汇知识图谱。仅适用于文档数据源。",
  "Data sources": "数据源",
  "Select one or more document sources to induce from.":
    "选择一个或多个要用于归纳的文档数据源。",
  "Select one or more connected database sources to induce from.":
    "选择一个或多个要用于归纳的已连接数据库数据源。",
  "Select data sources": "选择数据源",
  "Grounding ontologies (optional)": "对齐目标本体（可选）",
  "What is grounding?": "什么是对齐？",
  "Grounding aligns your induced ontology against existing well-known ontologies. Instead of creating novel classes for every table or concept, the inducer checks if an equivalent concept already exists in a loaded ontology and reuses it.":
    "对齐会将你的归纳本体与现有的知名本体对应起来。归纳器不会为每张表或每个概念都创建新类，而是先检查已加载的本体中是否已有等价概念，有则复用。",
  "This improves interoperability — your ontology shares vocabulary with industry standards (Schema.org, FIBO, Dublin Core, etc.) making it easier to integrate with other systems.":
    "这能提高互操作性 — 你的本体与行业标准（Schema.org、FIBO、Dublin Core 等）共用词汇，更容易与其他系统集成。",
  "This run grounds against EXACTLY the ontologies selected here. Your namespace's accepted induced ontologies are pre-selected by default (so new runs converge with prior ones), but you can deselect them. With nothing selected, every table/concept is treated as novel.":
    "本次运行只与此处选中的本体对齐。数据域中已接受的归纳本体默认预先选中（这样新一次运行会与之前的结果趋于一致），但你可以取消选择。如果什么都不选，每张表和每个概念都会被视为新类。",
  "Pick the ontologies to ground against for this run. Accepted induced ontologies are pre-selected (deselect to skip). Load foundational/uploaded ontologies from the Reference ontologies tab first.":
    "选择本次运行要对齐的本体。已接受的归纳本体已预先选中（取消选择即可跳过）。请先在“参考本体”选项卡中加载基础本体或上传的本体。",
  "Ontologies still embedding or failed to ingest are shown but not selectable.":
    "仍在生成嵌入或摄取失败的本体会显示，但无法选择。",
  "Could not load ontologies: {error}": "无法加载本体：{error}",
  "Pick loaded ontologies to ground against": "选择要对齐的已加载本体",
  "⚠️ Ingest failed": "⚠️ 摄取失败",
  "⏳ Embedding…": "⏳ 正在生成嵌入…",
  Induced: "归纳",
  Foundational: "基础",
  Uploaded: "上传",
  Unknown: "未知",
  "Grounding mode": "对齐模式",
  "Grounding modes": "对齐模式",
  "Enhanced — Three-stage matching: exact name match → embedding similarity recall → LLM disambiguation for ambiguous candidates. Most accurate but incurs ~1 LLM call per table. Use when precision matters and cost is acceptable.":
    "增强 — 三阶段匹配：名称精确匹配 → 向量嵌入相似度召回 → 由 LLM 对有歧义的候选消歧。准确度最高，但每张表约产生 1 次 LLM 调用。适合看重精度且成本可接受的场景。",
  "Standard — Two-stage matching: exact name match → embedding similarity with a confidence threshold. Fully deterministic, no LLM cost. Use for large schemas where speed and cost are priorities.":
    "标准 — 两阶段匹配：名称精确匹配 → 带置信度阈值的向量嵌入相似度。完全确定性，无 LLM 成本。适合速度和成本优先的大型 Schema。",
  "How to match source concepts against the selected ontologies.":
    "如何将数据源中的概念与所选本体进行匹配。",
  "Enhanced (recommended)": "增强（推荐）",
  "Exact-name match + embedding recall + LLM disambiguation. Best accuracy, ~1 LLM call per table.":
    "名称精确匹配 + 向量嵌入召回 + LLM 消歧。准确度最高，每张表约 1 次 LLM 调用。",
  "Exact-name match + embedding recall only. Deterministic, faster, no LLM cost.":
    "仅名称精确匹配 + 向量嵌入召回。确定性、更快、无 LLM 成本。",
  "Confidence threshold: {percent}%": "置信度阈值：{percent}%",
  "Only concepts above this threshold are auto-matched. Lower = more matches but more false positives.":
    "只有高于此阈值的概念才会自动匹配。阈值越低，匹配越多，但误报也越多。",
  Proposals: "提案",
  "Reference ontologies": "参考本体",
  Ready: "就绪",
  "Parse failed": "解析失败",
  Ingesting: "摄取中",
  accepted: "已接受",
  "accept failed": "接受失败",
  rejected: "已拒绝",
  failed: "失败",
  "Inducing…": "正在归纳…",
  "Syncing embeddings…": "正在同步向量嵌入…",
  accepting: "接受中",
  pending: "待处理",
  updated: "已更新",
  cancelled: "已取消",
  "Failed to delete ontology: {error}": "删除本体失败：{error}",
  "Failed to delete ontology": "删除本体失败",
  '"{name}" uploaded. Parsing and embedding run in the background — class and embedding counts will appear here once ingestion completes. Refresh in a moment to check progress.':
    "“{name}”已上传。解析和嵌入生成在后台运行 — 摄取完成后，类数量和嵌入数量会显示在这里。请稍后刷新查看进度。",
  "{count} induced ontology in this namespace.":
    "此数据域中有 {count} 个归纳本体。",
  "{count} induced ontologies in this namespace.":
    "此数据域中有 {count} 个归纳本体。",
  "View in Explorer": "在本体浏览中查看",
  "Ontology uploaded — ingestion in progress": "本体已上传 — 摄取进行中",
  "Could not load ontologies": "无法加载本体",
  'Delete ontology "{name}"?': "要删除本体“{name}”吗？",
  'Type "delete" to confirm': "输入“delete”以确认",
  Title: "标题",
  Actions: "操作",
  "Failed to load {name}: {error}": "加载 {name} 失败：{error}",
  "unknown error": "未知错误",
  Load: "加载",
  "Delete in progress": "删除进行中",
  "Delete the induced ontology first — it's grounded against this reference, so this can't be removed while it exists. Open it from Explorer → Ontologies and use Delete ontology there.":
    "请先删除归纳本体 — 它已与此参考本体对齐，只要它还存在，此参考本体就无法移除。从“本体浏览 → 本体”打开它，然后使用其中的“删除本体”。",
  "No induced ontologies yet. Run an induction and accept its proposal to see one here.":
    "暂无归纳本体。运行一次归纳并接受其提案后，就会显示在这里。",
  "No foundational ontologies loaded yet. Load one from the catalog below.":
    "尚未加载基础本体。请从下方目录中加载一个。",
  "No uploaded ontologies yet. Use Upload your own ontology above.":
    "暂无上传的本体。请使用上方的“上传你自己的本体”。",
  "No reference ontologies yet. Load one from the catalog, or upload your own.":
    "暂无参考本体。请从目录中加载一个，或上传你自己的本体。",
  "Ontologies available for grounding. Load one from the catalog, or upload your own.":
    "可用于对齐的本体。请从目录中加载一个，或上传你自己的本体。",
  "Filter by ontology type": "按本体类型筛选",
  "All ({count})": "全部（{count}）",
  "Uploaded ({count})": "上传（{count}）",
  "Foundational ({count})": "基础（{count}）",
  "Upload your own ontology": "上传你自己的本体",
  "Reference Ontologies": "参考本体",
  "Upload your own ontology file (Turtle, RDF/XML, or JSON-LD). For a curated public ontology (e.g. FIBO, Schema.org), use the Load action on its catalog row instead.":
    "上传你自己的本体文件（Turtle、RDF/XML 或 JSON-LD）。如需使用精选的公开本体（例如 FIBO、Schema.org），请改用其目录行上的“加载”操作。",
  "Ontology IRI": "本体 IRI",
  "Canonical IRI (e.g. http://example.org/myonto/). Used as the ontology_id.":
    "规范 IRI（例如 http://example.org/myonto/）。用作 ontology_id。",
  "Display title": "显示标题",
  "My internal ontology": "我的内部本体",
  File: "文件",
  "Turtle (.ttl), RDF/XML (.rdf), or JSON-LD (.jsonld).":
    "Turtle（.ttl）、RDF/XML（.rdf）或 JSON-LD（.jsonld）。",
  "Drop ontology file here": "将本体文件拖放到此处",
  "Proposal ID": "提案 ID",
  Unstructured: "非结构化",
  Structured: "结构化",
  "{count} class": "{count} 个类",
  "{count} classes": "{count} 个类",
  "{count} table": "{count} 张表",
  "No proposals yet.": "暂无提案。",
  "Failed to load graph": "加载图谱失败",
  "Search failed": "搜索失败",
  "Failed to load {name}": "加载 {name} 失败",
  "Failed to open graph view": "打开图谱视图失败",
  Graph: "图谱",
  "All ontologies": "全部本体",
  "Failed to load ontology classes": "加载本体的类失败",
  "Failed to expand {name}": "展开 {name} 失败",
  View: "视图",
  List: "列表",
  "Filter classes...": "筛选类…",
  "Search classes, properties...": "搜索类、属性…",
  "Restrict classes by ontology": "按本体限定类",
  Search: "搜索",
  "No results found. Try a different search term.":
    "未找到结果。请尝试其他搜索词。",
  "No classes found in this namespace yet.": "此数据域中暂无类。",
  "Showing {shown} of {total} root classes · double-click a class to expand its sub-classes":
    "显示 {total} 个根类中的 {shown} 个 · 双击某个类可展开其子类",
  "{nodes} nodes · {edges} edges · double-click a class to expand its sub-classes":
    "{nodes} 个节点 · {edges} 条边 · 双击某个类可展开其子类",
  "{count} sub-class couldn't be loaded.": "{count} 个子类无法加载。",
  "{count} sub-classes couldn't be loaded.": "{count} 个子类无法加载。",
  Dismiss: "关闭",
  "Loading classes…": "正在加载类…",
  Class: "类",
  "Couldn't load classes. See the error above and retry.":
    "无法加载类。请查看上方的错误并重试。",
  "No classes match your search.": "没有与搜索匹配的类。",
  "Close detail panel": "关闭详情面板",
  Expand: "展开",
  "Graph view": "图谱视图",
  "Some details couldn't be loaded.": "部分详情无法加载。",
  Retry: "重试",
  "Access denied": "访问被拒绝",
  "Query resolution timed out": "查询解析超时",
  "Query resolution failed": "查询解析失败",
  "No result for this question": "此问题没有结果",
  "The question could not be turned into a query": "无法将此问题转换为查询",
  "A table in the question matches more than one source":
    "问题中的某张表匹配到多个数据源",
  "A data source is unavailable": "某个数据源不可用",
  "The statement failed on the database": "语句在数据库上执行失败",
  "The data source is reachable; the statement is what is wrong, usually a metric's expression that names a column or table the database does not have. The query history shows what the database said to someone who may see the data source and the ontology.":
    "数据源连得上，出错的是语句本身，多半是指标的表达式引用了数据库里没有的列或表。有“查看数据源”和“查看本体”权限的人在查询历史里看得到数据库的原话。",
  "Received malformed response from server": "收到的服务器响应格式有误",
  "Your session has expired. Sign in again.": "你的会话已过期。请重新登录。",
  "The request failed": "请求失败",
  "The answer was interrupted before it finished. Ask again.":
    "回答在完成前中断了。请再问一次。",
  "The service is starting. Ask again in a moment.":
    "服务正在启动。请稍后再问一次。",
  "The Playground's query service is not available in this environment yet, so questions cannot be sent.":
    "此环境中演练场的查询服务尚不可用，因此无法发送问题。",
  "Kind:": "类型：",
  "Description:": "描述：",
  "Synonyms:": "同义词：",
  "Defined in ontology:": "定义于本体：",
  "Defined in ontologies:": "定义于本体：",
  "Relationships ({count})": "关系（{count}）",
  Predicate: "谓词",
  Neighbor: "相邻节点",
  "Attributes ({count})": "特性（{count}）",
  Attribute: "特性",
  "Type / target": "类型 / 目标",
  "Matches ({count})": "匹配项（{count}）",
  "Near-duplicate / grounding links (skos:closeMatch / exactMatch) — drawn as edges in the graph; not counted as relationships.":
    "近似重复 / 对齐链接（skos:closeMatch / exactMatch）— 在图谱中绘制为边；不计入关系。",
  "Match type": "匹配类型",
  "Browse the ontologies in this namespace, the classes inside them, and the sources they were induced from.":
    "浏览此数据域中的本体、其中的类，以及归纳这些本体所用的数据源。",
  "Inducted sources": "已归纳的数据源",
  "Could not load inducted sources": "无法加载已归纳的数据源",
  Datasource: "数据源",
  Label: "标签",
  "N/A": "不适用",
  "{count} (novel)": "{count}（新类）",
  "No inducted sources yet. Run an induction to see the sources it used.":
    "暂无已归纳的数据源。运行一次归纳后，即可看到它使用的数据源。",
  "Data sources that have fed an induction in this namespace.":
    "此数据域中曾用于归纳的数据源。",
  Axioms: "公理",
  "No ontologies yet. Run an induction, or load a reference ontology from the Induction page.":
    "暂无本体。请运行一次归纳，或从“归纳”页面加载参考本体。",
  "No ontologies of this type.": "没有此类型的本体。",
  "Every ontology registered in this namespace. Open an induced ontology to browse its classes and relationships.":
    "此数据域中登记的所有本体。打开归纳本体可浏览其类和关系。",
  "Induced ({count})": "归纳（{count}）",
  "Failed to delete": "删除失败",
  "Failed to load ontology source": "加载本体源码失败",
  "Missing ontology": "缺少本体",
  "No ontology was specified.": "未指定本体。",
  "A delete is already in progress for this ontology.":
    "此本体的删除操作已在进行中。",
  "Download .ttl": "下载 .ttl",
  "Delete ontology": "删除本体",
  "Induced Ontology": "归纳本体",
  "Could not load graph contents": "无法加载图内容",
  "Showing a partial view": "当前仅显示部分内容",
  "This ontology is larger than the page the tables load, so they show the first {classesShown} of {classesTotal} classes, {relationshipsShown} of {relationshipsTotal} relationships, and {attributesShown} of {attributesTotal} attributes. Download the .ttl for the complete ontology.":
    "此本体的规模超过了这些表格单页加载的容量，因此仅显示 {classesTotal} 个类中的前 {classesShown} 个、{relationshipsTotal} 个关系中的 {relationshipsShown} 个，以及 {attributesTotal} 个特性中的 {attributesShown} 个。如需完整本体，请下载 .ttl。",
  "Delete failed — retry to try again": "删除失败 — 请重试",
  Relationships: "关系",
  Attributes: "特性",
  "Grounded against": "对齐目标",
  "None (all classes novel)": "无（全部为新类）",
  "{grounded} of {total} classes grounded":
    "{total} 个类中已对齐 {grounded} 个",
  "Induced ontology graph contents": "归纳本体的图内容",
  "Classes ({count})": "类（{count}）",
  Origin: "来源",
  Grounded: "已对齐",
  Novel: "新类",
  "Grounded to": "已对齐到",
  "No classes persisted in the graph yet. If you just accepted a proposal, the graph may still be materializing — refresh in a moment.":
    "图中尚未保存任何类。如果你刚接受了提案，图可能仍在生成中 — 请稍后刷新。",
  Relationship: "关系",
  "Subject class": "主语类",
  "Object class": "宾语类",
  "No object-property relationships persisted in the graph.":
    "图中没有保存任何属于对象属性的关系。",
  Datatype: "数据类型",
  "No datatype-property attributes persisted in the graph.":
    "图中没有保存任何属于数据类型属性的特性。",
  "Could not load source": "无法加载源码",
  "Loading source…": "正在加载源码…",
  "No source available for this ontology.": "此本体没有可用的源码。",
  "Missing class": "缺少类",
  "No class was specified.": "未指定类。",
  "Could not load class": "无法加载类",
  "Class relationships and attributes": "类的关系和特性",
  "This class has no object-property relationships.":
    "此类没有属于对象属性的关系。",
  "This class has no datatype-property attributes.":
    "此类没有属于数据类型属性的特性。",
  "Cedar authorizes each request on principal, action, and resource before any tier runs.":
    "在任何一层运行之前，Cedar 会根据 principal、action 和 resource 对每个请求进行鉴权。",
  "The SQL Firewall checks compiled SQL against each role's table allowlist and column denylist.":
    "SQL 防火墙会对照每个角色的表允许名单和列拒绝名单检查编译后的 SQL。",
  "Demo 1. Ask “total claims by region” for deterministic Tier 1, then “claims count” to reach the same metric through a synonym.":
    "演示 1。提问“total claims by region”，查看确定性的第 1 层；再提问“claims count”，通过同义词命中同一指标。",
  "Demo 2. Ask “show me all claims with amount greater than 10000” to see Tier 2 with compiled SPARQL and SQL.":
    "演示 2。提问“show me all claims with amount greater than 10000”，查看带有编译后 SPARQL 和 SQL 的第 2 层。",
  "Demo 2 fallback. Ask “list all customers in northeast region”; when the Athena table is absent, the system falls through to Tier 3 without hiding the failure.":
    "演示 2 回退。提问“list all customers in northeast region”；当 Athena 表不存在时，系统会回退到第 3 层，并且不隐藏这次失败。",
  "Demo 3. Ask “what is the claims filing process” for a cited Tier 3 answer, then “explain underwriting guidelines” to see an honest low-confidence refusal.":
    "演示 3。提问“what is the claims filing process”，得到带引用的第 3 层回答；再提问“explain underwriting guidelines”，查看置信度低时如实拒答的情形。",
  "Demo 4. Choose Re-run as Tier 3 on a Tier 1 answer and compare the structurally different result.":
    "演示 4。在第 1 层的回答上选择“以第 3 层重新运行”，比较结构不同的结果。",
  "Demo 5. Submit an empty query or a namespace with special characters to see fail-fast validation in under 100 ms.":
    "演示 5。提交空查询或带特殊字符的数据域，查看在 100 毫秒内完成的快速失败校验。",
  "Demo 6. Copy the request-ID chip on any answer to follow it through the rationale drawer and CloudWatch.":
    "演示 6。复制任意回答上的请求 ID 标识，在推理依据抽屉和 CloudWatch 中追查该请求。",
  "Back to class": "返回类",
  "Edit raw": "编辑原始内容",
  Apply: "应用",
  "Domain (class)": "定义域（类）",
  Range: "值域",
  "Edit raw Turtle": "编辑原始 Turtle",
  " ({type} match) ": "（{type} 匹配）",
  "Exact vs close match": "精确匹配与近似匹配",
  "About exact vs close match": "关于精确匹配与近似匹配",
  "Exact: the same concept as the foundational class (skos:exactMatch).":
    "精确：与基础类是同一概念（skos:exactMatch）。",
  "Close: closely related but not identical (skos:closeMatch).":
    "近似：密切相关但不完全相同（skos:closeMatch）。",
  "Ambiguous match to {name}": "与 {name} 的匹配存在歧义",
  " (low confidence, review Grounding tab)": "（置信度低，请查看“对齐”选项卡）",
  "Primary key (owl:hasKey)": "主键（owl:hasKey）",
  Inheritance: "继承",
  "PK-sharing": "共享主键",
  " subclass detected from shared primary key": " 根据共享主键检测到子类",
  "Suggested parent": "建议的父类",
  "Suggested subclass": "建议的子类",
  " unconfirmed — review before accepting": " 未确认 — 接受前请先审核",
  Property: "属性",
  "Target class": "目标类",
  "No relationships.": "暂无关系。",
  "No attributes.": "暂无特性。",
  "Grounding ({count})": "对齐（{count}）",
  "No foundational grounding evaluated for this class.":
    "未对此类评估与基础本体的对齐。",
  Match: "匹配",
  "No sibling matches to other proposal classes.":
    "与提案中的其他类没有同级匹配。",
  "Mapping: {table}": "映射：{table}",
  "Source column": "源列",
  "FK → {target}": "外键 → {target}",
  "No column mappings parsed.": "未解析出任何列映射。",
  "View raw R2RML": "查看原始 R2RML",
  "Source (Turtle)": "源码（Turtle）",
  " (unsaved — click Save changes to apply)":
    "（未保存 — 点击“保存更改”以应用）",
  " from {ontology}": " 来自 {ontology}",
  " — exact name identity": " — 名称完全相同",
  " — low confidence, review before accepting": " — 置信度低，接受前请先审核",
  "Kept novel (unsaved — click Save changes to apply)":
    "保留为新类（未保存 — 点击“保存更改”以应用）",
  "No confident match — {count} suggestion below":
    "没有高置信度的匹配 — 下方有 {count} 条建议",
  "No confident match — {count} suggestions below":
    "没有高置信度的匹配 — 下方有 {count} 条建议",
  "Novel concept — no foundational match": "新概念 — 无基础本体匹配",
  "Reasoning: {reason}": "推理：{reason}",
  "Scores below are embedding similarity (semantic closeness of the table description to each class definition). The match above was decided by name identity, not embedding score.":
    "下方的得分是向量嵌入相似度（表描述与各个类定义在语义上的接近程度）。上方的匹配是根据名称相同判定的，而不是根据嵌入得分。",
  "Grounding candidate": "对齐候选",
  "Ground to {name}": "对齐到 {name}",
  "Grounded to {name}": "已对齐到 {name}",
  "Candidate class": "候选类",
  Score: "得分",
  "Match confidence": "匹配置信度",
  "About the match confidence score": "关于匹配置信度得分",
  "How closely the table matches each candidate class, from 0 to 1 (higher is stronger).":
    "表与每个候选类的匹配程度，取值从 0 到 1（越高表示匹配越强）。",
  "Enhanced mode blends embedding similarity with LLM confidence; Standard mode uses similarity alone.":
    "增强模式会综合向量嵌入相似度与 LLM 置信度；标准模式只使用相似度。",
  "No foundational grounding candidates.": "没有基础本体的对齐候选。",
  "Clears grounding so this class becomes a new concept with no foundational link. Use when no candidate is a real match. Staged until you Save changes.":
    "清除对齐，使此类成为不关联基础本体的新概念。没有候选真正匹配时使用。在你点击“保存更改”之前，此操作只是暂存。",
  "Mark novel (no grounding)": "标记为新类（不对齐）",
  custom: "自定义",
  required: "必填",
  unique: "唯一",
  positive: "正数",
  reference: "引用",
  datatype: "数据类型",
  "SHACL Constraints": "SHACL 约束",
  Beta: "测试版",
  "SHACL constraints": "SHACL 约束",
  "About SHACL constraints": "关于 SHACL 约束",
  "Formal data-quality rules for this ontology (required fields, uniqueness, value ranges, references).":
    "此本体的正式数据质量规则（必填字段、唯一性、取值范围、引用）。",
  "Context Ontology Accelerator pre-fills them from your database schema, and Infer adds domain rules using an AI model.":
    "Context Ontology Accelerator 会根据你的数据库 Schema 预先填入这些规则，“推断约束”则使用 AI 模型添加业务领域规则。",
  "Validate compiles the enabled rules and checks the proposal against them; violations are reported before you accept.":
    "“校验”会编译已启用的规则，并据此检查提案；违规项会在你接受之前报告出来。",
  "({count} active)": "（已启用 {count} 条）",
  "Uses an AI model to suggest domain rules the schema can't capture (value ranges, date ordering, allowed status values). Suggestions are tagged LLM to keep or remove.":
    "使用 AI 模型建议 Schema 无法表达的业务领域规则（取值范围、日期先后顺序、允许的状态值）。建议会标注为 LLM，你可以保留或移除。",
  "Infer constraints": "推断约束",
  "Compiles the enabled constraints into SHACL shapes and checks the proposal against them, reporting violations below. Also unlocks Export SHACL.":
    "将已启用的约束编译为 SHACL 形状，并据此检查提案，在下方报告违规项。同时会解锁“导出 SHACL”。",
  Validate: "校验",
  "Downloads the compiled constraints as a standard SHACL Turtle file you can version, share, or run in any SHACL validator. Enabled after you run Validate.":
    "将编译后的约束下载为标准的 SHACL Turtle 文件，你可以对其做版本控制、共享，或在任意 SHACL 校验器中运行。运行“校验”后可用。",
  "Export SHACL": "导出 SHACL",
  "Inferring domain constraints from ontology...":
    "正在根据本体推断业务领域约束…",
  "SHACL validation passed": "SHACL 校验通过",
  "SHACL validation failed": "SHACL 校验失败",
  "No constraint config available. Run a new induction to auto-generate constraints from database schema.":
    "没有可用的约束配置。运行一次新的归纳，即可根据数据库 Schema 自动生成约束。",
  "Per class: enable the rules to enforce.": "按类设置：启用要强制执行的规则。",
  "Badges legend": "徽章图例",
  "About constraint sources and types": "关于约束的来源和类型",
  "DB: from your database schema (NOT NULL, UNIQUE, keys, column types).":
    "DB：来自你的数据库 Schema（NOT NULL、UNIQUE、键、列类型）。",
  "LLM: a domain rule suggested by Infer. Review before trusting.":
    "LLM：由“推断约束”建议的业务领域规则。采信前请先审核。",
  "Custom: a rule you added (natural language or pasted SHACL).":
    "自定义：你添加的规则（自然语言或粘贴的 SHACL）。",
  Types: "类型",
  "required: field must have a value. unique: at most one value per record. reference: must point to a related record. datatype: pins the value's type. positive: value above a minimum.":
    "必填：字段必须有值。唯一：每条记录最多一个值。引用：必须指向一条关联记录。数据类型：限定值的类型。正数：值必须大于最小值。",
  "Enable constraint {name}": "启用约束 {name}",
  "Add custom rule": "添加自定义规则",
  'Natural-language rules are recorded for reviewer context but are not automatically compiled into SHACL. To enforce a rule, express it as a structured constraint above or paste SHACL in "Custom SHACL (advanced)".':
    "自然语言规则会记录下来供审核人参考，但不会自动编译为 SHACL。要强制执行某条规则，请在上方将其表达为结构化约束，或在“自定义 SHACL（高级）”中粘贴 SHACL。",
  "Natural-language constraint rule": "自然语言约束规则",
  "e.g., Every policy must have a premium amount greater than zero":
    "例如：每份保单的保费金额都必须大于零",
  "Custom SHACL (advanced)": "自定义 SHACL（高级）",
  "Paste additional SHACL shapes in Turtle format. These are appended verbatim to the compiled constraints.":
    "以 Turtle 格式粘贴额外的 SHACL 形状。这些内容会原样追加到编译后的约束中。",
  "Custom SHACL shapes (Turtle)": "自定义 SHACL 形状（Turtle）",
  "Proposed classes": "提案中的类",
  "({count} classes)": "（{count} 个类）",
  "Select a class to view its relationships, attributes, and mappings.":
    "选择一个类，查看其关系、特性和映射。",
  "Edit selected": "编辑所选项",
  "About class origin": "关于类的来源",
  "Grounded: matched to a foundational ontology, reusing standard vocabulary.":
    "已对齐：与某个基础本体匹配，复用标准词汇。",
  "Ambiguous: low-confidence match, review before accepting.":
    "不明确：匹配的置信度低，接受前请先审核。",
  "Novel: created fresh, no confident match.":
    "新类：全新创建，没有足够可信的匹配。",
  "Open a class and see its Grounding tab to change the match.":
    "打开某个类，在其“对齐”选项卡中更改匹配。",
  Ambiguous: "不明确",
  Matches: "匹配项",
  "No classes in this proposal.": "此提案中没有类。",
  "Prefixes (shared)": "前缀（共享）",
  "Ungrouped properties": "未分组的属性",
  "Properties whose domain class is not in this proposal.":
    "定义域类不在此提案中的属性。",
  Domain: "定义域",
  Pending: "待处理",
  "Accepting…": "正在接受…",
  Accepted: "已接受",
  "Accept failed": "接受失败",
  Cancelled: "已取消",
  "Proposal updated": "提案已更新",
  "Repair {issues} datatype issue across {names} datatype name":
    "修复 {names} 个数据类型名称中的 {issues} 个数据类型问题",
  "Repair {issues} datatype issue across {names} datatype names":
    "修复 {names} 个数据类型名称中的 {issues} 个数据类型问题",
  "Repair {issues} datatype issues across {names} datatype name":
    "修复 {names} 个数据类型名称中的 {issues} 个数据类型问题",
  "Repair {issues} datatype issues across {names} datatype names":
    "修复 {names} 个数据类型名称中的 {issues} 个数据类型问题",
  "Apply repair": "应用修复",
  "These datatype names use non-standard spelling. Applying the repair rewrites them to the correct XSD datatype in your saved proposal. Your queries already work (the served copy is auto-corrected) — repairing keeps the saved ontology consistent with what gets served.":
    "这些数据类型名称使用了非标准写法。应用修复后，已保存提案中的这些名称会被改写为正确的 XSD 数据类型。你的查询已经可以正常运行（用于提供服务的副本会自动更正）— 修复可让已保存的本体与实际提供服务的内容保持一致。",
  Change: "更改",
  Affected: "影响范围",
  "non-standard capitalization": "非标准大小写",
  "not a valid XSD datatype name": "不是有效的 XSD 数据类型名称",
  "{count} reference": "{count} 处引用",
  "{count} references": "{count} 处引用",
  "Validation {status}…": "校验 {status}…",
  "Running HermiT reasoner + structural metrics + OoPS! (if enabled)":
    "正在运行 HermiT 推理器 + 结构指标 + OoPS!（如已启用）",
  "Validation failed": "校验失败",
  "Validation passed": "校验通过",
  "Validation failed: {count} error": "校验失败：{count} 个错误",
  "Validation failed: {count} errors": "校验失败：{count} 个错误",
  "{errors} error · {warnings} warning · {infos} info":
    "{errors} 个错误 · {warnings} 个警告 · {infos} 条信息",
  "Object props": "对象属性",
  "Datatype props": "数据类型属性",
  "Max depth": "最大深度",
  "Repair {count} datatype issue": "修复 {count} 个数据类型问题",
  "Repair {count} datatype issues": "修复 {count} 个数据类型问题",
  "Failed to parse ontology Turtle": "解析本体 Turtle 失败",
  "Could not apply this edit: the entry's original text was not found in the Turtle (it may have changed since you opened it). Close and re-open the entry, then try again.":
    "无法应用此编辑：在 Turtle 中找不到该条目的原始文本（自你打开后它可能已发生变化）。请关闭并重新打开该条目，然后重试。",
  "Datatype repair failed: {error}": "数据类型修复失败：{error}",
  "Merged into ontology {id}": "已合并到本体 {id}",
  "Accept failed. Re-accept to retry once the cause is resolved.":
    "接受失败。原因解决后，重新接受即可重试。",
  "Accept is still in progress after 5 minutes. The ingest may complete in the background — refresh the page to recheck.":
    "5 分钟后接受操作仍在进行中。摄取可能会在后台完成 — 请刷新页面重新检查。",
  "Could not load proposal": "无法加载提案",
  "Reviewing a proposal": "审核提案",
  "About proposals": "关于提案",
  "A proposal is a draft ontology generated from your data source. It is not live yet.":
    "提案是根据你的数据源生成的本体草稿，尚未生效。",
  "Review and edit the classes, properties, and mappings, then Accept to merge it into this namespace's ontology.":
    "审核并编辑类、属性和映射，然后点击“接受”，将其合并到此数据域的本体中。",
  "Saves your edits (Turtle, R2RML, grounding choices) to the draft without accepting it.":
    "将你的编辑（Turtle、R2RML、对齐选择）保存到草稿，但不接受提案。",
  "Read-only quality checks: reasoner consistency (HermiT), structural metrics, and design pitfalls (OoPS!, if enabled). Doesn't change the proposal.":
    "只读的质量检查：推理器一致性（HermiT）、结构指标和设计陷阱（OoPS!，如已启用）。不会更改提案。",
  "Merges this draft into the namespace's live ontology (graph, search index, storage). Runs in the background; can't be undone here.":
    "将此草稿合并到数据域的正式本体（图、搜索索引、存储）中。在后台运行；此处无法撤销。",
  "Already accepted": "已接受",
  "Accept proposal": "接受提案",
  "Proposal {id}…": "提案 {id}…",
  "Unsaved edits. Click Save changes to upload.":
    "有未保存的编辑。点击“保存更改”以上传。",
  "Choose which edits to save": "选择要保存的编辑",
  "Discard grounding choices": "丢弃对齐选择",
  "Discard Turtle edits": "丢弃 Turtle 编辑",
  "Grounding choices rebuild the ontology, so grounding and Turtle edits must be saved separately.":
    "对齐选择会重建本体，因此对齐和 Turtle 编辑必须分开保存。",
  "Grounding overrides and Turtle edits must be saved separately":
    "对齐覆盖项和 Turtle 编辑必须分开保存",
  "Could not save changes": "无法保存更改",
  "{message} Nothing was saved, so you can retry this save as-is.":
    "{message} 未保存任何内容，你可以原样重试这次保存。",
  "The server refused this save: {message} Retrying unchanged will fail the same way.":
    "服务器拒绝了这次保存：{message} 不做修改直接重试会以同样的方式失败。",
  "This save was rejected as malformed: {message}":
    "这次保存因格式错误被拒绝：{message}",
  "Failed to save proposal changes": "保存提案更改失败",
  Failed: "失败",
  "Previous accept attempt failed": "上一次接受尝试失败",
  "Accepting proposal…": "正在接受提案…",
  "Waiting for embeddings to become searchable in the vector index.":
    "正在等待向量嵌入在向量索引中变为可检索。",
  "Merging into ontology graph (Neptune + AOSS + S3 + embeddings).":
    "正在合并到本体图（Neptune + AOSS + S3 + 向量嵌入）。",
  "Save or discard your edits first": "请先保存或丢弃你的编辑",
  "Accept with unrepaired datatype issues?":
    "数据类型问题尚未修复，仍要接受吗？",
  "Accept anyway": "仍然接受",
  "Repair & accept": "修复并接受",
  "This proposal has {count} datatype reference that uses non-standard spelling. If you accept without repairing, it is stored as-is in your ontology and any downloads (queries still work — the served copy is auto-corrected). Repairing first keeps your saved ontology consistent everywhere.":
    "此提案有 {count} 处数据类型引用使用了非标准写法。如果不修复就接受，它会原样存入你的本体和所有下载文件（查询仍可正常运行 — 用于提供服务的副本会自动更正）。先修复可让已保存的本体在各处保持一致。",
  "This proposal has {count} datatype references that use non-standard spelling. If you accept without repairing, they are stored as-is in your ontology and any downloads (queries still work — the served copy is auto-corrected). Repairing first keeps your saved ontology consistent everywhere.":
    "此提案有 {count} 处数据类型引用使用了非标准写法。如果不修复就接受，它们会原样存入你的本体和所有下载文件（查询仍可正常运行 — 用于提供服务的副本会自动更正）。先修复可让已保存的本体在各处保持一致。",
  "Proposal status": "提案状态",
  "About proposal status": "关于提案状态",
  "Pending: ready to review and edit.": "待处理：可以审核和编辑。",
  "Accepting / Syncing embeddings: merging into the graph and search index (a few minutes).":
    "正在接受 / 正在同步向量嵌入：正在合并到图和搜索索引（需要几分钟）。",
  "Accepted: now part of the live ontology.":
    "已接受：现已成为正式本体的一部分。",
  "Updated: edits saved, not yet accepted.": "已更新：编辑已保存，尚未接受。",
  "Rejected / Cancelled: the draft was discarded.":
    "已拒绝 / 已取消：草稿已被丢弃。",
  "Unstructured Induction": "非结构化归纳",
  "Structured Induction": "结构化归纳",
  "Datasource(s)": "数据源",
  "Lexical Graph": "词汇图谱",
  "Tables / columns": "表 / 列",
  "Novel classes": "新类",
  "Novel vs grounded": "新类与已对齐类",
  "About novel classes": "关于新类",
  "New concepts created because they didn't match any grounding target.":
    "因未匹配到任何对齐目标而新建的概念。",
  "Classes that did match are reused (grounded) and not counted here. The graph colors grounded and novel classes differently.":
    "匹配上的类会被复用（已对齐），不计入此处。图谱中用不同颜色区分已对齐类和新类。",
  "Loading ontology from storage…": "正在从存储加载本体…",
  "Rendering ontology…": "正在渲染本体…",
  "Ontology Turtle isn't valid": "本体 Turtle 无效",
  "{error} The class list and graph won't update until the Turtle parses cleanly.":
    "{error} 在 Turtle 能够正确解析之前，类列表和图谱不会更新。",
  "Proposal graph": "提案图谱",
  "Each cluster is a group of related classes; dashed purple arrows show subclass relationships. Click a class to inspect it, zoom in to read relationship names.":
    "每个簇是一组相关的类；紫色虚线箭头表示子类关系。点击某个类可查看详情，放大后可看清关系名称。",
  "This proposal has {count} classes — too large to render as a graph (hidden above {maximum} for performance). Use the table and Turtle editor below to review and edit.":
    "此提案有 {count} 个类 — 规模过大，无法渲染为图谱（出于性能考虑，超过 {maximum} 个时隐藏）。请使用下方的表格和 Turtle 编辑器进行审核和编辑。",
  "Rebuilding ontology with updated grounding...":
    "正在按更新后的对齐重建本体…",
  "R2RML Mapping": "R2RML 映射",
  "R2RML mapping": "R2RML 映射",
  "About R2RML mapping": "关于 R2RML 映射",
  "Maps each class and property back to its SQL table and columns, so questions about this ontology can be answered by querying the source database.":
    "将每个类和属性映射回对应的 SQL 表和列，这样针对此本体的问题就可以通过查询源数据库来回答。",
  "R2RML Turtle": "R2RML Turtle",
  "Ontology Source (Turtle)": "本体源码（Turtle）",
  "Ontology Turtle": "本体 Turtle",
  "Constraint inference failed": "约束推断失败",
  "Constraint inference timed out. Try again.": "约束推断超时。请重试。",
  "Edit: {name}": "编辑：{name}",
  "Edit Turtle for {name}": "编辑 {name} 的 Turtle",
  "Fetch metadata": "获取元数据",
  "Reads the source schema (tables, columns, types, keys). No row data.":
    "读取数据源的 Schema（表、列、类型、键）。不读取行数据。",
  "Load grounding": "加载对齐目标",
  "Loads your chosen grounding ontologies for comparison. Skipped when no grounding is selected.":
    "加载你选择的对齐目标本体以供比对。未选择对齐目标时会跳过。",
  Embeddings: "向量嵌入",
  "Embeds each table and column to drive the similarity search in the next step.":
    "为每张表和每一列生成嵌入，供下一步的相似度检索使用。",
  "Match concepts": "匹配概念",
  "Matches concepts to the grounding ontologies (Enhanced mode uses an LLM; Standard uses similarity). Unmatched concepts become novel classes.":
    "将概念与对齐目标本体进行匹配（增强模式使用 LLM；标准模式使用相似度）。未匹配的概念会成为新类。",
  "Build OWL": "构建 OWL",
  "Builds the OWL ontology (a class per table, a property per column) plus R2RML mappings back to SQL.":
    "构建 OWL 本体（每张表对应一个类，每一列对应一个属性），以及映射回 SQL 的 R2RML 映射。",
  Persist: "持久化",
  "Saves the ontology as a proposal. Nothing goes live until you accept it.":
    "将本体保存为提案。在你接受之前，不会有任何内容生效。",
  Deterministic: "确定性",
  "AI-inferred": "AI 推断",
  "Auto-detected (PK-sharing)": "自动检测（共享主键）",
  "Close class details": "关闭类详情",
  "Subclass of": "父类",
  Subclasses: "子类",
  "Datatype properties": "数据类型属性",
  "Object properties": "对象属性",
  "Inherited from {name}": "继承自 {name}",
  "Remove this foundational ontology?": "要移除此基础本体吗？",
  "Removing ": "移除 ",
  " deletes its graph triples and vector embeddings from this namespace, so it will no longer be available for grounding. It's a curated reference, so you can re-load it from the catalog afterward if needed.":
    " 会从此数据域中删除其图三元组和向量嵌入，之后它将无法再用于对齐。它是精选的参考本体，如有需要，之后可以从目录重新加载。",
  "Deleting ": "删除 ",
  " permanently removes its classes, properties, graph triples, and vector embeddings from this namespace, so it can no longer ground future inductions and queries using its classes will stop returning results.":
    " 会从此数据域中永久移除其类、属性、图三元组和向量嵌入，之后它将无法再用于后续归纳的对齐，使用其类的查询也将不再返回结果。",
  "It also deletes the proposals tied to it — both those that produced it and any grounded against it. This is generated content and cannot be recovered; re-creating it means re-running induction.":
    "它还会删除与之关联的提案 — 包括生成它的提案和与它对齐的提案。这些是生成的内容，无法恢复；要重新创建，需要重新运行归纳。",
  " permanently removes its graph triples, vector embeddings, and registry entry from this namespace. This is your own content and cannot be recovered.":
    " 会从此数据域中永久移除其图三元组、向量嵌入和登记条目。这是你自己的内容，无法恢复。",
  "{count} proposal awaiting review": "{count} 个提案待审核",
  "{count} proposals awaiting review": "{count} 个提案待审核",
  "Review proposal": "审核提案",
  "New ontology changes have been proposed and are pending your review before they are added to the knowledge graph.":
    "有新的本体变更提案，在添加到知识图谱之前需要你审核。",
  "Suggested inheritance": "建议的继承关系",
  "Looks like {child} could be a subclass of {parent}":
    "{child} 看起来可以是 {parent} 的子类",
  "Auto-detected from PK-sharing — child and parent share the same primary-key column. Confirm to promote to rdfs:subClassOf, reject to leave the FK as a regular has-a relation.":
    "根据主键共享自动检测 — 子类和父类共用同一个主键列。确认则提升为 rdfs:subClassOf，拒绝则将该外键保留为普通的 has-a 关系。",
  Defer: "暂缓",
  "Found {count} similar pending suggestion on {parent}":
    "在 {parent} 上找到 {count} 条类似的待处理建议",
  "Found {count} similar pending suggestions on {parent}":
    "在 {parent} 上找到 {count} 条类似的待处理建议",
  "{children} share the same parent. Apply the same confirm to all?":
    "{children} 共用同一个父类。要对全部应用相同的确认操作吗？",
  "Apply all {count}": "全部应用（{count} 条）",
  "Review individually": "逐个审核",
  "{instances} instances · {properties} properties":
    "{instances} 个实例 · {properties} 个属性",
  "Focus on this class": "聚焦此类",
  "Expand 1 hop": "展开 1 跳",
  "Expand 2 hops": "展开 2 跳",
  "Hide from graph": "从图谱中隐藏",
  "Edge labels": "边标签",
  "Scroll to zoom · Drag to pan · Right-click for options":
    "滚动缩放 · 拖动平移 · 右键单击查看选项",
  "{label} — double-click to expand sub-classes": "{label} — 双击展开子类",
  "Novel class": "新类",
  "Grounded class": "已对齐类",
  "Full screen": "全屏",
  "Exit full screen": "退出全屏",
  "Control Panel": "控制面板",
  "Zoom In": "放大",
  "Zoom Out": "缩小",
  "Fit View": "适应视图",
  "Mini Map": "小地图",
  "Show {count} standalone class": "显示 {count} 个独立类",
  "Show {count} standalone classes": "显示 {count} 个独立类",
  Reject: "拒绝",
  Members: "成员",
  Roles: "角色",
  "Failed to load members: {error}": "加载成员失败：{error}",
  "No platform-level grants yet.": "尚无平台级授权。",
  "Platform members": "平台成员",
  "{count} match": "{count} 个匹配项",
  "Are you sure you want to revoke platform access for {count} principal?":
    "确定要撤销 {count} 个主体的平台访问权限吗？",
  "Are you sure you want to revoke platform access for {count} principals?":
    "确定要撤销 {count} 个主体的平台访问权限吗？",
  "Platform roles": "平台角色",
  "Filter roles": "筛选角色",
  "Find roles": "查找角色",
  "No platform roles defined.": "尚未定义平台角色。",
  "Name may only contain letters, numbers, hyphens, underscores, and dots":
    "名称只能包含字母、数字、连字符、下划线和点",
  "Grant platform access": "授予平台访问权限",
  "Platform role": "平台角色",
  "Select a platform role": "选择平台角色",
  "No platform roles available": "没有可用的平台角色",
  "Failed to load role details.": "加载角色详情失败。",
  "Principal type": "主体类型",
  "Group / Team": "用户组 / 团队",
  "Failed to load your roles": "加载你的角色失败",
  "Loading roles...": "正在加载角色…",
  "Your roles": "你的角色",
  "Roles could not be loaded.": "无法加载角色。",
  "No roles assigned.": "未分配角色。",
  "Namespaces ({count})": "数据域（{count}）",
  "Namespace memberships": "数据域成员身份",
  "No namespace memberships.": "没有数据域成员身份。",
  "Role details": "角色详情",
  "Cedar policy": "Cedar 策略",
  Healthy: "正常",
  "Checking...": "正在检查…",
  Degraded: "降级",
  "Failed to fetch system health": "获取系统健康状态失败",
  "Real-time health status of all backend storage and AI services":
    "所有后端存储和 AI 服务的实时健康状态",
  "Last checked: {time}": "最近检查：{time}",
  "Overall Status": "总体状态",
  "All systems operational": "所有系统运行正常",
  "Checking backend health...": "正在检查后端健康状态…",
  "Unreachable: {error}": "无法访问：{error}",
  "One or more systems degraded": "一个或多个系统处于降级状态",
  "Storage Backends": "存储后端",
  "Sources and metadata table": "数据源和元数据表",
  "GraphRAG knowledge graph (Gremlin/openCypher)":
    "GraphRAG 知识图谱（Gremlin/openCypher）",
  "Vector embeddings collection (AOSS)": "向量嵌入集合（AOSS）",
  "Ontology Induction": "本体归纳",
  "Ontology Graph Store": "本体图存储",
  "Neptune DB — RDF/OWL ontology triples": "Neptune DB — RDF/OWL 本体三元组",
  "Ontology Vector Store": "本体向量存储",
  "OpenSearch — ontology embeddings and semantic search":
    "OpenSearch — 本体向量嵌入和语义检索",
  "Embedding model": "向量嵌入模型",
  "Model gateway — text embedding model for vector generation":
    "模型网关 — 用于生成向量的文本嵌入模型",
  "Description LLM": "描述生成 LLM",
  "Model gateway — LLM for entity descriptions and induction":
    "模型网关 — 用于实体描述和归纳的 LLM",
  "Trace detail": "查询轨迹详情",
  "Trace {requestId}": "查询轨迹 {requestId}",
  "Loading trace for request {id}...": "正在加载请求 {id} 的查询轨迹…",
  unknown: "未知",
  "Back to Playground": "返回演练场",
  "Loading trace...": "正在加载查询轨迹…",
  "Resolution summary": "解析摘要",
  Answer: "回答",
  "Total latency": "总延迟",
  "Tier outcome": "分层结果",
  "Tier {tier} — {label}": "第 {tier} 层（{label}）",
  metric: "指标匹配",
  ontology: "本体",
  knowledge: "知识检索",
  "Request ID": "请求 ID",
  human: "用户",
  Model: "模型",
  "Boundary controls": "边界管控",
  "Cedar: {status}": "Cedar：{status}",
  "SQL Firewall: {status}": "SQL 防火墙：{status}",
  allow: "允许",
  ok: "正常",
  passed: "通过",
  blocked: "已拦截",
  "n/a": "不适用",
  "Compiled artifacts": "编译产物",
  "SPARQL & SQL": "SPARQL 与 SQL",
  "No compiled artifacts for this request.": "此请求没有编译产物。",
  "Every tier the request passed through, with the MCP tool invoked and the per-step latency.":
    "请求经过的每一层，以及所调用的 MCP 工具和每个步骤的延迟。",
  "Tier trace": "分层轨迹",
  Step: "步骤",
  Tier: "层",
  "Tier {tier}": "第 {tier} 层",
  Stage: "阶段",
  Duration: "耗时",
  Detail: "详情",
  Resolved: "已解析",
  Denied: "已拒绝",
  " (confidence {confidence})": "（置信度 {confidence}）",
  " (truncated)": "（已截断）",
  " ({count} suppressed by SQL Firewall)": "（SQL 防火墙屏蔽了 {count} 行）",
  "Abandoned — {reason}.": "已放弃 — {reason}。",
  "Access authorized for {principal} (no row/column restrictions).":
    "{principal} 的访问鉴权通过（无行/列限制）。",
  "Access denied for principal {principal}.": "主体 {principal} 的访问被拒绝。",
  "Ad Hoc Query": "即席查询",
  "Add table": "添加表",
  "Add value": "添加值",
  "Add {label}": "添加{label}",
  entries: "条目",
  classes: "类",
  topics: "主题",
  tables: "表",
  "Added {count} {items}.": "已添加 {count} 个{items}。",
  "{count} skipped. {reasons}": "已跳过 {count} 项。{reasons}",
  "{count} skipped. {reasons} And {remaining} other problem.":
    "已跳过 {count} 项。{reasons} 另有 {remaining} 个其他问题。",
  "{count} skipped. {reasons} And {remaining} other problems.":
    "已跳过 {count} 项。{reasons} 另有 {remaining} 个其他问题。",
  "Agentic Final Semantic Search": "Agent 最终语义检索",
  "Agentic Retrieval Stop": "Agent 检索结束",
  "Agentic Session Start": "Agent 会话开始",
  "Agentic Working Answer": "Agent 回答草稿",
  "An unexpected error occurred while rendering this page.":
    "渲染此页面时发生意外错误。",
  "Answer Stability": "回答稳定性",
  "Ask a question against the governed surface...": "针对受治理的数据提问…",
  "Assemble ontology context": "组装本体上下文",
  "Assemble response": "组装回答",
  "Assembling response": "正在组装回答",
  "Authenticating with the configured Identity Provider...":
    "正在通过已配置的身份源进行身份验证…",
  "Authentication failed. Redirecting...": "身份验证失败。正在重定向…",
  "Authentication successful. Redirecting...": "身份验证成功。正在重定向…",
  Authorize: "鉴权",
  "Authorized.": "鉴权通过。",
  "Breaking down the question": "正在分解问题",
  "Catalog Context": "目录上下文",
  "Catalog context": "目录上下文",
  "Catalog context loaded.": "目录上下文已加载。",
  "Cedar authorize": "Cedar 鉴权",
  "Checked metric catalog.": "已检查指标目录。",
  "Checking answer stability": "正在检查回答稳定性",
  "Checking stop signals": "正在检查停止信号",
  "Choosing the next tool": "正在选择下一个工具",
  "Confidence too low, continuing": "置信度过低，继续检索",
  "Chose {strategy}.": "已选定 {strategy}。",
  "Context Ontology Accelerator": "Context Ontology Accelerator",
  "Copy answer": "复制回答",
  Decompose: "分解",
  "Denied columns for row {row}": "第 {row} 行拒绝的列",
  "Dialect={dialect}": "方言={dialect}",
  "Discovering relationships": "正在发现关系",
  "Document chunks retrieved.": "已检索到文档分块。",
  "Drafting an answer": "正在起草回答",
  Embed: "生成嵌入",
  "Embed query": "嵌入查询",
  "Embedded query ({count} dimensions).": "已嵌入查询（{count} 维）。",
  "Embedding failed: {error}": "生成嵌入失败：{error}",
  "Embedding query": "正在嵌入查询",
  // A follow-up in a conversation (serve steps session.context, query.rewrite)
  "Reading earlier turns": "正在读取上文",
  "Earlier turns of the session": "会话上文",
  Context: "上文",
  "Restating the follow-up": "正在补全追问",
  "Follow-up restated": "追问改写",
  Rewrite: "改写",
  "Read as: {question}": "已按上文理解为：{question}",
  "{count} earlier turn of this conversation was read.":
    "已读取本次对话的前 {count} 轮。",
  "{count} earlier turns of this conversation were read.":
    "已读取本次对话的前 {count} 轮。",
  "Restated as: {question}": "改写为：{question}",
  "Not restated; the question was answered as asked.": "未改写，按原问题作答。",
  Empty: "空",
  Execute: "执行",
  "Execute SQL": "执行 SQL",
  "Execute SQL via VKG": "通过 VKG 执行 SQL",
  "Execute metric query": "执行指标查询",
  "Execution plan": "执行计划",
  "Exploration Branch": "探索分支",
  "Failed to render response": "回答渲染失败",
  Field: "字段",
  "Final knowledge-base sweep": "最后一轮知识库检索",
  "Finishing a sub-question": "正在结束子问题",
  "Finishing retrieval": "正在结束检索",
  Firewall: "防火墙",
  "Focusing the graph traversal": "正在收窄图谱遍历范围",
  "Following up a lead": "正在追查线索",
  "Generate SPARQL": "生成 SPARQL",
  "Generate SQL": "生成 SQL",
  "Generated {count} tokens.": "已生成 {count} 个 token。",
  "Generating SQL": "正在生成 SQL",
  "Graph Traverse": "图谱遍历",
  "Graph context": "图谱上下文",
  "Graph traversal": "图谱遍历",
  "Graph traversed.": "已遍历图谱。",
  "Intent routed.": "已完成意图路由。",
  "Knowledge base searched.": "已搜索知识库。",
  Latency: "延迟",
  "Lexical Baseline Retrieve": "词汇基线检索",
  "Lexical retrieval": "词汇检索",
  "Lexical retrieval failed: {reason}.": "词汇检索失败：{reason}。",
  "Llm Synthesize": "LLM 合成",
  "Loading ontology": "正在加载本体",
  "Loading ontology context": "正在加载本体上下文",
  "Match metric": "匹配指标",
  'Matched {metric} but "{qualifier}" can\'t be applied to it; routing to structured query.':
    "已匹配 {metric}，但“{qualifier}”无法应用于该指标；路由到结构化查询。",
  "Metric Match": "指标匹配",
  "NL → SPARQL with confidence {confidence}.":
    "NL → SPARQL，置信度 {confidence}。",
  "NL→SQL skipped ({reason}); falling back to VKG.":
    "已跳过 NL→SQL（{reason}）；回退到 VKG。",
  "NL→SQL strategy abandoned.": "已放弃 NL→SQL 方案。",
  "NL→SQL strategy failed": "NL→SQL 方案失败",
  "Next Step Select": "下一步选择",
  "No Progress Step": "无进展步骤",
  "No column restrictions. Add a table to deny specific columns.":
    "没有列限制。添加表以拒绝特定列。",
  "No documents retrieved — the graph store timed out.":
    "未检索到文档 — 图存储超时。",
  "No documents retrieved — {reason}.": "未检索到文档 — {reason}。",
  "No matching metric; routing to structured query.":
    "没有匹配的指标；路由到结构化查询。",
  "Ontology Edge Filter": "本体边筛选",
  "Ontology Resolved": "本体已解析",
  "Ontology context loaded.": "本体上下文已加载。",
  "Ontop could not translate SPARQL to SQL.":
    "Ontop 无法将 SPARQL 转换为 SQL。",
  "Ontop could not translate SPARQL to SQL: {reason}.":
    "Ontop 无法将 SPARQL 转换为 SQL：{reason}。",
  "Ontop could not translate the SPARQL to SQL":
    "Ontop 无法将 SPARQL 转换为 SQL",
  "Open full trace": "打开完整查询轨迹",
  Other: "其他",
  "Parallel retrieval": "并行检索",
  "Parallel retrieval complete.": "并行检索已完成。",
  "Parallel retrieval.": "并行检索。",
  "Parsed clean.": "语法解析无误。",
  "Passed.": "通过。",
  "Planning approach": "正在规划方法",
  "Present Edges Discovered": "已发现现有边",
  "Processing trace ({count} step)": "处理轨迹（{count} 个步骤）",
  "Processing trace ({count} steps)": "处理轨迹（{count} 个步骤）",
  Query: "查询",
  "Query embedded.": "已嵌入查询。",
  "Query executed.": "已执行查询。",
  "Question matched {count} metric, so it is ambiguous for the single-metric path; routing to structured query.":
    "问题匹配到 {count} 个指标，对单指标路径而言存在歧义；路由到结构化查询。",
  "Question matched {count} metrics, so it is ambiguous for the single-metric path; routing to structured query.":
    "问题匹配到 {count} 个指标，对单指标路径而言存在歧义；路由到结构化查询。",
  "Relevance: {score}%": "相关度：{score}%",
  "Reload page": "重新加载页面",
  Resolution: "解析",
  "Resolved to {metric} ({source}, confidence {confidence}).":
    "已解析为 {metric}（{source}，置信度 {confidence}）。",
  "Resolving query": "正在解析查询",
  "Resolving query · {step}": "正在解析查询 · {step}",
  "Response Assemble": "回答组装",
  "Response synthesized.": "已合成回答。",
  Retried: "已重试",
  Retrieve: "检索",
  "Retrieved {count} document chunk(s) via {strategy}.":
    "已通过 {strategy} 检索到 {count} 个文档分块。",
  "Retrieved {count} document chunk(s).": "已检索到 {count} 个文档分块。",
  "Retry SPARQL translation": "重试 SPARQL 转换",
  "Retry attempted.": "已尝试重试。",
  "Retry failed — {reason}.": "重试失败 — {reason}。",
  Retrying: "正在重试",
  "Retrying translation": "正在重试转换",
  "Returned no rows with low confidence{confidence} — trying another approach.":
    "未返回任何行且置信度较低{confidence} — 尝试其他方法。",
  "Route intent": "意图路由",
  "Routing query": "正在路由查询",
  "Run query": "运行查询",
  "Running a custom query": "正在运行自定义查询",
  "Running knowledge graph query": "正在运行知识图谱查询",
  "Running query": "正在运行查询",
  "SPARQL generated.": "已生成 SPARQL。",
  "SQL Firewall": "SQL 防火墙",
  "SQL firewall blocked the query — {reason}.":
    "SQL 防火墙拦截了查询 — {reason}。",
  "SQL firewall blocked the query.": "SQL 防火墙拦截了查询。",
  "SQL firewall passed — query is a safe read-only SELECT.":
    "SQL 防火墙检查通过 — 查询是安全的只读 SELECT。",
  "SQL firewall passed.": "SQL 防火墙检查通过。",
  // What a step's row says without a detail when the step was refused or
  // failed (format-step-detail.ts): never the sentence of a step that passed.
  "Access denied.": "访问被拒绝。",
  "The access check failed.": "鉴权检查失败。",
  "Query execution failed.": "查询执行失败。",
  "Metric catalog check failed.": "指标目录检查失败。",
  "Query embedding failed.": "生成查询嵌入失败。",
  "Ontology context could not be loaded.": "无法加载本体上下文。",
  "SPARQL generation failed.": "生成 SPARQL 失败。",
  "Validation failed.": "校验失败。",
  "SQL generation failed.": "生成 SQL 失败。",
  "SQL candidates could not be compared.": "无法比较 SQL 候选。",
  "Knowledge base search failed.": "知识库搜索失败。",
  "Graph traversal failed.": "图谱遍历失败。",
  "Response synthesis failed.": "合成回答失败。",
  "Parallel retrieval failed.": "并行检索失败。",
  "No documents retrieved.": "未检索到文档。",
  "Catalog context could not be loaded.": "无法加载目录上下文。",
  "Retry failed.": "重试失败。",
  "Graph ontology context could not be loaded.": "无法加载图本体上下文。",
  "SPARQL firewall blocked the query.": "SPARQL 防火墙拦截了查询。",
  "Graph query failed.": "图查询失败。",
  "No strategy selected.": "未选定方案。",
  "Intent routing failed.": "意图路由失败。",
  "SQL generated ({details}).": "已生成 SQL（{details}）。",
  "SQL generated.": "已生成 SQL。",
  "Searching knowledge base": "正在搜索知识库",
  "Searching knowledge sources": "正在搜索知识来源",
  "Searching metric catalog": "正在搜索指标目录",
  Select: "选择",
  "Select a response to view its rationale.": "选择一条回答以查看其推理依据。",
  "Selecting applicable tools": "正在选择适用的工具",
  "Show less": "收起",
  "Show more": "展开",
  "Show trace": "显示查询轨迹",
  "Showing {shown} of {total} rows": "显示 {total} 行中的 {shown} 行",
  "Something went wrong": "出现了问题",
  "Sql Authorize": "SQL 鉴权",
  "Sql Execute": "SQL 执行",
  "Sql Failed": "SQL 失败",
  "Sql Vote": "SQL 投票",
  "Vote across SQL candidates": "对 SQL 候选投票",
  "{votes} of {k} SQL candidates agreed on the result.":
    "{k} 个 SQL 候选中有 {votes} 个结果一致。",
  "Vote skipped: not enough time left before the deadline.":
    "已跳过投票：距离截止时间所剩时间不足。",
  "SQL candidates compared.": "已比较 SQL 候选。",
  "Sql Firewall": "SQL 防火墙",
  "Sql Generate": "SQL 生成",
  "Strategy Selected": "已选定方案",
  "Strategy abandoned; trying another approach.":
    "已放弃该方案；尝试其他方法。",
  "Strategy selected": "已选定方案",
  "Strategy selected.": "已选定方案。",
  "Stop Signals": "停止信号",
  "Subquestion Start": "子问题开始",
  "Subquestion Stop": "子问题结束",
  "Sufficiency Confidence Hold": "置信度不足暂缓",
  "Supporting content ({count})": "佐证内容（{count}）",
  Synthesize: "合成",
  "Synthesize response": "合成回答",
  "Synthesizing answer": "正在合成回答",
  "Table name for row {row}": "第 {row} 行的表名",
  "Tables: {tables}": "表：{tables}",
  "The SPARQL the LLM emitted (Tier 2) and the SQL {engine} executed.":
    "LLM 生成的 SPARQL（第 2 层），以及实际执行的 SQL（执行方：{engine}）。",
  "The SPARQL the LLM emitted (Tier 2), executed directly against the graph.":
    "LLM 生成的 SPARQL（第 2 层），直接在图上执行。",
  "The SQL {engine} executed.": "实际执行的 SQL（执行方：{engine}）。",
  "Thinking...": "正在思考…",
  "Tier 1 — Metric Match": "第 1 层（指标匹配）",
  "Tier 2 — Structured Query": "第 2 层（结构化查询）",
  "Tier 2 — Structured Query ({strategies})":
    "第 2 层（结构化查询）— {strategies}",
  "Tier 2.5 — Structured Query": "第 2.5 层（结构化查询）",
  "Tier 3 — Knowledge Retrieval": "第 3 层（知识检索）",
  "Timed out": "超时",
  "Tool: {tool}": "工具：{tool}",
  "Tools Gated": "工具筛选",
  "Trace step: {step}": "轨迹步骤：{step}",
  "Translate SPARQL → SQL": "SPARQL → SQL 转换",
  "Translated SPARQL to SQL.": "已将 SPARQL 转换为 SQL。",
  "Translated to SQL ({details}).": "已转换为 SQL（{details}）。",
  "Translating SPARQL to SQL": "正在将 SPARQL 转换为 SQL",
  "Translating to SPARQL": "正在转换为 SPARQL",
  "Traversing knowledge graph": "正在遍历知识图谱",
  "Try one of the sample prompts below, or type your own question.":
    "试试下面的示例问题，或输入你自己的问题。",
  "Trying a different approach": "正在尝试其他方法",
  "Unknown source": "未知来源",
  "VKG strategy abandoned.": "已放弃 VKG 方案。",
  "VKG strategy failed": "VKG 方案失败",
  "Validate SPARQL": "校验 SPARQL",
  "Validating query": "正在校验查询",
  "Validation error": "校验错误",
  "Validation error: {error}": "校验错误：{error}",
  "Vector Search": "向量检索",
  "Vector search": "向量检索",
  "Vkg Authorize": "VKG 鉴权",
  "Vkg Compile": "VKG 编译",
  "Vkg Context": "VKG 上下文",
  "Vkg Execute": "VKG 执行",
  "Vkg Failed": "VKG 失败",
  "Vkg Firewall": "VKG 防火墙",
  "Vkg Retry": "VKG 重试",
  "Vkg Translate": "VKG 转换",
  "Vkg Validate": "VKG 校验",
  "Working on a sub-question": "正在处理子问题",
  "Zero compute consumed. Boundary checks: namespace regex, query length, character allowlist.":
    "未消耗任何计算资源。边界检查：数据域正则表达式、查询长度、字符允许名单。",
  "a metric": "某个指标",
  "assistant message": "助手消息",
  "confidence {confidence}": "置信度 {confidence}",
  "dialect {dialect}": "方言 {dialect}",
  exact: "精确",
  "firewall check failed": "防火墙检查失败",
  "generated SQL was not a safe SELECT": "生成的 SQL 不是安全的 SELECT",
  "no matching tables found": "未找到匹配的表",
  "query execution failed": "查询执行失败",
  "tables: {tables}": "表：{tables}",
  "the JDBC engine": "JDBC 引擎",
  "the generated SQL was not a safe read-only SELECT":
    "生成的 SQL 不是安全的只读 SELECT",
  "the graph store did not respond in time": "图存储未及时响应",
  "the model returned no SQL": "模型未返回 SQL",
  "the query engine": "查询引擎",
  "the request timed out": "请求超时",
  "the search backend was unavailable": "搜索后端不可用",
  "user message": "用户消息",
  "{classes} classes, {properties} properties pulled from the published ontology.":
    "从已发布的本体中取得 {classes} 个类、{properties} 个属性。",
  "{count} chunks retrieved.": "检索到 {count} 个分块。",
  "{count} entities found.": "找到 {count} 个实体。",
  "{count} items retrieved.": "检索到 {count} 项。",
  "{count} items.": "{count} 项。",
  "{count} source cited": "引用了 {count} 个来源",
  "{count} sources cited": "引用了 {count} 个来源",
  "{count} sources in parallel": "并行检索 {count} 个来源",
  "{count} sources in parallel.": "并行检索 {count} 个来源。",
  "{duration} wall": "实际耗时 {duration}",
  "{duration}ms": "{duration}ms",
  "{duration}ms wall": "实际耗时 {duration}ms",
  "{input} → {output} tokens.": "{input} → {output} 个 token。",
  "{items}, +{count} more": "{items}，另有 {count} 项",
  "{label}: {status}": "{label}：{status}",
  "{rows} row(s) returned from {tables}.": "从 {tables} 返回 {rows} 行。",
  "{rows} row(s) returned.": "返回 {rows} 行。",
  "~{duration} saved by running in parallel": "并行执行节省约 {duration}",
  "More info": "更多信息",
  "runtime-config.json must have region, authority, and clientId.":
    "runtime-config.json 必须包含 region、authority 和 clientId。",
  "No runtime-config.json detected": "未检测到 runtime-config.json",
  "An unexpected error occurred.": "发生意外错误。",
  "Unavailable — the namespace could not be loaded. Reload the page to retrieve it.":
    "不可用 — 无法加载数据域。请重新加载页面以重新获取。",
  "Unavailable — this namespace carries no External ID, so the role's trust policy cannot be bound to it. Report this to the operator of this deployment.":
    "不可用 — 此数据域没有外部 ID，因此角色的信任策略无法与其绑定。请将此情况报告给此部署的运维人员。",
  "this deployment's resource prefix followed by '{segment}'":
    "此部署的资源前缀后接“{segment}”",
  "Optional. For a Glue catalog in another account, the IAM role Context Ontology Accelerator assumes to read catalog metadata. Its name must start with {prefix}, and its trust policy must require the External ID below.":
    "可选。如果 Glue 目录位于另一个账户，这是 Context Ontology Accelerator 为读取目录元数据而代入的 IAM 角色。其名称必须以 {prefix} 开头，且信任策略必须要求提供下方的外部 ID。",
  "Optional. For a credential secret in another account, the IAM role Context Ontology Accelerator assumes to read it. Its name must start with {prefix}, and its trust policy must require the External ID below.":
    "可选。如果凭证密钥位于另一个账户，这是 Context Ontology Accelerator 为读取该密钥而代入的 IAM 角色。其名称必须以 {prefix} 开头，且信任策略必须要求提供下方的外部 ID。",
  "Enrichment progress": "补全进度",
  "{processed} of {total} tables processed":
    "共 {total} 张表，已处理 {processed} 张",
  "Tables already reviewed count as processed without being regenerated.":
    "已审核的表计为已处理，不会重新生成。",
  "A filter had no effect on the last scan": "某项筛选在上次扫描中未起作用",
  "The last scan could not read some keys from the database":
    "上次扫描没能从数据库读出一部分主键或外键",
  "Schema {schema}: the primary keys and the foreign keys were not read.":
    "schema {schema}：主键和外键都没有读出来。",
  "Schema {schema}: the primary keys were not read.":
    "schema {schema}：主键没有读出来。",
  "Schema {schema}: the foreign keys were not read.":
    "schema {schema}：外键没有读出来。",
  "The keys shown for the tables of these schemas do not come from the database: they are inferred, or missing. Check them on each table before you approve, or fix the cause and re-scan.":
    "这些 schema 里的表现在显示的键不是从数据库读的：是推断出来的，或者没有。批准之前到每张表上核对，或者排除原因后重新扫描。",
  "Failed to load tables": "加载表失败",
  "The table list could not be retrieved.": "无法获取表列表。",
  "The list below is partial.": "下方列表仅包含部分内容。",
  "{count} relationship pending review": "{count} 个关系待审核",
  "{count} relationships pending review": "{count} 个关系待审核",
  "Still loading tables — the list below is incomplete.":
    "仍在加载表 — 下方列表尚不完整。",
  Trigger: "触发方式",
  "Automatically re-scan this source on a recurring cadence to pick up upstream schema changes. Unchanged tables keep their enrichment and review status.":
    "按固定周期自动重新扫描此数据源，以获取上游的 Schema 变更。未变更的表会保留其补全结果和审核状态。",
  "Automatic rescans": "自动重新扫描",
  "Rescan schedule saved.": "重新扫描计划已保存。",
  "Enable scheduled rescans": "启用定时重新扫描",
  "Schedule expression": "计划表达式",
  "EventBridge expression, e.g. rate(1 day) or cron(0 3 * * ? *).":
    "EventBridge 表达式，例如 rate(1 day) 或 cron(0 3 * * ? *)。",
  Timezone: "时区",
  "IANA timezone for cron evaluation (e.g. America/New_York).":
    "用于计算 cron 的 IANA 时区（例如 America/New_York）。",
  "Save schedule": "保存计划",
  "Could not change event-driven rescans": "无法更改事件驱动的重新扫描",
  "Event-driven rescans": "事件驱动的重新扫描",
  "Re-scan automatically when this source's Glue Data Catalog changes (new/changed tables). Bursts are coalesced.":
    "当此数据源的 Glue Data Catalog 发生变更（新增或更改表）时自动重新扫描。短时间内的连续变更会合并处理。",
  "Re-scan on Glue catalog changes": "Glue 目录变更时重新扫描",
  "Press Enter to add. Pre-filled terms may be AI-generated; saving replaces the whole list.":
    "按 Enter 添加。预填的词条可能由 AI 生成；保存会替换整个列表。",
  "Clear all synonyms": "清除全部同义词",
  "Clear all": "全部清除",
  "Graph evidence": "图谱证据",
  "A re-scanned source has an out-of-date induction":
    "某个重新扫描过的数据源的归纳已过期",
  "Re-scanned and re-approved since their last induction:":
    "以下数据源自上次归纳以来已重新扫描并重新批准：",
  ". That induction no longer matches the current source.":
    "。该归纳已与当前数据源不一致。",
  "Right now, re-inducing only merges into the existing ontology (append-only): it won't remove tables dropped at the source and can duplicate edited labels. For a clean rebuild today, delete the affected induction below and induce again. Editing an induction in place isn't available yet.":
    "目前，重新归纳只会合并到现有本体中（仅追加）：不会移除已在数据源中删除的表，并且可能使编辑过的标签出现重复。如需现在就干净地重建，请删除下方受影响的归纳，然后重新归纳。暂不支持直接编辑已有的归纳。",
  "A pending induction predates a re-scan":
    "有一项待处理的归纳发生在重新扫描之前",
  "You have a pending induction for:": "你有针对以下数据源的待处理归纳：",
  ". The source was re-scanned and re-approved after you triggered that induction.":
    "。在你触发该归纳之后，该数据源已重新扫描并重新批准。",
  "The pending proposal was built on the older source, so accepting it won't include the re-scan's changes. Re-run the induction on the current source, then accept the new proposal.":
    "待处理的提案基于较旧的数据源生成，因此接受它不会包含重新扫描带来的变更。请在当前数据源上重新运行归纳，然后接受新的提案。",
  // RDF_SPARQL graph sources (NL→SPARQL strategy).
  "Blocked — {reason}": "已拦截 — {reason}",
  "Graph query failed — {reason}": "图查询失败 — {reason}",
  "Graph ontology context loaded.": "已加载图本体上下文。",
  "SPARQL firewall passed.": "SPARQL 防火墙检查通过。",
  "Graph query executed.": "已执行图查询。",
  "Passed; capped at {limit} rows.": "已通过；上限为 {limit} 行。",
  "Returned {rows} row(s) from source {source}.":
    "从数据源 {source} 返回 {rows} 行。",
  "Returned {rows} row(s).": "返回 {rows} 行。",
  "NL→SPARQL strategy abandoned.": "已放弃 NL→SPARQL 方案。",
  "Loading graph ontology context": "正在加载图本体上下文",
  "Checking query safety": "正在检查查询安全性",
  "Querying the graph": "正在查询图",
  "Assemble graph ontology context": "组装图本体上下文",
  "SPARQL Firewall": "SPARQL 防火墙",
  "Execute SPARQL on graph": "在图上执行 SPARQL",
  "NL→SPARQL strategy failed": "NL→SPARQL 方案失败",
  "Graph database (SPARQL)": "图数据库（SPARQL）",
  "Graph (SPARQL)": "图（SPARQL）",
  "Re-verify": "重新验证",
  "Verification history": "验证历史",
  "Reachability check failed": "可达性检查失败",
  "The endpoint could not be reached. Use Re-verify to try again.":
    "无法访问该端点。请使用“重新验证”重试。",
  "Endpoint verified": "端点已验证",
  "Graph sources are off": "图数据源已关闭",
  "Graph sources are turned off in this deployment, so questions are not answered from this source. You can still view or delete it.":
    "此部署已关闭图数据源，因此不会从此数据源回答问题。你仍可以查看或删除它。",
  'The graph endpoint is reachable. Questions are answered from it once an imported ontology names this source on its classes with coa_import:dataSourceName "{name}".':
    '图端点可访问。当某个导入的本体在其类上用 coa_import:dataSourceName "{name}" 指定此数据源后，就会从它回答问题。',
  "The SPARQL endpoint is reachable and authorized.":
    "SPARQL 端点可访问，且已获准调用。",
  "Checking endpoint": "正在检查端点",
  "Verifying that the SPARQL endpoint is reachable.":
    "正在验证 SPARQL 端点是否可访问。",
  "no imported ontology links a class to this namespace's graph source":
    "没有导入的本体将类关联到此数据域的图数据源",
  "no verified graph source could be resolved for the matched classes":
    "无法为匹配到的类解析出已验证的图数据源",
  "the graph source's engine is not supported": "不支持该图数据源的引擎",
  "the generated SPARQL was rejected as unsafe":
    "生成的 SPARQL 因不安全而被拒绝",
  "the graph endpoint returned an error": "图端点返回了错误",
  "(default graph)": "（默认图）",
  "(deployment region)": "（部署区域）",
  "- optional": "- 可选",
  "Answered from": "回答来源",
  "Graph endpoint": "图端点",
  "Last verified": "最近验证",
  "Must be a port number between 1 and 65535.":
    "必须是 1 到 65535 之间的端口号。",
  "Must be an AWS region code, e.g. cn-northwest-1.":
    "必须是 AWS 区域代码，例如 cn-northwest-1。",
  "Named graph": "命名图",
  "SPARQL Firewall: {status}": "SPARQL 防火墙：{status}",
  "SPARQL endpoint": "SPARQL 端点",
  "SPARQL endpoint is required.": "SPARQL 端点为必填项。",
  "A unique name for this source within the namespace. Ontology classes refer to it by this name (coa_import:dataSourceName).":
    "此数据源在数据域内的唯一名称。本体中的类通过此名称引用它（coa_import:dataSourceName）。",
  "Connect an RDF graph (Amazon Neptune) queried natively with SPARQL. There is no schema scan: registration checks the endpoint is reachable, and the classes come from an ontology you import that names this source.":
    "连接一个以 SPARQL 原生查询的 RDF 图（Amazon Neptune）。不进行 Schema 扫描：登记时会检查端点是否可访问，类则来自你导入的、指定了此数据源的本体。",
  "Context Ontology Accelerator checks the endpoint is reachable and that it may call it. The source then becomes Approved (or Scan failed, with the reason). To answer questions from it, import an ontology whose classes name this source with coa_import:dataSourceName.":
    "Context Ontology Accelerator 会检查端点是否可访问，以及自身是否有权调用它。随后数据源会变为“已批准”（或“扫描失败”，并附原因）。要从它回答问题，请导入一个其类用 coa_import:dataSourceName 指定此数据源的本体。",
  "Defaults to {port}. The deployed network rules allow only port {port}; an endpoint on any other port will fail its reachability check unless the deployment opens that port.":
    "默认为 {port}。已部署的网络规则只允许端口 {port}；使用其他端口的端点无法通过可达性检查，除非部署开放该端口。",
  "IAM (SigV4) with this deployment's roles — there is no username, password or secret. The cluster must have IAM authentication enabled and be in this AWS account.":
    "使用此部署的角色进行 IAM（SigV4）身份验证 — 没有用户名、密码或密钥。集群必须启用 IAM 身份验证，并且位于此 AWS 账户中。",
  "Must be a host (db.cluster-x.cn-northwest-1.neptune.amazonaws.com.cn) or an https:// URL with optional port and path.":
    "必须是主机（db.cluster-x.cn-northwest-1.neptune.amazonaws.com.cn）或 https:// URL，可带端口和路径。",
  "Point at the graph's SPARQL endpoint. No schema is scanned — import an ontology that names this source afterwards.":
    "指向图的 SPARQL 端点。不会扫描 Schema — 之后请导入一个指定了此数据源的本体。",
  "Region used to sign requests. Leave blank for this deployment's region.":
    "用于对请求签名的区域。留空则使用此部署所在的区域。",
  "The SPARQL store. Amazon Neptune is the only engine this release supports.":
    "SPARQL 存储。此版本仅支持 Amazon Neptune 这一种引擎。",
  "The cluster endpoint holding the instance data. Queries run directly against it, signed with SigV4.":
    "存放实例数据的集群端点。查询直接对它执行，并使用 SigV4 签名。",
  "The named graph holding this source's data. When set, every query is confined to it; leave blank if the data is in the default graph.":
    "存放此数据源数据的命名图。设置后，所有查询都限定在该图内；如果数据位于默认图中，请留空。",
  "only read-only queries are allowed": "只允许只读查询",
  "the query could not be checked safely": "无法安全地检查该查询",
  "the query reached outside the source's graph": "查询超出了数据源的图范围",
  "the result could not be bounded": "无法为结果设置上限",
  'Must be an absolute http(s) IRI without spaces or any of < > " { } | \\ ^ `.':
    '必须是绝对的 http(s) IRI，不含空格以及 < > " { } | \\ ^ ` 中的任何字符。',
  "Business vocabulary ({count})": "业务词汇（{count}）",
  "Business vocabulary": "业务词汇",
  "Edits apply to this proposal only. A re-induction builds its labels and variants from the source metadata again, so add lasting synonyms there.":
    "编辑仅对此提案生效。重新归纳时会根据数据源元数据重新生成标签和变体，因此需要长期保留的同义词请添加到数据源元数据中。",
  "Apply the changes above before editing the vocabulary.":
    "编辑词汇前，请先应用上方的更改。",
  "Vocabulary review is unavailable": "词汇审核不可用",
  "The vocabulary could not be parsed": "无法解析词汇",
  "The vocabulary edit failed": "词汇编辑失败",
  "The edit could not be applied": "无法应用此编辑",
  Concept: "概念",
  Resource: "资源",
  "Preferred labels": "首选标签",
  Variants: "变体",
  "No variants": "无变体",
  "Edit preferred label {label}": "编辑首选标签 {label}",
  "Add language": "添加语言",
  "Add language to {term}": "为 {term} 添加语言",
  "Make preferred": "设为首选",
  "Make preferred {label}": "将 {label} 设为首选",
  "Reject variant {label}": "拒绝变体 {label}",
  "Add variant": "添加变体",
  "Add variant to {term}": "为 {term} 添加变体",
  "Language tag": "语言标签",
  "Use a BCP 47 tag such as ja or en. Leave blank for an untagged label.":
    "使用 BCP 47 标签，例如 zh 或 en。留空则该标签不带语言标签。",
  "The proposal changed while this dialog was open. Close it and try again.":
    "此对话框打开期间提案已发生变更。请关闭后重试。",
  "Failed to parse Turtle document: {detail}": "解析 Turtle 文档失败：{detail}",
  "Failed to write Turtle document: {detail}": "写入 Turtle 文档失败：{detail}",
  "This concept already has that preferred label": "此概念已有该首选标签",
  "This concept already has that variant": "此概念已有该变体",
  "The Turtle writer did not produce a result": "Turtle 写入器未生成结果",
  "A vocabulary label must not be blank": "词汇标签不能为空",
  "A vocabulary label must not contain unsafe invisible formatting controls":
    "词汇标签不能包含不安全的不可见格式控制字符",
  "A vocabulary label must not exceed {maximum} characters":
    "词汇标签不能超过 {maximum} 个字符",
  '"{language}" is not a valid language tag': "“{language}”不是有效的语言标签",
  'This concept already has a preferred label for language "{language}"':
    "此概念已有语言“{language}”的首选标签",
  "This concept already has an untagged preferred label":
    "此概念已有一个不带语言标签的首选标签",
  "A preferred label cannot also be added as a variant":
    "首选标签不能同时添加为变体",
  // Query history (pages QueryHistory, QueryTraceDetail; components/TraceTimeline).
  "Query history": "查询历史",
  "Query detail": "查询详情",
  "Query {requestId}": "查询 {requestId}",
  "Open in query history": "在查询历史中打开",
  "Back to query history": "返回查询历史",
  "Queries answered for namespace {name}, newest first.":
    "数据域 {name} 中已回答的查询，按时间从新到旧排列。",
  Queries: "查询",
  "Loading queries": "正在加载查询",
  "Loading query {id}...": "正在加载查询 {id}…",
  "Time range": "时间范围",
  "Time (local)": "时间（本地）",
  "Checking your access": "正在检查你的访问权限",
  "Filter by a time range": "按时间范围筛选",
  "Choose a start that is not after the end.":
    "请选择不晚于结束时间的开始时间。",
  Entry: "入口",
  "Answered by": "回答方式",
  "Asked by": "提问者",
  "Service identity": "服务身份",
  "Calling agent (self-reported)": "调用方 Agent（调用方自报）",
  "Caller's conversation": "调用方的对话",
  "Caller's turn": "调用方的轮次",
  "Total time": "总耗时",
  "Question contains": "问题包含",
  "Matches part of the question as typed, ignoring case.":
    "按输入内容匹配问题的一部分，不区分大小写。",
  "Enter at most {max} characters.": "最多输入 {max} 个字符。",
  "Only my queries": "仅我的查询",
  "Keep searching": "继续搜索",
  "Load more": "加载更多",
  "{shown} shown, {scanned} records read.":
    "已显示 {shown} 条，已读取 {scanned} 条记录。",
  "More records remain in this time range.": "此时间范围内还有更多记录。",
  "End of this time range.": "已到此时间范围的末尾。",
  "Records are kept for {days} days.": "记录保留 {days} 天。",
  "No match in the {count} records searched so far. The search is not finished.":
    "目前已搜索的 {count} 条记录中没有匹配项。搜索尚未结束。",
  "No queries match in this time range.": "此时间范围内没有匹配的查询。",
  "The list could not be loaded.": "无法加载列表。",
  Partial: "部分",
  MCP: "MCP",
  "MCP (an Agent, as the asker)": "MCP（Agent 代提问人）",
  "REST API": "REST API",
  "Tier 2 — NL→SQL": "第 2 层（结构化查询）— NL→SQL",
  "Tier 2 — VKG (Ontop)": "第 2 层（结构化查询）— VKG（Ontop）",
  "Tier 2 — NL→SPARQL (graph)": "第 2 层（结构化查询）— NL→SPARQL（图）",
  "No answer": "无回答",
  Answered: "已回答",
  "No result": "无结果",
  "step details": "步骤详情",
  "the database's message about a failed statement, and the statement":
    "数据库对失败语句的原话和那条语句",
  "generated SQL": "生成的 SQL",
  "generated SPARQL": "生成的 SPARQL",
  "answer preview": "回答预览",
  "restated question": "改写后的问题",
  "Restated question": "改写后的问题",
  "Hidden for your role": "对你的角色隐藏",
  "Hidden for your role: {parts}.": "对你的角色隐藏：{parts}。",
  "These parts exist in the stored record; your current role in this namespace does not include them.":
    "这些部分存在于已保存的记录中；你在此数据域中的当前角色不包含查看它们的权限。",
  "This record was cut to fit the storage limit: {kept} of {recorded} steps are kept, and details or long texts may be shortened or missing.":
    "此记录已按存储上限截断：{recorded} 个步骤中保留了 {kept} 个，详情或长文本可能被缩短或缺失。",
  "This record was cut to fit the storage limit: details or long texts may be shortened or missing.":
    "此记录已按存储上限截断：详情或长文本可能被缩短或缺失。",
  "Deep Reasoning ran out of time and answered from what it had gathered.":
    "深度推理时间用尽，已根据收集到的信息作答。",
  "Step details are not stored for a query that was denied, for any viewer.":
    "被拒绝的查询不会存储步骤详情，对任何查看者都是如此。",
  "{count} records share this request ID. This is the newest; open another from the query list.":
    "有 {count} 条记录共用此请求 ID。当前显示的是最新一条；其他记录请从查询列表中打开。",
  "Answer preview": "回答预览",
  "Error type": "错误类型",
  Started: "开始时间",
  "Kept until": "保留至",
  "Session ID": "会话 ID",
  Timeline: "时间线",
  Steps: "步骤数",
  "When each step ran, on one time axis from the start of the query to its end.":
    "各步骤的运行时间，显示在从查询开始到结束的同一条时间轴上。",
  "Generated statements": "生成的语句",
  "Step timeline": "步骤时间线",
  Start: "开始",
  End: "结束",
  "Failed or denied": "失败或已拒绝",
  "Timed out or degraded": "超时或降级",
  "Answering tier": "回答层",
  "The answer came from Deep Reasoning as a whole, so no single step is marked as the answering tier.":
    "回答来自深度推理整体，因此没有单个步骤被标记为回答层。",
  Parallel: "并行",
  "Query ended without an answer": "查询结束，未得到回答",
  "No steps were recorded for this query.": "此查询没有记录任何步骤。",
  "This record has no recorded step times. Positions are estimated by adding the step durations up in order, so gaps between steps are not shown.":
    "此记录没有记录步骤时间。位置是按顺序累加各步骤耗时估算出来的，因此不显示步骤之间的间隔。",
  "Deep Reasoning steps report the time since the query started, so each bar runs from the previous recorded step to the moment this step was recorded.":
    "深度推理的步骤报告的是自查询开始以来的时间，因此每个条形从上一个已记录的步骤延伸到此步骤被记录的时刻。",
  "This position in the list is no longer valid. Refresh the list.":
    "列表中的这个位置已失效。请刷新列表。",
  "The request was not accepted: {field} is not valid.":
    "请求未被接受：{field} 无效。",
  "The request was not accepted.": "请求未被接受。",
  "You do not have access to the query history of this namespace.":
    "你无权访问此数据域的查询历史。",
  "This namespace does not exist.": "此数据域不存在。",
  "This query record does not exist, has expired, or is not visible to you.":
    "此查询记录不存在、已过期，或对你不可见。",
  "Query history is turned off in this deployment.": "此部署已关闭查询历史。",
  "Query history could not be read. Try again.": "无法读取查询历史。请重试。",
  "The server could not be reached. Try again.": "无法连接到服务器。请重试。",
  "Query endpoint not configured.": "未配置查询端点。",
  "The server returned an unexpected response.": "服务器返回了意外的响应。",
  // MCP Server page (pages/McpPage). The tool descriptions mirror the MCP server's own.
  "List governed metric definitions in the namespace.":
    "列出数据域中受治理的指标定义。",
  "Describe available ontology classes, properties, and data source tables.":
    "描述可用的本体类、属性和数据源表。",
  "End-to-end natural language query with tiered resolution.":
    "端到端的自然语言查询，按层解析。",
  "Translate a natural language query to SPARQL using the published ontology.":
    "使用已发布的本体，将自然语言查询转换为 SPARQL。",
  "Retrieve semantically similar document chunks from the knowledge base.":
    "从知识库检索语义相近的文档分块。",
  "Traverse the semantic graph for entity relationships and context.":
    "遍历语义图谱，获取实体关系和上下文。",
  "SHA-256 (verify your download)": "SHA-256（用于验证下载内容）",
  "Copy the bundle SHA-256 checksum": "复制源码包的 SHA-256 校验和",
  "MCP endpoint not configured. Deploy the MCP stack and ensure mcpEndpoint is present in runtime-config.json.":
    "未配置 MCP 端点。请部署 MCP 堆栈，并确认 runtime-config.json 中有 mcpEndpoint。",
  "Using namespace {namespaceId}, list the metrics you can see.":
    "使用数据域 {namespaceId}，列出你能看到的指标。",
  "List the metrics you can see. (Open a namespace first so the agent has an id to scope to.)":
    "列出你能看到的指标。（请先打开一个数据域，这样 Agent 才有可用于限定范围的 ID。）",
  "Connect an MCP client (Amazon Quick, Kiro, Claude Code, Claude Desktop, Cursor, or any streamable-http client) to this deployment's Model Context Protocol server.":
    "将 MCP 客户端（Amazon Quick、Kiro、Claude Code、Claude Desktop、Cursor 或任何 streamable-http 客户端）连接到此部署的 Model Context Protocol 服务器。",
  "Each request is signed in with your own browser login at the identity source (OpenID Connect with PKCE). The bundled proxy opens a browser the first time, then keeps you signed in for 30 days — no passwords stored, and your access and the audit log reflect you, not a shared account.":
    "每个请求都使用你自己在身份源的浏览器登录（OpenID Connect + PKCE）。随附的代理程序首次使用时会打开浏览器，之后 30 天内保持登录 — 不保存密码，访问权限和审计日志对应的是你本人，而不是共享账户。",
  "Clients that run on your own computer connect through the proxy below. Amazon Quick connects through a local connector of its desktop app. MCP clients that run in a cloud service, such as Quick's cloud connectors, cannot connect to this environment for now. The entry's certificate is issued by this environment's own CA, and the entry accepts only the ID token of the proxy's sign-in.":
    "在你自己电脑上运行的客户端，经下面的代理程序接入。Amazon Quick 经它桌面版的本地连接器接入。在云上运行的 MCP 客户端（例如 Quick 的云端连接器）暂时连不上本环境。入口的证书由本环境自己的 CA 签发，入口也只接受代理程序登录得到的 ID 令牌。",
  "1. Before you start": "1. 开始之前",
  "One-time prerequisites. Download the proxy source below (no repo access needed) and build it, or build it from a repo checkout.":
    "一次性的前置条件。下载下方的代理程序源码（无需代码仓库访问权限）并构建，或者从代码仓库检出中构建。",
  "Node.js 18+ (the proxy runs on Node).":
    "Node.js 18 及以上版本（代理程序运行在 Node 上）。",
  "No AWS credentials are needed: the proxy signs in through this site.":
    "不需要 AWS 凭证：代理程序通过本站点登录。",
  "This site uses a certificate from its own certificate authority. Save the CA certificate and point {variable} at it in the config below:":
    "本站点使用自有证书颁发机构签发的证书。请保存 CA 证书，并在下方配置中让 {variable} 指向它：",
  "Download CA certificate (.pem)": "下载 CA 证书（.pem）",
  "Before using it, compare its fingerprint with the one your administrator gives you: {command}. The proxy never disables certificate verification.":
    "使用前，请将它的指纹与管理员提供的指纹进行比对：{command}。代理程序绝不会关闭证书验证。",
  "A built copy of the proxy. You do not need repo access — download the proxy {source} and build it locally:":
    "一份构建好的代理程序。你不需要代码仓库访问权限 — 下载代理程序的{source}并在本地构建：",
  source: "源码",
  "Download proxy source (.zip)": "下载代理程序源码（.zip）",
  "It is the proxy's TypeScript {source} (not a prebuilt binary) so you — or your security team — can read exactly what runs on your machine before trusting it. Unzip, then build:":
    "这是代理程序的 TypeScript {source}（不是预先构建的二进制文件），因此你或你的安全团队可以在信任它之前，确切了解在你的机器上运行的是什么。解压后构建：",
  "Verify the download with {command} (download the {extension} file with the button beside the zip and save it into the same folder as the zip). {scope}":
    "使用 {command} 验证下载内容（先用 zip 旁边的按钮下载 {extension} 文件，和 zip 放在同一个文件夹里）。{scope}",
  "The checksum covers the source and the exact versions of the proxy's direct dependencies, not the packages those dependencies pull in when npm install runs. It shows the download is complete and unchanged in transit; it comes from the same site as the zip, so it does not prove who published it.":
    "校验和涵盖源码以及代理程序直接依赖的确切版本，但不包括运行 npm install 时这些依赖再拉取的软件包。它能说明下载内容完整且在传输中未被改动；它与 zip 来自同一站点，因此不能证明发布者是谁。",
  "If you already have a repo checkout, run this from its root instead: {command}":
    "如果你已经有代码仓库检出，请改为在其根目录运行：{command}",
  "Use the absolute path to the resulting {file} in the config below.":
    "在下方配置中使用生成的 {file} 的绝对路径。",
  "2. Add the MCP server to your client": "2. 将 MCP 服务器添加到你的客户端",
  "Pick your client, point command at your built proxy path, and paste. The addresses are pre-filled for this deployment.":
    "选择你的客户端，将 command 指向构建好的代理程序路径，然后粘贴。地址已按此部署预先填好。",
  "Pick your client, point command at your built proxy path, and paste. The addresses are pre-filled for this deployment; set SCL_CA_FILE to where you saved the CA certificate.":
    "选择你的客户端，将 command 指向构建好的代理程序路径，然后粘贴。地址已按此部署预先填好；请将 SCL_CA_FILE 设为你保存 CA 证书的位置。",
  "Add to {file}.": "添加到 {file}。",
  "Copy Kiro MCP configuration": "复制 Kiro MCP 配置",
  "Use a local connector of the Amazon Quick desktop app. In the app, open Customize → Connectors → Create → Local connector. The menu names follow the AWS documentation and may differ in your version of Quick.":
    "用 Amazon Quick 桌面版的本地连接器接入。在桌面版里打开 Customize → Connectors → Create → Local connector。菜单的名字照 AWS 文档写，以你的 Quick 版本为准。",
  "Find where node is installed. Run {command} in a terminal and use the path it prints as the command. Under a version manager such as fnm or nvm, {which} prints a path that is only valid in that terminal.":
    "找到 node 的安装路径。在终端里运行 {command}，把它打印的路径填作命令。用 fnm、nvm 这类版本管理器时，{which} 打印的路径只在那个终端里有效，不要用它。",
  "To import the configuration below, save it as a file such as {file}, choose {import}, and enter the file's path. In the file, replace {node} with the path from step 1 and {proxy} with the absolute path of your built proxy.":
    "要导入下面的配置，把它存成一个文件，例如 {file}，选 {import}，再填上这个文件的路径。文件里的 {node} 换成第 1 步得到的路径，{proxy} 换成你构建好的代理程序的绝对路径。",
  "Copy the configuration file for Amazon Quick":
    "复制给 Amazon Quick 的配置文件",
  "To fill in the fields by hand instead, choose {local}. Enter coa as {name}, the path from step 1 as {command}, and the absolute path of your built proxy as {arguments}. Add these environment variables with {add}:":
    "要手工填写，就选 {local}。{name} 填 coa，{command} 填第 1 步得到的路径，{arguments} 填你构建好的代理程序的绝对路径。再用 {add} 逐个加上这些环境变量：",
  "Copy the environment variables for Amazon Quick":
    "复制给 Amazon Quick 的环境变量",
  "Either way, set {timeout} to 300. The first start waits while you sign in in the browser, and the default of 30 seconds is too short.":
    "两种填法都把 {timeout} 设成 300。第一次启动要等你在浏览器里登录，默认的 30 秒不够。",
  "Quick gives a local command only part of its environment. {path} in the configuration lets the proxy find {uvx}. If {which} prints a directory that is not in it, add that directory at the front.":
    "Quick 只给本地命令一部分环境变量。配置里的 {path} 让代理程序找得到 {uvx}。如果 {which} 打印的目录不在其中，把这个目录加到最前面。",
  "The first time, and after a while without use, run the proxy once in a terminal before you open Quick: {command} with the same environment variables. It downloads the Python dependencies of its bridge, which can take longer than Quick waits for a connector to start. When it prints {signedIn} and a line with {ok}, press Ctrl+C. In mainland China, set {index} to the address of the PyPI mirror you use, in the terminal and among the connector's environment variables.":
    "第一次用，或者隔了一段时间再用时，先在终端里手工运行一次代理，再打开 Quick：用同样的环境变量运行 {command}。它要下载桥接程序的 Python 依赖，可能比 Quick 等连接器启动的时间还长。看到它打出 {signedIn} 和一行带 {ok} 的输出，就按 Ctrl+C。在中国内地，把 {index} 设成你用的 PyPI 镜像地址，终端里和连接器的环境变量里都设。",
  "If Quick says that the client session is not running, one of two things happened: the dependencies were still downloading, or the proxy stopped after its sign-in expired. Close the connector and open it again. If that does not help, run the proxy in a terminal as in the step above and read what it prints.":
    "Quick 报“客户端会话没有在运行”时，一般是两种情况：依赖还没下完，或者代理在登录到期之后退出了。关掉连接器再打开。还不行，就照上一步在终端里运行一次代理，看它打出的内容。",
  "In a Quick chat, give it the namespace id first. The tools take the id, not the name. The id is under Active namespace in step 3. Start like this:":
    "在 Quick 的对话里先告诉它数据域 ID。工具要的是 ID，不是名字。ID 见第 3 步的“当前数据域”。可以这样开头：",
  "Use the coa connector to answer data questions. The namespace id is {namespaceId}. Pass this id to its tools, not the name. Start by listing the metrics you can see.":
    "请用 coa 连接器回答数据问题。数据域 ID 是 {namespaceId}。调用工具时传这个 ID，不要传名字。先列出你能看到的指标。",
  "<namespace id>": "<数据域 ID>",
  "Copy the opening message for Amazon Quick": "复制给 Amazon Quick 的开场白",
  "Run from your terminal (registers the server globally).":
    "在终端中运行（全局注册该服务器）。",
  "Copy the claude mcp add command": "复制 claude mcp add 命令",
  "Add to {file} (Settings → Developer → Edit Config).":
    "添加到 {file}（Settings → Developer → Edit Config）。",
  "Copy Claude Desktop MCP configuration": "复制 Claude Desktop MCP 配置",
  "Add to {file} (or a project-level {projectFile}).":
    "添加到 {file}（或项目级的 {projectFile}）。",
  "Copy Cursor MCP configuration": "复制 Cursor MCP 配置",
  "3. Verify it works": "3. 验证是否可用",
  "Ask the agent a question that uses a tool. The first call opens a browser to sign you in.":
    "向 Agent 提一个会用到工具的问题。首次调用会打开浏览器让你登录。",
  "This deployment scopes tools to a namespace. Use this namespace id:":
    "此部署的工具按数据域限定范围。请使用以下数据域 ID：",
  "Active namespace": "当前数据域",
  "Copy the active namespace id": "复制当前数据域 ID",
  "No namespace yet — create one (Administration → Namespaces) first, then its id appears here.":
    "还没有数据域 — 请先创建一个（管理 → 数据域），其 ID 随后会显示在这里。",
  "Then ask your agent:": "然后向你的 Agent 提问：",
  "Copy the verification prompt": "复制验证用的提示词",
  "A working setup returns a list of governed metrics for the namespace (not an error and not an empty refusal). If the browser login did not open, the proxy path in your config is likely wrong.":
    "配置正确时，会返回该数据域中受治理的指标列表（而不是错误，也不是空洞的拒绝）。如果浏览器登录没有打开，多半是配置中的代理程序路径有误。",
  Troubleshooting: "故障排查",
  "The three failures people actually hit.": "最常遇到的三类故障。",
  "Certificate errors.": "证书错误。",
  "{title} The proxy only trusts this site through the CA certificate in {variable}. Check that the path is absolute and that the file is the CA certificate of this deployment (a re-issued CA needs a new download).":
    "{title}代理程序只通过 {variable} 中的 CA 证书信任本站点。请检查路径是否为绝对路径，以及该文件是否为此部署的 CA 证书（CA 重新签发后需要重新下载）。",
  '"access denied" on a namespace.': "数据域提示“access denied”。",
  "{title} Your own account is now your identity (not a shared account), so you only see namespaces you are granted. Ask a namespace owner to grant your account, or switch to a namespace you own.":
    "{title}你自己的账户现在就是你的身份（而不是共享账户），所以你只能看到已授权给你的数据域。请数据域的所有者给你的账户授权，或切换到你拥有的数据域。",
  "Tools stop working mid-session.": "工具在会话中途停止工作。",
  "{title} The proxy renews its token by itself while it runs, so a client can keep it connected for days. The sign-in ends after 24 hours without use, or 30 days after you signed in. A tool call then fails with “Your sign-in has expired: reconnect this connector to sign in again.” Reconnect the connector or restart the client, then sign in again in the browser. To force a fresh login, delete {file}.":
    "{title}代理程序运行时会自己续上令牌，客户端可以一连几天保持连接。登录本身在 24 小时没有使用、或登录满 30 天后结束，这时工具调用会失败并提示“登录已过期，请重新连接这个连接器以重新登录”。请重新连接这个连接器或重启客户端，再在浏览器里登录。要强制重新登录，请删除 {file}。",
  "Connection details": "连接详情",
  "Reference values. Expand only if you are hand-assembling a request.":
    "参考值。仅在需要手工拼装请求时展开。",
  "The MCP server is an AgentCore Runtime behind this site's entry, invoked over streamable-http (POST). The proxy sends each request with your ID token (Authorization: Bearer <IdToken>) obtained via the browser PKCE login; the entry verifies it and calls the runtime on your behalf.":
    "MCP 服务器是位于本站点入口之后的 AgentCore Runtime，通过 streamable-http（POST）调用。代理程序发送每个请求时都带上通过浏览器 PKCE 登录获得的 ID 令牌（Authorization: Bearer <IdToken>）；入口验证该令牌后，代表你调用该运行时。",
  Endpoint: "端点",
  "Copy MCP endpoint URL": "复制 MCP 端点 URL",
  "Available tools ({count})": "可用工具（{count}）",
  "The tools this MCP server exposes, for reference while you use it.":
    "此 MCP 服务器提供的工具，供使用时参考。",
  Tool: "工具",
  // Confidence bands, Tier 2 strategy names, the version badge, graph search, session history errors.
  High: "高",
  Medium: "中",
  Low: "低",
  "NL→SQL": "NL→SQL",
  "VKG (Ontop)": "VKG（Ontop）",
  "NL→SPARQL (graph)": "NL→SPARQL（图）",
  "Application version {version}": "应用版本 {version}",
  Clear: "清除",
  "Show one ontology or all": "显示单个本体或全部本体",
  "Missing session or request ID.": "缺少会话 ID 或请求 ID。",
  "Invalid session history response.": "会话历史的响应无效。",
  "Failed to load session history.": "加载会话历史失败。",
  "Request {requestId} not found in session history. It may have expired.":
    "在会话历史中未找到请求 {requestId}。它可能已过期。",
  "e.g. product-docs": "例如：product-docs",
  // What an answer says for itself (the Playground bubble).
  "Result: {column} is {value}.": "结果：{column} 为 {value}。",
  "Found 1 row of results; see the table below.": "查到 1 行结果，见下表。",
  "Found {count} rows of results; see the table below.":
    "查到 {count} 行结果，见下表。",
  "The query returned no rows.": "查询没有返回任何行。",
  "This answer was {count} row(s) of query results. The conversation history does not keep result data; ask again to run the query again.":
    "这条回答是 {count} 行查询结果。对话记录里不保存结果数据，重新提问可以再查一次。",
  "This answer was a table of query results. The conversation history does not keep result data; ask again to run the query again.":
    "这条回答是一张查询结果表。对话记录里不保存结果数据，重新提问可以再查一次。",
  "View this query's record": "查看这次查询的记录",
  "This request would change data. The data service only reads data, so nothing was run and no data was changed.":
    "这个请求做不了：它要修改数据，而数据语义中心只读取数据。没有执行任何语句，数据没有变化。",
  "This request was stopped by the access rules: the tables, columns or metrics it reads are outside your grant, or you may not query this namespace. Ask the namespace owner if you need access.":
    "这个请求被访问规则拦下了：它要读的表、列或指标不在你的授权范围内，或者你没有查询这个数据域的权限。需要的话，请联系数据域的所有者。",
  "{count} row(s) of results. The record does not keep result data.":
    "返回了 {count} 行结果。记录里不保存结果数据。",
  "The answer was rows of results, which the record does not keep.":
    "这条回答是查询结果表，记录里不保存结果数据。",
  "row count": "结果行数",
  "Your questions in namespace {name}, newest first.":
    "你在数据域 {name} 里提过的问题，最新的在前。",
  "These are the questions you asked in this namespace. The queries of everyone in it are for platform administrators and its owners and maintainers.":
    "这里列的是你自己在这个数据域里提过的问题。数据域里所有人的查询，只有平台管理员和这个数据域的所有者、维护者能看。",
  "You have asked nothing in this namespace in this time range. Ask a question in the Playground and it will be listed here.":
    "这个时间范围内你在这个数据域里还没有提过问题。去演练场问一句，它就会列在这里。",
  "The statement could not be run by the engine.": "执行引擎没能运行这条语句。",
  "The statement could not be run: {reason}.": "这条语句没能运行：{reason}。",
  // Refusals and what a role does not include (utils/errors, utils/data-permissions).
  "Your role does not include this action. If you need it, ask the namespace's owner or a platform administrator for access.":
    "你的角色不包含这项操作的权限。需要的话，请数据域的所有者或平台管理员给你授权。",
  "Creating a namespace takes the Namespace Creator role, which a platform administrator grants. If you need one, ask a platform administrator.":
    "创建数据域需要“数据域创建者”角色，由平台管理员授予。需要的话，请联系平台管理员。",
  // What the data service answers a creator it does not let create (pages/CreateNamespace).
  "You have reached your limit": "已达到可建数量的上限",
  "You have created {created} namespaces, and your role allows {limit} at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.":
    "你已经建了 {created} 个数据域，你的角色最多允许同时有 {limit} 个。请删除一个不再需要的，或请平台管理员调高你的上限。",
  "You have created as many namespaces as your role allows at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.":
    "你建的数据域已经达到角色允许的数量。请删除一个不再需要的，或请平台管理员调高你的上限。",
  "Another namespace of yours is being created right now and took the last one your role allows. Try again in a moment.":
    "你的另一个数据域正在创建，占用了角色允许的最后一个名额。请稍后再试。",
  "The data service found no grant of the Namespace Creator role for you, so nothing was created. If it was just granted or changed, try again in a minute; otherwise ask a platform administrator.":
    "数据服务没有找到你的“数据域创建者”授权，所以没有创建。如果是刚授予或刚改过，请过一分钟再试；否则请联系平台管理员。",
  "You can create a namespace only for yourself: its owner is your own account. A platform administrator can create one for somebody else.":
    "你只能为自己创建数据域：所有者就是你自己的账户。要替别人创建，请联系平台管理员。",
  // The members page: a person by login name, and a creator's limit (pages/IdentityPage).
  "Login name": "登录名",
  "The name this person signs in to the console with.":
    "这个人登录控制台时用的名字。",
  "No active console account has the login name {name}. Check the spelling. An account that is waiting for approval, expired or disabled is not granted to by name, and somebody who has never signed in to the console is not listed: either can be granted by their account address instead.":
    "没有登录名为 {name} 的有效控制台账户。请核对拼写。等待批准、已过期或已停用的账户不能按登录名授权，从没登录过控制台的人不在名单里：这两种都可以改填此人的账户地址来授权。",
  "Namespaces they may create": "可建数据域数",
  "Namespaces this person may create": "这个人最多可建几个数据域",
  "Namespaces each member may create": "每个组员最多可建几个数据域",
  "How many namespaces they may have at one time, counting the ones they created and have not deleted. To change the number later, grant the role to the same person again with the new number.":
    "同一时间最多能有几个自己建的数据域，建了还没删除的都算。以后要改这个数，对同一个人再授一次这个角色并填新的数字。",
  "Your role in this namespace does not include changing its settings. If you need to, ask the namespace's owner.":
    "你在这个数据域里的角色不能修改它的设置。需要的话，请联系数据域的所有者。",
  "You cannot create a namespace": "你不能创建数据域",
  "This page is for platform administrators": "这一页是给平台管理员用的",
  "Open My access": "打开“我的权限”",
  "It lists the members and platform roles of the whole data service, which only holders of a platform role can see. Your own roles in each namespace are under My access. To create a namespace or to manage platform roles, ask a platform administrator.":
    "这里列的是整个数据服务的成员和平台角色，只有持有平台角色的人能看。你在各个数据域里的角色见“我的权限”。要创建数据域或管理平台角色，请联系平台管理员。",
  "Granted to": "授予对象",
  "All namespaces (platform role)": "所有数据域（平台角色）",
  "The namespaces you create (platform role)": "你自己建的数据域（平台角色）",
  "One namespace": "单个数据域",
  "Download checksum (.sha256)": "下载校验文件（.sha256）",
  "{tool}, which provides {command}: the proxy starts its bridge with it. Install it before the first run. Without it the proxy stops before the sign-in, opens no browser, and says where it looked for uvx.":
    "{tool}（它提供 {command}）：代理程序用它启动桥接程序。请在第一次运行前装好。没有它，代理程序在登录之前就停下，不打开浏览器，并说明在哪些目录里找过 uvx。",
  "What is {metric}?": "{metric}是多少？",
  "Ask in one sentence: a number (“total order amount last month”), a breakdown (“orders by status”), or what a document says (“how long may a return take”).":
    "用一句话提问就行：问一个数（“上个月的订单总额是多少”）、问分组（“各状态的订单各有多少”），或问文档里怎么规定（“退货最长可以多久”）。",
  "Your account": "你的账户",
  // what each built-in role lets its holder do (utils/role-text.ts `allows`)
  "Everything in the data service: reads and changes every namespace, creates and deletes namespaces, and grants or revokes every role, platform roles included.":
    "数据服务里的一切：能看、能改每一个数据域，能创建和删除数据域，能授予和撤销所有角色，平台角色也在内。",
  "Reads every namespace: its sources, ontology, metrics and who holds which role, and asks questions in any of them. Changes nothing and grants no role.":
    "能看每一个数据域：数据源、本体、指标、谁持有什么角色，也能在任何一个数据域里提问。不能改任何东西，不能授权。",
  "Creates namespaces, up to the number the grant states, and is the owner of each one created. Reaches no namespace that belongs to somebody else.":
    "能创建数据域，个数以授权上写的为限，并且是自己建的每个数据域的所有者。别人的数据域一个也进不去。",
  "Everything inside this namespace: connects and reviews sources, builds the ontology, defines metrics, asks questions, opens it to Agents, deletes it, and decides who holds a role here.":
    "这个数据域里的一切：接入和审核数据源、建本体、定指标、提问、决定是否开放给 Agent、删除这个数据域，以及决定谁在这里持有什么角色。",
  "Everything inside this namespace, the same as its owner: sources, ontology, metrics, questions, opening it to Agents, and who holds a role here.":
    "这个数据域里的一切，和所有者一样：数据源、本体、指标、提问、是否开放给 Agent，以及谁在这里持有什么角色。",
  "Manages this namespace's sources, ontology and metrics, and asks questions here. Grants no role and does not change the namespace's own settings.":
    "管理这个数据域的数据源、本体和指标，也能在这里提问。不能授权，不能改数据域本身的设置。",
  "Asks questions in this namespace (in the Playground, or through an Agent) and reads the answers, the metrics and their own query history. Source tables, columns, the ontology and the generated SQL are withheld.":
    "能在这个数据域里提问（在演练场里，或经 Agent），看回答、指标和自己的查询历史。看不到源表、列、本体和生成的 SQL。",
  "Asks questions in this namespace like a data analyst, and also sees how the data is modelled: the ontology's classes and properties, the generated SPARQL, the graph's entities. Source tables and the generated SQL are withheld.":
    "和数据分析师一样能在这个数据域里提问，还看得到数据是怎么建模的：本体的类和属性、生成的 SPARQL、图谱里的实体。看不到源表和生成的 SQL。",
  "For a service identity, not for a person: an Agent's service uses this namespace's tools, read-only.":
    "给服务身份用，不是给人的：Agent 的服务只读地使用这个数据域的工具。",
  "What it allows": "能做什么",
  // An account without an e-mail address: named by its login name (utils/person).
  "No e-mail set": "未设置邮箱",
  "E-mail or login name": "邮箱或登录名",
  "The person's e-mail address. For an account without an e-mail address, its login name. Both are on the person's My access page.":
    "填这个人的邮箱地址。没有设置邮箱的账户填登录名。两者都能在此人的“我的权限”页上看到。",
  "Enter an e-mail address, or the login name of an account without one.":
    "请填邮箱地址；没有设置邮箱的账户请填登录名。",
  // a data domain's Permissions page, for somebody who cannot read the console's accounts:
  // a login name is looked up by the console's back end (components/MemberGrants/grants.ts)
  "The person's e-mail address, or the name they sign in to the console with.":
    "填这个人的邮箱地址，或此人登录控制台时用的名字。",
  "Enter an e-mail address or a login name.": "请填邮箱地址或登录名。",
  "Too many grants by login name in a short time. Try again in a few minutes.":
    "短时间内按登录名授权的次数太多，请过几分钟再试。",
  "The data service cannot be reached right now. Try again in a moment.":
    "暂时连不上数据服务，请稍后再试。",
  "Sign in to the console again, then grant once more.": "请重新登录控制台，再授权一次。",
  "What people see wherever the namespace is listed. It can be changed later.":
    "列出数据域的地方显示这个名称，可以写中文，之后可以修改。",
  Identifier: "标识符",
  "What programs and tools call the namespace. It cannot be changed after the namespace is created.":
    "程序和工具用它来指这个数据域。创建之后不能修改。",
  "The name has no letters or digits to make an identifier from, so this one was generated. You can change it.":
    "名称里没有能组成标识符的字母或数字，这一个是系统生成的，可以修改。",
  "3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit.":
    "3–64 个字符：小写字母、数字和连字符，以字母或数字开头和结尾。",
  "Enter an identifier of 3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit.":
    "请填写 3–64 个字符的标识符：小写字母、数字和连字符，以字母或数字开头和结尾。",
  "1 to 128 characters: letters, digits and underscores, starting with a letter. A name in Chinese goes in the display label.":
    "1–128 个字符：英文字母、数字和下划线，以字母开头。中文名称写在“显示标签”里。",
  "Enter a name of 1 to 128 characters: letters, digits and underscores, starting with a letter. A name in Chinese goes in the display label.":
    "请填写 1–128 个字符的名称：英文字母、数字和下划线，以字母开头。中文名称写在“显示标签”里。",
  "No metrics have been defined yet.": "尚未定义任何指标。",
  "Your role in this namespace does not include managing its data sources. If you need to, ask the namespace's owner.":
    "你在这个数据域里的角色不能管理它的数据源。需要的话，请联系数据域的所有者。",
  "Your role in this namespace does not include creating or changing metrics. If you need to, ask the namespace's owner.":
    "你在这个数据域里的角色不能创建或修改指标。需要的话，请联系数据域的所有者。",
  "You cannot create a metric": "你不能创建指标",
  "You cannot change this metric": "你不能修改这个指标",
  "You cannot connect a source": "你不能连接数据源",
  "Back to metrics": "返回指标列表",
  "Back to the metric": "返回这个指标",
  "Back to namespaces": "返回数据域列表",
} as const;
