// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// Messages whose placeholders stand for elements (inline code, a bold word):
// the translation, not the JSX, decides where the element sits.

import { beforeEach, describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import React from "react";
import { appMessageParts } from "./appMessages";
import { LocaleProvider, useAppI18n } from "./LocaleProvider";

describe("appMessageParts", () => {
  it("returns a message without placeholders as one text part", () => {
    expect(appMessageParts("en", "Sources")).toEqual([
      { kind: "text", text: "Sources" },
    ]);
    expect(appMessageParts("zh-CN", "Sources")).toEqual([
      { kind: "text", text: "数据源" },
    ]);
  });

  it("cuts the English key at its placeholders", () => {
    expect(
      appMessageParts(
        "en",
        "Add to {file} (or a project-level {projectFile}).",
      ),
    ).toEqual([
      { kind: "text", text: "Add to " },
      { kind: "value", name: "file" },
      { kind: "text", text: " (or a project-level " },
      { kind: "value", name: "projectFile" },
      { kind: "text", text: ")." },
    ]);
  });

  it("cuts the translation, in the translation's own order", () => {
    // English leads with the count; Chinese puts the total first.
    expect(
      appMessageParts("en", "{grounded} of {total} classes grounded").map(
        (part) => (part.kind === "value" ? part.name : part.text),
      ),
    ).toEqual(["grounded", " of ", "total", " classes grounded"]);
    expect(
      appMessageParts("zh-CN", "{grounded} of {total} classes grounded").map(
        (part) => (part.kind === "value" ? part.name : part.text),
      ),
    ).toEqual(["total", " 个类中已对齐 ", "grounded", " 个"]);
  });

  it("handles a placeholder at either end", () => {
    expect(appMessageParts("en", "{count} matches")).toEqual([
      { kind: "value", name: "count" },
      { kind: "text", text: " matches" },
    ]);
    expect(appMessageParts("en", "Select {name}")).toEqual([
      { kind: "text", text: "Select " },
      { kind: "value", name: "name" },
    ]);
  });
});

function Sentence() {
  const { rich } = useAppI18n();
  return (
    <p data-testid="sentence">
      {rich("Add to {file} (or a project-level {projectFile}).", {
        file: <code>~/.cursor/mcp.json</code>,
        projectFile: <code>.cursor/mcp.json</code>,
      })}
    </p>
  );
}

function MissingValue() {
  const { rich } = useAppI18n();
  return <p data-testid="missing">{rich("Add to {file}.", {})}</p>;
}

describe("useAppI18n().rich", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  it("renders the English key around its elements outside a provider", () => {
    render(<Sentence />);
    const sentence = screen.getByTestId("sentence");
    expect(sentence).toHaveTextContent(
      "Add to ~/.cursor/mcp.json (or a project-level .cursor/mcp.json).",
    );
    expect(
      [...sentence.querySelectorAll("code")].map((c) => c.textContent),
    ).toEqual(["~/.cursor/mcp.json", ".cursor/mcp.json"]);
  });

  it("renders the Chinese sentence around the same elements by default", () => {
    render(
      <LocaleProvider>
        <Sentence />
      </LocaleProvider>,
    );
    const sentence = screen.getByTestId("sentence");
    expect(sentence.textContent).toBe(
      "添加到 ~/.cursor/mcp.json（或项目级的 .cursor/mcp.json）。",
    );
    expect(sentence.querySelectorAll("code")).toHaveLength(2);
  });

  it("leaves a placeholder visible when its element is not supplied", () => {
    render(
      <LocaleProvider>
        <MissingValue />
      </LocaleProvider>,
    );
    expect(screen.getByTestId("missing").textContent).toBe("添加到 {file}。");
  });
});
