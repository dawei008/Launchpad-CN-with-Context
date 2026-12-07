// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Match, Template } from "aws-cdk-lib/assertions";
import {
  METADATA_STORE_READ_ACTIONS,
  METADATA_STORE_WRITE_ACTIONS,
  MetadataTable,
  grantMetadataStoreRead,
  grantMetadataStoreReadWrite,
  importMetadataTable,
  metadataStoreEnvironment,
} from "../../../lib/constructs/cn/metadata-table";

function build(
  context: Record<string, string> = {},
  props?: ConstructorParameters<typeof MetadataTable>[2],
): { stack: cdk.Stack; metadata: MetadataTable } {
  const app = new cdk.App({ context });
  const stack = new cdk.Stack(app, "TestStack");
  const metadata = new MetadataTable(stack, "MetadataStore", props);
  return { stack, metadata };
}

function tableResource(stack: cdk.Stack): any {
  const tables = Template.fromStack(stack).findResources(
    "AWS::DynamoDB::Table",
  );
  expect(Object.keys(tables)).toHaveLength(1);
  return Object.values(tables)[0];
}

/** Actions of the single policy statement attached to `role`. */
function policyStatements(stack: cdk.Stack): any[] {
  const policies = Template.fromStack(stack).findResources("AWS::IAM::Policy");
  return Object.values(policies).flatMap(
    (p: any) => p.Properties.PolicyDocument.Statement,
  );
}

describe("MetadataTable", () => {
  it("has the key schema the run-time store expects and no secondary index", () => {
    const { stack } = build();
    const table = tableResource(stack);
    expect(table.Properties.KeySchema).toEqual([
      { AttributeName: "PK", KeyType: "HASH" },
      { AttributeName: "SK", KeyType: "RANGE" },
    ]);
    expect(table.Properties.AttributeDefinitions).toEqual([
      { AttributeName: "PK", AttributeType: "S" },
      { AttributeName: "SK", AttributeType: "S" },
    ]);
    // Every read is a strongly consistent base-table read; an index would not be.
    expect(table.Properties.GlobalSecondaryIndexes).toBeUndefined();
    expect(table.Properties.LocalSecondaryIndexes).toBeUndefined();
  });

  it("uses on-demand billing, point-in-time recovery and encryption at rest", () => {
    const { stack } = build();
    Template.fromStack(stack).hasResourceProperties("AWS::DynamoDB::Table", {
      BillingMode: "PAY_PER_REQUEST",
      PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
      SSESpecification: { SSEEnabled: true },
    });
    expect(
      tableResource(stack).Properties.ProvisionedThroughput,
    ).toBeUndefined();
  });

  it("is named with the deployment prefix and environment", () => {
    const { stack } = build({ resource_prefix: "acme", env: "stage" });
    expect(tableResource(stack).Properties.TableName).toBe(
      "acme-stage-metadata-store",
    );
  });

  it("is kept unless the deployment is declared ephemeral, whatever its name", () => {
    for (const env of ["dev", "prod"]) {
      const kept = tableResource(build({ env }).stack);
      expect(kept.DeletionPolicy).toBe("RetainExceptOnCreate");
      expect(kept.UpdateReplacePolicy).toBe("Retain");
      // Turned on after the stack is created, not in the template.
      expect(kept.Properties).not.toHaveProperty("DeletionProtectionEnabled");

      const ephemeral = tableResource(
        build({ env, data_retention: "ephemeral" }).stack,
      );
      expect(ephemeral.DeletionPolicy).toBe("Delete");
      expect(ephemeral.UpdateReplacePolicy).toBe("Delete");
      expect(ephemeral.Properties.DeletionProtectionEnabled).toBe(false);
    }
  });

  it("lets the stack override the removal policy", () => {
    const { stack } = build({}, { removalPolicy: cdk.RemovalPolicy.DESTROY });
    expect(tableResource(stack).DeletionPolicy).toBe("Delete");
  });

  it("publishes its name and ARN to SSM under the deployment prefix", () => {
    const { stack } = build({ resource_prefix: "acme", env: "stage" });
    const template = Template.fromStack(stack);
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/acme/metadata-store/table-name",
      Type: "String",
      Value: { Ref: Match.stringLikeRegexp("MetadataStoreTable") },
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/acme/metadata-store/table-arn",
      Type: "String",
      Value: {
        "Fn::GetAtt": [Match.stringLikeRegexp("MetadataStoreTable"), "Arn"],
      },
    });
  });

  it("can skip the SSM parameters", () => {
    const { stack } = build({}, { publishToSsm: false });
    Template.fromStack(stack).resourceCountIs("AWS::SSM::Parameter", 0);
  });

  it("creates nothing but the table and its two parameters", () => {
    const { stack } = build();
    const resources = Template.fromStack(stack).toJSON().Resources;
    expect(
      Object.values(resources)
        .map((r: any) => r.Type)
        .sort(),
    ).toEqual([
      "AWS::DynamoDB::Table",
      "AWS::SSM::Parameter",
      "AWS::SSM::Parameter",
    ]);
  });

  it("does not hard-code a partition in a China deployment", () => {
    const previous = process.env.CDK_DEFAULT_REGION;
    process.env.CDK_DEFAULT_REGION = "cn-northwest-1";
    try {
      const { stack, metadata } = build();
      const role = new iam.Role(stack, "Role", {
        assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      });
      metadata.grantReadWrite(role);
      const text = JSON.stringify(Template.fromStack(stack).toJSON());
      expect(text).not.toMatch(/arn:aws(-cn)?:/);
    } finally {
      if (previous === undefined) delete process.env.CDK_DEFAULT_REGION;
      else process.env.CDK_DEFAULT_REGION = previous;
    }
  });
});

describe("metadata store grants", () => {
  function withRole(): {
    stack: cdk.Stack;
    metadata: MetadataTable;
    role: iam.Role;
  } {
    const { stack, metadata } = build();
    const role = new iam.Role(stack, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    return { stack, metadata, role };
  }

  it("read grant allows exactly the three read actions on the table", () => {
    const { stack, metadata, role } = withRole();
    const grant = grantMetadataStoreRead(metadata.table, role);
    expect(grant.success).toBe(true);

    const statements = policyStatements(stack);
    expect(statements).toHaveLength(1);
    expect(statements[0].Effect).toBe("Allow");
    expect([...statements[0].Action].sort()).toEqual(
      ["dynamodb:BatchGetItem", "dynamodb:GetItem", "dynamodb:Query"].sort(),
    );
    expect(JSON.stringify(statements[0].Resource)).toContain(
      "MetadataStoreTable",
    );
  });

  it("read grant allows no write and no scan", () => {
    const { stack, metadata, role } = withRole();
    metadata.grantRead(role);
    const actions: string[] = policyStatements(stack).flatMap((s) => s.Action);
    for (const forbidden of [
      "dynamodb:PutItem",
      "dynamodb:UpdateItem",
      "dynamodb:DeleteItem",
      "dynamodb:BatchWriteItem",
      "dynamodb:Scan",
      "dynamodb:*",
    ]) {
      expect(actions).not.toContain(forbidden);
    }
  });

  it("read-write grant adds exactly the three item write actions", () => {
    const { stack, metadata, role } = withRole();
    grantMetadataStoreReadWrite(metadata.table, role);
    const statements = policyStatements(stack);
    expect(statements).toHaveLength(1);
    expect([...statements[0].Action].sort()).toEqual(
      [...METADATA_STORE_READ_ACTIONS, ...METADATA_STORE_WRITE_ACTIONS].sort(),
    );
    expect(statements[0].Action).not.toContain("dynamodb:Scan");
    expect(statements[0].Action).not.toContain("dynamodb:*");
  });

  it("grants are scoped to this table, never to *", () => {
    const { stack, metadata, role } = withRole();
    metadata.grantReadWrite(role);
    for (const statement of policyStatements(stack)) {
      const resources = [statement.Resource].flat();
      expect(resources).not.toContain("*");
      expect(
        resources.filter(
          (r: any) =>
            r !== undefined && !("Ref" in r && r.Ref === "AWS::NoValue"),
        ),
      ).toEqual([
        { "Fn::GetAtt": [expect.stringMatching(/MetadataStoreTable/), "Arn"] },
      ]);
    }
  });

  it("works for a Lambda function as grantee", () => {
    const { stack, metadata } = build();
    const fn = new lambda.Function(stack, "Fn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromInline("def handler(e, c): pass"),
      environment: metadata.environment(),
    });
    metadata.grantRead(fn);
    Template.fromStack(stack).hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: [
          Match.objectLike({ Action: [...METADATA_STORE_READ_ACTIONS] }),
        ],
      },
    });
  });
});

describe("metadataStoreEnvironment", () => {
  it("returns the table name and nothing else: no backend selector, no domain id", () => {
    const { stack, metadata } = build();
    const env = metadataStoreEnvironment(metadata.table);
    expect(Object.keys(env)).toEqual(["METADATA_STORE_TABLE_NAME"]);
    expect(stack.resolve(env.METADATA_STORE_TABLE_NAME)).toEqual({
      Ref: expect.stringMatching(/MetadataStoreTable/),
    });
  });

  it("sets no role to assume", () => {
    const { metadata } = build();
    const env = metadata.environment();
    expect(env).not.toHaveProperty("PROJECT_ACCESS_ROLE_ARN");
    expect(env).not.toHaveProperty("PROJECT_ACCESS_ROLE_ARN_SSM");
  });

  it("reaches a Lambda's configuration", () => {
    const { stack, metadata } = build();
    new lambda.Function(stack, "Fn", {
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.handler",
      code: lambda.Code.fromInline("def handler(e, c): pass"),
      environment: { ...metadata.environment() },
    });
    Template.fromStack(stack).hasResourceProperties("AWS::Lambda::Function", {
      Environment: {
        Variables: {
          METADATA_STORE_TABLE_NAME: {
            Ref: Match.stringLikeRegexp("MetadataStoreTable"),
          },
        },
      },
    });
  });
});

describe("importMetadataTable", () => {
  it("resolves the table from SSM in another stack and can be granted and wired", () => {
    const app = new cdk.App({
      context: { resource_prefix: "acme", env: "stage" },
    });
    const consumer = new cdk.Stack(app, "ConsumerStack");
    const table = importMetadataTable(consumer, "MetadataStoreTable");
    const role = new iam.Role(consumer, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    grantMetadataStoreRead(table, role);
    const env = metadataStoreEnvironment(table);

    const template = Template.fromStack(consumer);
    // The ARN comes from the SSM parameter the owning stack publishes: no cross-stack export.
    const parameters = template.toJSON().Parameters as Record<string, any>;
    const ssmParams = Object.entries(parameters).filter(
      ([, p]) => p.Default === "/acme/metadata-store/table-arn",
    );
    expect(ssmParams).toHaveLength(1);
    expect(ssmParams[0][1].Type).toBe("AWS::SSM::Parameter::Value<String>");
    template.resourceCountIs("AWS::DynamoDB::Table", 0);

    const statements = policyStatements(consumer);
    expect(statements).toHaveLength(1);
    expect([...statements[0].Action].sort()).toEqual(
      [...METADATA_STORE_READ_ACTIONS].sort(),
    );
    expect(JSON.stringify(statements[0].Resource)).toContain(ssmParams[0][0]);
    expect(
      JSON.stringify(consumer.resolve(env.METADATA_STORE_TABLE_NAME)),
    ).toContain(ssmParams[0][0]);
  });
});
