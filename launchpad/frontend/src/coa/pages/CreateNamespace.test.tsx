// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { CreateNamespace } from "./CreateNamespace";
import { LocaleProvider } from "../i18n/LocaleProvider";
import type { GrantSummary } from "@coa/control-plane-client";
import { OwnGrantsFixture } from "../components/OwnGrants";

const mockMutate = vi.fn();
// Mutable so a test can simulate a failed create; reset in beforeEach.
let mockError: Error | null = null;
let capturedOnError: (() => void) | undefined;

vi.mock("../api-hooks", () => ({
  useCreateNamespace: (options?: { onError?: () => void }) => {
    capturedOnError = options?.onError;
    return {
      mutate: mockMutate,
      isPending: false,
      error: mockError,
    };
  },
}));

// Opening the new namespace to agents is a second request; CreateNamespace.agentaccess.test.tsx covers it.
vi.mock("../api-hooks/use-namespace-agent-access", () => ({
  useChangeNamespaceAgentAccess: () => ({ mutate: vi.fn(), isPending: false }),
  isAgentChannelAbsent: () => false,
}));

vi.mock("../auth", () => ({
  useUser: () => ({ user: { userid: "user-123", email: "test@example.com" } }),
}));

vi.mock("@coa/control-plane-client", () => ({
  AccessDeniedError: class AccessDeniedError extends Error {
    constructor() {
      super("Access denied");
      this.name = "AccessDeniedError";
    }
  },
  // Referenced by extractErrorMessage when the form renders an error.
  ControlPlaneServiceServiceException: class ControlPlaneServiceServiceException extends Error {},
}));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);

describe("CreateNamespace", () => {
  it("renders the form header", () => {
    render(<CreateNamespace />, { wrapper });
    expect(
      screen.getByRole("heading", { name: /create namespace/i }),
    ).toBeInTheDocument();
  });

  it("renders name and description fields", () => {
    render(<CreateNamespace />, { wrapper });
    expect(screen.getByText("Namespace name")).toBeInTheDocument();
    expect(screen.getByText(/Description/)).toBeInTheDocument();
  });

  it("shows validation error for empty name on submit", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.click(screen.getByRole("button", { name: /create namespace/i }));
    expect(screen.getByText("Namespace name is required.")).toBeInTheDocument();
  });

  it("derives the identifier from the name", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    const input = screen.getByPlaceholderText("e.g., Insurance Prod");
    await user.type(input, "My Namespace");
    expect(screen.getByDisplayValue("my-namespace")).toBeInTheDocument();
  });

  it("collapses consecutive spaces into single hyphen", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    const input = screen.getByPlaceholderText("e.g., Insurance Prod");
    await user.type(input, "Test  Name");
    expect(screen.getByDisplayValue("test-name")).toBeInTheDocument();
  });

  it("strips special characters from the identifier", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    const input = screen.getByPlaceholderText("e.g., Insurance Prod");
    await user.type(input, "Hello! World@2024");
    expect(screen.getByDisplayValue("hello-world2024")).toBeInTheDocument();
  });
});

describe("CreateNamespace language", () => {
  beforeEach(() => {
    mockMutate.mockReset();
    mockError = null;
    capturedOnError = undefined;
  });

  async function fillNameAndSubmit() {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(
      screen.getByPlaceholderText("e.g., Insurance Prod"),
      "Sales Data",
    );
    return user;
  }

  it("offers exactly English, Japanese and Chinese, with English selected by default", () => {
    render(<CreateNamespace />, { wrapper });
    const radios = screen.getAllByRole("radio");
    expect(radios).toHaveLength(3);
    expect(
      screen.getByRole("radio", { name: "Chinese (zh)" }),
    ).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "English (en)" })).toBeChecked();
    expect(
      screen.getByRole("radio", { name: "Japanese (ja)" }),
    ).not.toBeChecked();
  });

  it("states that the language cannot be changed and must match the sources", () => {
    render(<CreateNamespace />, { wrapper });
    expect(
      screen.getByText(
        /cannot be changed after the namespace is created, and it must match the language of the sources/i,
      ),
    ).toBeInTheDocument();
  });

  it("asks for confirmation before creating and does not create on submit alone", async () => {
    const user = await fillNameAndSubmit();
    await user.click(screen.getByRole("button", { name: /create namespace/i }));

    const dialog = screen.getByRole("dialog");
    expect(
      within(dialog).getByText("The language cannot be changed"),
    ).toBeInTheDocument();
    expect(within(dialog).getByText("sales-data")).toBeInTheDocument();
    expect(within(dialog).getAllByText("English (en)").length).toBeGreaterThan(
      0,
    );
    expect(mockMutate).not.toHaveBeenCalled();
  });

  it("sends language en by default after confirmation", async () => {
    const user = await fillNameAndSubmit();
    await user.click(screen.getByRole("button", { name: /create namespace/i }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: /confirm and create/i,
      }),
    );

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(mockMutate).toHaveBeenCalledWith(
      expect.objectContaining({ name: "sales-data", language: "en" }),
    );
  });

  it("sends language ja when Japanese is selected and confirmed", async () => {
    const user = await fillNameAndSubmit();
    await user.click(screen.getByRole("radio", { name: "Japanese (ja)" }));
    await user.click(screen.getByRole("button", { name: /create namespace/i }));

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getAllByText("Japanese (ja)").length).toBeGreaterThan(
      0,
    );
    await user.click(
      within(dialog).getByRole("button", { name: /confirm and create/i }),
    );

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(mockMutate).toHaveBeenCalledWith(
      expect.objectContaining({ name: "sales-data", language: "ja" }),
    );
  });

  it("sends language zh when Chinese is selected and confirmed", async () => {
    const user = await fillNameAndSubmit();
    await user.click(screen.getByRole("radio", { name: "Chinese (zh)" }));
    expect(screen.getByRole("radio", { name: "Chinese (zh)" })).toBeChecked();
    await user.click(screen.getByRole("button", { name: /create namespace/i }));

    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getAllByText("Chinese (zh)").length).toBeGreaterThan(
      0,
    );
    await user.click(
      within(dialog).getByRole("button", { name: /confirm and create/i }),
    );

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(mockMutate).toHaveBeenCalledWith(
      expect.objectContaining({ name: "sales-data", language: "zh" }),
    );
  });

  it("shows the Chinese option and its confirmation in the Chinese console", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      const user = userEvent.setup();
      render(
        <LocaleProvider>
          <CreateNamespace />
        </LocaleProvider>,
        { wrapper },
      );
      await user.type(
        await screen.findByPlaceholderText("例如：客服工单"),
        "Sales Data",
      );
      // The label comes from the catalogue, not the raw key.
      expect(screen.queryByText("Chinese (zh)")).not.toBeInTheDocument();
      await user.click(screen.getByRole("radio", { name: "中文（zh）" }));
      await user.click(screen.getByRole("button", { name: "创建数据域" }));

      const dialog = screen.getByRole("dialog");
      expect(within(dialog).getAllByText("中文（zh）").length).toBeGreaterThan(
        0,
      );
      await user.click(
        within(dialog).getByRole("button", { name: "确认并创建" }),
      );
      expect(mockMutate).toHaveBeenCalledWith(
        expect.objectContaining({ name: "sales-data", language: "zh" }),
      );
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });

  it("Back closes the confirmation without creating", async () => {
    const user = await fillNameAndSubmit();
    await user.click(screen.getByRole("button", { name: /create namespace/i }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", { name: /back/i }),
    );

    expect(mockMutate).not.toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("shows the language choice and its confirmation in Chinese", async () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      const user = userEvent.setup();
      render(
        <LocaleProvider>
          <CreateNamespace />
        </LocaleProvider>,
        { wrapper },
      );
      await user.type(
        await screen.findByPlaceholderText("例如：客服工单"),
        "Sales Data",
      );
      await user.click(screen.getByRole("radio", { name: "日文（ja）" }));
      expect(
        screen.getByRole("radio", { name: "英文（en）" }),
      ).not.toBeChecked();
      await user.click(screen.getByRole("button", { name: "创建数据域" }));

      const dialog = screen.getByRole("dialog");
      expect(within(dialog).getByText("语言无法更改")).toBeInTheDocument();
      expect(within(dialog).getAllByText("日文（ja）").length).toBeGreaterThan(
        0,
      );
      await user.click(
        within(dialog).getByRole("button", { name: "确认并创建" }),
      );
      // Only the copy is localized; the request still carries the tag.
      expect(mockMutate).toHaveBeenCalledWith(
        expect.objectContaining({ name: "sales-data", language: "ja" }),
      );
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });

  it("closes the confirmation and shows the form error when create fails", async () => {
    mockMutate.mockImplementation(() => {
      mockError = new Error("Namespace already exists");
      capturedOnError?.();
    });
    const user = await fillNameAndSubmit();
    await user.click(screen.getByRole("button", { name: /create namespace/i }));
    await user.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: /confirm and create/i,
      }),
    );

    expect(mockMutate).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(screen.getByText("Error creating namespace")).toBeInTheDocument();
    // Said once, not above the form and below it.
    expect(screen.getAllByText("Namespace already exists")).toHaveLength(1);
  });

  // Somebody whose roles do not include creating a namespace is not given a
  // form to fill in and confirm.
  it("tells somebody who may not create a namespace before they fill in the form", () => {
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      render(
        <LocaleProvider>
          <OwnGrantsFixture
            grants={[
              {
                grantId: "g-1",
                namespaceId: "ns-1",
                principalType: "GROUP",
                principalId: "launchpad-users",
                role: "ontology-analyst",
              } as GrantSummary,
            ]}
          >
            <CreateNamespace />
          </OwnGrantsFixture>
        </LocaleProvider>,
        { wrapper },
      );
      // The page says so in place of the form: no field to fill in, no button
      // to press, and a way back to the list.
      expect(screen.getByTestId("action-not-in-role")).toHaveTextContent(
        "你不能创建数据域创建数据域需要“数据域创建者”角色，由平台管理员授予。需要的话，请联系平台管理员。返回数据域列表",
      );
      expect(screen.queryAllByRole("textbox")).toHaveLength(0);
      expect(screen.queryByRole("button", { name: "创建数据域" })).toBeNull();
      expect(
        screen.getByRole("link", { name: "返回数据域列表" }),
      ).toHaveAttribute("href", "/namespaces");
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });

  // What the service answers a creator it does not let create: a code and the
  // numbers, said here in the reader's language instead of the service's English.
  it.each([
    [
      "the limit, with the numbers the service gave",
      {
        $metadata: { httpStatusCode: 403 },
        message:
          "You have created 5 namespaces and your role allows 5 at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.",
        code: "namespace.creation_limit_reached",
        limit: 5,
        created: 5,
      },
      "已达到可建数量的上限",
      "你已经建了 5 个数据域，你的角色最多允许同时有 5 个。请删除一个不再需要的，或请平台管理员调高你的上限。",
    ],
    [
      "the limit, when only the service's sentence came through",
      {
        $metadata: { httpStatusCode: 403 },
        message:
          "You have created 2 namespaces and your role allows 2 at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.",
      },
      "已达到可建数量的上限",
      "你已经建了 2 个数据域，你的角色最多允许同时有 2 个。请删除一个不再需要的，或请平台管理员调高你的上限。",
    ],
    [
      "no role that creates (the gateway's sentence)",
      {
        $metadata: { httpStatusCode: 403 },
        message:
          "User is not authorized to access this resource with an explicit deny",
      },
      "你不能创建数据域",
      "创建数据域需要“数据域创建者”角色，由平台管理员授予。需要的话，请联系平台管理员。",
    ],
  ])(
    "says why the service refused: %s",
    async (_case, failure, header, sentence) => {
      window.localStorage.setItem("console.language", "zh-CN");
      try {
        mockMutate.mockImplementation(() => {
          mockError = Object.assign(new Error(failure.message), failure);
          capturedOnError?.();
        });
        const user = userEvent.setup();
        render(
          <LocaleProvider>
            <CreateNamespace />
          </LocaleProvider>,
          { wrapper },
        );
        await user.type(
          await screen.findByPlaceholderText("例如：客服工单"),
          "Sales Data",
        );
        await user.click(screen.getByRole("button", { name: "创建数据域" }));
        await user.click(
          within(screen.getByRole("dialog")).getByRole("button", {
            name: "确认并创建",
          }),
        );
        const refused = screen.getByTestId("namespace-create-refused");
        expect(refused).toHaveTextContent(header);
        expect(refused).toHaveTextContent(sentence);
        expect(refused).not.toHaveTextContent(/explicit deny|You have created/);
      } finally {
        window.localStorage.clear();
        document.documentElement.lang = "";
      }
    },
  );

  it("says nothing of the kind to a platform administrator", () => {
    render(
      <OwnGrantsFixture
        grants={[
          {
            grantId: "g-1",
            principalType: "USER",
            principalId: "admin",
            role: "platform-admin",
          } as GrantSummary,
        ]}
      >
        <CreateNamespace />
      </OwnGrantsFixture>,
      { wrapper },
    );
    expect(screen.queryByTestId("action-not-in-role")).toBeNull();
    expect(screen.getAllByRole("textbox").length).toBeGreaterThan(0);
    expect(
      screen.getByRole("button", { name: /create namespace/i }),
    ).toBeEnabled();
  });

  it("does not open the confirmation when validation fails", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.click(screen.getByRole("button", { name: /create namespace/i }));

    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(mockMutate).not.toHaveBeenCalled();
  });
});
