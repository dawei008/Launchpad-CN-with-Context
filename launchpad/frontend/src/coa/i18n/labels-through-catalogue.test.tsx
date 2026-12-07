// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// Labels outside the pages' running text, which go through the catalogue like
// the rest: the confidence band, the firewall badge, the Tier 2
// strategy names, the version badge and the session-history errors.

import React from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { render, renderHook, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import type { ChatMessage } from "@app-types";
import { RationalePanel } from "@components/Chat/RationalePanel";
import {
  firewallLabel,
  tier2FamiliesIn,
  tier2Title,
} from "@components/Chat/step-labels";
import { RuntimeConfigContext } from "@components/RuntimeContext";
import type { RuntimeContext } from "@components/RuntimeContext";
import { useSessionHistory } from "@api-hooks/use-session-history";
import {
  formatAppMessage,
  type AppMessage,
  type AppMessageValues,
} from "./appMessages";
import { LocaleProvider } from "./LocaleProvider";

const zh = (message: AppMessage, values?: AppMessageValues) =>
  formatAppMessage("zh-CN", message, values);
const en = (message: AppMessage, values?: AppMessageValues) =>
  formatAppMessage("en", message, values);

const RUNTIME: RuntimeContext = {
  region: "cn-northwest-1",
  authority: "https://issuer.example.com",
  clientId: "client-abc",
  oidcConfig: {
    authority: "https://issuer.example.com",
    clientId: "client-abc",
  },
};

const TWO_STRATEGIES = [
  { step: "t2.sql.generate", status: "success", durationMs: 5 },
  { step: "t2.sql.firewall", status: "success", durationMs: 1 },
  { step: "t2.vkg.translate", status: "success", durationMs: 7 },
];

function message(score: number): ChatMessage {
  return {
    id: "msg-1",
    role: "assistant",
    content: "回答",
    timestamp: new Date("2026-01-01T00:00:00Z"),
    response: {
      requestId: "req-1",
      result: {
        tier: 2,
        confidence: { score, rationale: "两个候选一致" },
        trace: TWO_STRATEGIES,
        partial: false,
      },
    },
  };
}

beforeEach(() => {
  // No stored preference: the default language.
  window.localStorage.clear();
});

describe("Tier 2 strategy names", () => {
  it("are catalogue keys, translated in the title", () => {
    expect(tier2FamiliesIn(TWO_STRATEGIES).map((f) => f.label)).toEqual([
      "NL→SQL",
      "VKG (Ontop)",
    ]);
    expect(tier2Title(en, TWO_STRATEGIES)).toBe(
      "Tier 2 — Structured Query (NL→SQL + VKG (Ontop))",
    );
    expect(tier2Title(zh, TWO_STRATEGIES)).toBe(
      "第 2 层（结构化查询）— NL→SQL + VKG（Ontop）",
    );
    expect(tier2Title(zh, [{ step: "t2.sparql.execute" }])).toBe(
      "第 2 层（结构化查询）— NL→SPARQL（图）",
    );
    expect(tier2Title(zh, [])).toBe("第 2 层（结构化查询）");
  });
});

describe("firewall badge label", () => {
  it("is a catalogue key for either firewall", () => {
    expect(zh(firewallLabel("t2.sparql.firewall"))).toBe("SPARQL 防火墙");
    expect(zh(firewallLabel("t2.sql.firewall"))).toBe("SQL 防火墙");
    expect(en(firewallLabel(undefined))).toBe("SQL Firewall");
  });
});

describe("RationalePanel", () => {
  function renderPanel(score: number, chinese: boolean) {
    const panel = (
      <MemoryRouter>
        <RationalePanel message={message(score)} />
      </MemoryRouter>
    );
    return render(chinese ? <LocaleProvider>{panel}</LocaleProvider> : panel);
  }

  it.each([
    [0.9, "高", "High"],
    [0.6, "中", "Medium"],
    [0.2, "低", "Low"],
  ])("names the confidence band for %s", (score, chinese, english) => {
    const { unmount } = renderPanel(score, true);
    expect(screen.getByText(chinese)).toBeInTheDocument();
    expect(screen.queryByText(english)).toBeNull();
    unmount();

    renderPanel(score, false);
    expect(screen.getByText(english)).toBeInTheDocument();
  });

  it("labels the boundary badges and the strategy subgroups in Chinese", () => {
    renderPanel(0.9, true);
    expect(screen.getByText("边界管控")).toBeInTheDocument();
    // Each badge reads "<control>：<status>".
    expect(screen.getByText(/^Cedar：/)).toBeInTheDocument();
    expect(screen.getByText(/^SQL 防火墙：/)).toBeInTheDocument();
    expect(screen.queryByText(/SQL Firewall/)).toBeNull();
    // One subgroup per strategy that ran, named as in the title.
    expect(screen.getByText("VKG（Ontop）")).toBeInTheDocument();
    expect(screen.queryByText("VKG (Ontop)")).toBeNull();
    expect(
      screen.getAllByText("第 2 层（结构化查询）— NL→SQL + VKG（Ontop）")
        .length,
    ).toBeGreaterThan(0);
  });
});

describe("useSessionHistory errors", () => {
  function wrapper(chinese: boolean) {
    return function Wrapper({ children }: { children: React.ReactNode }) {
      const tree = (
        <RuntimeConfigContext.Provider value={RUNTIME}>
          {children}
        </RuntimeConfigContext.Provider>
      );
      return chinese ? <LocaleProvider>{tree}</LocaleProvider> : tree;
    };
  }

  it("reports a missing id in the reader's language", () => {
    const chinese = renderHook(() => useSessionHistory(undefined, undefined), {
      wrapper: wrapper(true),
    });
    expect(chinese.result.current.error).toBe("缺少会话 ID 或请求 ID。");

    const english = renderHook(() => useSessionHistory(undefined, undefined), {
      wrapper: wrapper(false),
    });
    expect(english.result.current.error).toBe("Missing session or request ID.");
  });

  it("reports an unconfigured query endpoint in the reader's language", () => {
    const chinese = renderHook(() => useSessionHistory("session-1", "req-1"), {
      wrapper: wrapper(true),
    });
    expect(chinese.result.current.error).toBe("未配置查询端点。");
  });
});
