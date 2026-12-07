// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Download references.
 *
 * Where a browser cannot use a presigned S3 URL (a deployment served through
 * one self-built origin without CloudFront), the API returns a *download
 * reference* in the fields that otherwise carry a presigned URL: `/files/<ticket>`.
 * It is redeemed once, on the page's own origin, like every other data request
 * (`@auth` `dataFetch`: the console's session, no token), and the answer is the file.
 *
 * The answer comes from the origin that holds the user's session, and part of
 * these files is uploaded by namespace editors. So a reference is only ever
 * fetched as data - text or JSON to parse, or bytes to save - and never opened:
 * not in a window, not in a frame, not through a blob URL that is navigated to.
 */

import { DOWNLOAD_PREFIX, dataFetch } from "@auth";

const REFERENCE_PREFIX = "/files/";

/** Whether `value` is a download reference rather than a URL. */
export function isDownloadReference(value: unknown): value is string {
  return (
    typeof value === "string" &&
    value.startsWith(REFERENCE_PREFIX) &&
    // One ticket: no further path, no query, no fragment, nothing that could
    // make the request go anywhere but this origin's /files/.
    /^\/files\/[A-Za-z0-9_.-]+$/.test(value)
  );
}

/**
 * Redeem a download reference at the console's address (`DOWNLOAD_PREFIX` + the ticket).
 * The request follows no redirect: the answer is the entry's or an error.
 */
export async function fetchDownloadReference(
  reference: string,
): Promise<Response> {
  if (!isDownloadReference(reference)) {
    throw new Error("Not a download reference.");
  }
  const ticket = reference.slice(REFERENCE_PREFIX.length);
  return dataFetch(`${DOWNLOAD_PREFIX}${ticket}`, {
    method: "GET",
    cache: "no-store",
  });
}
