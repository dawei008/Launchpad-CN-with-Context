// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";

import { readDataEntitlement, readDataPlatformRole } from "./data-entitlement";

/**
 * What the shell asks COA before it lists the data semantics centre.
 * Only a definite "this
 * person holds no grant" hides the centre; anything else leaves it listed.
 */
type Answer = { status?: number; body?: unknown } | "fail";

function serve(answers: Record<string, Answer>) {
  const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), window.location.origin).pathname;
    const answer = answers[path];
    if (answer === undefined) throw new Error(`unexpected request: ${path}`);
    if (answer === "fail") throw new TypeError("network");
    void init;
    return new Response(JSON.stringify(answer.body ?? {}), {
      status: answer.status ?? 200,
      headers: { "Content-Type": "application/json" },
    });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const CONFIG = { body: { apiEndpoint: "/api/coa/data" } };
const paths = (fetchMock: ReturnType<typeof serve>) =>
  fetchMock.mock.calls.map(([input]) => new URL(String(input), window.location.origin).pathname);

afterEach(() => vi.unstubAllGlobals());

describe("readDataEntitlement", () => {
  it("the data-domain list answers: listed, and the person's grants are not even asked", async () => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, "/api/coa/data/namespaces": { body: { namespaces: [] } } });
    expect(await readDataEntitlement()).toBe("open");
    expect(paths(fetchMock)).toEqual(["/runtime-config.json", "/api/coa/data/namespaces"]);
  });

  it("the list is refused and the person's own grants are an empty list: not listed", async () => {
    serve({
      "/runtime-config.json": CONFIG,
      "/api/coa/data/namespaces": { status: 403, body: { message: "no role" } },
      "/api/coa/data/principals/me/grants": { body: { grants: [] } },
    });
    expect(await readDataEntitlement()).toBe("none");
  });

  it("the list is refused but the person does hold a grant: the refusal was about something else", async () => {
    serve({
      "/runtime-config.json": CONFIG,
      "/api/coa/data/namespaces": { status: 403 },
      "/api/coa/data/principals/me/grants": { body: { grants: [{ roleId: "viewer" }] } },
    });
    expect(await readDataEntitlement()).toBe("open");
  });

  it.each([
    ["data_pages.not_supported", 503],
    ["data_pages.no_identity", 403],
  ])("the console's host says the data pages are never served for this account (%s): not listed", async (code, status) => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, "/api/coa/data/namespaces": { status, body: { code } } });
    expect(await readDataEntitlement()).toBe("none");
    expect(paths(fetchMock)).not.toContain("/api/coa/data/principals/me/grants");
  });

  it.each([
    ["no runtime configuration is deployed", { "/runtime-config.json": { status: 404 } }],
    ["the configuration names no API", { "/runtime-config.json": { body: { region: "cn-northwest-1" } } }],
    ["the list fails for another reason", { "/runtime-config.json": CONFIG, "/api/coa/data/namespaces": { status: 502 } }],
    ["the grants cannot be read", {
      "/runtime-config.json": CONFIG,
      "/api/coa/data/namespaces": { status: 403 },
      "/api/coa/data/principals/me/grants": { status: 500 },
    }],
    ["the network fails", { "/runtime-config.json": "fail" }],
  ] as Array<[string, Record<string, Answer>]>)("%s: stays listed, the page says what is wrong", async (_case, answers) => {
    serve(answers);
    expect(await readDataEntitlement()).toBe("open");
  });

  it("never requests an address on another site, whatever the configuration says", async () => {
    for (const apiEndpoint of ["https://elsewhere.example/api", "//elsewhere.example/api"]) {
      const fetchMock = serve({ "/runtime-config.json": { body: { apiEndpoint } } });
      expect(await readDataEntitlement()).toBe("open");
      expect(paths(fetchMock)).toEqual(["/runtime-config.json"]);
    }
  });

  it("asks with the session cookie and the console's marker, and no credential of its own", async () => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, "/api/coa/data/namespaces": { body: {} } });
    await readDataEntitlement();
    const [, init] = fetchMock.mock.calls[1];
    const headers = new Headers(init?.headers);
    expect(headers.get("X-Launchpad-Data")).toBe("1");
    expect(headers.has("Authorization")).toBe(false);
    expect(init?.credentials).toBe("same-origin");
  });
});

/**
 * Whether "My access" offers the list of the data service's platform roles: to a holder
 * of one of its two cross-data-domain platform roles, by COA's own word about the person.
 */
describe("readDataPlatformRole", () => {
  const GRANTS = "/api/coa/data/principals/me/grants";
  const answer = (grants: unknown, status = 200): Record<string, Answer> => ({
    "/runtime-config.json": CONFIG,
    [GRANTS]: { status, body: { grants } },
  });

  it.each([
    ["a platform administrator", [{ role: "platform-admin", namespaceId: "GLOBAL" }], true],
    ["a platform viewer", [{ role: "platform-viewer" }], true],
    ["somebody whose group holds a platform role", [{ role: "ontology-analyst", namespaceId: "ns-1" }, { role: "platform-admin", principalType: "Group" }], true],
    ["an owner of a data domain", [{ role: "namespace-owner", namespaceId: "ns-1" }], false],
    ["a business user", [{ role: "ontology-analyst", namespaceId: "ns-1" }], false],
    ["somebody without a grant", [], false],
    ["an answer that is no list", { role: "platform-admin" }, false],
  ] as Array<[string, unknown, boolean]>)("%s", async (_who, grants, holds) => {
    const fetchMock = serve(answer(grants));
    expect(await readDataPlatformRole()).toBe(holds);
    // one request to COA, the one it answers for everyone
    expect(paths(fetchMock)).toEqual(["/runtime-config.json", GRANTS]);
  });

  it.each([
    ["COA refuses", answer([], 403)],
    ["COA fails", answer([], 502)],
    ["the network fails", { "/runtime-config.json": CONFIG, [GRANTS]: "fail" as const }],
    ["no data pages are deployed", { "/runtime-config.json": { status: 404 } }],
  ] as Array<[string, Record<string, Answer>]>)("%s: not listed", async (_case, answers) => {
    serve(answers);
    expect(await readDataPlatformRole()).toBe(false);
  });

  it("never requests an address on another site", async () => {
    const fetchMock = serve({ "/runtime-config.json": { body: { apiEndpoint: "https://elsewhere.example/api" } } });
    expect(await readDataPlatformRole()).toBe(false);
    expect(paths(fetchMock)).toEqual(["/runtime-config.json"]);
  });
});
