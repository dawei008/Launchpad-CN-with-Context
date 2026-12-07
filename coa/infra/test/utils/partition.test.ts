// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import {
  agentCoreDataPlaneEndpoint,
  awsDnsSuffix,
  awsPartition,
} from "@coa/shared";
import {
  dnsSuffixForRegion,
  dnsSuffixOf,
  partitionForRegion,
  partitionOf,
} from "../../lib/utils/partition";

describe("@coa/shared partition table", () => {
  it.each([
    ["us-east-1", "aws", "amazonaws.com"],
    ["eu-west-1", "aws", "amazonaws.com"],
    ["ap-northeast-1", "aws", "amazonaws.com"],
    ["us-gov-west-1", "aws-us-gov", "amazonaws.com"],
    ["cn-north-1", "aws-cn", "amazonaws.com.cn"],
    ["cn-northwest-1", "aws-cn", "amazonaws.com.cn"],
  ])("%s is in %s with suffix %s", (region, partition, suffix) => {
    expect(awsPartition(region)).toBe(partition);
    expect(awsDnsSuffix(region)).toBe(suffix);
  });

  it("builds the AgentCore data-plane host per partition", () => {
    expect(agentCoreDataPlaneEndpoint("us-east-1")).toBe(
      "https://bedrock-agentcore.us-east-1.amazonaws.com",
    );
    expect(agentCoreDataPlaneEndpoint("cn-northwest-1")).toBe(
      "https://bedrock-agentcore.cn-northwest-1.amazonaws.com.cn",
    );
  });
});

describe("CDK partition helpers", () => {
  const resolved = (stack: cdk.Stack, value: string) => stack.resolve(value);

  it("an environment-agnostic stack gets the CloudFormation pseudo parameters", () => {
    const stack = new cdk.Stack(new cdk.App(), "Agnostic");
    expect(resolved(stack, partitionOf(stack))).toEqual({
      Ref: "AWS::Partition",
    });
    expect(resolved(stack, dnsSuffixOf(stack))).toEqual({
      Ref: "AWS::URLSuffix",
    });
  });

  it("a stack pinned to a commercial region gets the commercial literals", () => {
    const stack = new cdk.Stack(new cdk.App(), "Commercial", {
      env: { account: "123456789012", region: "us-east-1" },
    });
    expect(partitionOf(stack)).toBe("aws");
    expect(dnsSuffixOf(stack)).toBe("amazonaws.com");
  });

  it("a stack pinned to a China region gets the China literals", () => {
    const stack = new cdk.Stack(new cdk.App(), "China", {
      env: { account: "123456789012", region: "cn-northwest-1" },
    });
    expect(partitionOf(stack)).toBe("aws-cn");
    expect(dnsSuffixOf(stack)).toBe("amazonaws.com.cn");
  });

  it("resolves the partition of a construct from its stack", () => {
    const stack = new cdk.Stack(new cdk.App(), "China", {
      env: { account: "123456789012", region: "cn-northwest-1" },
    });
    const child = new cdk.CfnResource(stack, "Child", { type: "Test::X::Y" });
    expect(partitionOf(child)).toBe("aws-cn");
  });

  it.each([undefined, "", "*", cdk.Aws.REGION])(
    "region %p names no partition, so the pseudo parameter is used",
    (region) => {
      const stack = new cdk.Stack();
      expect(stack.resolve(partitionForRegion(region))).toEqual({
        Ref: "AWS::Partition",
      });
      expect(stack.resolve(dnsSuffixForRegion(region))).toEqual({
        Ref: "AWS::URLSuffix",
      });
    },
  );
});
