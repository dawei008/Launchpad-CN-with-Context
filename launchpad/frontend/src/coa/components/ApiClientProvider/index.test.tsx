// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import React from "react";
import { render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiClientProvider, ApiError, useApiClient } from "./index";
import { RuntimeConfigContext } from "../RuntimeContext";
import { SESSION_LOST_EVENT } from "@auth";
import { LocaleProvider } from "../../i18n/LocaleProvider";

const runtimeContext = {
  apiEndpoint: `${window.location.origin}/api/coa/data/`,
} as unknown as React.ContextType<typeof RuntimeConfigContext>;

let captured: ReturnType<typeof useApiClient> | undefined;

function Probe() {
  captured = useApiClient();
  return null;
}

/** Render the provider and hand back the client its children would receive. */
function renderClient(
  context = runtimeContext,
): NonNullable<typeof captured> {
  render(
    <LocaleProvider>
      <RuntimeConfigContext.Provider value={context}>
        <ApiClientProvider>
          <Probe />
        </ApiClientProvider>
      </RuntimeConfigContext.Provider>
    </LocaleProvider>,
  );
  if (!captured) throw new Error("provider did not supply a client");
  return captured;
}

/** Stub one failing fetch response with the given body. */
function mockFailure(status: number, body: string) {
  vi.stubGlobal(
    "fetch",
    vi.fn().mockResolvedValue({
      ok: false,
      status,
      headers: new Headers(),
      text: () => Promise.resolve(body),
    }),
  );
}

describe("ApiClientProvider error envelopes", () => {
  beforeEach(() => {
    captured = undefined;
    vi.clearAllMocks();
  });

  it("uses a FastAPI `detail` as the error message", async () => {
    // FastAPI `HTTPException` responses carry `detail`, not the Smithy `message`.
    mockFailure(
      409,
      JSON.stringify({
        detail:
          "Grounding override could not be applied: no class matching '請求明細' in ontology Turtle",
      }),
    );
    const client = renderClient();

    await expect(client.post("/proposals/update", {})).rejects.toThrow(
      ApiError,
    );
    await expect(client.post("/proposals/update", {})).rejects.toThrow(
      "Grounding override could not be applied: no class matching '請求明細' in ontology Turtle",
    );
  });

  it("preserves the status and code alongside the detail", async () => {
    mockFailure(503, JSON.stringify({ code: "BUSY", detail: "try later" }));
    const client = renderClient();

    const error = await client.get("/whatever").catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    if (!(error instanceof ApiError)) throw new Error("unreachable");
    expect(error.status).toBe(503);
    expect(error.code).toBe("BUSY");
    expect(error.message).toBe("try later");
  });

  it("prefers `message` when a response carries both", async () => {
    // The update route deliberately re-envelopes its 503 as `message` to match
    // the modeled ServiceUnavailableError, so `message` has to keep winning.
    mockFailure(
      503,
      JSON.stringify({ message: "modeled sentence", detail: "raw detail" }),
    );
    const client = renderClient();

    await expect(client.post("/x", {})).rejects.toThrow("modeled sentence");
  });

  it("falls back to the raw body when `detail` is not a string", async () => {
    // Some routes send a structured detail object. Interpolating it would
    // render "[object Object]" and lose the status the fallback carries.
    mockFailure(422, JSON.stringify({ detail: [{ loc: ["body"] }] }));
    const client = renderClient();

    await expect(client.post("/x", {})).rejects.toThrow(
      'API POST /x failed (422): {"detail":[{"loc":["body"]}]}',
    );
  });

  it("still folds a structured `errors` array into the message", async () => {
    mockFailure(
      400,
      JSON.stringify({
        message: "OSI import failed",
        errors: ["line 3: bad IRI", { ignored: true }, "line 9: bad IRI"],
      }),
    );
    const client = renderClient();

    await expect(client.post("/x", {})).rejects.toThrow(
      "OSI import failed: line 3: bad IRI; line 9: bad IRI",
    );
  });

  // The services' "You are not authorized to perform this action." and the
  // entry's "User is not authorized to access this resource with an explicit
  // deny" are English sentences: a Chinese page shows neither as it came.
  describe("a refusal says what it means, in the reader's language", () => {
    const ENTRY_DENY = JSON.stringify({
      Message:
        "User is not authorized to access this resource with an explicit deny",
    });

    afterEach(() => window.localStorage.clear());

    async function refused(body: string): Promise<ApiError> {
      mockFailure(403, body);
      const error = await renderClient()
        .get("/x")
        .catch((e: unknown) => e);
      if (!(error instanceof ApiError)) throw new Error("expected an ApiError");
      expect(error.status).toBe(403);
      return error;
    }

    it("a 403 without a sentence", async () => {
      const error = await refused("");
      expect(error.code).toBe("FORBIDDEN");
      expect(error.message).toBe(
        "Your role does not include this action. If you need it, ask the namespace's owner or a platform administrator for access.",
      );
    });

    it("the entry's fixed sentence, in Chinese on a Chinese page", async () => {
      window.localStorage.setItem("console.language", "zh-CN");
      const error = await refused(
        JSON.stringify({
          message:
            "User is not authorized to access this resource with an explicit deny",
        }),
      );
      expect(error.message).toBe(
        "你的角色不包含这项操作的权限。需要的话，请数据域的所有者或平台管理员给你授权。",
      );
    });

    it("the gateway's capitalised key is no sentence of the service's either", async () => {
      expect((await refused(ENTRY_DENY)).message).toBe(
        "Your role does not include this action. If you need it, ask the namespace's owner or a platform administrator for access.",
      );
    });

    it("a 403 that says something of its own is shown as it came", async () => {
      const error = await refused(
        JSON.stringify({ message: "Namespace 'sales' is archived" }),
      );
      expect(error.message).toBe("Namespace 'sales' is archived");
    });
  });
});

describe("ApiClientProvider: the console's session authorizes the request, not a token", () => {
  beforeEach(() => {
    captured = undefined;
    vi.unstubAllGlobals();
  });

  function stubFetch(response: () => Response) {
    const fetchMock = vi.fn<(url: string, init: RequestInit) => Promise<Response>>(async () =>
      response(),
    );
    vi.stubGlobal("fetch", fetchMock);
    return fetchMock;
  }

  it("sends every kind of request to this origin with the marker, the session cookie and no Authorization", async () => {
    const fetchMock = stubFetch(() => new Response("{}", { status: 200 }));
    const client = renderClient();
    await client.get("/namespaces");
    await client.post("/namespaces", { name: "x" });
    await client.put("/namespaces/a", { name: "y" });
    await client.del("/namespaces/a");
    await client.getText!("/ontologies/a/download");
    await client.fetchDownload!("/files/ontology.4f3a9c");
    expect(fetchMock.mock.calls.map(([url, init]) => [init.method, url])).toEqual(
      [
        ["GET", `${window.location.origin}/api/coa/data/namespaces`],
        ["POST", `${window.location.origin}/api/coa/data/namespaces`],
        ["PUT", `${window.location.origin}/api/coa/data/namespaces/a`],
        ["DELETE", `${window.location.origin}/api/coa/data/namespaces/a`],
        ["GET", `${window.location.origin}/api/coa/data/ontologies/a/download`],
        ["GET", `${window.location.origin}/api/coa/files/ontology.4f3a9c`],
      ],
    );
    for (const [, init] of fetchMock.mock.calls) {
      const headers = init.headers as Headers;
      expect(headers.get("X-Launchpad-Data")).toBe("1");
      expect(headers.has("Authorization")).toBe(false);
      expect(init.credentials).toBe("same-origin");
      expect(init.redirect).toBe("error");
    }
  });

  it.each([
    "https://api.example.com/",
    "//api.example.com/x",
    "https://user@localhost:3000/api/coa/data",
  ])("never sends a request to %s", async (apiEndpoint) => {
    const fetchMock = stubFetch(() => new Response("{}"));
    const client = renderClient({
      apiEndpoint,
    } as unknown as React.ContextType<typeof RuntimeConfigContext>);
    await expect(client.get("/namespaces")).rejects.toThrow(
      "Not an address on this site",
    );
    await expect(client.post("/namespaces", {})).rejects.toThrow(
      "Not an address on this site",
    );
    await expect(client.getText!("/x")).rejects.toThrow(
      "Not an address on this site",
    );
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each([
    ["auth.required", 401, true],
    ["auth.sign_in_again", 401, true],
    ["Unauthorized", 401, false], // COA's own refusal: the page shows it
    ["auth.required", 403, false],
  ])(
    "a refusal %s with status %i tells the console the session is over: %s",
    async (code, status, told) => {
      stubFetch(
        () => new Response(JSON.stringify({ code, message: "m" }), { status }),
      );
      const heard = vi.fn();
      window.addEventListener(SESSION_LOST_EVENT, heard);
      try {
        const error = await renderClient()
          .get("/namespaces")
          .catch((e: unknown) => e);
        expect(error).toBeInstanceOf(ApiError);
        expect(heard).toHaveBeenCalledTimes(told ? 1 : 0);
      } finally {
        window.removeEventListener(SESSION_LOST_EVENT, heard);
      }
    },
  );
});
