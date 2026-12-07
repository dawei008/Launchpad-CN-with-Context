# COA 控制台简体中文术语表与写法

`messages.zh-CN.ts` 里的 2,000 多条译文都按这张表写。新增或修改界面文案时先查这里；
表里没有的词，按 AWS 中文控制台和中文技术文档的常见说法，定下来以后补进本表。
`glossary.test.ts` 会检查其中最容易写错的一部分（禁用词、核心名词的固定译法）。

COA 和 Launchpad 是一个产品，两边有七组重名词，统一的叫法见
`../../locales/GLOSSARY.zh-CN.md`；本表中“数据域”“查询轨迹”
“成员与授权”“身份源”“第 N 层（…）”这几项就是照它定的。给业务用户看的
“指标作答、SQL 作答、检索作答”目前在 COA 的页面里没有用到：这些页面面向数据工程师和
管理员，一律写“第 N 层（…）”。

键是英文原文，一个字符都不能改；译文里的 `{name}` 这类占位符必须与键里的完全一致。

## 一、不翻译、保留原文的

- 产品名 `Context Ontology Accelerator`。
- AWS 服务名和第三方产品名：Glue、Glue Data Catalog、Athena、Redshift Serverless、Neptune、
  Bedrock、S3、Lambda、Secrets Manager、SageMaker、DynamoDB、Iceberg、Databricks、
  Ontop、GitHub、Keycloak。
- 协议、标准、缩写：SQL、SPARQL、SHACL、R2RML、OWL、RDF、Turtle、IRI、ARN、JDBC、MCP、
  OSI、VKG、LLM、NLP、Cedar、JSON、YAML、HTTP、REST API、BCP 47、PII。
- 代码标识符、枚举值、示例值、表达式：`monthly_revenue`、`xsd:decimal`、`owl:hasKey`、
  `AI_INFERRED`、`PENDING_REVIEW`、`SUM(orders.total_amount)`、`customer_id`、
  `runtime-config.json`、`coa_import:dataSourceName`、`s3://`。
- Cedar 语境里的小写代码词 `principal`、`action`、`resource`（写在括号或并列里的那种）。
- 演示用的英文提问原句（弯引号里的 “total claims by region” 之类）：这是要原样输入的问题，保留英文。
- `Schema`（数据库的 schema）保留英文，首字母大写：`Schema 筛选`、`扫描你的 Schema`。
- LLM 的 `token` 保留英文小写：`256 个 token`。（登录凭据意义上的 token 译“令牌”。）

## 二、术语表

### 产品里的核心名词

| 英文                      | 中文            | 说明                                                                                                                                                                        |
| ------------------------- | --------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Namespace                 | 数据域          | 禁止用“命名空间”“名称空间”                                                                                                                                                  |
| Open to agents / Close to agents | 开放给 Agent / 收回 | 数据域对 Agent 开放与否。状态写“已开放给 Agent”“未开放给 Agent”；Agent access = Agent 访问。不写“固定”“pin”“命名空间” |
| Source / Data source      | 数据源          | Document source = 文档数据源；Graph source = 图数据源                                                                                                                       |
| Scan / Re-scan / Rescan   | 扫描 / 重新扫描 | Scanning = 扫描中；Scanned = 已扫描                                                                                                                                         |
| Enrichment / Enrich       | 补全            | Metadata enrichment = 元数据补全；AI enrichment = AI 补全；Enriching = 补全中；Enriched = 已补全                                                                            |
| Ontology                  | 本体            |                                                                                                                                                                             |
| Induction / Induce        | 归纳            | Ontology induction = 本体归纳；Induced ontology = 归纳本体；Induced（类型标签）= 归纳；Inducer = 归纳器；Inducted sources = 已归纳的数据源；Inducing… = 正在归纳…           |
| Foundational ontology     | 基础本体        | Foundational（类型标签）= 基础                                                                                                                                              |
| Reference ontology        | 参考本体        |                                                                                                                                                                             |
| Uploaded（本体类型标签）  | 上传            |                                                                                                                                                                             |
| Grounding / Ground        | 对齐            | Grounded = 已对齐；Grounded to X = 已对齐到 X；Grounding candidate = 对齐候选；Grounding ontologies = 对齐目标本体；Grounding mode = 对齐模式；ground against X = 与 X 对齐 |
| Novel (class)             | 新类            | Novel class = 新类；all classes novel = 全部为新类；`{count} (novel)` = `{count}（新类）`                                                                                   |
| Proposal                  | 提案            |                                                                                                                                                                             |
| Explorer                  | 本体浏览        | Open Explorer = 打开本体浏览；View in Explorer = 在本体浏览中查看                                                                                                           |
| Metric                    | 指标            | Metric catalog = 指标目录                                                                                                                                                   |
| Playground                | 演练场          | 只用于测试和演练，正式使用走 Agent；不用“问数试验台”，禁止用“游乐场” |
| Serve（菜单分组）         | 服务            |                                                                                                                                                                             |
| Identity（菜单和页面名）  | 成员与授权      | Identity Provider = 身份源；Service identity = 服务身份                                                                                                                     |
| System Health             | 系统健康        |                                                                                                                                                                             |
| Administration            | 管理            |                                                                                                                                                                             |
| Home                      | 首页            |                                                                                                                                                                             |
| MCP Server                | MCP 服务器      |                                                                                                                                                                             |
| Steward                   | 数据管理员      | Steward-edited = 数据管理员编辑；Steward-specified = 数据管理员指定                                                                                                         |
| Catalog                   | 目录            | Catalog ID = 目录 ID；Source catalog = 数据源目录；专有名词 Glue Data Catalog、Unity Catalog 不译                                                                           |
| Business vocabulary       | 业务词汇        |                                                                                                                                                                             |
| Glossary / Glossary terms | 术语表 / 术语   |                                                                                                                                                                             |
| Context layer             | 上下文层        | governed = 受治理的                                                                                                                                                         |
| Semantic model            | 语义模型        |                                                                                                                                                                             |

### 本体与图

| 英文                      | 中文          | 说明                                                                                                                   |
| ------------------------- | ------------- | ---------------------------------------------------------------------------------------------------------------------- |
| Class                     | 类            | Subclass = 子类；Parent = 父类；Entity class = 实体类                                                                  |
| Property                  | 属性          | Object property = 对象属性；Datatype property = 数据类型属性                                                           |
| Attribute                 | 特性          | 与 Property 区分开                                                                                                     |
| Relationship              | 关系          |                                                                                                                        |
| Predicate                 | 谓词          | Subject = 主语；Object（三元组里的）= 宾语；Subject class / Object class = 主语类 / 宾语类                             |
| Domain / Range（属性的）  | 定义域 / 值域 | “Choose your domain”（业务领域）= 选择你的业务领域                                                                     |
| Triple                    | 三元组        | Graph triples = 图三元组                                                                                               |
| Graph（可视化、知识图谱） | 图谱          | Knowledge graph = 知识图谱；Graph view = 图谱视图；Lexical graph = 词汇图谱；Graph traversal = 图谱遍历                |
| Graph（RDF 技术名词）     | 图            | Named graph = 命名图；Default graph = 默认图；Graph database = 图数据库；Graph endpoint = 图端点；Graph query = 图查询 |
| Concept                   | 概念          |                                                                                                                        |
| Label                     | 标签          | Preferred label = 首选标签；Display label = 显示标签；Variant = 变体；Language tag = 语言标签                          |
| Tags（列上的 pii 之类）   | 标记          | 与 Label 区分开                                                                                                        |
| Synonyms                  | 同义词        |                                                                                                                        |
| Constraint                | 约束          | SHACL constraints = SHACL 约束                                                                                         |
| Rule                      | 规则          |                                                                                                                        |
| Validate / Validation     | 校验          | Validation passed / failed = 校验通过 / 校验失败                                                                       |
| Mapping                   | 映射          | R2RML mapping = R2RML 映射                                                                                             |
| Match                     | 匹配          | Exact = 精确；Match type = 匹配类型                                                                                    |
| Embedding                 | 向量嵌入      | 动词用“生成嵌入”：Embedding… = 正在生成嵌入…；Embed query = 嵌入查询                                                   |
| Vector search             | 向量检索      |                                                                                                                        |
| Axiom                     | 公理          |                                                                                                                        |
| Inheritance               | 继承          |                                                                                                                        |
| Primary key / Foreign key | 主键 / 外键   | PK、FK 缩写可保留                                                                                                      |

### 数据源与接入

| 英文                              | 中文                | 说明                                                                                |
| --------------------------------- | ------------------- | ----------------------------------------------------------------------------------- |
| Table / Column                    | 表 / 列             |                                                                                     |
| Database                          | 数据库              |                                                                                     |
| Connect / Connection              | 连接                | Connect source = 连接数据源；Connector = 连接器                                     |
| Table allowlist                   | 表允许名单          |                                                                                     |
| Column denylist                   | 列拒绝名单          | Denied columns = 拒绝的列；Allowed tables = 允许的表                                |
| Filter（表过滤、schema 过滤配置） | 筛选                | Exclude filter = 排除筛选                                                           |
| Engine                            | 引擎                | Execution engine = 执行引擎                                                         |
| Workgroup                         | 工作组              |                                                                                     |
| Region                            | 区域                |                                                                                     |
| Account                           | 账户                | Cross-account = 跨账户                                                              |
| Credential                        | 凭证                | Secret = 密钥；Credential secret ARN = 凭证密钥 ARN                                 |
| Bucket / Prefix                   | 存储桶 / 前缀       |                                                                                     |
| Ingest / Ingestion                | 摄取                |                                                                                     |
| Chunk                             | 分块                | Chunk size = 分块大小；Chunk overlap = 分块重叠；chunks retrieved = 检索到 … 个分块 |
| Topic                             | 主题                |                                                                                     |
| Versioning                        | 版本控制            |                                                                                     |
| Schedule / Scheduled rescans      | 计划 / 定时重新扫描 | Timezone = 时区                                                                     |
| Dialect                           | 方言                |                                                                                     |
| Expression                        | 表达式              |                                                                                     |
| Time grain                        | 时间粒度            |                                                                                     |
| Endpoint                          | 端点                |                                                                                     |
| Host / Port                       | 主机 / 端口         |                                                                                     |

### 问数与查询轨迹

| 英文                                          | 中文                       | 说明                                                                                                                                                         |
| --------------------------------------------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Question / Answer                             | 问题 / 回答                |                                                                                                                                                              |
| New chat                                      | 新对话                     |                                                                                                                                                              |
| Query                                         | 查询                       | Query history = 查询历史；Query detail = 查询详情                                                                                                            |
| Trace                                         | 查询轨迹                   | Trace detail = 查询轨迹详情；Show trace = 显示查询轨迹；Open full trace = 打开完整查询轨迹；Tier trace = 分层轨迹；Trace step = 轨迹步骤。禁止用“链路”“跟踪” |
| Step                                          | 步骤                       | Timeline = 时间线                                                                                                                                            |
| Tier                                          | 层                         | Tier {tier} = 第 {tier} 层；Three-tier resolution = 三层解析                                                                                                 |
| Tier 1 — Metric Match                         | 第 1 层（指标匹配）        | “Tier 1 — metric.” 也译成 `第 1 层（指标匹配）。`                                                                                                            |
| Tier 2 — Structured Query                     | 第 2 层（结构化查询）      | `Tier 2 — NL→SQL` = `第 2 层（结构化查询）— NL→SQL`，其余 Tier 2 变体同样写法；`Tier 2.5` = `第 2.5 层（结构化查询）`                                        |
| Tier 3 — Knowledge Retrieval                  | 第 3 层（知识检索）        |                                                                                                                                                              |
| metric / knowledge（Tier outcome 的小写取值） | 指标匹配 / 知识检索        | 代入 `第 {tier} 层（{label}）`，与上面两行读出来一致                                                                                                         |
| Resolution / Resolve（查询的）                | 解析                       | Query resolution = 查询解析；Resolved = 已解析；Resolving query = 正在解析查询                                                                               |
| Standard（执行模式、对齐模式）                | 标准                       |                                                                                                                                                              |
| Deep Reasoning                                | 深度推理                   | Execution mode = 执行模式                                                                                                                                    |
| Enhanced（对齐模式）                          | 增强                       | Enhanced (recommended) = 增强（推荐）                                                                                                                        |
| Strategy                                      | 方案                       | 与 Policy 区分开：Induction strategies = 归纳方案；Strategy selected = 已选定方案；NL→SQL strategy = NL→SQL 方案                                             |
| Policy                                        | 策略                       | Cedar policy = Cedar 策略                                                                                                                                    |
| Authorize（运行时检查）                       | 鉴权                       | Cedar authorize = Cedar 鉴权；Authorized. = 鉴权通过。与“授权（Grant）”区分开                                                                                |
| Boundary controls                             | 边界管控                   | cross-cutting = 贯穿各层                                                                                                                                     |
| SQL Firewall / SPARQL Firewall                | SQL 防火墙 / SPARQL 防火墙 |                                                                                                                                                              |
| Blocked                                       | 已拦截                     | Denied = 已拒绝；Access denied = 访问被拒绝                                                                                                                  |
| Confidence                                    | 置信度                     | threshold = 阈值；high / medium / low = 高 / 中 / 低                                                                                                         |
| Score / Similarity / Relevance                | 得分 / 相似度 / 相关度     |                                                                                                                                                              |
| Evidence                                      | 证据                       | Graph evidence = 图谱证据                                                                                                                                    |
| Rationale                                     | 推理依据                   | Reasoning = 推理                                                                                                                                             |
| Retrieve / Retrieval                          | 检索                       | Knowledge base = 知识库                                                                                                                                      |
| Synthesize（回答）                            | 合成                       | Synthesize response = 合成回答；Assemble response = 组装回答                                                                                                 |
| Route intent                                  | 意图路由                   |                                                                                                                                                              |
| Stop signals                                  | 停止信号                   | Answer stability = 回答稳定性                                                                                                                                |
| Latency / Duration                            | 延迟 / 耗时                | Total latency = 总延迟；Total time = 总耗时                                                                                                                  |
| Deterministic                                 | 确定性                     | AI-inferred = AI 推断；AI-generated = AI 生成                                                                                                                |
| Compiled artifacts                            | 编译产物                   |                                                                                                                                                              |
| Sample prompt / Demo                          | 示例问题 / 演示            |                                                                                                                                                              |

### 成员与授权

| 英文                | 中文            | 说明                                                                    |
| ------------------- | --------------- | ----------------------------------------------------------------------- |
| Member / Role       | 成员 / 角色     | Platform members = 平台成员；Platform role = 平台角色                   |
| Principal           | 主体            | Principal type = 主体类型                                               |
| User / Group        | 用户 / 用户组   |                                                                         |
| Grant（动词、名词） | 授权            | Grant access = 授予访问权限；Granted by = 授权人；Granted at = 授权时间 |
| Revoke              | 撤销            |                                                                         |
| Permissions         | 权限            |                                                                         |
| Owner               | 所有者          |                                                                         |
| Scope               | 范围            | Built-in = 内置                                                         |
| Sign in / Sign out  | 登录 / 退出登录 | Session = 会话                                                          |
| Profile             | 个人资料        |                                                                         |

### 状态

| 英文                                       | 中文                                               |
| ------------------------------------------ | -------------------------------------------------- |
| Active / Archived（数据域状态）            | 已启用 / 已归档（Activate = 启用；Archive = 归档） |
| Deleting / Deleted / Delete failed         | 删除中 / 已删除 / 删除失败                         |
| Pending                                    | 待处理                                             |
| Pending review                             | 待审核（Review = 审核）                            |
| Approve / Approved / Approving…            | 批准 / 已批准 / 正在批准…（用于数据源、表、列）    |
| Reject / Rejected / Rejecting…             | 拒绝 / 已拒绝 / 正在拒绝…                          |
| Accept / Accepted / Accepting…             | 接受 / 已接受 / 正在接受…（用于提案）              |
| Registered                                 | 已登记                                             |
| Completed                                  | 已完成                                             |
| Succeeded / Failed                         | 成功 / 失败                                        |
| Cancelled                                  | 已取消                                             |
| Skipped                                    | 已跳过                                             |
| Timed out                                  | 超时                                               |
| Abandoned                                  | 已放弃                                             |
| Ready                                      | 就绪                                               |
| Draft                                      | 草稿                                               |
| Healthy / Degraded / Unavailable / Unknown | 正常 / 降级 / 不可用 / 未知                        |
| Provisioning                               | 创建中                                             |
| Enabled / Disabled                         | 已启用 / 已停用                                    |
| in progress                                | 进行中                                             |

### 通用界面词

| 英文                      | 中文                | 英文             | 中文                                       |
| ------------------------- | ------------------- | ---------------- | ------------------------------------------ |
| Create                    | 创建                | Edit             | 编辑                                       |
| Delete                    | 删除                | Remove           | 移除                                       |
| Save                      | 保存                | Cancel           | 取消                                       |
| Confirm                   | 确认                | Close / Dismiss  | 关闭                                       |
| Refresh                   | 刷新                | Retry            | 重试                                       |
| Search                    | 搜索                | Find             | 查找                                       |
| Filter（列表上方的筛选）  | 筛选                | Select           | 选择                                       |
| Upload / Download         | 上传 / 下载         | Import / Export  | 导入 / 导出                                |
| Copy                      | 复制                | Load             | 加载                                       |
| View                      | 查看                | Details / Detail | 详情                                       |
| Overview                  | 概览                | Summary          | 摘要                                       |
| Settings                  | 设置                | Preferences      | 偏好设置                                   |
| optional                  | 可选                | required         | 必填                                       |
| Name                      | 名称                | Description      | 描述                                       |
| Type                      | 类型                | Status           | 状态                                       |
| Actions                   | 操作                | Info             | 信息                                       |
| Created / Updated（列名） | 创建时间 / 更新时间 | Last updated     | 最近更新                                   |
| Learn more                | 了解更多            | Get started      | 快速开始                                   |
| Back                      | 返回                | Next / Previous  | 下一步 / 上一步                            |
| Yes / No                  | 是 / 否             | None / All       | 无 / 全部                                  |
| Error / Warning           | 错误 / 警告         | Language         | 语言                                       |
| Light mode / Dark mode    | 浅色模式 / 深色模式 | Density          | 密度（comfortable = 舒适；compact = 紧凑） |
| Deployment                | 部署                | Display name     | 显示名称                                   |
| Show more / Show less     | 展开 / 收起         | Expand           | 展开                                       |

### 其他词

| 英文                              | 中文              | 说明                                                                                         |
| --------------------------------- | ----------------- | -------------------------------------------------------------------------------------------- |
| AI agent / agent                  | Agent（不译）     | 与控制台其他页面一致，不写“智能体”；首页示意图里保险业务的 Agent 是“代理人”                  |
| Policy（首页示意图里的保险概念）  | 保单              | 同一组还有 Coverage = 保障、Party = 当事方、Claim = 理赔、Payment = 付款、Endorsement = 批单 |
| Authentication / Auth             | 身份验证          | 与“鉴权”（运行时权限检查）、“授权”（Grant）区分开                                            |
| Verify / Verification             | 验证              | 用于图端点的可达性验证；与 Validate = 校验 区分开                                            |
| Search                            | 搜索              | 列表、知识库的查找动作；Retrieval = 检索                                                     |
| Translate（SPARQL → SQL）         | 转换              | 不用“翻译”                                                                                   |
| Parse                             | 解析              | 与查询的 Resolution 同词；需要区分时写“语法解析”                                             |
| Infer / Infer constraints         | 推断 / 推断约束   |                                                                                              |
| Pipeline                          | 管道              |                                                                                              |
| Discard                           | 丢弃              | 与 Abandoned = 已放弃 区分开                                                                 |
| Keep                              | 保留              |                                                                                              |
| Defer                             | 暂缓              |                                                                                              |
| Persist                           | 持久化            |                                                                                              |
| Tab                               | 选项卡            | 不用“标签页”，避免与 Label 混淆                                                              |
| Source（本体的 Turtle 源文本）    | 源码              | Source table = 源表；Source column = 源列；Source bucket = 源存储桶                          |
| Sources cited / knowledge sources | 来源              | 回答引用的文档来源，不是“数据源”                                                             |
| Close match                       | 近似匹配          | 对应 Exact match = 精确匹配                                                                  |
| Node / Edge / Hop                 | 节点 / 边 / 跳    |                                                                                              |
| Graph store / Vector store        | 图存储 / 向量存储 |                                                                                              |
| SHACL shapes                      | SHACL 形状        |                                                                                              |
| Beta                              | 测试版            |                                                                                              |
| External ID                       | 外部 ID           | assume a role = 代入角色；trust policy = 信任策略                                            |
| Entry（查询从哪里进来）           | 入口              |                                                                                              |
| Answered by                       | 回答方式          | 取值是各层、深度推理或“无回答”；Answering tier = 回答层                                      |
| Kept until                        | 保留至            |                                                                                              |
| Sub-question                      | 子问题            | Decompose = 分解                                                                             |
| Ad hoc query                      | 即席查询          |                                                                                              |
| Fallback / falls through to       | 回退 / 回退到     |                                                                                              |
| Proxy（MCP 代理）                 | 代理程序          | 不单用“代理”，避免与保险示例里的“代理人”混淆                                                 |
| Checksum                          | 校验和            |                                                                                              |
| Prompt                            | 提示词            |                                                                                              |
| Certificate authority             | 证书颁发机构      | CA 证书 = CA certificate                                                                     |
| Repo checkout                     | 代码仓库检出      |                                                                                              |
| Issuer                            | 颁发者            |                                                                                              |

### 固定句式

| 英文                          | 中文                                |
| ----------------------------- | ----------------------------------- |
| X is required.                | X 为必填项。                        |
| Failed to load X              | 加载 X 失败                         |
| Could not load X              | 无法加载 X                          |
| No X（空状态标题）            | 暂无 X                              |
| No X match the filter.        | 没有符合筛选条件的 X。              |
| Loading X…                    | 正在加载 X…                         |
| X in progress                 | X 进行中                            |
| Delete X?                     | 要删除 X 吗？                       |
| This action cannot be undone. | 此操作无法撤销。                    |
| e.g. X                        | 例如：X（句子中间的括注写“例如 X”） |

### 必须保留英文的示例值

数据源名称的占位示例（`My Glue Database` 等）保留英文。

数据域的名称和标识符是两个字段：名称随便写，占位示例用中文（`例如：客服工单`）；标识符是
3–64 个小写字母、数字和连字符，名称里的字母和数字够用时由名称得到，不够用（比如只写中文）时
由表单生成一个，建之前可以改。

## 三、写法

- 称呼用“你”，不用“您”。语气平实，像产品文档，不要口语，不要感叹号堆砌。
- 中文句子里用全角标点（，。：；？！（）“”）；代码、标识符、URL 里的标点保持半角。
  英文的直引号或弯引号引用界面词时，中文用弯引号“”。
- 中文与英文单词、数字之间留一个半角空格：`MCP 服务器`、`256 个 token`、`第 2 层`。
  全角标点两侧不加空格。
- 省略号：英文的 `…` 和 `...` 都写成 `…`（一个字符）。“Loading…” 译“正在加载…”。
- 冒号结尾的标签（`Kind:`）译成全角冒号结尾（`类型：`）。键值之间的冒号同样全角：`Error: {message}` → `错误：{message}`。
- 破折号 `—` 两侧保留空格照原样用：`第 2 层（结构化查询）— NL→SQL`。说明性的 “Standard — Two-stage…” 写成 `标准 — 两阶段…`。
- 单复数成对的条目（`{count} class` / `{count} classes`）译成同一句：`{count} 个类`。
- 数量用合适的量词：个、条、张（表）、项、次。`{count} tables` = `{count} 张表`；`{count} columns` = `{count} 列`。
- 按钮、菜单、标题用短语，不加句号；完整句子加句号。原文有句号的保留句号，没有的不加。
- `e.g.` 译“例如”；`(optional)` / `- optional` 译“（可选）”/“- 可选”，位置照原样。
- 句子片段：
  - 以空格开头、要接在一个名字后面的片段（如 `" deletes its graph triples…"`），
    译成同样以一个空格开头、能接在名字后面的中文：`" 会从此数据域中删除其图三元组…"`。
  - 以空格结尾、后面要接名字的片段（`"Removing "`、`"Deleting "`）译成 `"移除 "`、`"删除 "`。
  - 以空格开头的括注（`" (truncated)"`、`" (confidence {confidence})"`）译成不带前导空格的全角括注：
    `"（已截断）"`、`"（置信度 {confidence}）"`。
  - 以空格开头的附加句（`" Warnings: {warnings}"`、`" Errors: {errors}"`）去掉前导空格：`"警告：{warnings}"`。
- 引用状态名的句子，状态名用上面术语表里的译法并加弯引号：`状态会变为“扫描中”`。
- 服务端枚举值（全大写带下划线的）保持原样。
