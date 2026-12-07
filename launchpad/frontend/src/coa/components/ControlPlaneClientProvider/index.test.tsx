// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/** The generated control-plane client sends its requests with the console's session and
 *  no token: the REAL client and its real fetch handler, with only `fetch` replaced. */

import React from "react";
import { render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type ControlPlaneServiceClient,
  CreateNamespaceCommand,
  ListNamespacesCommand,
} from "@coa/control-plane-client";
import { ControlPlaneClientProvider, useControlPlaneClient } from "./index";
import { RuntimeConfigContext } from "../RuntimeContext";
import { SESSION_LOST_EVENT } from "@auth";
import { isNotSupported } from "../../../coa-shell/data-access";
import { addressOf } from "./session-request-handler";

let captured: ControlPlaneServiceClient | undefined;

function Probe() {
  captured = useControlPlaneClient();
  return null;
}

function client(apiEndpoint: string): ControlPlaneServiceClient {
  captured = undefined;
  render(
    <RuntimeConfigContext.Provider
      value={
        { apiEndpoint } as unknown as React.ContextType<
          typeof RuntimeConfigContext
        >
      }
    >
      <ControlPlaneClientProvider>
        <Probe />
      </ControlPlaneClientProvider>
    </RuntimeConfigContext.Provider>,
  );
  if (!captured) throw new Error("provider did not supply a client");
  return captured;
}

const HERE = `${window.location.origin}/api/coa/data/`;

describe("ControlPlaneClientProvider", () => {
  let sent: Array<[string, RequestInit]>;
  let reply: () => Response;
  beforeEach(() => {
    sent = [];
    reply = () =>
      new Response(JSON.stringify({ namespaces: [] }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        sent.push([url, init]);
        return reply();
      }),
    );
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends a read and a write to this origin with the marker and no Authorization header", async () => {
    const api = client(HERE);
    await api.send(new ListNamespacesCommand({ maxResults: 5 }));
    await api
      .send(new CreateNamespaceCommand({ name: "sales" } as never))
      .catch(() => undefined);
    expect(sent.map(([, init]) => init.method)).toEqual(["GET", "POST"]);
    expect(sent[0][0]).toBe(
      `${window.location.origin}/api/coa/data/namespaces?maxResults=5`,
    );
    expect(sent[0][1].body).toBeUndefined();
    expect(JSON.parse(String(sent[1][1].body))).toMatchObject({ name: "sales" });
    for (const [url, init] of sent) {
      expect(url.startsWith(`${window.location.origin}/api/coa/data/`)).toBe(true);
      const headers = init.headers as Headers;
      expect(headers.get("X-Launchpad-Data")).toBe("1");
      expect(headers.has("Authorization")).toBe(false);
      // nothing that looks like a credential in any header at all
      headers.forEach((value, name) => {
        expect(`${name}: ${value}`).not.toMatch(/bearer|token/i);
      });
      expect(init.credentials).toBe("same-origin");
      expect(init.redirect).toBe("error");
    }
  });

  it("reads the answer the console's address gave", async () => {
    reply = () =>
      new Response(
        JSON.stringify({ namespaces: [{ namespaceId: "ns-1", name: "sales" }] }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    const answer = await client(HERE).send(new ListNamespacesCommand({}));
    expect(answer.namespaces).toEqual([{ namespaceId: "ns-1", name: "sales" }]);
  });

  it.each(["https://api.example.com/", "https://localhost:3001/api/coa/data"])(
    "sends nothing to an endpoint that is not this site (%s)",
    async (endpoint) => {
      await expect(
        client(endpoint).send(new ListNamespacesCommand({})),
      ).rejects.toThrow("Not an address on this site");
      expect(sent).toEqual([]);
    },
  );

  it.each([
    [401, { code: "auth.required", message: "请先登录控制台。" }, true],
    [401, { code: "auth.sign_in_again", message: "m" }, true],
    [401, { message: "Unauthorized" }, false], // COA's own: the page shows it
    [403, { code: "data_pages.cross_site", message: "m" }, false],
  ])(
    "a refusal %i %o tells the console that the session is over: %s",
    async (status, body, told) => {
      reply = () =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "content-type": "application/json" },
        });
      const heard = vi.fn();
      window.addEventListener(SESSION_LOST_EVENT, heard);
      try {
        await expect(
          client(HERE).send(new ListNamespacesCommand({})),
        ).rejects.toThrow();
        expect(heard).toHaveBeenCalledTimes(told ? 1 : 0);
      } finally {
        window.removeEventListener(SESSION_LOST_EVENT, heard);
      }
    },
  );

  it("keeps the code of a refusal by the console's host on the error the pages get", async () => {
    // what the shell reads to say "not available with this identity provider" (coa-shell/data-access)
    reply = () =>
      new Response(JSON.stringify({ code: "data_pages.not_supported", message: "数据页面不可用。" }), {
        status: 503,
        headers: { "content-type": "application/json" },
      });
    const error = await client(HERE)
      .send(new ListNamespacesCommand({}))
      .catch((e: unknown) => e);
    expect(isNotSupported(error)).toBe(true);
    expect((error as Error).message).toBe("数据页面不可用。");
  });

  it("has no client without an API endpoint", () => {
    expect(() => client("")).toThrow(
      "useControlPlaneClient must be used within ControlPlaneClientProvider",
    );
  });
});

describe("the address the client's request is sent to", () => {
  const base = {
    method: "GET",
    protocol: "https:",
    hostname: "203.0.113.10",
    path: "/api/coa/data/namespaces/ns%2F1",
    headers: {},
  };

  it("keeps the path as the client escaped it and escapes the query", () => {
    expect(addressOf({ ...base, port: 8443 })).toBe(
      "https://203.0.113.10:8443/api/coa/data/namespaces/ns%2F1",
    );
    expect(
      addressOf({
        ...base,
        query: { b: ["x y", "z&1"], a: "(1)", flag: null, skipped: undefined },
      }),
    ).toBe(
      "https://203.0.113.10/api/coa/data/namespaces/ns%2F1?a=%281%29&b=x%20y&b=z%261&flag",
    );
  });
});
