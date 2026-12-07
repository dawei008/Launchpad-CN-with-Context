// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * Partition regression: what a China-partition (aws-cn, cn-northwest-1)
 * synthesis must look like.
 *
 * Two kinds of checks:
 *
 *  - In-process stack synthesis for the network stack, where the China rules
 *    are densest (endpoint names and the set of endpoints).
 *  - A whole-app synthesis in a child process, exactly as `cdk synth` runs it
 *    (`tsx bin/app.ts`). `bin/app.ts` reads SSM at module scope, so it cannot
 *    be imported here. The child gets NO AWS credentials and no
 *    instance-metadata access, so it makes no AWS call: the SSM read fails
 *    locally and the app takes its documented credentialless path.
 */

import * as fs from "fs";
import * as path from "path";
import * as cdk from "aws-cdk-lib";
import { Template } from "aws-cdk-lib/assertions";
import { NetworkStack } from "../lib/stacks/foundation/network-stack";
import {
  CHINA_REGION,
  flat,
  type Json,
  refusedSecurityGroupDescriptions,
  resourcesOfType,
  synthApp,
} from "./utils/synth-app";

const INFRA_DIR = path.resolve(__dirname, "..");

// ── helpers ────────────────────────────────────────────────────────────────

/** Run `fn` with CDK_DEFAULT_REGION set the way the CDK CLI sets it for a deploy. */
function withDeployRegion<T>(region: string, fn: () => T): T {
  const saved = process.env.CDK_DEFAULT_REGION;
  process.env.CDK_DEFAULT_REGION = region;
  try {
    return fn();
  } finally {
    if (saved === undefined) delete process.env.CDK_DEFAULT_REGION;
    else process.env.CDK_DEFAULT_REGION = saved;
  }
}

/** Sorted VPC endpoint service names of a template, by endpoint type. */
function endpointServices(template: Json): {
  interface: string[];
  gateway: string[];
} {
  const out = { interface: [] as string[], gateway: [] as string[] };
  for (const resource of Object.values<Json>(template.Resources ?? {})) {
    if (resource.Type !== "AWS::EC2::VPCEndpoint") continue;
    const name = flat(resource.Properties.ServiceName);
    if (resource.Properties.VpcEndpointType === "Interface") {
      out.interface.push(name);
    } else {
      out.gateway.push(name);
    }
  }
  out.interface.sort();
  out.gateway.sort();
  return out;
}

/**
 * The interface endpoints of the deployment:
 * no endpoint for a service Ningxia lacks (bedrock-runtime, datazone,
 * neptune-graph, neptune-graph-data, aoss, aoss-data), the `execute-api`
 * endpoint the PRIVATE REST API is called through, and the `cn.` prefix
 * exactly where `describe-vpc-endpoint-services` reports it.
 */
const CHINA_INTERFACE_SERVICE_NAMES = [
  "cn.com.amazonaws.${AWS::Region}.athena",
  "cn.com.amazonaws.${AWS::Region}.ecr.api",
  "cn.com.amazonaws.${AWS::Region}.ecr.dkr",
  "cn.com.amazonaws.${AWS::Region}.execute-api",
  "cn.com.amazonaws.${AWS::Region}.lambda",
  "cn.com.amazonaws.${AWS::Region}.sqs",
  "cn.com.amazonaws.${AWS::Region}.states",
  "cn.com.amazonaws.${AWS::Region}.sts",
  "com.amazonaws.${AWS::Region}.bedrock-agentcore",
  "com.amazonaws.${AWS::Region}.ecs",
  "com.amazonaws.${AWS::Region}.events",
  "com.amazonaws.${AWS::Region}.glue",
  "com.amazonaws.${AWS::Region}.logs",
  "com.amazonaws.${AWS::Region}.secretsmanager",
  "com.amazonaws.${AWS::Region}.ssm",
];

const GATEWAY_SERVICE_NAMES = [
  "com.amazonaws.${AWS::Region}.dynamodb",
  "com.amazonaws.${AWS::Region}.s3",
];

// ── network stack, in process ──────────────────────────────────────────────

describe("partition regression — network stack", () => {
  const networkTemplate = (
    region: string,
    context: Record<string, string> = {},
    props?: cdk.StackProps,
  ): { stack: NetworkStack; template: Json } =>
    withDeployRegion(region, () => {
      const stack = new NetworkStack(
        new cdk.App({ context }),
        "Network",
        props,
      );
      return { stack, template: Template.fromStack(stack).toJSON() };
    });

  it("China: creates exactly the endpoints Ningxia offers, with Ningxia's names", () => {
    const { template } = networkTemplate(CHINA_REGION);
    expect(endpointServices(template)).toEqual({
      interface: CHINA_INTERFACE_SERVICE_NAMES,
      gateway: GATEWAY_SERVICE_NAMES,
    });
  });

  it("China: a stack with a concrete environment gets the same names, spelled out", () => {
    const { template } = networkTemplate(
      "cn-north-1",
      {},
      {
        env: { account: "123456789012", region: CHINA_REGION },
      },
    );
    const names = endpointServices(template);
    expect(names.interface).toEqual(
      CHINA_INTERFACE_SERVICE_NAMES.map((n) =>
        n.replace("${AWS::Region}", CHINA_REGION),
      ).sort(),
    );
  });

  it("China: no context key brings back the endpoint of a service the partition lacks", () => {
    const { template } = networkTemplate(CHINA_REGION, {
      llm_provider: "bedrock",
      guardrails_enabled: "true",
      metadata_store_backend: "datazone",
      vector_store: "aoss",
      neptune_analytics_endpoints: "true",
    });
    expect(endpointServices(template).interface).toEqual(
      CHINA_INTERFACE_SERVICE_NAMES,
    );
  });

  it("China: the execute-api endpoint has private DNS on and its ID is exposed", () => {
    const { stack, template } = networkTemplate(CHINA_REGION);
    const endpoints = Object.entries<Json>(template.Resources).filter(
      ([, r]) =>
        r.Type === "AWS::EC2::VPCEndpoint" &&
        flat(r.Properties.ServiceName).endsWith(".execute-api"),
    );
    expect(endpoints).toHaveLength(1);
    expect(endpoints[0][1].Properties.PrivateDnsEnabled).toBe(true);
    expect(stack.resolve(stack.executeApiVpcEndpointId)).toEqual({
      Ref: endpoints[0][0],
    });
  });

  it("an imported VPC with a PRIVATE API must name its execute-api endpoint", () => {
    // The rest of what describes an imported VPC (network-stack.ts).
    const described = {
      vpc_id: "vpc-0abc123",
      vpc_cidr_block: "10.60.0.0/16",
      vpc_azs: `${CHINA_REGION}a,${CHINA_REGION}b`,
      vpc_public_subnet_ids:
        "subnet-0a00000000000001a,subnet-0b00000000000001b",
      vpc_private_subnet_ids:
        "subnet-0a00000000000002a,subnet-0b00000000000002b",
    };
    const imported = (context: Record<string, string>) =>
      withDeployRegion(
        CHINA_REGION,
        () =>
          new NetworkStack(
            new cdk.App({ context: { ...described, ...context } }),
            "Network",
          ),
      );
    expect(() => imported({})).toThrow(/requires execute_api_vpc_endpoint_id/);
    expect(() =>
      imported({ execute_api_vpc_endpoint_id: "not-an-endpoint" }),
    ).toThrow(/must be a VPC endpoint ID/);
    expect(
      imported({ execute_api_vpc_endpoint_id: "vpce-0123456789abcdef0" })
        .executeApiVpcEndpointId,
    ).toBe("vpce-0123456789abcdef0");
  });

  it("a created VPC refuses execute_api_vpc_endpoint_id", () => {
    expect(() =>
      networkTemplate(CHINA_REGION, {
        execute_api_vpc_endpoint_id: "vpce-0123456789abcdef0",
      }),
    ).toThrow(/only applies with vpc_id/);
  });
});

// ── whole app, child process ───────────────────────────────────────────────

/**
 * `amazonaws.com` strings a China template may still contain:
 *  - IAM service principals and service names in policy conditions
 *    (`lambda.amazonaws.com`, `athena.amazonaws.com`): identifiers, not hosts.
 *    CDK writes the `<service>.amazonaws.com` form in every partition.
 *  - Example URLs inside the OpenAPI document the API stack embeds.
 */
const ALLOWED_AMAZONAWS = [
  /^[a-z0-9-]+\.amazonaws\.com$/, // "<service>.amazonaws.com"
  /^[a-z0-9-]+\.s3\.amazonaws\.com\/[\w./-]+$/, // OpenAPI example object URLs
];

/** Every `amazonaws.com` token in a template that is not allowed in aws-cn. */
function unexpectedAmazonawsHosts(template: Json): string[] {
  const text = JSON.stringify(template);
  const found = text.match(/[A-Za-z0-9.*_-]*amazonaws\.com(?!\.cn)[\w./-]*/g);
  return (found ?? []).filter((token) => {
    if (ALLOWED_AMAZONAWS.some((allowed) => allowed.test(token))) return false;
    return true;
  });
}

describe("partition regression — whole app", () => {
  let china: Record<string, Json>;

  beforeAll(() => {
    // The defaults: no context at all.
    china = synthApp(CHINA_REGION);
  }, 600_000);

  const all = (templates: Record<string, Json>, type: string): Json[] =>
    Object.values(templates).flatMap((t) => resourcesOfType(t, type));

  /** The app: sixteen stacks. */
  const STACKS = [
    "api",
    "auth",
    "authnz",
    "data-layer",
    "eni-warm",
    "identity",
    "mcp",
    "metric-service",
    "namespace",
    "network",
    "ontology",
    "serve",
    "sources",
    "storage",
    "vkg",
    "web",
  ].map((name) => `coa-dev-${name}`);

  it("China: synthesizes its sixteen stacks", () => {
    // No Bedrock Guardrails stack; the identity stack holds the identity
    // provider and the entry. The stack named `-web` only deploys the entry's
    // public files into the entry's bucket.
    expect(Object.keys(china).sort()).toEqual(STACKS);
  });

  it("China: every security group and rule is described in characters EC2 accepts", () => {
    // The stack that creates its own VPC has the endpoints' security group
    // and the NAT; the app handed its VPC is read in imported-vpc-app.test.ts.
    expect(refusedSecurityGroupDescriptions(china)).toEqual([]);
  });

  it("the check on descriptions sees what EC2 refuses", () => {
    const group = (properties: Json): Json => ({
      Type: "AWS::EC2::SecurityGroup",
      Properties: properties,
    });
    const refused = refusedSecurityGroupDescriptions({
      stack: {
        Resources: {
          Fine: group({
            GroupDescription: "Hosts (a-b): no inbound rule, 443/tcp & DNS",
            SecurityGroupIngress: [
              { CidrIp: "10.0.0.0/16", Description: "HTTPS & DNS from inside" },
              { CidrIp: { Ref: "Cidr" }, Description: { Ref: "Text" } },
            ],
          }),
          Apostrophe: group({
            GroupDescription: "ok",
            SecurityGroupIngress: [
              {
                CidrIp: "10.0.0.0/16",
                Description: "HTTPS from the VPC's own range",
              },
            ],
          }),
          Pair: {
            Type: "AWS::EC2::SecurityGroupIngress",
            Properties: {
              SourceSecurityGroupId: "sg-1",
              Description: "HTTPS & DNS from the other group",
            },
          },
          Long: group({ GroupDescription: "x".repeat(256) }),
        },
      },
    });
    expect(refused).toEqual([
      "stack/Apostrophe SecurityGroupIngress[0].Description: HTTPS from the VPC's own range",
      "stack/Pair Description: HTTPS & DNS from the other group",
      `stack/Long GroupDescription: ${"x".repeat(256)}`,
    ]);
  });

  it("China: no stack is placed in us-east-1 (no edge-waf stack)", () => {
    expect(Object.keys(china).filter((name) => /edge-waf/.test(name))).toEqual(
      [],
    );
  });

  it("China: no template contains a hard-coded commercial-partition ARN", () => {
    const offenders = Object.entries(china)
      .filter(([, template]) => JSON.stringify(template).includes("arn:aws:"))
      .map(([name]) => name);
    expect(offenders).toEqual([]);
  });

  it("China: the only amazonaws.com strings left are service principals and API examples", () => {
    const leftovers = Object.entries(china).flatMap(([name, template]) =>
      unexpectedAmazonawsHosts(template).map((token) => `${name}: ${token}`),
    );
    expect(leftovers).toEqual([]);
  });

  it("China: hand-built ARNs carry AWS::Partition", () => {
    const serve = JSON.stringify(china["coa-dev-serve"]);
    // (No Bedrock ARN: the models are served by the gateway.)
    expect(serve).toContain('"arn:",{"Ref":"AWS::Partition"},":ssm:');
    expect(serve).not.toContain(":bedrock:");
    const sources = JSON.stringify(china["coa-dev-sources"]);
    expect(sources).toContain('"arn:",{"Ref":"AWS::Partition"},":glue:');
  });

  it("China: the API Gateway integration URIs carry AWS::Partition", () => {
    const body = JSON.stringify(
      resourcesOfType(china["coa-dev-api"], "AWS::ApiGateway::RestApi")[0]
        .Properties.Body,
    );
    expect(body).toContain('"arn:",{"Ref":"AWS::Partition"},":apigateway:');
    expect(body).not.toContain("arn:aws:apigateway");
  });

  it("China: KMS ViaService conditions use the partition's DNS suffix", () => {
    const sources = JSON.stringify(china["coa-dev-sources"]);
    expect(sources).toContain(
      '"kms:ViaService":{"Fn::Join":["",["secretsmanager.*.",{"Ref":"AWS::URLSuffix"}]]}',
    );
  });

  it("China: the REST API is PRIVATE, behind the network stack's execute-api endpoint", () => {
    const apis = all(china, "AWS::ApiGateway::RestApi");
    expect(apis).toHaveLength(1);
    const endpointId = {
      "Fn::ImportValue": expect.stringMatching(
        /^coa-dev-network:ExportsOutputRefVpcExecuteApiEndpoint/,
      ),
    };
    expect(apis[0].Properties.EndpointConfiguration).toEqual({
      Types: ["PRIVATE"],
      VpcEndpointIds: [endpointId],
    });
    const deny = apis[0].Properties.Policy.Statement.filter(
      (s: Json) => s.Effect === "Deny",
    );
    // Calls that do not arrive through the endpoint, and (with the entry in
    // front) every principal but the entry's role.
    expect(deny).toEqual([
      expect.objectContaining({
        Action: "execute-api:Invoke",
        Condition: { StringNotEquals: { "aws:SourceVpce": endpointId } },
      }),
      expect.objectContaining({
        Action: "execute-api:Invoke",
        Condition: {
          ArnNotEquals: {
            "aws:PrincipalArn": {
              "Fn::ImportValue": expect.stringMatching(
                /^coa-dev-identity:.*EntryTaskDefTaskRole.*Arn/,
              ),
            },
          },
        },
      }),
    ]);
  });

  it("China: no Lambda event source mapping carries tags; other resources still do", () => {
    const mappings = all(china, "AWS::Lambda::EventSourceMapping");
    expect(mappings.length).toBeGreaterThanOrEqual(9);
    for (const mapping of mappings) {
      expect(mapping.Properties.Tags).toBeUndefined();
    }
    const functions = all(china, "AWS::Lambda::Function").filter(
      (fn) => fn.Properties.Tags,
    );
    expect(functions.length).toBeGreaterThan(0);
    expect(functions[0].Properties.Tags).toEqual(
      expect.arrayContaining([{ Key: "Environment", Value: "dev" }]),
    );
  });

  it("China: the Neptune instance class is one Ningxia offers", () => {
    const instances = all(china, "AWS::Neptune::DBInstance");
    expect(instances).toHaveLength(1);
    expect(instances[0].Properties.DBInstanceClass).toBe("db.r7g.large");
  });

  it("China: both AgentCore runtimes run on platform version V2", () => {
    const runtimes = all(china, "AWS::BedrockAgentCore::Runtime");
    expect(runtimes).toHaveLength(2);
    for (const runtime of runtimes) {
      expect(runtime.Properties.PlatformVersion).toBe("V2");
    }
    expect(
      resourcesOfType(china["coa-dev-serve"], "AWS::BedrockAgentCore::Runtime"),
    ).toHaveLength(1);
    expect(
      resourcesOfType(china["coa-dev-mcp"], "AWS::BedrockAgentCore::Runtime"),
    ).toHaveLength(1);
  });

  it("China: the authnz seeding custom resources do not install the AWS SDK at execution time", () => {
    const seeds = resourcesOfType(china["coa-dev-authnz"], "Custom::AWS");
    expect(seeds.length).toBeGreaterThanOrEqual(2);
    for (const seed of seeds) {
      expect(String(seed.Properties.InstallLatestAwsSdk)).toBe("false");
    }
  });

  /** `stack/logicalId=value` for every custom resource that carries InstallLatestAwsSdk. */
  const sdkInstallFlags = (templates: Record<string, Json>): string[] =>
    Object.entries(templates)
      .flatMap(([name, template]) =>
        Object.entries<Json>(template.Resources ?? {})
          .filter(
            ([, r]) =>
              r.Type.startsWith("Custom::") &&
              "InstallLatestAwsSdk" in (r.Properties ?? {}),
          )
          .map(
            ([id, r]) =>
              `${name}/${id}=${String(r.Properties.InstallLatestAwsSdk)}`,
          ),
      )
      .sort();

  it("China: every custom resource that carries InstallLatestAwsSdk has it false", () => {
    // Not a hand-picked list: any custom resource with the property, in any stack.
    // A run-time `npm install` that stalls in a Lambda outlives the invocation, and
    // CloudFormation then waits for an answer that never comes.
    const flags = sdkInstallFlags(china);
    expect(flags.length).toBeGreaterThanOrEqual(9);
    expect(flags.filter((flag) => !flag.endsWith("=false"))).toEqual([]);
    // The one created by an EventBridge log-group target (ontology) is among them.
    expect(all(china, "Custom::CloudwatchLogResourcePolicy")).toHaveLength(1);
  });

  it("China: VPC endpoints are named for Ningxia and skip absent services", () => {
    const names = endpointServices(china["coa-dev-network"]);
    expect(names.gateway).toEqual(GATEWAY_SERVICE_NAMES);
    expect(names.interface).toEqual(CHINA_INTERFACE_SERVICE_NAMES);
  });
});

// ── bin/app.ts, by source ──────────────────────────────────────────────────

describe("partition regression — bin/app.ts gates", () => {
  const source = fs.readFileSync(path.join(INFRA_DIR, "bin", "app.ts"), "utf8");

  it("reads the deploy region through the switches module only", () => {
    expect(source).not.toMatch(/process\.env\.CDK_DEFAULT_REGION/);
  });
});
