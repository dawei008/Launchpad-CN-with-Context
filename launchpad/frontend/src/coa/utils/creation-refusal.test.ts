// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import {
  CREATION_IN_PROGRESS,
  creationRefusal,
  creationRefusalText,
  LIMIT_REACHED,
  OWNER_NOT_CREATOR,
} from "./creation-refusal";

const forbidden = (fields: Record<string, unknown>) => ({
  $metadata: { httpStatusCode: 403 },
  ...fields,
});
const t = (message: string, values?: Record<string, string | number>) =>
  values ? `${message} ${JSON.stringify(values)}` : message;

describe("what the create handler's refusal says", () => {
  it("is read from the code and numbers the service sent", () => {
    expect(
      creationRefusal(forbidden({ code: LIMIT_REACHED, limit: 3, created: 3 })),
    ).toEqual({ code: LIMIT_REACHED, limit: 3, created: 3 });
  });

  it("is read from the answer's body when the client kept only that", () => {
    const body = JSON.stringify({ code: OWNER_NOT_CREATOR, message: "..." });
    expect(creationRefusal(forbidden({ $response: { body } }))?.code).toBe(
      OWNER_NOT_CREATOR,
    );
  });

  it("is read from the service's own sentence when nothing else came through", () => {
    expect(
      creationRefusal(
        forbidden({
          message:
            "You have created 12 namespaces and your role allows 10 at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.",
        }),
      ),
    ).toEqual({ code: LIMIT_REACHED, created: 12, limit: 10 });
    expect(
      creationRefusal(
        forbidden({
          message:
            "Another namespace of yours is being created right now and took the last one your role allows. Try again in a moment.",
        }),
      )?.code,
    ).toBe(CREATION_IN_PROGRESS);
  });

  it("is nothing for an error that is not a refusal, or not this handler's", () => {
    expect(creationRefusal(new Error("Namespace already exists"))).toBeNull();
    expect(
      creationRefusal({ $metadata: { httpStatusCode: 409 }, code: LIMIT_REACHED }),
    ).toBeNull();
    expect(creationRefusal(forbidden({ code: "something.else" }))).toBeNull();
    expect(creationRefusal(forbidden({ message: "Forbidden" }))).toBeNull();
  });
});

describe("the sentence the page shows", () => {
  it("names the numbers when the service gave them, and does without when it did not", () => {
    expect(
      creationRefusalText(forbidden({ code: LIMIT_REACHED, limit: 5, created: 5 }), t)?.text,
    ).toContain('{"created":5,"limit":5}');
    expect(
      creationRefusalText(forbidden({ code: LIMIT_REACHED }), t)?.text,
    ).toBe(
      "You have created as many namespaces as your role allows at a time. Delete one you no longer need, or ask a platform administrator to raise your limit.",
    );
  });

  it("says that no grant was found, for a role that was just revoked or changed", () => {
    for (const failure of [
      { code: "namespace.creator_role_missing" },
      {
        message:
          "No grant of the Namespace Creator role was found for you, so nothing was created. If it was just granted or changed, try again in a minute; otherwise ask a platform administrator.",
      },
    ])
      expect(creationRefusalText(forbidden(failure), t)?.text).toMatch(
        /^The data service found no grant of the Namespace Creator role for you/,
      );
  });

  it("is the role's absence for the gateway's refusal", () => {
    expect(
      creationRefusalText(
        forbidden({
          message:
            "User is not authorized to access this resource with an explicit deny",
        }),
        t,
      ),
    ).toEqual({
      header: "You cannot create a namespace",
      text: "Creating a namespace takes the Namespace Creator role, which a platform administrator grants. If you need one, ask a platform administrator.",
    });
  });

  it("leaves a refusal that says something of its own, and every other error, to the page", () => {
    expect(
      creationRefusalText(forbidden({ message: "Namespace is archived" }), t),
    ).toBeNull();
    expect(
      creationRefusalText(forbidden({ code: "namespace.creator_unknown" }), t),
    ).toBeNull();
    expect(creationRefusalText(new Error("boom"), t)).toBeNull();
  });
});
