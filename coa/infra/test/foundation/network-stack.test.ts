// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Modified from the upstream original. See NOTICE at the repository root.

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { Annotations, Template, Match } from "aws-cdk-lib/assertions";
import {
  NetworkStack,
  validateVpcCidr,
} from "../../lib/stacks/foundation/network-stack";

// A VPC the stack is handed by ID: every key the deploy scripts pass for one.
// The two subnet lists are in the order of the Availability Zones.
const PUBLIC_SUBNETS = ["subnet-0a00000000000001a", "subnet-0b00000000000001b"];
const PRIVATE_SUBNETS = [
  "subnet-0a00000000000002a",
  "subnet-0b00000000000002b",
];
const ZONES = ["cn-northwest-1a", "cn-northwest-1b"];
const IMPORTED_VPC = {
  vpc_id: "vpc-0abc123",
  vpc_cidr_block: "10.60.0.0/16",
  vpc_azs: ZONES.join(","),
  vpc_public_subnet_ids: PUBLIC_SUBNETS.join(","),
  vpc_private_subnet_ids: PRIVATE_SUBNETS.join(","),
  execute_api_vpc_endpoint_id: "vpce-0abc123def4567890",
};

/** Resource types that make or change a network: none belongs in an imported VPC. */
const NETWORK_RESOURCE_TYPES = [
  "AWS::EC2::VPC",
  "AWS::EC2::Subnet",
  "AWS::EC2::RouteTable",
  "AWS::EC2::SubnetRouteTableAssociation",
  "AWS::EC2::Route",
  "AWS::EC2::NatGateway",
  "AWS::EC2::EIP",
  "AWS::EC2::InternetGateway",
  "AWS::EC2::VPCGatewayAttachment",
  "AWS::EC2::VPCEndpoint",
];

function buildStack(context: Record<string, string> = {}): Template {
  const app = new cdk.App({ context });
  const stack = new NetworkStack(app, "TestNetwork");
  return Template.fromStack(stack);
}

/** Egress rules of the Glue-connector security group. */
function connectorEgress(template: Template): any[] {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  const connector = (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith(
      "Glue Connection / Athena connector",
    ),
  );
  expect(connector).toBeDefined();
  return connector.Properties.SecurityGroupEgress ?? [];
}

/** Egress rules of the shared Lambda security group. */
function lambdaEgress(template: Template): any[] {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  const lambda = (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith("Lambda functions"),
  );
  expect(lambda).toBeDefined();
  return lambda.Properties.SecurityGroupEgress ?? [];
}

/** Egress rules dedicated to direct-discovery Snowflake OCSP. */
function discoveryOcspEgress(template: Template): any[] {
  const sgs = template.findResources("AWS::EC2::SecurityGroup");
  const discovery = (Object.values(sgs) as any[]).find((sg) =>
    (sg.Properties.GroupDescription as string).startsWith(
      "Snowflake discovery OCSP",
    ),
  );
  expect(discovery).toBeDefined();
  return discovery.Properties.SecurityGroupEgress ?? [];
}

function buildNetwork(context: Record<string, string> = {}): NetworkStack {
  return new NetworkStack(new cdk.App({ context }), "TestNetwork");
}

/** IMPORTED_VPC without one key. */
function importedWithout(
  key: keyof typeof IMPORTED_VPC,
): Record<string, string> {
  const { [key]: _dropped, ...rest } = IMPORTED_VPC;
  return rest;
}

describe("NetworkStack", () => {
  describe("VPC", () => {
    it("creates a VPC with public and private subnets", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::VPC", {});
      // 2 AZs x 2 subnet types = 4 subnets
      template.resourceCountIs("AWS::EC2::Subnet", 4);
    });

    it("creates exactly one NAT gateway", () => {
      const template = buildStack();
      template.resourceCountIs("AWS::EC2::NatGateway", 1);
    });

    it("publishes the NAT gateway's public address as a /32, and allocates nothing for it", () => {
      const template = buildStack();
      // The one Elastic IP is the NAT gateway's own; the output only reads it.
      const eips = Object.keys(template.findResources("AWS::EC2::EIP"));
      expect(eips).toHaveLength(1);
      const nat = Object.values(
        template.findResources("AWS::EC2::NatGateway"),
      )[0] as any;
      expect(nat.Properties.AllocationId).toEqual({
        "Fn::GetAtt": [eips[0], "AllocationId"],
      });
      expect(template.toJSON().Outputs.NatEgressCidr.Value).toEqual({
        "Fn::Join": ["", [{ "Fn::GetAtt": [eips[0], "PublicIp"] }, "/32"]],
      });
    });

    it("an imported VPC has no such output: its NAT is somebody else's", () => {
      const template = buildStack(IMPORTED_VPC);
      expect(template.toJSON().Outputs).not.toHaveProperty("NatEgressCidr");
    });

    it("keeps the CDK default CIDR when vpc_cidr is unset", () => {
      // Existing deployments must see no diff.
      buildStack().hasResourceProperties("AWS::EC2::VPC", {
        CidrBlock: "10.0.0.0/16",
      });
    });

    it("builds the VPC and its subnets on vpc_cidr when set", () => {
      const template = buildStack({ vpc_cidr: "10.40.0.0/16" });
      template.hasResourceProperties("AWS::EC2::VPC", {
        CidrBlock: "10.40.0.0/16",
      });
      const subnets = Object.values(
        template.findResources("AWS::EC2::Subnet"),
      ).map((r: any) => r.Properties.CidrBlock);
      expect(subnets).toHaveLength(4);
      for (const cidr of subnets) {
        expect(cidr).toMatch(/^10\.40\.\d+\.0\/24$/);
      }
    });

    it("refuses vpc_cidr together with vpc_id", () => {
      expect(() =>
        buildStack({ ...IMPORTED_VPC, vpc_cidr: "10.40.0.0/16" }),
      ).toThrow(/mutually exclusive/);
    });

    it("refuses a vpc_cidr overlapping the peered network", () => {
      expect(() =>
        buildStack({
          vpc_cidr: "10.20.0.0/16",
          jdbc_peer_vpc_id: "vpc-0peer",
          jdbc_peer_cidrs: "10.20.0.0/16",
        }),
      ).toThrow(/overlaps peer network 10\.20\.0\.0\/16/);
    });

    it("uses the supplied execute-api endpoint when importing a VPC", () => {
      expect(buildNetwork(IMPORTED_VPC).executeApiVpcEndpointId).toBe(
        "vpce-0abc123def4567890",
      );
    });

    it("fails synth when an imported VPC has no execute_api_vpc_endpoint_id", () => {
      expect(() =>
        buildStack(importedWithout("execute_api_vpc_endpoint_id")),
      ).toThrow(
        /vpc_id \(SCL_VPC_ID\) requires execute_api_vpc_endpoint_id \(SCL_EXECUTE_API_VPC_ENDPOINT_ID\)/,
      );
    });

    it.each([
      ["the wrong prefix", "vpc-0abc123def4567890"],
      ["7 hex characters", "vpce-1a2b3c4"],
      ["18 hex characters", "vpce-0abc123def45678901"],
      ["uppercase hex", "vpce-0ABC123DEF4567890"],
      ["an inner space", "vpce-0abc123 def4567890"],
    ])("fails synth when execute_api_vpc_endpoint_id has %s", (_case, id) => {
      expect(() =>
        buildStack({ ...IMPORTED_VPC, execute_api_vpc_endpoint_id: id }),
      ).toThrow(
        /execute_api_vpc_endpoint_id must be a VPC endpoint ID \(vpce-\.\.\.\)/,
      );
    });

    it.each([
      ["8 hex characters (older IDs)", "vpce-1a2b3c4d", "vpce-1a2b3c4d"],
      ["17 hex characters", "vpce-0abc123def4567890", "vpce-0abc123def4567890"],
      ["surrounding whitespace, trimmed", " vpce-1a2b3c4d ", "vpce-1a2b3c4d"],
    ])(
      "accepts an execute_api_vpc_endpoint_id with %s",
      (_case, id, expected) => {
        const stack = buildNetwork({
          ...IMPORTED_VPC,
          execute_api_vpc_endpoint_id: id,
        });
        expect(stack.executeApiVpcEndpointId).toBe(expected);
      },
    );

    it("fails synth when execute_api_vpc_endpoint_id is set without vpc_id", () => {
      expect(() =>
        buildStack({ execute_api_vpc_endpoint_id: "vpce-0abc123def4567890" }),
      ).toThrow(/execute_api_vpc_endpoint_id .* only applies with vpc_id/);
    });
  });

  describe("an imported VPC (vpc_id)", () => {
    it("creates nothing that makes or changes a network", () => {
      const template = buildStack(IMPORTED_VPC);
      for (const type of NETWORK_RESOURCE_TYPES) {
        template.resourceCountIs(type, 0);
      }
    });

    it("puts its security groups and the service namespace in that VPC", () => {
      const template = buildStack(IMPORTED_VPC);
      const groups = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ) as any[];
      expect(groups.length).toBeGreaterThanOrEqual(8);
      for (const group of groups) {
        expect(group.Properties.VpcId).toBe("vpc-0abc123");
      }
      template.hasResourceProperties(
        "AWS::ServiceDiscovery::PrivateDnsNamespace",
        { Vpc: "vpc-0abc123" },
      );
    });

    it("publishes the VPC's ID as the output and the parameter, and no NAT address", () => {
      const template = buildStack({
        ...IMPORTED_VPC,
        resource_prefix: "scl",
        env: "beta",
      });
      const outputs = template.toJSON().Outputs;
      expect(outputs.VpcId.Value).toBe("vpc-0abc123");
      expect(outputs).not.toHaveProperty("NatEgressCidr");
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Name: "/scl/beta/network/vpc-id",
        Value: "vpc-0abc123",
      });
    });

    it("hands the other stacks the named subnets, zones and CIDR", () => {
      const { vpc } = buildNetwork(IMPORTED_VPC);
      expect(
        vpc.selectSubnets({ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS })
          .subnetIds,
      ).toEqual(PRIVATE_SUBNETS);
      expect(vpc.publicSubnets.map((s) => s.subnetId)).toEqual(PUBLIC_SUBNETS);
      expect(vpc.publicSubnets.map((s) => s.availabilityZone)).toEqual(ZONES);
      expect(vpc.privateSubnets.map((s) => s.availabilityZone)).toEqual(ZONES);
      expect(vpc.isolatedSubnets).toEqual([]);
      expect(vpc.availabilityZones).toEqual(ZONES);
      expect(vpc.vpcCidrBlock).toBe("10.60.0.0/16");
    });

    it("uses the named CIDR where a rule admits the VPC", () => {
      const template = buildStack({ ...IMPORTED_VPC, graph_sources: "on" });
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "Graph source SPARQL endpoint egress security group",
        SecurityGroupEgress: [
          Match.objectLike({ CidrIp: "10.60.0.0/16", FromPort: 8182 }),
        ],
      });
    });

    describe("needs no account, region or lookup at synth", () => {
      const saved = { ...process.env };
      afterEach(() => {
        process.env = { ...saved };
      });

      it.each([
        ["without credentials", undefined],
        ["with the CLI's account and region", "123456789012"],
      ])("stays environment-agnostic %s", (_case, account) => {
        delete process.env.CDK_DEFAULT_ACCOUNT;
        delete process.env.CDK_DEFAULT_REGION;
        if (account) {
          process.env.CDK_DEFAULT_ACCOUNT = account;
          process.env.CDK_DEFAULT_REGION = "cn-north-1";
        }
        const app = new cdk.App({ context: IMPORTED_VPC });
        const stack = new NetworkStack(app, "TestNetwork");
        expect(cdk.Token.isUnresolved(stack.account)).toBe(true);
        expect(cdk.Token.isUnresolved(stack.region)).toBe(true);
        // A lookup would leave a request for missing context in the assembly.
        expect(app.synth().manifest.missing ?? []).toEqual([]);
      });

      it("stays environment-agnostic without vpc_id", () => {
        process.env.CDK_DEFAULT_ACCOUNT = "123456789012";
        const stack = new NetworkStack(new cdk.App(), "TestNetwork");
        expect(cdk.Token.isUnresolved(stack.account)).toBe(true);
      });
    });

    it("warns about nothing: no subnet's route table is read", () => {
      const stack = buildNetwork(IMPORTED_VPC);
      expect(
        Annotations.fromStack(stack).findWarning("*", Match.anyValue()),
      ).toEqual([]);
    });

    it.each([
      ["vpc_cidr_block", "SCL_VPC_CIDR_BLOCK"],
      ["vpc_azs", "SCL_VPC_AZS"],
      ["vpc_public_subnet_ids", "SCL_VPC_PUBLIC_SUBNET_IDS"],
      ["vpc_private_subnet_ids", "SCL_VPC_PRIVATE_SUBNET_IDS"],
      ["execute_api_vpc_endpoint_id", "SCL_EXECUTE_API_VPC_ENDPOINT_ID"],
    ] as const)("fails synth without %s, naming %s", (key, variable) => {
      let message = "";
      try {
        buildStack(importedWithout(key));
      } catch (error) {
        message = (error as Error).message;
      }
      expect(message).toContain(
        `vpc_id (SCL_VPC_ID) requires ${key} (${variable})`,
      );
      // Only what is missing is named.
      expect(message.match(/SCL_VPC_[A-Z_]+|SCL_EXECUTE_[A-Z_]+/g)).toEqual([
        "SCL_VPC_ID",
        variable,
      ]);
    });

    it("names every missing key at once", () => {
      expect(() => buildStack({ vpc_id: "vpc-0abc123" })).toThrow(
        "vpc_id (SCL_VPC_ID) requires vpc_cidr_block (SCL_VPC_CIDR_BLOCK), vpc_azs (SCL_VPC_AZS), " +
          "vpc_public_subnet_ids (SCL_VPC_PUBLIC_SUBNET_IDS), vpc_private_subnet_ids (SCL_VPC_PRIVATE_SUBNET_IDS), " +
          "execute_api_vpc_endpoint_id (SCL_EXECUTE_API_VPC_ENDPOINT_ID)",
      );
    });

    it("treats an empty value as missing", () => {
      expect(() => buildStack({ ...IMPORTED_VPC, vpc_azs: " " })).toThrow(
        /requires vpc_azs \(SCL_VPC_AZS\)/,
      );
    });

    it.each([
      [
        "one zone",
        { vpc_azs: "cn-northwest-1a" },
        /vpc_azs \(SCL_VPC_AZS\) must name two different Availability Zones/,
      ],
      [
        "the same zone twice",
        { vpc_azs: "cn-northwest-1a,cn-northwest-1a" },
        /vpc_azs \(SCL_VPC_AZS\) must name two different Availability Zones/,
      ],
      [
        "three zones",
        { vpc_azs: "cn-northwest-1a,cn-northwest-1b,cn-northwest-1c" },
        /vpc_azs \(SCL_VPC_AZS\) must name two different Availability Zones/,
      ],
      [
        "one public subnet",
        { vpc_public_subnet_ids: PUBLIC_SUBNETS[0] },
        /vpc_public_subnet_ids \(SCL_VPC_PUBLIC_SUBNET_IDS\) must name two different subnets/,
      ],
      [
        "three private subnets",
        {
          vpc_private_subnet_ids: [
            ...PRIVATE_SUBNETS,
            PUBLIC_SUBNETS[0],
          ].join(),
        },
        /vpc_private_subnet_ids \(SCL_VPC_PRIVATE_SUBNET_IDS\) must name two different subnets/,
      ],
      [
        "a private subnet that is not a subnet ID",
        { vpc_private_subnet_ids: `${PRIVATE_SUBNETS[0]},cn-northwest-1b` },
        /vpc_private_subnet_ids \(SCL_VPC_PRIVATE_SUBNET_IDS\) must name two different subnets.*got "cn-northwest-1b"/,
      ],
      [
        "a subnet named as both public and private",
        {
          vpc_private_subnet_ids: `${PRIVATE_SUBNETS[0]},${PUBLIC_SUBNETS[1]}`,
        },
        /subnet-0b00000000000001b is named in both vpc_public_subnet_ids and vpc_private_subnet_ids/,
      ],
      [
        "a CIDR that is not one",
        { vpc_cidr_block: "10.60.0.0" },
        /vpc_cidr_block \(SCL_VPC_CIDR_BLOCK\).*is not an IPv4 CIDR/,
      ],
      [
        "a route table that is not a route table ID",
        { vpc_private_route_table_ids: "subnet-0a00000000000002a" },
        /vpc_private_route_table_ids \(SCL_VPC_PRIVATE_ROUTE_TABLE_IDS\) must name route tables.*got "subnet-0a00000000000002a"/,
      ],
    ])("fails synth with %s", (_case, override, expected) => {
      expect(() => buildStack({ ...IMPORTED_VPC, ...override })).toThrow(
        expected,
      );
    });

    it.each([
      ["vpc_cidr_block", "SCL_VPC_CIDR_BLOCK"],
      ["vpc_azs", "SCL_VPC_AZS"],
      ["vpc_public_subnet_ids", "SCL_VPC_PUBLIC_SUBNET_IDS"],
      ["vpc_private_subnet_ids", "SCL_VPC_PRIVATE_SUBNET_IDS"],
      ["vpc_private_route_table_ids", "SCL_VPC_PRIVATE_ROUTE_TABLE_IDS"],
      ["execute_api_vpc_endpoint_id", "SCL_EXECUTE_API_VPC_ENDPOINT_ID"],
    ])(
      "fails synth when %s is set without vpc_id, rather than create a VPC",
      (key, variable) => {
        expect(() => buildStack({ [key]: "anything" })).toThrow(
          `${key} (${variable}) only applies with vpc_id (SCL_VPC_ID)`,
        );
      },
    );
  });

  describe("VPC Endpoints", () => {
    it("creates S3 and DynamoDB gateway endpoints", () => {
      const template = buildStack();
      const endpoints = template.findResources("AWS::EC2::VPCEndpoint");
      // Gateway endpoints have ServiceName as Fn::Sub object
      const serviceNames = Object.values(endpoints).map((e: any) =>
        JSON.stringify(e.Properties.ServiceName),
      );
      expect(serviceNames.some((s) => s.includes("s3"))).toBe(true);
      expect(serviceNames.some((s) => s.includes("dynamodb"))).toBe(true);
    });

    it("creates Bedrock AgentCore, CloudWatch Logs, ECR API, and ECR Docker interface endpoints", () => {
      const template = buildStack();
      const endpoints = template.findResources("AWS::EC2::VPCEndpoint");
      const serviceNames = Object.values(endpoints).map((e: any) =>
        JSON.stringify(e.Properties.ServiceName),
      );
      expect(serviceNames.some((s) => s.includes("bedrock-agentcore"))).toBe(
        true,
      );
      expect(serviceNames.some((s) => s.includes("logs"))).toBe(true);
      expect(serviceNames.some((s) => s.includes("ecr.api"))).toBe(true);
      expect(serviceNames.some((s) => s.includes("ecr.dkr"))).toBe(true);
    });

    it("creates the additional AWS API interface endpoints for scoped egress", () => {
      const template = buildStack();
      const endpoints = template.findResources("AWS::EC2::VPCEndpoint");
      const serviceNames = Object.values(endpoints).map((e: any) =>
        JSON.stringify(e.Properties.ServiceName),
      );
      for (const fragment of [
        ".sts",
        ".events",
        ".sqs",
        ".states",
        ".athena",
        ".glue",
        ".lambda",
        ".ecs",
        ".execute-api",
      ]) {
        expect(serviceNames.some((s) => s.includes(fragment))).toBe(true);
      }
    });

    it("creates exactly the interface endpoints of the services the deployment calls", () => {
      const template = buildStack();
      const shortNames = Object.values(
        template.findResources("AWS::EC2::VPCEndpoint", {
          Properties: { VpcEndpointType: "Interface" },
        }),
      )
        .map((e: any) => {
          // { "Fn::Join": ["", ["<prefix>.", { Ref: "AWS::Region" }, ".<service>"]] }
          const parts: unknown[] = e.Properties.ServiceName["Fn::Join"][1];
          return String(parts[parts.length - 1]).replace(/^\./, "");
        })
        .sort();
      expect(shortNames).toEqual(
        [
          "athena",
          "bedrock-agentcore",
          "ecr.api",
          "ecr.dkr",
          "ecs",
          "events",
          "execute-api",
          "glue",
          "lambda",
          "logs",
          "secretsmanager",
          "sqs",
          "ssm",
          "states",
          "sts",
        ].sort(),
      );
    });

    it("exposes the ID of the execute-api endpoint it creates", () => {
      const stack = new NetworkStack(new cdk.App(), "TestNetwork");
      const template = Template.fromStack(stack);
      const [endpointId] = Object.entries(
        template.findResources("AWS::EC2::VPCEndpoint"),
      )
        .filter(([, e]: [string, any]) =>
          JSON.stringify(e.Properties.ServiceName).includes(".execute-api"),
        )
        .map(([id]) => id);
      expect(endpointId).toBeDefined();
      expect(stack.resolve(stack.executeApiVpcEndpointId)).toEqual({
        Ref: endpointId,
      });
    });

    it("does not create VPC endpoints when importing an existing VPC", () => {
      const template = buildStack(IMPORTED_VPC);
      template.resourceCountIs("AWS::EC2::VPCEndpoint", 0);
    });
  });

  describe("Security Groups", () => {
    it("creates Neptune SG with correct description", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "Neptune cluster security group",
      });
    });

    it("Neptune SG ingress on 8182 is scoped to the ECS + Lambda SGs (not VPC CIDR)", () => {
      const template = buildStack();
      // Ingress is added after both client SGs exist, so it materializes as
      // standalone SecurityGroupIngress resources referencing a source SG.
      const ingress = template.findResources("AWS::EC2::SecurityGroupIngress", {
        Properties: {
          FromPort: 8182,
          ToPort: 8182,
          IpProtocol: "tcp",
          SourceSecurityGroupId: Match.anyValue(),
        },
      });
      // One rule from ECS SG + one from Lambda SG.
      expect(Object.keys(ingress).length).toBe(2);
      // And none of them open 8182 to a CIDR block.
      const cidrIngress = template.findResources(
        "AWS::EC2::SecurityGroupIngress",
        {
          Properties: { FromPort: 8182, CidrIp: Match.anyValue() },
        },
      );
      expect(Object.keys(cidrIngress).length).toBe(0);
    });

    it("creates ECS and Lambda security groups with egress locked down (no allow-all)", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "ECS Fargate tasks security group",
      });
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "Lambda functions security group",
      });
      // Neither SG should carry the CDK allow-all egress rule
      // (0.0.0.0/0 on IpProtocol "-1").
      const sgs = template.findResources("AWS::EC2::SecurityGroup");
      for (const sg of Object.values(sgs) as any[]) {
        const desc = sg.Properties.GroupDescription as string;
        if (desc.startsWith("ECS Fargate") || desc.startsWith("Lambda")) {
          const egress = sg.Properties.SecurityGroupEgress ?? [];
          expect(
            egress.some(
              (r: any) => r.IpProtocol === "-1" && r.CidrIp === "0.0.0.0/0",
            ),
          ).toBe(false);
          // 443 egress should be present.
          expect(
            egress.some((r: any) => r.FromPort === 443 && r.ToPort === 443),
          ).toBe(true);
        }
      }
    });

    it("authorizer SG keeps all-outbound egress (external IdP JWKS on any port)", () => {
      const template = buildStack();
      template.hasResourceProperties("AWS::EC2::SecurityGroup", {
        GroupDescription: "API authorizer security group",
        SecurityGroupEgress: [
          Match.objectLike({ CidrIp: "0.0.0.0/0", IpProtocol: "-1" }),
        ],
      });
    });

    it("Lambda SG has egress to source-DB ports (direct JDBC discovery)", () => {
      const template = buildStack();
      const sgs = template.findResources("AWS::EC2::SecurityGroup");
      const lambdaSg = (Object.values(sgs) as any[]).find((sg) =>
        (sg.Properties.GroupDescription as string).startsWith(
          "Lambda functions",
        ),
      );
      expect(lambdaSg).toBeDefined();
      const egress = lambdaSg.Properties.SecurityGroupEgress ?? [];
      for (const port of [5432, 3306, 1433, 5439, 1521]) {
        expect(
          egress.some((r: any) => r.FromPort === port && r.ToPort === port),
        ).toBe(true);
      }
    });

    it("Connector SG restricts egress to source-DB ports + 443 (no allow-all)", () => {
      const template = buildStack();
      const sgs = template.findResources("AWS::EC2::SecurityGroup");
      const connector = (Object.values(sgs) as any[]).find((sg) =>
        (sg.Properties.GroupDescription as string).startsWith(
          "Glue Connection / Athena connector",
        ),
      );
      expect(connector).toBeDefined();
      const egress = connector.Properties.SecurityGroupEgress ?? [];
      // No allow-all egress.
      expect(
        egress.some(
          (r: any) => r.IpProtocol === "-1" && r.CidrIp === "0.0.0.0/0",
        ),
      ).toBe(false);
      // Each supported DB port + 443 present.
      for (const port of [5432, 3306, 1433, 5439, 1521, 443]) {
        expect(
          egress.some((r: any) => r.FromPort === port && r.ToPort === port),
        ).toBe(true);
      }
    });

    it("Connector and direct-discovery SGs allow port 80 for Snowflake OCSP by default", () => {
      const template = buildStack();
      for (const egress of [
        connectorEgress(template),
        discoveryOcspEgress(template),
      ]) {
        expect(
          egress.some((r: any) => r.FromPort === 80 && r.ToPort === 80),
        ).toBe(true);
        expect(
          egress.some(
            (r: any) => r.IpProtocol === "-1" && r.CidrIp === "0.0.0.0/0",
          ),
        ).toBe(false);
      }
      expect(
        lambdaEgress(template).some(
          (r: any) => r.FromPort === 80 && r.ToPort === 80,
        ),
      ).toBe(false);
    });

    it("Connector and direct-discovery SGs drop OCSP when connector_ocsp_egress=false", () => {
      // A deployment with no Snowflake source has no use for port 80 egress.
      const template = buildStack({ connector_ocsp_egress: "false" });
      for (const egress of [
        connectorEgress(template),
        discoveryOcspEgress(template),
      ]) {
        expect(
          egress.some((r: any) => r.FromPort === 80 && r.ToPort === 80),
        ).toBe(false);
      }
      const egress = connectorEgress(template);
      expect(
        egress.some((r: any) => r.FromPort === 443 && r.ToPort === 443),
      ).toBe(true);
    });

    it("connector_egress_cidrs scopes every connector egress rule, not just one port", () => {
      // The default is 0.0.0.0/0 because a managed connector reaching a SaaS
      // warehouse has no enumerable destination set; where the egress path IS
      // known (fixed NAT/proxy), this narrows OCSP, 443 and the DB ports alike.
      const egress = connectorEgress(
        buildStack({ connector_egress_cidrs: "10.20.0.0/16,192.0.2.10/32" }),
      );
      const internetBound = egress.filter((r: any) =>
        [80, 443, 5432, 3306, 1433, 5439, 1521].includes(r.FromPort),
      );
      expect(internetBound.length).toBeGreaterThan(0);
      for (const rule of internetBound) {
        expect(["10.20.0.0/16", "192.0.2.10/32"]).toContain(rule.CidrIp);
      }
      expect(egress.some((r: any) => r.CidrIp === "0.0.0.0/0")).toBe(false);
      // Both CIDRs get the full port set, so narrowing never silently drops one.
      for (const cidr of ["10.20.0.0/16", "192.0.2.10/32"]) {
        for (const port of [80, 443, 1521]) {
          expect(
            egress.some((r: any) => r.CidrIp === cidr && r.FromPort === port),
          ).toBe(true);
        }
      }
    });

    it("connector_egress_cidrs also scopes direct-discovery OCSP egress", () => {
      const egress = discoveryOcspEgress(
        buildStack({
          connector_egress_cidrs: "10.20.0.0/16,192.0.2.10/32",
        }),
      ).filter((r: any) => r.FromPort === 80 && r.ToPort === 80);

      expect(egress).toHaveLength(2);
      expect(egress.map((r: any) => r.CidrIp).sort()).toEqual(
        ["10.20.0.0/16", "192.0.2.10/32"].sort(),
      );
      expect(egress.some((r: any) => r.CidrIp === "0.0.0.0/0")).toBe(false);
    });
  });

  describe("SPARQL source egress", () => {
    const GRAPH_ON = { graph_sources: "on" };
    const sparqlSgs = (template: Template) =>
      Object.values(template.findResources("AWS::EC2::SecurityGroup")).filter(
        (r: any) =>
          r.Properties.GroupDescription ===
          "Graph source SPARQL endpoint egress security group",
      );

    it("keeps an inert SPARQL egress SG, with no 8182 peer rule, when graph sources are off", () => {
      const template = buildStack({
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.50.0.0/16",
      });
      // Kept so turning the switch off never drops an export in use; see
      // graph-sources-switch-exports.test.ts.
      expect(sparqlSgs(template)).toHaveLength(1);
      expect(JSON.stringify(template.toJSON())).not.toContain("RDF_SPARQL");
    });

    it("creates the SPARQL egress SG when graph sources are on", () => {
      expect(sparqlSgs(buildStack(GRAPH_ON))).toHaveLength(1);
    });

    it("opens only 8182 egress, to the VPC CIDR, on a dedicated SG", () => {
      const template = buildStack(GRAPH_ON);
      const sg = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).find(
        (r: any) =>
          r.Properties.GroupDescription ===
          "Graph source SPARQL endpoint egress security group",
      ) as any;
      expect(sg).toBeDefined();
      const [vpcId] = Object.keys(template.findResources("AWS::EC2::VPC"));
      expect(sg.Properties.SecurityGroupEgress).toEqual([
        expect.objectContaining({
          IpProtocol: "tcp",
          FromPort: 8182,
          ToPort: 8182,
          CidrIp: { "Fn::GetAtt": [vpcId, "CidrBlock"] },
        }),
      ]);
    });

    it("adds 8182 egress to each peered and transit-gateway CIDR", () => {
      const template = buildStack({
        ...GRAPH_ON,
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.50.0.0/16,10.51.0.0/16",
        jdbc_tgw_id: "tgw-0abc",
        jdbc_tgw_cidrs: "10.60.0.0/16",
      });
      const sg = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).find(
        (r: any) =>
          r.Properties.GroupDescription ===
          "Graph source SPARQL endpoint egress security group",
      ) as any;
      const remote = sg.Properties.SecurityGroupEgress.filter(
        (e: any) => typeof e.CidrIp === "string",
      );
      expect(
        remote.map((e: any) => [e.CidrIp, e.FromPort, e.ToPort]).sort(),
      ).toEqual([
        ["10.50.0.0/16", 8182, 8182],
        ["10.51.0.0/16", 8182, 8182],
        ["10.60.0.0/16", 8182, 8182],
      ]);
    });

    it("leaves the shared Lambda SG without a public 8182 rule", () => {
      const template = buildStack(GRAPH_ON);
      const lambdaSg = Object.values(
        template.findResources("AWS::EC2::SecurityGroup"),
      ).find(
        (r: any) =>
          r.Properties.GroupDescription === "Lambda functions security group",
      ) as any;
      const public8182 = (lambdaSg.Properties.SecurityGroupEgress ?? []).filter(
        (e: any) => e.FromPort === 8182 && e.CidrIp === "0.0.0.0/0",
      );
      expect(public8182).toHaveLength(0);
    });
  });

  describe("Cloud Map Namespace", () => {
    it("creates a shared PrivateDnsNamespace associated with the VPC", () => {
      const template = buildStack();
      template.hasResourceProperties(
        "AWS::ServiceDiscovery::PrivateDnsNamespace",
        {
          Name: Match.stringLikeRegexp(".*-services\\.local$"),
          Vpc: Match.anyValue(),
        },
      );
    });
  });

  describe("Outputs", () => {
    it("exports VPC ID", () => {
      const template = buildStack();
      const outputs = template.findOutputs("VpcId");
      expect(Object.keys(outputs).length).toBe(1);
    });

    // Read by scripts/destroy.sh. The env segment keeps two environments in one account apart.
    it("publishes the VPC ID under the environment's SSM path, and nothing else", () => {
      const template = buildStack({ resource_prefix: "scl", env: "beta" });
      template.hasResourceProperties("AWS::SSM::Parameter", {
        Name: "/scl/beta/network/vpc-id",
        Value: { Ref: Match.stringLikeRegexp("Vpc") },
      });
      // Only the VPC ID has a reader outside the app.
      const names = Object.values(
        template.findResources("AWS::SSM::Parameter"),
      ).map((p: any) => p.Properties.Name);
      expect(names).toEqual(["/scl/beta/network/vpc-id"]);
    });
  });

  describe("Cross-network JDBC connectivity", () => {
    it("creates no connectivity resources by default", () => {
      const template = buildStack();
      template.resourceCountIs("AWS::EC2::VPCPeeringConnection", 0);
      template.resourceCountIs("AWS::EC2::TransitGatewayVpcAttachment", 0);
    });

    it("provisions VPC peering + routes from context", () => {
      const template = buildStack({
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.20.0.0/16,10.21.0.0/16",
      });
      template.hasResourceProperties("AWS::EC2::VPCPeeringConnection", {
        PeerVpcId: "vpc-0peer123",
      });
      const routes = template.findResources("AWS::EC2::Route", {
        Properties: { VpcPeeringConnectionId: Match.anyValue() },
      });
      // 2 private subnets x 2 CIDRs.
      expect(Object.keys(routes).length).toBe(4);
    });

    it("throws when peer VPC is set without CIDRs", () => {
      expect(() => buildStack({ jdbc_peer_vpc_id: "vpc-0peer123" })).toThrow(
        /jdbc_peer_cidrs/,
      );
    });

    it("provisions a Transit Gateway attachment + routes from context", () => {
      const template = buildStack({
        jdbc_tgw_id: "tgw-0abc",
        jdbc_tgw_cidrs: "10.30.0.0/16",
      });
      template.hasResourceProperties("AWS::EC2::TransitGatewayVpcAttachment", {
        TransitGatewayId: "tgw-0abc",
      });
    });

    it("provisions a PrivateLink interface endpoint from context", () => {
      const template = buildStack({
        jdbc_privatelink_service: "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
        jdbc_privatelink_port: "5432",
      });
      template.hasResourceProperties("AWS::EC2::VPCEndpoint", {
        ServiceName: "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
        VpcEndpointType: "Interface",
      });
    });

    it("throws when PrivateLink service has an invalid port", () => {
      expect(() =>
        buildStack({
          jdbc_privatelink_service:
            "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
          jdbc_privatelink_port: "not-a-port",
        }),
      ).toThrow(/jdbc_privatelink_port/);
    });

    describe("in an imported VPC", () => {
      const ROUTE_TABLES = ["rtb-0a00000000000003a", "rtb-0b00000000000003b"];
      const PEERING = {
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.20.0.0/16,10.21.0.0/16",
      };
      const routesOf = (template: Template): any[] =>
        Object.values(template.findResources("AWS::EC2::Route")).map(
          (route: any) => route.Properties,
        );

      it("provisions nothing without the private route tables: their routes are not ours to write", () => {
        const template = buildStack({
          ...IMPORTED_VPC,
          ...PEERING,
          jdbc_tgw_id: "tgw-0abc",
          jdbc_tgw_cidrs: "10.30.0.0/16",
          jdbc_privatelink_service:
            "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
          jdbc_privatelink_port: "5432",
        });
        template.resourceCountIs("AWS::EC2::VPCPeeringConnection", 0);
        template.resourceCountIs("AWS::EC2::TransitGatewayVpcAttachment", 0);
        template.resourceCountIs("AWS::EC2::VPCEndpoint", 0);
        template.resourceCountIs("AWS::EC2::Route", 0);
      });

      it("writes the peering routes into the named route tables", () => {
        const template = buildStack({
          ...IMPORTED_VPC,
          ...PEERING,
          vpc_private_route_table_ids: ROUTE_TABLES.join(","),
        });
        template.hasResourceProperties("AWS::EC2::VPCPeeringConnection", {
          VpcId: "vpc-0abc123",
          PeerVpcId: "vpc-0peer123",
        });
        const routes = routesOf(template);
        expect(
          routes
            .map((r) => `${r.RouteTableId} ${r.DestinationCidrBlock}`)
            .sort(),
        ).toEqual([
          "rtb-0a00000000000003a 10.20.0.0/16",
          "rtb-0a00000000000003a 10.21.0.0/16",
          "rtb-0b00000000000003b 10.20.0.0/16",
          "rtb-0b00000000000003b 10.21.0.0/16",
        ]);
        for (const route of routes) {
          expect(route.VpcPeeringConnectionId).toBeDefined();
        }
      });

      it.each([
        ["one route table shared by both private subnets", ROUTE_TABLES[0]],
        [
          "the same route table named twice",
          `${ROUTE_TABLES[0]},${ROUTE_TABLES[0]}`,
        ],
      ])("writes each route once with %s", (_case, routeTables) => {
        const template = buildStack({
          ...IMPORTED_VPC,
          ...PEERING,
          vpc_private_route_table_ids: routeTables,
        });
        expect(
          routesOf(template)
            .map((r) => `${r.RouteTableId} ${r.DestinationCidrBlock}`)
            .sort(),
        ).toEqual([
          "rtb-0a00000000000003a 10.20.0.0/16",
          "rtb-0a00000000000003a 10.21.0.0/16",
        ]);
      });

      it("attaches the transit gateway to the named private subnets", () => {
        const template = buildStack({
          ...IMPORTED_VPC,
          jdbc_tgw_id: "tgw-0abc",
          jdbc_tgw_cidrs: "10.30.0.0/16",
          vpc_private_route_table_ids: ROUTE_TABLES.join(","),
        });
        template.hasResourceProperties(
          "AWS::EC2::TransitGatewayVpcAttachment",
          {
            TransitGatewayId: "tgw-0abc",
            VpcId: "vpc-0abc123",
            SubnetIds: PRIVATE_SUBNETS,
          },
        );
        expect(
          routesOf(template)
            .map((r) => r.RouteTableId)
            .sort(),
        ).toEqual(ROUTE_TABLES);
      });

      it("puts the PrivateLink endpoint in the named private subnets", () => {
        const template = buildStack({
          ...IMPORTED_VPC,
          jdbc_privatelink_service:
            "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
          jdbc_privatelink_port: "5432",
          vpc_private_route_table_ids: ROUTE_TABLES.join(","),
        });
        template.hasResourceProperties("AWS::EC2::VPCEndpoint", {
          ServiceName: "com.amazonaws.vpce.us-east-1.vpce-svc-0abc",
          VpcId: "vpc-0abc123",
          SubnetIds: PRIVATE_SUBNETS,
        });
      });

      it("refuses a peer network that overlaps the VPC's CIDR", () => {
        expect(() =>
          buildStack({
            ...IMPORTED_VPC,
            jdbc_peer_vpc_id: "vpc-0peer123",
            jdbc_peer_cidrs: "10.60.8.0/24",
            vpc_private_route_table_ids: ROUTE_TABLES.join(","),
          }),
        ).toThrow(
          /vpc_cidr_block 10\.60\.0\.0\/16 overlaps peer network 10\.60\.8\.0\/24/,
        );
      });
    });

    // The created VPC's routes keep the names they are deployed under: one per
    // private subnet and CIDR, in the subnets' own route tables.
    it("keeps the created VPC's route IDs and targets", () => {
      const template = buildStack({
        jdbc_peer_vpc_id: "vpc-0peer123",
        jdbc_peer_cidrs: "10.20.0.0/16",
        jdbc_tgw_id: "tgw-0abc",
        jdbc_tgw_cidrs: "10.30.0.0/16",
      });
      const routes = template.findResources("AWS::EC2::Route", {
        Properties: {
          DestinationCidrBlock: Match.stringLikeRegexp("^10\\.[23]0\\."),
        },
      });
      expect(
        Object.entries(routes)
          .map(([id, route]: [string, any]) => [
            id,
            route.Properties.RouteTableId.Ref,
          ])
          .sort(),
      ).toEqual([
        [
          "JdbcConnectivityPeerRoute00CD15B3A3",
          expect.stringMatching(/^VpcPrivateSubnet1RouteTable/),
        ],
        [
          "JdbcConnectivityPeerRoute10E213DC91",
          expect.stringMatching(/^VpcPrivateSubnet2RouteTable/),
        ],
        [
          "JdbcConnectivityTgwRoute009FF31AD2",
          expect.stringMatching(/^VpcPrivateSubnet1RouteTable/),
        ],
        [
          "JdbcConnectivityTgwRoute10DB37E960",
          expect.stringMatching(/^VpcPrivateSubnet2RouteTable/),
        ],
      ]);
    });
  });
});

// The rule this stack's import rests on, pinned against the CDK in use.
describe("Vpc.fromVpcAttributes with two public and two private subnets in two zones", () => {
  const imported = (overrides: Partial<ec2.VpcAttributes> = {}): ec2.IVpc =>
    ec2.Vpc.fromVpcAttributes(new cdk.Stack(new cdk.App(), "S"), "Vpc", {
      vpcId: "vpc-0abc123",
      vpcCidrBlock: "10.60.0.0/16",
      availabilityZones: ZONES,
      publicSubnetIds: PUBLIC_SUBNETS,
      privateSubnetIds: PRIVATE_SUBNETS,
      ...overrides,
    });

  it("is accepted", () => {
    expect(() => imported()).not.toThrow();
  });

  it("selects exactly the two named private subnets as the private ones with egress", () => {
    const selection = imported().selectSubnets({
      subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
    });
    expect(selection.subnetIds).toEqual(PRIVATE_SUBNETS);
    expect(selection.availabilityZones).toEqual(ZONES);
  });

  it("has the first named public subnet first, in the first zone", () => {
    const [first] = imported().publicSubnets;
    expect(first.subnetId).toBe(PUBLIC_SUBNETS[0]);
    expect(first.availabilityZone).toBe(ZONES[0]);
  });

  it("refuses a group whose size is not a multiple of the zones", () => {
    expect(() => imported({ publicSubnetIds: [PUBLIC_SUBNETS[0]] })).toThrow(
      /must be a multiple of availability zones \(2\)/,
    );
  });
});

describe("validateVpcCidr", () => {
  const ok = { azCount: 2, peerCidrs: [] as string[] };

  it.each(["10.40.0.0/16", "172.20.0.0/20", "192.168.4.0/22"])(
    "accepts %s",
    (cidr) => {
      expect(() => validateVpcCidr(cidr, ok)).not.toThrow();
    },
  );

  it.each([
    ["10.40.0.0", /not an IPv4 CIDR/],
    ["10.40.0.300/16", /not an IPv4 CIDR/],
    ["10.40.1.0/16", /host bits set/],
    ["10.0.0.0/8", /between \/16 and \/28/],
    ["10.40.0.0/23", /too small/],
  ])("rejects %s", (cidr, error) => {
    expect(() => validateVpcCidr(cidr, ok)).toThrow(error);
  });

  it("sizes the minimum by AZ count", () => {
    // 3 AZs need 6 /24s, so a /22 (4) is too small and a /21 (8) fits.
    expect(() =>
      validateVpcCidr("10.40.0.0/22", { azCount: 3, peerCidrs: [] }),
    ).toThrow(/use \/21 or larger/);
    expect(() =>
      validateVpcCidr("10.40.0.0/21", { azCount: 3, peerCidrs: [] }),
    ).not.toThrow();
  });

  it("rejects partial overlap with a peer and accepts an adjacent range", () => {
    expect(() =>
      validateVpcCidr("10.40.0.0/16", {
        azCount: 2,
        peerCidrs: ["10.40.128.0/20"],
      }),
    ).toThrow(/overlaps/);
    expect(() =>
      validateVpcCidr("10.40.0.0/16", {
        azCount: 2,
        peerCidrs: ["10.41.0.0/16"],
      }),
    ).not.toThrow();
  });
});
