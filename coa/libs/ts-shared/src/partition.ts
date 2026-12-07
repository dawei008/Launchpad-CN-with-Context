// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * AWS partition and DNS suffix for a region.
 *
 * ARNs and service hosts differ between partitions: `arn:aws:` and
 * `amazonaws.com` in the commercial partition, `arn:aws-cn:` and
 * `amazonaws.com.cn` in the China partition. This module is the only place in
 * TypeScript that maps a region to a partition; `scripts/cn_lint.sh` rejects new
 * hard-coded literals elsewhere. The Python counterpart is `coa_common.partition`.
 *
 * CDK constructs do NOT use this for ARNs: they use `cdk.Aws.PARTITION` and
 * `cdk.Aws.URL_SUFFIX`, which CloudFormation resolves at deploy time. See
 * docs/cn/interfaces/partition.md.
 */

export type AwsPartition = "aws" | "aws-cn" | "aws-us-gov";

/** Region prefix → partition and DNS suffix. A region matching none is commercial. */
const PARTITIONS: ReadonlyArray<{
  readonly regionPrefix: string;
  readonly partition: AwsPartition;
  readonly dnsSuffix: string;
}> = [
  { regionPrefix: "cn-", partition: "aws-cn", dnsSuffix: "amazonaws.com.cn" },
  {
    regionPrefix: "us-gov-",
    partition: "aws-us-gov",
    dnsSuffix: "amazonaws.com",
  },
];

const DEFAULT_PARTITION: AwsPartition = "aws";
const DEFAULT_DNS_SUFFIX = "amazonaws.com";

/** The partition of `region`: `aws`, `aws-cn` or `aws-us-gov`. */
export function awsPartition(region: string): AwsPartition {
  const name = region.toLowerCase();
  return (
    PARTITIONS.find((p) => name.startsWith(p.regionPrefix))?.partition ??
    DEFAULT_PARTITION
  );
}

/** The DNS suffix of `region`'s partition, without a leading dot. */
export function awsDnsSuffix(region: string): string {
  const name = region.toLowerCase();
  return (
    PARTITIONS.find((p) => name.startsWith(p.regionPrefix))?.dnsSuffix ??
    DEFAULT_DNS_SUFFIX
  );
}

/** Base URL of the Bedrock AgentCore data plane in `region` (no trailing slash). */
export function agentCoreDataPlaneEndpoint(region: string): string {
  return `https://bedrock-agentcore.${region}.${awsDnsSuffix(region)}`;
}
