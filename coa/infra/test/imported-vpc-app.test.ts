// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

/**
 * The whole app deployed into a VPC it is handed by ID (`vpc_id` and the keys
 * that describe the VPC, lib/stacks/foundation/network-stack.ts), synthesized
 * without credentials, read for where things land:
 *
 *   1. no stack creates a VPC, a subnet, a route or a gateway, and the network
 *      stack creates no endpoint either;
 *   2. every subnet any template names is one of the four that were named, and
 *      a public one appears in exactly one place: the entry's load balancer,
 *      in the first public subnet;
 *   3. the databases' subnet groups span the two private subnets, and every
 *      function, task and runtime is in the private subnets;
 *   4. the VPC and its CIDR are the named literals everywhere, so no stack
 *      imports either from the network stack.
 */

import {
  CHINA_REGION,
  refusedSecurityGroupDescriptions,
  resourcesOfType,
  synthAppWithManifest,
  type Json,
} from "./utils/synth-app";

const VPC_ID = "vpc-0abc123";
const VPC_CIDR = "10.60.0.0/16";
const PUBLIC_SUBNETS = ["subnet-0a00000000000001a", "subnet-0b00000000000001b"];
const PRIVATE_SUBNETS = [
  "subnet-0a00000000000002a",
  "subnet-0b00000000000002b",
];

const { templates } = synthAppWithManifest(CHINA_REGION, {
  vpc_id: VPC_ID,
  vpc_cidr_block: VPC_CIDR,
  vpc_azs: `${CHINA_REGION}a,${CHINA_REGION}b`,
  vpc_public_subnet_ids: PUBLIC_SUBNETS.join(","),
  vpc_private_subnet_ids: PRIVATE_SUBNETS.join(","),
  execute_api_vpc_endpoint_id: "vpce-0abc123def4567890",
});
const network = templates["coa-dev-network"];

/** Every string in `value` with the path it sits at. */
function strings(value: unknown, at: string, found: [string, string][]): void {
  if (typeof value === "string") {
    found.push([at, value]);
  } else if (Array.isArray(value)) {
    value.forEach((item, i) => strings(item, `${at}[${i}]`, found));
  } else if (value && typeof value === "object") {
    for (const [key, item] of Object.entries(value)) {
      strings(item, `${at}.${key}`, found);
    }
  }
}

/** `[stack, logical id, resource]` of every resource of the app. */
function allResources(): [string, string, Json][] {
  return Object.entries(templates).flatMap(([stack, template]) =>
    Object.entries<Json>(template.Resources ?? {}).map(
      ([id, resource]): [string, string, Json] => [stack, id, resource],
    ),
  );
}

function everyResourceOfType(type: string): Json[] {
  return Object.values(templates).flatMap((t) => resourcesOfType(t, type));
}

describe("the app in a VPC it is handed by ID", () => {
  it("synthesizes all sixteen stacks without credentials", () => {
    expect(Object.keys(templates)).toHaveLength(16);
    expect(network).toBeDefined();
  });

  it("creates no network anywhere, and no endpoint in the network stack", () => {
    for (const type of [
      "AWS::EC2::VPC",
      "AWS::EC2::Subnet",
      "AWS::EC2::RouteTable",
      "AWS::EC2::Route",
      "AWS::EC2::NatGateway",
      "AWS::EC2::InternetGateway",
    ]) {
      expect([type, everyResourceOfType(type).length]).toEqual([type, 0]);
    }
    expect(resourcesOfType(network, "AWS::EC2::VPCEndpoint")).toEqual([]);
    expect(network.Outputs).not.toHaveProperty("NatEgressCidr");
    expect(network.Outputs.VpcId.Value).toBe(VPC_ID);
  });

  it("names only the given subnets, a public one only for the entry's load balancer", () => {
    const named: [string, string][] = [];
    for (const [stack, id, resource] of allResources()) {
      const found: [string, string][] = [];
      strings(resource.Properties, "", found);
      for (const [, text] of found) {
        for (const subnet of text.match(/subnet-[0-9a-f]{8,17}/g) ?? []) {
          named.push([`${stack} ${resource.Type} ${id}`, subnet]);
        }
      }
    }
    expect(named.length).toBeGreaterThan(50);
    expect([...new Set(named.map(([, subnet]) => subnet))].sort()).toEqual(
      [PUBLIC_SUBNETS[0], ...PRIVATE_SUBNETS].sort(),
    );
    const inPublic = named.filter(([, subnet]) =>
      PUBLIC_SUBNETS.includes(subnet),
    );
    expect(inPublic).toEqual([
      [
        expect.stringMatching(
          /^coa-dev-identity AWS::ElasticLoadBalancingV2::LoadBalancer /,
        ),
        PUBLIC_SUBNETS[0],
      ],
    ]);
  });

  it("puts the entry's task in the private subnet of the load balancer's zone", () => {
    const entryServices = resourcesOfType(
      templates["coa-dev-identity"],
      "AWS::ECS::Service",
    ).filter((service) =>
      JSON.stringify(service.Properties.LoadBalancers ?? []).includes(
        "TargetGroup",
      ),
    );
    expect(entryServices.length).toBeGreaterThanOrEqual(1);
    for (const service of entryServices) {
      expect(
        service.Properties.NetworkConfiguration.AwsvpcConfiguration.Subnets,
      ).toEqual([PRIVATE_SUBNETS[0]]);
    }
  });

  it("spans both private subnets with every database subnet group", () => {
    const groups = [
      ...everyResourceOfType("AWS::RDS::DBSubnetGroup"),
      ...everyResourceOfType("AWS::Neptune::DBSubnetGroup"),
    ];
    // The identity provider's database and the graph database.
    expect(groups).toHaveLength(2);
    for (const group of groups) {
      expect(group.Properties.SubnetIds).toEqual(PRIVATE_SUBNETS);
    }
  });

  it("runs every VPC function in both private subnets", () => {
    const inVpc = everyResourceOfType("AWS::Lambda::Function").filter(
      (fn) => fn.Properties.VpcConfig,
    );
    expect(inVpc.length).toBeGreaterThan(20);
    for (const fn of inVpc) {
      expect(fn.Properties.VpcConfig.SubnetIds).toEqual(PRIVATE_SUBNETS);
    }
  });

  it("runs every task and runtime in the private subnets", () => {
    const services = everyResourceOfType("AWS::ECS::Service");
    expect(services.length).toBeGreaterThanOrEqual(3);
    for (const service of services) {
      const subnets: string[] =
        service.Properties.NetworkConfiguration.AwsvpcConfiguration.Subnets;
      expect(subnets.length).toBeGreaterThan(0);
      expect(PRIVATE_SUBNETS).toEqual(expect.arrayContaining(subnets));
    }
    const runtimes = everyResourceOfType("AWS::BedrockAgentCore::Runtime");
    expect(runtimes.length).toBeGreaterThanOrEqual(2);
    for (const runtime of runtimes) {
      expect(
        runtime.Properties.NetworkConfiguration.NetworkModeConfig.Subnets,
      ).toEqual(PRIVATE_SUBNETS);
    }
  });

  it("names the VPC by its ID wherever a resource is put in it", () => {
    const vpcIds: unknown[] = [];
    for (const [, , resource] of allResources()) {
      for (const key of ["VpcId", "Vpc"]) {
        if (resource.Properties?.[key] !== undefined) {
          vpcIds.push(resource.Properties[key]);
        }
      }
    }
    expect(vpcIds.length).toBeGreaterThan(15);
    expect([...new Set(vpcIds.map((id) => JSON.stringify(id)))]).toEqual([
      JSON.stringify(VPC_ID),
    ]);
  });

  // Where a stack admits or trusts "the VPC": the runtimes' security groups
  // (serve, mcp), the rule the VKG stack adds to the tasks' group (it lands in
  // the network stack) and the identity provider's trusted proxy range.
  it.each([
    ["serve", /\.CidrIp$/],
    ["mcp", /\.CidrIp$/],
    ["network", /\.CidrIp$/],
    ["identity", /\.Environment\[\d+\]\.Value$/],
  ])("writes the VPC's named CIDR into the %s stack", (stack, where) => {
    const found: [string, string][] = [];
    strings(templates[`coa-dev-${stack}`].Resources, "", found);
    const uses = found.filter(
      ([at, text]) => where.test(at) && text === VPC_CIDR,
    );
    expect(uses.length).toBeGreaterThan(0);
  });

  it("derives the VPC's CIDR from no resource or import", () => {
    const found: [string, string][] = [];
    strings(templates, "", found);
    expect(
      found.filter(
        ([at, text]) => /Fn::GetAtt\[1\]$/.test(at) && text === "CidrBlock",
      ),
    ).toEqual([]);
  });

  it("imports neither the VPC, its CIDR, a subnet nor an endpoint from the network stack", () => {
    const imports = new Set<string>();
    for (const template of Object.values(templates)) {
      const found: [string, string][] = [];
      strings(template.Resources, "", found);
      for (const [at, text] of found) {
        if (/\.Fn::ImportValue$/.test(at)) imports.add(text);
      }
    }
    const fromNetwork = [...imports].filter((name) =>
      name.startsWith("coa-dev-network:"),
    );
    // Security groups and the namespace are still the network stack's.
    expect(fromNetwork.length).toBeGreaterThan(5);
    expect(
      fromNetwork.filter((name) => /Vpc|Subnet|Endpoint|Cidr/i.test(name)),
    ).toEqual([]);
  });

  it("describes every security group and rule in characters EC2 accepts", () => {
    expect(refusedSecurityGroupDescriptions(templates)).toEqual([]);
  });
});
