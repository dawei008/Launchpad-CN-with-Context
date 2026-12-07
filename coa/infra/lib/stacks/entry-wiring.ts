// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * What the stacks of the second deployment phase need in order to work behind
 * the unified entry: the entry's task role as ONE value, and the few pieces of
 * wiring that every stack repeats.
 *
 * Contracts: docs/cn/interfaces/api-auth.md (§4 wrapper, §6 what is wired, §7
 * download tickets) and docs/cn/interfaces/entry.md (§5 parameters, §7 IAM,
 * §14.5 what the entry construct provides: the parameter names and writer
 * `registerEntryBackends`, and the policy statements of the entry's role).
 */

import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";
import { DOWNLOAD_TICKET_PREFIX } from "../constructs/cn/entry";

/** The entry's task role, as handed to every stack that needs it. */
export interface EntryRole {
  readonly role: iam.IRole;
  /** `arn:<partition>:iam::<account>:role/<name>`. */
  readonly roleArn: string;
  /** The role's unique id (`AROA…`). */
  readonly roleId: string;
}

/** Lambda handler string of the API-authentication wrapper. */
export const API_AUTH_WRAPPER_HANDLER = "coa_common.api_auth_wrapper.handler";

/** Key prefix of download-ticket records and claim markers, in both ticket buckets (the entry construct's). */
export { DOWNLOAD_TICKET_PREFIX };

/**
 * Handler and environment of an API integration Lambda.
 *
 * The handler is the wrapper, which admits a request that came through API
 * Gateway only from the entry role, restores the authorizer context the entry
 * sends, and then calls `targetHandler`.
 *
 * `directInvoke`: `allow` only for a function other COA components also invoke
 * directly with hand-built events (sources-api, metric-api, ontology-api-proxy).
 */
export function apiIntegrationHandler(
  entryRole: EntryRole | undefined,
  targetHandler: string,
  directInvoke: "allow" | "deny",
): { handler: string; environment: Record<string, string> } {
  if (!entryRole) {
    throw new Error(
      `API authentication through the entry needs the entry's task role (entryRole) for ${targetHandler}`,
    );
  }
  return {
    handler: API_AUTH_WRAPPER_HANDLER,
    environment: {
      COA_API_AUTH_MODE: "entry-iam",
      COA_API_AUTH_TARGET_HANDLER: targetHandler,
      COA_API_AUTH_ENTRY_ROLE_ARN: entryRole.roleArn,
      COA_API_AUTH_ENTRY_ROLE_ID: entryRole.roleId,
      COA_API_AUTH_DIRECT_INVOKE: directInvoke,
    },
  };
}

/**
 * `COA_DOWNLOAD_DELIVERY` for a unit that mints download links. They are
 * one-time tickets redeemed by the entry, never presigned S3 URLs: the entry
 * fronts the deployment, so the browser never talks to the API's presigner on
 * another origin.
 */
export const DOWNLOAD_DELIVERY_ENVIRONMENT: Readonly<Record<string, string>> = {
  COA_DOWNLOAD_DELIVERY: "entry-ticket",
};

/**
 * Lifecycle of the ticket prefix on a versioned bucket: records and claim
 * markers expire after a day, their non-current versions a day later, and the
 * delete markers that expiry leaves behind are removed. (S3 does not accept the
 * delete-marker clean-up in the same rule as an expiration in days.)
 */
export function addDownloadTicketLifecycle(bucket: s3.Bucket): void {
  bucket.addLifecycleRule({
    id: "ExpireDownloadTickets",
    prefix: DOWNLOAD_TICKET_PREFIX,
    expiration: cdk.Duration.days(1),
    noncurrentVersionExpiration: cdk.Duration.days(1),
  });
  bucket.addLifecycleRule({
    id: "RemoveExpiredDownloadTicketDeleteMarkers",
    prefix: DOWNLOAD_TICKET_PREFIX,
    expiredObjectDeleteMarker: true,
  });
}

/**
 * Give the entry's task role permissions on resources of a later stack. The
 * policy is created in `scope`'s stack and attached to the role, so the stack
 * that owns the entry never refers to a stack deployed after it.
 *
 * `id` must be unique across ALL stacks that grant to the entry's role, not
 * only within `scope`: the policy is an inline policy of that one role, its
 * name is derived from `id` (the stack's name is not part of it), and IAM
 * keeps one inline policy per name. A second stack reusing an id synthesizes
 * and lints cleanly and then fails at deploy with "Policy resource was already
 * managed by another stack". `infra/test/cn-wiring.test.ts`
 * checks the names of every role's inline policies across the whole app.
 */
export function grantToEntryRole(
  scope: Construct,
  id: string,
  entryRole: EntryRole,
  statements: iam.PolicyStatement[],
): iam.Policy {
  return new iam.Policy(scope, id, { roles: [entryRole.role], statements });
}
