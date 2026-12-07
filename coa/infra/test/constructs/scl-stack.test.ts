// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { SCLStack, deployBlockersOf } from "../../lib/constructs/scl-stack";

describe("SCLStack environment", () => {
  const saved = { ...process.env };
  afterEach(() => {
    process.env = { ...saved };
  });

  // Nothing is looked up at synth, also for an imported VPC (`vpc_id`): a stack
  // takes the CLI's account and region only when it is given them.
  it.each([
    ["without vpc_id", {}],
    ["with vpc_id", { vpc_id: "vpc-0abc" }],
  ])("stays environment-agnostic %s", (_case, context) => {
    process.env.CDK_DEFAULT_ACCOUNT = "0".repeat(12);
    process.env.CDK_DEFAULT_REGION = "eu-central-1";
    const stack = new SCLStack(new cdk.App({ context }), "S");
    expect(cdk.Token.isUnresolved(stack.account)).toBe(true);
    expect(cdk.Token.isUnresolved(stack.region)).toBe(true);
  });

  it("synthesizes with vpc_id and no credentials", () => {
    delete process.env.CDK_DEFAULT_ACCOUNT;
    delete process.env.CDK_DEFAULT_REGION;
    const app = new cdk.App({ context: { vpc_id: "vpc-0abc" } });
    expect(() => new SCLStack(app, "S")).not.toThrow();
  });

  it("keeps an explicit env", () => {
    process.env.CDK_DEFAULT_ACCOUNT = "0".repeat(12);
    process.env.CDK_DEFAULT_REGION = "eu-central-1";
    const app = new cdk.App({ context: { vpc_id: "vpc-0abc" } });
    const stack = new SCLStack(app, "S", {
      env: { account: "0".repeat(12), region: "us-east-1" },
    });
    expect(stack.region).toBe("us-east-1");
  });
});

describe("SCLStack deployment switches and stack-level tags", () => {
  const saved = { ...process.env };
  afterEach(() => {
    process.env = { ...saved };
  });

  /** A stack with one taggable resource of each kind that matters here. */
  function tagsOf(
    region: string,
    context: Record<string, string> = {},
  ): { mapping: unknown; queue: unknown; stack: SCLStack } {
    process.env.CDK_DEFAULT_REGION = region;
    const stack = new SCLStack(new cdk.App({ context }), "S");
    const queue = new sqs.CfnQueue(stack, "Queue");
    const mapping = new lambda.CfnEventSourceMapping(stack, "RealMapping", {
      functionName: "fn",
      eventSourceArn: queue.attrArn,
    });
    const template = Template.fromStack(stack).toJSON();
    return {
      stack,
      mapping: template.Resources[stack.getLogicalId(mapping)].Properties.Tags,
      queue: template.Resources[stack.getLogicalId(queue)].Properties.Tags,
    };
  }

  const stackTags = [
    { Key: "Environment", Value: "dev" },
    { Key: "Project", Value: "semantic-context" },
  ];

  it("exposes the resolved switches", () => {
    expect(tagsOf("us-east-1").stack.switches.partition).toBe("aws");
    expect(tagsOf("cn-northwest-1").stack.switches.partition).toBe("aws-cn");
  });

  it("an event source mapping is left untagged, other resources are not", () => {
    const { mapping, queue } = tagsOf("cn-northwest-1");
    expect(mapping).toBeUndefined();
    expect(queue).toEqual(stackTags);
  });

  it("no context key brings the tags back on an event source mapping", () => {
    expect(
      tagsOf("cn-northwest-1", { event_source_mapping_tags: "true" }).mapping,
    ).toBeUndefined();
  });

  it("the Component tag follows the same exclusion", () => {
    class Tagged extends SCLStack {
      constructor(scope: cdk.App) {
        super(scope, "T");
        this.addComponentTag("foundation");
      }
    }
    process.env.CDK_DEFAULT_REGION = "cn-northwest-1";
    const stack = new Tagged(new cdk.App());
    const queue = new sqs.CfnQueue(stack, "Queue");
    const mapping = new lambda.CfnEventSourceMapping(stack, "Mapping", {
      functionName: "fn",
      eventSourceArn: queue.attrArn,
    });
    const template = Template.fromStack(stack).toJSON();
    expect(
      template.Resources[stack.getLogicalId(mapping)].Properties.Tags,
    ).toBeUndefined();
    expect(
      template.Resources[stack.getLogicalId(queue)].Properties.Tags,
    ).toEqual(
      expect.arrayContaining([{ Key: "Component", Value: "foundation" }]),
    );
  });
});

describe("SCLStack deploy blocker", () => {
  it("a stack without one has no rule and reports none", () => {
    const stack = new SCLStack(new cdk.App(), "S");
    new sqs.Queue(stack, "Q");
    expect(stack.deployBlockers).toEqual([]);
    // The only rule is the CDK bootstrap-version check every stack carries.
    expect(Object.keys(Template.fromStack(stack).toJSON().Rules ?? {})).toEqual(
      ["CheckBootstrapVersion"],
    );
    expect(deployBlockersOf(Template.fromStack(stack).toJSON())).toEqual({});
  });

  it("adds a CloudFormation rule that can never hold, with the reason as its text", () => {
    const stack = new SCLStack(new cdk.App(), "S");
    new sqs.Queue(stack, "Q");
    stack.blockDeployment("EntryMissing", "the entry is wired in stage 2");
    const template = Template.fromStack(stack).toJSON();
    expect(template.Rules).toMatchObject({
      DeployBlockerEntryMissing: {
        Assertions: [
          {
            // A parameter value that can never be valid: the parameter admits
            // "blocked" only, the rule requires "deployable".
            Assert: {
              "Fn::Equals": [{ Ref: "DeployBlockerState" }, "deployable"],
            },
            AssertDescription:
              "NOT DEPLOYABLE (EntryMissing): the entry is wired in stage 2",
          },
        ],
      },
    });
    expect(template.Parameters.DeployBlockerState).toEqual({
      Type: "String",
      Default: "blocked",
      AllowedValues: ["blocked"],
      Description: expect.stringContaining("not deployable"),
    });
    // No rule condition: the assertion always takes effect.
    expect(
      template.Rules.DeployBlockerEntryMissing.RuleCondition,
    ).toBeUndefined();
    expect(stack.deployBlockers).toEqual(["EntryMissing"]);
    expect(deployBlockersOf(template)).toEqual({
      EntryMissing:
        "NOT DEPLOYABLE (EntryMissing): the entry is wired in stage 2",
    });
  });

  it("keeps several reasons apart and refuses a repeated or malformed id", () => {
    const stack = new SCLStack(new cdk.App(), "S");
    stack.blockDeployment("A", "first");
    stack.blockDeployment("B", "second");
    expect(stack.deployBlockers).toEqual(["A", "B"]);
    // One parameter, shared by every blocker of the stack.
    expect(
      Object.keys(Template.fromStack(stack).toJSON().Parameters).filter((p) =>
        p.startsWith("DeployBlocker"),
      ),
    ).toEqual(["DeployBlockerState"]);
    expect(() => stack.blockDeployment("A", "again")).toThrow(/already/);
    expect(() => stack.blockDeployment("not an id", "x")).toThrow(
      /letters and digits/,
    );
    expect(() => stack.blockDeployment("C", "  ")).toThrow(/reason/);
  });
});
