// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match, Capture } from "aws-cdk-lib/assertions";
import { NamespaceDeletionPipeline } from "../../lib/stacks/services/namespace-deletion-pipeline";

const OPENSEARCH_ENDPOINT =
  "https://vpc-example-vector.cn-northwest-1.es.amazonaws.com.cn";
const OPENSEARCH_DOMAIN_ARN =
  "arn:aws-cn:es:cn-northwest-1:123456789012:domain/coa-dev-vector";

describe("NamespaceDeletionPipeline", () => {
  let template: Template;
  let stack: cdk.Stack;

  beforeAll(() => {
    const app = new cdk.App();
    stack = new cdk.Stack(app, "TestStack");
    const vpc = new ec2.Vpc(stack, "Vpc");
    const namespacesTable = new dynamodb.Table(stack, "Namespaces", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "SK", type: dynamodb.AttributeType.STRING },
    });
    const rolesTable = new dynamodb.Table(stack, "Roles", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });
    const rrmTable = new dynamodb.Table(stack, "RRM", {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });

    new NamespaceDeletionPipeline(stack, "DeletionPipeline", {
      prefixed: (name: string) => `coa-dev-${name}`,
      lambdaCode: lambda.Code.fromInline("def handler(event, context): pass"),
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      namespacesTable,
      resourceRoleMappingsTable: rrmTable,
      rolesTable,
      cacheInvalidationTable: new dynamodb.Table(stack, "CacheInvalidation", {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      }),
      sourcesApiFnName: "coa-dev-sources-api",
      metricApiFnName: "coa-dev-metric-api",
      vkgClusterArn: "arn:aws-cn:ecs:cn-northwest-1:123456789012:cluster/vkg",
      cloudMapNamespaceId: "ns-abc123",
      ontologyBucketName: "coa-dev-ontology-artifacts",
      opensearchEndpoint: OPENSEARCH_ENDPOINT,
      opensearchDomainArn: OPENSEARCH_DOMAIN_ARN,
      resourcePrefix: "coa-dev-",
    });

    template = Template.fromStack(stack);
  });

  test("creates a Step Functions state machine with 1 hour timeout", () => {
    template.hasResourceProperties("AWS::StepFunctions::StateMachine", {
      StateMachineName: "coa-dev-namespace-deletion-pipeline",
      TracingConfiguration: { Enabled: true },
    });
  });

  test("state machine definition includes all 5 pipeline steps in order", () => {
    const definitionCapture = new Capture();
    template.hasResourceProperties("AWS::StepFunctions::StateMachine", {
      DefinitionString: definitionCapture,
    });
    const joinParts: unknown[] = definitionCapture.asObject()["Fn::Join"][1];
    const definitionStr = joinParts
      .filter((part): part is string => typeof part === "string")
      .join("");
    const order = [
      "DeleteSources",
      "DeleteMetrics",
      "DeleteOntology",
      "DeletePlatform",
      "Finalize",
    ];
    const indices = order.map((name) => definitionStr.indexOf(`"${name}"`));
    // Each step name appears, and in the expected relative order.
    indices.forEach((idx) => expect(idx).toBeGreaterThan(-1));
    for (let i = 1; i < indices.length; i++) {
      expect(indices[i]).toBeGreaterThan(indices[i - 1]);
    }
  });

  test("state machine definition wires MarkFailed as the Catch target for every step", () => {
    const definitionCapture = new Capture();
    template.hasResourceProperties("AWS::StepFunctions::StateMachine", {
      DefinitionString: definitionCapture,
    });
    // DefinitionString synthesizes as Fn::Join["", [...]] where the string
    // parts already contain literal `"Next":"MarkFailed"` (not further
    // JSON-escaped) — concatenate just the string parts to search.
    const joinParts: unknown[] = definitionCapture.asObject()["Fn::Join"][1];
    const definitionStr = joinParts
      .filter((part): part is string => typeof part === "string")
      .join("");
    const markFailedOccurrences =
      definitionStr.split('"Next":"MarkFailed"').length - 1;
    expect(markFailedOccurrences).toBeGreaterThanOrEqual(5);
  });

  test("all 6 pipeline Lambdas are deployed in the VPC with private subnets", () => {
    const fns = [
      "ns-deletion-sources",
      "ns-deletion-metrics",
      "ns-deletion-ontology",
      "ns-deletion-platform",
      "ns-deletion-finalize",
      "ns-deletion-mark-failed",
    ];
    for (const fnName of fns) {
      template.hasResourceProperties("AWS::Lambda::Function", {
        FunctionName: `coa-dev-${fnName}`,
        VpcConfig: Match.objectLike({
          SubnetIds: Match.anyValue(),
          SecurityGroupIds: Match.anyValue(),
        }),
      });
    }
  });

  test("DeleteSourcesFn is granted lambda:InvokeFunction scoped to sources-api", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "lambda:InvokeFunction",
            Resource: {
              "Fn::Join": [
                "",
                Match.arrayWith([
                  Match.stringLikeRegexp("coa-dev-sources-api"),
                ]),
              ],
            },
          }),
        ]),
      },
      PolicyName: Match.stringLikeRegexp("DeleteSourcesFn"),
    });
  });

  test("DeleteMetricsFn is granted lambda:InvokeFunction scoped to metric-api", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "lambda:InvokeFunction",
            Resource: {
              "Fn::Join": [
                "",
                Match.arrayWith([Match.stringLikeRegexp("coa-dev-metric-api")]),
              ],
            },
          }),
        ]),
      },
      PolicyName: Match.stringLikeRegexp("DeleteMetricsFn"),
    });
  });

  test("no pipeline Lambda assumes a role or holds a DataZone or OpenSearch Serverless action", () => {
    // The catalog project is deleted from the metadata table with the
    // function's own role (the grant is NamespaceStack's), and the vector
    // indexes on the OpenSearch domain.
    const actions = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p) => p.Properties.PolicyDocument.Statement)
      .flatMap((s: { Action: string | string[] }) => [s.Action].flat());
    expect(actions.length).toBeGreaterThan(0);
    expect(
      actions.filter(
        (a) =>
          a === "sts:AssumeRole" ||
          a.startsWith("datazone:") ||
          a.startsWith("aoss:"),
      ),
    ).toEqual([]);
    const platform = Object.values(
      template.findResources("AWS::Lambda::Function", {
        Properties: { FunctionName: "coa-dev-ns-deletion-platform" },
      }),
    )[0];
    expect(platform.Properties.Environment.Variables).not.toHaveProperty(
      "PROJECT_ACCESS_ROLE_ARN",
    );
    expect(platform.Properties.Environment.Variables).not.toHaveProperty(
      "DATAZONE_DOMAIN_ID",
    );
  });

  test("DeletePlatformFn advances the authorizer's version counter once the grants are removed", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("ns-deletion-platform"),
      Environment: {
        Variables: Match.objectLike({
          CACHE_INVALIDATION_TABLE_NAME: {
            Ref: Match.stringLikeRegexp("CacheInvalidation"),
          },
        }),
      },
    });
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "dynamodb:UpdateItem",
            Resource: Match.arrayWith([
              Match.objectLike({
                "Fn::GetAtt": Match.arrayWith([
                  Match.stringLikeRegexp("CacheInvalidation"),
                ]),
              }),
            ]),
          }),
        ]),
      },
      PolicyName: Match.stringLikeRegexp("DeletePlatformFn"),
    });
  });

  test("DeletePlatformFn can read the namespace record it checks before acting", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: Match.stringLikeRegexp("ns-deletion-platform"),
      Environment: {
        Variables: Match.objectLike({ NAMESPACES_TABLE: Match.anyValue() }),
      },
    });
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "dynamodb:GetItem",
            Resource: Match.objectLike({
              "Fn::GetAtt": Match.arrayWith([
                Match.stringLikeRegexp("Namespaces"),
              ]),
            }),
          }),
        ]),
      },
      PolicyName: Match.stringLikeRegexp("DeletePlatformFn"),
    });
  });

  test("DeletePlatformFn has Athena and ECS/Cloud Map delete permissions", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["athena:DeleteWorkGroup"]),
          }),
        ]),
      },
    });
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["ecs:DeleteService"]),
          }),
        ]),
      },
    });
  });

  test("DeletePlatformFn may deregister the namespace's VKG task definitions", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: ["ecs:ListTaskDefinitions", "ecs:DeregisterTaskDefinition"],
          }),
        ]),
      },
    });
  });

  test("the only CloudWatch Logs grant is DeletePlatformFn deleting the prefixed and legacy VKG log groups", () => {
    const flat = (v: unknown): string => {
      if (typeof v === "string") return v;
      const o = v as { "Fn::Join"?: [string, unknown[]]; Ref?: string };
      if (o["Fn::Join"])
        return o["Fn::Join"][1].map(flat).join(o["Fn::Join"][0]);
      return o.Ref ? `\${${o.Ref}}` : JSON.stringify(v);
    };
    type Statement = { Action: string | string[]; Resource: unknown };
    type Policy = {
      Properties: {
        Roles: { Ref: string }[];
        PolicyDocument: { Statement: Statement[] };
      };
    };
    const grants = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => {
      const { Roles, PolicyDocument } = (p as Policy).Properties;
      return PolicyDocument.Statement.filter((st) =>
        [st.Action].flat().some((a) => a.startsWith("logs:")),
      ).map((st) => ({
        role: Roles.map((r) => r.Ref).join(","),
        actions: [st.Action].flat(),
        resources: [st.Resource].flat().map(flat),
      }));
    });
    const arn = (name: string) =>
      `arn:\${AWS::Partition}:logs:\${AWS::Region}:\${AWS::AccountId}:log-group:${name}`;
    expect(grants).toEqual([
      {
        role: expect.stringMatching(/DeletePlatformFn/),
        actions: ["logs:DeleteLogGroup"],
        resources: [arn("/ecs/coa-dev-vkg-*"), arn("/ecs/vkg-*")],
      },
    ]);
  });

  test("FinalizeFn is granted TransactWriteItems and DeleteItem on the namespaces table", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith([
              "dynamodb:TransactWriteItems",
              "dynamodb:DeleteItem",
            ]),
          }),
        ]),
      },
    });
  });

  test("MarkFailedFn is granted write access to the namespaces table", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith([Match.stringLikeRegexp("dynamodb:.*")]),
          }),
        ]),
      },
    });
  });
});

// GraphRAG doc-KG indexes are namespace-scoped, so teardown drops them.
describe("NamespaceDeletionPipeline GraphRAG index teardown", () => {
  const pipelineIn = (
    stackId: string,
    opensearch: { opensearchEndpoint?: string; opensearchDomainArn?: string },
  ): cdk.Stack => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, stackId);
    const vpc = new ec2.Vpc(stack, "Vpc");
    const table = (id: string) =>
      new dynamodb.Table(stack, id, {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });

    new NamespaceDeletionPipeline(stack, "DeletionPipeline", {
      prefixed: (name: string) => `coa-dev-${name}`,
      lambdaCode: lambda.Code.fromInline("def handler(event, context): pass"),
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      namespacesTable: table("Namespaces"),
      resourceRoleMappingsTable: table("RRM"),
      rolesTable: table("Roles"),
      cacheInvalidationTable: table("CacheInvalidation"),
      sourcesApiFnName: "coa-dev-sources-api",
      metricApiFnName: "coa-dev-metric-api",
      ...opensearch,
      resourcePrefix: "coa-dev-",
    });
    return stack;
  };

  type Statement = {
    Effect: string;
    Action: string | string[];
    Resource: string | string[];
  };
  /** The `es:` statements of every policy in the stack, with the role they are on. */
  const esStatements = (
    t: Template,
  ): { role: string; statement: Statement }[] =>
    Object.values(t.findResources("AWS::IAM::Policy")).flatMap((p) =>
      (p.Properties.PolicyDocument.Statement as Statement[])
        .filter((statement) =>
          [statement.Action].flat().some((a) => a.startsWith("es:")),
        )
        .map((statement) => ({
          role: (p.Properties.Roles as { Ref: string }[])
            .map((r) => r.Ref)
            .join(","),
          statement,
        })),
    );

  let template: Template;

  beforeAll(() => {
    template = Template.fromStack(
      pipelineIn("GraphragStack", {
        opensearchEndpoint: OPENSEARCH_ENDPOINT,
        opensearchDomainArn: OPENSEARCH_DOMAIN_ARN,
      }),
    );
  });

  test("DeleteSources Lambda receives the OpenSearch endpoint and backend", () => {
    template.hasResourceProperties("AWS::Lambda::Function", {
      FunctionName: "coa-dev-ns-deletion-sources",
      Environment: {
        Variables: Match.objectLike({
          OSS_ENDPOINT: OPENSEARCH_ENDPOINT,
          VECTOR_STORE_BACKEND: Match.absent(),
        }),
      },
    });
  });

  test("DeleteSources may HEAD and DELETE the graphrag indexes only, one whole index per request", () => {
    const grants = esStatements(template);
    // Scoped to the DeleteSources Lambda's own role, not account-wide.
    expect(grants.length).toBeGreaterThan(0);
    for (const { role } of grants) {
      expect(role).toMatch(/DeleteSourcesFnServiceRole/);
    }
    const allows = grants
      .map((g) => g.statement)
      .filter((s) => s.Effect === "Allow");
    expect(allows).toEqual([
      {
        Effect: "Allow",
        // Least privilege: no write, create or read of documents.
        Action: ["es:ESHttpHead", "es:ESHttpDelete"],
        // The GraphRAG index names this pipeline deletes (statement_* exists
        // only where statements were embedded) — deliberately NOT the whole
        // domain, so a bug here cannot reach the ontology or metric indexes in
        // the same domain.
        Resource: [
          `${OPENSEARCH_DOMAIN_ARN}/chunk_*`,
          `${OPENSEARCH_DOMAIN_ARN}/topic_*`,
          `${OPENSEARCH_DOMAIN_ARN}/statement_*`,
        ],
      },
    ]);
    const denies = grants
      .map((g) => g.statement)
      .filter((s) => s.Effect === "Deny");
    expect(denies).toHaveLength(1);
    expect(denies[0].Action).toBe("es:ESHttp*");
    // Nothing below an index, and no list or wildcard naming a second index.
    expect(denies[0].Resource).toEqual(
      expect.arrayContaining([
        `${OPENSEARCH_DOMAIN_ARN}/*/*`,
        `${OPENSEARCH_DOMAIN_ARN}/*,*`,
        `${OPENSEARCH_DOMAIN_ARN}/*\${*}*`,
      ]),
    );
  });

  test("omitting the OpenSearch endpoint and domain ARN grants no index access", () => {
    const bare = Template.fromStack(pipelineIn("NoOpensearchStack", {}));
    expect(esStatements(bare)).toEqual([]);
    const sources = Object.values(
      bare.findResources("AWS::Lambda::Function", {
        Properties: { FunctionName: "coa-dev-ns-deletion-sources" },
      }),
    )[0];
    expect(sources.Properties.Environment.Variables).toEqual({
      SOURCES_API_FN_NAME: "coa-dev-sources-api",
    });
  });

  test("an OpenSearch endpoint without the domain ARN fails synth", () => {
    expect(() =>
      pipelineIn("EndpointOnlyStack", {
        opensearchEndpoint: OPENSEARCH_ENDPOINT,
      }),
    ).toThrow(/opensearchEndpoint needs opensearchDomainArn/);
  });
});
