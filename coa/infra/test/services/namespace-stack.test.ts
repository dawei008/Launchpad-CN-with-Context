// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import { NamespaceStack } from "../../lib/stacks/services";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";
import {
  METADATA_STORE_READ_ACTIONS,
  METADATA_STORE_WRITE_ACTIONS,
} from "../../lib/constructs/cn/metadata-table";

// Mock bundlePython to avoid running pip install and hashing the monorepo root.
jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  "aws:cdk:bundling-stacks": [],
};

/**
 * A NamespaceStack with its dependencies: VPC, Lambda security group, the two
 * authorization tables and the entry's task role (the one caller the
 * integration Lambdas accept through API Gateway).
 */
function synthNamespace(
  id: string,
  extraProps: { vkgClusterArn?: string } = {},
): Template {
  const app = new cdk.App({ context: TEST_CONTEXT });
  const depStack = new cdk.Stack(app, `${id}Dep`);
  const vpc = new ec2.Vpc(depStack, "Vpc");
  const lambdaSecurityGroup = new ec2.SecurityGroup(depStack, "LambdaSG", {
    vpc,
    allowAllOutbound: true,
  });
  const table = (tableId: string) =>
    new dynamodb.Table(depStack, tableId, {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
  const entryRoleArn = "arn:aws-cn:iam::123456789012:role/coa-dev-entry-task";
  return Template.fromStack(
    new NamespaceStack(app, id, {
      vpc,
      lambdaSecurityGroup,
      rolesTable: table("Roles"),
      resourceRoleMappingsTable: table("RRM"),
      cacheInvalidationTable: table("CacheInvalidation"),
      entryRole: {
        role: iam.Role.fromRoleArn(depStack, "EntryTaskRole", entryRoleArn),
        roleArn: entryRoleArn,
        roleId: "AROAEXAMPLEENTRYTASK",
      },
      ...extraProps,
    }),
  );
}

type PolicyStatement = { Action: unknown; Effect: string; Resource: unknown };

/** Every statement of the inline policies attached to one role. */
function statementsOfRole(
  template: Template,
  roleId: string,
): PolicyStatement[] {
  return Object.values(template.findResources("AWS::IAM::Policy"))
    .filter((policy) =>
      (policy.Properties.Roles as { Ref: string }[]).some(
        (role) => role.Ref === roleId,
      ),
    )
    .flatMap(
      (policy) =>
        policy.Properties.PolicyDocument.Statement as PolicyStatement[],
    );
}

describe("NamespaceStack", () => {
  let template: Template;

  beforeAll(() => {
    template = synthNamespace("TestNamespace");
  });

  // A grant just written (or removed) counts on its principal's next request:
  // whoever writes it advances the authorizer's version counter before answering.
  it.each(["coa-dev-namespace-api", "coa-dev-grants-api"])(
    "lets %s advance the authorizer's version counter, and nothing else of that table",
    (functionName) => {
      const functions = template.findResources("AWS::Lambda::Function", {
        Properties: { FunctionName: functionName },
      });
      const [fn] = Object.values(functions);
      const tableName = fn.Properties.Environment.Variables
        .CACHE_INVALIDATION_TABLE_NAME as { "Fn::ImportValue": string };
      expect(tableName["Fn::ImportValue"]).toContain("CacheInvalidation");

      const roleId = (fn.Properties.Role as { "Fn::GetAtt": string[] })[
        "Fn::GetAtt"
      ][0];
      const onCounter = statementsOfRole(template, roleId).filter((statement) =>
        JSON.stringify(statement.Resource).includes("CacheInvalidation"),
      );
      expect(onCounter).toHaveLength(1);
      expect(onCounter[0].Action).toBe("dynamodb:UpdateItem");
      expect(onCounter[0].Effect).toBe("Allow");
    },
  );

  // A person's grants end with their account: the identity stack's functions
  // invoke this function by its fixed name before they delete an account or
  // give out an address (lib/utils/account-grants.ts).
  describe("the account-grants function", () => {
    const fnOf = () =>
      Object.values(
        template.findResources("AWS::Lambda::Function", {
          Properties: { FunctionName: "coa-dev-account-grants" },
        }),
      );

    it("is the account-grants handler itself, on no API route and behind no wrapper", () => {
      const [fn] = fnOf();
      expect(fn).toBeDefined();
      expect(fn.Properties.Handler).toBe(
        "coa_control_plane.grants.account_grants.handler",
      );
      const variables = fn.Properties.Environment.Variables;
      expect(Object.keys(variables).sort()).toEqual([
        "ALLOWED_ORIGIN",
        "CACHE_INVALIDATION_TABLE_NAME",
        "RESOURCE_ROLE_MAPPINGS_TABLE",
      ]);
      // nothing but IAM decides who invokes it: no resource policy lets a
      // service or an API in
      const logicalId = Object.keys(
        template.findResources("AWS::Lambda::Function", {
          Properties: { FunctionName: "coa-dev-account-grants" },
        }),
      )[0];
      const permissions = Object.values(
        template.findResources("AWS::Lambda::Permission"),
      ).filter((p) =>
        JSON.stringify(p.Properties.FunctionName).includes(logicalId),
      );
      expect(permissions).toEqual([]);
    });

    it("leaves the grants API's function refusing a direct invocation", () => {
      const [api] = Object.values(
        template.findResources("AWS::Lambda::Function", {
          Properties: { FunctionName: "coa-dev-grants-api" },
        }),
      );
      expect(api.Properties.Environment.Variables).toMatchObject({
        COA_API_AUTH_MODE: "entry-iam",
        COA_API_AUTH_DIRECT_INVOKE: "deny",
      });
    });

    it("reads the grants table and removes a grant, advances the version counter, and holds nothing else", () => {
      const [fn] = fnOf();
      const roleId = (fn.Properties.Role as { "Fn::GetAtt": string[] })[
        "Fn::GetAtt"
      ][0];
      const statements = statementsOfRole(template, roleId);
      const onGrants = statements.filter((statement) =>
        JSON.stringify(statement.Resource).includes("RRM"),
      );
      expect(
        onGrants
          .flatMap((s) =>
            ([] as string[]).concat(s.Action as string | string[]),
          )
          .sort(),
      ).toEqual([
        "dynamodb:DeleteItem",
        "dynamodb:GetItem",
        "dynamodb:Query",
        "dynamodb:Scan",
      ]);
      const onCounter = statements.filter((statement) =>
        JSON.stringify(statement.Resource).includes("CacheInvalidation"),
      );
      expect(onCounter.map((s) => s.Action)).toEqual(["dynamodb:UpdateItem"]);
      // no other table, no secret, no function, no write of a grant
      expect(statements).toHaveLength(onGrants.length + onCounter.length);
    });

    it("shares the platform Lambda security group", () => {
      const [fn] = fnOf();
      const sgs: unknown[] = fn.Properties.VpcConfig.SecurityGroupIds;
      expect(sgs).toHaveLength(1);
      expect(JSON.stringify(sgs[0])).toContain("LambdaSG");
    });
  });

  it("gives the functions that only read grants no way to advance the counter", () => {
    for (const functionName of [
      "coa-dev-roles-api",
      "coa-dev-platform-roles-api",
    ]) {
      const [fn] = Object.values(
        template.findResources("AWS::Lambda::Function", {
          Properties: { FunctionName: functionName },
        }),
      );
      expect(
        fn.Properties.Environment.Variables.CACHE_INVALIDATION_TABLE_NAME,
      ).toBeUndefined();
    }
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-namespace-api", "-grants-api"]);
  });

  test("roles, platform-roles and grants Lambdas share the platform Lambda SG", () => {
    // A per-function auto SG is a new Hyperplane ENI combination, which costs
    // ~228 s on first deploy; the shared SG reuses the pre-warmed ENI.
    for (const name of ["roles-api", "platform-roles-api", "grants-api"]) {
      const fns = template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${name}`,
        },
      });
      const [fn] = Object.values(fns);
      expect(fn).toBeDefined();
      const sgs: unknown[] = fn.Properties.VpcConfig.SecurityGroupIds;
      expect(sgs).toHaveLength(1);
      expect(JSON.stringify(sgs[0])).toContain("LambdaSG");
    }
    const autoSgs = Object.keys(
      template.findResources("AWS::EC2::SecurityGroup"),
    ).filter((id) =>
      /^(Roles|PlatformRoles|Grants)ApiFnSecurityGroup/.test(id),
    );
    expect(autoSgs).toEqual([]);
  });

  test("creates Namespaces table with PK/SK", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: Match.stringLikeRegexp("namespaces$"),
      KeySchema: Match.arrayWith([
        { AttributeName: "PK", KeyType: "HASH" },
        { AttributeName: "SK", KeyType: "RANGE" },
      ]),
    });
  });

  test("Namespaces table has NameByIndex GSI", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: Match.stringLikeRegexp("namespaces$"),
      GlobalSecondaryIndexes: Match.arrayWith([
        Match.objectLike({
          IndexName: "NameByIndex",
          KeySchema: [{ AttributeName: "name", KeyType: "HASH" }],
          Projection: { ProjectionType: "ALL" },
        }),
      ]),
    });
  });

  test("the catalog is the metadata table: no DataZone resource, action, role or parameter", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-metadata-store`,
    });
    const json = template.toJSON();
    const types = Object.values(
      json.Resources as Record<string, { Type: string }>,
    ).map((r) => r.Type);
    expect(types.filter((t) => t.startsWith("AWS::DataZone::"))).toEqual([]);
    expect(types).not.toContain("AWS::CloudFormation::CustomResource");
    const text = JSON.stringify(json);
    for (const gone of [
      "datazone:",
      "smus-exec",
      "smus-login",
      "dz-project-access",
      "/smus/",
      "CoaRelationalTable",
      "AssetTypeCrFn",
    ]) {
      expect(text).not.toContain(gone);
    }
    for (const output of ["DomainId", "DomainArn", "LoginRoleArn"]) {
      expect(json.Outputs?.[output]).toBeUndefined();
    }
  });

  // The statements a function's role gets on the metadata table.
  const metadataTableStatements = (policyName: RegExp): any[] =>
    Object.values(template.findResources("AWS::IAM::Policy"))
      .filter((p) => policyName.test(String(p.Properties.PolicyName)))
      .flatMap((p) => p.Properties.PolicyDocument.Statement)
      .filter((s: any) => JSON.stringify(s.Resource).includes("MetadataStore"));

  test.each([
    ["the namespace API", /NamespaceApiFn/, "namespace-api"],
    ["DeletePlatform", /DeletePlatformFn/, "ns-deletion-platform"],
  ])(
    "%s reads and writes the metadata table and gets the catalog variables",
    (_unit, policyName, functionName) => {
      const statements = metadataTableStatements(policyName);
      expect(statements).toHaveLength(1);
      expect(statements[0].Effect).toBe("Allow");
      expect([...statements[0].Action].sort()).toEqual(
        [
          ...METADATA_STORE_READ_ACTIONS,
          ...METADATA_STORE_WRITE_ACTIONS,
        ].sort(),
      );
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${functionName}`,
        Environment: {
          Variables: Match.objectLike({
            METADATA_STORE_TABLE_NAME: {
              Ref: Match.stringLikeRegexp("^MetadataStore"),
            },
            METADATA_STORE_BACKEND: Match.absent(),
            SMUS_DOMAIN_ID: Match.absent(),
            DATAZONE_DOMAIN_ID: Match.absent(),
          }),
        },
      });
    },
  );

  test("no role in the stack may assume another role", () => {
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    expect(
      statements.filter((s: any) =>
        [s.Action].flat().includes("sts:AssumeRole"),
      ),
    ).toEqual([]);
  });

  test("creates Create Namespace Lambda in VPC with private subnets", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-namespace-api`,
      Runtime: "python3.12",
      Timeout: 15,
      MemorySize: 256,
      VpcConfig: {
        SubnetIds: Match.anyValue(),
        SecurityGroupIds: Match.anyValue(),
      },
      Environment: {
        Variables: Match.objectLike({
          NAMESPACES_TABLE: Match.anyValue(),
          ROLES_TABLE: Match.anyValue(),
          RESOURCE_ROLE_MAPPINGS_TABLE: Match.anyValue(),
          DATAZONE_DOMAIN_ID: Match.absent(),
        }),
      },
    });
  });

  test("does not create the legacy datazone-project-access role", () => {
    const roles = template.findResources("AWS::IAM::Role");
    const legacy = Object.values(roles).find(
      (r) =>
        r.Properties?.RoleName ===
        `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-datazone-project-access`,
    );
    expect(legacy).toBeUndefined();
  });

  test("does not publish the legacy project-access-role-arn SSM param", () => {
    const params = template.findResources("AWS::SSM::Parameter");
    const legacy = Object.values(params).find(
      (p) =>
        p.Properties?.Name ===
        `/${DEFAULT_RESOURCE_PREFIX}/smus/project-access-role-arn`,
    );
    expect(legacy).toBeUndefined();
  });

  test("NamespaceApiFn is granted read-only Query on the sources table ByNamespace GSI for the active-sources precondition check", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "dynamodb:Query",
            Resource: Match.arrayWith([
              {
                "Fn::Join": [
                  "",
                  Match.arrayWith([
                    Match.stringLikeRegexp("sources/index/ByNamespace"),
                  ]),
                ],
              },
            ]),
          }),
        ]),
      },
      PolicyName: Match.stringLikeRegexp("NamespaceApiFn"),
    });
  });

  test("NamespaceApiFn has SOURCES_TABLE in its environment", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("namespace-api$"),
      Environment: {
        Variables: Match.objectLike({
          SOURCES_TABLE: Match.anyValue(),
        }),
      },
    });
  });

  // When a VKG cluster is wired in, GetNamespace resolves VKG health from ECS
  // (resolve_vkg_health), which needs both VKG_CLUSTER_ARN and a scoped
  // ecs:DescribeServices grant. Without these, health resolves to UNKNOWN for
  // every namespace.
  describe("with vkgClusterArn", () => {
    const vkgClusterArn =
      "arn:aws-cn:ecs:cn-northwest-1:123456789012:cluster/coa-test-vkg";
    let vkgTemplate: Template;

    beforeAll(() => {
      vkgTemplate = synthNamespace("TestNamespaceVkg", { vkgClusterArn });
    });

    test("NamespaceApiFn has VKG_CLUSTER_ARN in its environment", () => {
      vkgTemplate.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: Match.stringLikeRegexp("namespace-api$"),
        Environment: {
          Variables: Match.objectLike({
            VKG_CLUSTER_ARN: vkgClusterArn,
          }),
        },
      });
    });

    test("NamespaceApiFn is granted ecs read actions scoped to the VKG cluster", () => {
      vkgTemplate.hasResourceProperties("AWS::IAM::Policy", {
        PolicyDocument: {
          Statement: Match.arrayWith([
            Match.objectLike({
              Action: [
                "ecs:DescribeServices",
                "ecs:ListTasks",
                "ecs:DescribeTasks",
              ],
              Effect: "Allow",
              Resource: "*",
              Condition: {
                ArnLike: { "ecs:cluster": vkgClusterArn },
              },
            }),
          ]),
        },
        PolicyName: Match.stringLikeRegexp("NamespaceApiFn"),
      });
    });
  });

  test("NamespaceApiFn omits VKG_CLUSTER_ARN when no cluster is wired in", () => {
    const fn = Object.values(
      template.findResources("AWS::Lambda::Function", {
        Properties: {
          FunctionName: `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-namespace-api`,
        },
      }),
    )[0] as any;
    expect(fn.Properties.Environment.Variables).not.toHaveProperty(
      "VKG_CLUSTER_ARN",
    );
  });
});
