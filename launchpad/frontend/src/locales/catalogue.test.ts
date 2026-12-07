// The console's two catalogues, checked against each other and against the product's
// vocabulary. Simplified Chinese is the language the console opens in; English can be
// switched to. The vocabulary is one for the whole product: the glossary beside this file
// (GLOSSARY.zh-CN.md) names the words Launchpad and the data pages use differently, and the
// glossary of the data pages (src/coa/i18n/GLOSSARY.zh-CN.md) fixes the translation of the terms both sides use.
import { describe, expect, it } from "vitest";

import { MESSAGES_ZH_CN as DATA_PAGES } from "../coa/i18n/messages.zh-CN";
import en from "./en/common.json";
import zhCN from "./zh-CN/common.json";

function flatten(node: unknown, prefix = "", out: Record<string, string> = {}): Record<string, string> {
  for (const [key, value] of Object.entries(node as Record<string, unknown>)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (typeof value === "string") out[path] = value;
    else flatten(value, path, out);
  }
  return out;
}

const EN = flatten(en);
const ZH = flatten(zhCN);
const placeholders = (text: string) => [...new Set([...text.matchAll(/\{\{\s*([\w.]+)[^}]*\}\}/g)].map((m) => m[1]))].sort();
const HAN = /[一-鿿]/;
/** A Latin word standing on its own in a sentence: not part of an identifier, path or placeholder,
 *  nor of a product's proper name (`AgentCore Gateway` when `properAfter` lists "AgentCore"). */
const word = (w: string, ...properAfter: string[]) =>
  new RegExp(`${properAfter.map((prefix) => `(?<!${prefix} )`).join("")}(?<![A-Za-z{_\\-./])${w}(?![A-Za-z}_\\-./])`);
const using = (catalogue: Record<string, string>, pattern: RegExp) => Object.keys(catalogue).filter((key) => pattern.test(catalogue[key]));

describe("the English and the Chinese catalogue", () => {
  it("have the same keys", () => {
    expect(Object.keys(ZH).filter((key) => !(key in EN))).toEqual([]);
    expect(Object.keys(EN).filter((key) => !(key in ZH))).toEqual([]);
    expect(Object.keys(EN).length).toBeGreaterThan(5000);
  });

  it("fill the same placeholders in every message", () => {
    expect(Object.keys(EN).filter((key) => placeholders(EN[key]).join() !== placeholders(ZH[key]).join())).toEqual([]);
  });

  it("leave no message empty", () => {
    expect(using(EN, /^\s*$/)).toEqual([]);
    expect(using(ZH, /^\s*$/)).toEqual([]);
  });

  it("are each in their own language: no Chinese in English, no English sentence left in Chinese", () => {
    expect(using(EN, HAN)).toEqual([]);
    // the same text in both and it reads as English prose: a sentence nobody translated
    expect(Object.keys(ZH).filter((key) => ZH[key] === EN[key] && /[A-Za-z]{2,} [a-z]{2,} [a-z]{2,}/.test(ZH[key]))).toEqual([]);
  });

  it("hold no third language", () => {
    const kanaOrHangul = /[぀-ヿ가-힯]/; // includes the Japanese middle dot ・
    expect(using(ZH, kanaOrHangul)).toEqual([]);
    expect(using(EN, kanaOrHangul)).toEqual([]);
    expect(Object.keys(DATA_PAGES).filter((key) => kanaOrHangul.test(DATA_PAGES[key as keyof typeof DATA_PAGES]))).toEqual([]);
  });
});

describe("the names of the merged console", () => {
  it.each([
    ["nav.workspaces", "环境", "Workspaces"],
    ["topbar.workspaceLabel", "环境", "WORKSPACE"],
    ["nav.identity", "外部凭证", "Outbound credentials"],
    ["v2.connections.title", "外部凭证", "Outbound credentials"],
    ["v2.nav.dataCenter", "评估数据", "Evaluation data"],
    ["v2.data.title", "评估数据", "Evaluation data"],
    ["nav.chat", "对话", "Chat"],
    ["nav.gateway", "工具与网关", "Gateways & tools"],
    // the menu's names in a console grouped into centres;
    // English keeps its own
    ["nav.createAgent", "Agent", "Agent Management"],
    ["nav.registry", "资产目录", "Registry"],
    ["nav.observability", "运行监控", "Observability"],
    ["nav.policy", "工具策略", "Policy"],
    ["nav.modelProviders", "模型", "Model Providers"],
    ["nav.users", "用户", "User Management"],
    ["v2.nav.experiments", "灰度发布", "Canary experiments"],
    ["v2.nav.dataMcp", "MCP 接入", "External access (MCP)"],
    // English: plain nouns. With "center" four times the top bar does not hold its entries
    // on a 1280 px window.
    ["v2.nav.centerAgents", "Agent 中心", "Agents"],
    ["v2.nav.centerEval", "评估中心", "Evaluation"],
    ["v2.nav.centerConfig", "配置中心", "Configuration"],
    ["v2.observability.tab.traces", "链路", "Traces"],
    ["v2.nav.dataDomains", "数据域", "Data domains"],
    // 演练场: for testing and rehearsal only (问数试验台 is not used)
    ["v2.nav.dataAsk", "演练场", "Query playground"],
  ])("%s is %s / %s", (key, chinese, english) => {
    expect(ZH[key]).toBe(chinese);
    expect(EN[key]).toBe(english);
  });

  it("calls the data pages what they call themselves", () => {
    expect(DATA_PAGES["Playground"]).toBe(ZH["v2.nav.dataAsk"]);
    expect(DATA_PAGES["Namespaces"]).toContain(ZH["v2.nav.dataDomains"]);
    // the root of the data pages' breadcrumbs is the shell's menu group, in both languages
    expect(DATA_PAGES["Data semantics"]).toBe(ZH["v2.nav.groupData"]);
    expect(ZH["v2.nav.groupData"]).toBe("数据语义中心");
    expect(EN["v2.nav.groupData"]).toBe("Data semantics");
  });

  it("keeps each side's own word for its trace and for its namespace", () => {
    // Launchpad: an agent run's span tree is 链路; a memory record group is 命名空间.
    // The data pages: a query's steps are 查询轨迹; a data scope is 数据域.
    expect(using(ZH, /查询轨迹/)).toEqual([]);
    // (the memory routes' own errors, `apiErrors.memory.*`, speak of the same thing)
    expect(using(ZH, /命名空间/).filter((key) => !/^(memoryPage|v2\.memory|apiErrors\.memory)\./.test(key))).toEqual([]);
    const data = Object.values(DATA_PAGES);
    expect(data.filter((text) => /链路|命名空间/.test(text))).toEqual([]);
  });
});

describe("one word for one thing in the Chinese console", () => {
  // word to avoid -> the word the product uses
  const AVOID: Array<[RegExp, string]> = [
    [/工作区|工作空间/, "环境"],
    [word("Workspace"), "环境"],
    [/智能体/, "Agent"],
    [/游乐场|问数试验台|对话演练场/, "对话 / 演练场"],
    [/数据中心/, "评估数据"],
    [/(?<!链路)追踪(?!栏)/, "链路（链路追踪 names the feature）"],
    [word("[Tt]race"), "链路"],
    [/凭据/, "凭证"],
    [/账号/, "账户"],
    [/白名单|允许列表/, "允许名单"],
    [/黑名单|拒绝列表/, "拒绝名单"],
    [/您/, "你"],
    [/标签页|页签/, "选项卡"],
    [/禁用/, "停用"],
    [/驳回/, "拒绝"],
    [/流水线/, "管道"],
    [word("Pipeline"), "管道"],
    [/预设/, "预置"],
    [word("(?:chunk|Chunk)"), "分块"],
    [word("(?:ingestion|Ingestion)"), "摄取"],
    [word("Playground"), "对话 / 演练场"],
    // Chinese unless the word is part of a product's name: AgentCore Gateway, API Gateway, …
    [word("Gateway", "AgentCore", "API"), "网关"],
    [word("Targets?"), "目标"],
    [word("Runtime", "AgentCore"), "运行时"],
    [word("Registry", "AgentCore", "Agent"), "资产目录"],
    // names the menu does not use
    [/出站凭证/, "外部凭证"],
    [/注册中心/, "资产目录"],
    [/金丝雀/, "灰度"],
    [/网关与工具/, "工具与网关"],
    [word("Skills?"), "技能"],
    [/\.\.\.(?!["”])/, "…"],
  ];

  it.each(AVOID)("does not say %s (says %s)", (pattern) => {
    expect(using(ZH, pattern)).toEqual([]);
  });

  it("演练场 names the data pages' playground and nothing else (the page for talking to an Agent is 对话)", () => {
    // the playground is 演练场 and is for testing and rehearsal only
    const allowed = (key: string) => key === "v2.nav.dataAsk" || key.startsWith("v2.home.data.");
    expect(using(ZH, /演练场/).filter((key) => !allowed(key))).toEqual([]);
    expect(ZH["v2.home.data.entry.ask"]).toBe("只用于测试和演练数据问答。");
  });

  it("uses those words the same way in the data pages", () => {
    // Shared with the data pages' own catalogue, so a term cannot drift on one side only.
    // Not included: the two words for a trace, where each side keeps its own (above).
    const shared = AVOID.filter(([, instead]) => !instead.startsWith("链路")).map(([pattern]) => pattern);
    const offending = Object.entries(DATA_PAGES).filter(([, text]) => shared.some((pattern) => pattern.test(text)));
    expect(offending.map(([key]) => key)).toEqual([]);
  });

  it("recognises the words it is looking for", () => {
    expect(word("Workspace").test("本 Workspace 没有共享记忆")).toBe(true);
    expect(word("Workspace").test("默认名称 LaunchpadWorkspaceRole")).toBe(false);
    expect(word("Workspace").test("{{label}} · {{Workspace}}")).toBe(false);
    expect(/(?<!链路)追踪(?!栏)/.test("链路追踪与监控")).toBe(false);
    expect(/(?<!链路)追踪(?!栏)/.test("追踪数据不完整")).toBe(true);
    const gateway = word("Gateway", "AgentCore", "API");
    expect(gateway.test("请先纳管该 Gateway")).toBe(true);
    expect(gateway.test("挂载整个 AgentCore Gateway 及其工具")).toBe(false);
    expect(gateway.test("MCP · API Gateway")).toBe(false);
    expect(gateway.test("config.gateway_id 缺失")).toBe(false);
  });
});

describe("a person in the Chinese console", () => {
  // 其他 and the plural 他们 say nothing about one person; what is left is a "he" or a "she"
  // written for somebody the console knows only by a login name.
  const gendered = (text: string) => /[他她]/.test(text.replace(/其他|他们/g, ""));

  it("is never called he or she", () => {
    expect(Object.keys(ZH).filter((key) => gendered(ZH[key]))).toEqual([]);
    expect(Object.keys(DATA_PAGES).filter((key) => gendered(DATA_PAGES[key as keyof typeof DATA_PAGES]))).toEqual([]);
  });

  it("is told apart from the words that only contain the character", () => {
    expect(gendered("其他账户请返回统一登录")).toBe(false);
    expect(gendered("他们各自的对话")).toBe(false);
    expect(gendered("他可以用申请时设置的密码登录")).toBe(true);
  });
});

describe("why a session was left out of a recommendation's evidence", () => {
  it("is said in Chinese, wherever the reason reaches a reader", () => {
    expect(using(ZH, /adversarial/i)).toEqual([]);
    expect(ZH["v2.rec.excludedSessions"]).toContain("对抗性");
  });

  it("has console words for the two refusals that name the reason", () => {
    for (const code of ["recommendation.only_adversarial_sessions", "recommendation.only_held_out_sessions"]) {
      expect(ZH[`apiErrors.${code}`], code).toMatch(HAN);
      expect(EN[`apiErrors.${code}`], code).toBeTruthy();
    }
  });
});

describe("copy that says what a row is, not when it was written", () => {
  // Each sentence is about a state the page can show: a dataset the form does not edit,
  // a decision row of a source nothing writes, a run whose record lacks a detail or a version.
  const NOW: Record<string, [en: string, zh: string]> = {
    "v2.datasets.simulatedHint": [
      "This form cannot edit a simulated-persona dataset. Import the changed scenarios as a new dataset with “Import JSONL”, or update this one through the API (PUT /api/eval/datasets/{id}).",
      "这个表单不能编辑模拟用户数据集。把改过的场景用「导入 JSONL」导入成新数据集，或通过 API 更新（PUT /api/eval/datasets/{id}）。",
    ],
    "v2.governance.policy.dec.historicHint": [
      "Not a Gateway tool-call decision: this row's source is the hub's invoke gate or the runtime guard. Nothing writes such rows; they stay readable.",
      "不是网关工具调用的判定：这条记录来自中枢调用门禁或运行时守卫。这类记录只读，不会新增。",
    ],
    "evalPlanNext.recommend.blocked.legacy": [
      "A run completed partially and its record does not say which sessions were not scored. Click “Read failure details” in step 2 — if it only lost traces, the run can seed a recommendation.",
      "已有运行部分失败，但记录里没有哪些会话未评分。在第 2 步点击「读取失败明细」；如果只是链路数据缺失，该运行就能作为建议来源。",
    ],
    "v2.runCoverage.legacy": [
      "{{count}} of {{records}} evaluator records errored. The run's record does not say which sessions were not scored — click “Read failure details” to fill in which and why.",
      "{{count}}/{{records}} 条评估记录出错。这次运行的记录里没有哪些会话未评分，点击「读取失败明细」可补齐哪些会话未评分及原因。",
    ],
    "v2.compare.version.noneHint": [
      "A log-source run has no platform version, the agent has no successfully deployed snapshot, or the run recorded no version and the agent was deployed again after it",
      "日志源运行没有平台版本；Agent 没有部署成功的快照；或运行没有记录版本、之后 Agent 又部署过",
    ],
    "v2.compare.version.unrecorded": ["Version not recorded", "未记录版本"],
    "v2.compare.version.unrecordedHint": [
      "This run recorded no version and the agent was deployed again after it, so which version it evaluated is unknown; comparisons treat it as older than every numbered version.",
      "这次运行没有记录版本，且之后 Agent 又部署过，无法确定它评估的是哪个版本；比较时视为比所有已编号版本都早。",
    ],
    "evalPlanNext.run.breakdownUnrecorded": [
      "{{count}} run(s) without a recorded version are not in the breakdown.",
      "没有记录版本的 {{count}} 次运行不在明细中。",
    ],
  };

  it.each(Object.keys(NOW))("%s", (key) => {
    expect(EN[key]).toBe(NOW[key][0]);
    expect(ZH[key]).toBe(NOW[key][1]);
  });

  it("sends nobody to a console that does not exist, and dates no row by a release of the product", () => {
    expect(using(EN, /classic console|\bpredates\b|\blegacy Lambda\b|\bretired hub\b|before the version records/i)).toEqual([]);
    expect(using(ZH, /经典版中|早于版本|早于失败|早于按会话|早于 Agent 的版本|已退役|旧版 Lambda/)).toEqual([]);
  });
});
