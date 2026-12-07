// Copyright 2026 dawei008
// SPDX-License-Identifier: Apache-2.0

import * as cdk from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as logs from "aws-cdk-lib/aws-logs";
import { Match, Template } from "aws-cdk-lib/assertions";
import {
  GRAPHRAG_INDEX_PATTERNS,
  OpenSearchDomain,
  OpenSearchDomainProps,
  estimateHnswVectorCapacity,
  grantVectorIndexAccess,
  opensearchDomainName,
} from "../../../lib/constructs/cn/opensearch-domain";

const ACCOUNT = "111122223333";
const CN_ENV = { account: ACCOUNT, region: "cn-northwest-1" };

interface Fixture {
  stack: cdk.Stack;
  vpc: ec2.Vpc;
  consumer: ec2.SecurityGroup;
  domain: OpenSearchDomain;
  template: () => Template;
}

function build(
  props: Partial<OpenSearchDomainProps> = {},
  options: { context?: Record<string, string>; env?: cdk.Environment } = {},
): Fixture {
  const app = new cdk.App({ context: options.context });
  const stack = new cdk.Stack(app, "TestStack", { env: options.env });
  const vpc = new ec2.Vpc(stack, "Vpc", {
    maxAzs: 3,
    subnetConfiguration: [
      { name: "public", subnetType: ec2.SubnetType.PUBLIC },
      { name: "private", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
    ],
  });
  const consumer = new ec2.SecurityGroup(stack, "ConsumerSG", { vpc });
  const domain = new OpenSearchDomain(stack, "Vectors", {
    vpc,
    consumerSecurityGroups: [consumer],
    ...props,
  });
  return {
    stack,
    vpc,
    consumer,
    domain,
    template: () => Template.fromStack(stack),
  };
}

function domainResource(template: Template): any {
  const domains = template.findResources("AWS::OpenSearchService::Domain");
  expect(Object.keys(domains)).toHaveLength(1);
  return Object.values(domains)[0];
}

describe("OpenSearchDomain: private, encrypted, IAM-only", () => {
  it("places the domain in private subnets of the VPC", () => {
    const { template, stack, vpc } = build();
    const props = domainResource(template()).Properties;
    expect(props.VPCOptions.SubnetIds).toHaveLength(1);
    expect(props.VPCOptions.SubnetIds).toEqual([
      stack.resolve(vpc.privateSubnets[0].subnetId),
    ]);
    expect(props.VPCOptions.SecurityGroupIds).toHaveLength(1);
  });

  it("refuses a public subnet", () => {
    expect(() =>
      build({ vpcSubnets: { subnetType: ec2.SubnetType.PUBLIC } }),
    ).toThrow(/public subnet/);
  });

  it("encrypts at rest and between nodes", () => {
    const { template } = build();
    template().hasResourceProperties("AWS::OpenSearchService::Domain", {
      EncryptionAtRestOptions: { Enabled: true },
      NodeToNodeEncryptionOptions: { Enabled: true },
    });
  });

  it("uses a customer key for encryption at rest when one is given", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "KeyStack");
    const vpc = new ec2.Vpc(stack, "Vpc");
    const key = new kms.Key(stack, "Key");
    new OpenSearchDomain(stack, "Vectors", { vpc, encryptionKey: key });
    Template.fromStack(stack).hasResourceProperties(
      "AWS::OpenSearchService::Domain",
      {
        EncryptionAtRestOptions: {
          Enabled: true,
          KmsKeyId: stack.resolve(key.keyId),
        },
      },
    );
  });

  it("accepts HTTPS only, TLS 1.2 or later with forward secrecy", () => {
    const { template } = build();
    template().hasResourceProperties("AWS::OpenSearchService::Domain", {
      DomainEndpointOptions: {
        EnforceHTTPS: true,
        TLSSecurityPolicy: "Policy-Min-TLS-1-2-PFS-2023-10",
      },
    });
  });

  it("grants data access to IAM principals of this account only", () => {
    const { template } = build({ domainName: "coa-dev-vector-store" });
    const policy = domainResource(template()).Properties.AccessPolicies;
    expect(policy.Statement).toHaveLength(2);
    const [statement] = policy.Statement;
    expect(statement.Effect).toBe("Allow");
    expect(statement.Action).toBe("es:ESHttp*");
    // A named principal, never "*": the domain then rejects unsigned requests.
    expect(JSON.stringify(statement.Principal)).not.toContain('"*"');
    // The only statement with a wildcard principal is the Deny.
    expect(
      policy.Statement.filter((st: any) => st.Effect === "Allow"),
    ).toHaveLength(1);
    expect(statement.Principal).toEqual({
      AWS: {
        "Fn::Join": [
          "",
          [
            "arn:",
            { Ref: "AWS::Partition" },
            ":iam::",
            { Ref: "AWS::AccountId" },
            ":root",
          ],
        ],
      },
    });
    expect(statement.Resource).toEqual({
      "Fn::Join": [
        "",
        [
          "arn:",
          { Ref: "AWS::Partition" },
          ":es:",
          { Ref: "AWS::Region" },
          ":",
          { Ref: "AWS::AccountId" },
          ":domain/coa-dev-vector-store/*",
        ],
      ],
    });
    expect(statement.Condition).toBeUndefined();
  });

  it("has no fine-grained access control and no internal user database", () => {
    const { template } = build();
    const props = domainResource(template()).Properties;
    expect(props.AdvancedSecurityOptions).toBeUndefined();
    expect(props.CognitoOptions).toBeUndefined();
  });

  it("admits only the consumer security groups, on 443", () => {
    const { template, stack, consumer, domain } = build();
    const t = template();
    const ingress = Object.values(
      t.findResources("AWS::EC2::SecurityGroupIngress"),
    ).map((r: any) => r.Properties);
    expect(ingress).toEqual([
      {
        GroupId: stack.resolve(domain.securityGroup.securityGroupId),
        IpProtocol: "tcp",
        FromPort: 443,
        ToPort: 443,
        SourceSecurityGroupId: stack.resolve(consumer.securityGroupId),
        Description: "HTTPS to the OpenSearch vector store",
      },
    ]);

    // The domain's own group has no inline ingress and no CIDR ingress at all.
    const groups = t.findResources("AWS::EC2::SecurityGroup", {
      Properties: { GroupDescription: Match.stringLikeRegexp("OpenSearch") },
    });
    expect(Object.keys(groups)).toHaveLength(1);
    expect(
      (Object.values(groups)[0] as any).Properties.SecurityGroupIngress,
    ).toBeUndefined();
    expect(JSON.stringify(ingress)).not.toContain("0.0.0.0/0");
  });

  it("does not let the domain open connections", () => {
    const { template } = build();
    const groups = template().findResources("AWS::EC2::SecurityGroup", {
      Properties: { GroupDescription: Match.stringLikeRegexp("OpenSearch") },
    });
    const egress = (Object.values(groups)[0] as any).Properties
      .SecurityGroupEgress;
    // CDK's placeholder for "no outbound": one unreachable ICMP rule.
    expect(egress).toEqual([
      expect.objectContaining({ CidrIp: "255.255.255.255/32" }),
    ]);
  });

  it("uses a security group the caller supplies instead of creating one", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "SgStack");
    const vpc = new ec2.Vpc(stack, "Vpc");
    const existing = new ec2.SecurityGroup(stack, "Existing", {
      vpc,
      description: "existing vector-store group",
    });
    const domain = new OpenSearchDomain(stack, "Vectors", {
      vpc,
      securityGroup: existing,
    });
    const template = Template.fromStack(stack);
    expect(domain.securityGroup).toBe(existing);
    template.resourceCountIs("AWS::EC2::SecurityGroup", 1);
    expect(
      domainResource(template).Properties.VPCOptions.SecurityGroupIds,
    ).toEqual([stack.resolve(existing.securityGroupId)]);
  });

  it("adds an ingress rule for a consumer in another scope", () => {
    const { stack, vpc, domain, template } = build({
      consumerSecurityGroups: [],
    });
    const later = new ec2.SecurityGroup(stack, "LaterSG", { vpc });
    domain.allowConnectionsFrom(stack, "FromLater", later, "later consumer");
    template().hasResourceProperties("AWS::EC2::SecurityGroupIngress", {
      GroupId: stack.resolve(domain.securityGroup.securityGroupId),
      SourceSecurityGroupId: stack.resolve(later.securityGroupId),
      FromPort: 443,
      ToPort: 443,
      IpProtocol: "tcp",
      Description: "later consumer",
    });
  });

  it("creates no custom resource and no Lambda", () => {
    const { template } = build();
    const t = template();
    t.resourceCountIs("AWS::Lambda::Function", 0);
    t.resourceCountIs("AWS::CloudFormation::CustomResource", 0);
    const types = Object.values(t.toJSON().Resources).map((r: any) => r.Type);
    expect(types.filter((type: string) => type.startsWith("Custom::"))).toEqual(
      [],
    );
  });
});

describe("OpenSearchDomain: sizing and version", () => {
  it("defaults to one small node for evaluation", () => {
    const { template } = build();
    const props = domainResource(template()).Properties;
    expect(props.EngineVersion).toBe("OpenSearch_3.9");
    expect(props.ClusterConfig).toEqual({
      InstanceType: "t3.medium.search",
      InstanceCount: 1,
      DedicatedMasterEnabled: false,
      ZoneAwarenessEnabled: false,
      MultiAZWithStandbyEnabled: false,
    });
    expect(props.EBSOptions).toEqual({
      EBSEnabled: true,
      VolumeType: "gp3",
      VolumeSize: 20,
    });
  });

  it("takes instance type, count, volume and version from props", () => {
    const { template } = build({
      dataNodeInstanceType: "r7g.large.search",
      dataNodeCount: 2,
      volumeSizeGiB: 100,
      engineVersion: "OpenSearch_3.7",
    });
    const props = domainResource(template()).Properties;
    expect(props.EngineVersion).toBe("OpenSearch_3.7");
    expect(props.ClusterConfig).toEqual({
      InstanceType: "r7g.large.search",
      InstanceCount: 2,
      DedicatedMasterEnabled: false,
      ZoneAwarenessEnabled: true,
      ZoneAwarenessConfig: { AvailabilityZoneCount: 2 },
      MultiAZWithStandbyEnabled: false,
    });
    expect(props.EBSOptions.VolumeSize).toBe(100);
    expect(props.VPCOptions.SubnetIds).toHaveLength(2);
  });

  it("spreads three nodes over three zones when asked", () => {
    // A concrete environment gives the test VPC three zones.
    const { template } = build(
      { dataNodeCount: 3, availabilityZoneCount: 3 },
      { env: CN_ENV },
    );
    const props = domainResource(template()).Properties;
    expect(props.ClusterConfig.ZoneAwarenessConfig).toEqual({
      AvailabilityZoneCount: 3,
    });
    expect(props.VPCOptions.SubnetIds).toHaveLength(3);
  });

  it.each([
    [{ dataNodeCount: 0 }, /dataNodeCount/],
    [{ dataNodeCount: 3 }, /multiple of the 2 Availability Zones/],
    [{ dataNodeCount: 1, availabilityZoneCount: 2 }, /multiple of the 2/],
    [{ dataNodeCount: 4, availabilityZoneCount: 4 }, /availabilityZoneCount/],
    [{ volumeSizeGiB: 5 }, /volumeSizeGiB/],
    [{ engineVersion: "3.9" }, /engineVersion/],
    [{ engineVersion: "Elasticsearch_7.10" }, /engineVersion/],
    [{ dataNodeInstanceType: "t3.medium" }, /dataNodeInstanceType/],
  ])("rejects %j", (props, message) => {
    expect(() => build(props as Partial<OpenSearchDomainProps>)).toThrow(
      message,
    );
  });

  it("fails when the VPC has fewer private subnets than zones asked for", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "NarrowStack");
    const vpc = new ec2.Vpc(stack, "Vpc", { maxAzs: 1 });
    expect(
      () => new OpenSearchDomain(stack, "Vectors", { vpc, dataNodeCount: 2 }),
    ).toThrow(/needs 2 subnets/);
  });

  it("estimates HNSW capacity for 1024-dimension vectors", () => {
    // 1.1 * (4 * 1024 + 8 * 16) = 4646.4 bytes per vector;
    // graphs get half of the RAM that is left after a heap of half the RAM.
    expect(estimateHnswVectorCapacity(2)).toBe(115545);
    expect(estimateHnswVectorCapacity(4)).toBe(231091);
    expect(estimateHnswVectorCapacity(16)).toBe(924364);
    expect(estimateHnswVectorCapacity(4, { replicas: 1 })).toBe(115545);
    expect(estimateHnswVectorCapacity(4, { dimension: 512, m: 16 })).toBe(
      448588,
    );
  });
});

describe("OpenSearchDomain: name, endpoint, removal", () => {
  it("names the domain after the deployment and exposes it as the index prefix", () => {
    const { template, domain } = build();
    expect(domain.domainName).toBe("coa-dev-vector-store");
    expect(domain.indexPrefix).toBe("coa-dev-vector-store");
    expect(domainResource(template()).Properties.DomainName).toBe(
      "coa-dev-vector-store",
    );
  });

  it("shortens a name that exceeds the 28-character limit, keeping it unique", () => {
    const app = new cdk.App({
      context: { resource_prefix: "semanticcontextlayer", env: "staging" },
    });
    const a = opensearchDomainName(app.node, "vector-store");
    const b = opensearchDomainName(app.node, "vector-stord");
    expect(a.length).toBeLessThanOrEqual(28);
    expect(a).toBe("semanticcontextlayer-835f85");
    expect(a).toMatch(/^[a-z][a-z0-9-]{2,27}$/);
    expect(a).not.toBe(b);
    expect(a.startsWith("semanticcontextlayer-")).toBe(true);
  });

  it.each(["Ab", "x", "1abc", "has_underscore", "a".repeat(29), "UPPER"])(
    "rejects the domain name %j",
    (name) => {
      expect(() => build({ domainName: name })).toThrow(/domainName/);
    },
  );

  it("exposes the endpoint with its scheme, as the collection endpoint has", () => {
    const { stack, domain } = build();
    expect(stack.resolve(domain.endpoint)).toEqual({
      "Fn::Join": [
        "",
        ["https://", { "Fn::GetAtt": [expect.any(String), "DomainEndpoint"] }],
      ],
    });
  });

  it("is kept unless the deployment is declared ephemeral, whatever its name", () => {
    for (const env of ["dev", "prod"]) {
      const kept = domainResource(build({}, { context: { env } }).template());
      expect(kept.DeletionPolicy).toBe("RetainExceptOnCreate");
      expect(kept.UpdateReplacePolicy).toBe("Retain");

      const ephemeral = domainResource(
        build({}, { context: { env, data_retention: "ephemeral" } }).template(),
      );
      expect(ephemeral.DeletionPolicy).toBe("Delete");
      expect(ephemeral.UpdateReplacePolicy).toBe("Delete");
    }
  });

  it("lets the caller override the removal policy", () => {
    const { template } = build({ removalPolicy: cdk.RemovalPolicy.DESTROY });
    expect(domainResource(template()).DeletionPolicy).toBe("Delete");
  });
});

describe("OpenSearchDomain: partition", () => {
  it("builds aws-cn ARNs in a China stack", () => {
    const { template, stack, domain } = build({}, { env: CN_ENV });
    expect(stack.resolve(domain.domainArn)).toBe(
      `arn:aws-cn:es:cn-northwest-1:${ACCOUNT}:domain/coa-dev-vector-store`,
    );
    const json = JSON.stringify(template().toJSON());
    expect(json).toContain(`arn:aws-cn:iam::${ACCOUNT}:root`);
    expect(json).not.toContain("arn:aws:");
  });

  it("uses the partition pseudo parameter in an environment-agnostic stack", () => {
    const { template } = build();
    const json = JSON.stringify(template().toJSON());
    expect(json).not.toContain("arn:aws:");
    expect(json).not.toContain("arn:aws-cn:");
  });
});

describe("principal restriction (explicit Deny in the domain policy)", () => {
  const ROLE_ARN = (name: string) => `arn:aws-cn:iam::${ACCOUNT}:role/${name}`;

  function denyStatement(
    props: Partial<OpenSearchDomainProps> = {},
    context?: Record<string, string>,
  ): any {
    const { template } = build(props, { env: CN_ENV, context });
    const statements =
      domainResource(template()).Properties.AccessPolicies.Statement;
    return statements.find((st: any) => st.Effect === "Deny");
  }

  it("is on by default and denies every principal outside the deployment's roles", () => {
    expect(denyStatement()).toEqual({
      Sid: "DenyPrincipalsOutsideTheDeployment",
      Effect: "Deny",
      Principal: { AWS: "*" },
      Action: "es:ESHttp*",
      Resource: `arn:aws-cn:es:cn-northwest-1:${ACCOUNT}:domain/coa-dev-vector-store/*`,
      Condition: {
        ArnNotLike: { "aws:PrincipalArn": [ROLE_ARN("coa-dev-*")] },
      },
    });
  });

  it("is on by default in the commercial partition too", () => {
    const { template } = build();
    const statements =
      domainResource(template()).Properties.AccessPolicies.Statement;
    expect(statements.map((st: any) => st.Effect)).toEqual(["Allow", "Deny"]);
  });

  it("follows the deployment's prefix and environment", () => {
    const deny = denyStatement({}, { resource_prefix: "scl", env: "staging" });
    expect(deny.Condition.ArnNotLike["aws:PrincipalArn"]).toEqual([
      ROLE_ARN("scl-staging-*"),
    ]);
  });

  it("admits listed operators next to the deployment's roles", () => {
    const deny = denyStatement({
      principalRestriction: {
        roleNamePatterns: ["coa-dev-*", "coa-shared-runtime"],
        operatorPrincipalArns: [
          ROLE_ARN("Admin"),
          `arn:aws-cn:iam::${ACCOUNT}:user/deployer`,
        ],
      },
    });
    expect(deny.Condition.ArnNotLike["aws:PrincipalArn"]).toEqual([
      ROLE_ARN("coa-dev-*"),
      ROLE_ARN("coa-shared-runtime"),
      ROLE_ARN("Admin"),
      `arn:aws-cn:iam::${ACCOUNT}:user/deployer`,
    ]);
  });

  it("can be switched off for an account that holds only this deployment", () => {
    expect(
      denyStatement({ principalRestriction: { enabled: false } }),
    ).toBeUndefined();
  });

  it.each([[[]], [["*"]], [["a/b"]], [["has space"]], [["a*b"]]])(
    "rejects the role-name patterns %j",
    (patterns) => {
      expect(() =>
        build({ principalRestriction: { roleNamePatterns: patterns } }),
      ).toThrow(/role-name pattern|roleNamePatterns/);
    },
  );
});

describe("log publishing", () => {
  it("publishes nothing by default", () => {
    const { template } = build();
    expect(
      domainResource(template()).Properties.LogPublishingOptions,
    ).toBeUndefined();
  });

  it("publishes the log types it is given and creates no Logs resource policy", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "LogStack");
    const vpc = new ec2.Vpc(stack, "Vpc");
    const application = new logs.LogGroup(stack, "AppLogs");
    const slow = new logs.LogGroup(stack, "SlowLogs");
    new OpenSearchDomain(stack, "Vectors", {
      vpc,
      logPublishing: {
        applicationLogGroup: application,
        searchSlowLogGroup: slow,
      },
    });
    const template = Template.fromStack(stack);
    expect(domainResource(template).Properties.LogPublishingOptions).toEqual({
      ES_APPLICATION_LOGS: {
        Enabled: true,
        CloudWatchLogsLogGroupArn: stack.resolve(application.logGroupArn),
      },
      SEARCH_SLOW_LOGS: {
        Enabled: true,
        CloudWatchLogsLogGroupArn: stack.resolve(slow.logGroupArn),
      },
    });
    template.resourceCountIs("AWS::Logs::ResourcePolicy", 0);
    template.resourceCountIs("AWS::Lambda::Function", 0);
  });
});

describe("grants", () => {
  const ARN = `arn:aws-cn:es:cn-northwest-1:${ACCOUNT}:domain/coa-dev-vector-store`;
  const ONE_INDEX_PER_REQUEST = [
    `${ARN}/*,*`,
    `${ARN}/*%2C*`,
    `${ARN}/*%2c*`,
    `${ARN}/*\${*}*`,
    `${ARN}/*%2A*`,
    `${ARN}/*%2a*`,
  ];

  function statementsFor(
    attach: (role: iam.Role, domain: OpenSearchDomain) => void,
  ): any[] {
    const { stack, domain, template } = build({}, { env: CN_ENV });
    const role = new iam.Role(stack, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    attach(role, domain);
    const policies = template().findResources("AWS::IAM::Policy");
    expect(Object.keys(policies)).toHaveLength(1);
    return (Object.values(policies)[0] as any).Properties.PolicyDocument
      .Statement;
  }

  /**
   * IAM's matching of a request against identity-policy statements, enough for
   * `es:ESHttp*` on a path: `*` matches any run of characters, `${*}` a literal
   * asterisk; an explicit Deny wins.
   */
  function allows(statements: any[], method: string, path: string): boolean {
    const action = `es:ESHttp${method}`;
    const resource = `${ARN}${path}`;
    const toRegex = (pattern: string) =>
      new RegExp(
        "^" +
          pattern
            .split("${*}")
            .map((part) =>
              part
                .split("*")
                .map((piece) => piece.replace(/[.+?^${}()|[\]\\]/g, "\\$&"))
                .join(".*"),
            )
            .join("\\*") +
          "$",
      );
    const matches = (st: any) =>
      [st.Action].flat().some((a: string) => toRegex(a).test(action)) &&
      [st.Resource].flat().some((r: string) => toRegex(r).test(resource));
    if (statements.some((st) => st.Effect === "Deny" && matches(st))) {
      return false;
    }
    return statements.some((st) => st.Effect === "Allow" && matches(st));
  }

  it("read: GET and HEAD on the indexes, POST only to _search, one index per request", () => {
    const statements = statementsFor((role, domain) =>
      domain.grantIndexRead(role, "chunk_*", "topic_*"),
    );
    expect(statements).toEqual([
      {
        Effect: "Allow",
        Action: ["es:ESHttpGet", "es:ESHttpHead"],
        Resource: [ARN, `${ARN}/`, `${ARN}/chunk_*`, `${ARN}/topic_*`],
      },
      {
        Effect: "Allow",
        Action: "es:ESHttpPost",
        Resource: [`${ARN}/chunk_*/_search`, `${ARN}/topic_*/_search`],
      },
      { Effect: "Deny", Action: "es:ESHttp*", Resource: ONE_INDEX_PER_REQUEST },
    ]);
  });

  it("read-write: every method on the indexes, plus _bulk and the index list", () => {
    const statements = statementsFor((role, domain) =>
      domain.grantIndexReadWrite(role, "chunk_*"),
    );
    expect(statements).toEqual([
      {
        Effect: "Allow",
        Action: [
          "es:ESHttpGet",
          "es:ESHttpHead",
          "es:ESHttpPost",
          "es:ESHttpPut",
          "es:ESHttpDelete",
        ],
        Resource: `${ARN}/chunk_*`,
      },
      { Effect: "Allow", Action: "es:ESHttpPost", Resource: `${ARN}/_bulk` },
      {
        Effect: "Allow",
        Action: "es:ESHttpGet",
        Resource: [ARN, `${ARN}/`, `${ARN}/_cat/indices`],
      },
      { Effect: "Deny", Action: "es:ESHttp*", Resource: ONE_INDEX_PER_REQUEST },
    ]);
  });

  it("delete-index: HEAD and DELETE on whole indexes only", () => {
    const statements = statementsFor((role, domain) =>
      domain.grantIndexDelete(role, "chunk_*", "topic_*", "statement_*"),
    );
    expect(statements).toEqual([
      {
        Effect: "Allow",
        Action: ["es:ESHttpHead", "es:ESHttpDelete"],
        Resource: [`${ARN}/chunk_*`, `${ARN}/topic_*`, `${ARN}/statement_*`],
      },
      {
        Effect: "Deny",
        Action: "es:ESHttp*",
        Resource: [`${ARN}/*/*`, ...ONE_INDEX_PER_REQUEST],
      },
    ]);
  });

  it("health: GET of _cluster/health only", () => {
    const statements = statementsFor((role, domain) =>
      domain.grantHealthCheck(role),
    );
    expect(statements).toEqual([
      {
        Effect: "Allow",
        Action: "es:ESHttpGet",
        Resource: `${ARN}/_cluster/health`,
      },
    ]);
  });

  describe("allowed and refused paths per role", () => {
    const ontologyWriter = () =>
      statementsFor((role, domain) =>
        domain.grantIndexReadWrite(role, domain.namespaceIndexPattern),
      );
    const kgBuild = () =>
      statementsFor((role, domain) =>
        domain.grantIndexReadWrite(role, "chunk_*", "topic_*", "statement_*"),
      );
    const reader = () =>
      statementsFor((role, domain) =>
        domain.grantIndexRead(
          role,
          domain.namespaceIndexPattern,
          "chunk_*",
          "topic_*",
          "statement_*",
        ),
      );
    const deleteSources = () =>
      statementsFor((role, domain) =>
        domain.grantIndexDelete(role, "chunk_*", "topic_*", "statement_*"),
      );
    const health = () =>
      statementsFor((role, domain) => domain.grantHealthCheck(role));

    const NS_INDEX = "/coa-dev-vector-store-ns1";

    it.each([
      // [role, method, path, allowed]
      ["ontology writer", ontologyWriter, "Head", NS_INDEX, true],
      ["ontology writer", ontologyWriter, "Put", NS_INDEX, true],
      ["ontology writer", ontologyWriter, "Get", `${NS_INDEX}/_mapping`, true],
      ["ontology writer", ontologyWriter, "Post", `${NS_INDEX}/_doc`, true],
      ["ontology writer", ontologyWriter, "Post", `${NS_INDEX}/_search`, true],
      [
        "ontology writer",
        ontologyWriter,
        "Delete",
        `${NS_INDEX}/_doc/abc`,
        true,
      ],
      ["ontology writer", ontologyWriter, "Delete", NS_INDEX, true],
      ["ontology writer", ontologyWriter, "Post", "/_bulk", true],
      ["ontology writer", ontologyWriter, "Get", "/", true],
      ["ontology writer", ontologyWriter, "Put", "/chunk_t1", false],
      ["ontology writer", ontologyWriter, "Delete", "/chunk_t1", false],
      ["ontology writer", ontologyWriter, "Put", "/_cluster/settings", false],
      ["ontology writer", ontologyWriter, "Get", "/_cluster/settings", false],
      ["ontology writer", ontologyWriter, "Put", "/_snapshot/repo", false],
      ["ontology writer", ontologyWriter, "Delete", "/_all", false],
      ["ontology writer", ontologyWriter, "Post", "/_reindex", false],
      ["ontology writer", ontologyWriter, "Put", "/_index_template/t", false],
      [
        "ontology writer",
        ontologyWriter,
        "Delete",
        `${NS_INDEX},chunk_t1`,
        false,
      ],
      [
        "ontology writer",
        ontologyWriter,
        "Delete",
        "/coa-dev-vector-store-*",
        false,
      ],
      ["kg-build", kgBuild, "Put", "/chunk_t1", true],
      ["kg-build", kgBuild, "Get", "/topic_t1", true],
      ["kg-build", kgBuild, "Post", "/chunk_t1/_search", true],
      ["kg-build", kgBuild, "Post", "/_bulk", true],
      ["kg-build", kgBuild, "Get", "/_cat/indices", true],
      ["kg-build", kgBuild, "Put", NS_INDEX, false],
      ["kg-build", kgBuild, "Delete", NS_INDEX, false],
      ["kg-build", kgBuild, "Delete", `/chunk_t1,${NS_INDEX.slice(1)}`, false],
      ["kg-build", kgBuild, "Put", "/_cluster/settings", false],
      ["reader", reader, "Head", "/chunk_t1", true],
      ["reader", reader, "Get", "/chunk_t1", true],
      ["reader", reader, "Post", "/chunk_t1/_search", true],
      ["reader", reader, "Post", `${NS_INDEX}/_search`, true],
      ["reader", reader, "Get", "/", true],
      ["reader", reader, "Put", "/chunk_t1", false],
      ["reader", reader, "Delete", "/chunk_t1", false],
      ["reader", reader, "Post", "/chunk_t1/_doc", false],
      ["reader", reader, "Post", "/_bulk", false],
      ["reader", reader, "Post", "/chunk_t1/_delete_by_query", false],
      ["reader", reader, "Post", "/chunk_t1,other/_search", false],
      ["reader", reader, "Post", "/chunk_*/_search", false],
      ["reader", reader, "Get", "/_cluster/settings", false],
      ["reader", reader, "Post", "/other-index/_search", false],
      ["DeleteSources", deleteSources, "Head", "/chunk_t1", true],
      ["DeleteSources", deleteSources, "Delete", "/chunk_t1", true],
      ["DeleteSources", deleteSources, "Delete", "/statement_t1", true],
      ["DeleteSources", deleteSources, "Delete", NS_INDEX, false],
      [
        "DeleteSources",
        deleteSources,
        "Delete",
        `/chunk_t1,${NS_INDEX.slice(1)}`,
        false,
      ],
      [
        "DeleteSources",
        deleteSources,
        "Delete",
        `/chunk_t1%2C${NS_INDEX.slice(1)}`,
        false,
      ],
      ["DeleteSources", deleteSources, "Delete", "/chunk_*", false],
      ["DeleteSources", deleteSources, "Delete", "/chunk_%2A", false],
      ["DeleteSources", deleteSources, "Delete", "/chunk_t1/_doc/abc", false],
      ["DeleteSources", deleteSources, "Get", "/chunk_t1", false],
      ["DeleteSources", deleteSources, "Post", "/chunk_t1/_search", false],
      ["DeleteSources", deleteSources, "Delete", "/_all", false],
      ["health", health, "Get", "/_cluster/health", true],
      ["health", health, "Get", "/_cluster/settings", false],
      ["health", health, "Get", "/chunk_t1", false],
      ["health", health, "Put", "/_cluster/health", false],
    ] as Array<[string, () => any[], string, string, boolean]>)(
      "%s: %s %s -> %s",
      (_role, statements, method, path, allowed) => {
        // The trailing argument only labels the case; assert against it too.
        expect(allows(statements(), method, path)).toBe(allowed);
      },
    );
  });

  it("works from a domain ARN alone, for a stack that only holds the SSM value", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "ConsumerStack");
    const role = new iam.Role(stack, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    grantVectorIndexAccess(role, {
      domainArn: ARN,
      access: "health",
    });
    Template.fromStack(stack).hasResourceProperties("AWS::IAM::Policy", {
      PolicyDocument: {
        Statement: [
          {
            Effect: "Allow",
            Action: "es:ESHttpGet",
            Resource: `${ARN}/_cluster/health`,
          },
        ],
      },
    });
  });

  it("accepts a pattern built from a deploy-time index prefix", () => {
    const app = new cdk.App();
    const stack = new cdk.Stack(app, "TokenStack");
    const role = new iam.Role(stack, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    const prefix = new cdk.CfnParameter(stack, "IndexPrefix").valueAsString;
    grantVectorIndexAccess(role, {
      domainArn: ARN,
      access: "deleteIndex",
      indexPatterns: [`${prefix}-*`],
    });
    const statement = (
      Object.values(
        Template.fromStack(stack).findResources("AWS::IAM::Policy"),
      )[0] as any
    ).Properties.PolicyDocument.Statement[0];
    expect(statement.Resource).toEqual({
      "Fn::Join": ["", [`${ARN}/`, { Ref: "IndexPrefix" }, "-*"]],
    });
  });

  it("has no grant on every index", () => {
    const { stack, domain } = build();
    const role = new iam.Role(stack, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    expect(() => domain.grantIndexRead(role)).toThrow(
      /at least one index pattern/,
    );
    expect(() => domain.grantIndexReadWrite(role)).toThrow(
      /at least one index pattern/,
    );
    expect(() => domain.grantIndexDelete(role)).toThrow(
      /at least one index pattern/,
    );
  });

  it.each([
    "",
    "*",
    "_all",
    "_cluster",
    "a/b",
    "has space",
    "../x",
    "a,b",
    "a*b",
    "*x",
  ])("rejects the index pattern %j", (pattern) => {
    const { stack, domain } = build();
    const role = new iam.Role(stack, "Role", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
    });
    expect(() => domain.grantIndexRead(role, pattern)).toThrow(/index pattern/);
  });

  it("names the index patterns consumers are granted", () => {
    const { domain } = build();
    expect(domain.namespaceIndexPattern).toBe("coa-dev-vector-store-*");
    expect(GRAPHRAG_INDEX_PATTERNS).toEqual([
      "chunk_*",
      "topic_*",
      "statement_*",
    ]);
  });
});
