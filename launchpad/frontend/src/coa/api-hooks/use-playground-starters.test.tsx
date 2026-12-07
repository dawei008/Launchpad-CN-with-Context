// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { SamplePrompts } from "@components/Chat";
import {
  METRIC_STARTERS_MAX,
  metricStarters,
  usePlaygroundStarters,
} from "./use-playground-starters";

// The sample questions are a file an operator may publish. Where none is
// published, the empty Playground offers starters made from the namespace's
// metrics.

const metricsAsked: string[] = [];
let metrics: { name: string; label?: string }[] | "refused" = [];

vi.mock("./use-metrics", () => ({
  useListMetrics: (namespaceId: string) => {
    metricsAsked.push(namespaceId);
    if (!namespaceId) return { data: undefined };
    if (metrics === "refused") return { data: undefined, error: new Error("403") };
    return { data: { pages: [{ metrics }] } };
  },
}));

function Starters({ namespaceId }: { namespaceId: string }) {
  return (
    <SamplePrompts
      questions={usePlaygroundStarters(namespaceId)}
      onSelect={() => undefined}
    />
  );
}

function renderStarters(locale: "en" | "zh-CN" = "zh-CN") {
  window.localStorage.setItem("console.language", locale);
  return render(
    <LocaleProvider>
      <Starters namespaceId="ns-1" />
    </LocaleProvider>,
  );
}

function questionsFile(answer: { status: number; body?: unknown }) {
  const fetchMock = vi.fn(async () =>
    answer.status === 200
      ? new Response(JSON.stringify(answer.body), { status: 200 })
      : new Response("not found", { status: answer.status }),
  );
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

beforeEach(() => {
  metricsAsked.length = 0;
  metrics = [];
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
  document.documentElement.lang = "";
});

describe("the questions the empty Playground offers", () => {
  it("published sample questions are offered as they are, and the metrics are not asked for", async () => {
    questionsFile({
      status: 200,
      body: { questions: [{ question: "上个月各地区的退货率是多少？" }] },
    });
    metrics = [{ name: "net_revenue", label: "净收入" }];
    renderStarters();
    expect(
      await screen.findByRole("button", { name: "上个月各地区的退货率是多少？" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "净收入是多少？" })).toBeNull();
    expect(metricsAsked.every((asked) => asked === "")).toBe(true);
  });

  it("without the file, the namespace's metrics give the starters", async () => {
    const fetchMock = questionsFile({ status: 404 });
    metrics = [
      { name: "net_revenue", label: "净收入" },
      { name: "paid_orders" },
    ];
    renderStarters();
    expect(
      await screen.findByRole("button", { name: "净收入是多少？" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "paid_orders是多少？" }),
    ).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("reads the same in English", async () => {
    questionsFile({ status: 404 });
    metrics = [{ name: "net_revenue", label: "Net revenue" }];
    renderStarters("en");
    expect(
      await screen.findByRole("button", { name: "What is Net revenue?" }),
    ).toBeInTheDocument();
  });

  it.each([
    ["no metric", [] as { name: string }[]],
    ["a metrics list the role may not read", "refused" as const],
  ])("with %s the page says in words what can be asked", async (_case, answer) => {
    questionsFile({ status: 404 });
    metrics = answer;
    renderStarters();
    await waitFor(() => expect(metricsAsked).toContain("ns-1"));
    expect(screen.getByTestId("sample-prompts-hint")).toHaveTextContent(
      "用一句话提问就行",
    );
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("a file that cannot be fetched is no file", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network")));
    metrics = [{ name: "net_revenue", label: "净收入" }];
    renderStarters();
    expect(
      await screen.findByRole("button", { name: "净收入是多少？" }),
    ).toBeInTheDocument();
  });
});

describe("metricStarters", () => {
  const en = (message: string, values?: Record<string, string | number>) =>
    message.replace(/\{(\w+)\}/g, (_, name) => String(values?.[name] ?? ""));

  it("takes the first few, by the name a person reads, once each", () => {
    const many = [
      { name: "a", label: "Alpha" },
      { name: "a2", label: "Alpha" },
      { name: "b" },
      { name: "  " },
      { name: "c" },
      { name: "d" },
      { name: "e" },
    ];
    const starters = metricStarters(many, en as never);
    expect(starters.map((s) => s.question)).toEqual([
      "What is Alpha?",
      "What is b?",
      "What is c?",
      "What is d?",
    ]);
    expect(starters).toHaveLength(METRIC_STARTERS_MAX);
  });
});
