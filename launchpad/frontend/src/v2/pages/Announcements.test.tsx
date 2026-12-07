// @vitest-environment jsdom
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import "../../i18n";
import { AuthContext, type AuthContextValue } from "../../auth/auth-context";
import { ToastContext } from "../hooks";
import { V2Announcements } from "./Announcements";

/**
 * The bell in the top bar is there for everybody. A member who follows it reads the
 * announcements that are published; managing them stays an administrator's.
 */

const published = [
  { id: "a-1", title: "Maintenance on Friday", body: "The console restarts at 22:00.",
    link_url: null, link_label: null, published_at: "2026-12-01T10:00:00+08:00" },
  { id: "a-2", title: "New model registered", body: "Ask an administrator for access.",
    link_url: null, link_label: null, published_at: "2026-11-28T10:00:00+08:00" },
];
const calls: string[] = [];

vi.mock("../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      listAnnouncements: () => {
        calls.push("public");
        return Promise.resolve({ announcements: published, total: published.length });
      },
      manageAnnouncements: () => {
        calls.push("manage");
        return Promise.resolve({ announcements: [], total: 0 });
      },
    },
  };
});

function show(isAdmin: boolean) {
  const auth: AuthContextValue = {
    authRequired: true, username: "someone", userId: "u-1", role: isAdmin ? "admin" : "member",
    email: null, accountExpiresAt: null, isAdmin, can: () => isAdmin,
    logout: async () => undefined,
  };
  render(
    <MemoryRouter initialEntries={["/v2/announcements"]}>
      <AuthContext.Provider value={auth}>
        <ToastContext.Provider value={() => undefined}>
          <V2Announcements />
        </ToastContext.Provider>
      </AuthContext.Provider>
    </MemoryRouter>,
  );
}

afterEach(() => {
  cleanup();
  calls.length = 0;
});

describe("the announcements page behind the bell", () => {
  it("shows a member the published announcements, and nothing about administrators", async () => {
    show(false);
    expect(await screen.findByText("Maintenance on Friday")).toBeTruthy();
    expect(screen.getByText("New model registered")).toBeTruthy();
    expect(screen.getByRole("heading", { level: 1 }).textContent).toBe("Announcements");
    expect(screen.queryByText(/administrator (only|access required)/i)).toBeNull();
    expect(screen.queryByTestId("announcements-forbidden")).toBeNull();
    // a member's page asks for the published ones only
    expect(calls).toEqual(["public"]);
  });

  it("keeps the manager for an administrator", async () => {
    show(true);
    await waitFor(() => expect(calls).toContain("manage"));
    expect(screen.queryByTestId("v2-announcement-reader")).toBeNull();
  });
});
