// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The person's current token, renewed while the proxy runs.
 *
 * The provider's token for the MCP client lasts an hour, and a client such as a desktop app's local connector keeps
 * the proxy running for days. The token is renewed a minute before it expires, when the entry refuses it (the
 * machine slept past the expiry, or its clock is off), and never twice at once.
 */

import type { Renewal } from "./auth.js";
import { BRIEF, detailOf } from "./failure.js";

/** Renew this long before the token's `exp`. */
export const RENEW_BEFORE_EXPIRY_MS = 60_000;

/** The `exp` of a JWT in milliseconds, or `undefined` when the token does not have a readable one. */
export function expiryOf(token: string): number | undefined {
  try {
    const claims: unknown = JSON.parse(Buffer.from(token.split(".")[1] ?? "", "base64url").toString("utf-8"));
    if (typeof claims === "object" && claims !== null && "exp" in claims && typeof claims.exp === "number") {
      return claims.exp * 1000;
    }
  } catch {
    // not a JWT: renewed only when the entry refuses it
  }
  return undefined;
}

function until(expiresAt: number | undefined): string {
  return expiresAt === undefined ? "" : ` (good until ${new Date(expiresAt).toLocaleTimeString()})`;
}

export class SignIn {
  private current: string;
  private expiresAt: number | undefined;
  private pending: Promise<Renewal> | undefined;

  constructor(
    private readonly renewal: () => Promise<Renewal>,
    first: string,
    private readonly now: () => number = Date.now,
  ) {
    this.current = first;
    this.expiresAt = expiryOf(first);
  }

  /**
   * The token to send now. Within a minute of its expiry a renewal is started; while the token has not run out
   * the request goes on with it and does not wait for the renewal. A token that has run out waits for it.
   */
  async token(): Promise<Renewal> {
    if (this.expiresAt === undefined || this.expiresAt - this.now() > RENEW_BEFORE_EXPIRY_MS) {
      return { kind: "token", token: this.current };
    }
    if (this.expiresAt > this.now()) {
      void this.renew();
      return { kind: "token", token: this.current };
    }
    return this.renew();
  }

  /** The entry refused `used`: renew, unless the token has been renewed since `used` was handed out. */
  refused(used: string): Promise<Renewal> {
    if (used !== this.current) return Promise.resolve({ kind: "token", token: this.current });
    return this.renew();
  }

  /** Renew now. Callers that come while a renewal is under way share its outcome. */
  renew(): Promise<Renewal> {
    this.pending ??= this.renewal()
      .catch((err: unknown): Renewal => ({ kind: "unreachable", reason: detailOf(err), brief: BRIEF.other }))
      .then((outcome) => {
        if (outcome.kind === "token") {
          this.current = outcome.token;
          this.expiresAt = expiryOf(outcome.token);
          process.stderr.write(`Token renewed${until(this.expiresAt)}.\n`);
        } else {
          process.stderr.write(`Token renewal failed (${outcome.kind}): ${outcome.reason}\n`);
        }
        return outcome;
      })
      .finally(() => {
        this.pending = undefined;
      });
    return this.pending;
  }
}
