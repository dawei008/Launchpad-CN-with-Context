// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

// A namespace has a name people read and an identifier programs use. The
// identifier follows the name when the name can give one, and is made up by the
// form when it cannot: a name written only in Chinese is the common case here.

import React from "react";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { CreateNamespace } from "./CreateNamespace";
import { LocaleProvider } from "../i18n/LocaleProvider";
import { NAMESPACE_IDENTIFIER_RE } from "@utils/namespace-identifier";

const mockMutate = vi.fn();

vi.mock("../api-hooks", () => ({
  useCreateNamespace: () => ({
    mutate: mockMutate,
    isPending: false,
    error: null,
  }),
}));

vi.mock("../api-hooks/use-namespace-agent-access", () => ({
  useChangeNamespaceAgentAccess: () => ({ mutate: vi.fn(), isPending: false }),
  isAgentChannelAbsent: () => false,
}));

vi.mock("../auth", () => ({
  useUser: () => ({ user: { userid: "user-123", email: "test@example.com" } }),
}));

vi.mock("@coa/control-plane-client", () => ({
  AccessDeniedError: class AccessDeniedError extends Error {},
  ControlPlaneServiceServiceException: class ControlPlaneServiceServiceException extends Error {},
}));

const wrapper = ({ children }: { children: React.ReactNode }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);

const GENERATED = /^domain-[a-z0-9]{6}$/;

function nameField() {
  return screen.getByRole("textbox", { name: "Namespace name" });
}

function identifierField() {
  return screen.getByRole("textbox", { name: "Identifier" });
}

async function createAndConfirm(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: /create namespace/i }));
  await user.click(
    within(screen.getByRole("dialog")).getByRole("button", {
      name: /confirm and create/i,
    }),
  );
}

describe("CreateNamespace: a name written only in Chinese", () => {
  beforeEach(() => mockMutate.mockReset());

  it("creates the namespace", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "客服工单");
    await createAndConfirm(user);

    expect(mockMutate).toHaveBeenCalledTimes(1);
    const sent = mockMutate.mock.calls[0][0];
    expect(sent.displayName).toBe("客服工单");
    expect(sent.name).toMatch(GENERATED);
    expect(sent.name).toMatch(NAMESPACE_IDENTIFIER_RE);
  });

  it("shows the identifier it made up before anything is created, and says so", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    expect(identifierField()).toHaveValue("");

    await user.type(nameField(), "客服");
    const first = (identifierField() as HTMLInputElement).value;
    expect(first).toMatch(GENERATED);
    expect(
      screen.getByTestId("namespace-identifier-generated"),
    ).toBeInTheDocument();

    // The same one for as long as the form is open, not a new one per keystroke.
    await user.type(nameField(), "工单");
    expect(identifierField()).toHaveValue(first);

    await user.click(screen.getByRole("button", { name: /create namespace/i }));
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("客服工单")).toBeInTheDocument();
    expect(within(dialog).getByText(first)).toBeInTheDocument();
    expect(mockMutate).not.toHaveBeenCalled();
  });

  it("sends the identifier the person wrote instead", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "客服工单");
    await user.clear(identifierField());
    await user.type(identifierField(), "cs-tickets");
    // Theirs from then on: the name no longer changes it.
    await user.type(nameField(), " 2024");
    expect(identifierField()).toHaveValue("cs-tickets");
    await createAndConfirm(user);

    expect(mockMutate).toHaveBeenCalledWith(
      expect.objectContaining({
        name: "cs-tickets",
        displayName: "客服工单 2024",
      }),
    );
  });

  it("takes the identifier from the name's letters when it has enough of them", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "客服工单 CS Tickets");
    expect(identifierField()).toHaveValue("cs-tickets");
    expect(screen.queryByTestId("namespace-identifier-generated")).toBeNull();
  });

  it("makes one up when the name's letters are too few for an identifier", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "客服工单 A");
    expect((identifierField() as HTMLInputElement).value).toMatch(GENERATED);
  });

  it("goes back to its own identifier when the field is left empty", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "Sales Data");
    await user.clear(identifierField());
    expect(identifierField()).toHaveValue("");
    await user.tab();
    expect(identifierField()).toHaveValue("sales-data");
  });

  it("creates it in the Chinese console, with the fields named in Chinese", async () => {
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
        await screen.findByRole("textbox", { name: "数据域名称" }),
        "客服工单",
      );
      expect(
        (screen.getByRole("textbox", { name: "标识符" }) as HTMLInputElement)
          .value,
      ).toMatch(GENERATED);
      expect(
        screen.getByTestId("namespace-identifier-generated"),
      ).toHaveTextContent(
        "名称里没有能组成标识符的字母或数字，这一个是系统生成的，可以修改。",
      );
      await user.click(screen.getByRole("button", { name: "创建数据域" }));
      await user.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "确认并创建",
        }),
      );
      expect(mockMutate).toHaveBeenCalledWith(
        expect.objectContaining({ displayName: "客服工单" }),
      );
    } finally {
      window.localStorage.clear();
      document.documentElement.lang = "";
    }
  });
});

describe("CreateNamespace: an identifier the service would refuse", () => {
  beforeEach(() => mockMutate.mockReset());

  it.each([
    ["shorter than three characters", "ab"],
    ["longer than sixty-four", "a".repeat(65)],
    ["starting with a hyphen", "-tickets"],
    ["ending with a hyphen", "tickets-"],
    ["with a space", "cs tickets"],
    ["with an underscore", "cs_tickets"],
    ["in Chinese", "客服工单"],
  ])("is refused at the field with the rule: %s", async (_case, typed) => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "客服工单");
    await user.clear(identifierField());
    await user.type(identifierField(), typed);
    await user.click(screen.getByRole("button", { name: /create namespace/i }));

    expect(
      screen.getByText(
        "Enter an identifier of 3 to 64 characters: lowercase letters, digits and hyphens, starting and ending with a letter or digit.",
      ),
    ).toBeInTheDocument();
    // The error is the rule; the hint that states it too steps aside.
    expect(screen.queryByText(/^3 to 64 characters/)).toBeNull();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(mockMutate).not.toHaveBeenCalled();
  });

  it("writes capital letters as the lowercase ones the service takes", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "客服工单");
    await user.clear(identifierField());
    await user.type(identifierField(), "CS-Tickets");
    expect(identifierField()).toHaveValue("cs-tickets");
  });

  it("takes a name that begins with a digit, as the service does", async () => {
    const user = userEvent.setup();
    render(<CreateNamespace />, { wrapper });
    await user.type(nameField(), "2024 Sales");
    await createAndConfirm(user);
    expect(mockMutate).toHaveBeenCalledWith(
      expect.objectContaining({ name: "2024-sales" }),
    );
  });
});
