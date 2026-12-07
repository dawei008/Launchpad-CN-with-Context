// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// The Simplified Chinese catalogue follows ./GLOSSARY.zh-CN.md. These tests pin
// the part of it that is easy to get wrong: the names that differ from a
// literal translation (and from the names Launchpad uses for other things),
// the words that must not appear, and one fixed rendering per core term.

import { describe, expect, it } from "vitest";
import { CATALOGUES, formatAppMessage, type AppMessage } from "./appMessages";

const ZH = CATALOGUES["zh-CN"];
const entries = Object.entries(ZH) as ReadonlyArray<[AppMessage, string]>;

const zh = (message: AppMessage) => formatAppMessage("zh-CN", message);

/** English with the parts that are not prose removed: placeholders and the product name. */
function prose(english: string): string {
  return english
    .replace(/\{[A-Za-z][A-Za-z0-9_]*\}/g, " ")
    .replace(/Context Ontology Accelerator/g, " ");
}

describe("names fixed by the integration design", () => {
  it("calls a COA namespace a data domain", () => {
    expect(zh("Namespace")).toBe("数据域");
    expect(zh("Namespaces")).toBe("数据域");
    expect(zh("Create namespace")).toBe("创建数据域");
    expect(zh("Namespace switcher")).toBe("数据域切换器");
  });

  it("calls the Playground 演练场 (owner, 2026-12-02: for testing and rehearsal only), not a chat", () => {
    expect(zh("Playground")).toBe("演练场");
    expect(zh("Back to Playground")).toBe("返回演练场");
    // its place is said under its title, in words and not as a warning
    expect(
      zh("For testing and trying out questions on your data only. For real use, go through an Agent."),
    ).toBe("这里只用于测试和演练数据问答，正式使用请通过 Agent。");
  });

  it("calls a COA trace a query trace", () => {
    expect(zh("Trace detail")).toBe("查询轨迹详情");
    expect(zh("Show trace")).toBe("显示查询轨迹");
    expect(zh("Open full trace")).toBe("打开完整查询轨迹");
    expect(zh("Query history")).toBe("查询历史");
  });

  it("files the Identity page under members and grants, and the IdP as the identity source", () => {
    expect(zh("Identity")).toBe("成员与授权");
    expect(
      zh("Authenticating with the configured Identity Provider..."),
    ).toContain("身份源");
  });

  it("names the three tiers the same way everywhere", () => {
    expect(zh("Tier 1 — Metric Match")).toBe("第 1 层（指标匹配）");
    expect(zh("Tier 2 — Structured Query")).toBe("第 2 层（结构化查询）");
    expect(zh("Tier 3 — Knowledge Retrieval")).toBe("第 3 层（知识检索）");
    expect(zh("Tier 1 — metric.")).toBe("第 1 层（指标匹配）。");
    expect(zh("Tier 2 — ontology.")).toBe("第 2 层（结构化查询）。");
    expect(zh("Tier 3 — knowledge.")).toBe("第 3 层（知识检索）。");
    // The Trace detail badge builds its text from these two pieces.
    expect(
      formatAppMessage("zh-CN", "Tier {tier} — {label}", {
        tier: 1,
        label: zh("metric"),
      }),
    ).toBe("第 1 层（指标匹配）");
    expect(
      formatAppMessage("zh-CN", "Tier {tier} — {label}", {
        tier: 3,
        label: zh("knowledge"),
      }),
    ).toBe("第 3 层（知识检索）");
    expect(zh("Tier {tier}")).toBe("第 {tier} 层");
  });
});

describe("core terms", () => {
  it.each<[AppMessage, string]>([
    ["Sources", "数据源"],
    ["Data source", "数据源"],
    ["Scan", "扫描"],
    ["Re-scan", "重新扫描"],
    ["Ontology", "本体"],
    ["Induction", "归纳"],
    ["Induce Ontology", "归纳本体"],
    ["Explorer", "本体浏览"],
    ["Metrics", "指标"],
    ["Serve", "服务"],
    ["MCP Server", "MCP 服务器"],
    ["Administration", "管理"],
    ["System Health", "系统健康"],
    ["Home", "首页"],
    ["Proposals", "提案"],
    ["Grounded", "已对齐"],
    ["Grounding mode", "对齐模式"],
    ["Novel class", "新类"],
    ["Foundational", "基础"],
    ["Metadata enrichment", "元数据补全"],
    ["Enriching", "补全中"],
    ["Steward-edited", "数据管理员编辑"],
    ["Classes", "类"],
    ["Properties", "属性"],
    ["Attributes", "特性"],
    ["Relationships", "关系"],
    ["Synonyms", "同义词"],
    ["Glossary terms", "术语"],
    ["Tags", "标记"],
    ["Label", "标签"],
    ["Table allowlist", "表允许名单"],
    ["Column denylist", "列拒绝名单"],
    ["Principal", "主体"],
    ["Grant", "授权"],
    ["Revoke", "撤销"],
    ["Cedar policy", "Cedar 策略"],
    ["Strategy", "方案"],
    ["Cedar authorize", "Cedar 鉴权"],
    ["Boundary controls", "边界管控"],
    ["SQL Firewall", "SQL 防火墙"],
    ["SPARQL Firewall", "SPARQL 防火墙"],
    ["Confidence", "置信度"],
    ["Rationale", "推理依据"],
    ["Deep Reasoning", "深度推理"],
    ["Standard", "标准"],
  ])("%s", (english, chinese) => {
    expect(zh(english)).toBe(chinese);
  });

  it("keeps approve, accept and reject apart", () => {
    expect(zh("Approve")).toBe("批准");
    expect(zh("Approved")).toBe("已批准");
    expect(zh("Accept proposal")).toBe("接受提案");
    expect(zh("Accepted")).toBe("已接受");
    expect(zh("Reject")).toBe("拒绝");
    expect(zh("Rejected")).toBe("已拒绝");
    expect(zh("Pending review")).toBe("待审核");
  });

  it("names the namespace and health statuses", () => {
    expect(zh("Active")).toBe("已启用");
    expect(zh("Archived")).toBe("已归档");
    expect(zh("Deleting")).toBe("删除中");
    expect(zh("Delete failed")).toBe("删除失败");
    expect(zh("Healthy")).toBe("正常");
    expect(zh("Degraded")).toBe("降级");
    expect(zh("Unavailable")).toBe("不可用");
  });
});

describe("the same English term is always the same Chinese term", () => {
  // [term in the English key, what the Chinese must then contain]
  const RULES: ReadonlyArray<[RegExp, RegExp]> = [
    [/\bnamespaces?\b/i, /数据域/],
    [/\bontolog(y|ies)\b/i, /本体/],
    [/\bplayground\b/i, /演练场/],
    [/\binduc(e|ed|es|ing|tion|tions|er)\b/i, /归纳/],
    [/\bproposals?\b/i, /提案/],
    [/\bsteward/i, /数据管理员/],
    [/\benrich/i, /补全/],
    [/\bre-?scan/i, /重新扫描/],
    [/\bmetrics?\b/i, /指标/],
    [/\ballowlist\b/i, /允许名单/],
    [/\bdenylist\b/i, /拒绝名单/],
    [/\bfirewall\b/i, /防火墙/],
    [/\btrace\b/i, /轨迹/],
    [/\btiers?\b/i, /层/],
    [/\bdeep reasoning\b/i, /深度推理/],
    [/\bconfidence\b/i, /置信度/],
    [/\bstrateg(y|ies)\b/i, /方案/],
    [/\btriples?\b/i, /三元组/],
    [/\bsynonyms?\b/i, /同义词/],
    [/\battributes?\b/i, /特性/],
    [/\bembeddings?\b/i, /嵌入/],
    [/\bclass(es)?\b/i, /类/],
    [/\bconstraints?\b/i, /约束/],
    [/\bdialects?\b/i, /方言/],
    [/\bcredentials?\b/i, /凭证/],
    [/\bknowledge base\b/i, /知识库/],
    [/\bknowledge graph\b/i, /知识图谱/],
    [/\bquery history\b/i, /查询历史/],
    [/\bfoundational\b/i, /基础/],
    [/\brevok(e|es|ed|ing)\b/i, /撤销/],
    [/\bidentity provider\b/i, /身份源/],
    [/\bsemantic model\b/i, /语义模型/],
    [/\bcontext layer\b/i, /上下文层/],
    [/\bvalidat(e|es|ed|ing|ion)\b/i, /校验/],
    [/\bapprov(e|es|ed|ing|al)\b/i, /批准/],
  ];

  // The help panel's lead-in for the second tier is named by the tier, not by
  // the word in the English key.
  const NAMED_BY_TIER: ReadonlySet<string> = new Set(["Tier 2 — ontology."]);

  it.each(RULES)("%s → %s", (english, chinese) => {
    const off = entries
      .filter(
        ([key, value]) =>
          !NAMED_BY_TIER.has(key) &&
          english.test(prose(key)) &&
          !chinese.test(value),
      )
      .map(([key, value]) => `${key} => ${value}`);
    expect(off).toEqual([]);
  });
});

describe("words that must not appear", () => {
  it.each<[string, RegExp]>([
    ["命名空间 (a COA namespace is 数据域)", /命名空间|名称空间|名字空间/],
    ["游乐场 / 问数试验台 (the Playground is 演练场)", /游乐场|问数试验台/],
    ["链路 / 跟踪 (a COA trace is 查询轨迹)", /链路|跟踪/],
    ["您 (the console says 你)", /您/],
    ["白名单 / 黑名单", /白名单|黑名单/],
    ["帐户 / 帐号 / 登陆", /帐户|帐号|登陆/],
    ["a three-dot ellipsis instead of …", /\.\.\./],
    ["Japanese kana", /[ぁ-ゖァ-ヺ]/],
  ])("%s", (_name, forbidden) => {
    const hits = entries
      .filter(([, value]) => forbidden.test(value))
      .map(([key, value]) => `${key} => ${value}`);
    expect(hits).toEqual([]);
  });

  it("puts a space between Chinese and Latin letters or digits", () => {
    const crowded = entries
      .filter(([, value]) =>
        /[一-鿿][A-Za-z0-9]|[A-Za-z0-9][一-鿿]/.test(
          value.replace(/\{[A-Za-z][A-Za-z0-9_]*\}/g, " "),
        ),
      )
      .map(([key, value]) => `${key} => ${value}`);
    expect(crowded).toEqual([]);
  });
});
