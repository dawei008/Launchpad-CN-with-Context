// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { LocaleProvider } from "../../../i18n/LocaleProvider";
import { ChatBubble } from "./ChatBubble";

// A Playground error carries the server's stable error type. The bubble shows
// the catalogue message for it, so a Chinese user does not see the server's
// English sentence as the whole story.

function renderError(
  locale: "en" | "zh-CN",
  error: string,
  message: string,
  onRetry = vi.fn(),
) {
  window.localStorage.setItem("console.language", locale);
  return render(
    <LocaleProvider>
      <ChatBubble
        role="assistant"
        state="error"
        content={message}
        timestamp={new Date("2026-01-01T12:00:00Z")}
        errorMessage={message}
        errorDetails={{ error, statusCode: 0 }}
        onRetry={onRetry}
      />
    </LocaleProvider>,
  );
}

describe("ChatBubble — typed Playground errors", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  it("shows the access deny in Chinese with no Retry button", async () => {
    renderError("zh-CN", "AccessDenied", "Access denied");
    expect(await screen.findByText("访问被拒绝")).toBeInTheDocument();
    expect(screen.queryByText("Access denied")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "重试" })).toBeNull();
  });

  it("keeps the English deny text and drops Retry in English", async () => {
    renderError("en", "AccessDenied", "Access denied");
    expect(await screen.findByText("Access denied")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("shows a Chinese summary with the server sentence as detail", async () => {
    const server =
      "table reference 'customers' is ambiguous: it could be any of customers";
    renderError("zh-CN", "AmbiguousReferenceError", server);
    expect(
      await screen.findByText("问题中的某张表匹配到多个数据源"),
    ).toBeInTheDocument();
    expect(screen.getByText(server)).toBeInTheDocument();
  });

  it("offers Retry for a timeout, in Chinese", async () => {
    renderError("zh-CN", "TimeoutError", "Query resolution timed out");
    expect(await screen.findByText("查询解析超时")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "重试" })).toBeInTheDocument();
  });

  it("leaves an English timeout exactly as the server wrote it", async () => {
    renderError("en", "TimeoutError", "Query resolution timed out");
    expect(
      await screen.findByText("Query resolution timed out"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
  });
});

describe("ChatBubble — a native graph answer's caption", () => {
  afterEach(() => {
    window.localStorage.clear();
    document.documentElement.lang = "";
  });

  // nl_to_sparql: SPARQL and no SQL, so the caption says it ran against the graph.
  function renderGraphAnswer(locale: "en" | "zh-CN") {
    window.localStorage.setItem("console.language", locale);
    return render(
      <LocaleProvider>
        <ChatBubble
          role="assistant"
          state="success"
          content="Two alliances"
          timestamp={new Date("2026-01-01T12:00:00Z")}
          response={{
            tier: 2,
            confidence: 0.9,
            rationale: "Answered from the graph",
            synthesizedAnswer: "Two alliances",
            latencyMs: 120,
            sparqlGenerated: "SELECT ?a WHERE { ?a a :Alliance }",
          }}
        />
      </LocaleProvider>,
    );
  }

  it("is shown in Chinese for a Chinese user", async () => {
    renderGraphAnswer("zh-CN");
    expect(
      await screen.findByText("LLM 生成的 SPARQL（第 2 层），直接在图上执行。"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/executed directly against the graph/i),
    ).not.toBeInTheDocument();
  });

  it("stays in English for an English user", async () => {
    renderGraphAnswer("en");
    expect(
      await screen.findByText(
        "The SPARQL the LLM emitted (Tier 2), executed directly against the graph.",
      ),
    ).toBeInTheDocument();
  });
});
