// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from "vitest";

import { DataOverviewError, readDataOverview } from "./data-overview";

/**
 * What the workbench reads of the data semantics centre: one request, the data-domain
 * list, through the data pages' seam, within a time limit. A failure is always a
 * `DataOverviewError` that says how it failed, so the card can offer to try again.
 */
type Answer = { status?: number; body?: unknown } | "fail" | "never";

function serve(answers: Record<string, Answer>) {
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const path = new URL(String(input), window.location.origin).pathname;
    const answer = answers[path];
    if (answer === undefined) return Promise.reject(new Error(`unexpected request: ${path}`));
    if (answer === "fail") return Promise.reject(new TypeError("network"));
    if (answer === "never") {
      // answers only by being aborted, as a hung upstream does
      return new Promise<Response>((_, reject) => {
        init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
    }
    return Promise.resolve(
      new Response(JSON.stringify(answer.body ?? {}), {
        status: answer.status ?? 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const CONFIG = { body: { apiEndpoint: "/api/coa/data" } };
const LIST = "/api/coa/data/namespaces";
const paths = (fetchMock: ReturnType<typeof serve>) =>
  fetchMock.mock.calls.map(([input]) => new URL(String(input), window.location.origin).pathname);

async function failure(run: Promise<unknown>): Promise<DataOverviewError> {
  const error = await run.then(
    () => undefined,
    (reason: unknown) => reason,
  );
  expect(error).toBeInstanceOf(DataOverviewError);
  return error as DataOverviewError;
}

afterEach(() => vi.unstubAllGlobals());

describe("readDataOverview", () => {
  it("one request: the list, with the marker header and no credential; newest change first, deleted ones left out", async () => {
    const fetchMock = serve({
      "/runtime-config.json": CONFIG,
      [LIST]: {
        body: {
          namespaces: [
            { namespaceId: "ns-1", name: "retail-sales", displayName: "零售销售", status: "ACTIVE", sourceCount: 3, updatedAt: "2026-11-30T02:00:00Z" },
            { namespaceId: "ns-2", name: "supply-chain", status: "ARCHIVED", sourceCount: 0, createdAt: "2026-12-01T09:00:00+08:00" },
            { namespaceId: "ns-3", name: "gone", status: "DELETED", updatedAt: "2026-12-02T00:00:00Z" },
            { name: "no-id", status: "ACTIVE" },
          ],
        },
      },
    });
    const overview = await readDataOverview();
    expect(paths(fetchMock)).toEqual(["/runtime-config.json", LIST]);
    const headers = new Headers(fetchMock.mock.calls[1][1]?.headers);
    expect(headers.get("X-Launchpad-Data")).toBe("1");
    expect(headers.has("Authorization")).toBe(false);
    expect(overview.more).toBe(false);
    // 2026-12-01T09:00+08:00 is 01:00Z on the 1st: later than the 30th, whatever the text order
    expect(overview.domains).toEqual([
      { id: "ns-2", name: "supply-chain", displayName: null, status: "ARCHIVED", sourceCount: 0, updatedAt: "2026-12-01T09:00:00+08:00" },
      { id: "ns-1", name: "retail-sales", displayName: "零售销售", status: "ACTIVE", sourceCount: 3, updatedAt: "2026-11-30T02:00:00Z" },
    ]);
  });

  it("a further page exists: said so, and not fetched", async () => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, [LIST]: { body: { namespaces: [], nextToken: "t-2" } } });
    expect(await readDataOverview()).toEqual({ domains: [], more: true });
    expect(paths(fetchMock)).toHaveLength(2);
  });

  it.each([502, 503, 403, 500])("the list answers %i: a failure with that status", async (status) => {
    serve({ "/runtime-config.json": CONFIG, [LIST]: { status, body: { message: "no" } } });
    const error = await failure(readDataOverview());
    expect([error.kind, error.status]).toEqual(["status", status]);
  });

  it("COA does not accept the sign-in, also when asked once more: its own kind of failure, two requests and no third", async () => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, [LIST]: { status: 401, body: { message: "Unauthorized" } } });
    const error = await failure(readDataOverview());
    expect([error.kind, error.status]).toEqual(["sign_in", undefined]);
    expect(paths(fetchMock).filter((path) => path === LIST)).toHaveLength(2);
    const marks = fetchMock.mock.calls
      .filter(([input]) => String(input).endsWith(LIST))
      .map(([, init]) => new Headers(init?.headers).get("X-Launchpad-Data"));
    expect(marks).toEqual(["1", "retry"]);
    // neither refused answer is left unread (the browser would hold both connections)
    const answers = await Promise.all(
      fetchMock.mock.results.filter((_, index) => paths(fetchMock)[index] === LIST).map((result) => result.value as Promise<Response>),
    );
    expect(answers.map((answer) => answer.bodyUsed)).toEqual([true, true]);
  });

  it("an answer that is not a success is let go, not left unread", async () => {
    // an unread body keeps the request under way for the browser: the page never reaches a
    // quiet network, and the stream is held until it is collected
    const fetchMock = serve({ "/runtime-config.json": CONFIG, [LIST]: { status: 503, body: { message: "no" } } });
    await failure(readDataOverview());
    const answer = (await fetchMock.mock.results[paths(fetchMock).indexOf(LIST)].value) as Response;
    expect(answer.bodyUsed).toBe(true);
  });

  it("the request cannot be made, or the deployment names no data API: a network failure", async () => {
    serve({ "/runtime-config.json": CONFIG, [LIST]: "fail" });
    expect((await failure(readDataOverview())).kind).toBe("network");
    serve({ "/runtime-config.json": { status: 404 } });
    expect((await failure(readDataOverview())).kind).toBe("network");
    serve({ "/runtime-config.json": { body: { apiEndpoint: "https://elsewhere.example.com/api" } } });
    expect((await failure(readDataOverview())).kind).toBe("network");
  });

  it("no answer within the limit: a timeout, and the request is aborted", async () => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, [LIST]: "never" });
    const error = await failure(readDataOverview(undefined, 20));
    expect(error.kind).toBe("timeout");
    expect((fetchMock.mock.calls[1][1]?.signal as AbortSignal).aborted).toBe(true);
  });

  it("even the public configuration file hanging does not hold the card", async () => {
    serve({ "/runtime-config.json": "never" });
    expect((await failure(readDataOverview(undefined, 20))).kind).toBe("timeout");
  });

  it("the page going away ends the request", async () => {
    const fetchMock = serve({ "/runtime-config.json": CONFIG, [LIST]: "never" });
    const leaving = new AbortController();
    const run = failure(readDataOverview(leaving.signal, 5_000));
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2));
    leaving.abort();
    expect((await run).kind).toBe("network");
  });
});
