// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

/** The address questions are posted to: `agentCoreEndpoint` of runtime-config.json, a
 * path on the console's own address (made absolute and held to this origin by
 * RuntimeContextProvider). There is no other source: an address derived from a runtime
 * ARN would be another host, and a request of these pages never leaves this origin.
 */
export function buildQueryEndpoint(
  ctx: { agentCoreEndpoint?: string } | undefined,
): string | undefined {
  return ctx?.agentCoreEndpoint || undefined;
}
