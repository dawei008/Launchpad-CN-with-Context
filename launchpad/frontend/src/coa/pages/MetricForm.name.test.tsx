// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * A metric's name is a key with the metric service's own rule, and the service
 * answers a name outside it (one in Chinese, say) with a regular expression.
 * The field says the rule, says where a Chinese name goes, and nothing the
 * service would refuse is sent.
 */
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { Mock } from "vitest";
import { MetricForm } from "./MetricForm";
import { LocaleProvider } from "../i18n/LocaleProvider";

interface MockState {
  data?: { metric: Record<string, unknown> };
  update: Mock;
  create: Mock;
  sources: Array<Record<string, unknown>>;
  tables: Array<Record<string, unknown>>;
}

const mocks = vi.hoisted((): MockState => ({
  data: undefined,
  update: vi.fn(),
  create: vi.fn(),
  sources: [],
  tables: [],
}));

vi.mock("@api-hooks/use-metrics", () => ({
  useGetMetric: () => ({ data: mocks.data, isLoading: false, error: null }),
  useCreateMetric: () => ({ mutate: mocks.create, isPending: false }),
  useUpdateMetric: () => ({ mutate: mocks.update, isPending: false }),
}));

vi.mock("@api-hooks/use-list-sources", () => ({
  useListSources: () => ({
    data: { pages: [{ items: mocks.sources }] },
    isLoading: false,
    error: null,
  }),
}));

vi.mock("@api-hooks/use-list-source-tables", () => ({
  useListSourceTables: () => ({
    data: { items: mocks.tables },
    isFetching: false,
    error: null,
  }),
}));

const { apiClient } = vi.hoisted(() => ({ apiClient: { get: vi.fn() } }));

vi.mock("@components/ApiClientProvider", () => ({
  useApiClient: () => apiClient,
}));

vi.mock("../services/ontology-engine", () => ({
  searchEntities: vi.fn().mockResolvedValue([]),
}));

const RULE =
  "1 to 128 characters: letters, digits and underscores, starting with a letter. A name in Chinese goes in the display label.";
const REFUSED =
  "Enter a name of 1 to 128 characters: letters, digits and underscores, starting with a letter. A name in Chinese goes in the display label.";

function renderCreateForm() {
  return render(
    <MemoryRouter initialEntries={["/namespaces/ns/metrics/create"]}>
      <Routes>
        <Route
          path="/namespaces/:namespaceId/metrics/:metricName"
          element={<MetricForm />}
        />
      </Routes>
    </MemoryRouter>,
  );
}

async function pick(placeholder: string, option: RegExp) {
  const trigger = screen.getByText(placeholder).closest("button");
  expect(trigger).not.toBeNull();
  fireEvent.mouseDown(trigger!);
  const choice = await screen.findByRole("option", { name: option });
  fireEvent.mouseUp(choice);
  fireEvent.click(choice);
}

function typeName(value: string) {
  fireEvent.change(screen.getByPlaceholderText("monthly_revenue"), {
    target: { value },
  });
}

async function fillTheRest() {
  fireEvent.change(
    screen.getByPlaceholderText(
      "Total revenue from all orders in a calendar month",
    ),
    { target: { value: "Total revenue" } },
  );
  await pick("Select a data source", /Orders DB/);
  await pick("Select a table", /^orders$/);
  fireEvent.change(screen.getByPlaceholderText("SUM(orders.total_amount)"), {
    target: { value: "SUM(orders.amount)" },
  });
}

describe("MetricForm name", () => {
  beforeEach(() => {
    mocks.update.mockReset();
    mocks.create.mockReset();
    mocks.data = undefined;
    mocks.sources = [
      { sourceId: "ds-1", name: "Orders DB", status: "APPROVED" },
    ];
    mocks.tables = [{ name: "orders" }];
  });

  afterEach(() => {
    mocks.sources = [];
    mocks.tables = [];
  });

  it("states the whole rule under the field, and where a Chinese name goes", () => {
    renderCreateForm();
    expect(screen.getByText(RULE)).toBeTruthy();
  });

  it.each([
    ["in Chinese", "月度收入"],
    ["beginning with a digit", "2024_revenue"],
    ["with a hyphen", "monthly-revenue"],
    ["with a space inside", "monthly revenue"],
    ["of 129 characters", "a".repeat(129)],
  ])(
    "refuses a name %s at the field and sends nothing",
    async (_case, name) => {
      renderCreateForm();
      await fillTheRest();
      typeName(name);

      // Said at the field as soon as it is typed; the hint steps aside.
      expect(screen.getAllByText(REFUSED)).toHaveLength(1);
      expect(screen.queryByText(RULE)).toBeNull();

      fireEvent.click(screen.getByRole("button", { name: "Create metric" }));
      expect(mocks.create).not.toHaveBeenCalled();
      // And by the form, which is where the button's other refusals are read.
      expect(screen.getAllByText(REFUSED)).toHaveLength(2);
    },
  );

  it("creates the metric with a name the service takes and a Chinese label", async () => {
    renderCreateForm();
    await fillTheRest();
    typeName("monthly_revenue");
    fireEvent.change(screen.getByPlaceholderText("Monthly revenue"), {
      target: { value: "月度收入" },
    });
    expect(screen.queryByText(REFUSED)).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Create metric" }));
    expect(mocks.create).toHaveBeenCalledTimes(1);
    expect(mocks.create.mock.calls[0][0]).toMatchObject({
      name: "monthly_revenue",
      label: "月度收入",
    });
  });

  it("says nothing while the name is empty, and asks for it on submit", () => {
    renderCreateForm();
    expect(screen.queryByText(REFUSED)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create metric" }));
    expect(screen.getByText("Name is required")).toBeTruthy();
    expect(mocks.create).not.toHaveBeenCalled();
  });

  it("does not judge the name of a metric that exists: an imported one may be outside the rule", () => {
    mocks.data = {
      metric: {
        name: "月度收入",
        description: "Total revenue",
        dataSourceId: "ds-1",
        sourceTable: "orders",
        expression: {
          dialects: [
            { dialect: "TRINO", expression: "SELECT SUM(x) FROM orders" },
          ],
        },
      },
    };
    render(
      <MemoryRouter
        initialEntries={[
          `/namespaces/ns/metrics/${encodeURIComponent("月度收入")}/edit`,
        ]}
      >
        <Routes>
          <Route
            path="/namespaces/:namespaceId/metrics/:metricName/edit"
            element={<MetricForm />}
          />
        </Routes>
      </MemoryRouter>,
    );
    expect(screen.queryByText(REFUSED)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Save changes" }));
    expect(mocks.update).toHaveBeenCalledTimes(1);
  });

  it("says it in Chinese in the Chinese console", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(
        <LocaleProvider>
          <MemoryRouter initialEntries={["/namespaces/ns/metrics/create"]}>
            <Routes>
              <Route
                path="/namespaces/:namespaceId/metrics/:metricName"
                element={<MetricForm />}
              />
            </Routes>
          </MemoryRouter>
        </LocaleProvider>,
      );
      expect(
        await screen.findByText(
          "1–128 个字符：英文字母、数字和下划线，以字母开头。中文名称写在“显示标签”里。",
        ),
      ).toBeTruthy();
      typeName("月度收入");
      expect(
        screen.getByText(
          "请填写 1–128 个字符的名称：英文字母、数字和下划线，以字母开头。中文名称写在“显示标签”里。",
        ),
      ).toBeTruthy();
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});
