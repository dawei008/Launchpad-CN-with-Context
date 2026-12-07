// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it, vi } from "vitest";
import type { ApiClient } from "../components/ApiClientProvider";
import {
  downloadOntology,
  fetchJsonFromUrl,
  fetchTurtleFromUrl,
} from "../services/ontology-engine";
import {
  fetchDownloadReference,
  isDownloadReference,
} from "./download-reference";

const ORIGIN = "https://203.0.113.10:8443";
const TICKET = "ontology.kq3mVtq0c1mB7m2yX9d4T8uZp5aEwR6sLhJ0nQfYgI4";
const REFERENCE = `/files/${TICKET}`;
const PRESIGNED =
  "https://coa-dev-artifacts.s3.us-east-1.amazonaws.com/proposals/ns/p/latest/ontology.ttl?X-Amz-Signature=abc";

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("isDownloadReference", () => {
  it("recognises a ticket path on this origin", () => {
    expect(isDownloadReference(REFERENCE)).toBe(true);
    expect(isDownloadReference(`/files/metric.${"A".repeat(43)}`)).toBe(true);
  });

  it.each([
    PRESIGNED,
    `${ORIGIN}${REFERENCE}`, // absolute, even of this origin: the API never returns that
    `//evil.example/files/${TICKET}`,
    `/files/${TICKET}?next=https://evil.example`,
    `/files/${TICKET}#x`,
    `/files/${TICKET}/more`,
    `/files/../api/namespaces`,
    "/files/",
    "/files",
    `/Files/${TICKET}`,
    ` /files/${TICKET}`,
    "",
    null,
    undefined,
    42,
  ])("does not take %s for one", (value) => {
    expect(isDownloadReference(value)).toBe(false);
  });
});

describe("fetchDownloadReference", () => {
  it("redeems the ticket at the console's address with the session and no token", async () => {
    const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(
      async () => new Response("@prefix : <#> ."),
    );
    vi.stubGlobal("fetch", fetchMock);
    const response = await fetchDownloadReference(REFERENCE);
    expect(await response.text()).toBe("@prefix : <#> .");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${window.location.origin}/api/coa/files/${TICKET}`);
    expect(init.method).toBe("GET");
    expect(init.credentials).toBe("same-origin");
    expect(init.redirect).toBe("error");
    expect(init.cache).toBe("no-store");
    const headers = init.headers as Headers;
    expect([...headers.keys()].map((name) => name.toLowerCase())).toEqual([
      "x-launchpad-data",
    ]);
  });

  it("sends nothing for anything that is not a reference", async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    for (const target of [
      PRESIGNED,
      `//evil.example/files/${TICKET}`,
      `/files/${TICKET}?x=1`,
      `/files/../api/auth/status`,
      `/files/a/b`,
      `${ORIGIN}${REFERENCE}`,
    ]) {
      await expect(fetchDownloadReference(target)).rejects.toThrow(
        "Not a download reference",
      );
    }
    expect(fetchMock).not.toHaveBeenCalled();
  });
});

describe("artifacts behind a download reference", () => {
  function client(response: () => Response) {
    const fetchDownload = vi.fn<(reference: string) => Promise<Response>>(
      async () => response(),
    );
    const api: ApiClient = {
      get: vi.fn(async () => ({ downloadUrl: REFERENCE })) as ApiClient["get"],
      post: vi.fn() as ApiClient["post"],
      put: vi.fn() as ApiClient["put"],
      del: vi.fn() as ApiClient["del"],
      fetchDownload,
    };
    return { api, fetchDownload };
  }

  it("are redeemed through the signed-in client and read as text", async () => {
    const plainFetch = vi.fn();
    vi.stubGlobal("fetch", plainFetch);
    const { api, fetchDownload } = client(
      () => new Response("@prefix ex: <http://example.org/> ."),
    );
    expect(await fetchTurtleFromUrl(REFERENCE, api)).toBe(
      "@prefix ex: <http://example.org/> .",
    );
    expect(fetchDownload).toHaveBeenCalledWith(REFERENCE);
    expect(plainFetch).not.toHaveBeenCalled(); // never fetched without the token
  });

  it("are read as JSON", async () => {
    const { api } = client(() => new Response('{"matches": [1, 2]}'));
    expect(await fetchJsonFromUrl(REFERENCE, api)).toEqual({ matches: [1, 2] });
  });

  it("an HTML body is still only a string: nothing is rendered or navigated to", async () => {
    const open = vi.spyOn(window, "open");
    const createObjectURL = vi.fn();
    vi.stubGlobal("URL", { ...URL, createObjectURL });
    const page = "<html><script>alert(document.cookie)</script></html>";
    const { api } = client(
      () => new Response(page, { headers: { "Content-Type": "text/html" } }),
    );
    const before = document.body.innerHTML;
    expect(await fetchTurtleFromUrl(REFERENCE, api)).toBe(page);
    expect(document.body.innerHTML).toBe(before);
    expect(document.querySelectorAll("iframe, script")).toHaveLength(0);
    expect(open).not.toHaveBeenCalled();
    expect(createObjectURL).not.toHaveBeenCalled();
  });

  it("a spent or expired ticket is an error that does not quote the ticket", async () => {
    const { api } = client(
      () =>
        new Response('{"message":"Download link expired or already used"}', {
          status: 410,
          statusText: "Gone",
        }),
    );
    const failure = await fetchTurtleFromUrl(REFERENCE, api).catch(
      (e: Error) => e,
    );
    expect(failure).toBeInstanceOf(Error);
    expect((failure as Error).message).toContain("410");
    expect((failure as Error).message).not.toContain(TICKET);

    const broken = client(() => new Response("not json"));
    const parseFailure = await fetchJsonFromUrl(REFERENCE, broken.api).catch(
      (e: Error) => e,
    );
    expect((parseFailure as Error).message).not.toContain(TICKET);
  });

  it("cannot be followed without the signed-in client", async () => {
    const plainFetch = vi.fn();
    vi.stubGlobal("fetch", plainFetch);
    await expect(fetchTurtleFromUrl(REFERENCE)).rejects.toThrow(
      "signed-in API client",
    );
    await expect(fetchJsonFromUrl(REFERENCE, {} as ApiClient)).rejects.toThrow(
      "signed-in API client",
    );
    expect(plainFetch).not.toHaveBeenCalled();
  });

  it("the ontology download follows the reference the API returned", async () => {
    const { api, fetchDownload } = client(
      () => new Response("@prefix : <#> ."),
    );
    expect(await downloadOntology(api, "ns-1", "http://example.org/o")).toBe(
      "@prefix : <#> .",
    );
    expect(fetchDownload).toHaveBeenCalledWith(REFERENCE);
  });
});

describe("presigned URLs (stock deployments)", () => {
  it("are fetched plainly: no token, no client needed", async () => {
    const plainFetch = vi.fn(async () => new Response("@prefix : <#> ."));
    vi.stubGlobal("fetch", plainFetch);
    const fetchDownload = vi.fn();
    const api = { fetchDownload } as unknown as ApiClient;
    expect(await fetchTurtleFromUrl(PRESIGNED)).toBe("@prefix : <#> .");
    expect(await fetchTurtleFromUrl(PRESIGNED, api)).toBe("@prefix : <#> .");
    expect(plainFetch).toHaveBeenCalledTimes(2);
    expect(plainFetch).toHaveBeenNthCalledWith(1, PRESIGNED);
    expect(plainFetch).toHaveBeenNthCalledWith(2, PRESIGNED);
    expect(fetchDownload).not.toHaveBeenCalled();
  });
});
