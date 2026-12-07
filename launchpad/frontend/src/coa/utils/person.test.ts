// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { describe, expect, it } from "vitest";
import { granteeLabel } from "./person";

describe("whom a grant is made to", () => {
  it("is the login name for a person without a mailbox", () => {
    expect(
      granteeLabel({ principalType: "User", principalId: "zhang-san@platform.invalid" }),
    ).toBe("zhang-san");
  });

  it("is the address of a person who has one", () => {
    expect(
      granteeLabel({ principalType: "User", principalId: "li.si@corp.example" }),
    ).toBe("li.si@corp.example");
  });

  it("is a group's name as it is, whatever it looks like", () => {
    expect(granteeLabel({ principalType: "Group", principalId: "data-team" })).toBe("data-team");
    expect(
      granteeLabel({ principalType: "Group", principalId: "team@platform.invalid" }),
    ).toBe("team@platform.invalid");
    expect(granteeLabel({})).toBe("");
  });
});
