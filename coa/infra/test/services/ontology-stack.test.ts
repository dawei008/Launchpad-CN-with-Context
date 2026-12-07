// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Template, Match } from "aws-cdk-lib/assertions";
import { expectIdempotencyWiring } from "../utils/idempotency-assertions";
import { OntologyStack } from "../../lib/stacks/services/ontology-stack";
import { NetworkStack } from "../../lib/stacks/foundation/network-stack";
import { DEFAULT_RESOURCE_PREFIX, DEFAULT_ENV } from "../../lib/constants";
import { METADATA_STORE_READ_ACTIONS } from "../../lib/constructs/cn/metadata-table";
import { matchesEventPattern } from "../utils/event-pattern";
import { expectEveryTaskCanPullGuardDutyAgent } from "../utils/guardduty-agent-assertions";
import { expectNoVendoredPipSbom } from "../utils/pip-sbom-assertions";

const TEST_CONTEXT = {
  resource_prefix: DEFAULT_RESOURCE_PREFIX,
  env: DEFAULT_ENV,
  ecr_repository_arn:
    "arn:aws-cn:ecr:cn-northwest-1:123456789012:repository/coa-test",
  ecr_repository_name: "coa-test",
  ontology_engine_image_uri:
    "123456789012.dkr.ecr.cn-northwest-1.amazonaws.com.cn/coa-test:ontology-engine-test",
  "aws:cdk:bundling-stacks": [],
};

const PREFIX = `${DEFAULT_RESOURCE_PREFIX}-${DEFAULT_ENV}`;

/**
 * The entry's task role, as the identity stack hands it to the service
 * stacks: the one caller the API proxy accepts through API Gateway.
 */
function entryRoleIn(scope: cdk.Stack) {
  const roleArn = "arn:aws-cn:iam::123456789012:role/coa-dev-entry-task";
  return {
    role: iam.Role.fromRoleArn(scope, "EntryTaskRole", roleArn),
    roleArn,
    roleId: "AROAEXAMPLEENTRYTASK",
  };
}

/** Render an OntologyStack with the given model-ID props. */
function renderOntology(
  props: {
    bedrockEmbedModelId?: string;
    bedrockEmbedDimensions?: number;
    bedrockInductionLlmModelId?: string;
    bedrockChatModelId?: string;
    bedrockGroundingLlmModelId?: string;
  },
  id: string,
  extraContext: Record<string, unknown> = {},
): Template {
  const app = new cdk.App({ context: { ...TEST_CONTEXT, ...extraContext } });
  const network = new NetworkStack(app, `${id}Network`);
  return Template.fromStack(
    new OntologyStack(app, id, {
      entryRole: entryRoleIn(network),
      network,
      serviceNamespace: network.serviceNamespace,
      neptuneClusterArn:
        "arn:aws-cn:neptune-db:cn-northwest-1:123456789012:cluster-abc123/*",
      neptuneClusterEndpoint:
        "test-neptune.cluster-abc.cn-northwest-1.neptune.amazonaws.com.cn",
      ontologyArtifactsBucket: cdk.aws_s3.Bucket.fromBucketName(
        network,
        `${id}ArtifactsBucket`,
        "coa-dev-ontology-artifacts-123456789012",
      ),
      allowedOrigin: "https://test.example.com",
      ...props,
    }),
  );
}

/** Environment array of the ontology-engine container in a rendered template. */
function containerEnv(t: Template): Array<{ Name: string; Value: unknown }> {
  const taskDefs = t.findResources("AWS::ECS::TaskDefinition");
  const def = Object.values(taskDefs).find((d) =>
    d.Properties?.ContainerDefinitions?.some(
      (c: { Environment?: unknown }) => c.Environment,
    ),
  );
  const container = def!.Properties.ContainerDefinitions.find(
    (c: { Environment?: unknown }) => c.Environment,
  );
  return container.Environment;
}

function envValue(t: Template, name: string): unknown {
  return containerEnv(t).find((e) => e.Name === name)?.Value;
}

describe("OntologyStack model IDs from deploy config", () => {
  test("configured model IDs reach the container environment", () => {
    const t = renderOntology(
      {
        bedrockEmbedModelId: "cohere.embed-v4:0",
        bedrockEmbedDimensions: 512,
        bedrockInductionLlmModelId: "jp.anthropic.claude-sonnet-4-6",
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "CfgOntology",
    );
    expect(envValue(t, "BEDROCK_EMBED_MODEL_ID")).toBe("cohere.embed-v4:0");
    expect(envValue(t, "BEDROCK_EMBED_DIMENSIONS")).toBe("512");
    // Dimension is also the OpenSearch index dimension — both must follow config.
    expect(envValue(t, "OSS_DIMENSIONS")).toBe("512");
    expect(envValue(t, "LLM_MODEL_ID")).toBe("jp.anthropic.claude-sonnet-4-6");
    // Description generation has its own variable; it must not stay on a us. profile.
    expect(envValue(t, "DESCRIPTION_LLM_MODEL_ID")).toBe(
      "jp.anthropic.claude-sonnet-4-6",
    );
    expect(envValue(t, "BEDROCK_CHAT_MODEL_ID")).toBe(
      "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
    // Grounding reranker override reaches the container.
    expect(envValue(t, "GROUNDING_LLM_MODEL_ID")).toBe(
      "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
  });

  test("omitting config gives a placeholder where a model name belongs, never a built-in name", () => {
    const t = renderOntology({}, "DefaultOntology");
    expect(envValue(t, "BEDROCK_EMBED_MODEL_ID")).toBe(
      "model-name-not-configured",
    );
    expect(envValue(t, "BEDROCK_EMBED_DIMENSIONS")).toBe("1024");
    expect(envValue(t, "OSS_DIMENSIONS")).toBe("1024");
    expect(envValue(t, "LLM_MODEL_ID")).toBe("model-name-not-configured");
  });

  test("grounding model defaults to the chat model, independently overridable", () => {
    // Unset: grounding follows the chat model, not the induction model.
    const def = renderOntology({}, "GroundDefaultOntology");
    expect(envValue(def, "GROUNDING_LLM_MODEL_ID")).toBe(
      envValue(def, "BEDROCK_CHAT_MODEL_ID"),
    );

    // A grounding override wins over the chat model and does not disturb it.
    const ovr = renderOntology(
      {
        bedrockChatModelId: "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "GroundOverrideOntology",
    );
    expect(envValue(ovr, "GROUNDING_LLM_MODEL_ID")).toBe(
      "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
    expect(envValue(ovr, "BEDROCK_CHAT_MODEL_ID")).toBe(
      "us.anthropic.claude-haiku-4-5-20251001-v1:0",
    );
  });

  test("dashboard ModelId dimensions follow the configured models", () => {
    // The dashboard ModelId dimensions must come from the configured models.
    const t = renderOntology(
      {
        bedrockEmbedModelId: "cohere.embed-v4:0",
        bedrockInductionLlmModelId: "jp.anthropic.claude-sonnet-4-6",
        bedrockChatModelId: "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
        // Grounding distinct from chat → it gets its own dimension.
        bedrockGroundingLlmModelId:
          "global.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "DashOntology",
    );
    const dashboards = t.findResources("AWS::CloudWatch::Dashboard");
    const body = JSON.stringify(Object.values(dashboards));
    // Induction (Sonnet), chat (Haiku), grounding (distinct), and embed all appear.
    expect(body).toContain("jp.anthropic.claude-sonnet-4-6");
    expect(body).toContain("jp.anthropic.claude-haiku-4-5-20251001-v1:0");
    expect(body).toContain("global.anthropic.claude-haiku-4-5-20251001-v1:0");
    expect(body).toContain("cohere.embed-v4:0");
    // No stale us. literals left behind in the widgets.
    expect(body).not.toContain("us.cohere.embed-v4:0");
  });

  test("cost estimate never prices one ModelId as two terms", () => {
    // Default deploy: grounding == chat, so the cost MathExpression must NOT carry a
    // grounding (gi/go) term, or the chat tokens would be counted twice.
    const def = renderOntology({}, "CostDefaultOntology");
    const defBody = JSON.stringify(
      Object.values(def.findResources("AWS::CloudWatch::Dashboard")),
    );
    const costExpr = (body: string): string => {
      // The est-cost MathExpression is the only one multiplying by a Sonnet price.
      const m = body.match(/si\*0\.003[^"]*/);
      return m ? m[0] : "";
    };
    const defExpr = costExpr(defBody);
    expect(defExpr).not.toBe("");
    // si/so (induction, Sonnet) and hi/ho (chat, Haiku) present; no gi/go by default.
    expect(defExpr).toContain("si*0.003");
    expect(defExpr).toContain("hi*0.001");
    expect(defExpr).not.toContain("gi*");
    expect(defExpr).not.toContain("go*");

    // Grounding distinct from chat: a separate Haiku-priced gi/go term appears,
    // so grounding tokens are priced once at Haiku rates (not folded into si/so
    // at Sonnet rates, and not double-counted with hi/ho).
    const ovr = renderOntology(
      {
        bedrockChatModelId: "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        bedrockGroundingLlmModelId:
          "jp.anthropic.claude-haiku-4-5-20251001-v1:0",
      },
      "CostGroundingOntology",
    );
    const ovrExpr = costExpr(
      JSON.stringify(
        Object.values(ovr.findResources("AWS::CloudWatch::Dashboard")),
      ),
    );
    expect(ovrExpr).toContain("gi*0.001"); // grounding priced at Haiku input
    expect(ovrExpr).toContain("go*0.005"); // grounding priced at Haiku output
  });
});

describe("OntologyStack OoPS! endpoint is opt-in", () => {
  test("oops_endpoint context reaches the container as OOPS_ENDPOINT", () => {
    const t = renderOntology({}, "OopsOn", {
      oops_endpoint: "https://oops.example.test/rest",
    });
    expect(envValue(t, "OOPS_ENDPOINT")).toBe("https://oops.example.test/rest");
  });

  test("a non-https oops_endpoint fails synth", () => {
    expect(() =>
      renderOntology({}, "OopsHttp", {
        oops_endpoint: "http://oops.example.test/rest",
      }),
    ).toThrow(/https:\/\//);
  });

  test("the https scheme check is case-insensitive", () => {
    const t = renderOntology({}, "OopsUpper", {
      oops_endpoint: "HTTPS://oops.example.test/rest",
    });
    expect(envValue(t, "OOPS_ENDPOINT")).toBe("HTTPS://oops.example.test/rest");
  });

  test.each([
    ["object", { url: "https://oops.example.test/rest" }],
    ["boolean", true],
    ["number", 443],
  ])("a non-string (%s) oops_endpoint fails synth", (_label, value) => {
    expect(() =>
      renderOntology({}, `OopsBad${_label}`, { oops_endpoint: value }),
    ).toThrow(/https:\/\//);
  });

  test.each([
    ["absent", {}],
    ["empty", { oops_endpoint: "" }],
    ["whitespace", { oops_endpoint: "  " }],
  ])("%s oops_endpoint leaves OOPS_ENDPOINT unset", (_label, ctx) => {
    const t = renderOntology({}, `OopsOff${_label}`, ctx);
    expect(containerEnv(t).some((e) => e.Name === "OOPS_ENDPOINT")).toBe(false);
  });
});

describe("OntologyStack graph-sources switch", () => {
  const lambdaEnvs = (t: Template) =>
    Object.values(t.findResources("AWS::Lambda::Function")).map(
      (f: any) => f.Properties.Environment?.Variables ?? {},
    );

  test("off (the default) sets GRAPH_SOURCES_ENABLED nowhere", () => {
    const t = renderOntology({}, "GraphOff");
    expect(
      containerEnv(t).some((e) => e.Name === "GRAPH_SOURCES_ENABLED"),
    ).toBe(false);
    for (const env of lambdaEnvs(t)) {
      expect(env).not.toHaveProperty("GRAPH_SOURCES_ENABLED");
    }
  });

  test("on reaches the ontology-engine container, which runs ontology import", () => {
    const t = renderOntology({}, "GraphOn", { graph_sources: "on" });
    expect(envValue(t, "GRAPH_SOURCES_ENABLED")).toBe("true");
  });
});

describe("OntologyStack", () => {
  let template: Template;

  beforeAll(() => {
    const app = new cdk.App({ context: TEST_CONTEXT });
    const network = new NetworkStack(app, "TestNetwork");

    template = Template.fromStack(
      new OntologyStack(app, "TestOntology", {
        entryRole: entryRoleIn(network),
        network,
        serviceNamespace: network.serviceNamespace,
        neptuneClusterArn:
          "arn:aws-cn:neptune-db:cn-northwest-1:123456789012:cluster-abc123/*",
        neptuneClusterEndpoint:
          "test-neptune.cluster-abc.cn-northwest-1.neptune.amazonaws.com.cn",
        ontologyArtifactsBucket: cdk.aws_s3.Bucket.fromBucketName(
          network,
          "TestArtifactsBucket",
          "coa-dev-ontology-artifacts-123456789012",
        ),
        allowedOrigin: "https://test.example.com",
      }),
    );
  });

  test("lets the task execution role pull the GuardDuty Fargate agent", () => {
    expectEveryTaskCanPullGuardDutyAgent(template, 1, "${AWS::Region}");
  });

  it("wires only the create-operation Lambda(s) to the idempotency table", () => {
    expectIdempotencyWiring(template, ["-ontology-api-proxy"]);
  });

  test("creates DynamoDB table with PK/SK", () => {
    template.hasResourceProperties("AWS::DynamoDB::Table", {
      TableName: `${PREFIX}-ontology-engine`,
      KeySchema: [
        { AttributeName: "PK", KeyType: "HASH" },
        { AttributeName: "SK", KeyType: "RANGE" },
      ],
      BillingMode: "PAY_PER_REQUEST",
      PointInTimeRecoverySpecification: { PointInTimeRecoveryEnabled: true },
    });
  });

  test("creates ECS cluster", () => {
    template.hasResourceProperties("AWS::ECS::Cluster", {
      ClusterName: `${PREFIX}-ontology-cluster`,
    });
  });

  test("creates Fargate task definition with correct sizing", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      Family: `${PREFIX}-ontology-engine`,
      Cpu: "8192",
      Memory: "32768",
      RequiresCompatibilities: ["FARGATE"],
      NetworkMode: "awsvpc",
    });
  });

  test("container has environment variables configured", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          Name: `${PREFIX}-ontology-engine`,
          Environment: Match.arrayWith([
            Match.objectLike({
              Name: "COA_LLM_BASE_URL",
            }),
            Match.objectLike({ Name: "CATALOG_SOURCE", Value: "smus" }),
            // NAMESPACES_TABLE / DATASOURCES_TABLE / SOURCES_TABLE are now resolved at
            // deploy time via SSM CfnDynamicReference. DATASOURCES_TABLE aliases
            // SOURCES_TABLE (unified sources table) for backwards compatibility with
            // ontology-engine code. Just assert the keys exist.
            Match.objectLike({ Name: "NAMESPACES_TABLE" }),
            Match.objectLike({ Name: "DATASOURCES_TABLE" }),
            Match.objectLike({ Name: "SOURCES_TABLE" }),
            // The catalog: the metadata table.
            Match.objectLike({ Name: "METADATA_STORE_TABLE_NAME" }),
          ]),
        }),
      ]),
    });
  });

  test("container has port mapping on 8001", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          PortMappings: Match.arrayWith([
            Match.objectLike({
              ContainerPort: 8001,
            }),
          ]),
        }),
      ]),
    });
  });

  test("container has health check", () => {
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      ContainerDefinitions: Match.arrayWith([
        Match.objectLike({
          HealthCheck: Match.objectLike({
            Command: Match.arrayWith(["CMD-SHELL"]),
          }),
        }),
      ]),
    });
  });

  test("creates Fargate service with Cloud Map service discovery", () => {
    template.hasResourceProperties("AWS::ECS::Service", {
      ServiceName: `${PREFIX}-ontology-engine`,
      LaunchType: "FARGATE",
      ServiceRegistries: Match.anyValue(),
    });
    template.hasResourceProperties("AWS::ServiceDiscovery::Service", {
      Name: "ontology-engine",
      DnsConfig: Match.objectLike({
        DnsRecords: Match.arrayWith([Match.objectLike({ Type: "A", TTL: 10 })]),
      }),
    });
  });

  test("task role has Neptune access with least privilege", () => {
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: Match.arrayWith(["neptune-db:ReadDataViaQuery"]),
            Effect: "Allow",
          }),
        ]),
      }),
    });
  });

  test("api proxy DescribeTable is scoped to the sources table, not *", () => {
    const statements = Object.values(
      template.findResources("AWS::IAM::Policy"),
    ).flatMap((p) => p.Properties.PolicyDocument.Statement);
    const describe = statements.filter(
      (s) => s.Action === "dynamodb:DescribeTable",
    );
    expect(describe).toHaveLength(1);
    expect(describe[0].Sid).toBe("HealthCheckDescribeSourcesTable");
    expect(describe[0].Resource).not.toBe("*");
    expect(JSON.stringify(describe[0].Resource)).toContain(":table/");
  });

  // The statements of the policy on a role, and the actions in them.
  const statementsOn = (policyName: RegExp): any[] =>
    Object.values(template.findResources("AWS::IAM::Policy"))
      .filter((p) => policyName.test(String(p.Properties.PolicyName)))
      .flatMap((p) => p.Properties.PolicyDocument.Statement);
  const actionsIn = (statements: any[]): string[] =>
    statements.flatMap((s) => [s.Action].flat());
  const TASK_ROLE_POLICY = /^OntologyTaskDefTaskRole/;
  const API_PROXY_POLICY = /^ApiProxyFn/;

  test("task role reads the model gateway key and holds no Bedrock or Marketplace action", () => {
    const statements = statementsOn(TASK_ROLE_POLICY);
    const keyReads = statements.filter((s) =>
      [s.Action].flat().includes("secretsmanager:GetSecretValue"),
    );
    expect(keyReads).toHaveLength(1);
    expect(keyReads[0].Effect).toBe("Allow");
    expect(JSON.stringify(keyReads[0].Resource)).toContain(":secretsmanager:");
    expect(
      actionsIn(statements).filter(
        (a) => a.startsWith("bedrock:") || a.startsWith("aws-marketplace:"),
      ),
    ).toEqual([]);
  });

  test("task role reads the metadata table and holds no DataZone action or role to assume", () => {
    const statements = statementsOn(TASK_ROLE_POLICY);
    const catalogReads = statements.filter(
      (s) =>
        [...[s.Action].flat()].sort().join() ===
        [...METADATA_STORE_READ_ACTIONS].sort().join(),
    );
    expect(catalogReads).toHaveLength(1);
    expect(catalogReads[0].Effect).toBe("Allow");
    expect(JSON.stringify(catalogReads[0].Resource)).toMatch(
      /metadatastoretablearn/,
    );
    expect(
      actionsIn(statements).filter(
        (a) => a.startsWith("datazone:") || a === "sts:AssumeRole",
      ),
    ).toEqual([]);
    expect(
      containerEnv(template).some((e) => e.Name === "PROJECT_ACCESS_ROLE_ARN"),
    ).toBe(false);
  });

  test("no guardrail and no provider switch: none of their variables, and no grant on a guardrail parameter", () => {
    const names = containerEnv(template).map((e) => e.Name);
    expect(names).not.toContain("GUARDRAIL_SSM_PARAM");
    expect(names).not.toContain("COA_GUARDRAILS_ENABLED");
    expect(names).not.toContain("COA_LLM_PROVIDER");
    const resources = JSON.stringify(template.toJSON().Resources);
    expect(resources).not.toContain("/bedrock/guardrail-id");
    expect(resources).not.toContain("/Guardrails");
  });

  test("task role can publish CloudWatch metrics scoped to this deployment's namespace", () => {
    // The namespace carries the prefix and the environment, so the task cannot
    // publish into another deployment's namespace.
    template.hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: Match.objectLike({
        Statement: Match.arrayWith([
          Match.objectLike({
            Action: "cloudwatch:PutMetricData",
            Effect: "Allow",
            Resource: "*",
            Condition: {
              StringEquals: {
                "cloudwatch:namespace": `${PREFIX}/Ontology`,
              },
            },
          }),
        ]),
      }),
    });
  });

  test("task role has read-write access to the namespace indexes and read access to the chunk indexes of the OpenSearch domain", () => {
    const es = statementsOn(TASK_ROLE_POLICY).filter((s) =>
      [s.Action].flat().some((a: string) => a.startsWith("es:")),
    );
    const writes = es.filter((s) => [s.Action].flat().includes("es:ESHttpPut"));
    expect(writes).toHaveLength(1);
    expect(writes[0]).toMatchObject({
      Effect: "Allow",
      Action: [
        "es:ESHttpGet",
        "es:ESHttpHead",
        "es:ESHttpPost",
        "es:ESHttpPut",
        "es:ESHttpDelete",
      ],
    });
    // Only below `<index prefix>-`.
    const written = JSON.stringify(writes[0].Resource);
    expect(written).toMatch(/opensearchcollectionarn/);
    expect(written).toMatch(/opensearchcollectionname/);
    expect(written).toContain('"-*"');
    expect(written).not.toContain("chunk_");
    // The document bridge searches the chunk indexes: GET/HEAD and _search.
    const chunkReads = es.filter(
      (s) =>
        s.Effect === "Allow" && JSON.stringify(s.Resource).includes("chunk_*"),
    );
    expect(chunkReads.map((s) => s.Action)).toEqual([
      ["es:ESHttpGet", "es:ESHttpHead"],
      "es:ESHttpPost",
    ]);
    expect(JSON.stringify(chunkReads[1].Resource)).toContain(
      "/chunk_*/_search",
    );
    // One index per request: lists and wildcards are refused.
    const denies = es.filter((s) => s.Effect === "Deny");
    expect(denies.length).toBeGreaterThan(0);
    for (const deny of denies) expect(deny.Action).toBe("es:ESHttp*");
    expect(
      actionsIn(statementsOn(TASK_ROLE_POLICY)).filter((a) =>
        a.startsWith("aoss:"),
      ),
    ).toEqual([]);
  });

  test("api proxy may read the OpenSearch domain's cluster health and nothing else of it", () => {
    const statements = statementsOn(API_PROXY_POLICY);
    const es = statements.filter((s) =>
      [s.Action].flat().some((a: string) => a.startsWith("es:")),
    );
    expect(es).toHaveLength(1);
    expect(es[0]).toMatchObject({ Effect: "Allow", Action: "es:ESHttpGet" });
    expect(JSON.stringify(es[0].Resource)).toMatch(
      /opensearchcollectionarn.*\/_cluster\/health"/,
    );
    expect(actionsIn(statements).filter((a) => a.startsWith("aoss:"))).toEqual(
      [],
    );
  });

  test("creates no OpenSearch Serverless resource", () => {
    const types = Object.values(
      template.toJSON().Resources as Record<string, { Type: string }>,
    ).map((r) => r.Type);
    expect(
      types.filter((t) => t.startsWith("AWS::OpenSearchServerless::")),
    ).toEqual([]);
  });

  test("emits facade fargate + table alarms and an ontology dashboard", () => {
    template.resourceCountIs("AWS::CloudWatch::Dashboard", 2);
    const alarms = template.findResources("AWS::CloudWatch::Alarm");
    expect(Object.keys(alarms).length).toBeGreaterThanOrEqual(2);
  });

  test("creates the single consolidated induction dashboard", () => {
    // The InductionDashboard remains (custom Ontology-namespace metrics) alongside
    // the facade dashboard (ECS service + DynamoDB table metrics).
    template.hasResourceProperties("AWS::CloudWatch::Dashboard", {
      DashboardName: `${PREFIX}-ontology-induction`,
    });
  });

  test("dashboard body references the Ontology metric contract, in this deployment's namespace", () => {
    const dashboards = template.findResources("AWS::CloudWatch::Dashboard");
    // Find the InductionDashboard (not the facade dashboard)
    const inductionDashboard = Object.values(dashboards).find(
      (dashboard) =>
        dashboard.Properties.DashboardName &&
        JSON.stringify(dashboard.Properties.DashboardName).includes(
          "ontology-induction",
        ),
    );
    expect(inductionDashboard).toBeDefined();
    const body = inductionDashboard!.Properties.DashboardBody;
    // DashboardBody is a CloudFormation Fn::Join over string fragments +
    // tokens; stringify the whole structure and assert the literal fragments.
    const serialized = JSON.stringify(body);
    // Quoted inside the SEARCH schema: the namespace has a hyphen. (The
    // backslashes are the JSON escapes of the body and of this serialization.)
    expect(serialized.replace(/\\/g, "")).toContain(
      `SEARCH('{"${PREFIX}/Ontology",NamespaceId} MetricName=`,
    );
    expect(serialized).not.toContain("COA/Ontology");
    expect(serialized).toContain("InductionJobDurationMs");
    expect(serialized).toContain("FetchMetadataDurationMs");
    expect(serialized).toContain("InduceDurationMs");
    expect(serialized).toContain("StoreDurationMs");
    expect(serialized).toContain("TablesProcessed");
    expect(serialized).toContain("NovelClassesCreated");
    expect(serialized).toContain("RerankInvocations");
    expect(serialized).toContain("RerankLatencyMs");
    expect(serialized).toContain("InductionJobCostUsd");
    expect(serialized).toContain("BedrockInputTokens");
    expect(serialized).toContain("BedrockOutputTokens");
    expect(serialized).toContain("p50");
    expect(serialized).toContain("p90");
  });

  test("alarms on ECS MemoryUtilization at 85% (Maximum, 1 period)", () => {
    // 85% < the facade's 90% memory alarm that missed the 81% pre-OOM sample;
    // Maximum (not Average) catches the between-sample ramp to >100%.
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      MetricName: "MemoryUtilization",
      Namespace: "AWS/ECS",
      Threshold: 85,
      Statistic: "Maximum",
      EvaluationPeriods: 1,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      TreatMissingData: "notBreaching",
    });
  });

  describe("EventBridge OOM rule against ECS Task State Change events", () => {
    // ECS stops a task it is replacing with SIGTERM and, after the stop
    // timeout, SIGKILL: exit 137 with no OOM involved. Only an OutOfMemory
    // reason, or an essential container that died on its own, is an OOM.
    const matchesOomRule = (detail: Record<string, unknown>): boolean => {
      const [rule] = Object.values(
        template.findResources("AWS::Events::Rule", {
          Properties: { Name: `${PREFIX}-ontology-oom` },
        }),
      );
      const pattern = rule.Properties.EventPattern;
      return matchesEventPattern(pattern, {
        source: "aws.ecs",
        "detail-type": "ECS Task State Change",
        detail: {
          clusterArn: pattern.detail.clusterArn[0],
          lastStatus: "STOPPED",
          ...detail,
        },
      });
    };

    test.each([
      [
        "a deploy SIGKILLing a task past its stop timeout",
        {
          stopCode: "ServiceSchedulerInitiated",
          stoppedReason:
            "Scaling activity initiated by (deployment ecs-svc/1234567890123456789)",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
      [
        "a StopTask call SIGKILLing a task past its stop timeout",
        {
          stopCode: "UserInitiated",
          stoppedReason: "Task stopped by user",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
      [
        "a task that exited cleanly",
        {
          stopCode: "EssentialContainerExited",
          stoppedReason: "Essential container in task exited",
          containers: [{ name: "ontology-engine", exitCode: 0 }],
        },
      ],
    ])("does not match %s", (_case, detail) => {
      expect(matchesOomRule(detail)).toBe(false);
    });

    test.each([
      [
        "a container OOM-killed by the kernel",
        {
          stopCode: "EssentialContainerExited",
          stoppedReason: "Essential container in task exited",
          containers: [
            {
              name: "ontology-engine",
              exitCode: 137,
              reason: "OutOfMemoryError: Container killed due to memory usage",
            },
          ],
        },
      ],
      [
        "an OOM while a deploy is stopping the task",
        {
          stopCode: "ServiceSchedulerInitiated",
          stoppedReason:
            "Scaling activity initiated by (deployment ecs-svc/1234567890123456789)",
          containers: [
            {
              name: "ontology-engine",
              exitCode: 137,
              reason: "OutOfMemoryError: Container killed due to memory usage",
            },
          ],
        },
      ],
      [
        "an OutOfMemory task stoppedReason",
        {
          stopCode: "ServiceSchedulerInitiated",
          stoppedReason:
            "OutOfMemoryError: Container killed due to memory usage",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
      [
        "an essential container SIGKILLed with no reason given",
        {
          stopCode: "EssentialContainerExited",
          stoppedReason: "Essential container in task exited",
          containers: [{ name: "ontology-engine", exitCode: 137 }],
        },
      ],
    ])("matches %s", (_case, detail) => {
      expect(matchesOomRule(detail)).toBe(true);
    });

    test("is scoped to the ontology cluster", () => {
      const [clusterId] = Object.keys(
        template.findResources("AWS::ECS::Cluster"),
      );
      template.hasResourceProperties("AWS::Events::Rule", {
        Name: `${PREFIX}-ontology-oom`,
        EventPattern: Match.objectLike({
          detail: Match.objectLike({
            clusterArn: [{ "Fn::GetAtt": [clusterId, "Arn"] }],
          }),
        }),
      });
    });
  });

  test("EventBridge OOM rule surfaces a CloudWatch metric + alarm", () => {
    // rule → Logs log group + metric filter emitting InductionTaskOOMKilled → alarm, both in this deployment's namespace.
    template.hasResourceProperties("AWS::Logs::MetricFilter", {
      MetricTransformations: Match.arrayWith([
        Match.objectLike({
          MetricName: "InductionTaskOOMKilled",
          MetricNamespace: `${PREFIX}/Ontology`,
          MetricValue: "1",
        }),
      ]),
    });
    template.hasResourceProperties("AWS::CloudWatch::Alarm", {
      MetricName: "InductionTaskOOMKilled",
      Namespace: `${PREFIX}/Ontology`,
      ComparisonOperator: "GreaterThanOrEqualToThreshold",
      Threshold: 1,
    });
  });

  test("exports SSM parameter for endpoint", () => {
    // Endpoint uses the Cloud Map FQDN so it resolves outside ECS; the DNS suffix is a CFN token
    // here, so assert only the known prefix.
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/ontology-engine/endpoint",
    });
  });
});

// The Dockerfile pins the base digest and runs `dnf upgrade --releasever=latest`,
// the only mechanism that pulls AL2023 security updates in past the pinned snapshot.
describe("ontology-engine Dockerfile CVE hygiene", () => {
  const dockerfile = fs.readFileSync(
    path.join(
      __dirname,
      "..",
      "..",
      "..",
      "packages",
      "ontology-engine",
      "Dockerfile",
    ),
    "utf8",
  );

  test("pins the base image to a digest, not a mutable tag", () => {
    const from = dockerfile.match(
      /^FROM .*amazonlinux:2023-minimal(@sha256:[a-f0-9]{64})?/m,
    );
    expect(from).not.toBeNull();
    // A digest pin (@sha256:...) must be present; a bare/:latest tag would let
    // the base float and silently reintroduce unpatched packages.
    expect(from?.[1]).toMatch(/@sha256:[a-f0-9]{64}/);
    expect(dockerfile).not.toMatch(/amazonlinux:2023-minimal\s*$/m);
  });

  test("runs dnf upgrade against the latest AL2023 release so OS security updates are applied", () => {
    // AL2023 locks dnf to the base image's repo snapshot; without
    // --releasever=latest a stale digest pin freezes the OS patch level.
    expect(dockerfile).toMatch(/dnf upgrade -y --releasever=latest/);
  });

  test("strips owlready2's unused Pellet reasoner (vulnerable bundled JARs)", () => {
    // We use HermiT only; Pellet's vendored jars (jena, log4j 2.19, httpclient
    // 4.2, xerces) carry CVEs and are dead weight. The build EMPTIES the pellet
    // dir but keeps the directory itself: owlready2's reasoning.py runs
    // os.listdir(<pkg>/pellet) at import time, so `rm -rf`-ing the whole dir
    // would make `import owlready2` raise FileNotFoundError and break HermiT too
    // (surfacing as REASONER_ERROR). An empty dir → os.listdir returns [].
    expect(dockerfile).toMatch(/pellet/);
    // Deletes the dir's contents (the vulnerable JARs) while keeping the dir.
    expect(dockerfile).toMatch(/find\b[^\n]*"?\$PELLET_DIR"?[^\n]*-delete/);
    // Must NOT remove the directory itself — that is the regression above.
    expect(dockerfile).not.toMatch(/rm -rf\b[^\n]*"?\$PELLET_DIR/);
    // And the build verifies owlready2 still imports after the strip.
    expect(dockerfile).toMatch(/import owlready2/);
  });

  test("never ships a pip with a vendored SBOM", () => {
    expectNoVendoredPipSbom(dockerfile);
  });
});

describe("OntologyStack — task size from context", () => {
  const taskSize = (context: Record<string, unknown> = {}) => {
    const defs = renderOntology({}, "TaskSize", context).findResources(
      "AWS::ECS::TaskDefinition",
    );
    const def = Object.values(defs)[0].Properties;
    return { cpu: def.Cpu, memory: def.Memory };
  };

  it("keeps the stock 8 vCPU / 32 GiB when nothing is set", () => {
    expect(taskSize()).toEqual({ cpu: "8192", memory: "32768" });
  });

  it("takes ontology_task_cpu and ontology_task_memory_mib, as strings or numbers", () => {
    expect(
      taskSize({ ontology_task_cpu: "2048", ontology_task_memory_mib: "8192" }),
    ).toEqual({ cpu: "2048", memory: "8192" });
    expect(
      taskSize({ ontology_task_cpu: 4096, ontology_task_memory_mib: 16384 }),
    ).toEqual({ cpu: "4096", memory: "16384" });
  });

  it("refuses a size Fargate does not offer, before any deployment", () => {
    expect(() => taskSize({ ontology_task_cpu: "3000" })).toThrow(
      /ontology_task_cpu .* must be one of 256, 512, 1024, 2048, 4096, 8192, 16384/,
    );
    expect(() =>
      taskSize({
        ontology_task_cpu: "2048",
        ontology_task_memory_mib: "32768",
      }),
    ).toThrow(
      /ontology_task_memory_mib .* must be between 4096 and 16384 MiB for 2048 CPU units/,
    );
    expect(() => taskSize({ ontology_task_memory_mib: "lots" })).toThrow(
      /ontology_task_memory_mib/,
    );
    // The stock memory does not fit a smaller CPU: both must be given.
    expect(() => taskSize({ ontology_task_cpu: "1024" })).toThrow(
      /must be between 2048 and 8192 MiB for 1024 CPU units/,
    );
  });
});
