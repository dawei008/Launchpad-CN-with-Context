// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import { Template, Match } from "aws-cdk-lib/assertions";
import { DynamoDBTable } from "../../lib/constructs/dynamodb-table";

function buildTemplate(
  props?: Partial<{
    stream: dynamodb.StreamViewType;
    removalPolicy: cdk.RemovalPolicy;
    deletionProtection: boolean;
  }>,
  context: Record<string, string> = {},
): Template {
  const app = new cdk.App({ context });
  const stack = new cdk.Stack(app, "TestStack");
  new DynamoDBTable(stack, "TestTable", {
    tableName: "test-table",
    partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
    ...props,
  });
  return Template.fromStack(stack);
}

describe("DynamoDBTable construct", () => {
  it("uses PAY_PER_REQUEST billing", () => {
    const template = buildTemplate();
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      BillingMode: "PAY_PER_REQUEST",
    });
  });

  it("enables point-in-time recovery", () => {
    const template = buildTemplate();
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      PointInTimeRecoverySpecification: {
        PointInTimeRecoveryEnabled: true,
      },
    });
  });

  const tableOf = (template: Template) =>
    Object.values(template.findResources("AWS::DynamoDB::Table"))[0] as any;

  it("is kept by default; deletion protection is left to the step after the stack is created", () => {
    const table = tableOf(buildTemplate());
    expect(table.DeletionPolicy).toBe("RetainExceptOnCreate");
    expect(table.UpdateReplacePolicy).toBe("Retain");
    // Not in the template: a protected table cannot be deleted by the rollback
    // of a failed first creation, and the stack would stop in ROLLBACK_FAILED.
    // scripts/cn_data_protection.py turns it on once the stack exists.
    expect(table.Properties).not.toHaveProperty("DeletionProtectionEnabled");
  });

  // The environment's name is a name: it does not decide this.
  it.each(["dev", "prod", "v3"])(
    "is kept whatever the environment is called (env=%s)",
    (env) => {
      const table = tableOf(buildTemplate({}, { env }));
      expect(table.DeletionPolicy).toBe("RetainExceptOnCreate");
      expect(table.Properties).not.toHaveProperty("DeletionProtectionEnabled");
    },
  );

  it.each(["dev", "prod", "v3"])(
    "goes with the stack in a deployment declared ephemeral (env=%s)",
    (env) => {
      const table = tableOf(
        buildTemplate({}, { env, data_retention: "ephemeral" }),
      );
      expect(table.DeletionPolicy).toBe("Delete");
      expect(table.UpdateReplacePolicy).toBe("Delete");
      expect(table.Properties.DeletionProtectionEnabled).toBe(false);
    },
  );

  it("allows overriding removal policy; deletion protection follows it", () => {
    const table = tableOf(
      buildTemplate({ removalPolicy: cdk.RemovalPolicy.DESTROY }),
    );
    expect(table.DeletionPolicy).toBe("Delete");
    // A protected table would make the stack's own deletion fail.
    expect(table.Properties.DeletionProtectionEnabled).toBe(false);
  });

  it("allows overriding deletion protection on its own", () => {
    const off = tableOf(buildTemplate({ deletionProtection: false }));
    expect(off.DeletionPolicy).toBe("RetainExceptOnCreate");
    expect(off.Properties.DeletionProtectionEnabled).toBe(false);
    // A table that states it itself (the query trace table) keeps it in the template.
    const on = tableOf(buildTemplate({ deletionProtection: true }));
    expect(on.Properties.DeletionProtectionEnabled).toBe(true);
  });

  it("has no stream by default", () => {
    const template = buildTemplate();
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      StreamSpecification: Match.absent(),
    });
  });

  it("enables stream when specified", () => {
    const template = buildTemplate({
      stream: dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
    });
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      StreamSpecification: { StreamViewType: "NEW_AND_OLD_IMAGES" },
    });
  });

  it("supports addGlobalSecondaryIndex", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "TestStack");
    const ddbTable = new DynamoDBTable(stack, "TestTable", {
      tableName: "test-table",
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    ddbTable.addGlobalSecondaryIndex({
      indexName: "TestIndex",
      partitionKey: { name: "GSI_PK", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    const template = Template.fromStack(stack);
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      GlobalSecondaryIndexes: Match.arrayWith([
        Match.objectLike({ IndexName: "TestIndex" }),
      ]),
    });
  });
});
