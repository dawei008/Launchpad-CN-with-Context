// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import { ControlPlaneServiceServiceException } from "@coa/control-plane-client";

/**
 * Extract a human-readable message from a thrown API error.
 *
 * The Smithy REST-JSON client sets `message === "UnknownError"` for unmodeled
 * errors and copies unknown response-body fields onto the exception. Our API
 * returns `{ "error": "..." }`, so prefer that field before falling back to
 * the raw `$response.body`.
 */
export function extractErrorMessage(
  err: unknown,
  fallback = "An unexpected error occurred.",
): string {
  if (err instanceof ControlPlaneServiceServiceException) {
    if (err.message && err.message !== "UnknownError") return err.message;

    const anyErr = err as unknown as Record<string, unknown>;
    if (typeof anyErr["error"] === "string") return anyErr["error"];

    const body = (err as unknown as { $response?: { body?: unknown } })
      .$response?.body;
    if (typeof body === "string") {
      try {
        const parsed = JSON.parse(body) as Record<string, unknown>;
        if (typeof parsed.error === "string") return parsed.error;
        if (typeof parsed.message === "string") return parsed.message;
      } catch {
        // body wasn't JSON — ignore
      }
    }
    return fallback;
  }
  if (err instanceof Error && err.message) return err.message;
  return fallback;
}

/**
 * Whether a thrown API error is an HTTP 403 (authorization denied).
 *
 * Covers both client families: the fetch-based `ApiError` (`status`) and the
 * Smithy service exceptions (`$metadata.httpStatusCode`). Used to render a
 * neutral "your role doesn't include this" state instead of an error panel,
 * e.g. for a schema-blind `data-analyst`, who is denied source and ontology
 * reads by design.
 */
export function isForbiddenError(err: unknown): boolean {
  if (!err || typeof err !== "object") return false;
  const e = err as {
    status?: unknown;
    statusCode?: unknown;
    $metadata?: { httpStatusCode?: unknown };
  };
  return (
    e.status === 403 ||
    e.statusCode === 403 ||
    e.$metadata?.httpStatusCode === 403
  );
}

/**
 * What a refusal by the data service means, for a reader who does not know its
 * roles: said once, here, in place of the sentences below.
 */
export const REFUSAL_SENTENCE =
  "Your role does not include this action. If you need it, ask the namespace's owner or a platform administrator for access." as const;

/**
 * Sentences a 403 arrives with that say nothing more than "refused": the data
 * service's entry answers every authorization denial with the first (the
 * wording of the gateway it stands in for), a gateway in front of it with the
 * others, and the generated client writes the last when the answer has no `message`.
 * A 403 that says something of its own (which namespace is archived, which
 * grant is missing) is not one of them and is shown as it came.
 */
const REFUSAL_BOILERPLATE = new Set([
  "user is not authorized to access this resource with an explicit deny",
  "user is not authorized to access this resource",
  "you are not authorized to perform this action.",
  "access denied",
  "forbidden",
  "unknownerror",
]);

/** Whether a 403's message is one of the sentences that only say "refused". */
export function isRefusalBoilerplate(message: string | undefined): boolean {
  const text = (message ?? "").trim().toLowerCase();
  return text === "" || REFUSAL_BOILERPLATE.has(text);
}
