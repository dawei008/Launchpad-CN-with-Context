// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";

/**
 * Lets a function that writes or removes a grant advance the authorizer's
 * version counter (`coa_control_plane.authorization.cache_version`): one
 * `UpdateItem` on the CacheInvalidation table, nothing else of it. The function
 * also needs `CACHE_INVALIDATION_TABLE_NAME` in its environment.
 */
export function grantAdvanceCacheVersion(
  cacheInvalidationTable: dynamodb.ITable,
  grantee: iam.IGrantable,
): void {
  cacheInvalidationTable.grant(grantee, "dynamodb:UpdateItem");
}
