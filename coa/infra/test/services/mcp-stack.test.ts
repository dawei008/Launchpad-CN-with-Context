// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import { McpStack } from "../../lib/stacks/services/mcp-stack";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";
import {
  FORWARDED_USER_TOKEN_HEADER,
  assertRuntimeInboundAuthConsistent,
} from "../../lib/constructs/cn/entry";

jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "cn-northwest-1" };

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  context_manager_image_uri:
    "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/coa-dev:latest",
  "aws:cdk:bundling-stacks": [],
};

// The server verifies the forwarded user token itself, against the identity
// provider's JWKS-only listener inside the VPC.
const VERIFIER_TRUST = {
  jwksUri:
    "http://idp.coa-dev-services.local:8081/idp/realms/coa/protocol/openid-connect/certs",
  internalJwksDomain: "coa-dev-services.local",
};

/** Read `key` from a synthesized template node, or undefined, without casts. */
function field(node: unknown, key: string): unknown {
  return typeof node === "object" && node !== null
    ? Object.entries(node).find(([k]) => k === key)?.[1]
    : undefined;
}

describe("McpStack", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });

    const depStack = new cdk.Stack(app, "DepStack", { env: TEST_ENV });
    const vpc = new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 });
    const mkTable = (id: string) =>
      new dynamodb.Table(depStack, id, {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });

    const stack = new McpStack(app, "TestMcp", {
      env: TEST_ENV,
      vpc,
      rolesTable: mkTable("Roles"),
      resourceRoleMappingsTable: mkTable("RRM"),
      ...VERIFIER_TRUST,
    });

    template = Template.fromStack(stack);
  });

  it("creates an AgentCore Runtime with MCP protocol", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        ProtocolConfiguration: "MCP",
      }),
    );
  });

  it("sets the runtime name with correct pattern", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        AgentRuntimeName: "coa_dev_mcp_server",
      }),
    );
  });

  it("configures the IAM authorizer: no JWT authorizer, and the runtime is told", () => {
    const runtimes = Object.values(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    );
    expect(runtimes).toHaveLength(1);
    // IAM is the service's default: the template names no authorizer.
    expect(field(runtimes[0], "Properties")).not.toHaveProperty(
      "AuthorizerConfiguration",
    );
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          AGENTCORE_INBOUND_AUTH: "iam",
        }),
      }),
    );
    // Authorizer, allow-list and verifier variables agree.
    expect(
      assertRuntimeInboundAuthConsistent(template, { partition: "aws-cn" }),
    ).toBe(1);
  });

  it("passes only the forwarded user-token header in allowlisted headers", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        RequestHeaderConfiguration: {
          RequestHeaderAllowlist: [FORWARDED_USER_TOKEN_HEADER],
        },
      }),
    );
  });

  it("sets required environment variables (thin proxy)", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          ROLES_TABLE_NAME: Match.anyValue(),
          RRM_TABLE_NAME: Match.anyValue(),
          CM_RUNTIME_ARN: Match.anyValue(),
          SCL_MCP_MODE: "true",
        }),
      }),
    );
  });

  it("pins MCP auth on in the deployed runtime", () => {
    // SCL_AUTH_ENABLED=false is a local-dev switch; the server refuses it under
    // SCL_MCP_MODE, and the template states the default.
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          SCL_MCP_MODE: "true",
          SCL_AUTH_ENABLED: "true",
        }),
      }),
    );
  });

  it("sets JWT issuer/client env vars for independent signature verification", () => {
    // claims.py verifies the forwarded token's signature itself: AgentCore
    // authenticates the caller by IAM and verifies no user token.
    // Issuer and audience are SSM dynamic references (resolved from the auth
    // stack's /issuer and /mcp-client-id parameters at deploy time), not
    // literals; the keys come from the JWKS-only listener inside the VPC.
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          JWT_ISSUER_URL: Match.anyValue(),
          JWT_CLIENT_ID: Match.anyValue(),
          JWT_JWKS_URI: VERIFIER_TRUST.jwksUri,
          COA_OIDC_INTERNAL_JWKS_DOMAINS: VERIFIER_TRUST.internalJwksDomain,
        }),
      }),
    );
  });

  it("the server's JWT check accepts exactly the MCP client's audience", () => {
    // One audience only: a web-client token must not pass the server's check.
    const runtimes = Object.values(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    );
    expect(runtimes).toHaveLength(1);
    const properties = field(runtimes[0], "Properties");
    const jwtClientId = field(
      field(properties, "EnvironmentVariables"),
      "JWT_CLIENT_ID",
    );

    // A single reference (not a joined list), to the MCP client's id, not
    // the web client's.
    const ref = field(jwtClientId, "Ref");
    expect(typeof ref).toBe("string");
    const parameter = field(
      field(template.toJSON(), "Parameters"),
      String(ref),
    );
    expect(field(parameter, "Default")).toBe(
      `/${DEFAULT_RESOURCE_PREFIX}/mcp-client-id`,
    );
  });

  it("resolves GROUP_CLAIM_NAME from SSM (not a hardcoded Cognito default)", () => {
    // External IdPs configure their own claim name (e.g. plain "groups"), so
    // this must be an SSM dynamic reference to /authentication-group-token-name
    // (written by idp-authentication-stack.ts on every path), not a literal.
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.objectLike({
          GROUP_CLAIM_NAME: Match.anyValue(),
        }),
      }),
    );
  });

  it("does NOT set data-plane env vars (delegated to CM)", () => {
    template.hasResourceProperties(
      "AWS::BedrockAgentCore::Runtime",
      Match.objectLike({
        EnvironmentVariables: Match.not(
          Match.objectLike({
            NEPTUNE_ENDPOINT: Match.anyValue(),
          }),
        ),
      }),
    );
  });

  it("creates a minimal security group (HTTPS only)", () => {
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      GroupDescription: "AgentCore Runtime - MCP Server (thin proxy)",
      SecurityGroupEgress: Match.arrayWith([
        Match.objectLike({
          IpProtocol: "tcp",
          FromPort: 443,
          ToPort: 443,
        }),
      ]),
    });
  });

  it("does NOT open Neptune port (delegated to CM)", () => {
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      SecurityGroupEgress: Match.not(
        Match.arrayWith([
          Match.objectLike({
            FromPort: 8182,
          }),
        ]),
      ),
    });
  });

  it("does NOT open DB ports (no direct DB access)", () => {
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      SecurityGroupEgress: Match.not(
        Match.arrayWith([
          Match.objectLike({
            FromPort: 5432,
          }),
        ]),
      ),
    });
  });

  it("does NOT grant Neptune access (delegated to CM)", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const allStatements = Object.values(policies).flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
    const neptuneActions = allStatements
      .flatMap((s: any) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a: string) => a?.startsWith("neptune-db:"));
    expect(neptuneActions).toEqual([]);
  });

  it("grants InvokeAgentRuntime for CM delegation", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: Match.arrayWith(["bedrock-agentcore:InvokeAgentRuntime"]),
          }),
        ]),
      },
    });
    // On the Context Manager's runtime only: with IAM inbound this grant is
    // the access control of a runtime, so it names no other.
    const invoke = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap((p: any) => p.Properties.PolicyDocument.Statement)
      .filter((s: any) =>
        (Array.isArray(s.Action) ? s.Action : [s.Action]).includes(
          "bedrock-agentcore:InvokeAgentRuntime",
        ),
      );
    expect(invoke).toHaveLength(1);
    const cmRuntimeArn = field(
      field(
        field(
          Object.values(
            template.findResources("AWS::BedrockAgentCore::Runtime"),
          )[0],
          "Properties",
        ),
        "EnvironmentVariables",
      ),
      "CM_RUNTIME_ARN",
    );
    expect(invoke[0].Resource).toEqual([
      cmRuntimeArn,
      { "Fn::Join": ["", [cmRuntimeArn, "/*"]] },
    ]);
  });

  it("grants DynamoDB read for roles/RRM only", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: Match.arrayWith([
              "dynamodb:GetItem",
              "dynamodb:Query",
              "dynamodb:BatchGetItem",
            ]),
          }),
        ]),
      },
    });
  });

  it("does NOT grant Bedrock invoke (delegated to CM)", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const allStatements = Object.values(policies).flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
    const bedrockActions = allStatements
      .flatMap((s: any) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a: string) => a?.startsWith("bedrock:"));
    expect(bedrockActions).toEqual([]);
  });

  it("does NOT grant Secrets Manager access (delegated to CM)", () => {
    const policies = template.findResources("AWS::IAM::Policy");
    const allStatements = Object.values(policies).flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
    const smActions = allStatements
      .flatMap((s: any) => (Array.isArray(s.Action) ? s.Action : [s.Action]))
      .filter((a: string) => a?.startsWith("secretsmanager:"));
    expect(smActions).toEqual([]);
  });
  it("publishes MCP runtime ARN to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/mcp/runtime-arn",
    });
  });

  it("publishes MCP runtime role ARN to SSM", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/mcp/runtime-role-arn",
    });
  });

  // Deliberately NOT narrowed: the role reads across the whole `${ssmPrefix}` tree
  // (`/issuer`, `/mcp-client-id`, the Context Manager runtime ARN), so scoping
  // it to a subtree presents as a runtime AccessDenied that reads as a config error.
  it("keeps its broad ssm:GetParameter on the whole prefix tree", () => {
    const reads = Object.values(template.findResources("AWS::IAM::Policy"))
      .flatMap(
        (p: any) =>
          p.Properties.PolicyDocument.Statement as Record<string, unknown>[],
      )
      .filter((st) => {
        const actions = Array.isArray(st.Action) ? st.Action : [st.Action];
        return st.Effect === "Allow" && actions.includes("ssm:GetParameter");
      });
    expect(
      reads.some((st) => {
        const resources = Array.isArray(st.Resource)
          ? st.Resource
          : [st.Resource];
        return resources.includes(
          "arn:aws-cn:ssm:cn-northwest-1:123456789012:parameter/coa/*",
        );
      }),
    ).toBe(true);
  });

  it("targets the discovery Lambdas by fixed name, without deploy-time SSM reads", () => {
    // Reading these ARNs from SSM at deploy time made McpStack (and, through the
    // shared image asset, ServeStack) wait for the metric-service and ontology
    // stacks.
    const runtime = JSON.stringify(
      template.findResources("AWS::BedrockAgentCore::Runtime"),
    );
    for (const fn of ["metric-api", "ontology-api-proxy"]) {
      expect(runtime).toContain(
        `:lambda:cn-northwest-1:123456789012:function:${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}-${fn}`,
      );
    }
    // The partition comes from the stack, not from a literal.
    expect(runtime).toContain("AWS::Partition");
    const params = JSON.stringify(template.toJSON().Parameters ?? {});
    expect(params).not.toContain("/metric/api-fn-arn");
    expect(params).not.toContain("/ontology-engine/api-fn-arn");
  });
});

describe("McpStack - teardown", () => {
  // AgentCore's ENIs keep McpSG in use for hours after the runtime is deleted.
  // Retained, the stack deletes at once instead of failing on the group and
  // keeping every stack it imports from alive; destroy.sh deletes the group.
  it("retains the runtime security group and tags it for destroy.sh", () => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const depStack = new cdk.Stack(app, "DepStack", { env: TEST_ENV });
    const vpc = new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 });
    const mkTable = (id: string) =>
      new dynamodb.Table(depStack, id, {
        partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
      });
    const template = Template.fromStack(
      new McpStack(app, "TestMcpTeardown", {
        env: TEST_ENV,
        vpc,
        rolesTable: mkTable("Roles"),
        resourceRoleMappingsTable: mkTable("RRM"),
        ...VERIFIER_TRUST,
      }),
    );

    template.hasResource("AWS::EC2::SecurityGroup", {
      DeletionPolicy: "Retain",
      UpdateReplacePolicy: "Retain",
      Properties: Match.objectLike({
        GroupDescription: "AgentCore Runtime - MCP Server (thin proxy)",
        Tags: Match.arrayWith([
          {
            Key: `${DEFAULT_RESOURCE_PREFIX}:teardown`,
            Value: "delete-after-eni-release",
          },
        ]),
      }),
    });
  });
});
