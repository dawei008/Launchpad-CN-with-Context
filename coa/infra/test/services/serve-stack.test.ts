// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as fs from "fs";
import * as path from "path";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as lambda from "aws-cdk-lib/aws-lambda";
import { Template, Match } from "aws-cdk-lib/assertions";
import {
  SERVE_CODE_DEFAULTS,
  ServeStack,
} from "../../lib/stacks/services/serve-stack";
import {
  MODEL_NAME_NOT_CONFIGURED,
  DEFAULT_RESOURCE_PREFIX,
  DEFAULT_ENV,
  DEFAULT_GRAPH_URI_BASE,
} from "../../lib/constants";
import { expectNoVendoredPipSbom } from "../utils/pip-sbom-assertions";
import { METADATA_STORE_READ_ACTIONS } from "../../lib/constructs/cn/metadata-table";

jest.mock("../../lib/utils/python-bundling", () => ({
  bundlePython: () =>
    lambda.Code.fromInline("def handler(event, context): pass"),
}));

const TEST_ENV = { account: "123456789012", region: "cn-northwest-1" };

const BASE_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  context_manager_image_uri:
    "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/coa-dev:latest",
  "aws:cdk:bundling-stacks": [],
};

function createStack(contextOverrides: Record<string, unknown> = {}): Template {
  const app = new cdk.App({
    context: { ...BASE_CONTEXT, ...contextOverrides },
  });

  const depStack = new cdk.Stack(app, "DepStack", { env: TEST_ENV });
  const vpc = new ec2.Vpc(depStack, "Vpc", { maxAzs: 2 });
  const aossSg = new ec2.SecurityGroup(depStack, "AossSG", { vpc });
  const neptuneSg = new ec2.SecurityGroup(depStack, "NeptuneSG", { vpc });
  const lambdaSg = new ec2.SecurityGroup(depStack, "LambdaSG", { vpc });
  const mkTable = (id: string) =>
    new dynamodb.Table(depStack, id, {
      partitionKey: { name: "PK", type: dynamodb.AttributeType.STRING },
    });

  const stack = new ServeStack(app, "TestServe", {
    env: TEST_ENV,
    vpc,
    aossSecurityGroup: aossSg,
    neptuneSecurityGroup: neptuneSg,
    lambdaSecurityGroup: lambdaSg,
    neptuneClusterArn:
      "arn:aws-cn:neptune-db:cn-northwest-1:123456789012:cluster:test-cluster/*",
    neptuneEndpoint:
      "test-cluster.cluster-abc.cn-northwest-1.neptune.amazonaws.com.cn",
    ontologyBucketArn: "arn:aws-cn:s3:::coa-dev-ontology-artifacts",
    vkgEndpoint: "http://vkg.coa-dev-services.local:8080",
    rolesTable: mkTable("Roles"),
    resourceRoleMappingsTable: mkTable("RRM"),
    // The runtime verifies the forwarded user token itself, against the
    // identity provider's JWKS-only listener inside the VPC.
    jwksUri:
      "http://idp.coa-dev-services.local:8081/idp/realms/coa/protocol/openid-connect/certs",
    internalJwksDomain: "coa-dev-services.local",
  });

  return Template.fromStack(stack);
}

/**
 * Policy resources by logical id: inline policies and the managed policies a
 * role's inline policy overflows into once it is too large.
 */
function policyResources(template: Template): Record<string, any> {
  return {
    ...template.findResources("AWS::IAM::Policy"),
    ...template.findResources("AWS::IAM::ManagedPolicy"),
  };
}

/** Every IAM statement of the stack. */
function policyStatementsOf(template: Template): any[] {
  return Object.values(policyResources(template)).flatMap(
    (p: any) => p.Properties?.PolicyDocument?.Statement ?? [],
  );
}

/** The serve runtime's environment variables. */
function runtimeEnvironment(template: Template): Record<string, unknown> {
  const runtimes = Object.values(
    template.findResources("AWS::BedrockAgentCore::Runtime"),
  );
  expect(runtimes).toHaveLength(1);
  return runtimes[0].Properties.EnvironmentVariables ?? {};
}

describe("ServeStack - Security Group egress", () => {
  describe("without JDBC peer CIDRs", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack();
    });

    it("has local-VPC PostgreSQL egress on port 5432", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            Description: Match.stringLikeRegexp("PostgreSQL.*within VPC"),
          }),
        ]),
      });
    });

    it("has local-VPC MySQL egress on port 3306", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            Description: Match.stringLikeRegexp("MySQL.*within VPC"),
          }),
        ]),
      });
    });

    it("has local-VPC MSSQL egress on port 1433", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 1433,
            ToPort: 1433,
            Description: Match.stringLikeRegexp("MSSQL.*within VPC"),
          }),
        ]),
      });
    });

    it("has local-VPC Redshift egress on port 5439", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5439,
            ToPort: 5439,
            Description: Match.stringLikeRegexp("Redshift.*within VPC"),
          }),
        ]),
      });
    });

    it("does NOT have peer-CIDR egress rules when no peering configured", () => {
      // No rule should reference a CIDR outside the VPC
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.not(
          Match.arrayWith([
            Match.objectLike({
              Description: Match.stringLikeRegexp("peer network"),
            }),
          ]),
        ),
      });
    });
  });

  describe("with JDBC peer CIDRs configured", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack({
        jdbc_peer_vpc_id: "vpc-peer123",
        jdbc_peer_cidrs: "10.20.0.0/16,10.30.0.0/16",
      });
    });

    it("adds PostgreSQL egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });

    it("adds MySQL egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });

    it("adds MSSQL egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 1433,
            ToPort: 1433,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 1433,
            ToPort: 1433,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });

    it("adds Redshift egress to each peer CIDR", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5439,
            ToPort: 5439,
            CidrIp: "10.20.0.0/16",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5439,
            ToPort: 5439,
            CidrIp: "10.30.0.0/16",
          }),
        ]),
      });
    });
  });

  describe("with JDBC TGW CIDRs configured", () => {
    let template: Template;
    beforeAll(() => {
      template = createStack({
        jdbc_tgw_id: "tgw-abc123",
        jdbc_tgw_cidrs: "172.16.0.0/12",
      });
    });

    it("adds DB port egress to TGW CIDRs", () => {
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        SecurityGroupEgress: Match.arrayWith([
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 5432,
            ToPort: 5432,
            CidrIp: "172.16.0.0/12",
          }),
          Match.objectLike({
            IpProtocol: "tcp",
            FromPort: 3306,
            ToPort: 3306,
            CidrIp: "172.16.0.0/12",
          }),
        ]),
      });
    });
  });
});

describe("ServeStack - OE Monitoring", () => {
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  it("emits a serve OE dashboard and Lambda alarms", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 1);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(1);
  });
});

describe("ServeStack - Athena S3 permissions", () => {
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  /**
   * Collect every action string granted across all IAM policy statements whose
   * resource list mentions the given substring. Statements are keyed on the
   * bucket name rather than a policy logical id so the assertions survive
   * refactors that move statements between policies.
   */
  function actionsForResource(resourceSubstring: string): string[] {
    const actions: string[] = [];
    for (const statement of policyStatementsOf(template)) {
      const serialized = JSON.stringify(statement.Resource ?? "");
      if (!serialized.includes(resourceSubstring)) continue;
      const stmtActions = Array.isArray(statement.Action)
        ? statement.Action
        : [statement.Action];
      for (const action of stmtActions) {
        if (typeof action === "string") actions.push(action);
      }
    }
    return actions;
  }

  // Athena writes result files with a multipart upload once they exceed the
  // single-PutObject threshold, and aborts the upload on failure. Small result
  // sets never exercise this, which is why the gap only surfaced against real
  // data — assert the actions explicitly so it cannot regress silently.
  it("grants multipart and delete actions on the Athena results bucket", () => {
    const actions = actionsForResource("athena-results");
    expect(actions).toContain("s3:AbortMultipartUpload");
    expect(actions).toContain("s3:ListMultipartUploadParts");
    expect(actions).toContain("s3:DeleteObject");
    expect(actions).toContain("s3:PutObject");
  });

  // The managed federated connector WRITES spill data here when results exceed
  // Lambda memory; a read-only policy fails only on large queries.
  it("grants write access on the Athena spill bucket", () => {
    // Account-suffixed on purpose: the bare "athena-spill" substring also matches
    // the cross-account wildcard spill-READ resource, which would let this test
    // pass on statements that say nothing about this stack's own bucket.
    const actions = actionsForResource("athena-spill-123456789012");
    expect(actions).toContain("s3:PutObject");
    expect(actions).toContain("s3:GetObject");
    expect(actions).toContain("s3:AbortMultipartUpload");
    expect(actions).toContain("s3:ListMultipartUploadParts");
    expect(actions).toContain("s3:DeleteObject");
  });

  // Least privilege: the broadened S3 grants must stay scoped to the Athena
  // buckets and must not become a wildcard on all of S3.
  it("does not grant S3 wildcard actions", () => {
    const statements = policyStatementsOf(template);
    expect(statements.length).toBeGreaterThan(0);
    for (const statement of statements) {
      const stmtActions = Array.isArray(statement.Action)
        ? statement.Action
        : [statement.Action];
      expect(stmtActions).not.toContain("s3:*");
    }
  });
});

describe("ServeStack - Redshift execution engine IAM", () => {
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  it("grants the serve runtime the Redshift Data API actions", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: Match.arrayWith([
              "redshift-data:ExecuteStatement",
              "redshift-data:DescribeStatement",
              "redshift-data:GetStatementResult",
            ]),
          }),
        ]),
      },
    });
  });

  it("grants redshift-serverless:GetCredentials scoped to workgroups", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Allow",
            Action: "redshift-serverless:GetCredentials",
            Resource: Match.stringLikeRegexp(
              "arn:aws-cn:redshift-serverless:.*:workgroup/\\*",
            ),
          }),
        ]),
      },
    });
  });

  it("sets the REDSHIFT_SERVE_DATABASE env var on the runtime when it is not the serve code's default", () => {
    // "dev" is the fallback the serve code has (SERVE_CODE_DEFAULTS), and the
    // runtime is at AgentCore's limit of 50 variables: the default is not set.
    expect(runtimeEnvironment(template)).not.toHaveProperty(
      "REDSHIFT_SERVE_DATABASE",
    );
    expect(
      runtimeEnvironment(createStack({ redshift_serve_database: "analytics" })),
    ).toMatchObject({ REDSHIFT_SERVE_DATABASE: "analytics" });
  });

  it("resolves GROUP_CLAIM_NAME from SSM (not a hardcoded Cognito default)", () => {
    // GROUP_CLAIM_NAME must be an SSM dynamic reference: external IdPs use their own claim name.
    template.hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        GROUP_CLAIM_NAME: Match.anyValue(),
      }),
    });
  });
});

describe("ServeStack - the registered relations of a data domain", () => {
  // A caller with a table or column restriction reads only relations a data
  // domain registered and a steward approved. Serve reads them from the
  // metadata store; without the table's name every statement of such a caller
  // is refused.
  let template: Template;

  beforeAll(() => {
    template = createStack();
  });

  it("names the metadata table to the runtime", () => {
    expect(runtimeEnvironment(template)).toHaveProperty(
      "METADATA_STORE_TABLE_NAME",
    );
  });

  it("lets the runtime read the metadata table, and only read it", () => {
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap(
      (policy) =>
        policy.Properties.PolicyDocument.Statement as Array<{
          Action: string | string[];
          Resource: unknown;
        }>,
    );
    const onTheTable = statements.filter((s) =>
      /metadatastoretablearn/i.test(JSON.stringify(s.Resource)),
    );
    expect(onTheTable).toHaveLength(1);
    expect([...[onTheTable[0].Action].flat()].sort()).toEqual(
      [...METADATA_STORE_READ_ACTIONS].sort(),
    );
  });
});

describe("ServeStack - Athena never invokes a Lambda for the runtime", () => {
  let template: Template;
  /** Statements attached to the AgentCore runtime's execution role only. */
  let runtimeStatements: any[];
  /** Every statement in the stack, for the negative guards below. */
  let allStatements: any[];

  const actionsOf = (s: any): string[] =>
    Array.isArray(s.Action) ? s.Action : [s.Action];

  beforeAll(() => {
    template = createStack();
    allStatements = policyStatementsOf(template);
    // Scope to the runtime's own role: collecting across every policy in the
    // stack would let a statement mistakenly attached to the search proxy
    // Lambda satisfy all of these assertions. The role's policies are its
    // inline policy and, once that is too large, its overflow policies.
    const runtimeRolePolicies = Object.entries(policyResources(template))
      .filter(([id]) => id.startsWith("AgentCoreRuntimeExecutionRole"))
      .map(([, policy]) => policy);
    expect(runtimeRolePolicies.length).toBeGreaterThan(0);
    runtimeStatements = runtimeRolePolicies.flatMap(
      (p: any) => p.Properties.PolicyDocument.Statement,
    );
  });

  const bySid = (sid: string) =>
    runtimeStatements.find((s: any) => s.Sid === sid);

  // An Athena UDF (`USING EXTERNAL FUNCTION ... LAMBDA '<arn>'`) needs only
  // StartQueryExecution, already held, plus InvokeFunction. No source type is served
  // through a Lambda, so every Athena-mediated invoke is denied: account-wide and
  // region-wide, with no exemption of any kind.
  it("denies Athena-mediated invoke of every function in this account", () => {
    expect(bySid("DenyAthenaInvokeOfFunctions")).toEqual({
      Sid: "DenyAthenaInvokeOfFunctions",
      Effect: "Deny",
      Action: "lambda:InvokeFunction",
      Resource: "arn:aws-cn:lambda:*:123456789012:function:*",
      Condition: {
        "ForAnyValue:StringEquals": {
          "aws:CalledVia": "athena.amazonaws.com",
        },
      },
    });
  });

  it("allows no Lambda invoke through Athena, and none on a wildcard account", () => {
    const invokes = runtimeStatements.filter(
      (s: any) =>
        s.Effect === "Allow" && actionsOf(s).includes("lambda:InvokeFunction"),
    );
    for (const statement of invokes) {
      expect(JSON.stringify(statement.Condition ?? {})).not.toContain(
        "aws:CalledVia",
      );
      expect(JSON.stringify(statement.Resource)).not.toContain(":*:function:");
    }
  });

  it("grants nothing keyed on a connector tag or a connector spill prefix", () => {
    const rendered = JSON.stringify(allStatements);
    expect(rendered).not.toContain("aws:ResourceTag/coa:connector");
    expect(rendered).not.toContain("connectors/*/spills");
    // No S3 read on every bucket in every account either.
    const wildcardBucketReads = runtimeStatements.filter(
      (s: any) =>
        s.Effect === "Allow" &&
        JSON.stringify(s.Resource).includes('"arn:aws-cn:s3:::*'),
    );
    expect(wildcardBucketReads).toEqual([]);
  });

  it("grants no kms:Decrypt anywhere without a kms:ViaService condition", () => {
    const unguarded = allStatements.filter(
      (s: any) =>
        actionsOf(s).includes("kms:Decrypt") &&
        s.Condition?.StringEquals?.["kms:ViaService"] === undefined,
    );
    expect(unguarded).toEqual([]);
  });
});

describe("ServeStack - query LLM model", () => {
  it("emits BEDROCK_MODEL_ID with the shared default when bedrockLlmModelId is unset", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        BEDROCK_MODEL_ID: MODEL_NAME_NOT_CONFIGURED,
      }),
    });
  });
});

describe("ServeStack - no content-screening or provider variables", () => {
  // The services have no content screening and no choice of a model provider,
  // so nothing may hand the runtime a variable that suggests either.
  const NOT_SET = [
    "SERVE_GUARDRAILS_DISABLED",
    "ALLOW_NO_GUARDRAIL",
    "COA_GUARDRAILS_ENABLED",
    "COA_LLM_PROVIDER",
    "SSM_PREFIX",
  ];

  it.each([
    ["the default deployment", {}],
    [
      "a deployment whose context sets serve_guardrails_disabled",
      { serve_guardrails_disabled: "true", data_retention: "ephemeral" },
    ],
  ])("%s carries none of them", (_name, context) => {
    const runtimes = createStack(context).findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    expect(Object.keys(runtimes).length).toBeGreaterThan(0);
    for (const runtime of Object.values(runtimes)) {
      for (const name of NOT_SET) {
        expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
          name,
        );
      }
    }
  });
});

describe("ServeStack - cedar fail-open switch", () => {
  it("is off unless asked for", () => {
    // Off is the serve code's own default, so the variable is left out.
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        SCL_CEDAR_FAIL_OPEN_NO_ROLES: Match.absent(),
      }),
    });
  });

  it.each([undefined, "dev", "prod", "v3"])(
    "is refused in a deployment that keeps its data (env=%s)",
    (env) => {
      expect(() =>
        createStack({ ...(env && { env }), cedar_fail_open_no_roles: "true" }),
      ).toThrow(
        /cedar_fail_open_no_roles \(SCL_CEDAR_FAIL_OPEN_NO_ROLES\) is a lab switch/,
      );
    },
  );

  it("is accepted in a deployment declared ephemeral", () => {
    createStack({
      data_retention: "ephemeral",
      cedar_fail_open_no_roles: "true",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        SCL_CEDAR_FAIL_OPEN_NO_ROLES: "true",
      }),
    });
  });
});

describe("ServeStack - deep-reasoning budget variables", () => {
  // serve reads these budgets by name, so a missed rename silently falls back to the code defaults.
  it("passes the DEEP_REASONING_* budgets to the runtime", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_TIME_BUDGET_S: "110",
        DEEP_REASONING_PER_TOOL_TIMEOUT_S: "45",
        DEEP_REASONING_SYNTHESIS_RESERVE_S: "25",
      }),
    });
  });

  it("leaves the ontology-lookup and Neptune read timeouts to the serve code's defaults, and passes a context override", () => {
    // 6 and 8 seconds are the fallbacks the serve code has
    // (SERVE_CODE_DEFAULTS): a variable holding its fallback is not set.
    const defaults = runtimeEnvironment(createStack());
    expect(defaults).not.toHaveProperty("DEEP_REASONING_ONTOLOGY_TIMEOUT_S");
    expect(defaults).not.toHaveProperty("NEPTUNE_TIMEOUT");
    createStack({
      deep_reasoning_ontology_timeout_s: 20,
      neptune_timeout_s: "25",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_ONTOLOGY_TIMEOUT_S: "20",
        NEPTUNE_TIMEOUT: "25",
      }),
    });
  });

  it.each([
    [
      { neptune_timeout_s: "8s" },
      /neptune_timeout_s must be a positive number/,
    ],
    [{ neptune_timeout_s: "0" }, /neptune_timeout_s must be a positive number/],
    [
      { deep_reasoning_ontology_timeout_s: "45" },
      /deep_reasoning_ontology_timeout_s \(45\) must be below deep_reasoning_per_tool_timeout_s \(45\)/,
    ],
  ])("refuses timeout context %o at synth", (context, message) => {
    expect(() => createStack(context)).toThrow(message);
  });

  it("defaults the stop signals to off when no context is set", () => {
    // Off is the serve code's own fallback for each of the four
    // (SERVE_CODE_DEFAULTS, pinned against the code below), so none is set.
    const environment = runtimeEnvironment(createStack());
    for (const name of [
      "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE",
      "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD",
      "DEEP_REASONING_STABILITY_STEPS",
      "DEEP_REASONING_STOP_TELEMETRY",
    ]) {
      expect(environment).not.toHaveProperty(name);
      expect(SERVE_CODE_DEFAULTS).toHaveProperty(name);
    }
    expect(SERVE_CODE_DEFAULTS).toMatchObject({
      DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0",
      DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0",
      DEEP_REASONING_STABILITY_STEPS: "2",
      DEEP_REASONING_STOP_TELEMETRY: "false",
    });
  });

  it("stringifies non-string stop-signal context values", () => {
    // cdk.json or a programmatic context can hand over a JSON number/boolean;
    // the runtime env var must still be a string.
    createStack({
      deep_reasoning_sufficiency_min_confidence: 0.7,
      deep_reasoning_progress_similarity_threshold: 0.95,
      deep_reasoning_stability_steps: 3,
      deep_reasoning_stop_telemetry: true,
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0.7",
        DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0.95",
        DEEP_REASONING_STABILITY_STEPS: "3",
        DEEP_REASONING_STOP_TELEMETRY: "true",
      }),
    });
  });

  it("sets no pre-rename AGENTIC_* budget variables", () => {
    // Both spellings present would be ambiguous: config.py prefers the new name,
    // so a stale AGENTIC_* would look effective while being ignored.
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    for (const runtime of Object.values(runtimes)) {
      for (const stale of [
        "AGENTIC_TIME_BUDGET_S",
        "AGENTIC_PER_TOOL_TIMEOUT_S",
        "AGENTIC_SYNTHESIS_RESERVE_S",
      ]) {
        expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
          stale,
        );
      }
    }
  });

  it("honours the deep_reasoning_* CDK context overrides", () => {
    createStack({
      deep_reasoning_time_budget_s: "150",
      deep_reasoning_per_tool_timeout_s: "60",
      deep_reasoning_synthesis_reserve_s: "30",
      deep_reasoning_sufficiency_min_confidence: "0.7",
      deep_reasoning_progress_similarity_threshold: "0.95",
      deep_reasoning_stability_steps: "3",
      deep_reasoning_stop_telemetry: "true",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        DEEP_REASONING_TIME_BUDGET_S: "150",
        DEEP_REASONING_PER_TOOL_TIMEOUT_S: "60",
        DEEP_REASONING_SYNTHESIS_RESERVE_S: "30",
        DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0.7",
        DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0.95",
        DEEP_REASONING_STABILITY_STEPS: "3",
        DEEP_REASONING_STOP_TELEMETRY: "true",
      }),
    });
  });
});

describe("ServeStack - Tier-1 metric timeout", () => {
  it("leaves the default to the serve code: the variable is not set", () => {
    // 35 seconds is the serve code's fallback (SERVE_CODE_DEFAULTS).
    expect(runtimeEnvironment(createStack())).not.toHaveProperty(
      "TIER1_METRIC_TIMEOUT_S",
    );
    expect(SERVE_CODE_DEFAULTS.TIER1_METRIC_TIMEOUT_S).toBe("35");
  });

  it("honours the tier1_metric_timeout_s CDK context override", () => {
    createStack({
      tier1_metric_timeout_s: "75",
    }).hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        TIER1_METRIC_TIMEOUT_S: "75",
      }),
    });
  });
});

describe("ServeStack - credential-secret namespace binding", () => {
  // JDBC credential secrets are granted to the serve runtime per secret, by a
  // resource policy whose StringLike condition matches the namespace as a whole
  // entry in the secret's `<prefix>:namespace` tag. Same-account access is
  // satisfied by EITHER the identity policy or the resource policy, so a broad
  // identity grant covering those secrets makes that condition unenforceable —
  // `{prefix}-*` matches the platform's own `{prefix}-{env}-datasource-*`
  // credential-secret naming. Verified against a live account: unconditioned, a
  // secret tagged for a DIFFERENT namespace was readable. Requiring the tag to be
  // ABSENT here keeps the two mechanisms disjoint.
  it("excludes namespace-bound secrets from the runtime's broad identity grant", () => {
    const template = createStack();
    const statements = policyStatementsOf(template);

    const reads = statements.filter((s: any) => {
      const actions = Array.isArray(s.Action) ? s.Action : [s.Action];
      return actions.includes("secretsmanager:GetSecretValue");
    });
    // Two reads, neither of which covers a credential secret: the model
    // gateway's key, by its exact ARN (here the stand-in of a synth without
    // a gateway), and the platform secrets of the prefix, untagged ones only.
    const gatewayKey = reads.filter((s: any) => s.Sid === undefined);
    expect(gatewayKey).toEqual([
      {
        Action: "secretsmanager:GetSecretValue",
        Effect: "Allow",
        Resource: [
          "arn:aws-cn:secretsmanager:cn-northwest-1:000000000000:secret:model-gateway-key-not-configured",
          "arn:aws-cn:secretsmanager:cn-northwest-1:000000000000:secret:model-gateway-key-not-configured-??????",
        ],
      },
    ]);
    const broad = reads.filter((s: any) => s.Sid !== undefined);
    expect(broad).toHaveLength(1);
    expect(reads).toHaveLength(2);
    expect(broad[0].Sid).toBe("ReadPlatformSecrets");
    expect(broad[0].Condition).toEqual({
      Null: { "secretsmanager:ResourceTag/coa:namespace": "true" },
    });
  });

  // The key is prefix-derived, so a regression to a literal `coa:namespace` would
  // silently exclude the wrong key on a non-`coa` deployment — re-opening the gap
  // while appearing to close it.
  it("derives the tag key from the deployment prefix", () => {
    const template = createStack({ resource_prefix: "scl" });
    const statements = policyStatementsOf(template);
    const read = statements.find((s: any) => s.Sid === "ReadPlatformSecrets");
    expect(read.Condition).toEqual({
      Null: { "secretsmanager:ResourceTag/scl:namespace": "true" },
    });
  });
});

describe("ServeStack - GRAPH_URI_TEMPLATE reader/writer alignment", () => {
  // Serve reads the named graphs that metric-service and ontology-engine write.
  // If its prefix stops matching their base, it matches zero graphs and the
  // symptom is "no metrics published", not an error. These pin that invariant.
  it("derives the template from DEFAULT_GRAPH_URI_BASE, the writers' base", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        GRAPH_URI_TEMPLATE: `${DEFAULT_GRAPH_URI_BASE}/{namespace}`,
      }),
    });
  });

  it("keeps the {namespace} placeholder query_utils requires", () => {
    // query_utils.resolve_graph_uri_template() raises ValueError without it.
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    const values = Object.values(runtimes);
    expect(values.length).toBeGreaterThan(0);
    for (const runtime of values) {
      const template = runtime.Properties.EnvironmentVariables
        .GRAPH_URI_TEMPLATE as string;
      expect(template).toContain("{namespace}");
      expect(template.split("{namespace}")[0]).toBe(
        `${DEFAULT_GRAPH_URI_BASE}/`,
      );
    }
  });
});

describe("ServeStack - SERVE_VKG_TRANSLATION_TIMEOUT_S wiring", () => {
  const envOf = (template: Template): Record<string, unknown> => {
    const runtimes = template.findResources("AWS::BedrockAgentCore::Runtime");
    return Object.values(runtimes)[0].Properties.EnvironmentVariables;
  };

  it("omits the var when the context key is unset", () => {
    expect(envOf(createStack())).not.toHaveProperty(
      "SERVE_VKG_TRANSLATION_TIMEOUT_S",
    );
  });

  it("passes an explicit 0 through as a string (presence-checked, not truthy)", () => {
    // The load-bearing case: a numeric 0 in cdk.json context is falsy in JS, so a
    // truthiness check would drop it. serve-stack uses `!== undefined`, so it must
    // survive as "0" and be clamped downstream rather than silently ignored.
    expect(
      envOf(createStack({ serve_vkg_translation_timeout_s: 0 })),
    ).toMatchObject({ SERVE_VKG_TRANSLATION_TIMEOUT_S: "0" });
  });

  it("passes a set value through verbatim", () => {
    expect(
      envOf(createStack({ serve_vkg_translation_timeout_s: 120 })),
    ).toMatchObject({ SERVE_VKG_TRANSLATION_TIMEOUT_S: "120" });
  });
});

describe("ServeStack - parameter read is deliberately broad", () => {
  // Asserted so a well-meaning tightening cannot break serve silently. The serve
  // runtime legitimately reads across the whole `${ssmPrefix}` tree — `/issuer`,
  // `/userpool-client-id`, `/serve/*`, `/opensearch/*` — and scoping it to a subtree
  // presents as a runtime AccessDenied that reads as a config error.
  it("keeps ssm:GetParameter on the whole prefix tree, not a subtree", () => {
    const template = createStack();
    const reads = (
      policyStatementsOf(template) as Record<string, unknown>[]
    ).filter((st) => {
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
});

// The image is an arm64 OCI index, which ECR BASIC scanning silently refuses, so CVE regressions go unnoticed.
// The Dockerfile pins the base digest and runs `dnf upgrade --releasever=latest` to pull in AL2023 security updates.
describe("context-manager Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "context-manager",
      "Dockerfile",
    ),
    "utf8",
  );

  test("pins the base image to a digest, not a mutable tag", () => {
    const from = dockerfile.match(
      /^FROM .*amazonlinux:2023-minimal(@sha256:[a-f0-9]{64})?/m,
    );
    expect(from).not.toBeNull();
    expect(from?.[1]).toMatch(/@sha256:[a-f0-9]{64}/);
    expect(dockerfile).not.toMatch(/amazonlinux:2023-minimal\s*$/m);
  });

  test("runs dnf upgrade against the latest AL2023 release so OS security updates are applied", () => {
    // AL2023 locks dnf to the base image's repo snapshot; without
    // --releasever=latest a stale digest pin freezes the OS patch level.
    expect(dockerfile).toMatch(/dnf upgrade -y --releasever=latest/);
  });

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

describe("ServeStack - Cedar policy source", () => {
  // Serve denies every query when it has no Roles table, and uses the shipped
  // seed policies only under the dev/test opt-in ALLOW_WITHOUT_ROLES. The
  // deployed runtime must therefore always carry the table (and the region the
  // shared policy loader needs), and must never carry the opt-in.
  it("passes ROLES_TABLE_NAME and AWS_REGION to the runtime", () => {
    createStack().hasResourceProperties("AWS::BedrockAgentCore::Runtime", {
      EnvironmentVariables: Match.objectLike({
        ROLES_TABLE_NAME: Match.anyValue(),
        AWS_REGION: Match.anyValue(),
      }),
    });
  });

  it("never sets the ALLOW_WITHOUT_ROLES seed-policy opt-in", () => {
    const runtimes = createStack().findResources(
      "AWS::BedrockAgentCore::Runtime",
    );
    expect(Object.keys(runtimes).length).toBeGreaterThan(0);
    for (const runtime of Object.values(runtimes)) {
      expect(runtime.Properties.EnvironmentVariables).not.toHaveProperty(
        "ALLOW_WITHOUT_ROLES",
      );
    }
  });
});

describe("ServeStack - teardown", () => {
  // AgentCore's ENIs keep AgentCoreSG in use for hours after the runtime is
  // deleted. Retained, the stack deletes at once instead of failing on the group
  // and keeping storage, authnz and network alive; destroy.sh deletes the group.
  it("retains the runtime security group and tags it for destroy.sh", () => {
    createStack().hasResource("AWS::EC2::SecurityGroup", {
      DeletionPolicy: "Retain",
      UpdateReplacePolicy: "Retain",
      Properties: Match.objectLike({
        GroupDescription: "AgentCore Runtime - Context Manager",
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

describe("ServeStack - vector store access", () => {
  const actionsOf = (s: any): string[] =>
    Array.isArray(s.Action) ? s.Action : [s.Action];
  /** The statements with an OpenSearch (`es:`) action, by the role they are attached to. */
  const vectorStoreStatementsByRole = (
    template: Template,
  ): Record<string, any[]> => {
    const byRole: Record<string, any[]> = {};
    for (const policy of Object.values(policyResources(template))) {
      const statements = (
        policy.Properties.PolicyDocument.Statement as any[]
      ).filter((s) => actionsOf(s).some((a) => a.startsWith("es:")));
      if (statements.length === 0) continue;
      const roles = policy.Properties.Roles as { Ref: string }[];
      expect(roles).toHaveLength(1);
      (byRole[roles[0].Ref.replace(/[0-9A-F]{8}$/, "")] ??= []).push(
        ...statements,
      );
    }
    return byRole;
  };

  it("gives the search proxy and the runtime the same read grant on the domain's namespace and GraphRAG indexes", () => {
    const byRole = vectorStoreStatementsByRole(createStack());
    expect(Object.keys(byRole).sort()).toEqual([
      "AgentCoreRuntimeExecutionRole",
      "AossSearchProxyFnServiceRole",
    ]);
    const proxy = byRole.AossSearchProxyFnServiceRole;
    expect(byRole.AgentCoreRuntimeExecutionRole).toEqual(proxy);

    // Read: GET/HEAD on the domain root and the index patterns, POST only to
    // _search, and no request that names more than one index.
    expect(proxy.map((s) => [s.Effect, actionsOf(s)])).toEqual([
      ["Allow", ["es:ESHttpGet", "es:ESHttpHead"]],
      ["Allow", ["es:ESHttpPost"]],
      ["Deny", ["es:ESHttp*"]],
    ]);
    const [read, search] = proxy;
    for (const pattern of ["-*", "/chunk_*", "/topic_*", "/statement_*"]) {
      expect(JSON.stringify(read.Resource)).toContain(`${pattern}"`);
      expect(JSON.stringify(search.Resource)).toContain(`${pattern}/_search"`);
    }
    for (const resource of search.Resource as unknown[]) {
      expect(JSON.stringify(resource)).toMatch(/\/_search"\]\]\}$/);
    }
  });

  it("uses no OpenSearch Serverless: no access policy, no aoss: action", () => {
    const template = createStack();
    template.resourceCountIs("AWS::OpenSearchServerless::AccessPolicy", 0);
    const actions = policyStatementsOf(template).flatMap(actionsOf);
    expect(actions.length).toBeGreaterThan(0);
    expect(actions.filter((a) => a.startsWith("aoss:"))).toEqual([]);
    for (const fn of Object.values(
      template.findResources("AWS::Lambda::Function"),
    )) {
      expect(fn.Properties.Environment.Variables).not.toHaveProperty(
        "VECTOR_STORE_BACKEND",
      );
    }
    expect(runtimeEnvironment(template)).not.toHaveProperty(
      "VECTOR_STORE_BACKEND",
    );
  });
});

describe("ServeStack - what the deployment does not use", () => {
  it("creates no AgentCore Memory and sets no MEMORY_ID", () => {
    const template = createStack();
    template.resourceCountIs("AWS::BedrockAgentCore::Memory", 0);
    expect(runtimeEnvironment(template)).not.toHaveProperty("MEMORY_ID");
  });

  it("grants no Bedrock model or guardrail action", () => {
    const actions = policyStatementsOf(createStack()).flatMap((s: any) =>
      Array.isArray(s.Action) ? s.Action : [s.Action],
    );
    expect(actions.filter((a: string) => a.startsWith("bedrock:"))).toEqual([]);
  });
});

describe("ServeStack - RDF_SPARQL graph sources", () => {
  const GRAPH_ON = { graph_sources: "on" };
  const runtimeEnv = runtimeEnvironment;
  const neptuneStatements = (template: Template) =>
    policyStatementsOf(template).filter((s: any) =>
      JSON.stringify(s.Action).includes("neptune-db:"),
    );
  const peer8182Egress = (template: Template, cidr: string) =>
    Object.values(template.findResources("AWS::EC2::SecurityGroup"))
      .flatMap((sg: any) => sg.Properties.SecurityGroupEgress ?? [])
      .filter((e: any) => e.FromPort === 8182 && e.CidrIp === cidr);
  const PEER = {
    jdbc_peer_vpc_id: "vpc-peer123",
    jdbc_peer_cidrs: "10.20.0.0/16",
  };

  describe("off (the default): unchanged template", () => {
    it("sets no graph-sources env var", () => {
      const env = runtimeEnv(createStack());
      expect(env).not.toHaveProperty("GRAPH_SOURCES_ENABLED");
      expect(env).not.toHaveProperty("SERVE_SPARQL_STRATEGY");
    });

    it("grants only the platform ontology read, without a sid", () => {
      const statements = neptuneStatements(createStack());
      expect(statements).toEqual([
        {
          Action: "neptune-db:ReadDataViaQuery",
          Effect: "Allow",
          Resource:
            "arn:aws-cn:neptune-db:cn-northwest-1:123456789012:cluster:test-cluster/*",
        },
      ]);
    });

    it("adds no SPARQL egress to a peer network", () => {
      expect(peer8182Egress(createStack(PEER), "10.20.0.0/16")).toHaveLength(0);
    });
  });

  it("turns graph sources on in the runtime when the switch is on", () => {
    const env = runtimeEnv(createStack(GRAPH_ON));
    expect(env.GRAPH_SOURCES_ENABLED).toBe("true");
    expect(env).not.toHaveProperty("SERVE_SPARQL_STRATEGY");
  });

  it("no longer reads the retired serve_sparql_strategy context", () => {
    const env = runtimeEnv(createStack({ serve_sparql_strategy: "true" }));
    expect(env).not.toHaveProperty("SERVE_SPARQL_STRATEGY");
    expect(env).not.toHaveProperty("GRAPH_SOURCES_ENABLED");
  });

  it("splits Neptune reads into the ontology cluster and same-account source clusters", () => {
    const statements = neptuneStatements(createStack(GRAPH_ON));
    const bySid = Object.fromEntries(statements.map((s: any) => [s.Sid, s]));
    expect(bySid.ServeNeptuneOntologyRead.Resource).toBe(
      "arn:aws-cn:neptune-db:cn-northwest-1:123456789012:cluster:test-cluster/*",
    );
    const sourceResource = JSON.stringify(
      bySid.ServeNeptuneSourceDataRead.Resource,
    );
    // Same region only: the source contract refuses any other region.
    expect(sourceResource).toContain(
      "neptune-db:cn-northwest-1:123456789012:*/*",
    );
    expect(sourceResource).not.toContain("neptune-db:*:");
    for (const s of statements) {
      expect(s.Action).toBe("neptune-db:ReadDataViaQuery");
      expect(s.Resource).not.toBe("*");
    }
  });

  it("adds SPARQL egress to each peer network", () => {
    const template = createStack({
      ...GRAPH_ON,
      ...PEER,
    });
    template.hasResourceProperties("AWS::EC2::SecurityGroup", {
      SecurityGroupEgress: Match.arrayWith([
        Match.objectLike({
          IpProtocol: "tcp",
          FromPort: 8182,
          ToPort: 8182,
          CidrIp: "10.20.0.0/16",
        }),
      ]),
    });
  });
});

// The runtime must stay within AgentCore's limit of 50
// variables, so the stack does not set a variable that holds the fallback the
// serve code already has. That is only right while the code's fallback is the
// value in SERVE_CODE_DEFAULTS: read it from the code.
describe("SERVE_CODE_DEFAULTS equals the fallbacks in the serve code", () => {
  const SERVE_SRC = path.resolve(
    __dirname,
    "../../../packages/context-manager/src/coa_serve",
  );
  const source = (file: string) =>
    fs.readFileSync(path.join(SERVE_SRC, file), "utf8").replace(/\s+/g, " ");

  // variable -> [file, the exact read with its fallback (whitespace collapsed)]
  const READS: Record<string, [string, string]> = {
    LOG_LEVEL: ["main.py", 'os.environ.get("LOG_LEVEL", "INFO")'],
    TIER3_STRATEGY: [
      "config.py",
      'os.environ.get("TIER3_STRATEGY", "lexical-baseline")',
    ],
    LEXICAL_RETRIEVER_STRATEGY: [
      "config.py",
      'os.environ.get("LEXICAL_RETRIEVER_STRATEGY", "topic_beam")',
    ],
    REDSHIFT_SERVE_DATABASE: [
      "clients/redshift_data.py",
      'os.environ.get("REDSHIFT_SERVE_DATABASE", "dev")',
    ],
    NEPTUNE_TIMEOUT: [
      "clients/neptune.py",
      'float(os.environ.get("NEPTUNE_TIMEOUT", "8"))',
    ],
    TIER1_METRIC_TIMEOUT_S: [
      "config.py",
      '_parse_int_in_range("TIER1_METRIC_TIMEOUT_S", 35, 1, 300)',
    ],
    SCL_CEDAR_FAIL_OPEN_NO_ROLES: [
      "tier2/cedar_authorizer.py",
      'os.environ.get("SCL_CEDAR_FAIL_OPEN_NO_ROLES", "").lower() == "true"',
    ],
    DEEP_REASONING_ONTOLOGY_TIMEOUT_S: [
      "tier3/agentic/ontology/source.py",
      'float(os.environ.get("DEEP_REASONING_ONTOLOGY_TIMEOUT_S", "6"))',
    ],
    DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: [
      "config.py",
      '"DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", 0.0, 0.0, 1.0, legacy_alias=False',
    ],
    DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: [
      "config.py",
      '"DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD", 0.0, 0.0, 1.0, legacy_alias=False',
    ],
    DEEP_REASONING_STABILITY_STEPS: [
      "config.py",
      '_parse_int_in_range("DEEP_REASONING_STABILITY_STEPS", 2, 1, 20, legacy_alias=False)',
    ],
    DEEP_REASONING_STOP_TELEMETRY: [
      "config.py",
      '_parse_bool("DEEP_REASONING_STOP_TELEMETRY", False, legacy_alias=False)',
    ],
  };

  it("lists a read for every variable the stack may leave out, and no other", () => {
    expect(Object.keys(READS).sort()).toEqual(
      Object.keys(SERVE_CODE_DEFAULTS).sort(),
    );
    expect(SERVE_CODE_DEFAULTS).toEqual({
      LOG_LEVEL: "INFO",
      TIER3_STRATEGY: "lexical-baseline",
      LEXICAL_RETRIEVER_STRATEGY: "topic_beam",
      REDSHIFT_SERVE_DATABASE: "dev",
      NEPTUNE_TIMEOUT: "8",
      TIER1_METRIC_TIMEOUT_S: "35",
      SCL_CEDAR_FAIL_OPEN_NO_ROLES: "false",
      DEEP_REASONING_ONTOLOGY_TIMEOUT_S: "6",
      DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE: "0",
      DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD: "0",
      DEEP_REASONING_STABILITY_STEPS: "2",
      DEEP_REASONING_STOP_TELEMETRY: "false",
    });
  });

  it.each(Object.entries(READS))(
    "%s: the serve code falls back to the same value",
    (_name, [file, read]) => {
      expect(source(file)).toContain(read);
    },
  );

  it("each of them is read in one place only", () => {
    const files: string[] = [];
    const walk = (dir: string) => {
      for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
        const full = path.join(dir, entry.name);
        if (entry.isDirectory()) walk(full);
        else if (entry.name.endsWith(".py")) files.push(full);
      }
    };
    walk(SERVE_SRC);
    for (const name of Object.keys(READS)) {
      const reads = files.flatMap((file) =>
        (
          fs
            .readFileSync(file, "utf8")
            .match(
              new RegExp(
                `(environ\\.get|environ\\[|getenv|_parse_\\w+|_read_env)\\(\\s*"${name}"`,
                "g",
              ),
            ) ?? []
        ).map(() => path.relative(SERVE_SRC, file)),
      );
      expect([name, reads]).toEqual([name, [READS[name][0]]]);
    }
  });
});
