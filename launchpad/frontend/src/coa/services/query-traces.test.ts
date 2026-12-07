// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  LIST_RESPONSE,
  TIER2_SQL_RESPONSE,
} from "../app-types/query-trace.fixtures";

const invokeMock = vi.fn();
vi.mock("@utils/invoke-agentcore", async (orig) => {
  const actual = await orig<typeof import("@utils/invoke-agentcore")>();
  return { ...actual, invokeAgentCore: (o: unknown) => invokeMock(o) };
});

import { AuthExpiredError } from "@utils/invoke-agentcore";
import {
  buildListPayload,
  getQueryTrace,
  getQueryTraceScope,
  isRetryable,
  listQueryTraces,
} from "./query-traces";

const CTX = {
  queryEndpoint: "https://serve.example.com/invocations",
};
const NS = "5f0c1b7e-2a4d-4e8a-9b1c-3d2e1f0a9b8c";

function serverError(error: string, statusCode: number, extra = {}) {
  return { error, message: "fixed text", requestId: "r", statusCode, ...extra };
}

// Braces matter: a function returned from beforeEach is run as a teardown.
beforeEach(() => {
  invokeMock.mockReset();
});

describe("buildListPayload", () => {
  it("sends only the namespace, the page size and a null token by default", () => {
    expect(buildListPayload({ namespace: NS })).toEqual({
      action: "listQueryTraces",
      namespace: NS,
      limit: 50,
      nextToken: null,
      profile: {},
    });
  });

  it("sends every filter that is set, exactly as the contract names it", () => {
    expect(
      buildListPayload({
        namespace: NS,
        from: "2026-11-30T00:00:00.000Z",
        to: "2026-11-30T23:59:59.999Z",
        entry: "mcp-service",
        answeredBy: "tier2-sql",
        status: "ok",
        questionContains: "  退货率 ",
        mine: true,
        limit: 20,
        nextToken: "tok",
      }),
    ).toEqual({
      action: "listQueryTraces",
      namespace: NS,
      from: "2026-11-30T00:00:00.000Z",
      to: "2026-11-30T23:59:59.999Z",
      entry: "mcp-service",
      answeredBy: "tier2-sql",
      status: "ok",
      questionContains: "退货率",
      mine: true,
      limit: 20,
      nextToken: "tok",
      profile: {},
    });
  });

  it("leaves out a blank question and mine: false", () => {
    const payload = buildListPayload({
      namespace: NS,
      questionContains: "   ",
      mine: false,
    });
    expect(payload).not.toHaveProperty("questionContains");
    expect(payload).not.toHaveProperty("mine");
  });
});

describe("listQueryTraces", () => {
  it("calls serve like getSessionHistory does and returns the page", async () => {
    invokeMock.mockResolvedValue(LIST_RESPONSE);
    const result = await listQueryTraces(CTX, { namespace: NS });
    expect(invokeMock).toHaveBeenCalledWith(
      expect.objectContaining({
        queryEndpoint: CTX.queryEndpoint,
        timeoutMs: 30000,
        payload: expect.objectContaining({ action: "listQueryTraces" }),
      }),
    );
    expect(result).toEqual({
      ok: true,
      data: {
        items: LIST_RESPONSE.items,
        nextToken: LIST_RESPONSE.nextToken,
        scope: "namespace",
        scanned: 412,
        retentionDays: 30,
      },
    });
  });

  it("does not call serve without an endpoint", async () => {
    const result = await listQueryTraces(
      { queryEndpoint: undefined },
      { namespace: NS },
    );
    expect(result).toEqual({ ok: false, error: { kind: "not-configured" } });
    expect(invokeMock).not.toHaveBeenCalled();
  });

  it.each([
    ["ValidationError", 400, "validation"],
    ["Unauthorized", 401, "unauthorized"],
    ["AccessDeniedError", 403, "forbidden"],
    ["NamespaceNotFoundError", 404, "namespace-not-found"],
    ["QueryTraceNotFound", 404, "not-found"],
    ["QueryTraceHistoryDisabled", 404, "disabled"],
    ["DataSourceUnavailableError", 502, "unavailable"],
    ["SomethingNew", 500, "unexpected"],
  ])("maps the contract error %s (%i) to %s", async (name, code, kind) => {
    invokeMock.mockResolvedValue(serverError(name, code));
    const result = await listQueryTraces(CTX, { namespace: NS });
    expect(result).toEqual({
      ok: false,
      error: { kind, error: name, statusCode: code, field: undefined },
    });
  });

  it("keeps the field of a ValidationError", async () => {
    invokeMock.mockResolvedValue(
      serverError("ValidationError", 400, {
        details: [{ field: "nextToken", type: "malformed" }],
      }),
    );
    const result = await listQueryTraces(CTX, { namespace: NS });
    expect(result.ok === false && result.error.field).toBe("nextToken");
  });

  it("treats null (network, timeout, non-2xx) as a transport failure", async () => {
    invokeMock.mockResolvedValue(null);
    expect(await listQueryTraces(CTX, { namespace: NS })).toEqual({
      ok: false,
      error: { kind: "transport" },
    });
  });

  it("treats an expired token as unauthorized", async () => {
    invokeMock.mockRejectedValue(new AuthExpiredError());
    expect(await listQueryTraces(CTX, { namespace: NS })).toEqual({
      ok: false,
      error: { kind: "unauthorized" },
    });
  });

  it.each([
    ["no items", { nextToken: null, scope: "own" }],
    ["a missing nextToken", { items: [], scope: "own" }],
    ["an unknown scope", { items: [], nextToken: null, scope: "all" }],
    ["a malformed item", { items: [{}], nextToken: null, scope: "own" }],
    [
      "an item without the namespace id its link needs",
      {
        items: [
          {
            ...(LIST_RESPONSE.items as Record<string, unknown>[])[0],
            namespaceId: undefined,
          },
        ],
        nextToken: null,
        scope: "own",
      },
    ],
  ])("rejects a body with %s", async (_name, body) => {
    invokeMock.mockResolvedValue(body);
    expect(await listQueryTraces(CTX, { namespace: NS })).toEqual({
      ok: false,
      error: { kind: "unexpected" },
    });
  });
});

describe("getQueryTrace", () => {
  it("sends the query's id as traceRequestId, never as requestId", async () => {
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    const id = "0b6f6c1e-58a5-4f5b-9a55-1f2f0c7d9e11";
    const result = await getQueryTrace(CTX, NS, id);
    expect(invokeMock.mock.calls[0][0].payload).toEqual({
      action: "getQueryTrace",
      namespace: NS,
      traceRequestId: id,
      profile: {},
    });
    expect(result).toEqual({
      ok: true,
      data: { trace: TIER2_SQL_RESPONSE.trace, withheld: [] },
    });
  });

  it("sends the ts of a list row unchanged, to open exactly that row", async () => {
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    await getQueryTrace(CTX, NS, "req-1", "2026-11-30T09:02:11.418Z");
    expect(invokeMock.mock.calls[0][0].payload).toEqual({
      action: "getQueryTrace",
      namespace: NS,
      traceRequestId: "req-1",
      ts: "2026-11-30T09:02:11.418Z",
      profile: {},
    });
  });

  it("passes sameRequestIdCount on when serve sends it, and leaves it out otherwise", async () => {
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      sameRequestIdCount: 3,
    });
    const shared = await getQueryTrace(CTX, NS, "req-1");
    expect(shared.ok && shared.data.sameRequestIdCount).toBe(3);
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    const single = await getQueryTrace(CTX, NS, "req-1");
    expect(single.ok && "sameRequestIdCount" in single.data).toBe(false);
  });

  it("passes the caller's own reference through as serve sent it, in a row and in the record", async () => {
    const callerRef = {
      agentId: "hr-assistant",
      sessionId: "0f8f2c0e-6c1b-4a57-9f0e-2f1d3b4c5d6e",
      turn: 3,
    };
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      trace: { ...TIER2_SQL_RESPONSE.trace, callerRef },
    });
    const opened = await getQueryTrace(CTX, NS, "req-1");
    expect(opened.ok && opened.data.trace.callerRef).toEqual(callerRef);

    const [first, ...rest] = LIST_RESPONSE.items;
    invokeMock.mockResolvedValue({
      ...LIST_RESPONSE,
      items: [{ ...first, callerRef: { agentId: "hr-assistant" } }, ...rest],
    });
    const listed = await listQueryTraces(CTX, { namespace: NS });
    expect(listed.ok && listed.data.items[0].callerRef).toEqual({
      agentId: "hr-assistant",
    });
    // The Launchpad console numbers nothing: its turn is an opaque id.
    const fromConsole = {
      agentId: "hub",
      sessionId: "ses_88a0",
      turn: "t-5c1e",
    };
    invokeMock.mockResolvedValue({
      ...TIER2_SQL_RESPONSE,
      trace: { ...TIER2_SQL_RESPONSE.trace, callerRef: fromConsole },
    });
    const named = await getQueryTrace(CTX, NS, "req-1");
    expect(named.ok && named.data.trace.callerRef).toEqual(fromConsole);
    // A record without one has no such field: absent, not empty.
    invokeMock.mockResolvedValue(TIER2_SQL_RESPONSE);
    const plain = await getQueryTrace(CTX, NS, "req-1");
    expect(plain.ok && "callerRef" in plain.data.trace).toBe(false);
  });

  it("maps QueryTraceNotFound", async () => {
    invokeMock.mockResolvedValue(serverError("QueryTraceNotFound", 404));
    const result = await getQueryTrace(CTX, NS, "x");
    expect(result.ok === false && result.error.kind).toBe("not-found");
  });

  it("rejects a body without a trace", async () => {
    invokeMock.mockResolvedValue({ withheld: [], statusCode: 200 });
    expect(await getQueryTrace(CTX, NS, "x")).toEqual({
      ok: false,
      error: { kind: "unexpected" },
    });
  });
});

describe("getQueryTraceScope", () => {
  it("asks with scopeOnly and accepts an answer that has no items", async () => {
    invokeMock.mockResolvedValue({
      scope: "own",
      retentionDays: 30,
      requestId: "r",
      statusCode: 200,
    });
    const result = await getQueryTraceScope(CTX, NS);
    expect(invokeMock.mock.calls[0][0].payload).toEqual({
      action: "listQueryTraces",
      namespace: NS,
      scopeOnly: true,
      profile: {},
    });
    expect(result).toEqual({
      ok: true,
      data: { scope: "own", retentionDays: 30 },
    });
  });

  it.each([
    ["AccessDeniedError", 403, "forbidden"],
    ["QueryTraceHistoryDisabled", 404, "disabled"],
  ])("passes %s on as an error", async (name, code, kind) => {
    invokeMock.mockResolvedValue(serverError(name, code));
    const result = await getQueryTraceScope(CTX, NS);
    expect(result.ok === false && result.error.kind).toBe(kind);
  });

  it("rejects an answer without a known scope", async () => {
    invokeMock.mockResolvedValue({ retentionDays: 30, statusCode: 200 });
    expect(await getQueryTraceScope(CTX, NS)).toEqual({
      ok: false,
      error: { kind: "unexpected" },
    });
  });
});

describe("isRetryable", () => {
  it("offers a retry only for failures that can pass", () => {
    expect(isRetryable({ kind: "unavailable" })).toBe(true);
    expect(isRetryable({ kind: "transport" })).toBe(true);
    expect(isRetryable({ kind: "forbidden" })).toBe(false);
    expect(isRetryable({ kind: "disabled" })).toBe(false);
    expect(isRetryable({ kind: "validation" })).toBe(false);
  });

  it("offers a retry for an error the contract does not name when it is the server's fault", () => {
    expect(isRetryable({ kind: "unexpected", statusCode: 500 })).toBe(true);
    expect(isRetryable({ kind: "unexpected", statusCode: 503 })).toBe(true);
    expect(isRetryable({ kind: "unexpected", statusCode: 400 })).toBe(false);
    // A body that is not the contract's shape has no status.
    expect(isRetryable({ kind: "unexpected" })).toBe(false);
  });
});
