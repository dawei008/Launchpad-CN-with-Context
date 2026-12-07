// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The endpoint values of runtime-config.json.
 *
 * The data pages send their requests to the console's own address and nowhere else: the
 * console's session authorizes them there (`@auth`). So every endpoint a request goes to
 * is accepted only as a PATH on this origin; an absolute address, of this origin or any
 * other, is dropped rather than fetched. The one value that may name another host is the
 * MCP endpoint, which these pages only show (an MCP client talks to COA's entry itself).
 */

/** A path on this origin: starts with one "/", not with "//" (a protocol-relative URL),
 *  and holds nothing a browser would read as another host. */
function isOriginPath(value: string): boolean {
  return (
    value.startsWith("/") && !value.startsWith("//") && !value.includes("\\")
  );
}

/** A same-origin path made absolute; `undefined` for anything else. */
export function resolveOriginPath(
  value: unknown,
  origin: string,
): string | undefined {
  if (typeof value !== "string" || !isOriginPath(value)) return undefined;
  return `${origin}${value}`;
}

/** An address that is only shown: a same-origin path, or an absolute https URL without
 *  credentials in it. */
export function resolveShownAddress(
  value: unknown,
  origin: string,
): string | undefined {
  if (typeof value !== "string" || value === "") return undefined;
  if (isOriginPath(value)) return `${origin}${value}`;
  let parsed: URL;
  try {
    parsed = new URL(value);
  } catch {
    return undefined;
  }
  if (parsed.protocol !== "https:" || parsed.username || parsed.password) {
    return undefined;
  }
  return value;
}

/** Keys whose value a request of these pages goes to. */
const REQUEST_KEYS = [
  "apiEndpoint",
  "agentCoreEndpoint",
  "entryCaCertificateUrl",
] as const;

/** A key these pages do not read: an address derived from
 *  this runtime ARN would be another host. It is dropped and never reaches a consumer.
 *  (`mcpRuntimeArn` stays: the MCP page only shows the address it derives from it.) */
const RETIRED_KEYS = ["serveRuntimeArn"] as const;

/**
 * Make the endpoint values of a loaded runtime-config.json absolute, and drop every one
 * that is not what it has to be.
 */
export function resolveRuntimeEndpoints<T extends Record<string, unknown>>(
  config: T,
  origin: string,
): T {
  const resolved: Record<string, unknown> = { ...config };
  for (const key of REQUEST_KEYS) {
    if (!(key in config)) continue;
    const value = resolveOriginPath(config[key], origin);
    if (value === undefined) delete resolved[key];
    else resolved[key] = value;
  }
  if ("mcpEndpoint" in config) {
    const value = resolveShownAddress(config.mcpEndpoint, origin);
    if (value === undefined) delete resolved.mcpEndpoint;
    else resolved.mcpEndpoint = value;
  }
  for (const key of RETIRED_KEYS) delete resolved[key];
  return resolved as T;
}
