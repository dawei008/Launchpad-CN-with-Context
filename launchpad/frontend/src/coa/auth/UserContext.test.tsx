// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import React from "react";
import { UserProvider, useUser } from "./UserContext";
import { currentSessionUser } from "./session";

const ADA = {
  userid: "usr_0001",
  name: "ada",
  email: "ada@example.com",
  groups: [],
};

function Who() {
  const { user, error } = useUser();
  return (
    <span data-testid="who">
      {JSON.stringify(user)}|{String(error)}
    </span>
  );
}

describe("UserProvider: who the data pages are shown to is what the console says", () => {
  it("provides the user it was given, without asking anybody", () => {
    const fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
    render(
      <UserProvider user={ADA}>
        <Who />
      </UserProvider>,
    );
    expect(screen.getByTestId("who")).toHaveTextContent(
      `${JSON.stringify(ADA)}|undefined`,
    );
    expect(fetchMock).not.toHaveBeenCalled();
    vi.unstubAllGlobals();
  });

  it("names the account to the request layer while mounted, and no longer after", () => {
    expect(currentSessionUser()).toBeUndefined();
    const { unmount, rerender } = render(
      <UserProvider user={ADA}>
        <Who />
      </UserProvider>,
    );
    expect(currentSessionUser()).toBe("usr_0001");
    rerender(
      <UserProvider user={{ ...ADA, userid: "usr_0002" }}>
        <Who />
      </UserProvider>,
    );
    expect(currentSessionUser()).toBe("usr_0002");
    unmount();
    expect(currentSessionUser()).toBeUndefined();
  });

  it("keeps one user object while nothing about the user changes", () => {
    const seen: unknown[] = [];
    function Probe() {
      seen.push(useUser().user);
      return null;
    }
    const { rerender } = render(
      <UserProvider user={{ ...ADA }}>
        <Probe />
      </UserProvider>,
    );
    rerender(
      <UserProvider user={{ ...ADA, groups: [] }}>
        <Probe />
      </UserProvider>,
    );
    expect(seen.length).toBe(2);
    expect(seen[0]).toBe(seen[1]);
  });

  it("signs out with the console's own sign-out", async () => {
    const logout = vi.fn(async () => undefined);
    let out: (() => Promise<void>) | undefined;
    function Probe() {
      out = useUser().logout;
      return null;
    }
    render(
      <UserProvider user={ADA} logout={logout}>
        <Probe />
      </UserProvider>,
    );
    await out!();
    expect(logout).toHaveBeenCalledTimes(1);
  });

  it("outside a provider there is no user", () => {
    render(<Who />);
    expect(screen.getByTestId("who")).toHaveTextContent("|undefined");
  });
});
