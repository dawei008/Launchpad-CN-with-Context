// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The "(not verified)" marks come from `unverified-options.json` and from
 * nowhere else. This file renders the form over another table: the marks move
 * with it, so taking a mark off (SQL Server, once it has been verified on a
 * real instance) is deleting one entry of that file.
 */
import React from "react";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import createWrapper from "@cloudscape-design/components/test-utils/dom";
import { describe, it, expect, vi } from "vitest";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { ConnectSource } from "./ConnectSource";

vi.setConfig({ testTimeout: 15000 });

// Not the shipped table: PostgreSQL listed, SQL Server and every field not.
vi.mock("../unverified-options.json", () => ({
  default: { options: [{ id: "jdbc.engine.POSTGRESQL" }] },
}));

const mockCreate = vi.fn();

vi.mock("@api-hooks", () => ({
  useCreateSource: () => ({
    mutate: mockCreate,
    mutateAsync: vi.fn(),
    isPending: false,
    error: null,
  }),
  useGetSourceUploadUrls: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useGetNamespace: () => ({
    data: { namespace: {} },
    isLoading: false,
    isError: false,
    error: null,
  }),
}));
vi.mock("@coa/control-plane-client", () => ({
  SourceType: { DATABASE: "DATABASE", DOCUMENTS: "DOCUMENTS" },
  SparqlStore: { NEPTUNE: "neptune" },
}));

const NOTE = "This engine has not been verified against a real instance.";
const user = userEvent.setup({ delay: null });

function renderForm() {
  return render(
    <LocaleProvider>
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={["/namespaces/ns-1/sources/connect"]}>
          <Routes>
            <Route
              path="/namespaces/:namespaceId/sources/connect"
              element={<ConnectSource />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </LocaleProvider>,
  );
}

describe("ConnectSource — the marks follow the table", () => {
  it("marks the engine the table lists and not the one it no longer lists", async () => {
    renderForm();
    await user.click(screen.getByLabelText("JDBC database"));
    await user.click(screen.getByRole("button", { name: /^next$/i }));
    await user.click(screen.getByText("Select an engine"));

    const options = createWrapper()
      .findSelect()!
      .findDropdown()
      .findOptions()
      .map((option) => ({
        label: option.findLabel().getElement().textContent,
        description: option.findDescription()?.getElement().textContent,
      }));
    expect(options).toEqual([
      { label: "PostgreSQL (not verified)", description: NOTE },
      { label: "MySQL", description: undefined },
      { label: "Redshift", description: undefined },
      { label: "SQL Server", description: undefined },
    ]);
  });

  it("keeps a marked engine selectable: it is chosen, shown with its mark and sent", async () => {
    renderForm();
    await user.click(screen.getByLabelText("JDBC database"));
    await user.click(screen.getByRole("button", { name: /^next$/i }));
    await user.type(screen.getByPlaceholderText("My JDBC Database"), "pg");
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getByText("PostgreSQL (not verified)"));
    // Chosen: the sentence now stands under the field itself.
    expect(screen.getAllByText(NOTE).length).toBeGreaterThan(0);
    await user.type(
      screen.getByPlaceholderText("db.example.com"),
      "h.internal",
    );
    await user.type(screen.getByPlaceholderText("my_database"), "sales");
    await user.type(
      screen.getByPlaceholderText("arn:aws-cn:secretsmanager:..."),
      "arn:aws-cn:secretsmanager:cn-northwest-1:123456789012:secret:s",
    );
    await user.click(screen.getByRole("button", { name: /^next$/i }));
    await user.click(screen.getByRole("button", { name: /^next$/i }));
    // The review step names the engine the way the picker did.
    expect(screen.getByText("PostgreSQL (not verified)")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /^connect source$/i }));

    const cfg =
      mockCreate.mock.calls[0][0].body.databaseSource.jdbcConfiguration;
    expect(cfg.engine).toBe("POSTGRESQL");
    expect(cfg.port).toBe(5432);
  });

  it("puts no sentence under an unmarked engine once it is chosen", async () => {
    renderForm();
    await user.click(screen.getByLabelText("JDBC database"));
    await user.click(screen.getByRole("button", { name: /^next$/i }));
    await user.click(screen.getByText("Select an engine"));
    await user.click(screen.getByText("SQL Server"));
    expect(screen.queryByText(NOTE)).toBeNull();
  });

  it("writes the mark and the sentence in Chinese", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      renderForm();
      expect(
        await screen.findByText(
          /PostgreSQL（未验证）, MySQL, Redshift, SQL Server/,
        ),
      ).toBeInTheDocument();
      await user.click(screen.getByLabelText("JDBC 数据库"));
      await user.click(screen.getByRole("button", { name: "下一步" }));
      await user.click(await screen.findByText("选择引擎"));
      const first = createWrapper()
        .findSelect()!
        .findDropdown()
        .findOptions()[0];
      expect(first.findLabel().getElement().textContent).toBe(
        "PostgreSQL（未验证）",
      );
      expect(first.findDescription()!.getElement().textContent).toBe(
        "这一种没有在真实的实例上验证过。",
      );
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });

  it("marks no field the table does not list", async () => {
    renderForm();
    await user.click(screen.getByRole("button", { name: /^next$/i }));
    await user.click(screen.getByText("Advanced configuration"));

    expect(screen.getByText("Athena DataCatalog name")).toBeInTheDocument();
    expect(screen.getByText("Cross-account role ARN")).toBeInTheDocument();
    expect(screen.queryByText(/not verified/)).toBeNull();
  });
});
