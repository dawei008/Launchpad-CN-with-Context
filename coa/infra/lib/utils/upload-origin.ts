// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import { Token } from "aws-cdk-lib";

/**
 * The one browser origin whose pages may upload straight into a bucket with a
 * presigned URL: `https://host[:port]`, stated by the deployment.
 *
 * A bucket's CORS rule is not access control (the presigned URL is), but it
 * decides which pages a browser lets use such a URL. There is no default: a
 * fallback to `*` would admit every page of every site, and nothing would
 * say so. A wildcard, a list, a path, or plain `http`
 * (other than to `localhost`, for a developer's machine) is refused at synth.
 * A deploy-time value cannot be inspected and is passed through.
 */
export function requireUploadOrigin(
  origin: string | undefined,
  what: string,
): string {
  if (origin === undefined || origin === null || origin === "") {
    throw new Error(
      `${what}: allowedOrigin is required (the origin of the pages that upload to this bucket, ` +
        '"https://host[:port]"); there is no default',
    );
  }
  if (Token.isUnresolved(origin)) return origin;
  const ok =
    /^https:\/\/[A-Za-z0-9.-]+(:\d{1,5})?$/.test(origin) ||
    /^http:\/\/localhost(:\d{1,5})?$/.test(origin);
  if (!ok) {
    throw new Error(
      `${what}: allowedOrigin must be one origin, "https://host[:port]" without a path, a wildcard or a list ` +
        `(got "${origin}")`,
    );
  }
  return origin;
}
