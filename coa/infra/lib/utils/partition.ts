// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Partition and DNS suffix for CDK code.
 *
 * Every ARN and service host built by hand in `infra/` goes through these
 * helpers; `scripts/cn_lint.sh` rejects a hard-coded `arn:aws:` or
 * `.amazonaws.com`. They return:
 *
 *  - the CloudFormation pseudo parameter (`cdk.Aws.PARTITION` /
 *    `cdk.Aws.URL_SUFFIX`) when the region is unresolved, which is the normal
 *    case: COA stacks are environment-agnostic, so the template works in any
 *    partition and CloudFormation fills the value in at deploy time;
 *  - the literal for the region's partition when the region is concrete (a
 *    stack with an explicit `env`), the same
 *    choice `Stack.partition` makes under `@aws-cdk/core:enablePartitionLiterals`.
 *
 * Both forms are correct in both partitions. See docs/cn/interfaces/partition.md.
 */

import * as cdk from "aws-cdk-lib";
import { IConstruct } from "constructs";
import { awsDnsSuffix, awsPartition } from "@coa/shared";

/** Whether `region` is a concrete region name (not a token, not a wildcard). */
function isConcreteRegion(region: string | undefined): region is string {
  return (
    !!region && !cdk.Token.isUnresolved(region) && /^[a-z0-9-]+$/.test(region)
  );
}

/** Partition for an ARN in `region`; a token or wildcard region gives `AWS::Partition`. */
export function partitionForRegion(region: string | undefined): string {
  return isConcreteRegion(region) ? awsPartition(region) : cdk.Aws.PARTITION;
}

/** DNS suffix for a host in `region`; a token or wildcard region gives `AWS::URLSuffix`. */
export function dnsSuffixForRegion(region: string | undefined): string {
  return isConcreteRegion(region) ? awsDnsSuffix(region) : cdk.Aws.URL_SUFFIX;
}

/** Partition of the stack that owns `scope`. Use it for every hand-built ARN. */
export function partitionOf(scope: IConstruct): string {
  return partitionForRegion(cdk.Stack.of(scope).region);
}

/** DNS suffix of the stack that owns `scope` (`amazonaws.com`, `amazonaws.com.cn`). */
export function dnsSuffixOf(scope: IConstruct): string {
  return dnsSuffixForRegion(cdk.Stack.of(scope).region);
}
