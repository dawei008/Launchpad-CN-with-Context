// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  DATA_REQUEST_HEADER,
  DATA_REQUEST_RETRY,
  SESSION_LOST_EVENT,
  SIGN_IN_AGAIN_CODE,
  SIGN_IN_AGAIN_MESSAGE,
  dataFetch,
  dataHeaders,
  sameOrigin,
} from "./session";

const HERE = window.location.origin;

describe("sameOrigin", () => {
  it.each([
    ["/api/coa/data/namespaces", `${HERE}/api/coa/data/namespaces`],
    [`${HERE}/api/coa/data/x?y=1`, `${HERE}/api/coa/data/x?y=1`],
    ["api/coa/data", `${HERE}/api/coa/data`],
  ])("accepts %s", (url, expected) => {
    expect(sameOrigin(url)).toBe(expected);
  });

  it.each([
    "https://evil.example/api/coa/data",
    "//evil.example/api/coa/data",
    "/\\evil.example/api",
    `${HERE.replace("http:", "https:")}/api/coa/data`, // another scheme is another origin
    `${HERE.replace(/:\d+$/, "")}:8443/api/coa/data`, // and so is another port
    HERE.replace("//", "//user:secret@") + "/api/coa/data",
    "javascript:alert(1)",
    "data:text/plain,x",
    "http://[",
  ])("refuses %s", (url) => {
    expect(() => sameOrigin(url)).toThrow("Not an address on this site");
  });
});

describe("dataHeaders", () => {
  it("adds the marker and removes any Authorization header, however it was spelled or passed", () => {
    for (const init of [
      { Authorization: "Bearer a.b.c", Accept: "application/json" },
      { authorization: "Bearer a.b.c", Accept: "application/json" },
      [
        ["AUTHORIZATION", "Bearer a.b.c"],
        ["Accept", "application/json"],
      ] as [string, string][],
      new Headers({ Authorization: "Basic eDp5", Accept: "application/json" }),
    ]) {
      const headers = dataHeaders(init);
      expect(headers.has("Authorization")).toBe(false);
      expect(headers.get(DATA_REQUEST_HEADER)).toBe("1");
      expect(headers.get("Accept")).toBe("application/json");
    }
    expect(dataHeaders().get("X-Launchpad-Data")).toBe("1");
  });

  it("a caller cannot turn the marker off", () => {
    expect(dataHeaders({ "X-Launchpad-Data": "0" }).get("X-Launchpad-Data")).toBe("1");
  });
});

describe("dataFetch", () => {
  let fetchMock: ReturnType<typeof vi.fn<(url: string, init: RequestInit) => Promise<Response>>>;
  let heard: ReturnType<typeof vi.fn>;
  beforeEach(() => {
    fetchMock = vi.fn(async () => new Response("{}"));
    vi.stubGlobal("fetch", fetchMock);
    heard = vi.fn();
    window.addEventListener(SESSION_LOST_EVENT, heard);
  });
  afterEach(() => {
    window.removeEventListener(SESSION_LOST_EVENT, heard);
    vi.unstubAllGlobals();
  });

  it("sends the request to this origin with the session cookie as the one credential", async () => {
    const controller = new AbortController();
    await dataFetch("/api/coa/data/namespaces", {
      method: "POST",
      body: "{}",
      headers: { "Content-Type": "application/json", Authorization: "Bearer a.b.c" },
      signal: controller.signal,
      // a caller's own choices do not widen the request
      credentials: "include",
      redirect: "follow",
    });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe(`${HERE}/api/coa/data/namespaces`);
    expect(init.method).toBe("POST");
    expect(init.body).toBe("{}");
    expect(init.signal).toBe(controller.signal);
    expect(init.credentials).toBe("same-origin");
    expect(init.redirect).toBe("error");
    const headers = init.headers as Headers;
    expect(headers.get("Content-Type")).toBe("application/json");
    expect(headers.get("X-Launchpad-Data")).toBe("1");
    expect(headers.has("Authorization")).toBe(false);
  });

  it("sends nothing to another origin", async () => {
    await expect(dataFetch("https://evil.example/api/coa/data")).rejects.toThrow(
      "Not an address on this site",
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    [401, '{"code": "auth.required", "message": "请先登录控制台。"}', 1],
    [401, '{"code": "auth.sign_in_again", "message": "m"}', 1],
    [403, '{"code": "auth.required"}', 0],
    [200, '{"code": "auth.required"}', 0],
    [503, '{"code": "data_pages.unavailable"}', 0],
  ])(
    "status %i with body %s tells the console %i time(s), and the caller still reads the body",
    async (status, body, times) => {
      fetchMock.mockResolvedValue(new Response(body, { status }));
      const response = await dataFetch("/api/coa/data/namespaces");
      expect(heard).toHaveBeenCalledTimes(times);
      expect(response.status).toBe(status);
      expect(await response.text()).toBe(body);
      expect(fetchMock).toHaveBeenCalledTimes(1);
    },
  );

  // COA's entry answers 401 when it does not accept what the console's host put on the
  // request: the host keeps that for some minutes, and it can end meanwhile.
  const ENTRY_401 = ['{"message": "Unauthorized"}', '{"code": 401}', "not json", "null", ""];
  const markers = () => fetchMock.mock.calls.map(([, init]) => (init.headers as Headers).get("X-Launchpad-Data"));

  it.each(ENTRY_401)("a 401 of COA's entry (%j) is sent once more, marked, and the caller reads the second answer", async (body) => {
    fetchMock
      .mockResolvedValueOnce(new Response(body, { status: 401 }))
      .mockResolvedValueOnce(new Response('{"namespaces": []}'));
    const response = await dataFetch("/api/coa/data/namespaces", {
      method: "POST",
      body: '{"name": "x"}',
      headers: { "Content-Type": "application/json", Authorization: "Bearer a.b.c" },
    });
    expect(response.status).toBe(200);
    expect(await response.text()).toBe('{"namespaces": []}');
    expect(markers()).toEqual(["1", DATA_REQUEST_RETRY]);
    // the same request, to the same address, still without a credential of the page's
    const [[firstUrl, first], [secondUrl, second]] = fetchMock.mock.calls;
    expect(secondUrl).toBe(firstUrl);
    expect([second.method, second.body, second.credentials, second.redirect]).toEqual(["POST", '{"name": "x"}', "same-origin", "error"]);
    expect((second.headers as Headers).get("Content-Type")).toBe("application/json");
    expect((second.headers as Headers).has("Authorization")).toBe(false);
    expect((first.headers as Headers).has("Authorization")).toBe(false);
    // nobody is sent to the sign-in page
    expect(heard).not.toHaveBeenCalled();
  });

  it("a second 401 is answered in words — sign out and sign in again — and never sent a third time", async () => {
    fetchMock.mockImplementation(async () => new Response('{"message": "Unauthorized"}', { status: 401 }));
    const response = await dataFetch("/api/coa/data/namespaces");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(response.status).toBe(401);
    expect(await response.json()).toEqual({ code: SIGN_IN_AGAIN_CODE, message: SIGN_IN_AGAIN_MESSAGE });
    expect(SIGN_IN_AGAIN_MESSAGE).toContain("请退出登录后重新登录");
    expect(SIGN_IN_AGAIN_MESSAGE).toContain("sign out and sign in again");
    // the console's session is good: the person stays where they are
    expect(heard).not.toHaveBeenCalled();
  });

  it("the second send finds the console's session over: the sign-in page, as for any request", async () => {
    fetchMock
      .mockResolvedValueOnce(new Response('{"message": "Unauthorized"}', { status: 401 }))
      .mockResolvedValueOnce(new Response('{"code": "auth.sign_in_again", "message": "m"}', { status: 401 }));
    const response = await dataFetch("/api/coa/data/namespaces");
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect((await response.json()).code).toBe("auth.sign_in_again");
    expect(heard).toHaveBeenCalledTimes(1);
  });

  it.each([403, 404, 429, 500, 503])("no other answer is sent again: %i", async (status) => {
    fetchMock.mockResolvedValue(new Response('{"message": "Unauthorized"}', { status }));
    expect((await dataFetch("/api/coa/data/namespaces")).status).toBe(status);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("whatever the second answer is, it is the caller's", async () => {
    fetchMock
      .mockResolvedValueOnce(new Response('{"message": "Unauthorized"}', { status: 401 }))
      .mockResolvedValueOnce(new Response('{"code": "data_pages.unavailable"}', { status: 503 }));
    const response = await dataFetch("/api/coa/data/namespaces");
    expect([response.status, await response.text()]).toEqual([503, '{"code": "data_pages.unavailable"}']);
    expect(heard).not.toHaveBeenCalled();
  });

  it("a body that can be read only once is not sent again: the 401 is the caller's as it is", async () => {
    fetchMock.mockResolvedValue(new Response('{"message": "Unauthorized"}', { status: 401 }));
    const once = new ReadableStream({ start: (controller) => controller.close() });
    const response = await dataFetch("/api/coa/data/namespaces", { method: "POST", body: once });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(await response.text()).toBe('{"message": "Unauthorized"}');
  });

  it("a caller cannot mark its own request as the second send", async () => {
    await dataFetch("/api/coa/data/namespaces", { headers: { "X-Launchpad-Data": "retry" } });
    expect(markers()).toEqual(["1"]);
  });

  it("a second send that cannot be made rejects like the first would have", async () => {
    fetchMock
      .mockResolvedValueOnce(new Response('{"message": "Unauthorized"}', { status: 401 }))
      .mockRejectedValueOnce(new TypeError("network"));
    await expect(dataFetch("/api/coa/data/namespaces")).rejects.toThrow("network");
  });
});
