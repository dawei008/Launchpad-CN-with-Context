// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import i18next from "i18next";
import { initReactI18next } from "react-i18next";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import type { ConsoleUser } from "../../../lib/api";
import en from "../../../locales/en/common.json";
import zh from "../../../locales/zh-CN/common.json";
import { ToastContext } from "../../hooks";
import { DataAccessCard } from "./DataAccess";
import { createDataService } from "./dataService.fake";
import { printedCodes } from "./printedCodes.testing";

/**
 * "Roles in the data service" on an account's page: what the account reaches there, read
 * and changed by the administrator who is looking, as themselves. The data service behind
 * these tests answers a caller the way COA does (`dataService.fake.ts`), so each test is
 * one kind of administrator looking at the same account.
 */
const LI = "li-wei@example.com";
const li = { id: "u-2", username: "li-wei", email: LI, role: "member", state: "active", status: "active" } as unknown as ConsoleUser;

let service: ReturnType<typeof createDataService>;
const directory = { known: true, groups: ["launchpad-users"] as string[], asked: [] as string[] };
const toasts: [string, string][] = [];

vi.mock("../../../lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../../lib/api")>();
  return {
    ...actual,
    api: {
      ...actual.api,
      userGroups: (id: string) => {
        directory.asked.push(id);
        return Promise.resolve({ known: directory.known, groups: directory.known ? directory.groups : [] });
      },
    },
  };
});

function show() {
  return render(
    <MemoryRouter>
      <ToastContext.Provider value={(tone, text) => toasts.push([tone, text])}>
        <div className="v2">
          <DataAccessCard user={li} />
        </div>
      </ToastContext.Provider>
    </MemoryRouter>,
  );
}

const chip = (role: string) => screen.getByTestId(`v2-users-data-platform-toggle-${role}`) as HTMLButtonElement;
const tableRows = () =>
  within(screen.getByTestId("v2-users-data-domains"))
    .getAllByRole("row")
    .slice(1)
    .map((row) => within(row).getAllByRole("cell").slice(0, 3).map((cell) => cell.textContent));

beforeAll(async () => {
  // jsdom has no layout: the dropdown scrolls its active option into view
  Element.prototype.scrollIntoView = () => undefined;
  await i18next.use(initReactI18next).init({
    lng: "en", fallbackLng: "en", resources: { en: { common: en }, "zh-CN": { common: zh } },
    defaultNS: "common", interpolation: { escapeValue: false },
  });
});

beforeEach(async () => {
  await i18next.changeLanguage("en");
  service = createDataService();
  service.domains = [
    { namespaceId: "ns-sales", name: "sales", displayName: "Sales" },
    { namespaceId: "ns-supply", name: "supply", displayName: "Supply" },
  ];
  service.grants = [
    { grantId: "pg-root", namespaceId: "GLOBAL", principalType: "User", principalId: "root@example.com", role: "platform-admin" },
    { grantId: "pg-v", namespaceId: "GLOBAL", principalType: "User", principalId: "viewer@example.com", role: "platform-viewer" },
    { grantId: "g-1", namespaceId: "ns-sales", principalType: "User", principalId: LI, role: "data-steward" },
    { grantId: "g-2", namespaceId: "ns-sales", principalType: "Group", principalId: "launchpad-users", role: "data-analyst" },
    { grantId: "g-3", namespaceId: "ns-sales", principalType: "User", principalId: "wang@example.com", role: "namespace-owner" },
    { grantId: "g-4", namespaceId: "ns-supply", principalType: "User", principalId: LI, role: "ontology-analyst", tableAllowlist: ["orders"] },
  ];
  directory.known = true;
  directory.groups = ["launchpad-users"];
  directory.asked.length = 0;
  toasts.length = 0;
  vi.stubGlobal("fetch", vi.fn(service.fetch));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a platform administrator of the data service looks at an account", () => {
  it("sees its groups, its role on each data domain and where each comes from", async () => {
    show();
    await screen.findByTestId("v2-users-data-domains");
    expect(directory.asked).toEqual(["u-2"]);
    expect(screen.getByTestId("v2-users-data-groups").textContent).toContain("launchpad-users");
    expect(tableRows()).toEqual([
      ["Sales", "Data Steward", "Granted directly"],
      ["Sales", "Data Analyst", "Through group launchpad-users"],
      ["Supply", "Ontology AnalystTables or columns restricted", "Granted directly"],
    ]);
    // one sentence says what a role allows
    expect(screen.getByTestId("v2-users-data-domains").textContent).toContain("Grants no role and does not change the namespace's own settings.");
    // a grant made to a group is not revoked for one member; a direct one is
    expect(screen.queryByTestId("v2-users-data-domain-take-g-2")).toBeNull();
    expect(screen.getByTestId("v2-users-data-domain-take-g-1")).toBeTruthy();
    // tables and columns are set on the data domain's own page
    expect(screen.getByTestId("v2-users-data-domain-open-g-4").getAttribute("href")).toBe("/namespaces/ns-supply/permissions");
    expect(screen.queryByTestId("v2-users-data-platform-readonly")).toBeNull();
    expect(service.writes()).toEqual([]);
    // roles are said by their names: no id of a role is printed on the card
    expect(printedCodes(screen.getByTestId("v2-users-data-access").textContent)).toEqual([]);
  });

  it("grants a platform role only after the confirmation, to the account's principal", async () => {
    show();
    await screen.findByTestId("v2-users-data-platform");
    expect(chip("platform-viewer").getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(chip("platform-viewer"));
    expect(screen.getByTestId("v2-confirm").textContent).toContain("Grant “Platform Viewer” to li-wei?");
    expect(service.writes()).toEqual([]);
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(chip("platform-viewer").getAttribute("aria-pressed")).toBe("true"));
    expect(service.writes()).toEqual([
      { method: "POST", path: "/grants", body: { principalType: "User", principalId: LI, role: "platform-viewer" } },
    ]);
    expect(toasts).toEqual([["success", "li-wei now holds: Platform Viewer"]]);
    // and takes it back the same way
    fireEvent.click(chip("platform-viewer"));
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(chip("platform-viewer").getAttribute("aria-pressed")).toBe("false"));
    expect(service.writes().at(-1)?.method).toBe("DELETE");
  });

  it("a platform role a group gives is shown with the group and cannot be taken from one member", async () => {
    directory.groups = ["Admin", "launchpad-users"];
    service.grants.push({ grantId: "pg-ops", namespaceId: "GLOBAL", principalType: "Group", principalId: "Admin", role: "platform-admin" });
    show();
    const row = await screen.findByTestId("v2-users-data-platform-platform-admin");
    expect(row.textContent).toContain("Through group Admin");
    expect(chip("platform-admin").getAttribute("aria-pressed")).toBe("true");
    expect(chip("platform-admin").disabled).toBe(true);
  });

  it("revokes a role on a data domain after saying what goes with it", async () => {
    show();
    fireEvent.click(await screen.findByTestId("v2-users-data-domain-take-g-4"));
    const dialog = screen.getByTestId("v2-confirm");
    expect(dialog.textContent).toContain("Revoke “Ontology Analyst” on the data domain “Supply” from li-wei?");
    expect(dialog.textContent).toContain("The table and column restrictions of this grant go with it");
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(tableRows().map((row) => row[0])).toEqual(["Sales", "Sales"]));
    expect(service.writes()).toEqual([{ method: "DELETE", path: "/namespaces/ns-supply/grants/g-4", body: undefined }]);
  });

  it("grants a role on a data domain: the role alone, from the roles the data service lists", async () => {
    show();
    fireEvent.click(await screen.findByTestId("v2-users-data-domain-grant"));
    const dialog = screen.getByTestId("v2-users-data-domain-dialog");
    expect((screen.getByTestId("v2-users-data-domain-submit") as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByTestId("v2-users-data-domain-pick"));
    fireEvent.click(within(dialog).getByRole("option", { name: "Supply" }));
    // the roles are the chosen data domain's, asked of the data service
    await waitFor(() => expect((screen.getByTestId("v2-users-data-role-pick") as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(screen.getByTestId("v2-users-data-role-pick"));
    expect(within(dialog).queryByRole("option", { name: "Data Analyst" })).toBeTruthy();
    // the service identity's role is not for a person; a custom role keeps the name COA gave it
    expect(within(dialog).queryByRole("option", { name: "MCP Service Reader" })).toBeNull();
    expect(within(dialog).getByRole("option", { name: "Regional Auditor" })).toBeTruthy();
    fireEvent.click(within(dialog).getByRole("option", { name: "Data Analyst" }));
    expect(dialog.textContent).toContain("Source tables, columns, the ontology and the generated SQL are withheld.");
    fireEvent.click(screen.getByTestId("v2-users-data-domain-submit"));
    await waitFor(() => expect(screen.queryByTestId("v2-users-data-domain-dialog")).toBeNull());
    expect(service.writes()).toEqual([
      { method: "POST", path: "/namespaces/ns-supply/grants", body: { principalType: "User", principalId: LI, role: "data-analyst" } },
    ]);
    await waitFor(() => expect(tableRows().map((row) => row[1])).toContain("Data Analyst"));
  });
});

describe("an administrator of the console who is not one of the data service", () => {
  it("a platform viewer reads everything and changes nothing: the controls are off and the page says why", async () => {
    service.caller = { email: "viewer@example.com", groups: [] };
    show();
    await screen.findByTestId("v2-users-data-domains");
    expect(tableRows().length).toBe(3);
    expect(chip("platform-admin").disabled).toBe(true);
    expect(chip("platform-viewer").disabled).toBe(true);
    expect(screen.getByTestId("v2-users-data-platform-readonly").textContent).toContain("not grant or revoke them");
    expect((screen.getByTestId("v2-users-data-domain-grant") as HTMLButtonElement).disabled).toBe(true);
    expect((screen.getByTestId("v2-users-data-domain-take-g-1") as HTMLButtonElement).disabled).toBe(true);
    expect(service.writes()).toEqual([]);
  });

  it("the owner of one data domain sees that one, is told the rest was not read, and grants only there", async () => {
    service.caller = { email: "wang@example.com", groups: [] };
    show();
    await screen.findByTestId("v2-users-data-domains");
    expect(tableRows().map((row) => row[0])).toEqual(["Sales", "Sales"]);
    expect(screen.getByTestId("v2-users-data-domains-partial").textContent).toContain("only the 1 data domain you reach yourself was read");
    expect(screen.getByTestId("v2-users-data-platform-unread").textContent).toContain("only a holder of one reads them");
    expect(screen.queryByTestId("v2-users-data-platform")).toBeNull();
    expect((screen.getByTestId("v2-users-data-domain-take-g-1") as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(screen.getByTestId("v2-users-data-domain-grant"));
    // one data domain to grant in: it is chosen already
    expect(screen.getByTestId("v2-users-data-domain-pick").textContent).toContain("Sales");
  });

  it("somebody without a role there is told that the data service shows them nothing", async () => {
    service.caller = { email: "nobody@example.com", groups: [] };
    show();
    expect((await screen.findByTestId("v2-users-data-domains-refused")).textContent).toContain("You hold no role in the data service");
    expect(screen.queryByTestId("v2-users-data-domains")).toBeNull();
    expect((screen.getByTestId("v2-users-data-domain-grant") as HTMLButtonElement).disabled).toBe(true);
  });

  it("what the data service refuses is said, and the page reads the account again", async () => {
    // the page thought this administrator may (a role taken from them a moment ago)
    show();
    await screen.findByTestId("v2-users-data-platform");
    service.grants = service.grants.filter((grant) => grant.grantId !== "pg-root");
    service.grants.push({ grantId: "pg-root-v", namespaceId: "GLOBAL", principalType: "User", principalId: "root@example.com", role: "platform-viewer" });
    fireEvent.click(chip("platform-viewer"));
    fireEvent.click(screen.getByTestId("v2-confirm-ok"));
    await waitFor(() => expect(toasts.length).toBe(1));
    expect(toasts[0][0]).toBe("error");
    expect(toasts[0][1]).toContain("You are not a platform administrator of the data service");
    expect(service.grants.some((grant) => grant.principalId === LI && grant.role === "platform-viewer")).toBe(false);
  });

  it("the built-in administrator is told it has no identity there", async () => {
    service.caller = { email: null, groups: [] };
    show();
    expect((await screen.findByTestId("v2-users-data-access-why")).textContent).toContain("has no identity at the data service");
    expect(screen.queryByTestId("v2-users-data-domain-grant")).toBeNull();
  });
});

describe("what the page does not know, it says", () => {
  it("groups the identity provider did not report: only direct grants, and a sentence that says so", async () => {
    directory.known = false;
    show();
    await screen.findByTestId("v2-users-data-domains");
    expect(screen.getByTestId("v2-users-data-groups-unknown").textContent).toContain("access it has through a group is not");
    expect(tableRows().map((row) => row[2])).toEqual(["Granted directly", "Granted directly"]);
  });

  it("a data domain whose grants were not shown is named", async () => {
    service.sealed.add("ns-supply");
    show();
    expect((await screen.findByTestId("v2-users-data-domains-unread")).textContent).toContain("Supply");
  });

  it("renders nothing where the deployment has no data pages", async () => {
    service.present = false;
    const { container } = show();
    await waitFor(() => expect(container.querySelector("[data-testid='v2-users-data-access']")).toBeNull());
  });

  it("reads the same in Chinese", async () => {
    await i18next.changeLanguage("zh-CN");
    window.localStorage.setItem("console.language", "zh-CN");
    try {
      show();
      await screen.findByTestId("v2-users-data-domains");
      expect(tableRows()[1]).toEqual(["Sales", "数据分析师", "来自用户组 launchpad-users"]);
      expect(screen.getByTestId("v2-users-data-access").textContent).toContain("能看哪些表、哪些列被限制，在各数据域自己的权限页里设置");
      expect(printedCodes(screen.getByTestId("v2-users-data-access").textContent)).toEqual([]);
    } finally {
      window.localStorage.removeItem("console.language");
    }
  });
});
