// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/** The service answers a refusal as `{error}`; the generated client reads `message`. */

import React from "react";
import { render } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  type ControlPlaneServiceClient,
  RescanSourceCommand,
} from "@coa/control-plane-client";
import { ControlPlaneClientProvider, useControlPlaneClient } from "./index";
import { RuntimeConfigContext } from "../RuntimeContext";
import { LocaleProvider } from "../../i18n/LocaleProvider";

/** The one HTTP answer the client receives: the real generated client, with only its transport replaced. */
let reply: { status: number; body: object; headers: Record<string, string> } = {
  status: 200,
  body: {},
  headers: {},
};

vi.mock("@coa/control-plane-client", async (importOriginal) => {
  const real =
    await importOriginal<typeof import("@coa/control-plane-client")>();
  class Client extends real.ControlPlaneServiceClient {
    constructor(
      config: ConstructorParameters<typeof real.ControlPlaneServiceClient>[0],
    ) {
      super({
        ...config,
        requestHandler: {
          handle: async () => ({
            response: {
              statusCode: reply.status,
              headers: { "content-type": "application/json", ...reply.headers },
              body: new TextEncoder().encode(JSON.stringify(reply.body)),
            },
          }),
        },
      } as typeof config);
    }
  }
  return { ...real, ControlPlaneServiceClient: Client };
});

const runtimeContext = {
  apiEndpoint: `${window.location.origin}/api/coa/data/`,
} as unknown as React.ContextType<typeof RuntimeConfigContext>;

const SENTENCE = "Source 'ab2b5c4f' is already being verified.";

let captured: ControlPlaneServiceClient | undefined;

function Probe() {
  captured = useControlPlaneClient();
  return null;
}

function client(): ControlPlaneServiceClient {
  render(
    <LocaleProvider>
      <RuntimeConfigContext.Provider value={runtimeContext}>
        <ControlPlaneClientProvider>
          <Probe />
        </ControlPlaneClientProvider>
      </RuntimeConfigContext.Provider>
    </LocaleProvider>,
  );
  if (!captured) throw new Error("provider did not supply a client");
  return captured;
}

function answer(
  status: number,
  body: object,
  headers: Record<string, string> = {},
) {
  reply = { status, body, headers };
}

async function refusal(): Promise<Error> {
  const error = await client()
    .send(new RescanSourceCommand({ namespaceId: "ns-1", sourceId: "src-1" }))
    .catch((e: unknown) => e);
  if (!(error instanceof Error))
    throw new Error("expected the call to be refused");
  return error;
}

describe("the control-plane client reads a refusal's sentence from `error` as well as `message`", () => {
  beforeEach(() => {
    captured = undefined;
  });

  it("a 409 {error, sourceId, status}, as the sources service sends it, carries the service's sentence", async () => {
    answer(409, { error: SENTENCE, sourceId: "src-1", status: "APPROVED" });
    expect((await refusal()).message).toBe(SENTENCE);
  });

  it("the same when the error type is named (the modeled ConflictError)", async () => {
    answer(409, { error: SENTENCE }, { "x-amzn-errortype": "ConflictError" });
    expect((await refusal()).message).toBe(SENTENCE);
  });

  it("a modeled `message` is kept as it is", async () => {
    answer(
      409,
      { message: "modeled sentence", error: "other" },
      { "x-amzn-errortype": "ConflictError" },
    );
    expect((await refusal()).message).toBe("modeled sentence");
  });

  it("a refusal with neither keeps the client's own fallback", async () => {
    answer(409, { sourceId: "src-1" });
    expect((await refusal()).message).toBe("UnknownError");
  });
  // The entry answers every authorization denial with one fixed English
  // sentence. Every page shows an error's `message`.
  describe("a refusal says what it means, in the reader's language", () => {
    const ENTRY_DENY =
      "User is not authorized to access this resource with an explicit deny";

    afterEach(() => window.localStorage.clear());

    it("the entry's sentence becomes the console's, in Chinese on a Chinese page", async () => {
      window.localStorage.setItem("console.language", "zh-CN");
      answer(403, { Message: ENTRY_DENY });
      expect((await refusal()).message).toBe(
        "你的角色不包含这项操作的权限。需要的话，请数据域的所有者或平台管理员给你授权。",
      );
    });

    it("and in English on an English page", async () => {
      answer(403, { message: ENTRY_DENY });
      expect((await refusal()).message).toBe(
        "Your role does not include this action. If you need it, ask the namespace's owner or a platform administrator for access.",
      );
    });

    it("a 403 that says something of its own is kept", async () => {
      answer(403, { message: "Namespace 'sales' is archived" });
      expect((await refusal()).message).toBe("Namespace 'sales' is archived");
    });

    it("a refusal of another status is not touched", async () => {
      answer(409, { error: SENTENCE });
      expect((await refusal()).message).toBe(SENTENCE);
    });
  });
});
