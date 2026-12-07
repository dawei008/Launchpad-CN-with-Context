// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * IAM for the entry when it authenticates API calls itself and redeems download
 * tickets (docs/cn/interfaces/api-auth.md §6.2 and §7.5).
 *
 * The functions return policy statements for the entry's task role and attach
 * nothing. The resources they name - the authorizer function, the REST API, the
 * two buckets - belong to the second deployment phase, the role to the first:
 * the caller decides in which stack the policy lives (`PublicEntry` has `grant…`
 * methods that add them to the role's own policy; a phase-two stack can instead
 * put them into an `iam.Policy` of its own and attach that to `entry.taskRole`).
 */

import * as iam from "aws-cdk-lib/aws-iam";

/** How the entry authenticates `/api/` (`ENTRY_API_AUTH`). */
export type EntryApiAuth = "passthrough" | "entry-iam";

/** Variable of the entry container that selects the mode. */
export const ENTRY_API_AUTH_ENV = "ENTRY_API_AUTH";

/** The two stores a download ticket can name (`store` in api-auth.md §7.2). */
export type EntryDownloadStore = "ontology" | "metric";

/** Prefix of ticket records and claim markers in both buckets. */
export const DOWNLOAD_TICKET_PREFIX = "download-tickets/";

/** Object-key patterns the entry may read per store: exactly what a ticket can point at (§7.2 rule 8). */
const DOWNLOAD_OBJECT_PATTERNS: Record<EntryDownloadStore, string[]> = {
  ontology: ["proposals/*", "downloads/*"],
  metric: ["*/exports/*"],
};

/** `lambda:InvokeFunction` on the authorizer function (and its versions and aliases). */
export function entryAuthorizerInvokeStatements(
  authorizerFunctionArn: string,
): iam.PolicyStatement[] {
  return [
    new iam.PolicyStatement({
      sid: "InvokeApiAuthorizer",
      actions: ["lambda:InvokeFunction"],
      resources: [authorizerFunctionArn, `${authorizerFunctionArn}:*`],
    }),
  ];
}

/**
 * `execute-api:Invoke` on every method of one REST API.
 *
 * `apiArn` is `arn:<p>:execute-api:<region>:<account>:<api-id>` (no stage). In
 * the same account the API's resource policy alone already allows the entry
 * role; this identity statement is harmless and keeps the grant visible.
 */
export function entryApiInvokeStatements(
  apiArn: string,
): iam.PolicyStatement[] {
  return [
    new iam.PolicyStatement({
      sid: "InvokePrivateApi",
      actions: ["execute-api:Invoke"],
      resources: [`${apiArn}/*`],
    }),
  ];
}

/**
 * What redeeming tickets of one store needs on its bucket (§7.5): read the
 * record, the claim marker and the objects a ticket can name; create under the
 * ticket prefix; and list that prefix, without which a missing record is
 * `AccessDenied` instead of `NoSuchKey` and cannot be told from a permission
 * error. No statement lets the entry read any other object of the bucket.
 */
export function entryDownloadStoreStatements(
  store: EntryDownloadStore,
  bucketArn: string,
): iam.PolicyStatement[] {
  const label = store === "ontology" ? "Ontology" : "Metric";
  return [
    new iam.PolicyStatement({
      sid: `Read${label}Downloads`,
      actions: ["s3:GetObject"],
      resources: [
        ...DOWNLOAD_OBJECT_PATTERNS[store].map(
          (pattern) => `${bucketArn}/${pattern}`,
        ),
        `${bucketArn}/${DOWNLOAD_TICKET_PREFIX}*`,
      ],
    }),
    new iam.PolicyStatement({
      sid: `Claim${label}DownloadTickets`,
      actions: ["s3:PutObject"],
      resources: [`${bucketArn}/${DOWNLOAD_TICKET_PREFIX}*`],
    }),
    new iam.PolicyStatement({
      sid: `List${label}DownloadTickets`,
      actions: ["s3:ListBucket"],
      resources: [bucketArn],
      conditions: {
        StringLike: { "s3:prefix": [`${DOWNLOAD_TICKET_PREFIX}*`] },
      },
    }),
  ];
}
