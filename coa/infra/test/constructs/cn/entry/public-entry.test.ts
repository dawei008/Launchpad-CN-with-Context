// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as bedrockagentcore from "aws-cdk-lib/aws-bedrockagentcore";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import { Match, Template } from "aws-cdk-lib/assertions";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as servicediscovery from "aws-cdk-lib/aws-servicediscovery";
import {
  AGENTCORE_INBOUND_AUTH_ENV,
  ENTRY_PATHS,
  EntryAddress,
  EntryCertificate,
  EntryConsoleTokens,
  FORWARDED_USER_TOKEN_HEADER,
  PublicEntry,
  PublicEntryProps,
  AGENTCORE_INBOUND_AUTH_ENVIRONMENT,
  agentCoreRuntimeInboundAuth,
  assertRuntimeInboundAuthConsistent,
  entryApiInvokeStatements,
  entryAuthorizerInvokeStatements,
  entryDownloadStoreStatements,
  entryCorsRule,
  entryOrigin,
  entryParameterNames,
  entryRuntimeConfig,
  registerEntryBackends,
} from "../../../../lib/constructs/cn/entry";
import {
  IDP_CONSOLE_AUDIENCE,
  IDP_MCP_CLIENT_ID,
  LAUNCHPAD_CLIENT_ID,
  IDP_CONTAINER_PORT,
  IDP_JWKS_PORT,
  SelfHostedIdp,
} from "../../../../lib/constructs/cn/idp";

const ACCOUNT = "111122223333";
const REGION = "cn-northwest-1";
const ISSUER = "https://203.0.113.10:8443/idp/realms/platform";
/** The entry's Elastic IP, as the addresses stack hands it in. */
const ADDRESS = {
  allocationId: "eipalloc-0123456789abcdef0",
  ipAddress: "203.0.113.10",
};

function build(
  overrides: Partial<PublicEntryProps> = {},
  addressProps: Partial<ConstructorParameters<typeof EntryAddress>[2]> = {},
  beforeSynth: (context: {
    stack: cdk.Stack;
    vpc: ec2.Vpc;
    entry: PublicEntry;
  }) => void = () => undefined,
) {
  const app = new cdk.App({ context: { resource_prefix: "coa", env: "dev" } });
  const stack = new cdk.Stack(app, "EntryTest", {
    env: { account: ACCOUNT, region: REGION },
  });
  const vpc = new ec2.Vpc(stack, "Vpc", {
    maxAzs: 2,
    natGateways: 1,
    subnetConfiguration: [
      { name: "public", subnetType: ec2.SubnetType.PUBLIC },
      { name: "private", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
    ],
  });
  const address = new EntryAddress(stack, "Address", {
    ...ADDRESS,
    ...addressProps,
  });
  const entry = new PublicEntry(stack, "Entry", {
    vpc,
    address,
    image: ecs.ContainerImage.fromRegistry("example.invalid/coa-entry:test"),
    idpOrigin: "http://idp.coa-dev.local:8080",
    tokenVerification: {
      issuerUrl: ISSUER,
      mcpClientIds: ["coa-mcp-cli"],
      console: {
        audience: "coa-console",
        authorizedParties: ["launchpad-web"],
        addresses: [],
        userinfoUrl:
          "http://idp.coa-dev.local:8080/idp/realms/platform/protocol/openid-connect/userinfo",
      },
      jwksUri:
        "http://idp.coa-dev.local:8081/idp/realms/platform/protocol/openid-connect/certs",
      internalJwksDomain: "coa-dev.local",
    },
    ...overrides,
  });
  beforeSynth({ stack, vpc, entry });
  return {
    app,
    stack,
    vpc,
    address,
    entry,
    template: Template.fromStack(stack),
  };
}

type Resource = { Type: string; Properties: Record<string, any> };
const resourcesOf = (
  template: Template,
  type: string,
): Array<[string, Resource]> =>
  Object.entries(template.findResources(type)) as Array<[string, Resource]>;

describe("PublicEntry: what is exposed", () => {
  const { template, stack } = build();

  test("the task has room for every worst case of the default limits at once", () => {
    // interfaces/entry.md §14.6: about 2.9 GiB sustained and 3.2 GiB at the peak, measured and summed.
    template.hasResourceProperties("AWS::ECS::TaskDefinition", {
      Cpu: "512",
      Memory: "4096",
    });
  });

  test("the task's memory can be set, to a size Fargate offers for its CPU", () => {
    build({ memoryLimitMiB: 2048 }).template.hasResourceProperties(
      "AWS::ECS::TaskDefinition",
      { Cpu: "512", Memory: "2048" },
    );
    for (const size of [512, 1536, 2047, 8192]) {
      expect(() => build({ memoryLimitMiB: size })).toThrow(
        /memoryLimitMiB must be 1024, 2048, 3072 or 4096/,
      );
    }
  });

  test("a refusal for a used-up body budget, or for a caller over its share, is counted per budget", () => {
    const filters = resourcesOf(template, "AWS::Logs::MetricFilter").map(
      ([, filter]) => [
        filter.Properties.FilterPattern,
        filter.Properties.MetricTransformations,
      ],
    );
    const counted = (event: string, budget: string, metricName: string) => [
      `{ ($.event = "${event}") && ($.budget = "${budget}") }`,
      [
        {
          MetricName: metricName,
          MetricNamespace: expect.stringMatching(/-entry$/),
          MetricValue: "1",
          Unit: "Count",
        },
      ],
    ];
    expect(filters).toHaveLength(4);
    expect(filters).toEqual(
      expect.arrayContaining([
        counted("body_budget_exhausted", "api", "ApiBodyBudgetRefusals"),
        counted(
          "body_budget_exhausted",
          "agentcore",
          "AgentCoreBodyBudgetRefusals",
        ),
        counted("body_share_exhausted", "api", "ApiBodyShareRefusals"),
        counted(
          "body_share_exhausted",
          "agentcore",
          "AgentCoreBodyShareRefusals",
        ),
      ]),
    );
  });

  test("one internet-facing network load balancer in one subnet, bound to the Elastic IP", () => {
    template.resourceCountIs("AWS::ElasticLoadBalancingV2::LoadBalancer", 1);
    const [[, lb]] = resourcesOf(
      template,
      "AWS::ElasticLoadBalancingV2::LoadBalancer",
    );
    expect(lb.Properties.Type).toBe("network");
    expect(lb.Properties.Scheme).toBe("internet-facing");
    expect(lb.Properties.Subnets).toBeUndefined();
    expect(lb.Properties.SubnetMappings).toHaveLength(1);
    expect(lb.Properties.SubnetMappings[0].AllocationId).toBe(
      ADDRESS.allocationId,
    );
    expect(lb.Properties.SecurityGroups).toHaveLength(1);
  });

  test("exactly one listener: TCP on 8443", () => {
    template.resourceCountIs("AWS::ElasticLoadBalancingV2::Listener", 1);
    template.hasResourceProperties("AWS::ElasticLoadBalancingV2::Listener", {
      Port: 8443,
      Protocol: "TCP",
    });
  });

  test("the only rule that admits the internet is the entry port on the load balancer's group", () => {
    const open: Array<{ group: string; rule: Record<string, unknown> }> = [];
    for (const [id, group] of resourcesOf(
      template,
      "AWS::EC2::SecurityGroup",
    )) {
      for (const rule of group.Properties.SecurityGroupIngress ?? []) {
        if (rule.CidrIp || rule.CidrIpv6) open.push({ group: id, rule });
      }
    }
    for (const [, rule] of resourcesOf(
      template,
      "AWS::EC2::SecurityGroupIngress",
    )) {
      expect(rule.Properties.CidrIp).toBeUndefined();
      expect(rule.Properties.CidrIpv6).toBeUndefined();
    }
    expect(open).toHaveLength(1);
    expect(open[0].group).toMatch(/^EntryLoadBalancerSG/);
    expect(open[0].rule).toMatchObject({
      CidrIp: "0.0.0.0/0",
      IpProtocol: "tcp",
      FromPort: 8443,
      ToPort: 8443,
    });
  });

  test("the task accepts connections from the load balancer's group only, on its own port", () => {
    const [[taskGroupId, taskGroup]] = resourcesOf(
      template,
      "AWS::EC2::SecurityGroup",
    ).filter(([id]) => id.startsWith("EntryServiceSG"));
    expect(taskGroup.Properties.SecurityGroupIngress).toBeUndefined();
    const ingress = resourcesOf(
      template,
      "AWS::EC2::SecurityGroupIngress",
    ).filter(
      ([, rule]) => rule.Properties.GroupId["Fn::GetAtt"][0] === taskGroupId,
    );
    expect(ingress).toHaveLength(1);
    expect(ingress[0][1].Properties).toMatchObject({
      IpProtocol: "tcp",
      FromPort: 8443,
      ToPort: 8443,
    });
    expect(
      ingress[0][1].Properties.SourceSecurityGroupId["Fn::GetAtt"][0],
    ).toMatch(/^EntryLoadBalancerSG/);
  });

  test("the task has no public address and runs in the load balancer's availability zone", () => {
    const [[, service]] = resourcesOf(template, "AWS::ECS::Service");
    const network = service.Properties.NetworkConfiguration.AwsvpcConfiguration;
    expect(network.AssignPublicIp).toBe("DISABLED");
    expect(network.Subnets).toHaveLength(1);
    const subnets = template.findResources("AWS::EC2::Subnet") as Record<
      string,
      Resource
    >;
    const taskSubnet = subnets[network.Subnets[0].Ref];
    const [[, lb]] = resourcesOf(
      template,
      "AWS::ElasticLoadBalancingV2::LoadBalancer",
    );
    const lbSubnet = subnets[lb.Properties.SubnetMappings[0].SubnetId.Ref];
    expect(taskSubnet.Properties.MapPublicIpOnLaunch).toBe(false);
    expect(lbSubnet.Properties.MapPublicIpOnLaunch).toBe(true);
    expect(taskSubnet.Properties.AvailabilityZone).toEqual(
      lbSubnet.Properties.AvailabilityZone,
    );
  });

  test("task egress is HTTPS only until the identity provider is connected", () => {
    const [[, taskGroup]] = resourcesOf(
      template,
      "AWS::EC2::SecurityGroup",
    ).filter(([id]) => id.startsWith("EntryServiceSG"));
    expect(taskGroup.Properties.SecurityGroupEgress).toEqual([
      expect.objectContaining({
        CidrIp: "0.0.0.0/0",
        IpProtocol: "tcp",
        FromPort: 443,
        ToPort: 443,
      }),
    ]);
  });

  test("health checks use HTTPS on the traffic port; the caller's address is preserved", () => {
    template.hasResourceProperties("AWS::ElasticLoadBalancingV2::TargetGroup", {
      Port: 8443,
      Protocol: "TCP",
      TargetType: "ip",
      HealthCheckProtocol: "HTTPS",
      HealthCheckPath: "/healthz",
      TargetGroupAttributes: Match.arrayWith([
        { Key: "preserve_client_ip.enabled", Value: "true" },
      ]),
    });
  });

  test("the entry allocates no Elastic IP: the address is handed in and outlives the stack", () => {
    // The only Elastic IP of the test stack is the VPC's NAT gateway's.
    const eips = resourcesOf(template, "AWS::EC2::EIP");
    expect(eips).toHaveLength(1);
    expect(eips[0][0]).toMatch(/^Vpc/);
    expect(JSON.stringify(template.toJSON())).not.toContain("AddressElasticIp");
  });

  test("the origin is https://<Elastic IP>:8443, known at synth", () => {
    const { entry, address } = build();
    expect(entry.origin).toBe("https://203.0.113.10:8443");
    expect(address.allocationId).toBe(ADDRESS.allocationId);
    expect(address.ipAddress).toBe(ADDRESS.ipAddress);
  });
});

describe("PublicEntry: storage and secrets", () => {
  const { template } = build();
  const [[, taskDefinition]] = resourcesOf(
    template,
    "AWS::ECS::TaskDefinition",
  );
  const container = taskDefinition.Properties.ContainerDefinitions[0];
  const environment: Record<string, unknown> = Object.fromEntries(
    container.Environment.map((item: { Name: string; Value: unknown }) => [
      item.Name,
      item.Value,
    ]),
  );

  test("the site bucket is private, encrypted and TLS-only", () => {
    template.hasResourceProperties("AWS::S3::Bucket", {
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true,
        BlockPublicPolicy: true,
        IgnorePublicAcls: true,
        RestrictPublicBuckets: true,
      },
      BucketEncryption: Match.objectLike({}),
      OwnershipControls: {
        Rules: [{ ObjectOwnership: "BucketOwnerEnforced" }],
      },
    });
    template.hasResourceProperties("AWS::S3::BucketPolicy", {
      PolicyDocument: {
        Statement: Match.arrayWith([
          Match.objectLike({
            Effect: "Deny",
            Condition: { Bool: { "aws:SecureTransport": "false" } },
          }),
        ]),
      },
    });
    for (const [, policy] of resourcesOf(template, "AWS::S3::BucketPolicy")) {
      for (const statement of policy.Properties.PolicyDocument.Statement) {
        if (statement.Effect === "Allow")
          expect(statement.Principal).not.toEqual({ AWS: "*" });
      }
    }
  });

  test("no secret value in the container environment: only names, addresses and ARNs", () => {
    expect(container.Secrets).toBeUndefined();
    expect(Object.keys(environment).sort()).toEqual([
      "AWS_REGION",
      "ENTRY_CA_CERTIFICATE_PARAMETER",
      "ENTRY_IDP_ORIGIN",
      "ENTRY_LISTEN_PORT",
      "ENTRY_OIDC_CONSOLE_AUDIENCE",
      "ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES",
      "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS",
      "ENTRY_OIDC_ISSUER",
      "ENTRY_OIDC_JWKS_URI",
      "ENTRY_OIDC_MCP_AUDIENCES",
      "ENTRY_OIDC_USERINFO_URL",
      "ENTRY_PUBLIC_ORIGIN",
      "ENTRY_SITE_BUCKET",
      "ENTRY_SITE_DIR",
      "ENTRY_SSM_PREFIX",
      "ENTRY_TLS_CERTIFICATE_FINGERPRINT",
      "ENTRY_TLS_SECRET_ARN",
    ]);
    // The TLS secret is referenced by ARN (a Ref), never resolved into the template.
    expect(environment.ENTRY_TLS_SECRET_ARN).toEqual({
      Ref: expect.stringMatching(/^EntryCertificateTlsSecret/),
    });
    const text = JSON.stringify(template.toJSON());
    expect(text).not.toContain("{{resolve:secretsmanager");
    expect(text).not.toContain("PRIVATE KEY");
    expect(text).not.toContain('"SecretString":'); // only Secrets Manager's own GenerateSecretString placeholder
  });

  test("environment carries the contract's names", () => {
    expect(environment.ENTRY_SSM_PREFIX).toBe("/coa/dev/entry");
    expect(environment.ENTRY_CA_CERTIFICATE_PARAMETER).toBe(
      "/coa/dev/entry/ca-certificate",
    );
    expect(environment.ENTRY_OIDC_ISSUER).toBe(ISSUER);
    // Two rules, never one list: a person's own MCP client on the MCP endpoint; the token the
    // console's back end forwards on everything else.
    expect(environment.ENTRY_OIDC_MCP_AUDIENCES).toBe("coa-mcp-cli");
    expect(environment.ENTRY_OIDC_CONSOLE_AUDIENCE).toBe("coa-console");
    expect(environment.ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES).toBe(
      "launchpad-web",
    );
    // No host address yet: the variable is absent, and the entry accepts no console token.
    expect(environment).not.toHaveProperty("ENTRY_OIDC_CONSOLE_ADDRESSES");
    expect(environment).not.toHaveProperty("ENTRY_OIDC_AUDIENCES");
    expect(JSON.stringify(environment)).not.toContain("coa-web");
    expect(environment.ENTRY_IDP_ORIGIN).toBe("http://idp.coa-dev.local:8080");
    expect(environment.ENTRY_OIDC_USERINFO_URL).toBe(
      "http://idp.coa-dev.local:8080/idp/realms/platform/protocol/openid-connect/userinfo",
    );
    // The entry serves no web application: nothing tells it where pages may connect.
    expect(environment).not.toHaveProperty("ENTRY_CSP_CONNECT_SRC");
  });

  test("root file system is read-only; /tmp is the task's ephemeral volume", () => {
    expect(container.ReadonlyRootFilesystem).toBe(true);
    expect(container.MountPoints).toEqual([
      { ContainerPath: "/tmp", ReadOnly: false, SourceVolume: "tmp" },
    ]);
    expect(container.Privileged).toBeUndefined();
  });

  test("the image owns and declares the mount path, so the Fargate volume is writable by the task's user", () => {
    // A Fargate task volume is root 0755 unless the image
    // declares the mount path with VOLUME; then it takes the ownership the path
    // has in the image (ECS guide, "Use bind mounts with Amazon ECS"). The task
    // definition and the Dockerfile each state half of that; this keeps them together.
    const dockerfile = readFileSync(
      join(__dirname, "../../../../../entry/Dockerfile"),
      "utf8",
    )
      .split("\n")
      .filter((line) => !line.startsWith("#"));
    const instruction = (keyword: string) =>
      dockerfile.findIndex((line) => line.startsWith(`${keyword} `));
    const mountPaths = container.MountPoints.map(
      (mount: { ContainerPath: string }) => mount.ContainerPath,
    );
    expect(mountPaths).toEqual(["/tmp"]);
    const declared = JSON.parse(
      dockerfile[instruction("VOLUME")].slice("VOLUME ".length),
    );
    expect(declared).toEqual(mountPaths);
    // Owned by the user the task runs as, before it is declared and before USER.
    const owned = dockerfile.findIndex((line) =>
      line.startsWith(
        `RUN chown ${container.User}:${container.User} ${mountPaths[0]} `,
      ),
    );
    expect(owned).toBeGreaterThan(-1);
    expect(owned).toBeLessThan(instruction("VOLUME"));
    expect(instruction("VOLUME")).toBeLessThan(instruction("USER"));
    expect(dockerfile[instruction("USER")]).toBe(`USER ${container.User}`);
    // Everything the process is told to write lies on that volume.
    expect(String(environment.ENTRY_SITE_DIR)).toMatch(/^\/tmp\//);
  });

  test("certificates come from a custom resource whose properties hold no key", () => {
    const [[, resource]] = resourcesOf(
      template,
      "Custom::CoaEntryCertificates",
    );
    expect(Object.keys(resource.Properties).sort()).toEqual([
      "CaCommonName",
      "CaGeneration",
      "CaSecretArn",
      "CaValidityDays",
      "CertificateGeneration",
      "DnsNames",
      "IpAddresses",
      "ServerValidityDays",
      "ServiceToken",
      "TlsSecretArn",
    ]);
    expect(resource.Properties.IpAddresses).toEqual([ADDRESS.ipAddress]);
    expect(resource.Properties.ServerValidityDays).toBe(397);
  });

  test("two secrets, neither given a value by the template", () => {
    const secrets = resourcesOf(template, "AWS::SecretsManager::Secret");
    expect(secrets.map(([, secret]) => secret.Properties.Name).sort()).toEqual([
      "coa-dev-entry/ca",
      "coa-dev-entry/tls",
    ]);
    for (const [, secret] of secrets)
      expect(secret.Properties.SecretString).toBeUndefined();
  });

  test("the CA certificate (public) is published in the contract's SSM parameter, from the custom resource", () => {
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/dev/entry/ca-certificate",
      Type: "String",
      Value: {
        "Fn::GetAtt": [
          Match.stringLikeRegexp("^EntryCertificate[0-9A-F]{8}$"),
          "CaCertificatePem",
        ],
      },
    });
  });

  test("the service starts only after the certificates exist", () => {
    const [[, service]] = resourcesOf(template, "AWS::ECS::Service");
    expect((service as unknown as { DependsOn: string[] }).DependsOn).toEqual(
      expect.arrayContaining([
        expect.stringMatching(/^EntryCertificate[0-9A-F]{8}$/),
      ]),
    );
  });
});

describe("PublicEntry: IAM", () => {
  const { template } = build();
  const policies = resourcesOf(template, "AWS::IAM::Policy");
  const statementsOf = (prefix: string) =>
    policies
      .filter(([id]) => id.startsWith(prefix))
      .flatMap(
        ([, policy]) =>
          policy.Properties.PolicyDocument.Statement as Array<
            Record<string, any>
          >,
      );
  const task = statementsOf("EntryTaskDefTaskRoleDefaultPolicy");

  test("task role: four parameters, the TLS secret, the site bucket, this deployment's runtimes — nothing else", () => {
    const actions = task
      .flatMap((statement) => [statement.Action].flat())
      .sort();
    expect(actions).toEqual([
      "bedrock-agentcore:InvokeAgentRuntime",
      "s3:GetBucket*",
      "s3:GetObject*",
      "s3:List*",
      "secretsmanager:DescribeSecret",
      "secretsmanager:GetSecretValue",
      "ssm:GetParameters",
    ]);
    for (const statement of task) {
      expect(statement.Effect).toBe("Allow");
      expect(JSON.stringify(statement.Resource)).not.toBe('"*"');
    }
  });

  test("task role reads exactly the entry's parameters", () => {
    const statement = task.find((item) => item.Action === "ssm:GetParameters");
    const names = [
      "api-invoke-url",
      "serve-runtime-arn",
      "mcp-runtime-arn",
      "ca-certificate",
    ];
    expect(statement?.Resource).toEqual(
      names.map(
        (name) =>
          `arn:aws-cn:ssm:${REGION}:${ACCOUNT}:parameter/coa/dev/entry/${name}`,
      ),
    );
  });

  test("task role may invoke only runtimes named for this deployment", () => {
    const statement = task.find(
      (item) => item.Action === "bedrock-agentcore:InvokeAgentRuntime",
    );
    expect(statement?.Resource).toBe(
      `arn:aws-cn:bedrock-agentcore:${REGION}:${ACCOUNT}:runtime/coa_dev_*`,
    );
  });

  test("task role can read the server certificate but not the authority's key", () => {
    const statement = task.find((item) =>
      [item.Action].flat().includes("secretsmanager:GetSecretValue"),
    );
    expect(statement?.Resource).toEqual({
      Ref: expect.stringMatching(/^EntryCertificateTlsSecret/),
    });
    expect(JSON.stringify(task)).not.toMatch(/EntryCertificateCaSecret/);
  });

  test("only the issuing function can write the secrets", () => {
    const writers = policies.filter(([, policy]) =>
      JSON.stringify(policy.Properties.PolicyDocument).includes(
        "secretsmanager:PutSecretValue",
      ),
    );
    expect(writers).toHaveLength(1);
    expect(writers[0][0]).toMatch(
      /^EntryCertificateIssuerServiceRoleDefaultPolicy/,
    );
  });

  test("grantInvokeRuntime adds one runtime and its endpoints", () => {
    const arn = `arn:aws-cn:bedrock-agentcore:${REGION}:${ACCOUNT}:runtime/other_runtime-Ab12`;
    const { template: granted } = build({}, {}, ({ entry }) =>
      entry.grantInvokeRuntime(arn),
    );
    const text = JSON.stringify(granted.findResources("AWS::IAM::Policy"));
    expect(text).toContain(`"${arn}","${arn}/*"`);
  });
});

describe("PublicEntry: options", () => {
  test("a JWKS URL the identity provider node's rule refuses fails the synth", () => {
    const verification = (jwksUri: string, internalJwksDomain?: string) => ({
      tokenVerification: {
        issuerUrl: ISSUER,
        mcpClientIds: ["coa-mcp-cli"],
        jwksUri,
        internalJwksDomain,
      },
    });
    const byName =
      "http://idp.coa-dev.local:8081/idp/realms/platform/protocol/openid-connect/certs";
    for (const props of [
      verification(byName), // plain http by name, namespace not declared internal
      verification(byName, "other.local"),
      verification("http://203.0.113.10:8081/certs", "coa-dev.local"), // a public address in clear text
      verification("not a url"),
    ]) {
      expect(() => build(props)).toThrow(/jwksUri/);
    }
    expect(() =>
      build(
        verification(
          "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
        ),
      ),
    ).not.toThrow();
  });

  test("the console's tokens: an audience, the client they were issued to, and the host they come from", () => {
    const environmentWith = (console_: EntryConsoleTokens) => {
      const { template } = build({
        tokenVerification: {
          issuerUrl: ISSUER,
          mcpClientIds: ["coa-mcp-cli"],
          console: console_,
          jwksUri:
            "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
        },
      });
      const [[, taskDefinition]] = resourcesOf(
        template,
        "AWS::ECS::TaskDefinition",
      );
      return Object.fromEntries(
        (
          taskDefinition.Properties.ContainerDefinitions[0].Environment as {
            Name: string;
            Value: unknown;
          }[]
        ).map(({ Name, Value }) => [Name, Value]),
      );
    };
    const console_: EntryConsoleTokens = {
      audience: "coa-console",
      authorizedParties: ["launchpad-web"],
      addresses: ["203.0.113.30"],
      userinfoUrl:
        "http://idp.coa-dev.local:8080/idp/realms/platform/protocol/openid-connect/userinfo",
    };
    expect(environmentWith(console_)).toMatchObject({
      ENTRY_OIDC_CONSOLE_AUDIENCE: "coa-console",
      ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES: "launchpad-web",
      ENTRY_OIDC_CONSOLE_ADDRESSES: "203.0.113.30",
    });
    // Handing the host's address in later changes that one variable and nothing else.
    const before = environmentWith({ ...console_, addresses: [] });
    const after = environmentWith(console_);
    expect(before).not.toHaveProperty("ENTRY_OIDC_CONSOLE_ADDRESSES");
    const { ENTRY_OIDC_CONSOLE_ADDRESSES: _added, ...rest } = after;
    expect(rest).toEqual(before);

    const refused: [Partial<EntryConsoleTokens>, RegExp][] = [
      [
        { authorizedParties: [] },
        /authorizedParties must name at least one client/,
      ],
      [
        { authorizedParties: ["launchpad-web", "a,b"] },
        /authorizedParties must name at least one client/,
      ],
      [{ audience: "" }, /audience must be one word/],
      [
        { audience: "coa-mcp-cli" },
        /both the console's audience and an MCP client id/,
      ],
      [
        { addresses: ["console.example.com"] },
        /addresses must be IPv4 addresses/,
      ],
      [{ addresses: ["203.0.113.0/24"] }, /addresses must be IPv4 addresses/],
    ];
    for (const [change, message] of refused) {
      expect(() => environmentWith({ ...console_, ...change })).toThrow(
        message,
      );
    }
    // Every console token is confirmed with the identity provider, at the address given: the
    // entry builds none. Not asking is a decision the deployment states, never a missing value.
    expect(environmentWith(console_).ENTRY_OIDC_USERINFO_URL).toBe(
      console_.userinfoUrl,
    );
    expect(environmentWith(console_)).not.toHaveProperty(
      "ENTRY_OIDC_ONLINE_CHECK",
    );
    expect(() =>
      environmentWith({ ...console_, userinfoUrl: undefined }),
    ).toThrow(/console needs userinfoUrl/);
    const unasked = environmentWith({
      ...console_,
      userinfoUrl: undefined,
      onlineCheck: false,
    });
    expect(unasked.ENTRY_OIDC_ONLINE_CHECK).toBe("off");
    expect(unasked).not.toHaveProperty("ENTRY_OIDC_USERINFO_URL");
    expect(() => environmentWith({ ...console_, onlineCheck: false })).toThrow(
      /userinfoUrl is given and onlineCheck is false/,
    );
    // The address is another provider's as readily as the bundled one's, and needs no idpOrigin.
    const [[, elsewhere]] = resourcesOf(
      build({
        idpOrigin: undefined,
        tokenVerification: {
          issuerUrl: "https://login.example.com/tenant-a",
          console: {
            ...console_,
            userinfoUrl: "https://login.example.com/connect/userinfo",
          },
          jwksUri: "https://login.example.com/keys",
        },
      }).template,
      "AWS::ECS::TaskDefinition",
    );
    const elsewhereEnv = Object.fromEntries(
      (
        elsewhere.Properties.ContainerDefinitions[0].Environment as {
          Name: string;
          Value: unknown;
        }[]
      ).map(({ Name, Value }) => [Name, Value]),
    );
    expect(elsewhereEnv).toMatchObject({
      ENTRY_OIDC_ISSUER: "https://login.example.com/tenant-a",
      ENTRY_OIDC_JWKS_URI: "https://login.example.com/keys",
      ENTRY_OIDC_USERINFO_URL: "https://login.example.com/connect/userinfo",
    });
    expect(elsewhereEnv).not.toHaveProperty("ENTRY_IDP_ORIGIN");
    // And a verification that names nobody is a mistake, not "accept nothing".
    expect(() =>
      build({
        tokenVerification: {
          issuerUrl: ISSUER,
          jwksUri:
            "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
        },
      }),
    ).toThrow(/names neither an MCP client/);
  });

  test("the internal JWKS domain reaches the entry's configuration", () => {
    const { template } = build({
      tokenVerification: {
        issuerUrl: ISSUER,
        mcpClientIds: ["coa-mcp-cli"],
        jwksUri:
          "http://idp.coa-dev.local:8081/idp/realms/platform/protocol/openid-connect/certs",
        internalJwksDomain: "coa-dev.local",
      },
    });
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    );
    expect(
      taskDefinition.Properties.ContainerDefinitions[0].Environment,
    ).toEqual(
      expect.arrayContaining([
        { Name: "ENTRY_OIDC_INTERNAL_JWKS_DOMAINS", Value: "coa-dev.local" },
      ]),
    );
  });

  test("shared addresses: named to the entry only when given, as a comma-separated list", () => {
    const environmentWith = (overrides: Partial<PublicEntryProps>) => {
      const [[, taskDefinition]] = resourcesOf(
        build(overrides).template,
        "AWS::ECS::TaskDefinition",
      );
      return Object.fromEntries(
        taskDefinition.Properties.ContainerDefinitions[0].Environment.map(
          (item: { Name: string; Value: unknown }) => [item.Name, item.Value],
        ),
      );
    };
    expect(environmentWith({})).not.toHaveProperty("ENTRY_SHARED_ADDRESSES");
    expect(environmentWith({ sharedAddresses: [] })).not.toHaveProperty(
      "ENTRY_SHARED_ADDRESSES",
    );
    expect(
      environmentWith({ sharedAddresses: ["203.0.113.30"] })
        .ENTRY_SHARED_ADDRESSES,
    ).toBe("203.0.113.30");
    expect(
      environmentWith({ sharedAddresses: ["203.0.113.30", "203.0.113.31"] })
        .ENTRY_SHARED_ADDRESSES,
    ).toBe("203.0.113.30,203.0.113.31");
    // Not something the free-form tuning may set or replace.
    expect(() =>
      build({ environment: { ENTRY_SHARED_ADDRESSES: "198.51.100.1" } }),
    ).toThrow(/ENTRY_SHARED_ADDRESSES/);
  });

  test("the realm it forwards is not a setting: the task gets no realm name", () => {
    const [[, taskDefinition]] = resourcesOf(
      build().template,
      "AWS::ECS::TaskDefinition",
    );
    const names =
      taskDefinition.Properties.ContainerDefinitions[0].Environment.map(
        (item: { Name: string }) => item.Name,
      );
    expect(names).toEqual(expect.arrayContaining(["ENTRY_IDP_ORIGIN"]));
    expect(names).not.toContain("ENTRY_IDP_REALM");
  });

  test("without identity provider and token settings the task gets none (those prefixes answer 503)", () => {
    const { template } = build({
      idpOrigin: undefined,
      tokenVerification: undefined,
    });
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    );
    const names =
      taskDefinition.Properties.ContainerDefinitions[0].Environment.map(
        (item: { Name: string }) => item.Name,
      );
    expect(names).not.toEqual(expect.arrayContaining(["ENTRY_IDP_ORIGIN"]));
    expect(names).not.toEqual(expect.arrayContaining(["ENTRY_IDP_REALM"]));
    expect(
      names.filter((name: string) => name.startsWith("ENTRY_OIDC_")),
    ).toEqual([]);
  });

  test("port and allowed sources are configurable; the listener follows the address", () => {
    const { template } = build(
      { allowedCidrs: ["198.51.100.0/24", "192.0.2.7/32"] },
      { port: 9443 },
    );
    template.hasResourceProperties("AWS::ElasticLoadBalancingV2::Listener", {
      Port: 9443,
    });
    const [[, group]] = resourcesOf(template, "AWS::EC2::SecurityGroup").filter(
      ([id]) => id.startsWith("EntryLoadBalancerSG"),
    );
    expect(
      group.Properties.SecurityGroupIngress.map(
        (rule: { CidrIp: string; FromPort: number }) => [
          rule.CidrIp,
          rule.FromPort,
        ],
      ),
    ).toEqual([
      ["198.51.100.0/24", 9443],
      ["192.0.2.7/32", 9443],
    ]);
  });

  test("the address handed in is the one the load balancer and the certificate use", () => {
    const { template, entry, stack } = build(
      {},
      { allocationId: "eipalloc-0fedcba987654321f", ipAddress: "198.51.100.7" },
    );
    // The VPC's NAT gateway has an Elastic IP of its own; the entry allocates none.
    expect(
      resourcesOf(template, "AWS::EC2::EIP").filter(([id]) =>
        id.startsWith("Address"),
      ),
    ).toHaveLength(0);
    expect(entry.origin).toBe("https://198.51.100.7:8443");
    template.hasResourceProperties(
      "AWS::ElasticLoadBalancingV2::LoadBalancer",
      {
        SubnetMappings: [
          Match.objectLike({ AllocationId: "eipalloc-0fedcba987654321f" }),
        ],
      },
    );
    expect(
      stack.resolve(entry.certificate.resource.getAtt("CaCertificatePem")),
    ).toBeDefined();
    template.hasResourceProperties("Custom::CoaEntryCertificates", {
      IpAddresses: ["198.51.100.7"],
    });
  });

  test("privileged ports and values that are not an allocation id or an IPv4 address are refused", () => {
    const stack = new cdk.Stack(new cdk.App());
    expect(
      () => new EntryAddress(stack, "A", { ...ADDRESS, port: 443 }),
    ).toThrow(/between 1024 and 65535/);
    expect(
      () =>
        new EntryAddress(stack, "B", { ...ADDRESS, allocationId: "eip-123" }),
    ).toThrow(/must be an Elastic IP allocation id/);
    for (const ipAddress of [
      "entry.example.com",
      "203.0.113.256",
      "",
      "1.2.3",
    ]) {
      expect(
        () =>
          new EntryAddress(stack, `C-${ipAddress}`, { ...ADDRESS, ipAddress }),
      ).toThrow(/must be an IPv4 address/);
    }
  });

  test("additional certificates: one more secret each, written by the issuer, issued by the same resource", () => {
    const { template, entry, stack } = build({
      additionalCertificates: [
        {
          name: "Launchpad",
          secretName: "coa-dev-entry/launchpad-tls",
          secretDescription: "Launchpad console certificate",
          ipAddresses: ["203.0.113.20"],
        },
      ],
    });
    const secrets = resourcesOf(template, "AWS::SecretsManager::Secret");
    expect(secrets.map(([, secret]) => secret.Properties.Name).sort()).toEqual([
      "coa-dev-entry/ca",
      "coa-dev-entry/launchpad-tls",
      "coa-dev-entry/tls",
    ]);
    for (const [, secret] of secrets) {
      expect(secret.Properties.SecretString).toBeUndefined();
    }
    const [[launchpadSecretId]] = secrets.filter(
      ([, secret]) => secret.Properties.Name === "coa-dev-entry/launchpad-tls",
    );
    const [[, resource]] = resourcesOf(
      template,
      "Custom::CoaEntryCertificates",
    );
    expect(resource.Properties.AdditionalCertificates).toEqual([
      {
        Name: "Launchpad",
        SecretArn: { Ref: launchpadSecretId },
        IpAddresses: ["203.0.113.20"],
        DnsNames: [],
      },
    ]);
    // The entry's own certificate is still for the entry's address only.
    expect(resource.Properties.IpAddresses).toEqual([ADDRESS.ipAddress]);
    const issued = entry.certificate.additionalCertificates.Launchpad;
    expect(stack.resolve(issued.notAfter)).toEqual({
      "Fn::GetAtt": [
        expect.stringMatching(/^EntryCertificate[0-9A-F]{8}$/),
        "LaunchpadCertificateNotAfter",
      ],
    });
    expect(stack.resolve(issued.fingerprintSha256)).toEqual({
      "Fn::GetAtt": [
        expect.stringMatching(/^EntryCertificate[0-9A-F]{8}$/),
        "LaunchpadCertificateFingerprintSha256",
      ],
    });
    // The issuing function may write the new secret; the entry task may not read it.
    const policies = resourcesOf(template, "AWS::IAM::Policy");
    const touching = policies.filter(([, policy]) =>
      JSON.stringify(policy.Properties.PolicyDocument).includes(
        launchpadSecretId,
      ),
    );
    expect(touching.map(([id]) => id)).toEqual([
      expect.stringMatching(/^EntryCertificateIssuerServiceRoleDefaultPolicy/),
    ]);
    const statements =
      touching[0][1].Properties.PolicyDocument.Statement.filter(
        (statement: { Resource: unknown }) =>
          JSON.stringify(statement.Resource).includes(launchpadSecretId),
      );
    expect(statements.flatMap((s: { Action: string[] }) => s.Action)).toEqual([
      "secretsmanager:PutSecretValue",
      "secretsmanager:UpdateSecret",
      "secretsmanager:UpdateSecretVersionStage",
    ]);
  });

  test("additional certificates are refused without a name CloudFormation can read back, without an address, or with a certificate passed in", () => {
    const certificate = {
      name: "Launchpad",
      secretName: "coa-dev-entry/launchpad-tls",
      secretDescription: "Launchpad console certificate",
      ipAddresses: ["203.0.113.20"],
    };
    expect(() =>
      build({
        additionalCertificates: [{ ...certificate, name: "launch-pad" }],
      }),
    ).toThrow(/capitalized alphanumeric word/);
    expect(() =>
      build({ additionalCertificates: [{ ...certificate, ipAddresses: [] }] }),
    ).toThrow(/needs at least one IP address or DNS name/);
    expect(() =>
      build({ additionalCertificates: [certificate] }, {}, () => undefined),
    ).not.toThrow();
    const stack = new cdk.Stack(new cdk.App(), "Passed", {
      env: { account: ACCOUNT, region: REGION },
    });
    const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 2, natGateways: 1 });
    expect(
      () =>
        new PublicEntry(stack, "Entry", {
          vpc,
          address: new EntryAddress(stack, "Address", ADDRESS),
          certificate: new EntryCertificate(stack, "Own", {
            ipAddresses: [ADDRESS.ipAddress],
          }),
          additionalCertificates: [certificate],
        }),
    ).toThrow(/additionalCertificates applies to the certificate created here/);
  });

  test("the two generations reach the certificate resource, each as its own property; with a certificate passed in they are refused", () => {
    const properties = (overrides: Partial<PublicEntryProps>) =>
      Object.values(
        build(overrides).template.findResources("Custom::CoaEntryCertificates"),
      )[0].Properties;
    expect(properties({})).toMatchObject({
      CertificateGeneration: "1",
      CaGeneration: "1",
    });
    expect(properties({ certificateGeneration: "2" })).toMatchObject({
      CertificateGeneration: "2",
      CaGeneration: "1",
    });
    expect(properties({ caGeneration: "b" })).toMatchObject({
      CertificateGeneration: "1",
      CaGeneration: "b",
    });
    const { entry } = build({ certificateGeneration: "7", caGeneration: "3" });
    expect([
      entry.certificate.certificateGeneration,
      entry.certificate.caGeneration,
    ]).toEqual(["7", "3"]);
    expect(() => build({ caGeneration: "" })).toThrow(
      /caGeneration must be a short label/,
    );

    for (const generations of [
      { certificateGeneration: "2" },
      { caGeneration: "2" },
    ]) {
      const stack = new cdk.Stack(new cdk.App(), "Passed", {
        env: { account: ACCOUNT, region: REGION },
      });
      const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 2, natGateways: 1 });
      expect(
        () =>
          new PublicEntry(stack, "Entry", {
            vpc,
            address: new EntryAddress(stack, "Address", ADDRESS),
            certificate: new EntryCertificate(stack, "Own", {
              ipAddresses: [ADDRESS.ipAddress],
            }),
            ...generations,
          }),
      ).toThrow(
        /certificateGeneration and caGeneration apply to the certificate created here/,
      );
    }
  });

  test("a VPC without a private subnet in the load balancer's zone is refused", () => {
    const stack = new cdk.Stack(new cdk.App(), "S", {
      env: { account: ACCOUNT, region: REGION },
    });
    const vpc = new ec2.Vpc(stack, "Vpc", {
      maxAzs: 1,
      subnetConfiguration: [
        { name: "public", subnetType: ec2.SubnetType.PUBLIC },
      ],
    });
    expect(
      () =>
        new PublicEntry(stack, "Entry", {
          vpc,
          address: new EntryAddress(stack, "Address", ADDRESS),
        }),
    ).toThrow(/same availability zone/);
  });

  test("the default image is built from entry/ for the task's architecture", () => {
    const { template } = build({ image: undefined });
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    );
    expect(taskDefinition.Properties.RuntimePlatform.CpuArchitecture).toBe(
      "X86_64",
    );
    expect(
      JSON.stringify(taskDefinition.Properties.ContainerDefinitions[0].Image),
    ).toContain("cdk-hnb659fds-container-assets");
  });

  test("the identity provider can admit the entry through its connections", () => {
    const { template } = build({}, {}, ({ stack, vpc, entry }) => {
      const idpGroup = new ec2.SecurityGroup(stack, "IdpSG", {
        vpc,
        allowAllOutbound: false,
      });
      idpGroup.connections.allowFrom(entry, ec2.Port.tcp(8080));
    });
    template.hasResourceProperties("AWS::EC2::SecurityGroupEgress", {
      GroupId: {
        "Fn::GetAtt": [Match.stringLikeRegexp("^EntryServiceSG"), "GroupId"],
      },
      FromPort: 8080,
      ToPort: 8080,
    });
    template.hasResourceProperties("AWS::EC2::SecurityGroupIngress", {
      GroupId: { "Fn::GetAtt": [Match.stringLikeRegexp("^IdpSG"), "GroupId"] },
      SourceSecurityGroupId: {
        "Fn::GetAtt": [Match.stringLikeRegexp("^EntryServiceSG"), "GroupId"],
      },
      FromPort: 8080,
    });
  });

  test("commercial partition: the same construct writes aws ARNs and hosts", () => {
    const app = new cdk.App({
      context: { resource_prefix: "coa", env: "dev" },
    });
    const stack = new cdk.Stack(app, "Commercial", {
      env: { account: ACCOUNT, region: "us-west-2" },
    });
    const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 2, natGateways: 1 });
    new PublicEntry(stack, "Entry", {
      vpc,
      address: new EntryAddress(stack, "Address", ADDRESS),
      image: ecs.ContainerImage.fromRegistry("example.invalid/coa-entry:test"),
    });
    const text = JSON.stringify(Template.fromStack(stack).toJSON());
    expect(text).toContain(
      "arn:aws:ssm:us-west-2:111122223333:parameter/coa/dev/entry/api-invoke-url",
    );
    expect(text).not.toContain("aws-cn");
  });
});

describe("PublicEntry: hardening options", () => {
  test("the container runs as the numeric non-root user, stated in the task definition", () => {
    const { template } = build();
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    );
    expect(taskDefinition.Properties.ContainerDefinitions[0].User).toBe(
      "10001",
    );
  });

  test.each(["ENTRY_ALLOW_PLAINTEXT", "ENTRY_ALLOW_INSECURE_BACKENDS"])(
    "the test-only switch %s cannot be set through the construct",
    (name) => {
      expect(() => build({ environment: { [name]: "true" } })).toThrow(
        /test-only switch/,
      );
    },
  );

  test.each([
    "ENTRY_TLS_SECRET_ARN",
    "ENTRY_OIDC_ISSUER",
    "ENTRY_OIDC_JWKS_URI",
    "ENTRY_PUBLIC_ORIGIN",
    "ENTRY_TLS_CERT_FILE",
  ])("%s cannot be overridden through the construct", (name) => {
    expect(() => build({ environment: { [name]: "x" } })).toThrow(
      /cannot be overridden/,
    );
  });

  test("tuning variables pass through", () => {
    const { template } = build({
      environment: {
        ENTRY_MAX_CONNECTIONS: "500",
        ENTRY_HEADER_TIMEOUT_SECONDS: "5",
      },
    });
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    );
    const environment =
      taskDefinition.Properties.ContainerDefinitions[0].Environment;
    expect(environment).toEqual(
      expect.arrayContaining([
        { Name: "ENTRY_MAX_CONNECTIONS", Value: "500" },
        { Name: "ENTRY_HEADER_TIMEOUT_SECONDS", Value: "5" },
      ]),
    );
  });

  test('runtimeInvokeGrant "none" leaves out the name pattern; exact ARNs are granted afterwards', () => {
    const arn = `arn:aws-cn:bedrock-agentcore:${REGION}:${ACCOUNT}:runtime/coa_dev_context_manager-Ab12`;
    const { template: none } = build({ runtimeInvokeGrant: "none" });
    expect(
      JSON.stringify(none.findResources("AWS::IAM::Policy")),
    ).not.toContain("bedrock-agentcore:InvokeAgentRuntime");
    const { template: exact } = build(
      { runtimeInvokeGrant: "none" },
      {},
      ({ entry }) => entry.grantInvokeRuntime(arn),
    );
    const text = JSON.stringify(exact.findResources("AWS::IAM::Policy"));
    expect(text).toContain(`"${arn}","${arn}/*"`);
    expect(text).not.toContain("runtime/coa_dev_*");
  });

  test("a CA common name beyond 64 characters is refused at synth", () => {
    const app = new cdk.App({
      context: {
        resource_prefix: "a-very-long-resource-prefix-for-a-deployment",
        env: "development-env",
      },
    });
    const stack = new cdk.Stack(app, "Long", {
      env: { account: ACCOUNT, region: REGION },
    });
    const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 2, natGateways: 1 });
    expect(
      () =>
        new PublicEntry(stack, "Entry", {
          vpc,
          address: new EntryAddress(stack, "Address", ADDRESS),
          image: ecs.ContainerImage.fromRegistry(
            "example.invalid/coa-entry:test",
          ),
        }),
    ).toThrow(/common name would be \d+ characters/);
  });
});

describe("agentCoreRuntimeInboundAuth: authorizer, allow-list and environment as one value", () => {
  const IDP = {
    issuerUrl: ISSUER,
    allowedAudience: ["coa-web", "coa-mcp"],
    // The identity provider's JWKS-only listener (port 8081), reached by name inside the VPC...
    jwksUri:
      "http://idp.coa-dev.local:8081/idp/realms/platform/protocol/openid-connect/certs",
    // ...which the shared verifier accepts over plain http only under a declared internal domain.
    internalJwksDomain: "coa-dev.local" as string | undefined,
  };
  /** The assertion, for a partition other than aws-cn unless a test says otherwise. */
  const consistent = (
    template: Parameters<typeof assertRuntimeInboundAuthConsistent>[0],
    options: Partial<
      Parameters<typeof assertRuntimeInboundAuthConsistent>[1]
    > = {},
  ) =>
    assertRuntimeInboundAuthConsistent(template, {
      partition: "aws",
      ...options,
    });
  const IMAGE = `${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com.cn/coa:1`;

  function runtimeTemplate(
    settings: Partial<bedrockagentcore.RuntimeProps> & {
      environmentVariables?: Record<string, string>;
    },
  ): Template {
    const stack = new cdk.Stack(new cdk.App(), "Runtimes", {
      env: { account: ACCOUNT, region: REGION },
    });
    new bedrockagentcore.Runtime(stack, "Serve", {
      runtimeName: "coa_dev_context_manager",
      agentRuntimeArtifact:
        bedrockagentcore.AgentRuntimeArtifact.fromImageUri(IMAGE),
      ...settings,
    });
    return Template.fromStack(stack);
  }
  const wired = (
    stackEnvironment: Record<string, string> = { LOG_LEVEL: "INFO" },
  ) =>
    // The documented form: the runtime's own variables go in, the whole value is spread last.
    runtimeTemplate({
      ...agentCoreRuntimeInboundAuth({
        ...IDP,
        environmentVariables: stackEnvironment,
      }),
    });
  const runtimeOf = (template: Template) =>
    resourcesOf(template, "AWS::BedrockAgentCore::Runtime")[0][1].Properties;

  test("iam: IAM authorizer, only the forwarded header on the allow-list, verifier settings in the environment", () => {
    const properties = runtimeOf(wired());
    expect(properties.AuthorizerConfiguration).toBeUndefined();
    expect(properties.RequestHeaderConfiguration).toEqual({
      RequestHeaderAllowlist: [FORWARDED_USER_TOKEN_HEADER],
    });
    expect(properties.EnvironmentVariables).toEqual({
      LOG_LEVEL: "INFO",
      AGENTCORE_INBOUND_AUTH: "iam",
      JWT_ISSUER_URL: ISSUER,
      JWT_CLIENT_ID: "coa-web,coa-mcp",
      JWT_JWKS_URI: IDP.jwksUri,
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "coa-dev.local",
    });
  });

  test("the runtime's own variables come back merged, and the mode cannot be set by the caller", () => {
    const auth = agentCoreRuntimeInboundAuth({
      ...IDP,
      environmentVariables: { LOG_LEVEL: "INFO", JWT_CLIENT_ID: "stale" },
    });
    expect(auth.environmentVariables).toEqual({
      LOG_LEVEL: "INFO",
      AGENTCORE_INBOUND_AUTH: "iam",
      JWT_ISSUER_URL: ISSUER,
      JWT_CLIENT_ID: "coa-web,coa-mcp",
      JWT_JWKS_URI: IDP.jwksUri,
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "coa-dev.local",
    });
    for (const mode of ["jwt", "iam"]) {
      expect(() =>
        agentCoreRuntimeInboundAuth({
          ...IDP,
          environmentVariables: { AGENTCORE_INBOUND_AUTH: mode },
        }),
      ).toThrow(/is set by this helper/);
    }
  });

  test("the helper's values win over every caller-supplied variable of the same name", () => {
    // A stack's own JWT_CLIENT_ID (the MCP stack sets one) must not replace the helper's audience list.
    const smuggled = {
      JWT_ISSUER_URL: "https://attacker.example/realms/x",
      JWT_CLIENT_ID: "admin-cli",
      JWT_JWKS_URI: "http://attacker.example/certs",
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "attacker.example",
      LOG_LEVEL: "DEBUG",
    };
    const expected = {
      AGENTCORE_INBOUND_AUTH: "iam",
      JWT_ISSUER_URL: ISSUER,
      JWT_CLIENT_ID: "coa-web,coa-mcp",
      JWT_JWKS_URI: IDP.jwksUri,
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "coa-dev.local",
      LOG_LEVEL: "DEBUG", // the caller's other variables are kept
    };
    expect(
      agentCoreRuntimeInboundAuth({
        ...IDP,
        environmentVariables: smuggled,
      }).environmentVariables,
    ).toEqual(expected);
    // ...and in the synthesized runtime, where the value is spread last.
    expect(runtimeOf(wired(smuggled)).EnvironmentVariables).toEqual(expected);
  });

  test("iam passes the internal JWKS domain on in the variable the shared verifier reads", () => {
    expect(
      agentCoreRuntimeInboundAuth(IDP).environmentVariables
        .COA_OIDC_INTERNAL_JWKS_DOMAINS,
    ).toBe("coa-dev.local");
    // Not needed, and not written, when the keys are reached over https or at a private address.
    for (const jwksUri of [
      "https://203.0.113.10:8443/idp/realms/platform/protocol/openid-connect/certs",
      "http://10.0.3.7:8081/idp/realms/platform/protocol/openid-connect/certs",
    ]) {
      expect(
        agentCoreRuntimeInboundAuth({
          ...IDP,
          jwksUri,
          internalJwksDomain: undefined,
        }).environmentVariables,
      ).not.toHaveProperty("COA_OIDC_INTERNAL_JWKS_DOMAINS");
    }
  });

  test("iam applies the identity provider node's rule for the JWKS URL at synth", () => {
    // `assertJwksUri` of constructs/cn/idp: plain http only to an internal host.
    for (const [jwksUri, internalJwksDomain] of [
      [IDP.jwksUri, undefined], // the namespace was not declared internal
      [IDP.jwksUri, "other.local"],
      ["http://203.0.113.10:8081/certs", "coa-dev.local"], // a public address in clear text
      ["http://idp.coa-dev.local.evil.example/certs", "coa-dev.local"],
      ["ftp://idp.coa-dev.local/certs", "coa-dev.local"],
      ["not a url", "coa-dev.local"],
    ] as const) {
      expect(() =>
        agentCoreRuntimeInboundAuth({
          ...IDP,
          jwksUri,
          internalJwksDomain,
        }),
      ).toThrow(/jwksUri/);
    }
  });

  test("iam replaces a stack's own issuer and audience variables when spread last", () => {
    const properties = runtimeOf(
      wired({ JWT_ISSUER_URL: "stale", JWT_CLIENT_ID: "" }),
    );
    expect(properties.EnvironmentVariables.JWT_ISSUER_URL).toBe(ISSUER);
    expect(properties.EnvironmentVariables.JWT_CLIENT_ID).toBe(
      "coa-web,coa-mcp",
    );
  });

  test("iam without a JWKS URL or an audience is refused at synth", () => {
    expect(() =>
      agentCoreRuntimeInboundAuth({ ...IDP, jwksUri: undefined }),
    ).toThrow(/jwksUri is required/);
    expect(() =>
      agentCoreRuntimeInboundAuth({ ...IDP, allowedAudience: [] }),
    ).toThrow(/allowedAudience/);
    for (const allowedAudience of [[""], [" "], ["coa-web", "  "], ["a,b"]]) {
      expect(() =>
        agentCoreRuntimeInboundAuth({ ...IDP, allowedAudience }),
      ).toThrow(/allowedAudience/);
    }
  });

  describe("assertRuntimeInboundAuthConsistent", () => {
    test("accepts what the helper produces and counts the runtimes", () => {
      expect(consistent(wired())).toBe(1);
      expect(consistent(wired().toJSON())).toBe(1);
    });

    const iam = () => agentCoreRuntimeInboundAuth(IDP);
    /** An allow-list that goes with a JWT authorizer only. */
    const authorizationAllowlist = { allowlistedHeaders: ["Authorization"] };

    type Inconsistent = [
      string,
      () => Parameters<typeof runtimeTemplate>[0],
      RegExp,
    ];
    const inconsistent: Inconsistent[] = [
      [
        "IAM authorizer, mode variable forgotten (the body-identity hole)",
        () => ({
          authorizerConfiguration: iam().authorizerConfiguration,
          requestHeaderConfiguration: iam().requestHeaderConfiguration,
          environmentVariables: {
            JWT_ISSUER_URL: ISSUER,
            JWT_CLIENT_ID: "coa-web",
            JWT_JWKS_URI: IDP.jwksUri,
          },
        }),
        /AGENTCORE_INBOUND_AUTH must be "iam".*request body/,
      ],
      [
        "IAM authorizer, the Authorization allow-list and no variables (nothing but the authorizer changed)",
        () => ({
          authorizerConfiguration: iam().authorizerConfiguration,
          requestHeaderConfiguration: authorizationAllowlist,
          environmentVariables: { LOG_LEVEL: "INFO" },
        }),
        /header allow-list must be exactly/,
      ],
      [
        "IAM authorizer without any allow-list",
        () => ({
          authorizerConfiguration: iam().authorizerConfiguration,
          environmentVariables: iam().environmentVariables,
        }),
        /header allow-list must be exactly/,
      ],
      [
        "IAM authorizer without an audience",
        () => ({
          authorizerConfiguration: iam().authorizerConfiguration,
          requestHeaderConfiguration: iam().requestHeaderConfiguration,
          environmentVariables: {
            ...iam().environmentVariables,
            JWT_CLIENT_ID: "",
          },
        }),
        /JWT_CLIENT_ID must be set/,
      ],
      ...[",", " ", " , ,", "   "].map(
        (audience) =>
          [
            `IAM authorizer whose audience is ${JSON.stringify(audience)} (no audience at all)`,
            () => ({
              authorizerConfiguration: iam().authorizerConfiguration,
              requestHeaderConfiguration: iam().requestHeaderConfiguration,
              environmentVariables: {
                ...iam().environmentVariables,
                JWT_CLIENT_ID: audience,
              },
            }),
            /JWT_CLIENT_ID must (be set|name at least one audience)/,
          ] satisfies Inconsistent,
      ),
      [
        "IAM authorizer without a JWKS URL",
        () => {
          const { JWT_JWKS_URI: _dropped, ...rest } =
            iam().environmentVariables;
          return {
            authorizerConfiguration: iam().authorizerConfiguration,
            requestHeaderConfiguration: iam().requestHeaderConfiguration,
            environmentVariables: rest,
          };
        },
        /JWT_JWKS_URI must be set/,
      ],
      [
        "IAM authorizer with Authorization added to the allow-list",
        () => ({
          authorizerConfiguration: iam().authorizerConfiguration,
          requestHeaderConfiguration: {
            allowlistedHeaders: ["Authorization", FORWARDED_USER_TOKEN_HEADER],
          },
          environmentVariables: iam().environmentVariables,
        }),
        /header allow-list must be exactly/,
      ],
      [
        "JWT authorizer, with everything else as the helper writes it",
        () => ({
          authorizerConfiguration:
            bedrockagentcore.RuntimeAuthorizerConfiguration.usingJWT(
              `${ISSUER}/.well-known/openid-configuration`,
              undefined,
              IDP.allowedAudience,
            ),
          requestHeaderConfiguration: iam().requestHeaderConfiguration,
          environmentVariables: iam().environmentVariables,
        }),
        /\(JWT authorizer\): the runtime must use the IAM authorizer/,
      ],
      [
        "no authorizer given at all (the service default is IAM)",
        () => ({
          requestHeaderConfiguration: authorizationAllowlist,
          environmentVariables: {},
        }),
        /IAM authorizer/,
      ],
    ];
    test.each(inconsistent)("rejects: %s", (_name, settings, message) => {
      expect(() => consistent(runtimeTemplate(settings()))).toThrow(message);
    });

    test("what the helper emits passes in aws-cn; the partition must be given", () => {
      expect(
        assertRuntimeInboundAuthConsistent(wired({ AWS_REGION: REGION }), {
          partition: "aws-cn",
        }),
      ).toBe(1);
      expect(() =>
        assertRuntimeInboundAuthConsistent(wired(), {
          partition: "",
        }),
      ).toThrow(/options.partition is required/);
    });

    test("in aws-cn every runtime must carry AWS_REGION, from which its code derives the partition", () => {
      const withoutRegion: Record<string, string>[] = [
        {},
        { AWS_REGION: "" },
        { AWS_REGION: " " },
      ];
      for (const own of withoutRegion) {
        expect(() =>
          assertRuntimeInboundAuthConsistent(wired(own), {
            partition: "aws-cn",
          }),
        ).toThrow(/AWS_REGION must be set in aws-cn/);
      }
      // The rule is aws-cn's: another partition is not asked for the variable.
      expect(consistent(wired({}), { partition: "aws" })).toBe(1);
    });

    test("a deploy-time audience (an intrinsic) counts as set", () => {
      const template = wired().toJSON();
      const runtime = Object.values(
        template.Resources as Record<
          string,
          { Type: string; Properties: Record<string, any> }
        >,
      ).find((resource) => resource.Type === "AWS::BedrockAgentCore::Runtime")!;
      runtime.Properties.EnvironmentVariables.JWT_CLIENT_ID = {
        Ref: "ClientId",
      };
      expect(consistent(template)).toBe(1);
    });

    test("a template without a runtime does not pass by accident", () => {
      const empty = Template.fromStack(new cdk.Stack(new cdk.App(), "Empty"));
      expect(() => consistent(empty)).toThrow(
        /contains no AWS::BedrockAgentCore::Runtime/,
      );
      expect(consistent(empty, { allowNone: true })).toBe(0);
    });

    test("every runtime of the template is checked and every problem is reported", () => {
      const stack = new cdk.Stack(new cdk.App(), "Two", {
        env: { account: ACCOUNT, region: REGION },
      });
      const good = iam();
      for (const [id, environment] of [
        ["Serve", good.environmentVariables],
        ["Mcp", {}],
      ] as const) {
        new bedrockagentcore.Runtime(stack, id, {
          runtimeName: `coa_dev_${id.toLowerCase()}`,
          agentRuntimeArtifact:
            bedrockagentcore.AgentRuntimeArtifact.fromImageUri(IMAGE),
          authorizerConfiguration: good.authorizerConfiguration,
          requestHeaderConfiguration: good.requestHeaderConfiguration,
          environmentVariables: environment,
        });
      }
      let message = "";
      try {
        consistent(Template.fromStack(stack));
      } catch (error) {
        message = (error as Error).message;
      }
      expect(message).toMatch(
        /^Inconsistent AgentCore inbound authentication:/,
      );
      expect(message.match(/^- Mcp/gm)).toHaveLength(4); // mode, issuer, audience, JWKS
      expect(message).not.toMatch(/^- Serve/m);
    });
  });
});

describe("PublicEntry: API authentication by the entry (entry-iam)", () => {
  const AUTHORIZER = `arn:aws-cn:lambda:${REGION}:${ACCOUNT}:function:coa-dev-authorizer`;
  const API = `arn:aws-cn:execute-api:${REGION}:${ACCOUNT}:a1b2c3d4e5`;
  const ONTOLOGY_BUCKET = "arn:aws-cn:s3:::coa-dev-ontology-artifacts";
  const METRIC_BUCKET = "arn:aws-cn:s3:::coa-dev-metric-osi";

  const statementsOf = (template: Template) =>
    resourcesOf(template, "AWS::IAM::Policy")
      .filter(([id]) => id.startsWith("EntryTaskDefTaskRole"))
      .flatMap(([, policy]) => policy.Properties.PolicyDocument.Statement);
  const environmentOf = (template: Template) => {
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    );
    return Object.fromEntries(
      (
        taskDefinition.Properties.ContainerDefinitions[0].Environment as {
          Name: string;
          Value: unknown;
        }[]
      ).map(({ Name, Value }) => [Name, Value]),
    );
  };

  test("the default is passthrough: no variable, no extra parameter, no extra permission", () => {
    const { template, entry } = build();
    expect(entry.apiAuth).toBe("passthrough");
    expect(environmentOf(template)).not.toHaveProperty("ENTRY_API_AUTH");
    const text = JSON.stringify(statementsOf(template));
    for (const fragment of [
      "lambda:InvokeFunction",
      "execute-api:Invoke",
      "s3:PutObject",
      "authorizer-function-arn",
      "download-bucket",
    ]) {
      expect(text).not.toContain(fragment);
    }
    // ...and the template is the same as with the prop spelled out.
    expect(build({ apiAuth: "passthrough" }).template.toJSON()).toEqual(
      template.toJSON(),
    );
    for (const grant of [
      () => entry.grantInvokeAuthorizer(AUTHORIZER),
      () => entry.grantInvokeApi(API),
      () => entry.grantDownloadStore("ontology", ONTOLOGY_BUCKET),
    ]) {
      expect(grant).toThrow(/not in entry-iam mode/);
    }
  });

  test("entry-iam sets the mode and lets the task read its three further parameters", () => {
    const { template } = build({ apiAuth: "entry-iam" });
    expect(environmentOf(template).ENTRY_API_AUTH).toBe("entry-iam");
    const read = statementsOf(template).find(
      (statement: { Sid?: string }) => statement.Sid === "ReadEntryParameters",
    );
    const resources = JSON.stringify(read.Resource);
    for (const leaf of [
      "api-invoke-url",
      "serve-runtime-arn",
      "mcp-runtime-arn",
      "ca-certificate",
      "authorizer-function-arn",
      "download-bucket-ontology",
      "download-bucket-metric",
    ]) {
      expect(resources).toContain(`/coa/dev/entry/${leaf}`);
    }
    expect(read.Resource).toHaveLength(7);
    expect(resources).not.toContain("api-gateway-id");
    // Without a grant the mode alone gives no permission on Lambda, the API or a bucket.
    const text = JSON.stringify(statementsOf(template));
    expect(text).not.toContain("lambda:InvokeFunction");
    expect(text).not.toContain("execute-api:Invoke");
  });

  test("the grants are exactly the statements of the contract (api-auth.md §6.2, §7.5)", () => {
    const { template } = build({ apiAuth: "entry-iam" }, {}, ({ entry }) => {
      entry.grantInvokeAuthorizer(AUTHORIZER);
      entry.grantInvokeApi(API);
      entry.grantDownloadStore("ontology", ONTOLOGY_BUCKET);
      entry.grantDownloadStore("metric", METRIC_BUCKET);
    });
    const bySid = Object.fromEntries(
      statementsOf(template)
        .filter((statement: { Sid?: string }) => statement.Sid)
        .map((statement: Record<string, any>) => [statement.Sid, statement]),
    );
    expect(bySid.InvokeApiAuthorizer).toEqual({
      Sid: "InvokeApiAuthorizer",
      Effect: "Allow",
      Action: "lambda:InvokeFunction",
      Resource: [AUTHORIZER, `${AUTHORIZER}:*`],
    });
    expect(bySid.InvokePrivateApi).toEqual({
      Sid: "InvokePrivateApi",
      Effect: "Allow",
      Action: "execute-api:Invoke",
      Resource: `${API}/*`,
    });
    expect(bySid.ReadOntologyDownloads).toEqual({
      Sid: "ReadOntologyDownloads",
      Effect: "Allow",
      Action: "s3:GetObject",
      Resource: [
        `${ONTOLOGY_BUCKET}/proposals/*`,
        `${ONTOLOGY_BUCKET}/downloads/*`,
        `${ONTOLOGY_BUCKET}/download-tickets/*`,
      ],
    });
    expect(bySid.ReadMetricDownloads.Resource).toEqual([
      `${METRIC_BUCKET}/*/exports/*`,
      `${METRIC_BUCKET}/download-tickets/*`,
    ]);
    for (const [sid, bucket] of [
      ["ClaimOntologyDownloadTickets", ONTOLOGY_BUCKET],
      ["ClaimMetricDownloadTickets", METRIC_BUCKET],
    ]) {
      expect(bySid[sid]).toEqual({
        Sid: sid,
        Effect: "Allow",
        Action: "s3:PutObject",
        Resource: `${bucket}/download-tickets/*`,
      });
    }
    for (const [sid, bucket] of [
      ["ListOntologyDownloadTickets", ONTOLOGY_BUCKET],
      ["ListMetricDownloadTickets", METRIC_BUCKET],
    ]) {
      expect(bySid[sid]).toEqual({
        Sid: sid,
        Effect: "Allow",
        Action: "s3:ListBucket",
        Resource: bucket,
        Condition: { StringLike: { "s3:prefix": ["download-tickets/*"] } },
      });
    }
    // Nothing wider on either bucket: no whole-bucket read, no delete, no wildcard action.
    const onBuckets = statementsOf(template).filter(
      (statement: { Resource: unknown }) =>
        JSON.stringify(statement.Resource).includes("coa-dev-ontology") ||
        JSON.stringify(statement.Resource).includes("coa-dev-metric"),
    );
    expect(onBuckets).toHaveLength(6);
    for (const statement of onBuckets) {
      expect(["s3:GetObject", "s3:PutObject", "s3:ListBucket"]).toContain(
        statement.Action,
      );
      expect(JSON.stringify(statement.Resource)).not.toMatch(
        /s3:::[a-z-]+\/\*"/,
      );
    }
  });

  test("the statement builders can be attached from another stack instead", () => {
    const names = [
      ...entryAuthorizerInvokeStatements(AUTHORIZER),
      ...entryApiInvokeStatements(API),
      ...entryDownloadStoreStatements("ontology", ONTOLOGY_BUCKET),
      ...entryDownloadStoreStatements("metric", METRIC_BUCKET),
    ].map((statement) => statement.sid);
    expect(names).toEqual([
      "InvokeApiAuthorizer",
      "InvokePrivateApi",
      "ReadOntologyDownloads",
      "ClaimOntologyDownloadTickets",
      "ListOntologyDownloadTickets",
      "ReadMetricDownloads",
      "ClaimMetricDownloadTickets",
      "ListMetricDownloadTickets",
    ]);
  });

  test("what entry-iam gives the integration Lambdas and the API's resource policy: the task role", () => {
    const { stack, entry } = build({ apiAuth: "entry-iam" });
    const caller = entry.apiCaller;
    expect(stack.resolve(caller.roleArn)).toEqual({
      "Fn::GetAtt": [expect.stringMatching(/^EntryTaskDefTaskRole/), "Arn"],
    });
    expect(stack.resolve(caller.roleId)).toEqual({
      "Fn::GetAtt": [expect.stringMatching(/^EntryTaskDefTaskRole/), "RoleId"],
    });
  });

  test("the mode cannot be set or bent through the environment prop, and a typo is refused", () => {
    for (const name of [
      "ENTRY_API_AUTH",
      "ENTRY_LAMBDA_ENDPOINT",
      "ENTRY_API_CONNECT_URL",
    ]) {
      expect(() => build({ environment: { [name]: "x" } })).toThrow(
        /set by the construct/,
      );
    }
    expect(() => build({ apiAuth: "iam" as "entry-iam" })).toThrow(
      /unsupported apiAuth/,
    );
  });

  test("in entry-iam mode an invoke URL known at synth must be the API's own host name", () => {
    const register = (apiInvokeUrl: string, authorizerFunctionArn?: string) => {
      const stack = new cdk.Stack(
        new cdk.App({ context: { resource_prefix: "coa", env: "dev" } }),
        "B",
        { env: { account: ACCOUNT, region: REGION } },
      );
      return registerEntryBackends(stack, "Entry", {
        apiInvokeUrl,
        authorizerFunctionArn,
      });
    };
    const vpce = `https://vpce-00000000000000001-abcdefgh.execute-api.${REGION}.vpce.amazonaws.com.cn/prod`;
    for (const url of [
      vpce,
      `https://a1b2c3d4e5-vpce-00000000000000001.execute-api.${REGION}.amazonaws.com.cn/prod`,
      `https://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn`, // no stage
      `https://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn/prod/x`,
      `http://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn/prod`,
      "https://10.0.3.7/prod",
    ]) {
      expect(() => register(url, AUTHORIZER)).toThrow(/private DNS/);
    }
    for (const url of [
      `https://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn/prod`,
      `https://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn/prod/`,
      "https://a1b2c3d4e5.execute-api.us-east-1.amazonaws.com/v1",
    ]) {
      expect(register(url, AUTHORIZER)).toHaveLength(2);
    }
    // A deploy-time value cannot be inspected; the entry checks it at run time.
    const api = new cdk.CfnParameter(new cdk.Stack(new cdk.App(), "P"), "Url")
      .valueAsString;
    expect(() => register(api, AUTHORIZER)).not.toThrow();
    // The default mode takes either form.
    expect(register(vpce)).toHaveLength(1);
  });

  test("the phase-two stack registers the authorizer and the two buckets", () => {
    const app = new cdk.App({
      context: { resource_prefix: "coa", env: "dev" },
    });
    const stack = new cdk.Stack(app, "Backends", {
      env: { account: ACCOUNT, region: REGION },
    });
    registerEntryBackends(stack, "Entry", {
      apiInvokeUrl: `https://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn/prod`,
      authorizerFunctionArn: AUTHORIZER,
      downloadBucketOntology: "coa-dev-ontology-artifacts",
      downloadBucketMetric: "coa-dev-metric-osi",
    });
    const parameters = Object.fromEntries(
      resourcesOf(Template.fromStack(stack), "AWS::SSM::Parameter").map(
        ([, parameter]) => [
          parameter.Properties.Name,
          parameter.Properties.Value,
        ],
      ),
    );
    expect(parameters).toEqual({
      "/coa/dev/entry/api-invoke-url": `https://a1b2c3d4e5.execute-api.${REGION}.amazonaws.com.cn/prod`,
      "/coa/dev/entry/authorizer-function-arn": AUTHORIZER,
      "/coa/dev/entry/download-bucket-ontology": "coa-dev-ontology-artifacts",
      "/coa/dev/entry/download-bucket-metric": "coa-dev-metric-osi",
    });
    expect(entryParameterNames(stack)).not.toHaveProperty("apiGatewayId");
  });
});

describe("with the real identity provider construct (constructs/cn/idp)", () => {
  // No stand-in: the entry, the provider and a runtime wired exactly as interfaces/idp.md and entry.md say.
  const app = new cdk.App({ context: { resource_prefix: "coa", env: "dev" } });
  const stack = new cdk.Stack(app, "EntryWithIdp", {
    env: { account: ACCOUNT, region: REGION },
  });
  const vpc = new ec2.Vpc(stack, "Vpc", {
    maxAzs: 2,
    natGateways: 1,
    subnetConfiguration: [
      { name: "public", subnetType: ec2.SubnetType.PUBLIC },
      { name: "private", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
    ],
  });
  const namespace = new servicediscovery.PrivateDnsNamespace(stack, "Ns", {
    name: "coa-dev.local",
    vpc,
  });
  const address = new EntryAddress(stack, "Address", ADDRESS);
  const idp = new SelfHostedIdp(stack, "Idp", {
    vpc,
    cloudMapNamespace: namespace,
    entryOrigin: address.origin,
    launchpadOrigin: "https://203.0.113.20:8443",
    initialAdminEmail: "admin@example.com",
    image: ecs.ContainerImage.fromRegistry("example.invalid/keycloak:test"),
    jwksListenerImage: ecs.ContainerImage.fromRegistry(
      "example.invalid/jwks-proxy:test",
    ),
  });
  const entry = new PublicEntry(stack, "Entry", {
    vpc,
    address,
    image: ecs.ContainerImage.fromRegistry("example.invalid/coa-entry:test"),
    idpOrigin: idp.internalOrigin,
    tokenVerification: {
      issuerUrl: idp.issuerUrl,
      mcpClientIds: [IDP_MCP_CLIENT_ID],
      console: {
        audience: IDP_CONSOLE_AUDIENCE,
        authorizedParties: [LAUNCHPAD_CLIENT_ID],
        addresses: ["203.0.113.30"],
        userinfoUrl: idp.internalUserinfoUrl,
      },
      jwksUri: idp.internalJwksUri,
      internalJwksDomain: idp.internalJwksDomain,
    },
  });
  idp.allowFrom(entry); // forwarding /idp/… : Keycloak's own port
  idp.allowJwksFrom(entry); // signing keys: the JWKS-only listener
  const runtimeGroup = new ec2.SecurityGroup(stack, "RuntimeSG", { vpc });
  idp.allowJwksFrom(runtimeGroup);
  new bedrockagentcore.Runtime(stack, "Serve", {
    runtimeName: "coa_dev_context_manager",
    agentRuntimeArtifact: bedrockagentcore.AgentRuntimeArtifact.fromImageUri(
      `${ACCOUNT}.dkr.ecr.${REGION}.amazonaws.com.cn/coa:1`,
    ),
    ...agentCoreRuntimeInboundAuth({
      issuerUrl: idp.issuerUrl,
      allowedAudience: [IDP_CONSOLE_AUDIENCE, IDP_MCP_CLIENT_ID],
      jwksUri: idp.internalJwksUri,
      internalJwksDomain: idp.internalJwksDomain,
      environmentVariables: { AWS_REGION: REGION },
    }),
  });
  const template = Template.fromStack(stack);
  const environmentOf = (logicalIdPrefix: string) => {
    const [[, taskDefinition]] = resourcesOf(
      template,
      "AWS::ECS::TaskDefinition",
    ).filter(([id]) => id.startsWith(logicalIdPrefix));
    return Object.fromEntries(
      (
        taskDefinition.Properties.ContainerDefinitions[0].Environment as {
          Name: string;
          Value: unknown;
        }[]
      ).map(({ Name, Value }) => [Name, Value]),
    );
  };
  const ingressFromEntry = (port: number) =>
    resourcesOf(template, "AWS::EC2::SecurityGroupIngress").filter(
      ([, resource]) =>
        resource.Properties.FromPort === port &&
        JSON.stringify(resource.Properties.GroupId).includes("Idp") &&
        JSON.stringify(resource.Properties.SourceSecurityGroupId).includes(
          "EntryServiceSG",
        ),
    );

  test("the entry forwards to Keycloak's port and fetches keys from the JWKS-only listener", () => {
    const environment = environmentOf("Entry");
    expect(environment.ENTRY_IDP_ORIGIN).toBe(
      `http://idp.coa-dev.local:${IDP_CONTAINER_PORT}`,
    );
    expect(environment.ENTRY_OIDC_JWKS_URI).toBe(
      `http://idp.coa-dev.local:${IDP_JWKS_PORT}/idp/realms/platform/protocol/openid-connect/certs`,
    );
    expect(environment.ENTRY_OIDC_INTERNAL_JWKS_DOMAINS).toBe("coa-dev.local");
    expect(environment.ENTRY_OIDC_MCP_AUDIENCES).toBe("coa-mcp-cli");
    expect(environment.ENTRY_OIDC_CONSOLE_AUDIENCE).toBe("coa-console");
    expect(environment.ENTRY_OIDC_CONSOLE_AUTHORIZED_PARTIES).toBe(
      "launchpad-web",
    );
    expect(environment.ENTRY_OIDC_CONSOLE_ADDRESSES).toBe("203.0.113.30");
    expect([IDP_CONTAINER_PORT, IDP_JWKS_PORT]).toEqual([8080, 8081]);
  });

  test("issuer: the entry, the provider and the runtime hold the same string", () => {
    const entryIssuer = environmentOf("Entry").ENTRY_OIDC_ISSUER;
    const [[, runtime]] = resourcesOf(
      template,
      "AWS::BedrockAgentCore::Runtime",
    );
    expect(JSON.stringify(entryIssuer)).toContain("/idp/realms/platform");
    // … and the entry forwards the realm that issuer names: the one fixed name, not a variable.
    expect(environmentOf("Entry")).not.toHaveProperty("ENTRY_IDP_REALM");
    expect(runtime.Properties.EnvironmentVariables.JWT_ISSUER_URL).toEqual(
      entryIssuer,
    );
    // The provider's public base is the issuer minus the realm path: same Elastic IP, same port, no host name.
    const publicBase = environmentOf("Idp").KC_HOSTNAME;
    expect(JSON.stringify(entryIssuer)).toBe(
      JSON.stringify(publicBase).replace(/\/idp"/, '/idp/realms/platform"'),
    );
  });

  test("security groups: the entry on both ports, a verifier on the JWKS port only", () => {
    expect(ingressFromEntry(IDP_CONTAINER_PORT)).toHaveLength(1);
    expect(ingressFromEntry(IDP_JWKS_PORT)).toHaveLength(1);
    const fromRuntime = resourcesOf(
      template,
      "AWS::EC2::SecurityGroupIngress",
    ).filter(([, resource]) =>
      JSON.stringify(resource.Properties.SourceSecurityGroupId).includes(
        "RuntimeSG",
      ),
    );
    expect(fromRuntime.map(([, r]) => r.Properties.FromPort)).toEqual([
      IDP_JWKS_PORT,
    ]);
  });

  test("the runtime verifies against the JWKS-only listener, and the wiring is consistent", () => {
    const [[, runtime]] = resourcesOf(
      template,
      "AWS::BedrockAgentCore::Runtime",
    );
    expect(runtime.Properties.EnvironmentVariables).toMatchObject({
      AGENTCORE_INBOUND_AUTH: "iam",
      JWT_CLIENT_ID: "coa-console,coa-mcp-cli",
      JWT_JWKS_URI:
        "http://idp.coa-dev.local:8081/idp/realms/platform/protocol/openid-connect/certs",
      COA_OIDC_INTERNAL_JWKS_DOMAINS: "coa-dev.local",
      AWS_REGION: REGION,
    });
    expect(
      assertRuntimeInboundAuthConsistent(template, {
        partition: "aws-cn",
      }),
    ).toBe(1);
  });
});

describe("helpers for wiring", () => {
  const app = new cdk.App({ context: { resource_prefix: "coa", env: "dev" } });
  const stack = new cdk.Stack(app, "Wiring", {
    env: { account: ACCOUNT, region: REGION },
  });

  test("parameter names follow the entry contract", () => {
    expect(entryParameterNames(stack)).toEqual({
      prefix: "/coa/dev/entry",
      apiInvokeUrl: "/coa/dev/entry/api-invoke-url",
      serveRuntimeArn: "/coa/dev/entry/serve-runtime-arn",
      mcpRuntimeArn: "/coa/dev/entry/mcp-runtime-arn",
      caCertificate: "/coa/dev/entry/ca-certificate",
      authorizerFunctionArn: "/coa/dev/entry/authorizer-function-arn",
      downloadBucketOntology: "/coa/dev/entry/download-bucket-ontology",
      downloadBucketMetric: "/coa/dev/entry/download-bucket-metric",
    });
  });

  test("registerEntryBackends writes only the parameters it is given", () => {
    registerEntryBackends(stack, "Api", {
      apiInvokeUrl:
        "https://abc123.execute-api.cn-northwest-1.example.test/prod",
    });
    registerEntryBackends(stack, "Runtimes", {
      serveRuntimeArn: `arn:aws-cn:bedrock-agentcore:${REGION}:${ACCOUNT}:runtime/coa_dev_context_manager-Ab12`,
      mcpRuntimeArn: `arn:aws-cn:bedrock-agentcore:${REGION}:${ACCOUNT}:runtime/coa_dev_mcp_server-Cd34`,
    });
    const template = Template.fromStack(stack);
    template.resourceCountIs("AWS::SSM::Parameter", 3);
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/dev/entry/api-invoke-url",
      Type: "String",
      Value: "https://abc123.execute-api.cn-northwest-1.example.test/prod",
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/dev/entry/serve-runtime-arn",
    });
    template.hasResourceProperties("AWS::SSM::Parameter", {
      Name: "/coa/dev/entry/mcp-runtime-arn",
    });
  });

  test("origin", () => {
    expect(entryOrigin("203.0.113.10")).toBe("https://203.0.113.10:8443");
    expect(entryOrigin("203.0.113.10", 9443)).toBe("https://203.0.113.10:9443");
  });

  test("runtime-config keys are same-origin paths", () => {
    expect(entryRuntimeConfig()).toEqual({
      apiEndpoint: "/api",
      agentCoreEndpoint: "/agentcore/serve/",
      mcpEndpoint: "/agentcore/mcp/",
      entryCaCertificateUrl: "/downloads/coa-entry-ca.pem",
    });
    expect(ENTRY_PATHS.health).toBe("/healthz");
  });

  test("callers that are not runtimes are told the mode is iam", () => {
    expect(AGENTCORE_INBOUND_AUTH_ENVIRONMENT).toEqual({
      [AGENTCORE_INBOUND_AUTH_ENV]: "iam",
    });
  });

  test("header name and mode variable are the ones the run-time module defines", () => {
    // One definition (libs/common/src/coa_common/agentcore_inbound.py); the constructs carry the literals
    // because CDK cannot import Python. This comparison keeps them from drifting.
    const source = readFileSync(
      join(
        __dirname,
        "../../../../../libs/common/src/coa_common/agentcore_inbound.py",
      ),
      "utf8",
    );
    expect(/^FORWARDED_TOKEN_HEADER = "([^"]+)"$/m.exec(source)?.[1]).toBe(
      FORWARDED_USER_TOKEN_HEADER,
    );
    expect(/^INBOUND_AUTH_ENV = "([^"]+)"$/m.exec(source)?.[1]).toBe(
      AGENTCORE_INBOUND_AUTH_ENV,
    );
    const entrySource = readFileSync(
      join(__dirname, "../../../../../entry/src/coa_entry/__init__.py"),
      "utf8",
    );
    expect(/^FORWARDED_TOKEN_HEADER = "([^"]+)"$/m.exec(entrySource)?.[1]).toBe(
      FORWARDED_USER_TOKEN_HEADER,
    );
  });

  test("the forwarded header satisfies AgentCore's naming rule", () => {
    expect(FORWARDED_USER_TOKEN_HEADER).toMatch(
      /^X-Amzn-Bedrock-AgentCore-Runtime-Custom-[A-Za-z0-9-]+$/,
    );
  });

  test("the CORS rule carries the port-bearing origin", () => {
    expect(
      entryCorsRule("https://203.0.113.10:8443", [s3.HttpMethods.PUT], {
        allowedHeaders: ["Content-Type"],
      }),
    ).toEqual({
      allowedOrigins: ["https://203.0.113.10:8443"],
      allowedMethods: ["PUT"],
      allowedHeaders: ["Content-Type"],
      exposedHeaders: undefined,
      maxAge: 3600,
    });
  });
});
