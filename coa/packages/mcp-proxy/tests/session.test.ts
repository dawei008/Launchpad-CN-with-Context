// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { afterEach, describe, expect, it, vi } from "vitest";

import type { Renewal } from "../src/auth.js";
import { BRIEF } from "../src/failure.js";
import { expiryOf, SignIn } from "../src/session.js";

const part = (value: object) => Buffer.from(JSON.stringify(value)).toString("base64url");
const jwt = (name: string, exp: number) => `${part({ alg: "RS256" })}.${part({ name, exp })}.c2ln`;
const NOW = 1_800_000_000_000;
const at = (secondsFromNow: number) => Math.floor(NOW / 1000) + secondsFromNow;

afterEach(() => vi.restoreAllMocks());

function quiet() {
  vi.spyOn(process.stderr, "write").mockReturnValue(true);
}

describe("SignIn", () => {
  it("renews a token the entry refused only if it has not been renewed since", async () => {
    quiet();
    const renewal = vi.fn(async (): Promise<Renewal> => ({ kind: "token", token: jwt("tok-2", at(3600)) }));
    const signIn = new SignIn(renewal, jwt("tok-1", at(3600)), () => NOW);
    const old = jwt("tok-1", at(3600));
    await signIn.refused(old);
    expect(renewal).toHaveBeenCalledTimes(1);
    // A 401 for tok-1 that comes back after the renewal: tok-2 is used, the provider is not asked again.
    expect(await signIn.refused(old)).toEqual({ kind: "token", token: jwt("tok-2", at(3600)) });
    expect(renewal).toHaveBeenCalledTimes(1);
  });

  it("does not make a request wait for a renewal while the token is still good", async () => {
    quiet();
    let finish: (value: Renewal) => void = () => {};
    const renewal = vi.fn(() => new Promise<Renewal>((resolve) => (finish = resolve)));
    const signIn = new SignIn(renewal, jwt("tok-1", at(30)), () => NOW);
    expect(await signIn.token()).toEqual({ kind: "token", token: jwt("tok-1", at(30)) });
    expect(renewal).toHaveBeenCalledTimes(1);
    finish({ kind: "token", token: jwt("tok-2", at(3600)) });
    await vi.waitFor(async () => expect(await signIn.token()).toEqual({ kind: "token", token: jwt("tok-2", at(3600)) }));
  });

  it("waits for the renewal once the token has run out", async () => {
    quiet();
    const renewal = vi.fn(async (): Promise<Renewal> => ({ kind: "expired", reason: "invalid_grant" }));
    const signIn = new SignIn(renewal, jwt("tok-1", at(-1)), () => NOW);
    expect(await signIn.token()).toEqual({ kind: "expired", reason: "invalid_grant" });
  });

  it("turns a renewal that throws into an unreachable provider, not a failed request", async () => {
    quiet();
    const signIn = new SignIn(() => Promise.reject(new Error("disk")), jwt("tok-1", at(-1)), () => NOW);
    expect(await signIn.token()).toEqual({ kind: "unreachable", reason: "disk", brief: BRIEF.other });
  });

  it("asks nothing while the token has more than a minute left", async () => {
    const renewal = vi.fn();
    const signIn = new SignIn(renewal, jwt("tok-1", at(61)), () => NOW);
    await signIn.token();
    expect(renewal).not.toHaveBeenCalled();
  });

  it("reads exp in seconds, and nothing from a value that is not a JWT", () => {
    expect(expiryOf(jwt("t", 1_900_000_000))).toBe(1_900_000_000_000);
    expect(expiryOf("opaque")).toBeUndefined();
    expect(expiryOf(`${part({})}.${part({ exp: "soon" })}.x`)).toBeUndefined();
  });
});
