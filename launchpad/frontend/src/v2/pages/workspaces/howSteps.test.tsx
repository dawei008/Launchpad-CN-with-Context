// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import "../../../i18n";
import { setLanguage } from "../../../lib/language";
import { ToastContext } from "../../hooks";
import { WorkspaceCreate } from "./WorkspaceCreate";
import { WorkspaceDetail } from "./WorkspaceDetail";

/**
 * The "how it works" cards number their steps and build each step's key from the number
 * (`…how1`, `…how2`), which the catalogue parity check cannot see. A step without copy is
 * shown to the administrator as the key itself.
 */

const row = {
  id: "second", name: "Second", account_id: "123456789012", region: "cn-north-1",
  is_default: false, bootstrap_status: "registered", external: false,
  resource_visibility: "shared", created_at: "2026-12-01T00:00:00+08:00",
  updated_at: "2026-12-01T00:00:00+08:00",
};

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listWorkspaces: () => Promise.resolve({ workspaces: [row] }),
      getWorkspaceBootstrap: () => Promise.resolve({ job: null }),
      listUsers: () => Promise.resolve({ items: [], total: 0, limit: 50, offset: 0 }),
      getWorkspaceGrants: () => Promise.resolve({ user_ids: [] }),
      hubIdentity: () => Promise.resolve({ account_id: "123456789012", role_arn: null }),
    },
  };
});

function steps(): string[] {
  return Array.from(document.querySelectorAll(".v2-workspaces-how li")).map(
    (item) => item.textContent ?? "",
  );
}

function show(page: JSX.Element) {
  render(
    <MemoryRouter>
      <ToastContext.Provider value={() => undefined}>{page}</ToastContext.Provider>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  setLanguage("en");
});

describe.each(["en", "zh-CN"] as const)("the numbered steps have copy (%s)", (language) => {
  it("on an environment's detail page", async () => {
    setLanguage(language);
    show(<WorkspaceDetail workspaceId="second" />);
    await waitFor(() => expect(steps()).toHaveLength(4));
    for (const text of steps()) expect(text).not.toMatch(/workspacesPage\./);
  });

  it("on the page that registers an environment, cross-account steps included", async () => {
    setLanguage(language);
    show(<WorkspaceCreate />);
    await waitFor(() => expect(steps().length).toBeGreaterThanOrEqual(4));
    for (const text of steps()) expect(text).not.toMatch(/workspacesPage\./);
    // the cross-account card's three steps are built the same way
    for (const n of [1, 2, 3]) {
      const { default: i18n } = await import("../../../i18n");
      expect(i18n.exists(`workspacesPage.create.xaStep${n}`)).toBe(true);
    }
    expect(screen.queryByText(/workspacesPage\./)).toBeNull();
  });
});
